"""Tests for the AI assistant knowledge base and system prompt builder."""

from datetime import datetime

from devleadhunter_receptionist.services.knowledge_builder import ai_assistant_knowledge_builder

_ENRICHMENT = {
    "logo_url": "https://cdn/logo.png",
    "rating": 4.9,
    "reviews_count": 128,
    "description": "  Agence   immobilière  de référence.  ",
    "reviews": [
        {"text": "Super accompagnement ! … Plus", "author": "Marie D.", "rating": 5},
        {"text": "   ", "author": "Vide"},
        {"not_a_dict": True},
    ],
    "opening_hours": [
        {"day": "lundi", "hours": "09:00–18:30"},
        {"day": "samedi (Assomption)", "hours": "10:00–16:00"},
        {"day": "Note", "hours": "Les horaires peuvent varier"},
    ],
    "services": ["Vente", "vente", "  Location  ", 123, "Estimation"],
    "social_links": {"facebook": "https://fb.example", "instagram": ""},
}


def test_build_knowledge_shapes_and_cleans_enrichment() -> None:
    """build_knowledge maps every enrichment field, cleaning and de-duplicating along the way."""
    kb = ai_assistant_knowledge_builder.build_knowledge(
        business_name="LUMA Immobilier",
        city="Luxembourg",
        address="12 Avenue de la Liberté",
        phone="+352 27 86 41 20",
        email="bonjour@luma-immo.lu",
        enrichment=_ENRICHMENT,
    )

    assert kb["identity"]["business_name"] == "LUMA Immobilier"
    assert kb["identity"]["city"] == "Luxembourg"
    assert kb["identity"]["description"] == "Agence immobilière de référence."
    assert kb["rating"] == {"value": "4,9/5", "count": "128"}

    days = [row["day"] for row in kb["opening_hours"]]
    assert "lundi" in days and "samedi" in days
    assert "Note" not in days

    assert kb["services"] == ["Vente", "Location", "Estimation"]

    assert len(kb["reviews"]) == 1
    assert "… Plus" not in kb["reviews"][0]["text"]
    assert kb["reviews"][0]["author"] == "Marie D."

    assert kb["social"] == {"facebook": "https://fb.example"}


def test_build_knowledge_without_enrichment_is_safe() -> None:
    """Without enrichment the knowledge base is minimal but never crashes."""
    kb = ai_assistant_knowledge_builder.build_knowledge(business_name="Cabinet Meyer", enrichment=None)

    assert kb["identity"]["business_name"] == "Cabinet Meyer"
    assert kb["rating"] is None
    assert kb["services"] == []
    assert kb["reviews"] == []
    assert kb["opening_hours"] == []


def test_render_system_prompt_grounds_on_knowledge() -> None:
    """The system prompt names the persona, states the grounding rule and injects the real data."""
    kb = ai_assistant_knowledge_builder.build_knowledge(
        business_name="LUMA Immobilier", city="Luxembourg", enrichment=_ENRICHMENT
    )
    prompt = ai_assistant_knowledge_builder.render_system_prompt(
        kb, assistant_name="Sofia", languages=["fr", "en", "de"], tone="chaleureux et direct"
    )

    assert "Sofia" in prompt
    assert "LUMA Immobilier" in prompt
    assert "N'invente JAMAIS" in prompt
    assert "français, anglais, allemand" in prompt
    assert "4,9/5" in prompt
    assert "Vente" in prompt
    assert "chaleureux et direct" in prompt


def test_render_system_prompt_forbids_sending_and_markdown_links() -> None:
    """The prompt says the assistant sends nothing itself and never writes a web address as a Markdown link."""
    kb = ai_assistant_knowledge_builder.build_knowledge(business_name="Cabinet Meyer", enrichment=None)
    prompt = ai_assistant_knowledge_builder.render_system_prompt(kb, assistant_name="Léa")

    assert "Tu n'envoies jamais rien toi-même" in prompt
    assert "jamais au format Markdown" in prompt
    assert "propose que Cabinet Meyer rappelle" in prompt


def test_render_system_prompt_writes_a_web_address_whole_with_https() -> None:
    """The prompt asks for « https:// » in front of an address the business's pages write without it."""
    kb = ai_assistant_knowledge_builder.build_knowledge(business_name="Cabinet Meyer", enrichment=None)
    prompt = ai_assistant_knowledge_builder.render_system_prompt(kb, assistant_name="Léa")

    assert "écris-la en entier dans ta réponse, avec « https:// » devant même là où les informations" in prompt


def test_render_system_prompt_forbids_placeholder_details_and_a_callback_date() -> None:
    """The prompt never lets the assistant note details not given yet, nor set the day of the callback itself."""
    kb = ai_assistant_knowledge_builder.build_knowledge(business_name="Cabinet Meyer", enrichment=None)
    prompt = ai_assistant_knowledge_builder.render_system_prompt(kb, assistant_name="Léa")

    assert "il ne les a pas données : ne le remercie pas, ne confirme aucun rappel" in prompt
    assert "pas de récapitulatif à trous (« [à compléter] »)" in prompt
    assert "Ne fixe jamais toi-même le moment du rappel, jamais « demain »" in prompt


def test_render_system_prompt_forbids_passing_on_a_request_before_the_visitor_gave_a_contact() -> None:
    """Without a phone the business can dial or an email, the prompt forbids passing the request on or a call back."""
    kb = ai_assistant_knowledge_builder.build_knowledge(business_name="Cabinet Meyer", enrichment=None)
    without_contact = ai_assistant_knowledge_builder.render_system_prompt(
        kb, assistant_name="Léa", has_visitor_contact=False
    )
    with_contact = ai_assistant_knowledge_builder.render_system_prompt(kb, assistant_name="Léa")

    assert "Ce visiteur ne t'a encore donné ni numéro de téléphone complet ni adresse e-mail" in without_contact
    assert "ne lui confirme aucun rappel et n'annonce aucun délai" in without_contact
    assert "Ce visiteur ne t'a encore donné" not in with_contact
    assert without_contact.rstrip().endswith("2 ou 3 suggestions qui suivent exactement ce que tu viens de dire.")


def test_render_system_prompt_asks_again_for_a_number_written_without_its_country_code() -> None:
    """Before a usable contact, a number without its country code is asked again in full, or an email instead."""
    kb = ai_assistant_knowledge_builder.build_knowledge(business_name="Cabinet Meyer", enrichment=None)
    prompt = ai_assistant_knowledge_builder.render_system_prompt(kb, assistant_name="Léa", has_visitor_contact=False)

    assert "demande-lui de l'écrire en entier avec l'indicatif de son pays" in prompt


def test_render_system_prompt_offers_a_phone_or_an_email_from_the_first_ask() -> None:
    """The first time the assistant asks for a way to reach the visitor, it offers a phone or an email."""
    kb = ai_assistant_knowledge_builder.build_knowledge(business_name="Cabinet Meyer", enrichment=None)
    prompt = ai_assistant_knowledge_builder.render_system_prompt(kb, assistant_name="Léa")

    assert "propose toujours les deux dès ta première demande, jamais le téléphone seul" in prompt
    assert "« Je vous écoute : votre prénom, et votre numéro de téléphone ou votre adresse e-mail ? »" in prompt
    assert "votre prénom et votre numéro ? »" not in prompt


def test_render_system_prompt_never_says_an_urgency_is_passed_on_before_a_contact() -> None:
    """An urgency asks for a phone or an email first, and is never said to be passed on before."""
    kb = ai_assistant_knowledge_builder.build_knowledge(business_name="Cabinet Meyer", enrichment=None)
    prompt = ai_assistant_knowledge_builder.render_system_prompt(kb, assistant_name="Léa")

    assert "son prénom et son numéro de téléphone ou, s'il préfère, son adresse e-mail" in prompt
    assert "Tant qu'il n'a pas donné ces coordonnées, ne dis pas que sa demande est transmise" in prompt
    assert "que tu transmets sa demande en urgence" not in prompt


def test_render_system_prompt_never_guesses_the_visitor_trade_or_need() -> None:
    """What the visitor did not write (their trade, their need) is asked, never guessed."""
    kb = ai_assistant_knowledge_builder.build_knowledge(business_name="Cabinet Meyer", enrichment=None)
    prompt = ai_assistant_knowledge_builder.render_system_prompt(kb, assistant_name="Léa")

    assert "Ne devine jamais qui est le visiteur ni ce qu'il veut : ni son métier" in prompt


def test_render_system_prompt_files_no_off_topic_question_as_missing_information() -> None:
    """A question unrelated to the business gets no « §MANQUE: » line, only a reminder of what the assistant answers."""
    kb = ai_assistant_knowledge_builder.build_knowledge(business_name="Cabinet Meyer", enrichment=None)
    prompt = ai_assistant_knowledge_builder.render_system_prompt(kb, assistant_name="Léa")

    assert "sans rapport avec Cabinet Meyer ni avec ce qu'elle fait" in prompt
    assert "pas de ligne §MANQUE, dis simplement que tu réponds aux questions sur Cabinet Meyer." in prompt


def test_render_system_prompt_flags_missing_hours() -> None:
    """With no opening hours the prompt tells the assistant to offer a callback instead of inventing them."""
    kb = ai_assistant_knowledge_builder.build_knowledge(business_name="Cabinet Meyer", enrichment=None)
    prompt = ai_assistant_knowledge_builder.render_system_prompt(kb, assistant_name="Léa")

    assert "non communiqués" in prompt


def test_render_system_prompt_states_the_business_date_and_time() -> None:
    """The prompt carries the current local date and time, tied to the hours, so « ouvert aujourd'hui ? » is answered."""
    kb = ai_assistant_knowledge_builder.build_knowledge(business_name="Cabinet Meyer", enrichment=_ENRICHMENT)
    prompt = ai_assistant_knowledge_builder.render_system_prompt(
        kb, assistant_name="Sofia", now=datetime(2026, 9, 24, 14, 5)
    )

    assert "AUJOURD'HUI : jeudi 24 septembre 2026, il est 14:05" in prompt
    assert prompt.index("AUJOURD'HUI") < prompt.index("HORAIRES :")


def test_render_system_prompt_defaults_to_the_current_date() -> None:
    """Without an explicit clock the prompt still states today's date."""
    kb = ai_assistant_knowledge_builder.build_knowledge(business_name="Cabinet Meyer", enrichment=None)
    prompt = ai_assistant_knowledge_builder.render_system_prompt(kb, assistant_name="Sofia")

    assert "AUJOURD'HUI : " in prompt
    assert str(datetime.now().year) in prompt


def test_render_system_prompt_forbids_implying_absent_services() -> None:
    """The assistant may not commit the business to a service the knowledge base does not list."""
    kb = ai_assistant_knowledge_builder.build_knowledge(business_name="Tasty Korea", enrichment=None)
    prompt = ai_assistant_knowledge_builder.render_system_prompt(kb, assistant_name="Sofia")

    assert "Ne laisse JAMAIS entendre qu'un service absent" in prompt
    assert "livraison" in prompt
    assert "tu ne t'engages à rien à la place de l'entreprise" in prompt


def test_render_system_prompt_agrees_with_the_persona_gender() -> None:
    """The persona's wording follows its first name: feminine for Sofia, masculine for Marc."""
    kb = ai_assistant_knowledge_builder.build_knowledge(business_name="Cabinet Meyer", enrichment=None)
    sofia = ai_assistant_knowledge_builder.render_system_prompt(kb, assistant_name="Sofia")
    marc = ai_assistant_knowledge_builder.render_system_prompt(kb, assistant_name="Marc")

    assert "Tu es Sofia, la réceptionniste IA de Cabinet Meyer" in sofia
    assert "dis simplement que tu es la réceptionniste IA de Cabinet Meyer" in sofia
    assert "Tu parles de toi au féminin" in sofia
    assert "chaleureuse, humaine et confiante" in sofia
    assert "Tu es Marc, le réceptionniste IA de Cabinet Meyer" in marc
    assert "Tu parles de toi au masculin" in marc
    assert "chaleureux, humain et confiant" in marc
