"""Turn what a parser found into the stored shape: facts and the original link, nothing else.

Never kept: descriptions, images, performer biographies, organiser contacts (copyright, the EU database right and
GDPR: we store the minimum facts a visitor needs to decide and a link to the organiser). Every text is cleaned here
(HTML entities decoded, tags and control / bidi / zero-width characters removed, whitespace collapsed, a hard length
cap) and escaped again when a page renders it.
"""
from __future__ import annotations

import hashlib
import html
import re
import unicodedata
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urljoin, urlsplit, urlunsplit

from . import tz

TITLE_MAX, VENUE_MAX, ADDRESS_MAX, CITY_MAX, PRICE_MAX, URL_MAX = 160, 100, 160, 60, 60, 500

# control characters (C0 except \t\n\r, C1), bidi controls and isolates, zero-width characters, BOM, separators
_BAD_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f­؜᠎​-‏  "
                        "‪-‮⁠-⁯﻿￹-￻]")
_TAG = re.compile(r"<[^<>]{0,500}>")


def clean_text(value, max_len: int) -> str:
    """Plain one-line text: entities decoded, tags stripped, invisible characters removed, NFC, capped."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        value = next((v for v in value if isinstance(v, str) and v.strip()), "")
    if not isinstance(value, str):
        value = str(value) if isinstance(value, (int, float)) else ""
    text = value[:20000]
    for _ in range(2):  # entities that hide tags ("&lt;b&gt;") are decoded, then stripped
        text = _TAG.sub(" ", html.unescape(text))
    text = text.encode("utf-8", "replace").decode("utf-8")  # lone surrogates from JSON escapes
    text = _BAD_CHARS.sub("", text)
    text = unicodedata.normalize("NFC", " ".join(text.split()))
    text = text.replace("<", "").replace(">", "")  # leftovers of broken tags carry no meaning in a title
    if len(text) > max_len:
        cut = text[:max_len - 1].rsplit(" ", 1)[0] or text[:max_len - 1]
        text = cut.rstrip(" ,.;:-") + "…"
    return text


def fold(text: str) -> str:
    """Lowercase ASCII-ish key: diacritics removed (ș -> s, ț -> t, ă -> a), punctuation to spaces."""
    t = unicodedata.normalize("NFKD", text or "").lower()
    t = "".join(c for c in t if not unicodedata.combining(c))
    t = t.replace("ß", "ss").replace("ø", "o").replace("æ", "ae")
    return " ".join(re.sub(r"[^a-z0-9]+", " ", t).split())


def slugify(text: str, max_len: int = 60) -> str:
    s = fold(text).replace(" ", "-")
    s = s[:max_len].strip("-")
    return s or "x"


def clean_url(value, base: str | None = None) -> str | None:
    """An absolute http(s) URL without credentials, spaces or control characters, or None."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > URL_MAX * 2 or re.search(r"[\s\x00-\x1f\x7f<>\"'`\\]", value):
        return None
    try:
        absolute = urljoin(base, value) if base else value
        parts = urlsplit(absolute)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password or "@" in parts.netloc:
        return None
    if port is not None and port not in (80, 443):
        return None
    host = parts.hostname.lower()
    netloc = host if port in (None, 80, 443) else f"{host}:{port}"
    out = urlunsplit((parts.scheme, netloc, parts.path or "/", parts.query, ""))
    return out if len(out) <= URL_MAX else None


def same_site(a: str, b: str) -> bool:
    """True when two URLs share the registrable part of their host (www. and sub-domains ignored, crude but safe)."""
    def root(u):
        h = (urlsplit(u).hostname or "").lower()
        parts = h.split(".")
        return ".".join(parts[-2:]) if len(parts) >= 2 else h
    return bool(root(a)) and root(a) == root(b)


# --------------------------------------------------------------------------- dates

_ISO = re.compile(r"(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?)?\s*(Z|[+-]\d{2}:?\d{2})?$")


def parse_iso(value) -> tuple[datetime, bool] | None:
    """ISO 8601 (as schema.org uses it) -> (aware UTC datetime, all_day). Without an offset the time is Bucharest
    wall time; a date alone is an all-day event at local midnight."""
    if not isinstance(value, str):
        return None
    m = _ISO.match(value.strip()[:40])
    if not m:
        return None
    y, mo, d, hh, mm, ss, zone = m.groups()
    try:
        if hh is None:
            return tz.day_start_utc(date(int(y), int(mo), int(d))), True
        naive = datetime(int(y), int(mo), int(d), int(hh), int(mm), int(ss or 0))
    except ValueError:
        return None
    if zone is None:
        return tz.local_to_utc(naive), False
    if zone == "Z":
        return naive.replace(tzinfo=timezone.utc), False
    sign = 1 if zone[0] == "+" else -1
    digits = zone[1:].replace(":", "")
    try:
        off = timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
    except ValueError:
        return None
    if off.total_seconds() > 14 * 3600:
        return None
    return (naive - sign * off).replace(tzinfo=timezone.utc), False


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- the Brașov area

# Brașov and the places around it that a Brașov visitor reaches in under an hour (folded: no diacritics, lowercase).
BRASOV_AREA = ("brasov", "kronstadt", "brasso", "poiana brasov", "sacele", "ghimbav", "cristian", "rasnov", "codlea",
               "harman", "sanpetru", "prejmer", "tarlungeni", "bod", "halchiu", "feldioara", "predeal", "bran",
               "moieciu", "zarnesti", "vulcan", "stupini", "timisu de jos", "timisu de sus")
# Towns that are clearly elsewhere: an address that names one of these is dropped even if 'brasov' appears too
# (e.g. "Strada Brașovului, Sibiu").
ELSEWHERE = ("bucuresti", "bucharest", "cluj", "sibiu", "iasi", "timisoara", "constanta", "sighisoara", "fagaras",
             "sfantu gheorghe", "targu mures", "ploiesti", "pitesti", "oradea", "arad", "craiova", "galati")


AREA_DISPLAY = {
    "brasov": "Brașov", "kronstadt": "Brașov", "brasso": "Brașov", "poiana brasov": "Poiana Brașov", "sacele": "Săcele",
    "ghimbav": "Ghimbav", "cristian": "Cristian", "rasnov": "Râșnov", "codlea": "Codlea", "harman": "Hărman",
    "sanpetru": "Sânpetru", "prejmer": "Prejmer", "tarlungeni": "Tărlungeni", "bod": "Bod", "halchiu": "Hălchiu",
    "feldioara": "Feldioara", "predeal": "Predeal", "bran": "Bran", "moieciu": "Moieciu", "zarnesti": "Zărnești",
    "vulcan": "Vulcan", "stupini": "Stupini", "timisu de jos": "Timișu de Jos", "timisu de sus": "Timișu de Sus",
}
_AREA_LONGEST_FIRST = sorted(BRASOV_AREA, key=len, reverse=True)


def area_match(text: str) -> str | None:
    """The Brașov-area place named in `text`, or None. Whole words only ('Brașovului' is not 'Brașov')."""
    f = " " + fold(text) + " "
    for place in _AREA_LONGEST_FIRST:
        if f" {place} " in f:
            return place
    return None


def elsewhere(text: str) -> bool:
    f = " " + fold(text) + " "
    return any(f" {p} " in f for p in ELSEWHERE)


def in_brasov_area(city: str, address: str, venue: str, default_city: str | None) -> tuple[bool, str]:
    """(keep, city to show). An explicit city decides; else the address, then the venue name; else the source's own
    city (a Brașov venue's events page lists its own events). An aggregator has no default and must name the city."""
    if city:
        place = area_match(city)
        return (True, AREA_DISPLAY[place]) if place else (False, "")
    for text in (address, venue):
        if not text:
            continue
        place = area_match(text)  # first: Brașov has a Calea București and a Strada Sibiului
        if place:
            return True, AREA_DISPLAY[place]
        if elsewhere(text):
            return False, ""
    if default_city:
        return True, default_city
    return False, ""


# --------------------------------------------------------------------------- categories

CATEGORIES = ("concert", "opera", "teatru", "standup", "film", "expozitie", "copii", "petrecere", "festival", "altele")

_TYPE_CATEGORY = {
    "musicevent": "concert", "theaterevent": "teatru", "comedyevent": "standup", "screeningevent": "film",
    "exhibitionevent": "expozitie", "visualartsevent": "expozitie", "childrensevent": "copii", "danceevent": "petrecere",
    "festival": "festival",
}
_KEYWORDS = (  # first match wins; folded text, whole words
    ("standup", ("stand up", "standup", "comedy", "open mic", "roast", "improv")),
    ("opera", ("opera", "opereta", "balet", "ballet", "operetta")),
    ("copii", ("copii", "pentru copii", "children", "kids", "papusi", "teatru de papusi")),
    ("expozitie", ("expozitie", "expozitia", "vernisaj", "exhibition", "expo")),
    ("film", ("film", "proiectie", "screening", "cinema", "premiera film")),
    ("festival", ("festival", "festivalul")),
    ("concert", ("concert", "concertul", "recital", "live", "tribute", "jazz", "rock", "blues", "simfonic", "orchestra",
                 "unplugged", "acoustic", "acustic", "band", "trupa", "cvintet", "cvintetul", "cvartet", "cvartetul",
                 "quartet", "quintet", "coral", "colinde", "lansare album", "turneu")),
    ("petrecere", ("party", "petrecere", "dj", "disco", "karaoke", "night", "revelion")),
    ("teatru", ("teatru", "piesa", "spectacol", "comedie", "drama", "premiera", "theatre", "theater")),
)


def _keyword_category(text: str) -> str | None:
    f = " " + fold(text) + " "
    for cat, words in _KEYWORDS:
        if any(f" {w} " in f for w in words):
            return cat
    return None


def category_for(types, title: str, default: str | None, hint: str = "") -> str:
    """schema.org type first, then the source's own label (iCalendar CATEGORIES, a badge), then words in the title,
    then the source's usual category."""
    for t in types or ():
        c = _TYPE_CATEGORY.get(str(t).rsplit("/", 1)[-1].lower())
        if c:
            return c
    if hint and isinstance(hint, str):
        c = _keyword_category(hint[:200])
        if c:
            return c
    return _keyword_category(title) or (default if default in CATEGORIES else "altele")


# --------------------------------------------------------------------------- prices

def _amount(v) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        m = re.search(r"\d+(?:[.,]\d{1,2})?", v.replace(" ", ""))
        if m:
            try:
                return float(m.group(0).replace(",", "."))
            except ValueError:
                return None
    return None


def price_info(offers, free_flag=None) -> tuple[str, int | None]:
    """(short price text, is_free 1/0/None). Only numbers the source states; nothing is guessed."""
    if free_flag is True or (isinstance(free_flag, str) and free_flag.strip().lower() in ("true", "yes", "1")):
        return "", 1
    items = offers if isinstance(offers, list) else [offers] if offers else []
    prices, currency = [], "RON"
    for o in items[:20]:
        if not isinstance(o, dict):
            continue
        for key in ("price", "lowPrice"):
            a = _amount(o.get(key))
            if a is not None and 0 <= a < 100000:
                prices.append(a)
        cur = o.get("priceCurrency")
        if isinstance(cur, str) and re.fullmatch(r"[A-Za-z]{3}", cur.strip()):
            currency = cur.strip().upper().replace("LEI", "RON")
    if not prices:
        return "", None
    lo, hi = min(prices), max(prices)
    if hi == 0:
        return "", 1

    def fmt(x):
        return (f"{x:.0f}" if x == int(x) else f"{x:.2f}").replace(".", ",")
    text = f"{fmt(lo)} {currency}" if lo == hi else f"{fmt(lo)}-{fmt(hi)} {currency}"
    return clean_text(text, PRICE_MAX), 0


# --------------------------------------------------------------------------- the record

def ext_key(uid: str | None, url: str, start_iso: str) -> str:
    """A source's identity for one event: its iCalendar UID when it has one, else its URL plus the start."""
    basis = f"uid:{uid}" if uid else f"url:{url}|{start_iso}"
    return hashlib.sha256(basis.encode("utf-8", "replace")).hexdigest()[:32]


def title_key(title: str) -> str:
    return fold(title)[:120]


def normalise(raw: dict, source: dict, page_url: str) -> tuple[dict | None, str]:
    """A parser record -> (stored record, '') or (None, reason). `source` is the directory_sources row (dict)."""
    title = clean_text(raw.get("name"), TITLE_MAX)
    if len(title) < 2:
        return None, "no_title"
    status = str(raw.get("eventStatus") or "").lower()
    if "cancelled" in status or "canceled" in status:
        return None, "cancelled"
    start = raw.get("start") or parse_iso(raw.get("startDate"))
    if not start:
        return None, "no_start"
    starts_at, all_day = start
    end = raw.get("end") or parse_iso(raw.get("endDate"))
    ends_at = end[0] if end and end[0] >= starts_at else None
    venue = clean_text(raw.get("venue"), VENUE_MAX) or clean_text(source.get("venue_name"), VENUE_MAX)
    address = clean_text(raw.get("address"), ADDRESS_MAX)
    city_raw = clean_text(raw.get("city"), CITY_MAX)
    if not address and not city_raw and venue and venue == clean_text(source.get("venue_name"), VENUE_MAX):
        address = clean_text(source.get("venue_address"), ADDRESS_MAX)
    keep, city = in_brasov_area(city_raw, address, venue, source.get("default_city"))
    if not keep:
        return None, "outside_area"
    url = clean_url(raw.get("url"), page_url) or clean_url(page_url)
    if not url:
        return None, "no_url"
    price_text, is_free = price_info(raw.get("offers"), raw.get("isAccessibleForFree"))
    category = category_for(raw.get("types"), title, source.get("default_category"), raw.get("category_hint") or "")
    start_iso = iso_utc(starts_at)
    rec = {
        "title": title, "title_key": title_key(title), "starts_at": start_iso, "all_day": 1 if all_day else 0,
        "local_date": tz.local_date(starts_at).isoformat(), "ends_at": iso_utc(ends_at) if ends_at else None,
        "venue_name": venue or None, "venue_key": fold(venue)[:80] if venue else "", "address": address or None,
        "city": city or "Brașov", "category": category, "price_text": price_text or None, "is_free": is_free,
        "url": url, "ext_key": ext_key(raw.get("uid"), url, start_iso),
    }
    return rec, ""
