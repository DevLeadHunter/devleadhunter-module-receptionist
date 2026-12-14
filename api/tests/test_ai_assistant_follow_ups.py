"""
The « §SUITE: » line an assistant's reply ends with: the questions the widget offers as chips under the reply,
held back from the stream, parsed from a whole reply, asked for by the system prompt.
"""

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest

import devleadhunter_receptionist.services.chat_service as chat_module
from devleadhunter_receptionist.services.chat_service import ChatAnswer, ChatDelta, ai_assistant_chat_service
from devleadhunter_receptionist.services.follow_up_marker import (
    FollowUpMarker,
    FollowUpMarkerStream,
    may_still_be_follow_up_marker,
    parse_follow_ups,
)
from devleadhunter_receptionist.services.knowledge_builder import ai_assistant_knowledge_builder

_KB = {"identity": {"business_name": "Garage Morel", "city": "Rennes"}}
_MESSAGES = [{"role": "user", "content": "Vous faites la carrosserie ?"}]


def _deltas(*chunks: str):
    async def stream(*_args: Any, **_kwargs: Any) -> AsyncIterator[str]:
        for chunk in chunks:
            yield chunk

    return stream


def _answer_stream(**kwargs: Any) -> list[ChatDelta]:
    async def run() -> list[ChatDelta]:
        return [delta async for delta in ai_assistant_chat_service.answer_stream(**kwargs)]

    return asyncio.run(run())


def test_a_whole_reply_is_split_from_its_trailing_marker() -> None:
    reply = "Oui, nous faisons la carrosserie.\n\n§SUITE: Vos horaires ? | Un devis gratuit ? | Prendre rendez-vous"

    assert FollowUpMarker.split(reply) == (
        "Oui, nous faisons la carrosserie.",
        ("Vos horaires ?", "Un devis gratuit ?", "Prendre rendez-vous"),
    )
    # Tolerant of the typography: bold, a missing « § », a French space before the colon, other separators.
    assert FollowUpMarker.split("Oui.\n**§SUITE : A ? ; B ?**") == ("Oui.", ("A ?", "B ?"))
    assert FollowUpMarker.split("Oui.\nSUITE: A ? • B ? / C ? | D ?") == ("Oui.", ("A ?", "B ?", "C ?"))
    # Without a marker, the reply is untouched and there are no questions.
    assert FollowUpMarker.split("Oui, le samedi.\n- Matin\n- Après-midi") == (
        "Oui, le samedi.\n- Matin\n- Après-midi",
        (),
    )
    assert FollowUpMarker.split("§SUITE:") == ("", ())


def test_the_questions_are_distinct_trimmed_and_bounded() -> None:
    assert parse_follow_ups(" « Vos horaires ? » | vos horaires ? | *Un devis ?* | Encore | Trop") == (
        "Vos horaires ?",
        "Un devis ?",
        "Encore",
    )
    assert parse_follow_ups("a" * 100)[0] == "a" * 80
    assert may_still_be_follow_up_marker("§SU") and may_still_be_follow_up_marker("**suite")
    assert not may_still_be_follow_up_marker("Nous ") and not may_still_be_follow_up_marker("Suivant")


def test_a_suggestion_that_pretends_to_give_the_visitors_details_is_dropped() -> None:
    """Clicked, « Mon prénom et mon téléphone » would send those words, and the assistant would note them as given."""
    assert parse_follow_ups("Mon prénom et mon téléphone | Être rappelé | Voici mon e-mail | Prendre rendez-vous") == (
        "Être rappelé",
        "Prendre rendez-vous",
    )
    assert parse_follow_ups("Je vous laisse mon numéro | My phone number | Call me back") == ("Call me back",)
    assert parse_follow_ups("Mon nom de domaine | Laisser mes coordonnées | Mon projet de site") == (
        "Mon nom de domaine",
        "Laisser mes coordonnées",
        "Mon projet de site",
    )


def test_a_suggestion_with_a_gap_to_fill_is_dropped() -> None:
    """Clicked as it stands, « Mon métier est [précision] » would send the gap itself."""
    assert parse_follow_ups("Mon métier est [précision] | Vos tarifs ? | <votre ville> | Je suis XXX") == (
        "Vos tarifs ?",
    )
    assert parse_follow_ups(
        "Mon métier est … | Je suis ___ | ___ personnes | Un devis à {ville} | Prendre rendez-vous"
    ) == ("Prendre rendez-vous",)
    assert parse_follow_ups("Et ensuite… | Mon métier est... | Je suis [artisan / commerçant] | Plutôt le matin") == (
        "Plutôt le matin",
    )


def test_the_stream_holds_only_the_lines_that_may_be_the_marker() -> None:
    """A plain line streams at once; the blank lines and the marker at the end never reach the visitor."""
    stream = FollowUpMarkerStream()

    assert stream.feed("Nous ouvrons le ") == "Nous ouvrons le "
    assert stream.feed("samedi.\n") == "samedi.\n"
    assert stream.feed("\n§SU") == ""
    assert stream.feed("ITE: Vos horaires ? | Un devis ?") == ""
    assert stream.finish() == ""
    assert stream.reply == "Nous ouvrons le samedi."
    assert stream.follow_ups == ("Vos horaires ?", "Un devis ?")


def test_the_stream_releases_a_held_line_once_it_cannot_be_the_marker() -> None:
    """« Sur devis. » shares its first letters with the marker: held for two characters, then released whole."""
    stream = FollowUpMarkerStream()

    assert stream.feed("Bonjour.\n\nSu") == "Bonjour.\n"
    assert stream.feed("r devis, ") == "\nSur devis, "
    assert stream.feed("le samedi.") == "le samedi."
    assert stream.finish() == ""
    assert stream.reply == "Bonjour.\n\nSur devis, le samedi."
    assert stream.follow_ups == ()


def test_a_marker_glued_to_the_last_sentence_is_held_from_its_sign() -> None:
    """The model forgot the line break: the text before « § » streams, the marker never shows."""
    stream = FollowUpMarkerStream()

    assert stream.feed("Voulez-vous un devis ? ") == "Voulez-vous un devis ? "
    assert stream.feed("§SU") == ""
    assert stream.feed("ITE: Vos horaires ? | Vous vous déplacez ?") == ""
    assert stream.finish() == ""
    assert stream.reply == "Voulez-vous un devis ?"
    assert stream.follow_ups == ("Vos horaires ?", "Vous vous déplacez ?")
    # In one piece, and a « § » that opens something else is released once it cannot be the marker.
    assert FollowUpMarker.split("Un devis ? §SUITE: A ? | B ?") == ("Un devis ?", ("A ?", "B ?"))
    assert FollowUpMarker.split("Voir le § 3 du contrat.") == ("Voir le § 3 du contrat.", ())
    assert FollowUpMarker.split("La suite : un devis sous 48 h.") == ("La suite : un devis sous 48 h.", ())


def test_the_stream_drops_trailing_blank_lines_and_keeps_a_marker_free_reply() -> None:
    stream = FollowUpMarkerStream()

    assert stream.feed("Oui.\n\n") == "Oui.\n"
    assert stream.finish() == ""
    assert stream.reply == "Oui."
    assert stream.follow_ups == ()


@pytest.mark.asyncio
async def test_the_answer_carries_the_follow_ups_after_both_markers(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_chat(_usage: Any, _messages: Any, **_kwargs: Any) -> str:
        return "§MANQUE: Livraison ?\n\nJe note votre question.\n\n§SUITE: Vos horaires ? | Prendre rendez-vous"

    monkeypatch.setattr(chat_module.assistant_llm_router, "chat", fake_chat)

    answer = await ai_assistant_chat_service.answer(knowledge=_KB, assistant_name="Sofia", history=_MESSAGES)

    assert answer == ChatAnswer(
        reply="Je note votre question.",
        unanswered_question="Vous faites la carrosserie ?",
        follow_ups=("Vos horaires ?", "Prendre rendez-vous"),
    )


def test_the_streamed_answer_never_shows_the_marker_and_ends_with_the_follow_ups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        chat_module.assistant_llm_router,
        "chat_stream",
        _deltas("Oui, la carrosserie ", "aussi.\n", "\n§SUITE: Un devis ?", " | Vos horaires ?"),
    )

    deltas = _answer_stream(knowledge=_KB, assistant_name="Sofia", history=_MESSAGES)

    assert deltas == [
        ChatDelta(text="Oui, la carrosserie "),
        ChatDelta(text="aussi.\n"),
        ChatDelta(final=ChatAnswer(reply="Oui, la carrosserie aussi.", follow_ups=("Un devis ?", "Vos horaires ?"))),
    ]


def test_the_system_prompt_asks_for_the_trailing_line_and_for_lists_when_enumerating() -> None:
    prompt = ai_assistant_knowledge_builder.render_system_prompt(_KB, assistant_name="Sofia")

    assert "Termine TOUJOURS ta réponse par une dernière ligne exacte « §SUITE: " in prompt
    # The chips are the visitor's next questions to the business, never the business's questions to the visitor.
    assert "Jamais une question que l'entreprise poserait au client" in prompt
    # They follow the reply: probable answers to its question, else what comes next; never generic, never repeated.
    assert "les réponses les plus probables à cette question" in prompt
    assert "pas de réponse à trou ni d'exemple fictif (« Mon prénom est … », « 06 xx xx xx xx »" in prompt
    assert "ni de suggestion qui fait semblant de la donner (« Mon prénom et mon téléphone »)" in prompt
    assert "Jamais une suggestion générique sans lien avec l'échange, jamais une déjà proposée plus tôt" in prompt
    assert prompt.rstrip().endswith("2 ou 3 suggestions qui suivent exactement ce que tu viens de dire.")
    assert "UNE ligne par élément commençant par « - »" in prompt
    assert "liste à puces" not in prompt


def test_the_system_prompt_asks_for_suggestions_the_visitor_can_send_as_they_stand() -> None:
    """A chip is sent as it stands: the prompt forbids a gap to fill and turns a free answer into other chips."""
    prompt = ai_assistant_knowledge_builder.render_system_prompt(_KB, assistant_name="Sofia")

    assert "Chaque suggestion est une phrase complète qu'il peut envoyer telle quelle, jamais un trou" in prompt
    assert "quand la réponse à ta question est libre (son métier), propose plutôt" in prompt


def test_past_suggestions_go_back_to_the_model_as_the_marker_it_wrote() -> None:
    """The widget sends the chips it showed under each reply; the model sees them in its own turns."""
    history = [
        {"role": "user", "content": "Vous faites des sites ?"},
        {"role": "assistant", "content": "Oui, des sites vitrines.", "follow_ups": ["Un devis ?", "Vos délais ?", ""]},
        {"role": "assistant", "content": "Une bulle sans puces."},
        {"role": "user", "content": "Un devis ?", "follow_ups": ["ignoré sur un tour du visiteur"]},
    ]

    turns = ai_assistant_chat_service._bounded_history(history)

    assert turns[1]["content"] == "Oui, des sites vitrines." + chr(10) * 2 + "§SUITE: Un devis ? | Vos délais ?"
    assert turns[2]["content"] == "Une bulle sans puces."
    assert turns[3] == {"role": "user", "content": "Un devis ?"}
    assert FollowUpMarker.line(["A ?", "a ?", "B ?", "C ?", "D ?"]) == "§SUITE: A ? | B ? | C ?"
    assert FollowUpMarker.with_marker("Texte.", []) == "Texte."
    # The line the model wrote back is read again as the marker: what goes out comes back in one piece.
    assert FollowUpMarker.split(turns[1]["content"]) == ("Oui, des sites vitrines.", ("Un devis ?", "Vos délais ?"))


@pytest.mark.asyncio
async def test_a_nul_character_from_the_model_never_reaches_the_reply_the_chips_or_the_next_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mistral sometimes ends a reply with NUL: dropped from the reply and the chips, and from a history that carries it."""
    seen: list[list[dict[str, Any]]] = []

    async def fake_chat(_usage: Any, messages: Any, **_kwargs: Any) -> str:
        seen.append(messages)
        return "Oui, des sites vitrines." + chr(0) + chr(10) * 2 + "SUITE: Un devis ? | Vos delais ?" + chr(0)

    monkeypatch.setattr(chat_module.assistant_llm_router, "chat", fake_chat)
    poisoned = [
        {"role": "user", "content": "Vous faites des sites ?"},
        {"role": "assistant", "content": "Oui." + chr(0), "follow_ups": ["Un devis ?" + chr(0)]},
        {"role": "user", "content": "Un devis ?" + chr(0)},
    ]

    answer = await ai_assistant_chat_service.answer(knowledge=_KB, assistant_name="Sofia", history=poisoned)

    assert answer.reply == "Oui, des sites vitrines." and answer.follow_ups == ("Un devis ?", "Vos delais ?")
    assert all(chr(0) not in message["content"] for message in seen[0])
    assert seen[0][2]["content"] == "Oui." + chr(10) * 2 + "SUITE: Un devis ?".replace("SUITE", "§SUITE")


def test_the_streamed_reply_drops_control_characters_as_they_land(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        chat_module.assistant_llm_router,
        "chat_stream",
        _deltas("Oui, la carrosserie" + chr(0), " aussi." + chr(10), chr(10) + "SUITE: Un devis ?" + chr(0)),
    )

    deltas = _answer_stream(knowledge=_KB, assistant_name="Sofia", history=_MESSAGES)

    assert "".join(delta.text for delta in deltas if delta.text).rstrip() == "Oui, la carrosserie aussi."
    assert deltas[-1].final is not None and deltas[-1].final.follow_ups == ("Un devis ?",)
