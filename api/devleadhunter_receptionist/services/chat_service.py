"""Answer a website visitor as a prospect's grounded AI receptionist.

The reply is grounded strictly on the assistant's knowledge base (built in ``knowledge_builder``):
the system prompt forbids inventing anything, and the model answers in the visitor's language. When
the model is unavailable, a safe fallback keeps the conversation alive instead of failing. A reply
that starts with the « §MANQUE: » line (the visitor asked for something the knowledge lacks) is
cleaned of it, and the visitor's own message travels with the answer for the business to see. A reply that ends
with the « §SUITE: » line (the questions the visitor may ask next) is cleaned of it too, and the questions travel
with the answer for the widget to offer as chips.
"""

import logging
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from functools import partial
from typing import Any

from devleadhunter_receptionist.enums.ai_assistant_llm import AiAssistantLlmUsage
from devleadhunter_receptionist.services.event_intake import EventIntakeContext
from devleadhunter_receptionist.services.field_limits import LONG_TEXT_MAX_CHARS
from devleadhunter_receptionist.services.follow_up_marker import FollowUpMarker, FollowUpMarkerStream
from devleadhunter_receptionist.services.knowledge_builder import ai_assistant_knowledge_builder
from devleadhunter_receptionist.services.limits import AssistantLimit
from devleadhunter_receptionist.services.llm_router import assistant_llm_router
from devleadhunter_receptionist.services.missing_info_marker import (
    MissingInfoMarker,
    MissingInfoMarkerStream,
    admits_ignorance,
    filed_question,
)
from services.text_normalizer import TextNormalizer

logger = logging.getLogger(__name__)

MAX_HISTORY_MESSAGES = 12
GROQ_REQUEST_MAX_TOKENS = 7_000
GROQ_ANSWER_TOKENS = 600
CHARS_PER_TOKEN = 4
GROQ_PROMPT_MAX_CHARS = (GROQ_REQUEST_MAX_TOKENS - GROQ_ANSWER_TOKENS) * CHARS_PER_TOKEN
# The visitor messages that pick the site and document passages when they exceed the prompt's budget: a follow-up
# (« Et combien ça coûte ? ») keeps the subject of the ones before.
QUESTION_MESSAGES = 3

# Shown when the model cannot answer (no key, outage): never leave the visitor without a path forward.
# Mistral sometimes ends a reply with a NUL character; sent back in the history, it makes the next call fail, and
# the model mirrors it in its next reply. Control characters (line breaks and tabs aside) are dropped everywhere.
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_FALLBACK_REPLY = (
    "Je n'arrive pas à répondre pour le moment. Laissez-moi votre prénom et un téléphone ou un e-mail : "
    "l'entreprise vous recontacte rapidement."
)


# Asking for an appointment, in the widget's languages (accent-free, lower case). « termin » alone: the French
# « terminé » folds to « termine ».
_APPOINTMENT_INTENT = re.compile(
    r"\b(rendez[- ]?vous|rdv|creneaux?|reserver|reservation|afspraak|afspraken|reserveren|reservatie|"
    r"termin|terminvereinbarung|reservieren|appointment|appointments|booking|book)\b"
)


def clean_model_text(text: str) -> str:
    """
    A model's text without control characters (line breaks and tabs kept).

    Args:
        text: What the model wrote, or what a widget sends back from an earlier reply.

    Returns:
        The same text, control characters dropped.
    """
    return _CONTROL_CHARS.sub("", text)


_MARKDOWN_LINK_WITHOUT_SCHEME = re.compile(
    r"\[(?P<label>[^\]\n]*)\]\((?P<address>(?:[^\W_][\w-]*\.)+"
    r"(?!(?:pdf|docx?|xlsx?|pptx?|jpe?g|png|gif|webp|txt|csv)\b)[^\W\d_]{2,}(?:[/?#][^\s()<>]*)?)\)",
    re.IGNORECASE,
)


def add_missing_https_to_markdown_links(reply: str) -> str:
    """
    A reply whose Markdown links written without « https:// » get it, so the widget can make links of them.

    Args:
        reply: The reply as the visitor will read it.

    Returns:
        The same reply; only a link whose address is a bare domain (« [Réserver](exemple.fr/rdv) ») changes.
    """
    return _MARKDOWN_LINK_WITHOUT_SCHEME.sub(lambda link: f"[{link['label']}](https://{link['address']})", reply)


@dataclass(frozen=True)
class ChatAnswer:
    """The reply as the visitor reads it, the question it flagged as unanswerable, the questions it offers next."""

    reply: str
    unanswered_question: str | None = None
    follow_ups: tuple[str, ...] = ()


@dataclass(frozen=True)
class ChatPrompt:
    """The conversation for the model: whole for Mistral, and short enough for Groq's tokens-per-minute limit."""

    messages: list[dict[str, Any]]
    groq_messages: list[dict[str, Any]]


@dataclass(frozen=True)
class ChatDelta:
    """One piece of a streamed answer: a text delta of the cleaned reply, or, last, the whole answer."""

    text: str = ""
    final: ChatAnswer | None = None


class AiAssistantChatService:
    """Turns a visitor's message into a grounded, multilingual reply from the prospect's assistant."""

    @staticmethod
    def asks_for_appointment(message: str) -> bool:
        """
        Whether a visitor's message asks for an appointment (the widget then opens its appointment panel).

        Args:
            message: The visitor's latest message.

        Returns:
            True when it names an appointment, a slot or a booking.
        """
        return _APPOINTMENT_INTENT.search(TextNormalizer.fold(message or "")) is not None

    async def answer(
        self,
        *,
        knowledge: dict[str, Any],
        assistant_name: str,
        history: list[dict[str, Any]],
        languages: list[str] | None = None,
        tone: str | None = None,
        eu_only: bool = False,
        limits: list[AssistantLimit] | None = None,
        event_intake: EventIntakeContext | None = None,
        has_visitor_contact: bool = True,
    ) -> ChatAnswer:
        """Answer the latest visitor message, grounded strictly on ``knowledge``.

        Args:
            knowledge: The assistant's knowledge base (``AiAssistant.knowledge_json``).
            assistant_name: The persona name shown to the visitor.
            history: The conversation so far as ``{"role", "content"}`` turns, ending on the visitor.
            languages: Active language ISO codes; the assistant still replies in the visitor's language.
            tone: Optional persona tone.
            eu_only: The assistant only allows Mistral (no Groq fallback).
            has_visitor_contact: The visitor already gave a phone number the business can dial or an email.

        Returns:
            The cleaned reply (a safe fallback when the model is unavailable), the unanswered question and the
            follow-up questions.
        """
        turns = self._bounded_history(history)
        # Only a conversation ending on the visitor's message is a question to answer (the models refuse others).
        if not turns or turns[-1]["role"] != "user":
            return ChatAnswer(reply=_FALLBACK_REPLY)
        prompt = self._prompt(
            knowledge,
            assistant_name=assistant_name,
            languages=languages,
            tone=tone,
            turns=turns,
            limits=limits,
            event_intake=event_intake,
            has_visitor_contact=has_visitor_contact,
        )
        raw = await assistant_llm_router.chat(
            AiAssistantLlmUsage.CHAT, prompt.messages, eu_only=eu_only, groq_messages=prompt.groq_messages
        )
        reply, question = MissingInfoMarker.split(clean_model_text(raw or ""))
        reply, follow_ups = FollowUpMarker.split(reply)
        reply = add_missing_https_to_markdown_links(reply)
        return ChatAnswer(
            reply=reply or _FALLBACK_REPLY,
            unanswered_question=self._question_to_file(reply, question, turns),
            follow_ups=follow_ups,
        )

    async def answer_stream(
        self,
        *,
        knowledge: dict[str, Any],
        assistant_name: str,
        history: list[dict[str, Any]],
        languages: list[str] | None = None,
        tone: str | None = None,
        eu_only: bool = False,
        limits: list[AssistantLimit] | None = None,
        event_intake: EventIntakeContext | None = None,
        has_visitor_contact: bool = True,
    ) -> AsyncIterator[ChatDelta]:
        """Answer the latest visitor message as it is written, grounded strictly on ``knowledge``.

        Args:
            knowledge: The assistant's knowledge base (``AiAssistant.knowledge_json``).
            assistant_name: The persona name shown to the visitor.
            history: The conversation so far as ``{"role", "content"}`` turns, ending on the visitor.
            languages: Active language ISO codes; the assistant still replies in the visitor's language.
            tone: Optional persona tone.
            eu_only: The assistant only allows Mistral (no Groq fallback).
            has_visitor_contact: The visitor already gave a phone number the business can dial or an email.

        Yields:
            The text deltas of the cleaned reply (the marker lines never among them), then the whole answer as
            the last item; the safe fallback as one delta when the model is unavailable.
        """
        turns = self._bounded_history(history)
        if not turns or turns[-1]["role"] != "user":
            yield ChatDelta(text=_FALLBACK_REPLY)
            yield ChatDelta(final=ChatAnswer(reply=_FALLBACK_REPLY))
            return
        prompt = self._prompt(
            knowledge,
            assistant_name=assistant_name,
            languages=languages,
            tone=tone,
            turns=turns,
            limits=limits,
            event_intake=event_intake,
            has_visitor_contact=has_visitor_contact,
        )
        marker = MissingInfoMarkerStream()
        follow_ups = FollowUpMarkerStream()
        async for chunk in assistant_llm_router.chat_stream(
            AiAssistantLlmUsage.CHAT, prompt.messages, eu_only=eu_only, groq_messages=prompt.groq_messages
        ):
            text = follow_ups.feed(marker.feed(clean_model_text(chunk)))
            if text:
                yield ChatDelta(text=text)
        text = follow_ups.feed(marker.finish()) + follow_ups.finish()
        if text:
            yield ChatDelta(text=text)
        reply = add_missing_https_to_markdown_links(follow_ups.reply)
        if not reply:
            yield ChatDelta(text=_FALLBACK_REPLY)
        yield ChatDelta(
            final=ChatAnswer(
                reply=reply or _FALLBACK_REPLY,
                unanswered_question=self._question_to_file(reply, marker.question, turns),
                follow_ups=follow_ups.follow_ups,
            )
        )

    @staticmethod
    def _question_to_file(reply: str, question: str | None, turns: list[dict[str, Any]]) -> str | None:
        """Return the visitor's own message when the reply carries the « §MANQUE: » marker or admits it does not know."""
        if question is None and not (reply and admits_ignorance(reply)):
            return None
        return filed_question(turns[-1]["content"])

    def _prompt(
        self,
        knowledge: dict[str, Any],
        *,
        assistant_name: str,
        languages: list[str] | None,
        tone: str | None,
        turns: list[dict[str, Any]],
        limits: list[AssistantLimit] | None = None,
        event_intake: EventIntakeContext | None = None,
        has_visitor_contact: bool = True,
    ) -> ChatPrompt:
        """The grounded system prompt followed by the conversation, its size logged, and its version for Groq."""
        visitor_messages = [turn["content"] for turn in turns if turn["role"] == "user"]
        question = "\n".join(visitor_messages[-QUESTION_MESSAGES:])
        render_system_prompt: Callable[..., str] = partial(
            ai_assistant_knowledge_builder.render_system_prompt,
            knowledge,
            assistant_name=assistant_name,
            languages=languages,
            tone=tone,
            question=question,
            limits=limits,
            event_intake=event_intake,
            has_visitor_contact=has_visitor_contact,
        )
        system_prompt = render_system_prompt()
        identity = knowledge.get("identity") if isinstance(knowledge.get("identity"), dict) else {}
        business_name = identity.get("business_name") or "?"
        # About 4 characters per token in French: the size the website and the documents give the prompt.
        logger.info(
            "Assistant prompt of %s: %d characters, about %d tokens",
            business_name,
            len(system_prompt),
            len(system_prompt) // 4,
        )
        return ChatPrompt(
            messages=[{"role": "system", "content": system_prompt}, *turns],
            groq_messages=[
                {"role": "system", "content": self._groq_system_prompt(system_prompt, render_system_prompt, turns)},
                *turns,
            ],
        )

    @staticmethod
    def _groq_system_prompt(
        system_prompt: str, render_system_prompt: Callable[..., str], turns: list[dict[str, Any]]
    ) -> str:
        """
        The system prompt for Groq, whose free tier refuses a request above 8,000 tokens a minute, answer included.

        Every rule and the whole listing stay; the website pages and the documents get what is left of
        ``GROQ_PROMPT_MAX_CHARS`` once the rest of the prompt and the conversation are counted.

        Args:
            system_prompt: The whole system prompt, the one Mistral gets.
            render_system_prompt: Renders it again, given a budget for the pages and documents.
            turns: The conversation sent with it.

        Returns:
            The whole system prompt when it fits, else the same one with fewer passages of the pages and documents.
        """
        conversation_chars = sum(len(turn["content"]) for turn in turns)

        if len(system_prompt) + conversation_chars <= GROQ_PROMPT_MAX_CHARS:
            return system_prompt
        prompt_without_sources = render_system_prompt(sources_max_chars=0)
        sources_budget = max(GROQ_PROMPT_MAX_CHARS - len(prompt_without_sources) - conversation_chars, 0)
        return render_system_prompt(sources_max_chars=sources_budget)

    @staticmethod
    def _bounded_history(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Keep the last valid turns, dropping malformed ones and capping each message's length."""
        bounded: list[dict[str, Any]] = []
        for turn in (history or [])[-MAX_HISTORY_MESSAGES:]:
            if not isinstance(turn, dict):
                continue
            role = turn.get("role")
            content = turn.get("content")
            if role not in ("user", "assistant") or not isinstance(content, str) or not content.strip():
                continue
            text = clean_model_text(content).strip()[:LONG_TEXT_MAX_CHARS]
            follow_ups = turn.get("follow_ups")
            if role == "assistant" and isinstance(follow_ups, list):
                # The suggestions offered under that reply, back in the form the model wrote them: it sees what
                # it already proposed and offers something else.
                text = FollowUpMarker.with_marker(
                    text, [clean_model_text(item) for item in follow_ups if isinstance(item, str)]
                )
            bounded.append({"role": role, "content": text})
        return bounded


ai_assistant_chat_service = AiAssistantChatService()
