"""Public routes of an assistant's widget, by slug: its config, the chat (whole or streamed), the appointment offer,
the visitor's request, the photo for a quote, and the owner's « me contacter » on the demo page.

A chat turn past the assistant's daily cap is answered with a fixed sentence, without the model; a turn whose message
holds the visitor's phone number or email files it as their request, like the contact form.
"""

import json
import logging
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile as StarletteUploadFile

from core.config import settings
from core.database import SessionLocal, get_db
from devleadhunter_receptionist.enums.ai_assistant_photo import AiAssistantPhotoRejection
from devleadhunter_receptionist.enums.ai_assistant_status import AiAssistantStatus
from devleadhunter_receptionist.enums.ai_assistant_visitor_channel import AiAssistantVisitorChannel
from devleadhunter_receptionist.enums.ai_assistant_widget_language import AiAssistantWidgetLanguage
from devleadhunter_receptionist.enums.ai_assistant_widget_refusal import AiAssistantWidgetRefusalCode
from devleadhunter_receptionist.models.ai_assistant import AiAssistant
from devleadhunter_receptionist.routes.ai_assistant_common import (
    client_ip,
    public_assistant_or_404,
    require_declared_length,
)
from devleadhunter_receptionist.schemas.ai_assistant import (
    BOOKABLE_YEAR_MAX,
    BOOKABLE_YEAR_MIN,
    AiAssistantAppointmentDay,
    AiAssistantAppointmentSlotsResponse,
    AiAssistantAppointmentTime,
    AiAssistantCapturedContact,
    AiAssistantChatRequest,
    AiAssistantChatResponse,
    AiAssistantClosedHours,
    AiAssistantInstalledPing,
    AiAssistantInterestRequest,
    AiAssistantLeadRequest,
    AiAssistantLeadResponse,
    AiAssistantPhotoResponse,
    AiAssistantPublicBusiness,
    AiAssistantPublicResponse,
    AiAssistantRefusal,
)
from devleadhunter_receptionist.services.appointment_notices import ai_assistant_appointment_notices
from devleadhunter_receptionist.services.appointment_slots import (
    AiAssistantAppointmentSlots,
    AppointmentRefused,
    AppointmentSlot,
    SlotNoLongerOffered,
)
from devleadhunter_receptionist.services.assistant_pricing_service import AssistantPricingService
from devleadhunter_receptionist.services.assistant_service import ai_assistant_service
from devleadhunter_receptionist.services.assistant_video_service import (
    has_ready_video,
    public_thumbnail_url,
    public_video_file_url,
)
from devleadhunter_receptionist.services.avatar_service import ai_assistant_avatar_service
from devleadhunter_receptionist.services.business_card import AiAssistantBusinessCard
from devleadhunter_receptionist.services.calendar_booking import SlotTakenError, ai_assistant_calendar_booking
from devleadhunter_receptionist.services.calendar_service import ai_assistant_calendar_service
from devleadhunter_receptionist.services.chat_contact_capture import ai_assistant_chat_contact_capture
from devleadhunter_receptionist.services.chat_service import ChatAnswer, ai_assistant_chat_service
from devleadhunter_receptionist.services.config_builder import ai_assistant_config_builder
from devleadhunter_receptionist.services.conversation_service import ai_assistant_conversation_service
from devleadhunter_receptionist.services.daily_message_cap import ai_assistant_daily_message_cap
from devleadhunter_receptionist.services.demo_space_service import ai_assistant_demo_space_service
from devleadhunter_receptionist.services.event_intake import ai_assistant_event_intake
from devleadhunter_receptionist.services.faq_service import ai_assistant_faq_service
from devleadhunter_receptionist.services.field_limits import SESSION_ID_MAX_CHARS
from devleadhunter_receptionist.services.follow_up_marker import MAX_FOLLOW_UP_CHARS
from devleadhunter_receptionist.services.installation_service import ai_assistant_installation_service
from devleadhunter_receptionist.services.limits import AiAssistantLimits
from devleadhunter_receptionist.services.opening_hours import OpeningHoursCalendar
from devleadhunter_receptionist.services.photo_service import (
    MAX_PHOTO_BYTES,
    MAX_PHOTOS_PER_SESSION,
    PhotoRejectedError,
    ai_assistant_photo_service,
)
from devleadhunter_receptionist.services.rate_limits import (
    assistant_chat_limiter,
    assistant_lead_limiter,
    assistant_photo_limiter,
)
from devleadhunter_receptionist.services.receptionist_notifications import receptionist_notifications
from devleadhunter_receptionist.services.request_follow_up import ai_assistant_request_follow_up
from devleadhunter_receptionist.services.request_service import ai_assistant_request_service
from devleadhunter_receptionist.services.request_volume import AiAssistantRequestVolume
from devleadhunter_receptionist.services.suggested_questions import AiAssistantSuggestedQuestions
from devleadhunter_receptionist.services.visitor_contact import VisitorContact
from models.prospect_db import ProspectDB
from services.r2_storage_service import r2_storage

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ai-assistants", tags=["ai-assistant-widget"])


# Cap the history a public caller may submit, before the chat service bounds it further.
_MAX_INCOMING_MESSAGES = 40


# Shown to a visitor for a refusal whose reason is not written for them.
_INVALID_REQUEST = "Demande invalide : vérifiez vos informations et réessayez."
# A contact the business cannot dial nor write to (a made-up number, a word): refused in the visitor's language.
_UNREACHABLE_CONTACT: dict[AiAssistantWidgetLanguage, str] = {
    AiAssistantWidgetLanguage.FR: "Indiquez un numéro de téléphone ou une adresse e-mail où l'on peut vous joindre.",
    AiAssistantWidgetLanguage.NL: "Geef een telefoonnummer of e-mailadres op waarop we u kunnen bereiken.",
    AiAssistantWidgetLanguage.EN: "Please give a phone number or an email address where you can be reached.",
    AiAssistantWidgetLanguage.DE: "Bitte geben Sie eine Telefonnummer oder E-Mail-Adresse an, unter der wir Sie erreichen.",
    AiAssistantWidgetLanguage.LB: "Gitt w.e.g. eng Telefonsnummer oder E-Mail-Adress un, wou mir Iech erreechen.",
}
# Shown to the operator when a « ?internal=1 » visit tries to book in a client's agenda.
_TEST_BOOKING_REFUSED = (
    "Visite de test : aucun rendez-vous n'est réservé dans l'agenda. "
    "Pour tester une réservation, ouvrez votre assistant de test sans ?internal=1."
)


def _listing_public_fields(db: Session, assistant: AiAssistant) -> dict[str, str | float | int | bool | None]:
    """The business as its Google listing shows it (city, trade, rating, website), for the demo page's scene."""
    city = assistant.city
    trade_label: str | None = None
    rating: float | None = None
    reviews_count: int | None = None
    has_website: bool | None = None
    if assistant.prospect_id is not None:
        prospect = db.get(ProspectDB, assistant.prospect_id)
        if prospect is not None:
            city = city or prospect.city
            trade_label = prospect.category or None
            rating = prospect.google_rating
            reviews_count = prospect.google_reviews_count
            has_website = ai_assistant_service.has_readable_website(prospect)
    return {
        "city": city or None,
        "trade_label": trade_label,
        "google_rating": rating,
        "google_reviews_count": reviews_count,
        "has_website": has_website,
    }


def _owner_public_fields(assistant: AiAssistant) -> dict[str, str | None]:
    """Owner contact shown in the « me contacter » banner of a demo only: a sold widget never carries it."""
    user = assistant.user
    if user is None or assistant.status != AiAssistantStatus.ACTIVE.value:
        return {}
    fields: dict[str, str | None] = {
        "owner_name": user.name,
        "owner_contact_phone": user.contact_phone,
        "owner_contact_email": user.contact_email,
    }
    if user.profile_photo_path and (settings.r2_public_base_url or "").strip():
        fields["owner_profile_photo_url"] = r2_storage.public_url(user.profile_photo_path)
    return fields


def _business_card(assistant: AiAssistant, listing: dict[str, str | float | int | None]) -> AiAssistantPublicBusiness:
    """The card of a sold receptionist's business, with the rating its Google listing shows."""
    rating = listing.get("google_rating")
    reviews_count = listing.get("google_reviews_count")
    return AiAssistantBusinessCard.of(
        assistant,
        google_rating=float(rating) if isinstance(rating, int | float) else None,
        google_reviews_count=reviews_count if isinstance(reviews_count, int) else None,
    )


@router.get("/public/{slug}", response_model=AiAssistantPublicResponse)
async def get_public_assistant(slug: str, db: Session = Depends(get_db)) -> AiAssistantPublicResponse:
    """Public config consumed by the embedded chat widget."""
    assistant = public_assistant_or_404(db, slug)
    video_ready = has_ready_video(assistant)
    is_sold = assistant.status == AiAssistantStatus.DELIVERED.value
    listing = _listing_public_fields(db, assistant)
    category = listing.get("trade_label")
    opening = AiAssistantSuggestedQuestions.opening(
        assistant.knowledge_json, category if isinstance(category, str) else None
    )
    return AiAssistantPublicResponse(
        slug=assistant.slug,
        business_name=assistant.business_name,
        assistant_name=assistant.assistant_name,
        assistant_gender=ai_assistant_config_builder.resolve_persona_gender(assistant.assistant_name).value,
        languages=assistant.languages or [],
        accent_color=ai_assistant_service.accent_color(assistant),
        avatar_url=ai_assistant_avatar_service.shown_url(assistant),
        avatar_background=ai_assistant_avatar_service.shown_background(assistant),
        status=assistant.status,
        **listing,
        **_owner_public_fields(assistant),
        business=_business_card(assistant, listing) if is_sold else None,
        video_available=video_ready,
        video_url=public_video_file_url(assistant.slug) if video_ready else None,
        video_thumbnail_url=public_thumbnail_url(assistant.slug, assistant.video_generated_at) if video_ready else None,
        monthly_price_label=(
            AssistantPricingService.format_price(AssistantPricingService.monthly_price_cents(db, assistant.user_id))
            if assistant.status == AiAssistantStatus.ACTIVE.value
            else None
        ),
        closed_hours=_closed_hours(db, assistant) if assistant.status == AiAssistantStatus.ACTIVE.value else None,
        has_demo_space=ai_assistant_demo_space_service.is_open(assistant),
        suggested_questions=list(opening.questions),
        offers_photo_quote=opening.offers_photo_quote,
        offers_appointment=opening.offers_appointment,
    )


def _closed_hours(db: Session, assistant: AiAssistant) -> AiAssistantClosedHours | None:
    """The demo page's estimate of the requests that come in while the business is closed (see the service)."""
    now = OpeningHoursCalendar.business_now()
    offer = AiAssistantRequestVolume.closed_hours_offer(
        AiAssistantAppointmentSlots.opening_hours_of(assistant),
        ai_assistant_service.business_category(db, assistant),
        year=now.year,
        month=now.month,
    )
    if offer is None:
        return None
    return AiAssistantClosedHours(
        open_hours_per_week=offer.closed_hours.open_hours_per_week,
        closed_share_pct=offer.closed_hours.closed_share_pct,
        closed_hours_in_month=offer.closed_hours.closed_hours_in_month,
        month=offer.month,
        trade_label=offer.trade.label,
        monthly_requests=offer.trade.monthly_requests,
        estimated_requests=offer.estimated_requests,
    )


def _open_chat(
    slug: str, payload: AiAssistantChatRequest, request: Request, db: Session
) -> tuple[AiAssistant, list[dict[str, Any]]]:
    """The assistant a chat request reaches and the conversation to answer, once the request is admissible."""
    if not assistant_chat_limiter.allow(f"{slug}:{client_ip(request)}"):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Trop de messages, réessayez plus tard"
        )
    assistant = public_assistant_or_404(db, slug)
    # Only a visitor's message is a question: the journal must never file an assistant turn as theirs.
    if not payload.messages or payload.messages[-1].role != "user":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No message to answer")
    history: list[dict[str, Any]] = []
    for message in payload.messages[-_MAX_INCOMING_MESSAGES:]:
        turn: dict[str, Any] = {"role": message.role, "content": message.content}
        if message.role == "assistant" and message.follow_ups:
            turn["follow_ups"] = [item[:MAX_FOLLOW_UP_CHARS] for item in message.follow_ups]
        history.append(turn)
    return assistant, history


def _journal_turn(
    db: Session, assistant: AiAssistant, *, slug: str, payload: AiAssistantChatRequest, answer: ChatAnswer
) -> None:
    """Journal the turn and file the question it could not answer; neither may cost the visitor their answer."""
    try:
        ai_assistant_conversation_service.record_turn(
            db,
            assistant=assistant,
            session_id=payload.session_id,
            language=payload.language,
            visitor_message=payload.messages[-1].content,
            reply=answer.reply,
            is_test=payload.internal,
        )
    except Exception as exc:
        # No traceback: a database error would quote the visitor's message in the log.
        logger.warning("Assistant conversation journal failed for slug %s (%s)", slug, type(exc).__name__)
        db.rollback()
    # The operator's own tests never fill the business's list of unanswered questions.
    if answer.unanswered_question and not payload.internal:
        try:
            question = ai_assistant_chat_contact_capture.mask_contacts(answer.unanswered_question)
            ai_assistant_faq_service.record_unanswered(db, assistant, question)
        except Exception as exc:
            logger.warning("Assistant unanswered question not filed for slug %s (%s)", slug, type(exc).__name__)
            db.rollback()


def _capture_contact(
    db: Session, assistant: AiAssistant, *, slug: str, payload: AiAssistantChatRequest, is_past_daily_cap: bool
) -> AiAssistantCapturedContact | None:
    """
    File the phone number or email the visitor's message holds as their request; never costs them the reply.

    A number filed « à vérifier » is not handed back: the widget would tell the visitor their request went, while the
    assistant asks them for it in full.
    """
    previous_turn = payload.messages[-2] if len(payload.messages) > 1 else None
    previous_reply = previous_turn.content if previous_turn is not None and previous_turn.role == "assistant" else None
    try:
        captured = ai_assistant_chat_contact_capture.capture(
            db,
            assistant=assistant,
            session_id=payload.session_id,
            language=payload.language,
            visitor_message=payload.messages[-1].content,
            visitor_name=payload.visitor_name,
            is_test=payload.internal,
            is_past_daily_cap=is_past_daily_cap,
            previous_reply=previous_reply,
        )
    except Exception as exc:
        # No traceback: a database error would quote the visitor's details in the log.
        logger.warning("Assistant chat contact not filed for slug %s (%s)", slug, type(exc).__name__)
        db.rollback()
        return None
    if captured is None or captured.is_unverified_phone:
        return None
    return AiAssistantCapturedContact(name=captured.name, contact=captured.contact)


def _has_visitor_contact(
    db: Session, assistant: AiAssistant, *, payload: AiAssistantChatRequest, history: list[dict[str, Any]]
) -> bool:
    """Whether the visitor already gave a way to reach them; on a database error, the prompt stays as before."""
    try:
        return ai_assistant_chat_contact_capture.has_visitor_contact(
            db,
            assistant=assistant,
            session_id=payload.session_id,
            visitor_messages=[turn["content"] for turn in history if turn["role"] == "user"],
        )
    except Exception as exc:
        logger.warning("Assistant visitor contact not read for assistant %s (%s)", assistant.id, type(exc).__name__)
        db.rollback()
        return True


def _record_streamed_turn(
    assistant_id: int, *, slug: str, payload: AiAssistantChatRequest, answer: ChatAnswer
) -> AiAssistantCapturedContact | None:
    """Journal a streamed turn and file its contact on a session of its own: the request's one is closed by now."""
    try:
        with SessionLocal() as journal_db:
            assistant = journal_db.get(AiAssistant, assistant_id)
            if assistant is None:
                return None
            _journal_turn(journal_db, assistant, slug=slug, payload=payload, answer=answer)
            return _capture_contact(journal_db, assistant, slug=slug, payload=payload, is_past_daily_cap=False)
    except Exception as exc:
        logger.warning("Assistant conversation journal failed for slug %s (%s)", slug, type(exc).__name__)
        return None


async def _capped_turn(
    db: Session, assistant: AiAssistant, *, slug: str, payload: AiAssistantChatRequest
) -> AiAssistantChatResponse:
    """
    Answer a turn past the assistant's daily cap with a fixed reply, without the model.

    The turn is journaled like any other and the visitor's contact filed; the operator is told once a day, never
    for their own test visit.
    """
    answer = ChatAnswer(reply=ai_assistant_daily_message_cap.capped_reply(assistant, payload.language))
    _journal_turn(db, assistant, slug=slug, payload=payload, answer=answer)
    captured = _capture_contact(db, assistant, slug=slug, payload=payload, is_past_daily_cap=True)
    if not payload.internal:
        await ai_assistant_daily_message_cap.alert_operator_once(db, assistant)
    return AiAssistantChatResponse(reply=answer.reply, daily_limit_reached=True, captured_contact=captured)


def _sse_event(payload: dict[str, Any]) -> str:
    """One server-sent event of the chat stream: a JSON object on its ``data:`` line."""
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _done_event(response: AiAssistantChatResponse) -> str:
    """The closing event of the chat stream: the whole reply and what the widget does next."""
    return _sse_event({"done": True, **response.model_dump(mode="json")})


def _event_stream_response(events: AsyncIterator[str]) -> StreamingResponse:
    """The chat stream, unbuffered by nginx and never cached."""
    return StreamingResponse(
        events,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/public/{slug}/chat", response_model=AiAssistantChatResponse)
async def chat_with_assistant(
    slug: str,
    payload: AiAssistantChatRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> AiAssistantChatResponse:
    """Answer a visitor's message as the prospect's grounded assistant."""
    assistant, history = _open_chat(slug, payload, request, db)
    if ai_assistant_daily_message_cap.is_reached(db, assistant, is_test=payload.internal):
        return await _capped_turn(db, assistant, slug=slug, payload=payload)
    knowledge = assistant.knowledge_json or {}
    assistant_name = assistant.assistant_name
    languages = assistant.languages
    tone = assistant.tone
    eu_only = bool(assistant.eu_only)
    limits = AiAssistantLimits.effective(assistant)
    event_intake = await ai_assistant_event_intake.context(db, assistant)
    has_visitor_contact = _has_visitor_contact(db, assistant, payload=payload, history=history)
    # The model may take tens of seconds: the pool connection goes back meanwhile (the journal opens its own).
    db.commit()
    answer = await ai_assistant_chat_service.answer(
        knowledge=knowledge,
        assistant_name=assistant_name,
        languages=languages,
        tone=tone,
        history=history,
        eu_only=eu_only,
        limits=limits,
        event_intake=event_intake,
        has_visitor_contact=has_visitor_contact,
    )
    _journal_turn(db, assistant, slug=slug, payload=payload, answer=answer)
    return AiAssistantChatResponse(
        reply=answer.reply,
        offer_booking=ai_assistant_chat_service.asks_for_appointment(history[-1]["content"]),
        follow_ups=list(answer.follow_ups),
        captured_contact=_capture_contact(db, assistant, slug=slug, payload=payload, is_past_daily_cap=False),
    )


@router.post("/public/{slug}/chat/stream")
async def stream_chat_with_assistant(
    slug: str,
    payload: AiAssistantChatRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> StreamingResponse:
    """Answer a visitor's message as it is written: ``data: {"delta"}`` events, then ``data: {"done", …}`` with the
    whole reply and the chat response's other fields. The turn is journaled once the reply is complete; past the
    daily cap, the fixed reply comes in the closing event alone.
    """
    assistant, history = _open_chat(slug, payload, request, db)
    if ai_assistant_daily_message_cap.is_reached(db, assistant, is_test=payload.internal):
        capped = await _capped_turn(db, assistant, slug=slug, payload=payload)

        async def capped_events() -> AsyncIterator[str]:
            yield _done_event(capped)

        return _event_stream_response(capped_events())
    assistant_id = assistant.id
    knowledge = assistant.knowledge_json or {}
    assistant_name = assistant.assistant_name
    languages = assistant.languages
    tone = assistant.tone
    eu_only = bool(assistant.eu_only)
    limits = AiAssistantLimits.effective(assistant)
    event_intake = await ai_assistant_event_intake.context(db, assistant)
    offer_booking = ai_assistant_chat_service.asks_for_appointment(history[-1]["content"])
    has_visitor_contact = _has_visitor_contact(db, assistant, payload=payload, history=history)
    # The model may take tens of seconds: the pool connection goes back meanwhile (the journal opens its own).
    db.commit()

    async def events() -> AsyncIterator[str]:
        answer = ChatAnswer(reply="")
        async for delta in ai_assistant_chat_service.answer_stream(
            knowledge=knowledge,
            assistant_name=assistant_name,
            languages=languages,
            tone=tone,
            history=history,
            eu_only=eu_only,
            limits=limits,
            event_intake=event_intake,
            has_visitor_contact=has_visitor_contact,
        ):
            if delta.final is not None:
                answer = delta.final
            elif delta.text:
                yield _sse_event({"delta": delta.text})
        captured = _record_streamed_turn(assistant_id, slug=slug, payload=payload, answer=answer)
        yield _done_event(
            AiAssistantChatResponse(
                reply=answer.reply,
                offer_booking=offer_booking,
                follow_ups=list(answer.follow_ups),
                captured_contact=captured,
            )
        )

    return _event_stream_response(events())


@router.get("/public/{slug}/appointment-slots", response_model=AiAssistantAppointmentSlotsResponse)
async def get_assistant_appointment_slots(
    slug: str,
    request: Request,
    after: datetime | None = Query(default=None),
    db: Session = Depends(get_db),
) -> AiAssistantAppointmentSlotsResponse:
    """What the appointment panel offers: the agenda's next free slots (3 at a time), else open half-days."""
    if not assistant_chat_limiter.allow(f"slots:{slug}:{client_ip(request)}"):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Trop de demandes, réessayez plus tard"
        )
    if after is not None and not BOOKABLE_YEAR_MIN <= after.year <= BOOKABLE_YEAR_MAX:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=_INVALID_REQUEST)
    assistant = public_assistant_or_404(db, slug)
    offer = await ai_assistant_calendar_service.offer(db, assistant, after=after)
    if offer.slots is not None and offer.settings is not None:
        return AiAssistantAppointmentSlotsResponse(
            mode=offer.mode,
            max_chosen=1,
            times=[AiAssistantAppointmentTime(start=slot.start, end=slot.end) for slot in offer.slots.slots],
            has_more=offer.slots.has_more,
            types=list(offer.settings.appointment_types),
            duration_minutes=offer.settings.duration_minutes,
        )
    return AiAssistantAppointmentSlotsResponse(
        mode=offer.mode,
        days=[AiAssistantAppointmentDay(date=item.day, periods=list(item.periods)) for item in offer.days],
        max_chosen=AiAssistantAppointmentSlots.MAX_CHOSEN,
    )


def _slot_refusal(code: AiAssistantWidgetRefusalCode, error: Exception) -> HTTPException:
    """A 409 carrying the refusal's code and its sentence."""
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=AiAssistantRefusal(code=code, message=str(error)).model_dump(mode="json"),
    )


@router.post("/public/{slug}/lead", response_model=AiAssistantLeadResponse, status_code=status.HTTP_201_CREATED)
async def submit_assistant_lead(
    slug: str,
    payload: AiAssistantLeadRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> AiAssistantLeadResponse:
    """Record the request a visitor left through the assistant; typing and announcing run in the background."""
    if not assistant_lead_limiter.allow(f"{slug}:{client_ip(request)}"):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Trop de demandes, réessayez plus tard"
        )
    assistant = public_assistant_or_404(db, slug)
    if not payload.name.strip() or not payload.contact.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Name and contact are required")
    if not VisitorContact.is_reachable(payload.contact):
        language = AiAssistantWidgetLanguage.from_code(payload.language) or AiAssistantWidgetLanguage.FR
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=_UNREACHABLE_CONTACT[language])
    if payload.booking is not None and payload.internal:
        # A test visit is never announced: booking silently in a client's agenda (and texting the visitor) would be
        # an abuse path. The operator tests a real booking on their own test assistant, without « ?internal=1 ».
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=_TEST_BOOKING_REFUSED)

    try:
        captured, _created = ai_assistant_request_service.capture(
            db,
            assistant=assistant,
            name=payload.name,
            contact=payload.contact,
            need=payload.need,
            language=payload.language,
            session_id=payload.session_id,
            is_test=payload.internal,
            appointment_slots=[AppointmentSlot(day=slot.date, period=slot.period) for slot in payload.slots],
        )
    except SlotNoLongerOffered as exc:
        db.rollback()
        raise _slot_refusal(AiAssistantWidgetRefusalCode.SLOT_WITHDRAWN, exc) from exc
    except AppointmentRefused as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except ValueError as exc:
        db.rollback()
        logger.warning("Assistant request of slug %s refused: %s", slug, exc)
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=_INVALID_REQUEST) from exc
    except Exception as exc:
        # Losing the durable row must not swallow the strongest signal — still notify the owner.
        db.rollback()
        # No traceback: a database error would quote the visitor's details in the log.
        logger.warning("assistant request persist failed (slug=%s, %s)", slug, type(exc).__name__)
        if not payload.internal:
            await receptionist_notifications.notify_assistant_lead(
                db,
                user_id=assistant.user_id,
                prospect_id=assistant.prospect_id,
                fallback_name=assistant.business_name,
                lead_name=payload.name.strip(),
                need=payload.need or "",
            )
        return AiAssistantLeadResponse(ok=True)

    booked_start: datetime | None = None
    channel: AiAssistantVisitorChannel | None = None
    if payload.booking is not None:
        try:
            outcome = await ai_assistant_calendar_booking.book_request(
                db, assistant, captured, start=payload.booking.start, type_label=payload.booking.type
            )
        except SlotTakenError as exc:
            raise _slot_refusal(AiAssistantWidgetRefusalCode.SLOT_TAKEN, exc) from exc
        except SlotNoLongerOffered as exc:
            raise _slot_refusal(AiAssistantWidgetRefusalCode.SLOT_WITHDRAWN, exc) from exc
        except AppointmentRefused as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
        except (ValueError, OverflowError) as exc:
            logger.warning("Booking of slug %s refused: %s", slug, exc)
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=_INVALID_REQUEST) from exc
        if outcome.appointment is not None:
            ai_assistant_appointment_notices.schedule_confirmation(outcome.appointment.id)
            booked_start = OpeningHoursCalendar.to_business_time(outcome.appointment.starts_at)
            if outcome.appointment.visitor_phone_e164:
                channel = AiAssistantVisitorChannel.SMS
            elif outcome.appointment.visitor_email:
                channel = AiAssistantVisitorChannel.EMAIL

    ai_assistant_request_follow_up.schedule_follow_up(captured.id)
    return AiAssistantLeadResponse(ok=True, booked_start=booked_start, confirmation_channel=channel)


# Room for the multipart envelope and the three text fields around the photo itself.
_PHOTO_REQUEST_MAX_BYTES = MAX_PHOTO_BYTES + 64 * 1024
_PHOTO_MAX_MEGABYTES = MAX_PHOTO_BYTES // (1024 * 1024)


def _photo_language(raw_language: object) -> str | None:
    """The widget language of a photo's form field (« lu » read as « lb »), any other code as sent, bounded."""
    if not isinstance(raw_language, str) or not raw_language.strip():
        return None
    language = AiAssistantWidgetLanguage.from_code(raw_language)
    return language.value if language is not None else raw_language.strip()[:8]


def _photo_rejection_status(reason: AiAssistantPhotoRejection) -> int:
    """HTTP status of a refused photo."""
    if reason is AiAssistantPhotoRejection.TOO_LARGE:
        return status.HTTP_413_CONTENT_TOO_LARGE
    if reason is AiAssistantPhotoRejection.UNREADABLE:
        return status.HTTP_415_UNSUPPORTED_MEDIA_TYPE
    if reason is AiAssistantPhotoRejection.QUOTA:
        return status.HTTP_409_CONFLICT
    return status.HTTP_503_SERVICE_UNAVAILABLE


@router.post("/public/{slug}/photo", response_model=AiAssistantPhotoResponse, status_code=status.HTTP_201_CREATED)
async def submit_assistant_photo(
    slug: str,
    request: Request,
    db: Session = Depends(get_db),
) -> AiAssistantPhotoResponse:
    """A photo for a quote (multipart ``file``, ``session_id``, ``language``, ``internal``): stored,
    described by the vision model (never a price), kept for the visitor's request.

    The form is parsed by hand, after the rate limit and the declared size are checked: a public
    upload must never write an unbounded body to disk first.
    """
    if not assistant_photo_limiter.allow(f"{slug}:{client_ip(request)}"):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Trop de photos, réessayez plus tard")
    require_declared_length(
        request,
        max_bytes=_PHOTO_REQUEST_MAX_BYTES,
        unknown_detail="Taille de la photo inconnue",
        too_large_detail=f"Photo trop lourde ({_PHOTO_MAX_MEGABYTES} Mo maximum).",
    )
    assistant = public_assistant_or_404(db, slug)
    if not r2_storage.is_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Envoi de photo indisponible pour le moment"
        )
    form = await request.form(max_files=1, max_fields=3)
    try:
        upload = form.get("file")
        raw_session = form.get("session_id")
        raw_language = form.get("language")
        raw_internal = form.get("internal")
        session_id = raw_session.strip()[:SESSION_ID_MAX_CHARS] if isinstance(raw_session, str) else ""
        if not isinstance(upload, StarletteUploadFile) or not session_id:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Photo ou session manquante")
        data = await upload.read(MAX_PHOTO_BYTES + 1)
    finally:
        await form.close()
    try:
        photo = await ai_assistant_photo_service.receive(
            db,
            assistant=assistant,
            data=data,
            session_id=session_id,
            language=_photo_language(raw_language),
            is_test=isinstance(raw_internal, str) and raw_internal.strip().lower() in {"true", "1"},
        )
    except PhotoRejectedError as exc:
        raise HTTPException(status_code=_photo_rejection_status(exc.reason), detail=exc.message) from exc
    # A photo sent after the contact details joins the request already left in this visit.
    if photo.relevant is not False:
        ai_assistant_request_service.attach_late_photos(db, assistant_id=assistant.id, session_id=session_id)
    kept = ai_assistant_photo_service.kept_count(db, assistant.id, session_id)
    need = " — ".join(part for part in (photo.object_label, photo.damage) if part) or None
    return AiAssistantPhotoResponse(
        accepted=photo.relevant is not False,
        reply=photo.reply or "",
        need=need,
        remaining=max(MAX_PHOTOS_PER_SESSION - kept, 0),
    )


@router.post("/public/{slug}/installed", status_code=status.HTTP_204_NO_CONTENT)
async def report_assistant_installation(
    slug: str, payload: AiAssistantInstalledPing, request: Request, db: Session = Depends(get_db)
) -> None:
    """The loader saw itself on a website: remember where, so the business and the operator know the line is in."""
    if not assistant_lead_limiter.allow(f"installed:{slug}:{client_ip(request)}"):
        return
    assistant = ai_assistant_service.get_public_by_slug(db, slug)
    if not assistant:
        return  # Unknown or inactive slug: ignore, like the interest beacon.
    ai_assistant_installation_service.record(db, assistant, payload.host)


@router.post("/public/{slug}/interest", status_code=status.HTTP_204_NO_CONTENT)
async def submit_assistant_interest(
    slug: str,
    payload: AiAssistantInterestRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> None:
    """The prospect raised their hand on the assistant sales page — notify the owner (hot lead)."""
    if not assistant_lead_limiter.allow(f"interest:{slug}:{client_ip(request)}"):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Trop de demandes, réessayez plus tard"
        )
    assistant = ai_assistant_service.get_public_by_slug(db, slug)
    if not assistant:
        return  # Unknown or inactive slug: ignore, like the public demo-events beacon.
    await receptionist_notifications.notify_assistant_interest(
        db,
        user_id=assistant.user_id,
        prospect_id=assistant.prospect_id,
        fallback_name=assistant.business_name,
        message=(payload.message or "").strip(),
    )
