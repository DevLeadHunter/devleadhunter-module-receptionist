"""
Contact details a visitor types straight into the chat (« rappelez-moi au 06 12 34 56 78 ») become the
conversation's request, exactly as the contact form would have made it.

What counts as a phone number or an email is the form's rule (``VisitorContact``). A message holds other figures
too, so a phone must also be written to be dialled: an international prefix, a leading zero (France, Belgium,
Switzerland) or a Luxembourg mobile; dates, hours and the business's own contact details are never taken. The
request is the session's one: the form sent later updates it instead of adding a second.

A number written in answer to a question asking for a phone or an email, that cannot be dialled as it stands (no
country code, a pair missing), is not lost: it is filed « numéro à vérifier ». The widget does not confirm it, the
assistant asks for it in full or for an email, and the request is announced by the runner a few minutes later, so a
number completed meanwhile is the one announced.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import ClassVar

from sqlalchemy.orm import Session

from devleadhunter_receptionist.models.ai_assistant import AiAssistant
from devleadhunter_receptionist.models.ai_assistant_request import AiAssistantRequest
from devleadhunter_receptionist.services.request_follow_up import ai_assistant_request_follow_up
from devleadhunter_receptionist.services.request_service import ai_assistant_request_service
from devleadhunter_receptionist.services.visitor_contact import VisitorContact

# 8 to 15 digits with the separators people type, « + » or « 00 » before them or not (the widget reads the same).
_PHONES_IN_TEXT = re.compile(r"(?:\+|00)?\d(?:[\s.()/-]*\d){7,14}")
_EMAILS_IN_TEXT = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]{2,}")
# Dates of three groups (« 06.12.34.56.78 » is a phone) and hours whose « h » ends the word (« 14h », « 9 h 30 »).
_DATES_AND_HOURS = re.compile(
    r"(?<![\d/.-])\d{1,2}([/.-])\d{1,2}\1\d{2,4}(?![/.-]?\d)|\b\d{1,2}\s?h(?![^\W\d_])(?:\s?\d{2}\b)?|\b\d{1,2}:\d{2}\b",
    re.IGNORECASE,
)
_TRAILING_PUNCTUATION = ".,;:!?)»\"'"
# The significant digits of a number, whatever prefix it was written with (« +33 6… » and « 06… » are one number).
_SIGNIFICANT_DIGITS = 9
_DIGIT_RIGHT_BEFORE = re.compile(r"\d[\s.()/-]*$")
_DIGIT_RIGHT_AFTER = re.compile(r"[\s.()/-]*\d")
_UNVERIFIED_PHONE_MAX_DIGITS = 12
_PHONE_OR_EMAIL_WORDS = re.compile(
    r"\bt[ée]l[ée](?:ph|f)|\bt[ée]l\b|phone|\bportable\b|\bmobile?\b|\bmobiel|mobilnummer|\bgsm\b|\bhandy|"
    r"rufnummer|whats\s?app|\be-?mail|\bmail\b|\bcourriel|\bcoordonn[ée]es\b|\bcontact details\b|"
    r"\bcontactgegevens\b|\bkontaktdaten\b",
    re.IGNORECASE,
)
_NUMBER_WORDS = re.compile(r"\bnum[ée]ros?\b|\bnumbers?\b|\bnummer\b", re.IGNORECASE)
_IDENTIFIER_NOUNS = (
    r"commande|devis|client|compte|contrat|dossier|facture|sinistre|r[ée]servation|colis|suivi|ticket|police|"
    r"r[ée]f[ée]rence|r[ée]f|order|quote|claim|customer|account|policy|invoice|booking|reservation|tracking|"
    r"bestel(?:ling)?|klant|factuur|offerte|polis|reserverings?|auftrags?|kunden|rechnungs?|angebots?|vertrags?|"
    r"schadens?|versicherungs?|bestell(?:ungs)?|buchungs?|sendungs?"
)
_IDENTIFIER_NUMBERS = re.compile(
    rf"\b(?:{_IDENTIFIER_NOUNS})[\s:#-]*(?:n[°º]|nr|no|num[ée]ro|number|nummer)?\.?[\s:#]*\d"
    rf"|\b(?:num[ée]ro|n[°º]|number)s?\s+(?:de\s+|d'|du\s+|of\s+)?(?:(?:mon|ma|votre|my|your|the)\s+)?"
    rf"(?:{_IDENTIFIER_NOUNS})\b"
    rf"|\b(?:{_IDENTIFIER_NOUNS})-?(?:nummer|nr)\b"
    r"|\bsir[eè]n|\bsiret|\btva\b|\biban\b|\bnir\b|\bs[ée]curit[ée] sociale|\bs[ée]cu\b",
    re.IGNORECASE,
)
_LAST_DAY_OF_MONTH = 31
_LAST_MONTH = 12


@dataclass(frozen=True)
class CapturedChatContact:
    """The request a chat message filled, with the name and contact it now carries."""

    request: AiAssistantRequest
    name: str
    contact: str
    is_unverified_phone: bool = False


class AiAssistantChatContactCapture:
    """Reads a visitor's phone number or email in their chat message and files it as the session's request."""

    FALLBACK_NAME: ClassVar[str] = "Visiteur"
    UNVERIFIED_PHONE_NOTE: ClassVar[str] = "numéro à vérifier"

    @classmethod
    def contact_in(cls, text: str, *, business_contacts: tuple[str, ...] = ()) -> str | None:
        """
        The last phone number or email address a visitor's message holds, when it can be theirs.

        Args:
            text: The visitor's message.
            business_contacts: The business's own phone numbers and emails, never taken for the visitor's.

        Returns:
            The contact as typed (trimmed), or None.
        """
        found: str | None = None
        found_at = -1
        for match in _EMAILS_IN_TEXT.finditer(text):
            email = match.group(0).rstrip(_TRAILING_PUNCTUATION)
            is_visitor_email = VisitorContact.is_email(email) and not cls._is_business(email, business_contacts)
            if match.start() > found_at and is_visitor_email:
                found, found_at = email, match.start()
        figures = cls._blank_dates_and_hours(text)
        for match in _PHONES_IN_TEXT.finditer(figures):
            phone = match.group(0).strip()
            is_visitor_phone = cls._is_written_to_be_dialled(phone) and not cls._is_business(phone, business_contacts)
            if match.start() > found_at and is_visitor_phone:
                found, found_at = phone, match.start()
        return found

    @classmethod
    def find_unverified_phone(cls, text: str, *, business_contacts: tuple[str, ...] = ()) -> str | None:
        """
        Find the last number of 8 to 12 digits a message holds that cannot be dialled as it stands (« 34 12 34 56 »).

        Args:
            text: The visitor's message.
            business_contacts: The business's own phone numbers and emails, never taken for the visitor's.

        Returns:
            The number as typed (trimmed), or None. A number that can be dialled (``contact_in`` reads it), a date,
            an hour, years (« 2025-2026 ») and longer runs of digits (a social security number, a card, an IBAN) are
            never returned.
        """
        found: str | None = None
        figures = cls._blank_dates_and_hours(text)
        for match in _PHONES_IN_TEXT.finditer(figures):
            phone = match.group(0).strip()
            is_cut_from_longer_digits = (
                _DIGIT_RIGHT_BEFORE.search(figures[: match.start()]) is not None
                or _DIGIT_RIGHT_AFTER.match(figures, match.end()) is not None
            )
            if (
                len(re.sub(r"\D", "", phone)) > _UNVERIFIED_PHONE_MAX_DIGITS
                or cls._is_written_to_be_dialled(phone)
                or is_cut_from_longer_digits
                or cls._is_date_or_years(phone)
                or cls._is_business(phone, business_contacts)
            ):
                continue
            found = phone
        return found

    @classmethod
    def mask_contacts(cls, text: str) -> str:
        """Replace the emails and the runs of 8 digits or more a message holds with « … », its dates and years kept."""
        masked = _EMAILS_IN_TEXT.sub("…", text)
        figures = cls._blank_dates_and_hours(masked)
        for number in reversed(list(_PHONES_IN_TEXT.finditer(figures))):
            if not cls._is_date_or_years(number.group(0)):
                masked = f"{masked[: number.start()]}…{masked[number.end() :]}"
        return masked

    def capture(
        self,
        db: Session,
        *,
        assistant: AiAssistant,
        session_id: str | None,
        language: str | None,
        visitor_message: str,
        visitor_name: str | None,
        is_test: bool,
        is_past_daily_cap: bool,
        previous_reply: str | None = None,
    ) -> CapturedChatContact | None:
        """
        File the contact a visitor typed in the chat as the session's request (created, or updated like the form).

        The background follow-up (typing, summary, announcement) is scheduled only for a request this call created,
        or whose number « à vérifier » it completes.

        Args:
            db: Active database session (committed).
            assistant: The assistant the visitor talks to.
            session_id: The widget session; without one nothing is filed (each turn would open a new request).
            language: The widget language.
            visitor_message: The visitor's latest message.
            visitor_name: The name the widget read in the conversation, when it read one.
            is_test: The operator testing (``?internal=1``): recorded, never announced.
            is_past_daily_cap: The turn is past the assistant's daily cap: the request is filed without its follow-up.
            previous_reply: The assistant's reply the message answers, which may have asked for a way to reach them.

        Returns:
            The filed request, or None when the message holds no contact of the visitor.
        """
        session = (session_id or "").strip()
        if not session:
            return None
        business_contacts = self._business_contacts(assistant)
        contact = self.contact_in(visitor_message, business_contacts=business_contacts)
        is_unverified_phone = contact is None
        if contact is None:
            if not self._is_answer_to_contact_question(visitor_message, previous_reply):
                return None
            unverified_phone = self.find_unverified_phone(visitor_message, business_contacts=business_contacts)
            if unverified_phone is None:
                return None
            contact = f"{unverified_phone} ({self.UNVERIFIED_PHONE_NOTE})"
        open_request = ai_assistant_request_service.find_open_request(db, assistant_id=assistant.id, session_id=session)
        contact_before = open_request.contact if open_request is not None else None
        if is_unverified_phone and contact_before is not None and VisitorContact.is_reachable(contact_before):
            return None
        request, created = ai_assistant_request_service.capture(
            db,
            assistant=assistant,
            name=self._name(db, assistant_id=assistant.id, session_id=session, visitor_name=visitor_name),
            contact=contact,
            need=None,
            language=language,
            session_id=session,
            is_test=is_test,
        )
        is_completing_unverified_phone = (
            not created
            and contact_before is not None
            and not VisitorContact.is_reachable(contact_before)
            and request.owner_notified_at is None
        )
        if not is_unverified_phone and (created or is_completing_unverified_phone) and not is_past_daily_cap:
            ai_assistant_request_follow_up.schedule_follow_up(request.id)
        return CapturedChatContact(
            request=request, name=request.name, contact=request.contact, is_unverified_phone=is_unverified_phone
        )

    def has_visitor_contact(
        self, db: Session, *, assistant: AiAssistant, session_id: str | None, visitor_messages: list[str]
    ) -> bool:
        """
        Whether the visitor already gave a way to reach them, so the assistant may say their request is passed on.

        Args:
            db: Active database session.
            assistant: The assistant the visitor talks to.
            session_id: The widget session, whose request the contact form or an earlier turn may have filed.
            visitor_messages: The visitor's messages of the conversation, the latest included.

        Returns:
            True when one message holds a phone number or an email of theirs (never the business's own), or when
            their session already filed a request the business can act on.
        """
        business_contacts = self._business_contacts(assistant)

        if any(self.contact_in(message, business_contacts=business_contacts) for message in visitor_messages):
            return True
        session = (session_id or "").strip()

        if not session:
            return False
        session_contacts: list[tuple[str]] = (
            db.query(AiAssistantRequest.contact)
            .filter(AiAssistantRequest.assistant_id == assistant.id, AiAssistantRequest.session_id == session)
            .all()
        )
        return any(VisitorContact.is_reachable(contact) for (contact,) in session_contacts)

    @staticmethod
    def _blank_dates_and_hours(text: str) -> str:
        """Blank a message's dates and hours in place, so the positions of what is left stay the message's own."""
        return _DATES_AND_HOURS.sub(lambda date_or_hour: " " * len(date_or_hour.group(0)), text)

    @staticmethod
    def _is_answer_to_contact_question(visitor_message: str, previous_reply: str | None) -> bool:
        """Whether a message answers a reply asking for a phone or an email, and names no order or quote number."""
        if previous_reply is None or _IDENTIFIER_NUMBERS.search(visitor_message):
            return False
        if _PHONE_OR_EMAIL_WORDS.search(previous_reply):
            return True
        return _NUMBER_WORDS.search(previous_reply) is not None and _IDENTIFIER_NUMBERS.search(previous_reply) is None

    @staticmethod
    def _is_date_or_years(number: str) -> bool:
        """Whether a run of digits reads as years (« 2025 2026 ») or a date written with spaces (« 15 12 2026 »)."""
        groups = re.findall(r"\d+", number)
        if all(len(group) == 4 and group.startswith(("19", "20")) for group in groups):
            return True
        if len(groups) != 3:
            return False
        day, month, year = groups
        return (
            len(day) <= 2
            and len(month) <= 2
            and 1 <= int(day) <= _LAST_DAY_OF_MONTH
            and 1 <= int(month) <= _LAST_MONTH
            and len(year) == 4
            and year.startswith(("19", "20"))
        )

    @classmethod
    def _name(cls, db: Session, *, assistant_id: int, session_id: str, visitor_name: str | None) -> str:
        """The name the visitor gave in the chat, else the one their session's last request carries."""
        given = " ".join((visitor_name or "").split())
        if given:
            return given
        previous: str | None = (
            db.query(AiAssistantRequest.name)
            .filter(AiAssistantRequest.assistant_id == assistant_id, AiAssistantRequest.session_id == session_id)
            .order_by(AiAssistantRequest.id.desc())
            .limit(1)
            .scalar()
        )
        return previous or cls.FALLBACK_NAME

    @staticmethod
    def _business_contacts(assistant: AiAssistant) -> tuple[str, ...]:
        """The business's own phone numbers and emails: its listing's, and the ones set on the assistant."""
        identity = (assistant.knowledge_json or {}).get("identity")
        identity = identity if isinstance(identity, dict) else {}
        candidates = (assistant.phone, assistant.email, identity.get("phone"), identity.get("email"))
        return tuple(value for value in candidates if isinstance(value, str) and value.strip())

    @staticmethod
    def _is_written_to_be_dialled(phone: str) -> bool:
        """A phone of the form's rule that starts like one: « + », « 00 », a trunk « 0 », or a Luxembourg mobile."""
        if not VisitorContact.is_phone(phone):
            return False
        digits = re.sub(r"\D", "", phone)
        is_luxembourg_mobile = len(digits) == _SIGNIFICANT_DIGITS and digits.startswith("6")
        return phone.startswith("+") or digits.startswith("0") or is_luxembourg_mobile

    @staticmethod
    def _is_business(contact: str, business_contacts: tuple[str, ...]) -> bool:
        """Whether a contact is one of the business's own (a phone compared on its significant digits)."""
        if VisitorContact.is_email(contact):
            return any(contact.strip().lower() == known.strip().lower() for known in business_contacts)
        digits = re.sub(r"\D", "", contact)[-_SIGNIFICANT_DIGITS:]
        return any(
            not VisitorContact.is_email(known) and re.sub(r"\D", "", known)[-_SIGNIFICANT_DIGITS:] == digits
            for known in business_contacts
        )


ai_assistant_chat_contact_capture = AiAssistantChatContactCapture()
