"""Price cards: different ticket prices by film format (2D, 3D, IMAX, 4DX, live, other), by the time of day and the day of the
event, and per ticket category (adult, child, pupil, student, pensioner, custom), plus member tiers (kronvenue/members.py).
No HTTP in here: kronvenue/ext_prices.py is the HTTP and page side, kronvenue/ext_members.py the loyalty programme's.

A card belongs to ONE venue and is reusable: an event gets an optional `format` and an optional card (table event_pricing).
An event with no card behaves exactly as it always did; this module never touches it.

RESOLUTION ORDER (one ticket, deterministic; tests/test_prices.py pins every step)
  1. format base     card.formats[event format], else card.default_base_bani (no format, or a format the card does not list)
  2. time band       the ONE band that contains the event's LOCAL start time (Europe/Bucharest wall clock, converted with
                     kronvenue/validation.py's zone logic, so the two days a year the clocks change are right). Bands never
                     overlap; `from` is included and `to` is not (16:59 is before a 17:00 band, 17:00 is in it); a band may
                     cross midnight (22:00-06:00); `to` may be 24:00. No band: no change.
  3. day rule        the FIRST rule in the card's list whose days hold the event's local calendar date: a weekday (mon..sun),
                     'weekend' (sat, sun) or 'holiday' (the venue's editable list, see romanian_holidays). No rule: no change.
                     Steps 2 and 3 are 'price' (absolute bani), 'amount' (+/- bani) or 'percent' (+/- basis points of the price
                     so far: 1500 = +15%, -2000 = -20%).
  4. category        'price' (absolute bani) or 'percent' (basis points OFF the price after step 3). The FIRST category of the
                     card is the default: a checkout that names no category (an older client, the POS without a choice)
                     gets it, and the event's own price (events.price_bani) is kept equal to it (see sync_event_prices).
  5. member tier     only for a member who proved the card by e-mail (ext_members), on at most the venue's cap of tickets per
                     member and event: the tier's rule for the category (else the tier's default rule), 'price' or
                     'percent' off. The lower of the two prices wins, so a membership never makes a ticket dearer. When the
                     cap is smaller than the order, the tickets where the member price saves the most get it (ties: the
                     earlier ticket).
  6. seat surcharge  reserved seating: the seat's own difference to the hall's standard seat price is added LAST (a VIP seat
                     adds the VIP surcharge, a wheelchair space its own difference, usually 0 or negative). It is never
                     discounted by steps 4 and 5.
ROUNDING: integer bani all the way. A percentage is price * bps / 10000 rounded half away from zero to a whole ban; every
step is clamped at 0, so no price is ever negative.
BUNDLES: a bundle's fixed price wins over categories. An order with bundle lines cannot carry categories or a member token
(a clear 400); its plain tickets cost the event price, which a card keeps equal to its default category.

Snapshot: at checkout every ticket's category, the steps and the final price are written to order_ticket_prices (with the
card id) inside the engine's transaction. Changing or deleting the card later never changes an order. Commission is paid on
these real per-ticket prices (pricing.commission_for_prices).
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from . import db, i18n, pricing, validation
from .engine import MAX_QTY, EngineError

FORMATS = ("2D", "3D", "IMAX", "4DX", "live", "other")
ADJUST_MODES = ("price", "amount", "percent")
CATEGORY_MODES = ("price", "percent")
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DAY_TOKENS = WEEKDAYS + ("weekend", "holiday")
DEFAULT_KEYS = ("adult", "child", "pupil", "student", "pensioner")
ID_CHECK_KEYS = ("pupil", "student", "pensioner")      # requires_id_check is true by default for these
MAX_PRICE = 100_000_000
MAX_BANDS = 8
MAX_DAY_RULES = 10
MAX_CATEGORIES = 12
MAX_CARDS = 50
MAX_HOLIDAYS = 200
KEY_RE = re.compile(r"^[a-z][a-z0-9_-]{0,23}$")
_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_CTRL = re.compile(r"[\x00-\x1f\x7f-\x9f  ]+")
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

SCHEMA = """
-- A venue's reusable price card. rules_json is the card as price_rules.clean_card returns it.
CREATE TABLE IF NOT EXISTS price_cards (
  id         TEXT PRIMARY KEY,
  venue_id   TEXT NOT NULL REFERENCES venues(id),
  name       TEXT NOT NULL,
  rules_json TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS price_cards_venue ON price_cards (venue_id);

-- The format of an event (2D, 3D, ...) and its card. No row (or card_id NULL): the event keeps its single price.
CREATE TABLE IF NOT EXISTS event_pricing (
  event_id   TEXT PRIMARY KEY REFERENCES events(id),
  venue_id   TEXT NOT NULL,
  format     TEXT CHECK (format IS NULL OR format IN ('2D','3D','IMAX','4DX','live','other')),
  card_id    TEXT REFERENCES price_cards(id),
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS event_pricing_card ON event_pricing (card_id);

-- The venue's holiday list (the 'holiday' day rule). Editable; romanian_holidays() fills a year.
CREATE TABLE IF NOT EXISTS price_holidays (
  venue_id TEXT NOT NULL REFERENCES venues(id),
  day      TEXT NOT NULL,
  name     TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (venue_id, day)
);

-- SNAPSHOT of every ticket's price at checkout: one row per ticket of an order on a priced event (seq = ticket order; with
-- seats, the order of the sorted seat ids). ticket_id is filled when the ticket is issued (payment).
CREATE TABLE IF NOT EXISTS order_ticket_prices (
  order_id        TEXT NOT NULL REFERENCES orders(id),
  seq             INTEGER NOT NULL,
  ticket_id       TEXT REFERENCES tickets(id),
  seat_id         TEXT,
  category        TEXT NOT NULL,
  label_ro        TEXT NOT NULL,
  label_en        TEXT NOT NULL,
  id_check        INTEGER NOT NULL DEFAULT 0 CHECK (id_check IN (0,1)),
  format          TEXT,
  band            TEXT NOT NULL DEFAULT '',
  day_rule        TEXT NOT NULL DEFAULT '',
  base_bani       INTEGER NOT NULL,
  category_bani   INTEGER NOT NULL,
  member_tier     TEXT,
  member_id       TEXT,
  surcharge_bani  INTEGER NOT NULL DEFAULT 0,
  unit_price_bani INTEGER NOT NULL CHECK (unit_price_bani >= 0),
  PRIMARY KEY (order_id, seq)
);
CREATE INDEX IF NOT EXISTS order_ticket_prices_ticket ON order_ticket_prices (ticket_id);
CREATE INDEX IF NOT EXISTS order_ticket_prices_member ON order_ticket_prices (member_id);

-- One row per order priced by a card: the replay signature (categories + member), the member and the card used.
CREATE TABLE IF NOT EXISTS order_price_meta (
  order_id  TEXT PRIMARY KEY REFERENCES orders(id),
  sig       TEXT,
  member_id TEXT,
  card_id   TEXT NOT NULL,
  created_at TEXT NOT NULL
);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the tables if they do not exist (idempotent). Never inside a transaction: executescript commits."""
    conn.executescript(SCHEMA)


# =============================================================================== errors
class PriceError(EngineError):
    """A refusal with a localisable message: `key` is an i18n key, `params` fill it, `field` names the input (forms)."""

    def __init__(self, code: str, message: str, key: str, field: str | None = None, **params):
        super().__init__(code, message)
        self.key, self.params, self.field = key, params, field

    def text(self, lang: str) -> str:
        return i18n.tr(lang, self.key, **self.params)


def _bad(text_key: str, field: str | None = None, message: str = "the price card is not valid", **params) -> PriceError:
    return PriceError("bad_input", message, text_key, field, **params)


# =============================================================================== money arithmetic (integer bani)
def pct_of(price: int, bps: int) -> int:
    """`bps` basis points of `price` in whole bani, rounded half away from zero (1 ban = 0.5 rounds to 1, -0.5 to -1)."""
    n = abs(price * bps)
    q = (n + 5000) // 10000
    return q if price * bps >= 0 else -q


def apply_adjust(price: int, mode: str, value: int) -> int:
    """A time band or a day rule: 'price' sets it, 'amount' adds (or takes) bani, 'percent' adds basis points. Never below 0."""
    if mode == "price":
        out = value
    elif mode == "amount":
        out = price + value
    else:
        out = price + pct_of(price, value)
    return max(0, out)


def apply_off(price: int, mode: str, value: int) -> int:
    """A category or a member rule: 'price' sets it, 'percent' takes basis points OFF. Never below 0."""
    out = value if mode == "price" else price - pct_of(price, value)
    return max(0, out)


# =============================================================================== time
def local_start(starts_at) -> datetime:
    """The event's start on the clocks of Romania (naive wall time), from the stored UTC ISO string or an aware datetime."""
    dt = starts_at if isinstance(starts_at, datetime) else datetime.fromisoformat(str(starts_at).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return validation._utc_to_local(dt.astimezone(timezone.utc))


def _minutes(hhmm: str) -> int:
    if hhmm == "24:00":
        return 1440
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def band_contains(band: dict, minute: int) -> bool:
    lo, hi = _minutes(band["from"]), _minutes(band["to"])
    return lo <= minute < hi if lo < hi else (minute >= lo or minute < hi)


def band_for(card: dict, local: datetime) -> dict | None:
    minute = local.hour * 60 + local.minute
    return next((b for b in card["bands"] if band_contains(b, minute)), None)


def day_rule_for(card: dict, day: date, holidays) -> dict | None:
    wd = WEEKDAYS[day.weekday()]
    for rule in card["day_rules"]:
        days = rule["days"]
        if wd in days or ("weekend" in days and wd in ("sat", "sun")) or ("holiday" in days and day.isoformat() in holidays):
            return rule
    return None


# =============================================================================== Romanian public holidays (editable defaults)
def orthodox_easter(year: int) -> date:
    """Orthodox Easter Sunday (Julian computus, Meeus), as a Gregorian date. Valid 1900-2099 (+13 days)."""
    a, b, c = year % 4, year % 7, year % 19
    d = (19 * c + 15) % 30
    e = (2 * a + 4 * b - d + 34) % 7
    month, day = divmod(d + e + 114, 31)
    return date(year, month, day + 1) + timedelta(days=13)


def romanian_holidays(year: int) -> list[tuple[str, str]]:
    """The legal days off in Romania (Codul muncii, art. 139) for `year`: [(YYYY-MM-DD, Romanian name)], sorted. A starting
    point the venue edits; nothing here is applied unless the venue saves it."""
    if not 2000 <= year <= 2099:
        raise _bad("price.v_year", "year")
    easter = orthodox_easter(year)
    days = {
        date(year, 1, 1): "Anul Nou", date(year, 1, 2): "Anul Nou", date(year, 1, 6): "Boboteaza",
        date(year, 1, 7): "Sfântul Ioan Botezătorul", date(year, 1, 24): "Ziua Unirii Principatelor Române",
        easter - timedelta(days=2): "Vinerea Mare", easter: "Paștele", easter + timedelta(days=1): "A doua zi de Paște",
        date(year, 5, 1): "Ziua Muncii", date(year, 6, 1): "Ziua Copilului",
        easter + timedelta(days=49): "Rusaliile", easter + timedelta(days=50): "A doua zi de Rusalii",
        date(year, 8, 15): "Adormirea Maicii Domnului", date(year, 11, 30): "Sfântul Andrei",
        date(year, 12, 1): "Ziua Națională a României", date(year, 12, 25): "Crăciunul",
        date(year, 12, 26): "A doua zi de Crăciun",
    }
    return sorted((d.isoformat(), n) for d, n in days.items())


# =============================================================================== checking a card
def _clean_text(value, n: int) -> str:
    return " ".join(_CTRL.sub(" ", value).split())[:n + 1] if isinstance(value, str) else ""


def _int(value, field: str, lo: int, hi: int, key: str = "price.v_range") -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise _bad(key, field, lo=lo, hi=hi)
    return value


def _labels(d: dict, field: str, fallback_ro: str, fallback_en: str) -> tuple[str, str]:
    ro, en = d.get("label_ro"), d.get("label_en")
    if d.get("label") is not None and ro is None and en is None:
        ro = en = d.get("label")
    for v in (ro, en):
        if v is not None and not isinstance(v, str):
            raise _bad("price.v_label", f"{field}.label_ro", n=40)
    ro, en = _clean_text(ro, 40), _clean_text(en, 40)
    ro, en = ro or en or fallback_ro, en or ro or fallback_en
    if len(ro) > 40 or len(en) > 40:
        raise _bad("price.v_label", f"{field}.label_ro" if len(ro) > 40 else f"{field}.label_en", n=40)
    return ro, en


def _value(mode: str, value, field: str, *, off: bool) -> int:
    if mode == "price":
        return _int(value, f"{field}.value", 0, MAX_PRICE)
    if mode == "amount":
        return _int(value, f"{field}.value", -MAX_PRICE, MAX_PRICE)
    return _int(value, f"{field}.value", 0, 10000) if off else _int(value, f"{field}.value", -10000, 100000)


def _key(value, field: str, seen: set) -> str:
    if not isinstance(value, str) or not KEY_RE.match(value):
        raise _bad("price.v_key", f"{field}.key")
    if value in seen:
        raise _bad("price.v_key_dup", f"{field}.key", dup=value)
    seen.add(value)
    return value


def _list(raw, field: str, n: int) -> list:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > n:
        raise _bad("price.v_list", field, n=n)
    for x in raw:
        if not isinstance(x, dict):
            raise _bad("price.v_list", field, n=n)
    return raw


def default_categories() -> list[dict]:
    """The five categories a new card starts with: adult (the default), child (with an age range), pupil, student and
    pensioner (these three need an ID at the door). The venue changes prices, labels and the list freely."""
    off = {"adult": 0, "child": 4000, "pupil": 3000, "student": 2500, "pensioner": 3000}
    out = []
    for k in DEFAULT_KEYS:
        out.append({"key": k, "label_ro": i18n.tr("ro", f"price.cat_{k}"), "label_en": i18n.tr("en", f"price.cat_{k}"),
                    "mode": "percent", "value": off[k], "requires_id_check": k in ID_CHECK_KEYS,
                    "age_min": 3 if k == "child" else None, "age_max": 12 if k == "child" else None})
    return out


def template_card() -> dict:
    """A starter card for a cinema: 2D/3D/IMAX bases, matinee / evening / late bands, weekend and Tuesday rules, the five
    categories. Only a suggestion (the venue saves it, or not)."""
    return {"name": i18n.tr("ro", "price.tpl_name"), "default_base_bani": 3000,
            "formats": {"2D": 3000, "3D": 3800, "IMAX": 4500},
            "bands": [{"key": "matinee", "label_ro": "Matineu", "label_en": "Matinee", "from": "00:00", "to": "17:00",
                       "mode": "amount", "value": -500},
                      {"key": "evening", "label_ro": "Seara", "label_en": "Evening", "from": "17:00", "to": "22:00",
                       "mode": "amount", "value": 0},
                      {"key": "late", "label_ro": "Târziu", "label_en": "Late", "from": "22:00", "to": "24:00",
                       "mode": "amount", "value": -300}],
            "day_rules": [{"key": "holiday", "label_ro": "Sărbătoare", "label_en": "Public holiday", "days": ["holiday"],
                           "mode": "amount", "value": 500},
                          {"key": "tuesday", "label_ro": "Marțea ieftină", "label_en": "Tuesday deals", "days": ["tue"],
                           "mode": "percent", "value": -2000},
                          {"key": "weekend", "label_ro": "Weekend", "label_en": "Weekend", "days": ["weekend"],
                           "mode": "amount", "value": 500}],
            "categories": default_categories()}


CARD_KEYS = {"name", "default_base_bani", "formats", "bands", "day_rules", "categories"}
READ_ONLY = {"id", "venue_id", "created_at", "updated_at", "used_by"}


def clean_card(raw) -> dict:
    """The card as stored, checked: every refusal is a PriceError naming the field ('bands[1].from'). Raises, never fixes."""
    if not isinstance(raw, dict):
        raise _bad("price.v_card", "card")
    unknown = sorted(set(raw) - CARD_KEYS - READ_ONLY)
    if unknown:
        raise _bad("price.v_unknown", unknown[0], field_name=unknown[0][:40])
    name = _clean_text(raw.get("name"), 80)
    if not name or len(name) > 80:
        raise _bad("price.v_name", "name", n=80)
    base = _int(raw.get("default_base_bani"), "default_base_bani", 0, MAX_PRICE)
    fmts = raw.get("formats") or {}
    if not isinstance(fmts, dict):
        raise _bad("price.v_formats", "formats")
    formats = {}
    for f in FORMATS:                                   # a fixed order, whatever the client sent
        if f in fmts:
            formats[f] = _int(fmts[f], f"formats.{f}", 0, MAX_PRICE)
    if set(fmts) - set(FORMATS):
        raise _bad("price.v_format", "formats", formats=", ".join(FORMATS))
    bands, seen, cover = [], set(), [None] * 1440
    for i, b in enumerate(_list(raw.get("bands"), "bands", MAX_BANDS)):
        f = f"bands[{i}]"
        key = _key(b.get("key"), f, seen)
        ro, en = _labels(b, f, key, key)
        lo, hi = b.get("from"), b.get("to")
        if not isinstance(lo, str) or not _HHMM.match(lo):
            raise _bad("price.v_time", f"{f}.from")
        if not isinstance(hi, str) or not (_HHMM.match(hi) or hi == "24:00") or hi == lo:
            raise _bad("price.v_time", f"{f}.to")
        mode = b.get("mode")
        if mode not in ADJUST_MODES:
            raise _bad("price.v_mode", f"{f}.mode", modes=", ".join(ADJUST_MODES))
        band = {"key": key, "label_ro": ro, "label_en": en, "from": lo, "to": hi, "mode": mode,
                "value": _value(mode, b.get("value"), f, off=False)}
        for m in range(1440):
            if band_contains(band, m):
                if cover[m] is not None:
                    raise _bad("price.v_overlap", f"{f}.from", a=cover[m], b=key)
                cover[m] = key
        bands.append(band)
    rules, seen = [], set()
    for i, r in enumerate(_list(raw.get("day_rules"), "day_rules", MAX_DAY_RULES)):
        f = f"day_rules[{i}]"
        key = _key(r.get("key"), f, seen)
        ro, en = _labels(r, f, key, key)
        days = r.get("days")
        if not isinstance(days, list) or not days or len(days) > len(DAY_TOKENS) or not all(
                isinstance(d, str) and d in DAY_TOKENS for d in days):
            raise _bad("price.v_days", f"{f}.days", days=", ".join(DAY_TOKENS))
        mode = r.get("mode")
        if mode not in ADJUST_MODES:
            raise _bad("price.v_mode", f"{f}.mode", modes=", ".join(ADJUST_MODES))
        rules.append({"key": key, "label_ro": ro, "label_en": en, "days": list(dict.fromkeys(days)), "mode": mode,
                      "value": _value(mode, r.get("value"), f, off=False)})
    raw_cats = raw.get("categories")
    cats, seen = [], set()
    source = default_categories() if raw_cats is None else _list(raw_cats, "categories", MAX_CATEGORIES)
    if not source:
        raise _bad("price.v_no_category", "categories")
    for i, cat in enumerate(source):
        f = f"categories[{i}]"
        key = _key(cat.get("key"), f, seen)
        ro, en = _labels(cat, f, i18n.tr("ro", f"price.cat_{key}") if key in DEFAULT_KEYS else key,
                         i18n.tr("en", f"price.cat_{key}") if key in DEFAULT_KEYS else key)
        mode = cat.get("mode", "percent")
        if mode not in CATEGORY_MODES:
            raise _bad("price.v_cat_mode", f"{f}.mode", modes=", ".join(CATEGORY_MODES))
        check = cat.get("requires_id_check", key in ID_CHECK_KEYS)
        if not isinstance(check, bool):
            raise _bad("price.v_bool", f"{f}.requires_id_check")
        ages = []
        for a in ("age_min", "age_max"):
            v = cat.get(a)
            ages.append(None if v is None else _int(v, f"{f}.{a}", 0, 120))
        if ages[0] is not None and ages[1] is not None and ages[0] > ages[1]:
            raise _bad("price.v_ages", f"{f}.age_max")
        cats.append({"key": key, "label_ro": ro, "label_en": en, "mode": mode,
                     "value": _value(mode, cat.get("value", 0), f, off=True), "requires_id_check": check,
                     "age_min": ages[0], "age_max": ages[1]})
    return {"name": name, "default_base_bani": base, "formats": formats, "bands": bands, "day_rules": rules,
            "categories": cats}


def clean_format(value) -> str | None:
    if value is None or value == "":
        return None
    if value not in FORMATS:
        raise _bad("price.v_format", "format", formats=", ".join(FORMATS))
    return value


# =============================================================================== resolving
def category_label(cat: dict, lang: str) -> str:
    """'Copil (3-12 ani)' / 'Child (3-12 years)' when the category has an age range."""
    label = cat.get(f"label_{lang}") or cat["label_ro"]
    lo, hi = cat.get("age_min"), cat.get("age_max")
    if lo is None and hi is None:
        return label
    if lo is not None and hi is not None:
        ages = i18n.tr(lang, "price.ages_range", lo=lo, hi=hi)
    elif lo is not None:
        ages = i18n.tr(lang, "price.ages_from", lo=lo)
    else:
        ages = i18n.tr(lang, "price.ages_to", hi=hi)
    return f"{label} ({ages})"


def resolve_steps(card: dict, fmt: str | None, band: dict | None, rule: dict | None) -> dict:
    """Steps 1-3 (the same for every category): {base_bani, format, band, after_band, day_rule, after_day}."""
    base = card["formats"].get(fmt, card["default_base_bani"]) if fmt else card["default_base_bani"]
    p = base
    if band is not None:
        p = apply_adjust(p, band["mode"], band["value"])
    after_band = p
    if rule is not None:
        p = apply_adjust(p, rule["mode"], rule["value"])
    return {"format": fmt, "base_bani": base, "band": band["key"] if band else "", "after_band_bani": after_band,
            "day_rule": rule["key"] if rule else "", "after_day_bani": p}


def resolve_table(card: dict, fmt: str | None, local: datetime, holidays) -> dict:
    """Every category's price for an event that starts at `local` (Bucharest wall time). Members and seats are not in it."""
    band, rule = band_for(card, local), day_rule_for(card, local.date(), holidays)
    steps = resolve_steps(card, fmt, band, rule)
    cats = []
    for cat in card["categories"]:
        cats.append({**cat, "price_bani": apply_off(steps["after_day_bani"], cat["mode"], cat["value"])})
    return {**steps, "local_start": local.strftime("%Y-%m-%dT%H:%M"),
            "band_label": {"ro": band["label_ro"], "en": band["label_en"]} if band else None,
            "day_rule_label": {"ro": rule["label_ro"], "en": rule["label_en"]} if rule else None,
            "categories": cats}


def preview_grid(card: dict, day: str | None = None) -> dict:
    """The venue's live preview: for every format the card lists (and 'other' = the default base), every time band (plus
    'outside the bands' when the bands leave a gap), every category: the price with no day rule, or with day rule `day`."""
    rule = None
    if day:
        rule = next((r for r in card["day_rules"] if r["key"] == day), None)
        if rule is None:
            raise _bad("price.v_preview_day", "day")
    cover = [any(band_contains(b, m) for b in card["bands"]) for m in range(1440)]
    columns = [{"key": b["key"], "label_ro": b["label_ro"], "label_en": b["label_en"], "from": b["from"], "to": b["to"],
                "band": b} for b in card["bands"]]
    if not all(cover):
        columns.append({"key": "", "label_ro": i18n.tr("ro", "price.no_band"), "label_en": i18n.tr("en", "price.no_band"),
                        "from": None, "to": None, "band": None})
    fmts = list(card["formats"]) + ["other"] if "other" not in card["formats"] else list(card["formats"])
    rows = []
    for fmt in fmts:
        cells = {}
        for col in columns:
            steps = resolve_steps(card, None if fmt == "other" and fmt not in card["formats"] else fmt, col["band"], rule)
            cells[col["key"]] = {c["key"]: apply_off(steps["after_day_bani"], c["mode"], c["value"])
                                 for c in card["categories"]}
        rows.append({"format": fmt, "base_bani": card["formats"].get(fmt, card["default_base_bani"]), "cells": cells})
    return {"day_rule": rule["key"] if rule else "",
            "columns": [{k: v for k, v in c.items() if k != "band"} for c in columns],
            "categories": [{"key": c["key"], "label_ro": c["label_ro"], "label_en": c["label_en"],
                            "requires_id_check": c["requires_id_check"]} for c in card["categories"]],
            "rows": rows}


# =============================================================================== the engine hook
@dataclass
class PricePlan:
    prices: list = field(default_factory=list)     # final unit price per ticket (ticket order)
    items: list = field(default_factory=list)      # snapshot rows
    subtotal: int = 0
    card_id: str = ""
    member_id: str | None = None
    member_tier: str | None = None
    member_applied: int = 0                        # tickets that got the member price
    member_left: int | None = None                 # member-price tickets still allowed for this event before this order
    venue_id: str = ""
    points_balance: int | None = None              # the member's spendable points before this order (with a member)
    points_value: int = 0                          # bani per 100 points at this venue (0: spending is off)
    points_used: int = 0                           # points that pay part of this order
    points_bani: int = 0                           # what they take off the tickets


def attach(engine) -> "PriceCore":
    """Give `engine` its price hook (once) and make sure the tables (also the members' ones) exist. Safe to call again."""
    core = getattr(engine, "prices", None)
    if core is None:
        from . import members
        conn = db.connect(engine.db_path)
        try:
            ensure_schema(conn)
            members.ensure_schema(conn)
        finally:
            conn.close()
        core = PriceCore(engine._master)
        engine.prices = core
    return core


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


MIN_CARD_BANI = 200     # a card payment below 2.00 RON is refused (Stripe's minimum): points never leave less online


def points_discount(subtotal: int, balance: int, value_bani: int, door: bool) -> int:
    """How many bani of `subtotal` the member's points pay. All of it when the points reach; otherwise as much as they
    reach, except ONLINE, where what is left to pay by card (with the buyer fee) must be at least MIN_CARD_BANI: then the
    points pay a little less, or nothing when even the full price is below the minimum. At the door (cash or the
    venue's own terminal) there is no minimum."""
    if subtotal <= 0 or balance <= 0 or value_bani <= 0:
        return 0
    off = min(subtotal, balance * value_bani // 100)
    left = subtotal - off
    if door or left == 0 or pricing.quote_subtotal(left).total >= MIN_CARD_BANI:
        return off
    while left < subtotal and pricing.quote_subtotal(left).total < MIN_CARD_BANI:
        left += 1
    return subtotal - left if pricing.quote_subtotal(left).total >= MIN_CARD_BANI else 0


def spread_discount(prices: list[int], off: int) -> list[int]:
    """Take `off` bani off the tickets, the dearest first (ties: the earlier ticket), so each ticket's price stays what
    was really paid for it (the commission and the refund follow it)."""
    out = list(prices)
    for i in sorted(range(len(out)), key=lambda i: (-out[i], i)):
        take = min(out[i], off)
        out[i] -= take
        off -= take
        if off == 0:
            break
    return out


class PriceCore:
    """What kronvenue/engine.py calls (inside its own transaction) when `Engine.prices` is set. Every method is a no-op or
    returns None for an event without a card, so such an event's orders stay exactly as they were."""

    def __init__(self, master: bytes):
        self._master = bytes(master)

    # ------------------------------------------------------------------ request shape (before the transaction)
    @staticmethod
    def normalize_categories(categories, qty: int) -> list[str]:
        if not isinstance(categories, list) or len(categories) != qty or not all(
                isinstance(k, str) and KEY_RE.match(k) for k in categories):
            raise PriceError("bad_input", "categories must be one category key per ticket", "price.err_categories",
                             "categories", n=qty)
        return list(categories)

    @staticmethod
    def signature(categories, member_id, seat_ids=None, use_points=False) -> str | None:
        """What a replay of an idempotency key must repeat: the categories (general admission: as a multiset; seats: each
        seat with its category), the member and whether points pay. None when neither categories nor a member was given."""
        if categories is None and member_id is None:
            return None
        if categories is not None:
            categories = (sorted(categories) if seat_ids is None
                          else sorted(f"{s}={k}" for s, k in zip(seat_ids, categories)))
        parts = [categories, member_id] + ([True] if use_points else [])
        return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()

    @staticmethod
    def sig_of(c, order_id: str):
        row = c.execute("SELECT sig FROM order_price_meta WHERE order_id = ?", (order_id,)).fetchone()
        return None if row is None else row["sig"]

    # ------------------------------------------------------------------ reading cards
    @staticmethod
    def pricing_row(c, event_id: str):
        try:
            return c.execute("SELECT * FROM event_pricing WHERE event_id = ?", (event_id,)).fetchone()
        except sqlite3.OperationalError:          # tables not created (no ext_prices in this process)
            return None

    def card_for_event(self, c, event_id: str):
        """(card dict, card id, format) of an event that has a card, else None."""
        ep = self.pricing_row(c, event_id)
        if ep is None or not ep["card_id"]:
            return None
        row = c.execute("SELECT * FROM price_cards WHERE id = ? AND venue_id = ?", (ep["card_id"], ep["venue_id"])).fetchone()
        if row is None:
            return None
        return json.loads(row["rules_json"]), row["id"], ep["format"]

    @staticmethod
    def holidays(c, venue_id: str) -> set:
        return {r["day"] for r in c.execute("SELECT day FROM price_holidays WHERE venue_id = ?", (venue_id,))}

    def table_for_event(self, c, ev) -> dict | None:
        found = self.card_for_event(c, ev["id"])
        if found is None:
            return None
        card, card_id, fmt = found
        table = resolve_table(card, fmt, local_start(ev["starts_at"]), self.holidays(c, ev["venue_id"]))
        table["card_id"] = card_id
        table["card_name"] = card["name"]
        return table

    # ------------------------------------------------------------------ seats
    @staticmethod
    def seat_surcharges(c, event_id: str, seat_rows) -> list[int]:
        """Per seat: its price minus the hall's standard seat price (VIP: the surcharge; wheelchair: its own difference)."""
        std = c.execute("SELECT MIN(price_bani) FROM event_seats WHERE event_id = ? AND seat_type = 'standard'",
                        (event_id,)).fetchone()[0]
        if std is None:                       # a hall with no standard seat: VIP seats keep the layout's surcharge
            lay = c.execute("SELECT vip_surcharge_bani FROM seat_layouts WHERE event_id = ?", (event_id,)).fetchone()
            vip = lay["vip_surcharge_bani"] if lay else 0
            return [vip if r["seat_type"] == "vip" else 0 for r in seat_rows]
        return [r["price_bani"] - std for r in seat_rows]

    def seat_pricing(self, c, ev, seats: list[dict]) -> dict | None:
        """What the seats of a carded event cost, exactly as `plan` prices them (no member price: that needs the member's
        code). `seats` are dicts with `type` and the layout's `price_bani`; each one's `price_bani` becomes its price with the
        card's DEFAULT category (what a checkout without categories charges: the layout price would be wrong). Returns the
        `pricing` block of the seat map ({default_category, categories, seat_types: {type: {surcharge_bani, price_bani,
        from_bani, prices: {category: bani}}}}), or None for an event without a card (then nothing is changed)."""
        table = self.table_for_event(c, ev)
        if table is None:
            return None
        cats = table["categories"]
        rows = [{"seat_type": s["type"], "price_bani": s["price_bani"]} for s in seats]
        extra = self.seat_surcharges(c, ev["id"], rows)
        types: dict = {}
        for s, x in zip(seats, extra):
            s["price_bani"] = max(0, cats[0]["price_bani"] + x)
            if s["type"] not in types or x < types[s["type"]]:
                types[s["type"]] = x                    # one surcharge per type (the layout fixes one price per type)
        out = {}
        for ty, x in sorted(types.items()):
            prices = {cat["key"]: max(0, cat["price_bani"] + x) for cat in cats}
            out[ty] = {"surcharge_bani": x, "price_bani": prices[cats[0]["key"]], "from_bani": min(prices.values()),
                       "prices": prices}
        return {"default_category": cats[0]["key"],
                "categories": [{"key": cat["key"], "label_ro": category_label(cat, "ro"),
                                "label_en": category_label(cat, "en"), "price_bani": cat["price_bani"],
                                "requires_id_check": bool(cat["requires_id_check"])} for cat in cats],
                "seat_types": out}

    # ------------------------------------------------------------------ members
    @staticmethod
    def member_used(c, event_id: str, member_id: str, now_s: str) -> int:
        """Member-price tickets this member already holds for this event (paid, or held and not expired)."""
        return c.execute(
            "SELECT COUNT(*) FROM order_ticket_prices p JOIN orders o ON o.id = p.order_id "
            "WHERE o.event_id = ? AND p.member_id = ? AND p.member_tier IS NOT NULL "
            "AND (o.status = 'paid' OR (o.status = 'pending' AND o.hold_expires_at > ?))",
            (event_id, member_id, now_s)).fetchone()[0]

    # ------------------------------------------------------------------ pricing an order (inside the engine's transaction)
    def plan(self, c, ev, n: int, categories, seat_rows, member_id, now: datetime, use_points: bool = False,
             door: bool = False, spent_before: int = 0, member_extra: int = 0) -> PricePlan | None:
        """Price `n` tickets of event row `ev`. None when the event has no card and nothing card-specific was asked (the
        engine then does exactly what it always did). `categories` is None (every ticket gets the default category) or
        one key per ticket; `seat_rows` the event_seats rows in ticket order, or None; `member_id` a verified member.
        `use_points`: the member's points pay what they can of the tickets (points_discount; `door` is a till sale), the
        dearest ticket first. The buyer fee and the commission are then on what is really paid.
        `spent_before` / `member_extra` (quotes only): points and member-price tickets of this event that earlier orders of
        the same till sale would already hold, so a quote of a sale of several orders matches the sale."""
        if use_points and member_id is None:
            raise PriceError("bad_input", "points need a verified member", "price.err_points_member", "use_points")
        found = self.card_for_event(c, ev["id"])
        if found is None:
            if categories is not None or member_id is not None:
                raise PriceError("bad_input", "this event has no ticket categories", "price.err_no_card")
            return None
        card, card_id, fmt = found
        table = resolve_table(card, fmt, local_start(ev["starts_at"]), self.holidays(c, ev["venue_id"]))
        by_key = {cat["key"]: cat for cat in table["categories"]}
        keys = list(categories) if categories is not None else [card["categories"][0]["key"]] * n
        for k in keys:
            if k not in by_key:
                raise PriceError("bad_input", "unknown ticket category", "price.err_category", "categories", category=k)
        cat_prices = [by_key[k]["price_bani"] for k in keys]
        extra = self.seat_surcharges(c, ev["id"], seat_rows) if seat_rows is not None else [0] * n
        out = PricePlan(card_id=card_id, member_id=member_id, venue_id=ev["venue_id"])
        member_price: dict[int, int] = {}
        m = None
        if member_id is not None:
            from . import members
            prog = members.program(c, ev["venue_id"])
            m = members.member_row(c, ev["venue_id"], member_id)
            if m is None or not m["active"] or not prog["enabled"]:
                raise members.MemberError("forbidden", "member not found", "price.mem_err_token")
            out.member_tier = m["tier"]
            out.points_value = members.points_value(prog)
            out.points_balance = max(0, int(m["points"]) - spent_before)
            if use_points and out.points_value <= 0:
                raise PriceError("bad_input", "points cannot be spent at this venue", "price.err_points_off", "use_points")
            left = max(0, prog["max_member_tickets"] - self.member_used(c, ev["id"], member_id, _iso(now)) - member_extra)
            out.member_left = left
            gains = []
            for i, k in enumerate(keys):
                rule = members.tier_rule(prog, m["tier"], k)
                if rule is not None:
                    mp = apply_off(cat_prices[i], rule["mode"], rule["value"])
                    if mp < cat_prices[i]:
                        gains.append((cat_prices[i] - mp, i, mp))
            gains.sort(key=lambda g: (-g[0], g[1]))
            member_price = {i: mp for _, i, mp in gains[:left]}
            out.member_applied = len(member_price)
        for i, k in enumerate(keys):
            cat = by_key[k]
            unit = max(0, member_price.get(i, cat_prices[i]) + extra[i])
            out.prices.append(unit)
            out.items.append({"seat_id": seat_rows[i]["seat_id"] if seat_rows is not None else None, "category": k,
                              "label_ro": category_label(cat, "ro"), "label_en": category_label(cat, "en"),
                              "id_check": 1 if cat["requires_id_check"] else 0, "format": fmt, "band": table["band"],
                              "day_rule": table["day_rule"], "base_bani": table["base_bani"],
                              "category_bani": cat_prices[i],
                              "member_tier": out.member_tier if i in member_price else None,
                              "member_id": member_id if i in member_price else None,
                              "surcharge_bani": extra[i], "unit_price_bani": unit})
        if use_points:
            from . import members
            off = points_discount(sum(out.prices), out.points_balance, out.points_value, door)
            if off > 0:
                out.points_bani = off
                out.points_used = members.points_for(out.points_value, off)
                out.prices = spread_discount(out.prices, off)
                for it, p in zip(out.items, out.prices):
                    it["points_bani"] = it["unit_price_bani"] - p
                    it["unit_price_bani"] = p
        out.subtotal = sum(out.prices)
        return out

    def quote(self, c, ev, categories, seat_ids, member_id, now: datetime, use_points: bool = False,
              door: bool = False, spent_before: int = 0, member_extra: int = 0) -> PricePlan:
        """What the plan would be, nothing held (the buyer's live price). Raises like `plan`; unknown seats are refused."""
        rows = None
        if seat_ids is not None:
            marks = ",".join("?" * len(seat_ids))
            found = {r["seat_id"]: r for r in c.execute(
                f"SELECT * FROM event_seats WHERE event_id = ? AND seat_id IN ({marks})", (ev["id"], *seat_ids))}
            if len(found) != len(seat_ids):
                raise PriceError("bad_input", "unknown seat", "seat.e_unknown", "seats")
            rows = [found[s] for s in seat_ids]
        n = len(seat_ids) if seat_ids is not None else len(categories or [])
        plan = self.plan(c, ev, n, categories, rows, member_id, now, use_points=use_points, door=door,
                         spent_before=spent_before, member_extra=member_extra)
        if plan is None:
            raise PriceError("bad_input", "this event has no ticket categories", "price.err_no_card")
        return plan

    def record(self, c, order_id: str, plan: PricePlan, sig, now_s: str) -> None:
        c.execute("INSERT INTO order_price_meta (order_id, sig, member_id, card_id, created_at) VALUES (?,?,?,?,?)",
                  (order_id, sig, plan.member_id, plan.card_id, now_s))
        for seq, it in enumerate(plan.items):
            c.execute("INSERT INTO order_ticket_prices (order_id, seq, seat_id, category, label_ro, label_en, id_check, format, "
                      "band, day_rule, base_bani, category_bani, member_tier, member_id, surcharge_bani, unit_price_bani) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (order_id, seq, it["seat_id"], it["category"], it["label_ro"], it["label_en"], it["id_check"],
                       it["format"], it["band"], it["day_rule"], it["base_bani"], it["category_bani"], it["member_tier"],
                       it["member_id"], it["surcharge_bani"], it["unit_price_bani"]))
        if plan.points_used > 0:      # the points leave the balance now; they come back if the order is never paid
            from . import members
            members.hold_spend(c, plan.venue_id, plan.member_id, order_id, plan.points_used, plan.points_bani, now_s)

    # ------------------------------------------------------------------ paying, refunding
    @staticmethod
    def commission_prices(c, order_id: str):
        """The real price of every ticket of a card-priced order (in ticket order), or None for any other order."""
        try:
            rows = c.execute("SELECT unit_price_bani FROM order_ticket_prices WHERE order_id = ? ORDER BY seq",
                             (order_id,)).fetchall()
        except sqlite3.OperationalError:
            return None
        return [r[0] for r in rows] if rows else None

    def on_paid(self, c, order_id: str, event_id: str, now_s: str) -> None:
        """Bind each issued ticket to its price row (seats through their claim, general admission in order), spend the
        points that paid part of it and give the member the points of the order (on what was paid, once). Nothing for an
        order without a price snapshot."""
        meta = c.execute("SELECT * FROM order_price_meta WHERE order_id = ?", (order_id,)).fetchone()
        if meta is None:
            return
        c.execute("UPDATE order_ticket_prices SET ticket_id = (SELECT k.ticket_id FROM seat_claims k WHERE "
                  "k.order_id = order_ticket_prices.order_id AND k.seat_id = order_ticket_prices.seat_id AND k.status = 'sold') "
                  "WHERE order_id = ? AND seat_id IS NOT NULL AND ticket_id IS NULL", (order_id,))
        free = [r["seq"] for r in c.execute("SELECT seq FROM order_ticket_prices WHERE order_id = ? AND seat_id IS NULL "
                                            "AND ticket_id IS NULL ORDER BY seq", (order_id,))]
        if free:
            tickets = [r["id"] for r in c.execute(
                "SELECT id FROM tickets WHERE order_id = ? AND id NOT IN (SELECT ticket_id FROM order_ticket_prices "
                "WHERE order_id = ? AND ticket_id IS NOT NULL) ORDER BY rowid", (order_id, order_id))]
            for seq, tid in zip(free, tickets):
                c.execute("UPDATE order_ticket_prices SET ticket_id = ? WHERE order_id = ? AND seq = ?", (tid, order_id, seq))
        if meta["member_id"]:
            from . import members
            order = c.execute("SELECT o.subtotal_bani, e.venue_id FROM orders o JOIN events e ON e.id = o.event_id "
                              "WHERE o.id = ?", (order_id,)).fetchone()
            members.settle_spend(c, order_id, now_s)
            members.award(c, order["venue_id"], meta["member_id"], order_id, order["subtotal_bani"], now_s)

    @staticmethod
    def on_void(c, order_id: str, now_s: str) -> None:
        """A paid order was refunded: the points it earned are taken back and the points it spent are returned (once)."""
        meta = c.execute("SELECT member_id FROM order_price_meta WHERE order_id = ?", (order_id,)).fetchone()
        if meta is not None and meta["member_id"]:
            from . import members
            members.reverse(c, order_id, now_s)
            members.return_spend(c, order_id, now_s)

    @staticmethod
    def on_release(c, order_id: str, now_s: str) -> None:
        """An unpaid order ended (its hold ran out, the buyer gave up, the venue let it go): the points it held go back."""
        from . import members
        members.release_spend(c, order_id, now_s)

    # ------------------------------------------------------------------ reading back
    @staticmethod
    def _cat_view(r) -> dict:
        return {"key": r["category"], "label_ro": r["label_ro"], "label_en": r["label_en"], "id_check": bool(r["id_check"]),
                "price_bani": r["unit_price_bani"], "member": bool(r["member_tier"])}

    def ticket_categories(self, c, order_id: str) -> dict:
        try:
            rows = c.execute("SELECT * FROM order_ticket_prices WHERE order_id = ? AND ticket_id IS NOT NULL",
                             (order_id,)).fetchall()
        except sqlite3.OperationalError:
            return {}
        return {r["ticket_id"]: self._cat_view(r) for r in rows}

    @staticmethod
    def items_for(c, order_id: str) -> list[dict]:
        try:
            rows = c.execute("SELECT * FROM order_ticket_prices WHERE order_id = ? ORDER BY seq", (order_id,)).fetchall()
        except sqlite3.OperationalError:
            return []
        return [{"seq": r["seq"], "seat_id": r["seat_id"], "category": r["category"], "label_ro": r["label_ro"],
                 "label_en": r["label_en"], "requires_id_check": bool(r["id_check"]), "format": r["format"],
                 "band": r["band"], "day_rule": r["day_rule"], "base_bani": r["base_bani"],
                 "category_bani": r["category_bani"], "member_tier": r["member_tier"],
                 "surcharge_bani": r["surcharge_bani"], "unit_price_bani": r["unit_price_bani"]} for r in rows]

    def scan_info(self, c, ticket_id: str) -> dict:
        """{} for a ticket with no category; else {"category": {key, label_ro, label_en, id_check}} for the door."""
        try:
            r = c.execute("SELECT * FROM order_ticket_prices WHERE ticket_id = ?", (ticket_id,)).fetchone()
        except sqlite3.OperationalError:
            return {}
        if r is None:
            return {}
        return {"category": {"key": r["category"], "label_ro": r["label_ro"], "label_en": r["label_en"],
                             "id_check": bool(r["id_check"])}}

    def manifest(self, c, event_id: str, manifest: dict) -> None:
        """Offline door list: `categories` [[key, label_ro, label_en, id_check 0/1], ...] and `ticket_categories`
        {ticket id: index}. Nothing is added for an event with no categorised ticket (general admission stays as it was)."""
        try:
            rows = c.execute("SELECT p.ticket_id, p.category, p.label_ro, p.label_en, p.id_check FROM order_ticket_prices p "
                             "JOIN tickets t ON t.id = p.ticket_id WHERE t.event_id = ? AND t.void = 0", (event_id,)).fetchall()
        except sqlite3.OperationalError:
            return
        if not rows:
            return
        index: dict[tuple, int] = {}
        defs, tickets = [], {}
        for r in rows:
            k = (r["category"], r["label_ro"], r["label_en"], int(r["id_check"]))
            if k not in index:
                index[k] = len(defs)
                defs.append(list(k))
            tickets[r["ticket_id"]] = index[k]
        manifest["categories"] = defs
        manifest["ticket_categories"] = tickets

    # ------------------------------------------------------------------ the event's own price follows the card
    def default_price(self, c, ev) -> int | None:
        table = self.table_for_event(c, ev)
        return None if table is None else table["categories"][0]["price_bani"]

    def sync_event_prices(self, c, venue_id: str, now_s: str, *, card_id: str | None = None,
                          event_id: str | None = None) -> int:
        """Keep events.price_bani of the venue's upcoming carded events equal to the card's default category, so every older
        path (the event page's headline price, bundles' plain tickets, the POS list) shows the same number. Paid orders are
        never touched (their prices are snapshots). Returns how many events changed."""
        sql = ("SELECT e.* FROM events e JOIN event_pricing p ON p.event_id = e.id WHERE e.venue_id = ? "
               "AND p.card_id IS NOT NULL AND e.starts_at > ? AND e.status <> 'cancelled'")
        params: list = [venue_id, now_s]
        if card_id is not None:
            sql += " AND p.card_id = ?"
            params.append(card_id)
        if event_id is not None:
            sql += " AND e.id = ?"
            params.append(event_id)
        changed = 0
        for ev in c.execute(sql, params).fetchall():
            price = self.default_price(c, ev)
            if price is not None and price != ev["price_bani"]:
                c.execute("UPDATE events SET price_bani = ? WHERE id = ?", (price, ev["id"]))
                changed += 1
        return changed


# =============================================================================== texts
_RO = {
    "price.cat_adult": "Adult", "price.cat_child": "Copil", "price.cat_pupil": "Elev", "price.cat_student": "Student",
    "price.cat_pensioner": "Pensionar",
    "price.ages_range": "{lo}-{hi} ani", "price.ages_from": "de la {lo} ani", "price.ages_to": "până la {hi} ani",
    "price.no_band": "În afara intervalelor",
    "price.tpl_name": "Cinema: 2D, 3D, IMAX",
    "price.fmt_2D": "2D", "price.fmt_3D": "3D", "price.fmt_IMAX": "IMAX", "price.fmt_4DX": "4DX",
    "price.fmt_live": "Live", "price.fmt_other": "Altul",
    "price.id_check": "Verifică legitimația: {category}",
    "price.id_badge": "Se cere legitimație",
    # --- validation of a card
    "price.v_card": "Cartela de prețuri trebuie trimisă ca obiect.",
    "price.v_unknown": "Câmp necunoscut: {field_name}.",
    "price.v_name": "Numele cartelei: între 1 și {n} de caractere.",
    "price.v_range": "Valoarea trebuie să fie un număr întreg între {lo} și {hi}.",
    "price.v_formats": "Formatele se trimit ca obiect: format -> preț în bani.",
    "price.v_format": "Formatul trebuie să fie unul dintre: {formats}.",
    "price.v_list": "Lista poate avea cel mult {n} rânduri, fiecare un obiect.",
    "price.v_key": "Cheia: litere mici, cifre, - sau _, începe cu o literă, cel mult 24 de caractere.",
    "price.v_key_dup": "Cheia „{dup}” apare de două ori.",
    "price.v_label": "Eticheta: cel mult {n} de caractere.",
    "price.v_time": "Ora trebuie scrisă HH:MM (00:00-23:59, iar sfârșitul poate fi 24:00) și sfârșitul diferit de început.",
    "price.v_mode": "Tipul ajustării trebuie să fie unul dintre: {modes}.",
    "price.v_cat_mode": "Prețul categoriei trebuie să fie unul dintre: {modes}.",
    "price.v_overlap": "Intervalele orare „{a}” și „{b}” se suprapun.",
    "price.v_days": "Zilele: o listă din {days}.",
    "price.v_no_category": "O cartelă are cel puțin o categorie.",
    "price.v_bool": "Valoarea trebuie să fie true sau false.",
    "price.v_ages": "Vârsta minimă nu poate fi mai mare decât vârsta maximă.",
    "price.v_preview_day": "Regula de zi aleasă nu există în cartelă.",
    "price.v_year": "Anul trebuie să fie între 2000 și 2099.",
    "price.v_holiday": "O zi liberă se scrie AAAA-LL-ZZ, cu un nume de cel mult 60 de caractere.",
    "price.v_holidays": "Lista zilelor libere poate avea cel mult {n} zile.",
    # --- checkout
    "price.err_categories": "Alege câte o categorie pentru fiecare bilet ({n} în total).",
    "price.err_category": "Categoria „{category}” nu există pentru acest eveniment.",
    "price.err_no_card": "Acest eveniment nu are categorii de bilete.",
    "price.err_bundle_mix": "Pachetele nu se combină cu categoriile sau cu prețul de membru în aceeași comandă: cumpără pachetul separat.",
    "price.err_points_member": "Punctele se folosesc doar după identificarea ca membru.",
    "price.err_points_off": "Această locație nu primește plata cu puncte.",
}

_EN = {
    "price.cat_adult": "Adult", "price.cat_child": "Child", "price.cat_pupil": "Pupil", "price.cat_student": "Student",
    "price.cat_pensioner": "Pensioner",
    "price.ages_range": "{lo}-{hi} years", "price.ages_from": "from {lo} years", "price.ages_to": "up to {hi} years",
    "price.no_band": "Outside the bands",
    "price.tpl_name": "Cinema: 2D, 3D, IMAX",
    "price.fmt_2D": "2D", "price.fmt_3D": "3D", "price.fmt_IMAX": "IMAX", "price.fmt_4DX": "4DX",
    "price.fmt_live": "Live", "price.fmt_other": "Other",
    "price.id_check": "Check ID: {category}",
    "price.id_badge": "ID required",
    "price.v_card": "Send the price card as an object.",
    "price.v_unknown": "Unknown field: {field_name}.",
    "price.v_name": "Card name: 1 to {n} characters.",
    "price.v_range": "The value must be a whole number between {lo} and {hi}.",
    "price.v_formats": "Send the formats as an object: format -> price in bani.",
    "price.v_format": "The format must be one of: {formats}.",
    "price.v_list": "The list can have at most {n} rows, each an object.",
    "price.v_key": "Key: lower-case letters, digits, - or _, starting with a letter, at most 24 characters.",
    "price.v_key_dup": "The key \"{dup}\" appears twice.",
    "price.v_label": "Label: at most {n} characters.",
    "price.v_time": "Write the time as HH:MM (00:00-23:59, the end may be 24:00), with the end different from the start.",
    "price.v_mode": "The adjustment type must be one of: {modes}.",
    "price.v_cat_mode": "The category price must be one of: {modes}.",
    "price.v_overlap": "The time bands \"{a}\" and \"{b}\" overlap.",
    "price.v_days": "Days: a list of {days}.",
    "price.v_no_category": "A card has at least one category.",
    "price.v_bool": "The value must be true or false.",
    "price.v_ages": "The minimum age cannot be higher than the maximum age.",
    "price.v_preview_day": "The chosen day rule is not on the card.",
    "price.v_year": "The year must be between 2000 and 2099.",
    "price.v_holiday": "A holiday is written YYYY-MM-DD, with a name of at most 60 characters.",
    "price.v_holidays": "The holiday list can have at most {n} days.",
    "price.err_categories": "Choose one category for every ticket ({n} in all).",
    "price.err_category": "The category \"{category}\" does not exist for this event.",
    "price.err_no_card": "This event has no ticket categories.",
    "price.err_bundle_mix": "Bundles cannot be combined with categories or a member price in one order: buy the bundle on its own.",
    "price.err_points_member": "Points can only be used after the member check.",
    "price.err_points_off": "This venue does not take payment in points.",
}

if "price.cat_adult" not in i18n.RO:      # a reload of this module must not register twice
    i18n.register("price.", _RO, _EN)
