"""
A phone number or an email the visitor types in the chat becomes their request, like the contact form makes it:
read with the form's rule, never a date, an hour or the business's own number, one request per widget session.
"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from typing import Any

import pytest
from assistant_fakes import VISITOR_REQUEST, AsyncCallRecorder
from sqlalchemy.orm import Session, sessionmaker

import devleadhunter_receptionist.routes.ai_assistant_widget as routes
import devleadhunter_receptionist.services.chat_service as chat_module
from devleadhunter_receptionist.models.ai_assistant import AiAssistant
from devleadhunter_receptionist.models.ai_assistant_conversation import AiAssistantConversation
from devleadhunter_receptionist.models.ai_assistant_request import AiAssistantRequest
from devleadhunter_receptionist.schemas.ai_assistant import (
    AiAssistantChatMessage,
    AiAssistantChatRequest,
    AiAssistantLeadRequest,
)
from devleadhunter_receptionist.services.assistant_service import ai_assistant_service
from devleadhunter_receptionist.services.chat_contact_capture import AiAssistantChatContactCapture
from devleadhunter_receptionist.services.chat_service import ChatAnswer
from devleadhunter_receptionist.services.request_follow_up import ANNOUNCEMENT_GRACE, ai_assistant_request_follow_up
from models.prospect_db import ProspectDB
from services.rate_limiter import SlidingWindowRateLimiter

_BUSINESS_PHONE = "02 99 12 34 56"


@pytest.fixture
def scheduled(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Fresh rate limits, the model answering, and the requests' background follow-up recorded instead of run."""
    follow_ups: list[int] = []
    monkeypatch.setattr(routes, "assistant_chat_limiter", SlidingWindowRateLimiter(30, 300))
    monkeypatch.setattr(routes, "assistant_lead_limiter", SlidingWindowRateLimiter(8, 300))
    monkeypatch.setattr(routes.ai_assistant_request_follow_up, "schedule_follow_up", follow_ups.append)
    monkeypatch.setattr(
        routes.ai_assistant_chat_service, "answer", AsyncCallRecorder(result=ChatAnswer(reply="Bien noté, merci."))
    )
    return follow_ups


def _assistant(db: Session) -> AiAssistant:
    prospect = ProspectDB(name="Toitures Morel", category="Couvreur", source="google", confidence=2, user_id=7)
    db.add(prospect)
    db.commit()
    assistant = ai_assistant_service.create(
        db,
        user_id=7,
        business_name="Toitures Morel",
        prospect_id=prospect.id,
        phone=_BUSINESS_PHONE,
        country="FR",
        use_brand_color=False,
    )
    assistant.status = "active"
    db.commit()
    return assistant


def _chat(
    db: Session,
    assistant: AiAssistant,
    content: str,
    *,
    session_id: str | None = "s1",
    visitor_name: str | None = None,
    internal: bool = False,
) -> Any:
    payload = AiAssistantChatRequest(
        messages=[AiAssistantChatMessage(role="user", content=content)],
        session_id=session_id,
        language="fr",
        visitor_name=visitor_name,
        internal=internal,
    )
    return asyncio.run(routes.chat_with_assistant(assistant.slug, payload, VISITOR_REQUEST, db))


def _answer(
    db: Session,
    assistant: AiAssistant,
    reply: str,
    content: str,
    *,
    session_id: str = "s1",
    visitor_name: str | None = None,
) -> Any:
    """The visitor's message answering the assistant's reply, as the widget sends the conversation."""
    payload = AiAssistantChatRequest(
        messages=[
            AiAssistantChatMessage(role="assistant", content=reply),
            AiAssistantChatMessage(role="user", content=content),
        ],
        session_id=session_id,
        language="fr",
        visitor_name=visitor_name,
    )
    return asyncio.run(routes.chat_with_assistant(assistant.slug, payload, VISITOR_REQUEST, db))


def test_a_phone_or_an_email_in_a_message_is_read_like_the_form_reads_it() -> None:
    read = AiAssistantChatContactCapture.contact_in

    assert read("Rappelez-moi au 06 12 34 56 78 svp") == "06 12 34 56 78"
    assert read("Mon numéro : +33 6 12 34 56 78.") == "+33 6 12 34 56 78"
    assert read("06.12.34.56.78, merci") == "06.12.34.56.78"
    assert read("Écrivez-moi à jean.dupont@gmail.com.") == "jean.dupont@gmail.com"
    assert read("0470 12 34 56") == "0470 12 34 56"
    assert read("+352 621 123 456") == "+352 621 123 456"
    # A Luxembourg mobile is written without a trunk zero.
    assert read("621 123 456") == "621 123 456"
    # The last contact given wins, as a visitor correcting themselves means it.
    assert read("marie@exemple.fr ou plutôt 06 12 34 56 78 hier soir") == "06 12 34 56 78"


def test_dates_hours_figures_and_the_business_contacts_are_never_taken() -> None:
    read = AiAssistantChatContactCapture.contact_in
    business = (_BUSINESS_PHONE, "contact@toitures-morel.fr")

    for message in (
        "Je voudrais un rendez-vous le 01/10/2026 14h",
        "le 01/10/2026 à 14h30, c'est possible ?",
        "Mon SIREN est 123 456 789",
        "Le devis fait 1 500 €, pour 250000 euros de travaux",
        "Vous êtes bien au 02 99 12 34 56 ?",
        "Vous êtes bien au +33 2 99 12 34 56 ?",
        "J'ai écrit à contact@toitures-morel.fr",
        "064219381200",
    ):
        assert read(message, business_contacts=business) is None, message


def test_a_number_the_business_cannot_dial_is_told_apart_from_other_figures() -> None:
    """A number without its country code or missing a pair is found; one dialled as it stands is ``contact_in``'s."""
    read = AiAssistantChatContactCapture.find_unverified_phone
    number_missing_a_pair = "06 12 34 56"

    assert read("Paul, 12 34 56 78") == "12 34 56 78"
    assert read("12-34-56-78 merci") == "12-34-56-78"
    assert read(f"au {number_missing_a_pair}") == number_missing_a_pair
    for message in (
        "Rappelez-moi au 06 12 34 56 78",
        "Pour la saison 2025 2026",
        "Le 15 12 2026 à 14h",
        "Ma carte 4970 1234 5678 9012",
        "1 23 45 67 890 123 45",
    ):
        assert read(message) is None, message


def test_a_filed_question_keeps_neither_a_phone_nor_an_email_but_keeps_its_dates() -> None:
    mask = AiAssistantChatContactCapture.mask_contacts

    assert mask("Vous passez au 06 12 34 56 78 ou à paul@example.com ?") == "Vous passez au … ou à … ?"
    assert mask("Mon numéro 12 34 56 78, vous faites les toits ?") == "Mon numéro …, vous faites les toits ?"
    for question in ("Vous êtes ouverts le 01/10/2026 à 14h30 ?", "Vos tarifs 2025 2026 ?", "Le 15 12 2026 ?"):
        assert mask(question) == question, question


def test_a_number_without_its_country_code_is_kept_to_check_and_never_confirmed(
    db: Session, scheduled: list[int]
) -> None:
    """A number without its country code is filed to check, never confirmed, then completed by the full number."""
    assistant = _assistant(db)
    asked = "Pour que le cabinet vous rappelle : votre prénom, et votre numéro de téléphone ou votre adresse e-mail ?"

    partial = _answer(db, assistant, asked, "Paul 12 34 56 78", visitor_name="Paul")
    [request] = db.query(AiAssistantRequest).all()
    filed = (request.name, request.contact)
    held = ai_assistant_request_follow_up.unannounced_request_ids(
        db, now=request.created_at + ANNOUNCEMENT_GRACE + timedelta(seconds=1)
    )
    again = _chat(db, assistant, "Vous m'appelez quand ?")
    completed = _chat(db, assistant, "Pardon : +33 6 12 34 56 78")
    after = _chat(db, assistant, "Merci !")

    assert partial.captured_contact is None and again.captured_contact is None
    assert filed == ("Paul", "12 34 56 78 (numéro à vérifier)")
    assert held == [request.id]
    assert completed.captured_contact is not None and completed.captured_contact.contact == "+33 6 12 34 56 78"
    assert after.captured_contact is None
    db.refresh(request)
    assert (request.name, request.contact) == ("Paul", "+33 6 12 34 56 78")
    assert db.query(AiAssistantRequest).count() == 1
    assert scheduled == [request.id]
    answer_calls = routes.ai_assistant_chat_service.answer.calls
    assert [call["has_visitor_contact"] for call in answer_calls] == [False, False, True, True]


def test_a_reply_asking_only_for_the_number_keeps_one_to_check(db: Session, scheduled: list[int]) -> None:
    assistant = _assistant(db)

    _answer(db, assistant, "Laissez-moi votre prénom et votre numéro.", "12 34 56 78")

    [request] = db.query(AiAssistantRequest).all()
    assert request.contact == "12 34 56 78 (numéro à vérifier)"
    assert scheduled == []


def test_an_answer_naming_the_quote_or_an_existing_customer_still_keeps_its_number_to_check(
    db: Session, scheduled: list[int]
) -> None:
    """« Devis » or « client » blocks a number only when it qualifies it (« devis n° 12345678 »)."""
    assistant = _assistant(db)
    asked = "Votre prénom et votre numéro de téléphone ou votre adresse e-mail ?"
    answers = (
        "Paul 12 34 56 78 pour le devis",
        "Je suis déjà client, 12 34 56 78",
        "Mijn telefoonnummer is 12 34 56 78",
    )

    for index, content in enumerate(answers):
        _answer(db, assistant, asked, content, session_id=f"s{index}")

    contacts = [request.contact for request in db.query(AiAssistantRequest).order_by(AiAssistantRequest.id)]
    assert contacts == ["12 34 56 78 (numéro à vérifier)"] * len(answers)


def test_figures_that_are_not_a_contact_are_never_kept_to_check(db: Session, scheduled: list[int]) -> None:
    """Identifiers, years, long numbers and figures no reply asked for are never kept, nor any after a usable contact."""
    assistant = _assistant(db)
    asked = "Votre prénom et votre numéro de téléphone ?"
    answers = (
        (asked, "Ma commande 12345678"),
        (asked, "Mon devis numéro 12345678"),
        (asked, "Numéro de sinistre 12345678"),
        (asked, "Numéro client 00012345"),
        (asked, "Mon numéro de réservation : 12345678"),
        (asked, "Mijn ordernummer is 12345678"),
        (asked, "Meine Auftragsnummer ist 12345678"),
        (asked, "C'est pour la saison 2025 2026"),
        (asked, "1 23 45 67 890 123 45"),
        ("Avez-vous le numéro de votre devis ?", "12345678"),
        ("Je vous rappelle que le cabinet ferme à 18 h.", "12 34 56 78"),
        ("Quelle est la marque de votre automobile ?", "12 34 56 78"),
    )

    for index, (reply, content) in enumerate(answers):
        _answer(db, assistant, reply, content, session_id=f"s{index}")
    _chat(db, assistant, "Nous serons 12 34 56 78 personnes", session_id="unasked")
    usable = _chat(db, assistant, "Au 06 12 34 56 78", session_id="usable")
    other = _answer(db, assistant, asked, "Mon autre numéro : 12 34 56 78", session_id="usable")

    assert usable.captured_contact is not None and other.captured_contact is None
    assert [(request.session_id, request.contact) for request in db.query(AiAssistantRequest).all()] == [
        ("usable", "06 12 34 56 78")
    ]


def test_the_chat_files_the_contact_as_the_session_request_and_the_form_then_updates_it(
    db: Session, scheduled: list[int]
) -> None:
    assistant = _assistant(db)

    first = _chat(
        db, assistant, "Bonjour, une fuite sur mon toit, rappelez-moi au 06 12 34 56 78", visitor_name="Julie"
    )
    lead = AiAssistantLeadRequest(
        name="Julie Roux", contact="06 12 34 56 78", need="Fuite de toiture", language="fr", session_id="s1"
    )
    asyncio.run(routes.submit_assistant_lead(assistant.slug, lead, VISITOR_REQUEST, db))

    assert first.reply == "Bien noté, merci."
    assert first.captured_contact is not None
    assert (first.captured_contact.name, first.captured_contact.contact) == ("Julie", "06 12 34 56 78")
    [request] = db.query(AiAssistantRequest).all()
    [conversation] = db.query(AiAssistantConversation).all()
    assert (request.session_id, request.conversation_id, request.is_test) == ("s1", conversation.id, False)
    # The form left afterwards completes the same request instead of adding a second one.
    assert (request.name, request.need) == ("Julie Roux", "Fuite de toiture")
    assert scheduled == [request.id, request.id]


def test_a_visitor_without_a_name_is_filed_as_a_visitor_until_they_give_one(db: Session, scheduled: list[int]) -> None:
    assistant = _assistant(db)

    nameless = _chat(db, assistant, "06 12 34 56 78")
    corrected = _chat(db, assistant, "Pardon, c'est le 06 12 34 56 79")
    named = _chat(db, assistant, "Je suis Marc, au 06 12 34 56 79", visitor_name="Marc")
    repeated = _chat(db, assistant, "Toujours le 06 12 34 56 79")
    quiet = _chat(db, assistant, "Vous travaillez le samedi ?")

    assert nameless.captured_contact is not None and nameless.captured_contact.name == "Visiteur"
    assert corrected.captured_contact is not None and corrected.captured_contact.contact == "06 12 34 56 79"
    assert named.captured_contact is not None and named.captured_contact.name == "Marc"
    # Once named, the request keeps the name when a later message only repeats the number.
    assert repeated.captured_contact is not None and repeated.captured_contact.name == "Marc"
    assert quiet.captured_contact is None
    [request] = db.query(AiAssistantRequest).all()
    assert (request.name, request.contact) == ("Marc", "06 12 34 56 79")


def test_a_contact_repeated_in_the_session_is_followed_up_once(db: Session, scheduled: list[int]) -> None:
    assistant = _assistant(db)

    _chat(db, assistant, "Rappelez-moi au 06 12 34 56 78")
    _chat(db, assistant, "Je répète : 06 12 34 56 78")
    _chat(db, assistant, "Ou plutôt au 06 12 34 56 79", visitor_name="Marc")

    [request] = db.query(AiAssistantRequest).all()
    assert request.contact == "06 12 34 56 79"
    assert scheduled == [request.id]


def test_a_test_visit_files_a_test_request_and_a_turn_without_session_files_none(
    db: Session, scheduled: list[int]
) -> None:
    assistant = _assistant(db)

    internal = _chat(db, assistant, "au 06 12 34 56 78", session_id="operator", internal=True)
    sessionless = _chat(db, assistant, "au 06 12 34 56 78", session_id=None)
    business = _chat(db, assistant, "C'est bien le 02 99 12 34 56 ?", session_id="s2")

    assert internal.captured_contact is not None
    assert sessionless.captured_contact is None and business.captured_contact is None
    [request] = db.query(AiAssistantRequest).all()
    assert (request.session_id, request.is_test) == ("operator", True)


def test_the_model_is_told_whether_the_visitor_already_gave_a_way_to_reach_them(
    db: Session, scheduled: list[int]
) -> None:
    """Without a contact of the visitor's, the prompt forbids saying their request is passed on."""
    assistant = _assistant(db)
    lead = AiAssistantLeadRequest(
        name="Julie Roux", contact="06 98 76 54 32", need="Fuite de toiture", language="fr", session_id="s2"
    )

    _chat(db, assistant, "Mon prénom et mon téléphone", session_id="s1")
    _chat(db, assistant, f"Paul, au {_BUSINESS_PHONE}", session_id="s1")
    _chat(db, assistant, "Paul, au 06 12 34 56 78", session_id="s1")
    _chat(db, assistant, "Et vous faites les gouttières ?", session_id="s1")
    asyncio.run(routes.submit_assistant_lead(assistant.slug, lead, VISITOR_REQUEST, db))
    _chat(db, assistant, "Vous passez quand ?", session_id="s2")

    answer_calls = routes.ai_assistant_chat_service.answer.calls
    assert [call["has_visitor_contact"] for call in answer_calls] == [False, False, True, True, True]


def test_a_failure_to_file_the_contact_never_costs_the_visitor_the_reply(
    db: Session, scheduled: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    assistant = _assistant(db)

    def broken_capture(db: Session, **fields: Any) -> Any:
        raise RuntimeError("database gone")

    monkeypatch.setattr(routes.ai_assistant_chat_contact_capture.__class__, "capture", broken_capture)

    answered = _chat(db, assistant, "Rappelez-moi au 06 12 34 56 78")

    assert (answered.reply, answered.captured_contact) == ("Bien noté, merci.", None)
    assert db.query(AiAssistantRequest).count() == 0


def test_the_stream_closes_on_the_captured_contact(
    db: Session, scheduled: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    assistant = _assistant(db)
    monkeypatch.setattr(routes, "SessionLocal", sessionmaker(bind=db.get_bind()))

    async def chat_stream(usage: Any, messages: list[dict[str, Any]], **kwargs: Any) -> Any:
        yield "Merci, je transmets."

    monkeypatch.setattr(chat_module.assistant_llm_router, "chat_stream", chat_stream)
    payload = AiAssistantChatRequest(
        messages=[AiAssistantChatMessage(role="user", content="Rappelez-moi au 06 12 34 56 78")],
        session_id="s1",
        visitor_name="Julie",
    )

    async def frames() -> list[str]:
        response = await routes.stream_chat_with_assistant(assistant.slug, payload, VISITOR_REQUEST, db)
        return [chunk if isinstance(chunk, str) else chunk.decode() async for chunk in response.body_iterator]

    closing = json.loads(asyncio.run(frames())[-1][len("data: ") :])

    assert closing["done"] is True and closing["daily_limit_reached"] is False
    assert closing["captured_contact"] == {"name": "Julie", "contact": "06 12 34 56 78"}
    assert db.query(AiAssistantRequest).count() == 1
