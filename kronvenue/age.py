"""Age checks, in one place: the rules and their RO/EN texts (`age.*`). No database and no HTTP in here, so the bundles code,
the stations, the POS and the door scanner all ask the same questions and show the same words.

Where an age matters:
  - an ITEM (or a perk such as a free drink) the venue marked "contains alcohol (18+)": `restricted` -> `ITEM_AGE`. The flag is a
    checkbox the venue ticks; nothing is guessed from a name.
  - an EVENT the venue gave a limit (`events.min_age`: none, 16 or 18).
  - the buyer's tick, at checkout, on "I confirm that I am 18 or older" (never ticked in advance). It is stored with the order
    with the time and the version of the wording (`WORDING_VERSION`), so a change of wording is visible afterwards.
  - STAFF: a voucher of a flagged item carries the flag; the station page, the POS and the door scanner show a large
    "Check age: 18+" so the person at the bar or the door looks at an ID. The tick is a statement by the buyer, not a check.
"""
from __future__ import annotations

from . import i18n

LIMITS = (16, 18)           # the limits a venue can give an event
ITEM_AGE = 18               # an item marked as containing alcohol
WORDING_VERSION = "age-1"   # bump when the wording of `age.confirm` changes in a way that matters


class AgeError(ValueError):
    """A refusal with a stable `code` and an i18n `key` (with `params`), like the other rule modules."""

    def __init__(self, code: str, key: str, **params):
        super().__init__(key)
        self.code, self.key, self.params = code, key, params


def clean_min_age(value) -> int | None:
    """The limit of an event: None, "" or 0 -> None (no limit); 16 or 18 (a number or its digits) -> that number.
    Anything else (17, True, -1, "abc", 18.5) raises AgeError("bad_input")."""
    if value is None or value == "" or (value == 0 and not isinstance(value, bool)):
        return None
    if isinstance(value, bool):
        raise AgeError("bad_input", "age.err_limit")
    if isinstance(value, str) and value.strip().isdigit() and value.strip().isascii():
        value = int(value.strip())
    if isinstance(value, int) and value in LIMITS:
        return value
    raise AgeError("bad_input", "age.err_limit")


def required_age(event_min_age, restricted: bool) -> int | None:
    """The age the buyer must confirm: the event's limit, or 18 when the order holds a flagged item, whichever is higher.
    None when nothing needs confirming."""
    ages = [a for a in (clean_min_age(event_min_age), ITEM_AGE if restricted else None) if a]
    return max(ages) if ages else None


def voucher_age(flag) -> int | None:
    """The age shown to the person who redeems a voucher: ITEM_AGE for a flagged one, else None."""
    return ITEM_AGE if flag else None


def check_confirmation(required: int | None, given) -> None:
    """Refuse an order that needs a confirmation and did not get it. Only the JSON value true counts ("true", 1 and "on"
    do not), so a form that was never ticked cannot pass by accident."""
    if required and given is not True:
        raise AgeError("age_required", "age.err_required", n=required)


def confirm_text(lang: str, age: int) -> str:
    """The exact sentence the buyer ticked, in the buyer's language (stored with the order)."""
    return i18n.tr(lang, "age.confirm", n=age)


_RO = {
    "age.confirm": "Confirm că am cel puțin {n} de ani.",
    "age.confirm_hint": "Nu este bifat în avans. Se poate cere un act de identitate la bar sau la intrare.",
    "age.err_required": "Bifează confirmarea că ai cel puțin {n} de ani, ca să continui.",
    "age.err_limit": "Limita de vârstă poate fi doar 16, 18 sau fără limită.",
    "age.banner": "Verifică vârsta: {n}+",
    "age.card_note": "Conține alcool: 18+. Confirmi vârsta la plată, iar la bar se verifică un act de identitate.",
    "age.item_flag": "Conține alcool (18+)",
    "age.item_flag_hint": "Cumpărătorul confirmă la plată că are 18 ani, iar personalul vede „Verifică vârsta” la bar. Nu ghicim după nume: bifezi tu.",
    "age.badge": "18+",
    "age.voucher_note": "Adu un act de identitate: vârsta se verifică la predare ({n}+).",
    "age.limit_label": "Limită de vârstă pentru {event}",
    "age.limit_none": "Fără limită",
    "age.limit_16": "16+",
    "age.limit_18": "18+",
    "age.limit_hint": "Cumpărătorii bifează o confirmare la plată, iar scanerul de la intrare arată „Verifică vârsta”.",
    "age.limit_saved": "Limita de vârstă a fost salvată.",
}

_EN = {
    "age.confirm": "I confirm that I am {n} or older.",
    "age.confirm_hint": "Never ticked in advance. You may be asked for ID at the bar or the door.",
    "age.err_required": "Tick the confirmation that you are {n} or older to continue.",
    "age.err_limit": "The age limit can only be 16, 18 or none.",
    "age.banner": "Check age: {n}+",
    "age.card_note": "Contains alcohol: 18+. You confirm your age at checkout, and ID is checked at the bar.",
    "age.item_flag": "Contains alcohol (18+)",
    "age.item_flag_hint": "Buyers confirm at checkout that they are 18, and staff see \"Check age\" at the bar. We do not guess from the name: you tick it.",
    "age.badge": "18+",
    "age.voucher_note": "Bring ID: your age is checked when you collect it ({n}+).",
    "age.limit_label": "Age limit for {event}",
    "age.limit_none": "No limit",
    "age.limit_16": "16+",
    "age.limit_18": "18+",
    "age.limit_hint": "Buyers tick a confirmation at checkout, and the scanner at the door shows \"Check age\".",
    "age.limit_saved": "The age limit was saved.",
}

if "age.banner" not in i18n.RO:      # a reload of this module must not register twice
    i18n.register("age.", _RO, _EN)
