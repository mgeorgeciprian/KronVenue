"""Buyer details at checkout: the check shared by every checkout handler, and the texts for it (i18n prefix 'buyer.').

The rules themselves live in kronvenue.validation (pure functions); the browser has the same rules in
kronvenue/web/static/validate.js. This module only decides which fields a checkout needs and in which order they are
checked (name, email, phone: the order of the form, so the first error is the first field the buyer sees).

Name, email and phone are personal data. They are stored on the order and shown to the venue that owns the event
(GET /api/events/{id}/attendees) and to nobody else.
"""
from __future__ import annotations

from . import i18n, validation

# Messages for every validation code: 'buyer.err_<code>'. The API sends the sentence in the request's language; the
# browser scripts read the same keys from /static/i18n.js.
_ERR_RO = {
    "buyer.err_email_required": "Introdu adresa de email.",
    "buyer.err_email_invalid": "Adresa de email nu pare corectă. Verific-o.",
    "buyer.err_email_too_long": "Adresa de email este prea lungă: cel mult 64 de caractere înainte de @, 63 într-o parte a domeniului, 254 în total.",
    "buyer.err_email_disposable": "Folosește o adresă de email permanentă, nu una temporară.",
    "buyer.err_phone_required": "Introdu numărul de telefon.",
    "buyer.err_phone_invalid": "Numărul de telefon nu pare corect. Exemplu: 0722 123 456.",
    "buyer.err_phone_letters": "Numărul de telefon are doar cifre, fără litere.",
    "buyer.err_phone_too_short": "Numărul de telefon este prea scurt. Un număr românesc are 10 cifre, de exemplu 0722 123 456.",
    "buyer.err_phone_too_long": "Numărul de telefon este prea lung. Un număr românesc are 10 cifre, de exemplu 0722 123 456.",
    "buyer.err_phone_junk": "Acesta nu pare un număr real. Introdu numărul tău de telefon.",
    "buyer.err_name_required": "Introdu numele tău.",
    "buyer.err_name_invalid": "Numele conține caractere nepermise. Folosește litere, spații, cratimă sau apostrof.",
    "buyer.err_name_too_short": "Numele este prea scurt (minim 2 caractere).",
    "buyer.err_name_too_long": "Numele este prea lung (maxim 80 de caractere).",
    "buyer.err_date_required": "Alege data și ora.",
    "buyer.err_date_invalid": "Data sau ora nu există. Verific-o.",
    "buyer.err_date_in_past": "Data trebuie să fie în viitor.",
    "buyer.err_date_too_far": "Data poate fi cel mult peste 2 ani de acum.",
    "buyer.err_date_out_of_range": "Alege un an între 2000 și 2100.",
    "buyer.err_dob_invalid": "Data nașterii nu este validă. Exemplu: 1990-02-28.",
    "buyer.err_dob_in_future": "Data nașterii nu poate fi în viitor.",
    "buyer.err_dob_too_old": "Data nașterii este prea îndepărtată în trecut.",
    "buyer.err_age_below_minimum": "Nu ai vârsta minimă pentru acest eveniment.",
    "buyer.err_require_phone": "require_phone trebuie să fie true sau false.",
}
_ERR_EN = {
    "buyer.err_email_required": "Enter your email address.",
    "buyer.err_email_invalid": "That email address does not look right. Check it.",
    "buyer.err_email_too_long": "That email address is too long: at most 64 characters before the @, 63 in a part of the domain, 254 in all.",
    "buyer.err_email_disposable": "Use a permanent email address, not a temporary one.",
    "buyer.err_phone_required": "Enter your phone number.",
    "buyer.err_phone_invalid": "That phone number does not look right. Example: 0722 123 456.",
    "buyer.err_phone_letters": "A phone number has digits only, no letters.",
    "buyer.err_phone_too_short": "That phone number is too short. A Romanian number has 10 digits, for example 0722 123 456.",
    "buyer.err_phone_too_long": "That phone number is too long. A Romanian number has 10 digits, for example 0722 123 456.",
    "buyer.err_phone_junk": "That does not look like a real number. Enter your own phone number.",
    "buyer.err_name_required": "Enter your name.",
    "buyer.err_name_invalid": "Your name has characters that are not allowed. Use letters, spaces, hyphens or apostrophes.",
    "buyer.err_name_too_short": "The name is too short (2 characters at least).",
    "buyer.err_name_too_long": "The name is too long (80 characters at most).",
    "buyer.err_date_required": "Pick a date and time.",
    "buyer.err_date_invalid": "That date or time does not exist. Check it.",
    "buyer.err_date_in_past": "The date must be in the future.",
    "buyer.err_date_too_far": "The date can be at most 2 years from now.",
    "buyer.err_date_out_of_range": "Pick a year between 2000 and 2100.",
    "buyer.err_dob_invalid": "That date of birth is not valid. Example: 1990-02-28.",
    "buyer.err_dob_in_future": "A date of birth cannot be in the future.",
    "buyer.err_dob_too_old": "That date of birth is too far back.",
    "buyer.err_age_below_minimum": "You do not meet the minimum age for this event.",
    "buyer.err_require_phone": "require_phone must be true or false.",
}

# Form texts (checkout form, wizard) and the "did you mean" prompt.
_UI_RO = {
    "buyer.name_l": "Numele tău", "buyer.name_hint": "Cum te cheamă. Îl vede organizatorul evenimentului.",
    "buyer.phone_l": "Telefon", "buyer.phone_l_opt": "Telefon (opțional)",
    "buyer.phone_hint": "De exemplu 0722 123 456. Organizatorul te sună doar dacă se schimbă ceva.",
    "buyer.privacy": "Numele, emailul și telefonul tău le vede doar organizatorul evenimentului.",
    "buyer.did_you_mean": "Ai vrut să scrii {email}?",
    "buyer.f_require_phone": "Cere numărul de telefon la cumpărare",
    "buyer.f_require_phone_hint": "Recomandat: poți anunța participanții dacă se schimbă ceva. Îl poți opri.",
    "buyer.date_hint": "Cel mult 2 ani de acum încolo.",
}
_UI_EN = {
    "buyer.name_l": "Your name", "buyer.name_hint": "Your full name. The event organiser sees it.",
    "buyer.phone_l": "Phone", "buyer.phone_l_opt": "Phone (optional)",
    "buyer.phone_hint": "For example 0722 123 456. The organiser calls only if something changes.",
    "buyer.privacy": "Only the event organiser sees your name, email and phone.",
    "buyer.did_you_mean": "Did you mean {email}?",
    "buyer.f_require_phone": "Ask buyers for a phone number",
    "buyer.f_require_phone_hint": "Recommended: you can reach attendees if something changes. You can turn it off.",
    "buyer.date_hint": "At most 2 years from now.",
}

# The codes an HTTP endpoint can answer with (checkout: name/email/phone; create event: date). Listed in the OpenAPI file.
API_CODES = (
    "email_required", "email_invalid", "email_too_long", "email_disposable",
    "phone_required", "phone_invalid", "phone_letters", "phone_too_short", "phone_too_long", "phone_junk",
    "name_required", "name_invalid", "name_too_short", "name_too_long",
    "date_required", "date_invalid", "date_in_past", "date_too_far", "date_out_of_range",
)

if "buyer.err_email_invalid" not in i18n.RO:   # a reload of this module must not register twice
    i18n.register("buyer.", {**_ERR_RO, **_UI_RO}, {**_ERR_EN, **_UI_EN})


def message_key(code: str) -> str:
    """The i18n key of a validation code's sentence."""
    return f"buyer.err_{code}"


def _optional_phone(value):
    return None if value is None or (isinstance(value, str) and not value.strip()) else value


def check_checkout(body: dict, *, block_disposable: bool = False) -> dict:
    """Validate the buyer fields of a checkout body: name, email, phone, in that order. Returns
    {'name', 'email', 'phone'} with the tidy values (phone is E.164 or None when left empty). Raises
    validation.ValidationError, whose `field` says which input to mark. Whether an empty phone is acceptable depends on
    the event: see `need_phone`."""
    return {
        "name": validation.name(body.get("name")),
        "email": validation.email(body.get("email"), block_disposable=block_disposable),
        "phone": None if _optional_phone(body.get("phone")) is None else validation.phone(body.get("phone")),
    }


def need_phone(details: dict, event: dict) -> None:
    """An event that asks for a phone number (the default) refuses a checkout without one."""
    if details["phone"] is None and event.get("require_phone", True):
        raise validation.ValidationError("phone_required", "phone is required for this event", field="phone")
