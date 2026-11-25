"""White-label venue websites: every venue gets its own branded public site with its upcoming public events.

Extension module (see `App.EXTENSIONS` in api.py): `routes(app)` returns the routes and the module only calls
documented Engine methods (`get_venue`, `list_public_events`); it never touches the engine's tables. Its own table
`venue_sites` is created lazily by `ensure_schema` (SQLite here; the statements are portable to PostgreSQL).

Venue API (X-Venue-Key, each key only ever reaches its own site):
  GET    /api/venues/me/site                  the site, its computed theme and the pending DNS records
  PUT    /api/venues/me/site                  create (201) or update (200); omitted fields keep their value
  POST   /api/venues/me/site/domain           {domain} -> the CNAME and TXT records to create
  POST   /api/venues/me/site/domain/verify    checks the TXT token (see `dns_lookup` below)
  DELETE /api/venues/me/site/domain           release the custom domain

Public pages (server-rendered, no scripts, no inline styles):
  /v/<slug>                 the venue's page; the same page at `/` when the Host header is a VERIFIED custom domain
  /v/<slug>/theme.css       layout plus the venue's colours as CSS custom properties (the CSP forbids inline styles)
  /v/<slug>/sitemap.xml     public events only            (also /sitemap.xml and /robots.txt on a custom domain)

DNS check: `app.ext_sites.dns_lookup(name, rtype) -> list[str]` is an injectable function (rtype is 'TXT' or
'CNAME'). The default makes NO network lookup and returns nothing, so no domain verifies in production until a real
resolver is plugged in; tests assign their own function. The check itself (the stored token must appear in the TXT
record `_kronvenue-challenge.<domain>`) runs in-process.

Colours: text, muted text, links, button text and borders are derived from the venue's two colours so that every
text/background pair reaches WCAG AA (4.5:1). The venue's colours are never rejected for being unreadable, they are
adjusted (`compute_theme`); the adjusted values are returned by the API as `theme`.
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import logging
import re
import secrets
import sqlite3
import threading
import unicodedata
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from xml.sax.saxutils import escape as xml_escape

from . import db, i18n, pages, pricing
from .api import MIME, ApiError, RateLimiter, Response, json_response
from .engine import EngineError

log = logging.getLogger("kronvenue.sites")

SITES_DIR = Path(__file__).resolve().parent / "web" / "sites"

# --------------------------------------------------------------------------- storage

SCHEMA = """
CREATE TABLE IF NOT EXISTS venue_sites (
  venue_id                TEXT PRIMARY KEY REFERENCES venues(id),
  slug                    TEXT NOT NULL UNIQUE,
  display_name            TEXT NOT NULL,
  accent                  TEXT NOT NULL,
  background              TEXT NOT NULL,
  logo_text               TEXT,
  tagline_ro              TEXT,
  tagline_en              TEXT,
  about_ro                TEXT,
  about_en                TEXT,
  contact_email           TEXT,
  contact_phone           TEXT,
  instagram_url           TEXT,
  facebook_url            TEXT,
  custom_domain           TEXT UNIQUE,
  domain_token            TEXT,
  domain_verified         INTEGER NOT NULL DEFAULT 0 CHECK (domain_verified IN (0, 1)),
  hide_kronvenue_branding INTEGER NOT NULL DEFAULT 0 CHECK (hide_kronvenue_branding IN (0, 1)),
  created_at              TEXT NOT NULL,
  CHECK (domain_verified = 0 OR custom_domain IS NOT NULL),
  CHECK (custom_domain IS NULL OR custom_domain = lower(custom_domain))
);
"""


def ensure_schema(db_path: str) -> None:
    """Create the table if it is missing (idempotent, safe to call from several processes)."""
    conn = db.connect(db_path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


# --------------------------------------------------------------------------- texts (Romanian and English)

STR_RO = {
    "site.title_default": "{name} - evenimente și bilete",
    "site.meta_default": "Evenimentele de la {name}. Cumperi biletele online, simplu și sigur.",
    "site.nav_aria": "Limba paginii",
    "site.events_h": "Evenimente în curând",
    "site.events_none": "Momentan nu sunt evenimente programate. Revino în curând.",
    "site.buy": "Cumpără bilete",
    "site.sold_out": "Epuizat",
    "site.price_total": "{total} cu taxa de procesare inclusă",
    "site.about_h": "Despre noi",
    "site.contact_h": "Contact și locație",
    "site.address": "Adresă",
    "site.map": "Vezi pe hartă",
    "site.email": "Email",
    "site.phone": "Telefon",
    "site.instagram": "Instagram",
    "site.facebook": "Facebook",
    "site.footer_by": "Bilete prin KronVenue",
    # labels of the fields named in error messages
    "site.f_slug": "Adresa paginii", "site.f_display_name": "Numele afișat",
    "site.f_accent": "Culoarea de accent", "site.f_background": "Culoarea de fundal",
    "site.f_logo_text": "Textul logo", "site.f_tagline": "Sloganul", "site.f_tagline_ro": "Sloganul în română",
    "site.f_tagline_en": "Sloganul în engleză", "site.f_about": "Descrierea",
    "site.f_about_ro": "Descrierea în română", "site.f_about_en": "Descrierea în engleză",
    "site.f_contact": "Contactul", "site.f_contact_email": "Emailul de contact",
    "site.f_contact_phone": "Telefonul de contact", "site.f_instagram_url": "Linkul Instagram",
    "site.f_facebook_url": "Linkul Facebook", "site.f_hide_kronvenue_branding": "Ascunderea mărcii KronVenue",
    "site.f_domain": "Domeniul",
    # validation and conflicts
    "site.v_slug": "Adresa paginii trebuie să aibă 3-40 de caractere: litere mici, cifre și cratime, "
                   "fără cratimă la început sau la sfârșit.",
    "site.v_slug_reserved": "Această adresă este rezervată. Alege alta.",
    "site.err_slug_taken": "Această adresă este deja folosită. Alege alta.",
    "site.v_required": "{field} este obligatoriu.",
    "site.v_text": "{field}: cel mult {n} de caractere, fără caractere de control.",
    "site.v_color": "{field}: folosește formatul #rrggbb, de exemplu #00f5ad.",
    "site.v_url": "{field}: trebuie să fie un link https:// către site-ul potrivit.",
    "site.v_email": "Emailul de contact nu este valid.",
    "site.v_phone": "Telefonul nu este valid. Exemplu: +40 722 123 456.",
    "site.v_bool": "{field} trebuie să fie true sau false.",
    "site.v_object": "{field} trebuie să fie un obiect.",
    "site.v_unknown": "Câmp necunoscut: {name}.",
    "site.v_domain": "Domeniu invalid. Folosește un nume ca bilete.localul-tau.ro, fără https://, port sau cale.",
    "site.err_domain_reserved": "Acest domeniu nu poate fi folosit.",
    "site.err_domain_taken": "Acest domeniu este deja verificat de altă locație.",
    "site.err_domain_exists": "Ai deja un domeniu verificat. Elibereaz-l mai întâi (DELETE /api/venues/me/site/domain).",
    "site.err_none": "Nu ai încă un site. Creează-l cu PUT /api/venues/me/site.",
    "site.err_no_domain": "Nu ai cerut niciun domeniu propriu.",
    "site.dns_ok": "Domeniul este verificat.",
    "site.dns_txt_missing": "Nu am găsit încă înregistrarea TXT cu codul de verificare. Modificările DNS pot dura câteva ore.",
    "site.dns_failed": "Verificarea DNS nu a putut fi făcută acum. Încearcă mai târziu.",
    "site.dns_cname_note": "Îndreaptă domeniul spre KronVenue. Dacă furnizorul tău nu permite CNAME pe domeniul "
                           "principal, folosește ALIAS sau ANAME.",
    "site.dns_txt_note": "Dovedește că domeniul este al tău. Păstreaz-o și după verificare.",
}

STR_EN = {
    "site.title_default": "{name} - events and tickets",
    "site.meta_default": "Upcoming events at {name}. Buy your tickets online, simply and securely.",
    "site.nav_aria": "Page language",
    "site.events_h": "Upcoming events",
    "site.events_none": "No events are scheduled right now. Please check back soon.",
    "site.buy": "Buy tickets",
    "site.sold_out": "Sold out",
    "site.price_total": "{total} with the processing fee included",
    "site.about_h": "About us",
    "site.contact_h": "Contact and location",
    "site.address": "Address",
    "site.map": "View on map",
    "site.email": "Email",
    "site.phone": "Phone",
    "site.instagram": "Instagram",
    "site.facebook": "Facebook",
    "site.footer_by": "Tickets by KronVenue",
    "site.f_slug": "The page address", "site.f_display_name": "The display name",
    "site.f_accent": "The accent colour", "site.f_background": "The background colour",
    "site.f_logo_text": "The logo text", "site.f_tagline": "The tagline", "site.f_tagline_ro": "The Romanian tagline",
    "site.f_tagline_en": "The English tagline", "site.f_about": "The about text",
    "site.f_about_ro": "The Romanian about text", "site.f_about_en": "The English about text",
    "site.f_contact": "The contact details", "site.f_contact_email": "The contact email",
    "site.f_contact_phone": "The contact phone", "site.f_instagram_url": "The Instagram link",
    "site.f_facebook_url": "The Facebook link", "site.f_hide_kronvenue_branding": "Hiding the KronVenue branding",
    "site.f_domain": "The domain",
    "site.v_slug": "The page address must be 3 to 40 characters: lowercase letters, digits and hyphens, "
                   "with no hyphen at the start or end.",
    "site.v_slug_reserved": "This address is reserved. Choose another.",
    "site.err_slug_taken": "This address is already taken. Choose another.",
    "site.v_required": "{field} is required.",
    "site.v_text": "{field}: at most {n} characters, no control characters.",
    "site.v_color": "{field}: use the #rrggbb format, for example #00f5ad.",
    "site.v_url": "{field}: must be an https:// link to the matching site.",
    "site.v_email": "The contact email is not valid.",
    "site.v_phone": "The phone number is not valid. Example: +40 722 123 456.",
    "site.v_bool": "{field} must be true or false.",
    "site.v_object": "{field} must be an object.",
    "site.v_unknown": "Unknown field: {name}.",
    "site.v_domain": "Invalid domain. Use a name like tickets.your-venue.com, without https://, port or path.",
    "site.err_domain_reserved": "This domain cannot be used.",
    "site.err_domain_taken": "This domain is already verified by another venue.",
    "site.err_domain_exists": "You already have a verified domain. Release it first (DELETE /api/venues/me/site/domain).",
    "site.err_none": "You have no site yet. Create it with PUT /api/venues/me/site.",
    "site.err_no_domain": "You have not requested a custom domain.",
    "site.dns_ok": "The domain is verified.",
    "site.dns_txt_missing": "We have not found the TXT record with the verification code yet. DNS changes can take a few hours.",
    "site.dns_failed": "The DNS check could not be done right now. Try again later.",
    "site.dns_cname_note": "Points the domain at KronVenue. If your provider does not allow a CNAME on the bare "
                           "domain, use ALIAS or ANAME.",
    "site.dns_txt_note": "Proves the domain is yours. Keep it after verification.",
}

i18n.register("site.", STR_RO, STR_EN)

# --------------------------------------------------------------------------- limits and rules

DEFAULT_ACCENT = "#00f5ad"       # KronVenue neon mint
DEFAULT_BACKGROUND = "#1e252b"   # KronVenue charcoal
NAME_MAX, LOGO_MAX, TAGLINE_MAX, ABOUT_MAX, URL_MAX = 80, 40, 140, 2000, 200
MAX_EVENTS = 100                  # events shown on a site and listed in its sitemap
PAGE_CACHE = "public, max-age=60"
SITEMAP_CACHE = "public, max-age=300"
TXT_NAME_PREFIX = "_kronvenue-challenge."
TXT_VALUE_PREFIX = "kronvenue-site-verification="

SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{1,38}[a-z0-9]")
RESERVED_SLUGS = frozenset("""
admin administrator api app apps apidocs assets auth billing blog cdn checkout dashboard demo dev doc docs e ev event
events faq favicon files ftp health healthz help home img images index info legal login logout mail me news null
order orders pay payment payments pos privacy public register robots root scan scanner search seating seats security
settings signin signup site sites sitemap staging start static status support t terms test theme ticket tickets
undefined v venue venues webhook webhooks www
""".split())

HEX_RE = re.compile(r"#[0-9a-fA-F]{6}")
EMAIL_RE = re.compile(r"[A-Za-z0-9._+-]{1,64}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,24}")
PHONE_RE = re.compile(r"\+?\(?[0-9][0-9 ().\-/]{3,22}[0-9]")
_LABEL = r"(?!-)[a-z0-9-]{1,63}(?<!-)"
DOMAIN_RE = re.compile(rf"(?:{_LABEL}\.)+(?:[a-z]{{2,63}}|xn--[a-z0-9-]{{1,59}})")
URL_BAD_CHARS = re.compile(r"[\s\x00-\x1f\x7f-\x9f\"'<>\\^`{|}]")
# control characters, bidi overrides and isolates, zero-width spaces, BOM, line/paragraph separators
TEXT_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f؜​‎‏  ‪-‮"
                      "⁠⁦-⁩﻿]")

SOCIAL_HOSTS = {
    "instagram_url": frozenset({"instagram.com", "www.instagram.com"}),
    "facebook_url": frozenset({"facebook.com", "www.facebook.com", "m.facebook.com", "fb.com", "www.fb.com", "fb.me"}),
}
BLOCKED_DOMAIN_SUFFIXES = (".localhost", ".local", ".internal", ".invalid", ".lan", ".home.arpa", ".onion")

NESTED = {  # nested request object -> {sub key: flat field}
    "tagline": {"ro": "tagline_ro", "en": "tagline_en"},
    "about": {"ro": "about_ro", "en": "about_en"},
    "contact": {"email": "contact_email", "phone": "contact_phone",
                "instagram_url": "instagram_url", "facebook_url": "facebook_url"},
}
FLAT_FIELDS = ("slug", "display_name", "accent", "background", "logo_text", "tagline_ro", "tagline_en", "about_ro",
               "about_en", "contact_email", "contact_phone", "instagram_url", "facebook_url",
               "hide_kronvenue_branding")
TEXT_LIMITS = {"display_name": (NAME_MAX, False), "logo_text": (LOGO_MAX, False),
               "tagline_ro": (TAGLINE_MAX, False), "tagline_en": (TAGLINE_MAX, False),
               "about_ro": (ABOUT_MAX, True), "about_en": (ABOUT_MAX, True)}   # (max length, multi-line)
COLUMNS = FLAT_FIELDS


class SiteError(ApiError):
    """ApiError whose `field` parameter is a field name translated through the `site.f_*` labels."""

    def text(self, lang: str) -> str:
        params = dict(self.params)
        if "field" in params:
            params["field"] = i18n.tr(lang, f"site.f_{params['field']}")
        return i18n.tr(lang, self.key, **params)


def _bad(key: str, **params) -> SiteError:
    return SiteError(400, "bad_input", key, **params)


# --------------------------------------------------------------------------- validation

def _line(value, field: str, max_len: int) -> str | None:
    """Single-line text: whitespace is collapsed, empty means 'not set'."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise _bad("site.v_text", field=field, n=max_len)
    try:
        value.encode("utf-8")  # lone surrogates from JSON escapes would crash the database layer
    except UnicodeEncodeError:
        raise _bad("site.v_text", field=field, n=max_len) from None
    text = unicodedata.normalize("NFC", " ".join(value.split()))
    if len(text) > max_len or TEXT_BAD.search(text):
        raise _bad("site.v_text", field=field, n=max_len)
    return text or None


def _block(value, field: str, max_len: int) -> str | None:
    """Multi-line text: lines are trimmed, at most one blank line in a row."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise _bad("site.v_text", field=field, n=max_len)
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise _bad("site.v_text", field=field, n=max_len) from None
    lines = [" ".join(ln.split()) for ln in value.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    text = unicodedata.normalize("NFC", re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip())
    if len(text) > max_len or TEXT_BAD.search(text):
        raise _bad("site.v_text", field=field, n=max_len)
    return text or None


def valid_slug(value) -> bool:
    return isinstance(value, str) and SLUG_RE.fullmatch(value) is not None


def clean_slug(value) -> str:
    if not valid_slug(value):
        raise _bad("site.v_slug")
    if value in RESERVED_SLUGS or "kronvenue" in value or "kron-venue" in value:
        raise _bad("site.v_slug_reserved")
    return value


def clean_color(value, field: str) -> str:
    if not isinstance(value, str) or HEX_RE.fullmatch(value) is None:
        raise _bad("site.v_color", field=field)
    return value.lower()


def clean_https_url(value, field: str) -> str | None:
    """https only, no credentials, and the host must belong to the platform the field is named after."""
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise _bad("site.v_url", field=field)
    value = value.strip()
    if not value or len(value) > URL_MAX or URL_BAD_CHARS.search(value):
        raise _bad("site.v_url", field=field)
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise _bad("site.v_url", field=field) from None
    if (parts.scheme != "https" or not host or "@" in parts.netloc or port not in (None, 443)
            or host not in SOCIAL_HOSTS[field]):
        raise _bad("site.v_url", field=field)
    out = f"https://{host}{parts.path}"
    if parts.query:
        out += "?" + parts.query
    if parts.fragment:
        out += "#" + parts.fragment
    return out


def clean_email(value) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or len(value.strip()) > 254 or EMAIL_RE.fullmatch(value.strip()) is None:
        raise _bad("site.v_email")
    return value.strip()


def clean_phone(value) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise _bad("site.v_phone")
    phone = " ".join(value.split())
    digits = re.sub(r"\D", "", phone)
    if PHONE_RE.fullmatch(phone) is None or not 6 <= len(digits) <= 15:
        raise _bad("site.v_phone")
    return phone


def tel_href(phone: str) -> str:
    return ("+" if phone.startswith("+") else "") + re.sub(r"\D", "", phone)


def normalise_domain(value) -> str | None:
    """A bare host name: lowercase ASCII (Unicode names become punycode), no port, path or scheme."""
    if not isinstance(value, str):
        return None
    host = value.strip().lower()
    if not host or len(host) > 253 or re.search(r"[\s/:@?#\\,;\"'<>\[\]]", host):
        return None
    if host.endswith("."):
        host = host[:-1]
    if not host.isascii():
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            return None
    if len(host) > 253 or DOMAIN_RE.fullmatch(host) is None:
        return None
    return host


def normalise_host_header(raw) -> str | None:
    """Host header -> bare lowercase host: case folded, one port and one trailing dot removed. None if it is not a
    plain domain name (IP literals, lists, userinfo and other tricks never match anything)."""
    if not isinstance(raw, str) or not raw or len(raw) > 300:
        return None
    host = raw.strip().lower()
    if host.count(":") > 1 or host.startswith("["):
        return None
    if ":" in host:
        host, port = host.split(":", 1)
        if port and (not port.isdigit() or int(port) > 65535):
            return None
    return normalise_domain(host) if host.isascii() else None


def _flatten(body: dict) -> dict:
    flat: dict = {}
    for key, val in body.items():
        if key in NESTED:
            if val is None:
                val = {}
            if not isinstance(val, dict):
                raise _bad("site.v_object", field=key)
            for sub, subval in val.items():
                if sub not in NESTED[key]:
                    raise _bad("site.v_unknown", name=re.sub(r"[^A-Za-z0-9_]", "?", f"{key}.{sub}"[:40]))
                flat[NESTED[key][sub]] = subval
        elif key in FLAT_FIELDS:
            flat[key] = val
        else:
            raise _bad("site.v_unknown", name=re.sub(r"[^A-Za-z0-9_]", "?", str(key)[:40]))
    return flat


def build_record(body: dict, current: dict | None, venue: dict) -> dict:
    """The new column values: `current` overlaid with the validated fields of `body`. Raises SiteError."""
    flat = _flatten(body)
    rec = {k: (current or {}).get(k) for k in COLUMNS}
    if current is None:
        rec.update(accent=DEFAULT_ACCENT, background=DEFAULT_BACKGROUND, hide_kronvenue_branding=0)
        if "slug" not in flat:
            raise _bad("site.v_required", field="slug")
        if flat.get("display_name") in (None, "") and venue.get("name"):
            flat["display_name"] = venue["name"][:NAME_MAX]  # default: the venue's own name
    for key, val in flat.items():
        if key == "slug":
            rec[key] = clean_slug(val)
        elif key in ("accent", "background"):
            rec[key] = clean_color(val, key)
        elif key in TEXT_LIMITS:
            limit, multi = TEXT_LIMITS[key]
            rec[key] = (_block if multi else _line)(val, key, limit)
        elif key == "contact_email":
            rec[key] = clean_email(val)
        elif key == "contact_phone":
            rec[key] = clean_phone(val)
        elif key in SOCIAL_HOSTS:
            rec[key] = clean_https_url(val, key)
        elif key == "hide_kronvenue_branding":
            if not isinstance(val, bool):
                raise _bad("site.v_bool", field=key)
            rec[key] = int(val)
    if not rec.get("display_name"):
        raise _bad("site.v_required", field="display_name")
    return rec


# --------------------------------------------------------------------------- colours (WCAG 2.x)

WHITE, BLACK = "#ffffff", "#000000"


def _rgb(h: str) -> tuple[int, int, int]:
    return int(h[1:3], 16), int(h[3:5], 16), int(h[5:7], 16)


def _hex(rgb) -> str:
    return "#%02x%02x%02x" % tuple(min(255, max(0, int(round(c)))) for c in rgb)


def _linear(c8: int) -> float:
    c = c8 / 255
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def luminance(color: str) -> float:
    r, g, b = (_linear(c) for c in _rgb(color))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(a: str, b: str) -> float:
    """WCAG contrast ratio of two #rrggbb colours, 1.0 to 21.0."""
    la, lb = luminance(a), luminance(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


def mix(a: str, b: str, t: float) -> str:
    """`a` moved the fraction `t` of the way towards `b`."""
    return _hex(tuple(x + (y - x) * t for x, y in zip(_rgb(a), _rgb(b))))


def readable_text(background: str) -> str:
    """Text colour for `background`: a soft near-white or near-black when it reaches 7:1 (AAA), else the best of
    the two that reaches 4.5:1 (AA). Black or white always reach at least 4.58:1 on any colour."""
    light = contrast_ratio(WHITE, background) >= contrast_ratio(BLACK, background)
    candidates = ("#f4f6f8", WHITE) if light else ("#12171c", BLACK)
    for target in (7.0, 4.5):
        for c in candidates:
            if contrast_ratio(c, background) >= target:
                return c
    return candidates[-1]


def ensure_contrast(color: str, against, target: float, toward: str) -> str:
    """`color`, moved towards `toward` just far enough to reach `target`:1 on every colour in `against`."""
    if all(contrast_ratio(color, b) >= target for b in against):
        return color
    for i in range(1, 51):
        cand = mix(color, toward, i / 50)
        if all(contrast_ratio(cand, b) >= target for b in against):
            return cand
    return toward


def compute_theme(background: str, accent: str) -> dict:
    """The page palette for a venue's two colours. Every text colour reaches 4.5:1 on the colours it is drawn on."""
    bg, ac = background.lower(), accent.lower()
    fg = readable_text(bg)
    opposite = WHITE if luminance(fg) < 0.5 else BLACK
    surface = bg  # cards: a faint tint of the text colour, else of the opposite, else the plain background
    for cand in (mix(bg, fg, 0.06), mix(bg, opposite, 0.06)):
        if contrast_ratio(fg, cand) >= 5.0:
            surface = cand
            break
    muted = fg
    for t in (0.30, 0.22, 0.15, 0.08):
        cand = mix(fg, bg, t)
        if contrast_ratio(cand, bg) >= 4.5 and contrast_ratio(cand, surface) >= 4.5:
            muted = cand
            break
    link = ensure_contrast(ac, (bg, surface), 4.5, fg)
    edge = ac if min(contrast_ratio(ac, bg), contrast_ratio(ac, surface)) >= 3.0 else fg
    return {
        "bg": bg, "fg": fg, "muted": muted, "surface": surface, "line": mix(bg, fg, 0.22), "accent": ac,
        "on_accent": readable_text(ac), "link": link, "edge": edge, "focus": link,
        "scheme": "dark" if luminance(fg) > luminance(bg) else "light", "link_adjusted": link != ac,
    }


def site_theme(site: dict) -> dict:
    bg, ac = site.get("background"), site.get("accent")
    if not (isinstance(bg, str) and HEX_RE.fullmatch(bg) and isinstance(ac, str) and HEX_RE.fullmatch(ac)):
        bg, ac = DEFAULT_BACKGROUND, DEFAULT_ACCENT   # a damaged row must never put anything else into CSS
    return compute_theme(bg, ac)


def theme_vars_css(theme: dict) -> str:
    names = (("bg", "bg"), ("fg", "fg"), ("muted", "muted"), ("surface", "surface"), ("line", "line"),
             ("accent", "accent"), ("on-accent", "on_accent"), ("link", "link"), ("edge", "edge"), ("focus", "focus"))
    body = "".join(f"--kv-{css}:{theme[key]};" for css, key in names)
    return f":root{{{body}color-scheme:{theme['scheme']}}}\n"


@lru_cache(maxsize=1)
def _base_css() -> str:
    return (SITES_DIR / "site.css").read_text(encoding="utf-8")


def theme_css(site: dict) -> str:
    return _base_css() + "\n/* theme */\n" + theme_vars_css(site_theme(site))


def theme_hash(css: str) -> str:
    return hashlib.sha256(css.encode("utf-8")).hexdigest()[:10]


# --------------------------------------------------------------------------- DNS

def no_network_dns_lookup(name: str, rtype: str) -> list[str]:
    """Default resolver: makes no lookup at all and finds nothing. Replace `app.ext_sites.dns_lookup` with a real
    resolver (it must return the TXT strings or CNAME targets of `name`) to let domains verify."""
    return []


def _str_list(value) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    return [v for v in value[:20] if isinstance(v, str) and len(v) <= 1000]


def _txt_value(raw: str) -> str:
    """A TXT answer as a plain string: surrounding quotes and the quotes between split chunks removed."""
    return re.sub(r'"\s*"', "", raw.strip()).strip('"').strip()


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


# --------------------------------------------------------------------------- the service

def _etag(data: bytes) -> str:
    return '"' + hashlib.sha256(data).hexdigest()[:24] + '"'


def _snippet(text: str, limit: int = 160) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[:limit - 1].rsplit(" ", 1)[0] or text[:limit - 1]
    return cut.rstrip(" ,.;:-") + "…"


def _json_ld(data: dict) -> str:
    """A JSON-LD data block. ASCII-only output with < > & escaped cannot end the script element early."""
    raw = json.dumps(data, ensure_ascii=True, separators=(",", ":"))
    raw = raw.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return f'<script type="application/ld+json">{raw}</script>'


def _row(row) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    d["domain_verified"] = bool(d["domain_verified"])
    d["hide_kronvenue_branding"] = bool(d["hide_kronvenue_branding"])
    return d


class Sites:
    """Everything the extension does, bound to one App (`app.ext_sites`)."""

    def __init__(self, app):
        self.app = app
        self.engine = app.engine
        self.dns_lookup = no_network_dns_lookup
        self.platform_host = (urlsplit(app.base_url).hostname or "").lower()
        self.scheme = urlsplit(app.base_url).scheme or "https"
        self.rl = {"write": RateLimiter(60, 3600), "domain": RateLimiter(30, 3600)}
        self._ready = False
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ storage
    def _connect(self) -> sqlite3.Connection:
        if not self._ready:
            with self._lock:
                if not self._ready:
                    ensure_schema(self.engine.db_path)
                    self._ready = True
        return db.connect(self.engine.db_path)

    @contextlib.contextmanager
    def _read(self):
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextlib.contextmanager
    def _tx(self):
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")
        finally:
            conn.close()

    def by_venue(self, venue_id: str) -> dict | None:
        with self._read() as c:
            return _row(c.execute("SELECT * FROM venue_sites WHERE venue_id = ?", (str(venue_id),)).fetchone())

    def by_slug(self, slug: str) -> dict | None:
        with self._read() as c:
            return _row(c.execute("SELECT * FROM venue_sites WHERE slug = ?", (slug,)).fetchone())

    def by_verified_domain(self, host: str) -> dict | None:
        with self._read() as c:
            return _row(c.execute("SELECT * FROM venue_sites WHERE custom_domain = ? AND domain_verified = 1",
                                  (host,)).fetchone())

    def site_for_host(self, req) -> dict | None:
        """The site whose VERIFIED custom domain equals the request's Host header (exact match after normalising)."""
        host = normalise_host_header(req.headers.get("host"))
        if host is None or host == self.platform_host or (self.platform_host and host.endswith("." + self.platform_host)):
            return None
        try:
            return self.by_verified_domain(host)
        except sqlite3.Error as e:
            log.error("host lookup failed: %s", type(e).__name__)
            return None

    # ------------------------------------------------------------------ urls
    def home_url(self, site: dict) -> str:
        """Canonical address of the venue's page (its verified custom domain when it has one)."""
        if site["custom_domain"] and site["domain_verified"]:
            return f"{self.scheme}://{site['custom_domain']}/"
        return f"{self.app.base_url}/v/{site['slug']}"

    def event_url(self, event_id: str) -> str:
        return f"{self.app.base_url}/e/{event_id}"

    # ------------------------------------------------------------------ venue API
    def _limit(self, name: str, venue_id: str) -> None:
        self.rl[name].check(venue_id)
        self.rl[name].add(venue_id)

    def site_json(self, site: dict, lang: str) -> dict:
        theme = site_theme(site)
        out = {
            "slug": site["slug"], "url": f"{self.app.base_url}/v/{site['slug']}",
            "display_name": site["display_name"], "logo_text": site["logo_text"],
            "accent": site["accent"], "background": site["background"],
            "tagline": {"ro": site["tagline_ro"], "en": site["tagline_en"]},
            "about": {"ro": site["about_ro"], "en": site["about_en"]},
            "contact": {"email": site["contact_email"], "phone": site["contact_phone"],
                        "instagram_url": site["instagram_url"], "facebook_url": site["facebook_url"]},
            "hide_kronvenue_branding": site["hide_kronvenue_branding"],
            "custom_domain": site["custom_domain"], "domain_verified": site["domain_verified"],
            "created_at": site["created_at"],
            "theme": {
                "text": theme["fg"], "muted": theme["muted"], "surface": theme["surface"], "link": theme["link"],
                "on_accent": theme["on_accent"], "button_edge": theme["edge"], "link_adjusted": theme["link_adjusted"],
                "contrast": {"text": round(contrast_ratio(theme["fg"], theme["bg"]), 2),
                             "link": round(contrast_ratio(theme["link"], theme["bg"]), 2),
                             "button_text": round(contrast_ratio(theme["on_accent"], theme["accent"]), 2)},
            },
        }
        if site["custom_domain"]:
            out["domain_url"] = f"{self.scheme}://{site['custom_domain']}/" if site["domain_verified"] else None
            if not site["domain_verified"]:
                out["dns_records"] = self.dns_records(site, lang)
        return out

    def dns_records(self, site: dict, lang: str) -> list[dict]:
        domain = site["custom_domain"]
        return [
            {"type": "CNAME", "name": domain, "value": self.platform_host, "note": i18n.tr(lang, "site.dns_cname_note")},
            {"type": "TXT", "name": TXT_NAME_PREFIX + domain, "value": TXT_VALUE_PREFIX + site["domain_token"],
             "note": i18n.tr(lang, "site.dns_txt_note")},
        ]

    def api_get(self, req):
        vid = self.app.venue_id(req)
        site = self.by_venue(vid)
        if site is None:
            raise SiteError(404, "not_found", "site.err_none")
        return json_response(self.site_json(site, req.lang))

    def api_put(self, req):
        vid = self.app.venue_id(req)
        self._limit("write", vid)
        body = req.json()
        venue = self.engine.get_venue(vid)
        created = False
        try:
            with self._tx() as c:
                row = c.execute("SELECT * FROM venue_sites WHERE venue_id = ?", (vid,)).fetchone()
                current = dict(row) if row else None
                rec = build_record(body, current, venue)
                if current is None:
                    created = True
                    c.execute(
                        "INSERT INTO venue_sites (venue_id, " + ", ".join(COLUMNS) + ", created_at) VALUES (?, "
                        + ", ".join("?" for _ in COLUMNS) + ", ?)",
                        (vid, *(rec[k] for k in COLUMNS), self._now_iso()))
                else:
                    c.execute("UPDATE venue_sites SET " + ", ".join(f"{k} = ?" for k in COLUMNS) + " WHERE venue_id = ?",
                              (*(rec[k] for k in COLUMNS), vid))
                site = _row(c.execute("SELECT * FROM venue_sites WHERE venue_id = ?", (vid,)).fetchone())
        except sqlite3.IntegrityError as e:
            if "slug" in str(e):
                raise SiteError(409, "slug_taken", "site.err_slug_taken") from None
            raise
        return json_response(self.site_json(site, req.lang), 201 if created else 200)

    def _now_iso(self) -> str:
        return self.app.now().strftime("%Y-%m-%dT%H:%M:%SZ")

    # ------------------------------------------------------------------ custom domain
    def _check_domain_allowed(self, domain: str) -> None:
        host = self.platform_host
        if (domain == host or (host and domain.endswith("." + host)) or domain.endswith(BLOCKED_DOMAIN_SUFFIXES)
                or domain == "localhost"):
            raise SiteError(400, "bad_input", "site.err_domain_reserved")

    def api_domain_request(self, req):
        vid = self.app.venue_id(req)
        self._limit("domain", vid)
        body = req.json()
        if set(body) - {"domain"}:
            raise _bad("site.v_unknown", name=re.sub(r"[^A-Za-z0-9_]", "?", str(sorted(set(body) - {"domain"})[0])[:40]))
        domain = normalise_domain(body.get("domain"))
        if domain is None or len(domain) + len(TXT_NAME_PREFIX) > 253:   # the TXT record name must fit too
            raise _bad("site.v_domain")
        self._check_domain_allowed(domain)
        changed = False
        with self._tx() as c:
            mine = c.execute("SELECT * FROM venue_sites WHERE venue_id = ?", (vid,)).fetchone()
            if mine is None:
                raise SiteError(404, "not_found", "site.err_none")
            if mine["custom_domain"] != domain:
                if mine["custom_domain"] and mine["domain_verified"]:
                    raise SiteError(409, "domain_exists", "site.err_domain_exists")
                other = c.execute("SELECT venue_id, domain_verified FROM venue_sites WHERE custom_domain = ? "
                                  "AND venue_id <> ?", (domain, vid)).fetchone()
                if other is not None:
                    if other["domain_verified"]:
                        raise SiteError(409, "domain_taken", "site.err_domain_taken")
                    # An unverified claim proves nothing: whoever really controls the DNS wins at verification.
                    c.execute("UPDATE venue_sites SET custom_domain = NULL, domain_token = NULL WHERE venue_id = ?",
                              (other["venue_id"],))
                c.execute("UPDATE venue_sites SET custom_domain = ?, domain_token = ?, domain_verified = 0 "
                          "WHERE venue_id = ?", (domain, secrets.token_hex(16), vid))
                changed = True
            site = _row(c.execute("SELECT * FROM venue_sites WHERE venue_id = ?", (vid,)).fetchone())
        out = {"domain": domain, "verified": site["domain_verified"]}
        if not site["domain_verified"]:
            out["records"] = self.dns_records(site, req.lang)
        return json_response(out, 201 if changed else 200)

    def api_domain_verify(self, req):
        vid = self.app.venue_id(req)
        self._limit("domain", vid)
        site = self.by_venue(vid)
        if site is None:
            raise SiteError(404, "not_found", "site.err_none")
        domain = site["custom_domain"]
        if not domain:
            raise SiteError(409, "no_domain", "site.err_no_domain")
        if site["domain_verified"]:
            return json_response({"domain": domain, "verified": True, "message": i18n.tr(req.lang, "site.dns_ok")})
        expected = TXT_VALUE_PREFIX + site["domain_token"]
        try:
            txt = _str_list(self.dns_lookup(TXT_NAME_PREFIX + domain, "TXT"))
            cname = _str_list(self.dns_lookup(domain, "CNAME"))
        except Exception as e:  # a resolver failure is "try later", never a server error
            log.warning("dns lookup failed: %s", type(e).__name__)
            return json_response({"domain": domain, "verified": False, "reason": "lookup_failed",
                                  "message": i18n.tr(req.lang, "site.dns_failed"),
                                  "records": self.dns_records(site, req.lang)})
        found = any(_same(_txt_value(v), expected) for v in txt)
        cname_ok = any(v.strip().rstrip(".").lower() == self.platform_host for v in cname)
        if not found:
            return json_response({"domain": domain, "verified": False, "reason": "txt_not_found", "cname_ok": cname_ok,
                                  "message": i18n.tr(req.lang, "site.dns_txt_missing"),
                                  "records": self.dns_records(site, req.lang)})
        with self._tx() as c:
            done = c.execute("UPDATE venue_sites SET domain_verified = 1 WHERE venue_id = ? AND custom_domain = ? "
                             "AND domain_token = ?", (vid, domain, site["domain_token"]))
            if done.rowcount != 1:  # the claim was replaced or released while we were looking
                raise SiteError(409, "no_domain", "site.err_no_domain")
        return json_response({"domain": domain, "verified": True, "cname_ok": cname_ok,
                              "message": i18n.tr(req.lang, "site.dns_ok")})

    def api_domain_release(self, req):
        vid = self.app.venue_id(req)
        with self._tx() as c:
            done = c.execute("UPDATE venue_sites SET custom_domain = NULL, domain_token = NULL, domain_verified = 0 "
                             "WHERE venue_id = ?", (vid,))
            if done.rowcount != 1:
                raise SiteError(404, "not_found", "site.err_none")
        return json_response({"custom_domain": None, "domain_verified": False})

    # ------------------------------------------------------------------ public data
    def public_events(self, venue_id: str) -> list[dict]:
        """Upcoming public published events of one venue. The engine already filters; the checks are repeated so a
        private or draft event can never reach a public page even if that contract changes."""
        now = self.app.now()
        out = []
        for ev in self.engine.list_public_events():
            if ev.get("venue_id") != venue_id or ev.get("visibility") != "public" or ev.get("status") != "published":
                continue
            try:
                starts = datetime.fromisoformat(ev["starts_at"])
            except (KeyError, TypeError, ValueError):
                continue
            if starts.tzinfo is None:
                starts = starts.replace(tzinfo=timezone.utc)
            if starts <= now:
                continue
            out.append(ev)
            if len(out) >= MAX_EVENTS:
                break
        return out

    def _venue_or_404(self, site: dict) -> dict:
        try:
            return self.engine.get_venue(site["venue_id"])
        except EngineError:
            raise ApiError(404, "not_found", "api.not_found") from None

    # ------------------------------------------------------------------ responses
    @staticmethod
    def _cacheable(req, body: bytes, ctype: str, cache: str, vary: str) -> Response:
        etag = _etag(body)
        headers = [("ETag", etag), ("Cache-Control", cache), ("Vary", vary)]
        match = req.headers.get("if-none-match", "")
        if match and any(t.strip() in ("*", etag, "W/" + etag) for t in match.split(",")):
            return Response(304, b"", ctype, headers)
        return Response(200, body, ctype, headers)

    def page_slug(self, req, slug):
        site = self.by_slug(slug)
        if site is None:
            raise ApiError(404, "not_found", "api.not_found")
        return self.render_page(req, site, custom=False)

    def page_root(self, req):
        site = self.site_for_host(req)
        if site is None:
            return self.app.page_home(req)  # any other host: the normal landing page
        return self.render_page(req, site, custom=True)

    def theme_response(self, req, slug):
        site = self.by_slug(slug)
        if site is None:
            raise ApiError(404, "not_found", "api.not_found")
        css = theme_css(site)
        # Only a URL that names the current content (?v=hash, as the page writes it) may be cached for good.
        cache = "public, max-age=31536000, immutable" if req.query.get("v") == theme_hash(css) else "public, max-age=60"
        return self._cacheable(req, css.encode("utf-8"), MIME[".css"], cache, "Accept-Encoding")

    def robots_root(self, req):
        site = self.site_for_host(req)
        if site is None:
            return self.app.robots(req)
        text = ("User-agent: *\nDisallow: /api/\nDisallow: /t/\nDisallow: /dashboard\nDisallow: /start\n"
                f"Sitemap: {self.home_url(site)}sitemap.xml\n")
        return Response(200, text.encode("utf-8"), "text/plain; charset=utf-8", [("Cache-Control", "public, max-age=3600")])

    def sitemap_slug(self, req, slug):
        site = self.by_slug(slug)
        if site is None:
            raise ApiError(404, "not_found", "api.not_found")
        return self.sitemap_response(req, site, custom=False)

    def sitemap_root(self, req):
        site = self.site_for_host(req)
        if site is None:
            raise ApiError(404, "not_found", "api.not_found")
        return self.sitemap_response(req, site, custom=True)

    def sitemap_response(self, req, site: dict, *, custom: bool) -> Response:
        venue = self._venue_or_404(site)
        if venue.get("onboarding") != "active":
            raise ApiError(404, "not_found", "api.not_found")
        if custom:  # a sitemap may only list addresses on its own host; checkout lives on the main host
            entries = [(self.home_url(site), None)]
        else:
            entries = [(f"{self.app.base_url}/v/{site['slug']}", None)]
            for ev in self.public_events(site["venue_id"]):
                entries.append((self.event_url(ev["id"]), (ev.get("published_at") or "")[:10] or None))
        rows = "".join(
            f"<url><loc>{xml_escape(loc)}</loc>" + (f"<lastmod>{xml_escape(mod)}</lastmod>" if mod else "") + "</url>"
            for loc, mod in entries)
        xml = ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
               + rows + "</urlset>\n")
        return self._cacheable(req, xml.encode("utf-8"), "application/xml; charset=utf-8", SITEMAP_CACHE,
                               "Accept-Encoding")

    # ------------------------------------------------------------------ the page
    def render_page(self, req, site: dict, *, custom: bool) -> Response:
        lang = req.lang
        other = "en" if lang == "ro" else "ro"
        L, esc = pages.L, pages.esc
        venue = self._venue_or_404(site)
        events = self.public_events(site["venue_id"])
        theme = site_theme(site)
        css_v = theme_hash(theme_css(site))
        name = site["display_name"]
        base = self.app.base_url

        def pick(prefix: str) -> str:
            return site.get(f"{prefix}_{lang}") or site.get(f"{prefix}_{other}") or ""

        tagline, about = pick("tagline"), pick("about")
        home = self.home_url(site)
        home_href = "/" if custom else f"/v/{site['slug']}"
        url_ro, url_en = home, home + ("&" if "?" in home else "?") + "lang=en"
        canonical = url_ro if lang == "ro" else url_en
        title = i18n.tr(lang, "site.title_default", name=name)
        lead_in = tagline if not tagline or tagline[-1] in ".!?" or not about else tagline + "."
        desc = _snippet(" ".join(x for x in (lead_in, about) if x)) or i18n.tr(lang, "site.meta_default", name=name)
        indexable = venue.get("onboarding") == "active"
        place = ", ".join(x for x in (venue.get("address"), venue.get("city")) if x)

        # --- events
        cards, ld = [], []
        for ev in events:
            href = f"{base}/e/{ev['id']}" if custom else f"/e/{ev['id']}"
            free = not ev["price_bani"]
            sold_out = ev["remaining"] <= 0
            price = L(lang, "common.free") if free else esc(pages.money(ev["price_bani"], lang))
            fee_line = "" if free else (
                '<span class="muted">' + L(lang, "site.price_total",
                                           total=pages.money(pricing.quote_order(ev["price_bani"], 1).total, lang))
                + "</span>")
            action = (f'<span class="badge">{L(lang, "site.sold_out")}</span>' if sold_out else
                      f'<a class="btn primary" href="{esc(href)}">{L(lang, "site.buy")}'
                      f'<span class="vh">: {esc(ev["title"])}</span></a>')
            cards.append(
                f'<li class="card ev"><h3><a href="{esc(href)}">{esc(ev["title"])}</a></h3>'
                f'<p class="meta"><time datetime="{esc(ev["starts_at"])}">{esc(pages.fmt_when(ev["starts_at"], lang))}</time></p>'
                f'<p class="price"><strong>{price}</strong> {fee_line}</p><p class="act">{action}</p></li>')
            ld.append(self.event_ld(ev, venue, site, home))
        events_html = (f'<ul class="list">{"".join(cards)}</ul>' if cards
                       else f'<p class="muted">{L(lang, "site.events_none")}</p>')

        # --- about and contact
        about_html = ""
        if about:
            paras = "".join(f"<p>{esc(p).replace(chr(10), '<br>')}</p>" for p in about.split("\n\n"))
            about_html = (f'<section class="about" aria-labelledby="about-h"><h2 id="about-h">{L(lang, "site.about_h")}</h2>'
                          f"{paras}</section>")
        rows = []
        if place:
            map_url = "https://www.google.com/maps/search/?" + urlencode({"api": "1", "query": place})
            rows.append(f'<div><dt>{L(lang, "site.address")}</dt><dd>{esc(place)} '
                        f'<a href="{esc(map_url)}" rel="noopener noreferrer">{L(lang, "site.map")}</a></dd></div>')
        if site["contact_email"]:
            e = site["contact_email"]
            rows.append(f'<div><dt>{L(lang, "site.email")}</dt><dd><a href="mailto:{esc(e)}">{esc(e)}</a></dd></div>')
        if site["contact_phone"]:
            p = site["contact_phone"]
            rows.append(f'<div><dt>{L(lang, "site.phone")}</dt><dd><a href="tel:{esc(tel_href(p))}">{esc(p)}</a></dd></div>')
        for field, key in (("instagram_url", "site.instagram"), ("facebook_url", "site.facebook")):
            u = site[field]
            if u:
                shown = u[len("https://"):] if u.startswith("https://") else u
                rows.append(f'<div><dt>{L(lang, key)}</dt><dd><a href="{esc(u)}" rel="noopener noreferrer">{esc(shown)}</a></dd></div>')
        contact_html = (f'<section aria-labelledby="contact-h"><h2 id="contact-h">{L(lang, "site.contact_h")}</h2>'
                        f'<dl class="contact">{"".join(rows)}</dl></section>') if rows else ""

        brand = ("" if site["hide_kronvenue_branding"]
                 else f'<p><a href="{esc(base)}/" rel="noopener">{L(lang, "site.footer_by")}</a></p>')
        lead = f'<p class="lead">{esc(tagline)}</p>' if tagline else ""
        robots = "" if indexable else '<meta name="robots" content="noindex, nofollow">\n'
        locale, locale_alt = ("ro_RO", "en_US") if lang == "ro" else ("en_US", "ro_RO")

        markup = f"""<!doctype html>
<html lang="{esc(lang)}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)}</title>
<meta name="description" content="{esc(desc)}">
{robots}<link rel="canonical" href="{esc(canonical)}">
<link rel="alternate" hreflang="ro" href="{esc(url_ro)}">
<link rel="alternate" hreflang="en" href="{esc(url_en)}">
<link rel="alternate" hreflang="x-default" href="{esc(url_ro)}">
<meta property="og:type" content="website">
<meta property="og:site_name" content="{esc(name)}">
<meta property="og:title" content="{esc(title)}">
<meta property="og:description" content="{esc(desc)}">
<meta property="og:url" content="{esc(canonical)}">
<meta property="og:locale" content="{locale}">
<meta property="og:locale:alternate" content="{locale_alt}">
<meta name="twitter:card" content="summary">
<meta name="twitter:title" content="{esc(title)}">
<meta name="twitter:description" content="{esc(desc)}">
<meta name="theme-color" content="{esc(theme['bg'])}">
<meta name="color-scheme" content="{esc(theme['scheme'])}">
<link rel="icon" href="data:,">
<link rel="stylesheet" href="/v/{esc(site['slug'])}/theme.css?v={css_v}">
{chr(10).join(ld)}
</head>
<body data-page="site">
<a class="skip" href="#main">{L(lang, 'a11y.skip')}</a>
<header class="site"><div class="wrap bar">
  <a class="brand" href="{esc(home_href)}">{esc(site['logo_text'] or name)}</a>
  <nav aria-label="{L(lang, 'site.nav_aria')}"><a class="lang" href="?lang={other}" hreflang="{other}" lang="{other}" aria-label="{L(lang, 'lang.switch_label')}">{L(lang, 'lang.switch')}</a></nav>
</div></header>
<main id="main" class="wrap" tabindex="-1">
<section class="hero"><h1>{esc(name)}</h1>{lead}</section>
<section aria-labelledby="events-h"><h2 id="events-h">{L(lang, 'site.events_h')}</h2>
{events_html}
</section>
{about_html}
{contact_html}
</main>
<footer class="site"><div class="wrap">
<p>{esc(name)}</p>
{brand}</div></footer>
</body>
</html>
"""
        return self._cacheable(req, markup.encode("utf-8"), "text/html; charset=utf-8", PAGE_CACHE,
                               "Accept-Language, Cookie, Host")

    def event_ld(self, ev: dict, venue: dict, site: dict, home: str) -> str:
        """schema.org Event for one public event (real fields only)."""
        url = self.event_url(ev["id"])
        price = f"{ev['price_bani'] // 100}.{ev['price_bani'] % 100:02d}"
        offer = {"@type": "Offer", "url": url, "price": price, "priceCurrency": ev.get("currency") or "RON",
                 "availability": "https://schema.org/InStock" if ev["remaining"] > 0 else "https://schema.org/SoldOut"}
        if ev.get("published_at"):
            offer["validFrom"] = ev["published_at"]
        place: dict = {"@type": "Place", "name": venue.get("name") or site["display_name"]}
        if venue.get("address") or venue.get("city"):
            addr = {"@type": "PostalAddress", "addressCountry": "RO"}
            if venue.get("address"):
                addr["streetAddress"] = venue["address"]
            if venue.get("city"):
                addr["addressLocality"] = venue["city"]
            place["address"] = addr
        return _json_ld({
            "@context": "https://schema.org", "@type": "Event", "name": ev["title"], "startDate": ev["starts_at"],
            "eventStatus": "https://schema.org/EventScheduled",
            "eventAttendanceMode": "https://schema.org/OfflineEventAttendanceMode", "url": url, "location": place,
            "organizer": {"@type": "Organization", "name": site["display_name"], "url": home}, "offers": offer})


# --------------------------------------------------------------------------- extension entry point

def routes(app):
    svc = Sites(app)
    app.ext_sites = svc
    slug = r"([a-z0-9-]{3,40})"
    return [
        ("GET", r"/", svc.page_root),
        ("GET", r"/robots\.txt", svc.robots_root),
        ("GET", r"/sitemap\.xml", svc.sitemap_root),
        ("GET", rf"/v/{slug}/?", svc.page_slug),
        ("GET", rf"/v/{slug}/theme\.css", svc.theme_response),
        ("GET", rf"/v/{slug}/sitemap\.xml", svc.sitemap_slug),
        ("GET", r"/api/venues/me/site", svc.api_get),
        ("PUT", r"/api/venues/me/site", svc.api_put),
        ("POST", r"/api/venues/me/site/domain", svc.api_domain_request),
        ("DELETE", r"/api/venues/me/site/domain", svc.api_domain_release),
        ("POST", r"/api/venues/me/site/domain/verify", svc.api_domain_verify),
    ]
