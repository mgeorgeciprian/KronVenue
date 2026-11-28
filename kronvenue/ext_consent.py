"""Marketing consent (extension): the buyer's opt-in to news and offers FROM THE VENUE, by email and/or SMS.

Plugged in by kronvenue.api (`App.EXTENSIONS`). Rules followed (GDPR art. 4(11), 6(1)(a), 7; Romanian Law 506/2004 art. 12):
- Checkout shows two SEPARATE checkboxes (email, SMS), never ticked in advance and never needed to buy: a checkout without
  them is exactly the checkout it always was. SMS can only be ticked with a valid phone number. The consent is given to the
  VENUE (the controller; its name is in the text) and is never shared with another venue.
- Stored per consent (`marketing_consents`): venue, channel, contact (lower-case email or E.164 phone), source 'checkout' +
  order id, the text version and the exact wording the buyer saw in their language, given_at, KEYED hashes of the IP
  address and user agent (never the raw values), withdrawn_at and withdraw_source. Stored only when ticked.
- One ACTIVE consent per (venue, channel, contact), enforced by a partial unique index: ticking again refreshes it. A
  withdrawal is final for that row; only a new tick at a later checkout creates a new consent.
- Email double opt-in (per venue `email_double_opt_in`, default ON): the email consent stays pending until the buyer opens
  the link in a confirmation email (written to the outbox folder like the ticket emails and delivered by the mail sender,
  kronvenue/mailer.py, when SMTP is configured) and confirms. Only confirmed consents are in the audience. SMS consent is recorded as given at checkout; a
  confirmation SMS needs an SMS provider, which does not exist yet.
- Withdrawal: GET (a page with one button) / POST (does it) /unsubscribe/<token>. No login, idempotent, tokens never
  expire, the page names the venue and the channel; a mail client's RFC 8058 one-click POST works too. The ticket page
  links to /t/<order>/marketing, which lists the venue's consents for the order's email and phone with withdraw buttons.

Tokens: base64url(consent id [16 bytes] + HMAC-SHA256(K, purpose + 0x00 + consent id)[:16]), 43 characters, where
K = HMAC-SHA256(master secret, "kronvenue/consent/v1") (the 'consent' key) and purpose is "unsubscribe" or "confirm",
so an unsubscribe link never confirms and the other way round.

Buyer pages
  GET/POST /unsubscribe/<token>         one-click withdrawal
  GET/POST /consent/confirm/<token>     email double opt-in (the link is good for CONFIRM_DAYS after the tick)
  GET/POST /t/<order>/marketing         'Manage your marketing preferences' (the order id is the capability)
  GET      /privacy/<slug or venue id>  the venue's privacy page: a link to its own notice if it gave one, else a
                                        TEMPLATE with marked gaps the venue must complete (not legal advice)
Venue (X-Venue-Key). PERSONAL DATA: only the venue's own contacts, rate limited per venue, logged without the contact values
  GET /api/venues/me/audience           ?channel=email|sms&limit=1..1000&offset= : confirmed, not withdrawn contacts
  GET /api/venues/me/audience.csv       ?channel=email|sms : the same as CSV (cells starting = + - @ tab CR are neutralised)
  GET/PUT /api/venues/me/marketing      counts, and the settings {email_double_opt_in, privacy_url}
Checkout: POST /api/checkout takes `marketing_email`, `marketing_sms` (only JSON `true` counts), `consent_version` and
`consent_lang` (what the form showed). The consent is stored AFTER a successful checkout, from this API layer (the engine is
not touched); nothing about it can fail or change a sale.

No campaign is ever SENT here (no email or SMS provider yet). A future sender uses `unsubscribe_url()` and
`list_unsubscribe_headers()` for the one-click link of every message.
"""
from __future__ import annotations

import base64
import binascii
import csv
import hashlib
import hmac
import io
import json
import logging
import os
import re
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr, formatdate
from urllib.parse import parse_qs, quote, urlsplit

from . import db, i18n, pages
from .api import ApiError, RateLimiter, Response, json_response
from .engine import EngineError

log = logging.getLogger("kronvenue")

CHANNELS = ("email", "sms")
CURRENT_VERSION = "v1"          # the checkbox wording shown now; never edit a version's texts, add v2 keys instead
VERSIONS = ("v1",)              # every version ever shown (the stored wording is rebuilt from these texts)
CONFIRM_DAYS = 30               # a double opt-in link is good this long after the (latest) tick
RESEND_HOURS = 24               # at most one confirmation email per consent in this window
PAGE_DEFAULT, PAGE_MAX = 500, 1000
EXPORT_MAX = 100_000
PRIVACY_URL_MAX = 300
MAC_LEN = 16
LIMITS = {                      # name -> (calls, seconds); App(limits=...) can override any of them
    "consent_audience": (30, 600),      # per venue: personal data, a person needs few calls
    "consent_export": (10, 3600),       # per venue
    "consent_read": (120, 600),         # per venue: counts and settings (no personal data)
    "consent_write": (60, 3600),        # per venue: settings changes
    "consent_token_fail": (30, 600),    # per IP: wrong unsubscribe / confirm links
    "consent_manage": (60, 600),        # per IP: withdrawals from the ticket page
}
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")
CSV_DANGER = ("=", "+", "-", "@", "\t", "\r")
_HEADER_BAD = re.compile(r"[\x00-\x1f\x7f-\x9f  ]+")
_URL_BAD = re.compile(r"[\s\x00-\x1f\x7f-\x9f\"'<>\\^`{|}]")

# --------------------------------------------------------------------------- texts (Romanian and English)
# consent.v1_* is the wording of version v1: what the buyer saw is rebuilt from it and stored with every consent, so these
# texts must never change. A new wording is a new set of keys (consent.v2_*) plus CURRENT_VERSION = "v2".
_RO = {
    "consent.v1_h": "Noutăți de la {venue} (opțional)",
    "consent.v1_email": "Vreau să primesc pe email noutăți și oferte de la {venue}.",
    "consent.v1_sms": "Vreau să primesc prin SMS noutăți și oferte de la {venue}.",
    "consent.v1_doi": "Pentru email îți trimitem întâi un link de confirmare.",
    "consent.v1_explain": "Poți cumpăra biletele și fără să bifezi. Mesajele le trimite {venue}, nu KronVenue. Te poți "
                          "dezabona oricând, cu un clic, din orice mesaj sau de pe pagina biletelor. Detalii: {privacy}.",
    "consent.v1_privacy": "politica de confidențialitate",
    # checkout form (not part of the stored wording)
    "consent.sms_needs_phone": "Pentru SMS, scrie mai sus un număr de telefon valid.",
    "consent.venue_fallback": "locația",
    # channel words
    "consent.ch_email": "Email", "consent.ch_sms": "SMS",
    "consent.by_email": "pe email", "consent.by_sms": "prin SMS",
    # ticket page and 'manage your preferences'
    "consent.manage_link": "Gestionează preferințele de marketing",
    "consent.manage_h": "Preferințe de marketing",
    "consent.manage_intro": "Ce ai acceptat să primești de la {venue}, pentru datele de contact din această comandă.",
    "consent.st_active": "Abonat din {when}",
    "consent.st_pending": "Așteaptă confirmarea din emailul trimis",
    "consent.st_none": "Nu ești abonat",
    "consent.st_withdrawn": "Dezabonat pe {when}",
    "consent.withdraw_email": "Dezabonează-mă de la email",
    "consent.withdraw_sms": "Dezabonează-mă de la SMS",
    "consent.again": "Te poți abona din nou bifând căsuța la următoarea cumpărare.",
    "consent.back_tickets": "Înapoi la bilete",
    # unsubscribe and confirm pages
    "consent.unsub_title": "Dezabonare",
    "consent.unsub_q": "Nu mai vrei noutăți și oferte {by} de la {venue}?",
    "consent.unsub_for": "Pentru {contact}.",
    "consent.unsub_btn": "Da, dezabonează-mă",
    "consent.unsub_note": "Un singur clic, fără cont. Biletele și emailurile despre comenzi nu sunt afectate.",
    "consent.done": "Gata. {venue} nu îți mai trimite noutăți și oferte {by}.",
    "consent.already": "Ești deja dezabonat: {venue} nu îți mai trimite noutăți și oferte {by} (din {when}).",
    "consent.bad_link_h": "Linkul nu este valid",
    "consent.bad_link_p": "Verifică dacă ai copiat tot linkul din mesaj. Te poți dezabona și de pe pagina biletelor.",
    "consent.confirm_title": "Confirmă abonarea",
    "consent.confirm_q": "Confirmi că vrei să primești pe email noutăți și oferte de la {venue}?",
    "consent.confirm_btn": "Da, confirm",
    "consent.confirm_ignore": "Dacă nu ai cerut tu asta, închide pagina: fără confirmare nu primești nimic.",
    "consent.confirmed": "Mulțumim! Abonarea pe email la noutățile de la {venue} este confirmată. Te poți dezabona "
                         "oricând, cu un clic.",
    "consent.confirm_gone": "Această abonare a fost anulată, deci nu mai e nimic de confirmat.",
    "consent.confirm_expired": "Linkul de confirmare a expirat (este valabil {days} de zile). Bifează din nou căsuța la "
                               "următoarea cumpărare.",
    # the confirmation email (plain text, written to the outbox; the mail sender delivers it when SMTP is configured)
    "consent.mail_from": "{venue} prin KronVenue",
    "consent.mail_subject": "Confirmă abonarea la noutățile de la {venue}",
    "consent.mail_body": "Bună,\n\nAi cerut să primești pe email noutăți și oferte de la {venue}. Confirmă aici:\n{url}\n\n"
                         "Linkul este valabil {days} de zile. Dacă nu ai cerut tu asta, ignoră mesajul: fără confirmare "
                         "nu primești nimic.\n\n{venue}, prin KronVenue\n",
    # venue dashboard (consentdash.js)
    "consent.dash_h": "Abonați la noutăți",
    "consent.dash_counts": "Abonați prin email: {email}, prin SMS: {sms}",
    "consent.dash_pending": "Emailuri care așteaptă confirmarea: {n}",
    "consent.dash_coming": "Trimiterea campaniilor vine în curând. Până atunci, exportă lista ca s-o folosești cu "
                           "propriul instrument, doar pentru persoanele care au fost de acord.",
    "consent.dash_unsub": "Fiecare rând din export are linkul lui de dezabonare: pune-l în fiecare mesaj.",
    "consent.dash_sms_note": "Acordul pentru SMS se înregistrează la cumpărare. Un SMS de confirmare va fi posibil când "
                             "vom avea un furnizor de SMS.",
    "consent.dash_export_email": "Exportă emailurile (CSV)",
    "consent.dash_export_sms": "Exportă telefoanele (CSV)",
    "consent.dash_export_fail": "Exportul nu a reușit. Încearcă din nou.",
    "consent.dash_doi": "Confirmare dublă pentru email (recomandat în UE)",
    "consent.dash_doi_hint": "Cumpărătorul primește un email cu un link de confirmare. Doar adresele confirmate intră în "
                             "listă.",
    "consent.dash_privacy_l": "Adresa politicii tale de confidențialitate (opțional)",
    "consent.dash_privacy_hint": "Începe cu https://. Fără ea, cumpărătorii văd un șablon pe care trebuie să-l completezi.",
    "consent.dash_privacy_view": "Vezi pagina de confidențialitate",
    "consent.dash_save": "Salvează",
    "consent.dash_saved": "Salvat.",
    # API errors
    "consent.v_channel": "channel trebuie să fie email sau sms.",
    "consent.v_doi": "email_double_opt_in trebuie să fie true sau false.",
    "consent.v_privacy_url": "Adresa trebuie să înceapă cu https:// și să aibă cel mult {n} de caractere.",
    # the privacy page (a TEMPLATE until the venue gives its own notice)
    "consent.pp_title": "Confidențialitate: {venue}",
    "consent.pp_own": "Politica de confidențialitate completă a locației {venue} este aici:",
    "consent.pp_template": "Șablon, nu consultanță juridică. {venue} trebuie să completeze părțile dintre paranteze drepte "
                           "și să verifice textul, eventual cu un jurist.",
    "consent.pp_who_h": "Cine răspunde de datele tale",
    "consent.pp_who": "Operatorul datelor este {who}.",
    "consent.pp_tax": "CUI {id}",
    "consent.pp_contact": "Contact pentru date personale: {contact}.",
    "consent.pp_contact_todo": "[de completat: o adresă de email pentru întrebări despre datele personale]",
    "consent.pp_processor": "KronVenue vinde biletele și păstrează lista de abonați în numele locației {venue}, ca "
                            "persoană împuternicită.",
    "consent.pp_mk_h": "Noutăți și oferte (doar dacă ai bifat)",
    "consent.pp_mk": "Dacă ai bifat la cumpărare, {venue} îți poate trimite noutăți și oferte pe canalul ales: email, SMS "
                     "sau amândouă. Temeiul este consimțământul tău (art. 6 alin. (1) lit. a) din GDPR și Legea "
                     "506/2004). Bifa nu este o condiție pentru cumpărare.",
    "consent.pp_kept": "Se păstrează: adresa de email sau numărul de telefon, data, textul exact pe care l-ai văzut și o "
                       "amprentă criptată a adresei IP și a browserului (nu adresa IP).",
    "consent.pp_out_h": "Cum te dezabonezi",
    "consent.pp_out": "Cu un clic, din linkul din orice mesaj sau de pe pagina biletelor (Gestionează preferințele de "
                      "marketing). Fără cont și fără costuri. Mesajele trimise înainte de dezabonare rămân legale.",
    "consent.pp_keep_h": "Cât timp se păstrează datele",
    "consent.pp_keep_todo": "[de completat de {venue}: de exemplu, până la dezabonare, apoi dovada acordului încă 3 ani]",
    "consent.pp_rights_h": "Drepturile tale",
    "consent.pp_rights": "Ai dreptul de acces, rectificare, ștergere, restricționare, portabilitate și opoziție și îți poți "
                         "retrage acordul oricând. Poți depune plângere la ANSPDCP (dataprotection.ro).",
    "consent.pp_more_todo": "[de completat de {venue}: alte scopuri, alți destinatari, transferuri în afara UE, dacă "
                            "există]",
    "consent.pp_about": "Despre {venue}",
}
_EN = {
    "consent.v1_h": "News from {venue} (optional)",
    "consent.v1_email": "Email me news and offers from {venue}.",
    "consent.v1_sms": "Text me (SMS) news and offers from {venue}.",
    "consent.v1_doi": "For email we first send you a confirmation link.",
    "consent.v1_explain": "You can buy your tickets without ticking. {venue} sends the messages, not KronVenue. Unsubscribe "
                          "any time with one click, from any message or from your ticket page. Details: {privacy}.",
    "consent.v1_privacy": "privacy notice",
    "consent.sms_needs_phone": "For SMS, enter a valid phone number above.",
    "consent.venue_fallback": "the venue",
    "consent.ch_email": "Email", "consent.ch_sms": "SMS",
    "consent.by_email": "by email", "consent.by_sms": "by SMS",
    "consent.manage_link": "Manage your marketing preferences",
    "consent.manage_h": "Marketing preferences",
    "consent.manage_intro": "What you agreed to receive from {venue}, for the contact details of this order.",
    "consent.st_active": "Subscribed since {when}",
    "consent.st_pending": "Waiting for you to confirm from the email we sent",
    "consent.st_none": "Not subscribed",
    "consent.st_withdrawn": "Unsubscribed on {when}",
    "consent.withdraw_email": "Unsubscribe me from email",
    "consent.withdraw_sms": "Unsubscribe me from SMS",
    "consent.again": "To subscribe again, tick the box at your next purchase.",
    "consent.back_tickets": "Back to your tickets",
    "consent.unsub_title": "Unsubscribe",
    "consent.unsub_q": "Stop news and offers {by} from {venue}?",
    "consent.unsub_for": "For {contact}.",
    "consent.unsub_btn": "Yes, unsubscribe me",
    "consent.unsub_note": "One click, no account. Your tickets and order emails are not affected.",
    "consent.done": "Done. {venue} will no longer send you news and offers {by}.",
    "consent.already": "You are already unsubscribed: {venue} no longer sends you news and offers {by} (since {when}).",
    "consent.bad_link_h": "This link is not valid",
    "consent.bad_link_p": "Check that you copied the whole link from the message. You can also unsubscribe from your "
                          "ticket page.",
    "consent.confirm_title": "Confirm your subscription",
    "consent.confirm_q": "Do you confirm that you want news and offers from {venue} by email?",
    "consent.confirm_btn": "Yes, I confirm",
    "consent.confirm_ignore": "If you did not ask for this, close this page: without confirmation you get nothing.",
    "consent.confirmed": "Thank you! Your email subscription to news from {venue} is confirmed. You can unsubscribe any "
                         "time with one click.",
    "consent.confirm_gone": "This subscription was cancelled, so there is nothing to confirm.",
    "consent.confirm_expired": "This confirmation link has expired (it is valid for {days} days). Tick the box again at "
                               "your next purchase.",
    "consent.mail_from": "{venue} via KronVenue",
    "consent.mail_subject": "Confirm news from {venue}",
    "consent.mail_body": "Hello,\n\nYou asked to receive news and offers from {venue} by email. Confirm here:\n{url}\n\n"
                         "The link is valid for {days} days. If you did not ask for this, ignore this message: without "
                         "confirmation you get nothing.\n\n{venue}, via KronVenue\n",
    "consent.dash_h": "News subscribers",
    "consent.dash_counts": "Email subscribers: {email}, SMS: {sms}",
    "consent.dash_pending": "Emails waiting for confirmation: {n}",
    "consent.dash_coming": "Sending campaigns is coming; export the list to use it with your own tool, only for people who "
                           "agreed.",
    "consent.dash_unsub": "Every row of the export has its own unsubscribe link: put it in every message.",
    "consent.dash_sms_note": "SMS consent is recorded at checkout. A confirmation SMS needs an SMS provider, which comes "
                             "later.",
    "consent.dash_export_email": "Export emails (CSV)",
    "consent.dash_export_sms": "Export phone numbers (CSV)",
    "consent.dash_export_fail": "The export failed. Try again.",
    "consent.dash_doi": "Double opt-in for email (recommended in the EU)",
    "consent.dash_doi_hint": "The buyer gets an email with a confirmation link. Only confirmed addresses go on the list.",
    "consent.dash_privacy_l": "Address of your privacy notice (optional)",
    "consent.dash_privacy_hint": "Starts with https://. Without it, buyers see a template that you must complete.",
    "consent.dash_privacy_view": "View the privacy page",
    "consent.dash_save": "Save",
    "consent.dash_saved": "Saved.",
    "consent.v_channel": "channel must be email or sms.",
    "consent.v_doi": "email_double_opt_in must be true or false.",
    "consent.v_privacy_url": "The address must start with https:// and have at most {n} characters.",
    "consent.pp_title": "Privacy: {venue}",
    "consent.pp_own": "The full privacy notice of {venue} is here:",
    "consent.pp_template": "Template, not legal advice. {venue} must complete the parts in square brackets and check the "
                           "text, ideally with a lawyer.",
    "consent.pp_who_h": "Who is responsible for your data",
    "consent.pp_who": "The controller of your data is {who}.",
    "consent.pp_tax": "tax ID {id}",
    "consent.pp_contact": "Contact for personal data: {contact}.",
    "consent.pp_contact_todo": "[to complete: an email address for questions about personal data]",
    "consent.pp_processor": "KronVenue sells the tickets and keeps the subscriber list on behalf of {venue}, as its "
                            "processor.",
    "consent.pp_mk_h": "News and offers (only if you ticked)",
    "consent.pp_mk": "If you ticked at checkout, {venue} may send you news and offers on the channel you chose: email, SMS "
                     "or both. The legal basis is your consent (GDPR art. 6(1)(a) and Romanian Law 506/2004). Ticking is "
                     "not a condition of buying.",
    "consent.pp_kept": "What is kept: your email address or phone number, the date, the exact text you saw, and a keyed "
                       "fingerprint of your IP address and browser (not the IP address).",
    "consent.pp_out_h": "How to unsubscribe",
    "consent.pp_out": "With one click, from the link in any message or from your ticket page (Manage your marketing "
                      "preferences). No account and no cost. Messages sent before you unsubscribed stay lawful.",
    "consent.pp_keep_h": "How long data is kept",
    "consent.pp_keep_todo": "[to complete by {venue}: for example, until you unsubscribe, then the proof of consent for 3 "
                            "more years]",
    "consent.pp_rights_h": "Your rights",
    "consent.pp_rights": "You have the right of access, rectification, erasure, restriction, portability and objection, and "
                         "you can withdraw your consent at any time. You can complain to the Romanian authority ANSPDCP "
                         "(dataprotection.ro).",
    "consent.pp_more_todo": "[to complete by {venue}: other purposes, other recipients, transfers outside the EU, if any]",
    "consent.pp_about": "About {venue}",
}
if "consent.v1_email" not in i18n.RO:      # a reload of this module must not register twice
    i18n.register("consent.", _RO, _EN)

SCHEMA = """
CREATE TABLE IF NOT EXISTS marketing_consents (
  id               TEXT PRIMARY KEY,
  venue_id         TEXT NOT NULL REFERENCES venues(id),
  channel          TEXT NOT NULL CHECK (channel IN ('email','sms')),
  contact          TEXT NOT NULL,
  source           TEXT NOT NULL CHECK (source IN ('checkout')),
  order_id         TEXT,
  text_version     TEXT NOT NULL,
  wording          TEXT NOT NULL,
  lang             TEXT NOT NULL CHECK (lang IN ('ro','en')),
  given_at         TEXT NOT NULL,
  first_given_at   TEXT NOT NULL,
  double_opt_in    INTEGER NOT NULL DEFAULT 0 CHECK (double_opt_in IN (0,1)),
  confirmed_at     TEXT,
  confirm_sent_at  TEXT,
  ip_hash          TEXT,
  user_agent_hash  TEXT,
  withdrawn_at     TEXT,
  withdraw_source  TEXT CHECK (withdraw_source IS NULL OR withdraw_source IN ('unsubscribe_link','ticket_page')),
  CHECK (channel = 'email' OR contact LIKE '+%'),
  CHECK ((withdrawn_at IS NULL) = (withdraw_source IS NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS marketing_consents_active ON marketing_consents (venue_id, channel, contact)
  WHERE withdrawn_at IS NULL;
CREATE INDEX IF NOT EXISTS marketing_consents_audience ON marketing_consents (venue_id, channel, given_at);
CREATE INDEX IF NOT EXISTS marketing_consents_contact ON marketing_consents (contact);

CREATE TABLE IF NOT EXISTS marketing_settings (
  venue_id            TEXT PRIMARY KEY REFERENCES venues(id),
  email_double_opt_in INTEGER NOT NULL DEFAULT 1 CHECK (email_double_opt_in IN (0,1)),
  privacy_url         TEXT,
  updated_at          TEXT NOT NULL
);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the tables (idempotent). Never call it inside a transaction: executescript commits."""
    conn.executescript(SCHEMA)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


_E164 = re.compile(r"\+[1-9][0-9]{7,14}")


def neutralise_cell(value) -> str:
    """A CSV cell that a spreadsheet cannot run as a formula: text starting with = + - @ tab or CR gets a leading '.
    A plain E.164 phone number (+ then digits only) cannot be a formula, so it stays as it is and remains usable."""
    s = "" if value is None else str(value)
    if _E164.fullmatch(s):
        return s
    return "'" + s if s.startswith(CSV_DANGER) else s


def mask_contact(channel: str, contact: str) -> str:
    """'i***@gmail.com' / '+40******456': enough for the buyer to recognise, not the full value."""
    if channel == "email":
        local, _, domain = contact.partition("@")
        return f"{local[:1]}***@{domain}"
    return contact[:3] + "*" * max(0, len(contact) - 6) + contact[-3:]


def _with_html(lang: str, key: str, slot: str, html: str, **kw) -> str:
    """The text of `key`, escaped, with ready-made markup (a link) in the place of the placeholder `slot`."""
    mark = "\x00"
    before, _, after = i18n.tr(lang, key, **{slot: mark}, **kw).partition(mark)
    return pages.esc(before) + html + pages.esc(after)


def _clean_header(text: str) -> str:
    return _HEADER_BAD.sub(" ", str(text)).strip() or "KronVenue"


class _FieldError(ApiError):
    def __init__(self, key: str, field: str, **params):
        super().__init__(400, "bad_input", key, **params)
        self.extra = {"field": field}


def check_privacy_url(value) -> str | None:
    """None (cleared: null or blank) or an https:// address with a real host, no credentials, no spaces or quotes."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None

    def bad():
        return _FieldError("consent.v_privacy_url", "privacy_url", n=PRIVACY_URL_MAX)

    if not isinstance(value, str):
        raise bad()
    url = value.strip()
    if len(url) > PRIVACY_URL_MAX or _URL_BAD.search(url) or not url.lower().startswith("https://"):
        raise bad()
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
    except ValueError:
        raise bad() from None
    if parts.username or parts.password or "." not in host or host.endswith("."):
        raise bad()
    return url


class Consents:
    def __init__(self, app):
        self.app = app
        self.engine = app.engine
        conn = db.connect(app.engine.db_path)
        try:
            ensure_schema(conn)
        finally:
            conn.close()
        self._local = threading.local()
        self._key: bytes | None = None
        self._hash_key: bytes | None = None
        for name, (n, window) in LIMITS.items():
            app.rl.setdefault(name, RateLimiter(n, window, clock=app.engine.clock))
        self.previous_checkout = None

    # ------------------------------------------------------------------ plumbing
    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = db.connect(self.engine.db_path)
            self._local.conn = c
        return c

    def close(self) -> None:
        c = getattr(self._local, "conn", None)
        if c is not None:
            c.close()
            self._local.conn = None

    @contextmanager
    def tx(self):
        c = self.conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
        except BaseException:
            c.execute("ROLLBACK")
            raise
        else:
            c.execute("COMMIT")

    def now(self) -> datetime:
        return self.app.now()

    def _limit(self, name: str, key: str) -> None:
        self.app.rl[name].check(key)
        self.app.rl[name].add(key)

    def _master(self) -> bytes:
        master = getattr(self.engine, "_master", None)
        if not isinstance(master, (bytes, bytearray)):
            raise RuntimeError("the engine has no master secret")
        return bytes(master)

    # ------------------------------------------------------------------ keys, tokens, hashes
    def consent_key(self) -> bytes:
        """The 'consent' key: derived from the master secret (which is not in the database) with its own tag."""
        if self._key is None:
            self._key = hmac.new(self._master(), b"kronvenue/consent/v1", hashlib.sha256).digest()
        return self._key

    def sign(self, purpose: str, consent_id: str) -> str:
        u = uuid.UUID(consent_id)
        mac = hmac.new(self.consent_key(), purpose.encode() + b"\x00" + u.bytes, hashlib.sha256).digest()[:MAC_LEN]
        return base64.urlsafe_b64encode(u.bytes + mac).rstrip(b"=").decode()

    def verify(self, purpose: str, token) -> str | None:
        """The consent id of a genuine token for this purpose, else None. Never raises; constant-time compare."""
        if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
            return None
        try:
            raw = base64.urlsafe_b64decode(token + "=")
        except (binascii.Error, ValueError):
            return None
        if len(raw) != 16 + MAC_LEN or base64.urlsafe_b64encode(raw).rstrip(b"=").decode() != token:
            return None
        expected = hmac.new(self.consent_key(), purpose.encode() + b"\x00" + raw[:16], hashlib.sha256).digest()[:MAC_LEN]
        return str(uuid.UUID(bytes=raw[:16])) if hmac.compare_digest(raw[16:], expected) else None

    def keyed_hash(self, kind: str, value: str | None) -> str | None:
        """Keyed hash of the IP address or user agent: proof that can be re-checked, never the raw value."""
        if not value:
            return None
        if self._hash_key is None:
            self._hash_key = hmac.new(self._master(), b"kronvenue/consent-evidence/v1", hashlib.sha256).digest()
        return hmac.new(self._hash_key, f"{kind}\x00{value}".encode("utf-8", "replace"), hashlib.sha256).hexdigest()

    def unsubscribe_url(self, consent_id: str) -> str:
        return f"{self.app.base_url}/unsubscribe/{self.sign('unsubscribe', consent_id)}"

    def confirm_url(self, consent_id: str) -> str:
        return f"{self.app.base_url}/consent/confirm/{self.sign('confirm', consent_id)}"

    def list_unsubscribe_headers(self, consent_id: str) -> list[tuple[str, str]]:
        """RFC 2369 + RFC 8058 headers for a future campaign email to this consent's contact."""
        return [("List-Unsubscribe", f"<{self.unsubscribe_url(consent_id)}>"),
                ("List-Unsubscribe-Post", "List-Unsubscribe=One-Click")]

    # ------------------------------------------------------------------ venue facts
    def settings(self, venue_id: str) -> dict:
        row = self.conn().execute("SELECT * FROM marketing_settings WHERE venue_id = ?", (venue_id,)).fetchone()
        if row is None:
            return {"email_double_opt_in": True, "privacy_url": None}
        return {"email_double_opt_in": bool(row["email_double_opt_in"]), "privacy_url": row["privacy_url"]}

    def event_venue(self, event_id: str) -> str | None:
        row = self.conn().execute("SELECT venue_id FROM events WHERE id = ?", (str(event_id),)).fetchone()
        return row["venue_id"] if row else None

    def venue(self, venue_id: str) -> dict:
        try:
            return self.engine.get_venue(venue_id)
        except EngineError:
            return {}

    def venue_name(self, lang: str, venue_id: str) -> str:
        return (self.venue(venue_id).get("name") or "").strip() or i18n.tr(lang, "consent.venue_fallback")

    def site(self, venue_id: str) -> dict | None:
        sites = getattr(self.app, "ext_sites", None)
        if sites is None:
            return None
        try:
            return sites.by_venue(venue_id)
        except (sqlite3.Error, AttributeError):
            return None

    def privacy_path(self, venue_id: str) -> str:
        """/privacy/<slug> when the venue has a white-label site (a slug shaped like an id is never used), else its id."""
        site = self.site(venue_id)
        slug = (site or {}).get("slug")
        if slug and not UUID_RE.fullmatch(slug):
            return f"/privacy/{slug}"
        return f"/privacy/{venue_id}"

    def privacy_href(self, venue_id: str, *, absolute: bool = False) -> str:
        """The link of the venue's privacy notice: its own address if it gave one, else /privacy/<slug or id>."""
        own = self.settings(venue_id)["privacy_url"]
        if own:
            return own
        return (self.app.base_url if absolute else "") + self.privacy_path(venue_id)

    # ------------------------------------------------------------------ the wording
    def wording(self, version: str, lang: str, venue_id: str, channel: str, double_opt_in: bool) -> str:
        """Exactly what the checkout form shows for one channel, as plain text (the privacy link with its address)."""
        name = self.venue_name(lang, venue_id)
        href = self.privacy_href(venue_id, absolute=True)
        lines = [i18n.tr(lang, f"consent.{version}_h", venue=name), i18n.tr(lang, f"consent.{version}_{channel}", venue=name)]
        if channel == "email" and double_opt_in:
            lines.append(i18n.tr(lang, f"consent.{version}_doi"))
        link = f"{i18n.tr(lang, f'consent.{version}_privacy')} <{href}>"
        lines.append(i18n.tr(lang, f"consent.{version}_explain", venue=name, privacy=link))
        return "\n".join(lines)

    # ------------------------------------------------------------------ the event page
    def event_hook(self, req, view: dict) -> dict | None:
        """The two unticked checkboxes under the buyer's details (pages.event_page puts media['consent'] there)."""
        vid = self.event_venue(view["id"])
        if vid is None:
            return None
        lang = req.lang
        L, esc = pages.L, pages.esc
        v = CURRENT_VERSION
        name = self.venue_name(lang, vid)
        doi = self.settings(vid)["email_double_opt_in"]
        link = (f'<a href="{esc(self.privacy_href(vid))}" target="_blank" rel="noopener noreferrer">'
                f'{L(lang, f"consent.{v}_privacy")}</a>')
        explain = _with_html(lang, f"consent.{v}_explain", "privacy", link, venue=name)
        doi_hint = (f'<p class="hint" id="mk-email-hint">{L(lang, f"consent.{v}_doi")}</p>' if doi else "")
        email_desc = ("mk-email-hint " if doi else "") + "consent-explain"
        markup = (
            f'<div class="card consent" id="consent" role="group" aria-labelledby="consent-h" '
            f'data-version="{esc(v)}" data-lang="{esc(lang)}">'
            f'<h3 id="consent-h">{L(lang, f"consent.{v}_h", venue=name)}</h3>'
            f'<div class="field check"><input id="mk-email" name="marketing_email" type="checkbox" value="1" '
            f'aria-describedby="{email_desc}"><label for="mk-email">{L(lang, f"consent.{v}_email", venue=name)}</label>'
            f'{doi_hint}</div>'
            f'<div class="field check"><input id="mk-sms" name="marketing_sms" type="checkbox" value="1" disabled '
            f'aria-describedby="mk-sms-hint consent-explain"><label for="mk-sms">{L(lang, f"consent.{v}_sms", venue=name)}'
            f'</label><p class="hint" id="mk-sms-hint">{L(lang, "consent.sms_needs_phone")}</p></div>'
            f'<p class="hint" id="consent-explain">{explain}</p>'
            f'</div>')
        return {"consent": markup}

    # ------------------------------------------------------------------ checkout: record what was ticked
    def checkout(self, req):
        """POST /api/checkout: the checkout that was there before, untouched; then, only after it succeeded and only for
        a box the buyer ticked, the consent. A failure here is logged and never changes the sale's answer."""
        resp = self.previous_checkout(req)
        if resp.status != 200:
            return resp
        body = self._peek(req)
        if not body or not (body.get("marketing_email") is True or body.get("marketing_sms") is True):
            return resp
        try:
            result = self.record_from_checkout(req, body, json.loads(resp.body.decode("utf-8")))
        except Exception as e:  # never let the opt-in break a purchase that already happened
            log.error("marketing consent not recorded: %s", type(e).__name__)
            return resp
        if not result:
            return resp
        data = json.loads(resp.body.decode("utf-8"))
        data["marketing"] = result
        out = json_response(data, resp.status)
        for k, val in resp.headers:
            if k.lower() != "content-type":
                out.headers.append((k, val))
        return out

    @staticmethod
    def _peek(req) -> dict | None:
        try:
            data = json.loads(req.body().decode("utf-8"))
        except (ApiError, ValueError, UnicodeDecodeError, RecursionError):
            return None
        return data if isinstance(data, dict) else None

    def record_from_checkout(self, req, body: dict, answer: dict) -> dict:
        order_id = answer.get("order_id")
        if not isinstance(order_id, str):
            return {}
        order = self.engine.get_order(order_id)
        vid = self.event_venue(order["event_id"])
        if vid is None:
            return {}
        wanted = [ch for ch in CHANNELS if body.get(f"marketing_{ch}") is True]
        version = body.get("consent_version")
        if version not in VERSIONS:      # what the buyer saw cannot be proven: nothing is stored
            return {ch: "unknown_text_version" for ch in wanted}
        lang = body.get("consent_lang") if body.get("consent_lang") in i18n.LANGS else req.lang
        evidence = {"ip_hash": self.keyed_hash("ip", req.ip),
                    "user_agent_hash": self.keyed_hash("ua", (req.headers.get("user-agent") or "")[:512])}
        out = {}
        for ch in wanted:
            contact = (order.get("buyer_email") or "").strip().lower() if ch == "email" else order.get("buyer_phone")
            if not contact:
                out[ch] = "needs_phone" if ch == "sms" else "needs_email"
                continue
            out[ch] = self.record(vid, ch, contact, order_id=order["id"], version=version, lang=lang, **evidence)
        return out

    def record(self, venue_id: str, channel: str, contact: str, *, order_id: str, version: str, lang: str,
               ip_hash: str | None, user_agent_hash: str | None) -> str:
        """Store (or refresh) the one active consent of (venue, channel, contact). Returns 'subscribed' or
        'pending_confirmation'."""
        doi = channel == "email" and self.settings(venue_id)["email_double_opt_in"]
        text = self.wording(version, lang, venue_id, channel, doi)
        now = self.now()
        now_s = _iso(now)
        send = False
        with self.tx() as c:
            row = c.execute("SELECT * FROM marketing_consents WHERE venue_id = ? AND channel = ? AND contact = ? "
                            "AND withdrawn_at IS NULL", (venue_id, channel, contact)).fetchone()
            if row is None:
                cid = str(uuid.uuid4())
                confirmed = None if doi else now_s
                c.execute("INSERT INTO marketing_consents (id, venue_id, channel, contact, source, order_id, text_version, "
                          "wording, lang, given_at, first_given_at, double_opt_in, confirmed_at, ip_hash, user_agent_hash) "
                          "VALUES (?,?,?,?, 'checkout', ?,?,?,?,?,?,?,?,?,?)",
                          (cid, venue_id, channel, contact, order_id, version, text, lang, now_s, now_s, int(doi),
                           confirmed, ip_hash, user_agent_hash))
                action = "given"
                send = doi
            else:
                cid = row["id"]
                confirmed = row["confirmed_at"]
                dbl = row["double_opt_in"]
                if confirmed is None:                  # still waiting: the venue's setting of today decides
                    dbl = int(doi)
                    if not doi:                        # double opt-in was turned off since: the new tick is enough
                        confirmed = now_s
                c.execute("UPDATE marketing_consents SET order_id = ?, text_version = ?, wording = ?, lang = ?, "
                          "given_at = ?, double_opt_in = ?, confirmed_at = ?, ip_hash = ?, user_agent_hash = ? WHERE id = ?",
                          (order_id, version, text, lang, now_s, dbl, confirmed, ip_hash, user_agent_hash, cid))
                action = "refreshed"
                sent = row["confirm_sent_at"]
                send = confirmed is None and (sent is None or now - _parse(sent) >= timedelta(hours=RESEND_HOURS))
            if send:
                c.execute("UPDATE marketing_consents SET confirm_sent_at = ? WHERE id = ?", (now_s, cid))
        log.info("marketing consent %s: venue=%s channel=%s id=%s", action, venue_id, channel, cid)
        if send:
            self.write_confirmation_email(cid)
        return "subscribed" if confirmed else "pending_confirmation"

    def write_confirmation_email(self, consent_id: str) -> None:
        """The double opt-in email, written to the outbox folder (the mail sender delivers it). Overwrites an older one of
        the consent that is still waiting."""
        try:
            row = self.conn().execute("SELECT * FROM marketing_consents WHERE id = ?", (consent_id,)).fetchone()
            if row is None or row["channel"] != "email":
                return
            lang = row["lang"]
            name = _clean_header(self.venue_name(lang, row["venue_id"]))
            msg = EmailMessage()
            msg["From"] = formataddr((_clean_header(i18n.tr(lang, "consent.mail_from", venue=name)),
                                      "no-reply@kronvenue.invalid"))
            msg["To"] = row["contact"]
            msg["Subject"] = _clean_header(i18n.tr(lang, "consent.mail_subject", venue=name))
            msg["Date"] = formatdate(localtime=False)
            msg["Message-ID"] = f"<{uuid.uuid4()}@kronvenue.invalid>"
            msg["X-KronVenue-Outbox"] = "saved-not-sent"
            msg.set_content(i18n.tr(lang, "consent.mail_body", venue=name, url=self.confirm_url(consent_id),
                                    days=CONFIRM_DAYS))
            outbox = self.app.outbox
            outbox.mkdir(parents=True, exist_ok=True)
            path = outbox / f"consent-{consent_id}.eml"
            tmp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
            tmp.write_bytes(bytes(msg))
            os.replace(tmp, path)
        except (OSError, ValueError, sqlite3.Error) as e:
            log.error("consent outbox write failed: %s", type(e).__name__)

    # ------------------------------------------------------------------ withdrawal and confirmation
    def withdraw(self, consent_id: str, source: str) -> bool:
        """Idempotent: True when this call withdrew it, False when it was already withdrawn."""
        with self.tx() as c:
            got = c.execute("UPDATE marketing_consents SET withdrawn_at = ?, withdraw_source = ? "
                            "WHERE id = ? AND withdrawn_at IS NULL", (_iso(self.now()), source, consent_id))
            row = c.execute("SELECT venue_id, channel FROM marketing_consents WHERE id = ?", (consent_id,)).fetchone()
        if got.rowcount == 1 and row is not None:
            log.info("marketing consent withdrawn: venue=%s channel=%s id=%s source=%s", row["venue_id"], row["channel"],
                     consent_id, source)
        return got.rowcount == 1

    def _row(self, consent_id: str):
        return self.conn().execute("SELECT * FROM marketing_consents WHERE id = ?", (consent_id,)).fetchone()

    def _token_row(self, req, purpose: str, token: str):
        """The consent a link points to, or None (wrong links are counted per IP and limited)."""
        self.app.rl["consent_token_fail"].check(req.ip)
        cid = self.verify(purpose, token)
        row = self._row(cid) if cid else None
        if row is None:
            self.app.rl["consent_token_fail"].add(req.ip)
        return row

    # ------------------------------------------------------------------ pages
    def _page(self, req, title: str, inner: str, *, status: int = 200, noindex: bool = True) -> Response:
        markup = pages.layout(req.lang, title, inner, noindex=noindex, page="consent")
        return self.app.page(req, markup, private=True, status=status)

    def _bad_link(self, req) -> Response:
        L, lang = pages.L, req.lang
        inner = (f'<section class="card"><h1>{L(lang, "consent.bad_link_h")}</h1>'
                 f'<p>{L(lang, "consent.bad_link_p")}</p></section>')
        return self._page(req, i18n.tr(lang, "consent.bad_link_h"), inner, status=404)

    def _when(self, iso: str | None, lang: str) -> str:
        return pages.fmt_when(iso, lang) if iso else ""

    def page_unsubscribe(self, req, token):
        row = self._token_row(req, "unsubscribe", token)
        if row is None:
            return self._bad_link(req)
        lang, L, esc = req.lang, pages.L, pages.esc
        name = self.venue_name(lang, row["venue_id"])
        by = i18n.tr(lang, f"consent.by_{row['channel']}")
        title = i18n.tr(lang, "consent.unsub_title")
        just_now = False
        if req.method == "POST":       # the button on this page, or a mail client's RFC 8058 one-click POST
            just_now = self.withdraw(row["id"], "unsubscribe_link")
            row = self._row(row["id"])
        contact = f'<p class="muted">{L(lang, "consent.unsub_for", contact=mask_contact(row["channel"], row["contact"]))}</p>'
        if row["withdrawn_at"] is not None:
            text = (L(lang, "consent.done", venue=name, by=by) if just_now
                    else L(lang, "consent.already", venue=name, by=by, when=self._when(row["withdrawn_at"], lang)))
            inner = (f'<section class="card note" role="status"><h1>{esc(title)}</h1><p>{text}</p>{contact}'
                     f'<p>{L(lang, "consent.again")}</p></section>')
            return self._page(req, title, inner)
        action = f"/unsubscribe/{esc(token)}?lang={esc(lang)}"
        inner = (f'<section class="card"><h1>{esc(title)}</h1><p>{L(lang, "consent.unsub_q", venue=name, by=by)}</p>{contact}'
                 f'<form method="post" action="{action}"><button class="btn primary big" type="submit">'
                 f'{L(lang, "consent.unsub_btn")}</button></form><p class="hint">{L(lang, "consent.unsub_note")}</p></section>')
        return self._page(req, title, inner)

    def page_confirm(self, req, token):
        row = self._token_row(req, "confirm", token)
        if row is None or row["channel"] != "email":
            return self._bad_link(req)
        lang, L, esc = req.lang, pages.L, pages.esc
        name = self.venue_name(lang, row["venue_id"])
        title = i18n.tr(lang, "consent.confirm_title")

        def done(text: str) -> Response:
            return self._page(req, title, f'<section class="card note" role="status"><h1>{esc(title)}</h1><p>{text}</p></section>')

        if row["withdrawn_at"] is not None:
            return done(L(lang, "consent.confirm_gone"))
        if row["confirmed_at"] is not None:
            return done(L(lang, "consent.confirmed", venue=name))
        if self.now() > _parse(row["given_at"]) + timedelta(days=CONFIRM_DAYS):
            return done(L(lang, "consent.confirm_expired", days=CONFIRM_DAYS))
        if req.method == "POST":
            with self.tx() as c:
                c.execute("UPDATE marketing_consents SET confirmed_at = ? WHERE id = ? AND withdrawn_at IS NULL "
                          "AND confirmed_at IS NULL", (_iso(self.now()), row["id"]))
            log.info("marketing consent confirmed: venue=%s channel=email id=%s", row["venue_id"], row["id"])
            return done(L(lang, "consent.confirmed", venue=name))
        action = f"/consent/confirm/{esc(token)}?lang={esc(lang)}"
        inner = (f'<section class="card"><h1>{esc(title)}</h1><p>{L(lang, "consent.confirm_q", venue=name)}</p>'
                 f'<p class="muted">{L(lang, "consent.unsub_for", contact=mask_contact("email", row["contact"]))}</p>'
                 f'<form method="post" action="{action}"><button class="btn primary big" type="submit">'
                 f'{L(lang, "consent.confirm_btn")}</button></form>'
                 f'<p class="hint">{L(lang, "consent.confirm_ignore")}</p></section>')
        return self._page(req, title, inner)

    # --- the ticket page link and 'manage your marketing preferences'
    def ticket_hook(self, lang: str, order: dict, event: dict | None) -> dict:
        if order.get("status") != "paid":
            return {}
        oid = pages.esc(order["id"])
        return {"after": f'<p class="consent-manage"><a href="/t/{oid}/marketing">{pages.L(lang, "consent.manage_link")}</a></p>'}

    def _order_contacts(self, order: dict) -> dict:
        out = {"email": (order.get("buyer_email") or "").strip().lower() or None, "sms": order.get("buyer_phone") or None}
        return {ch: v for ch, v in out.items() if v}

    def _latest(self, venue_id: str, channel: str, contact: str):
        """The active consent of the contact, else the most recently withdrawn one, else None."""
        return self.conn().execute(
            "SELECT * FROM marketing_consents WHERE venue_id = ? AND channel = ? AND contact = ? "
            "ORDER BY withdrawn_at IS NULL DESC, given_at DESC LIMIT 1", (venue_id, channel, contact)).fetchone()

    def page_manage(self, req, order_id):
        order = self.engine.get_order(order_id)              # not_found -> the 404 page
        vid = self.event_venue(order["event_id"])
        if vid is None:
            raise ApiError(404, "not_found", "api.not_found")
        contacts = self._order_contacts(order)
        if req.method == "POST":
            self._limit("consent_manage", req.ip)
            form = parse_qs(req.body().decode("utf-8", "replace"), max_num_fields=5)
            cid = (form.get("withdraw") or [""])[0]
            row = self._row(cid) if UUID_RE.fullmatch(cid or "") else None
            # only a consent of THIS order's venue and THIS order's email / phone: anything else is 'not found'
            if row is None or row["venue_id"] != vid or contacts.get(row["channel"]) != row["contact"]:
                raise ApiError(404, "not_found", "api.not_found")
            self.withdraw(row["id"], "ticket_page")
            resp = Response(303, b"", "text/plain; charset=utf-8",
                            [("Location", f"/t/{quote(order['id'])}/marketing?done={row['channel']}")])
            return resp
        lang, L, esc = req.lang, pages.L, pages.esc
        name = self.venue_name(lang, vid)
        rows = []
        for ch in CHANNELS:
            if ch not in contacts:
                continue
            row = self._latest(vid, ch, contacts[ch])
            label = f'<strong>{L(lang, f"consent.ch_{ch}")}</strong> <span class="muted">{esc(mask_contact(ch, contacts[ch]))}</span>'
            button = ""
            if row is None:
                state = L(lang, "consent.st_none")
            elif row["withdrawn_at"] is not None:
                state = L(lang, "consent.st_withdrawn", when=self._when(row["withdrawn_at"], lang))
            else:
                state = (L(lang, "consent.st_active", when=self._when(row["confirmed_at"], lang)) if row["confirmed_at"]
                         else L(lang, "consent.st_pending"))
                button = (f'<form method="post" action="/t/{esc(order["id"])}/marketing?lang={esc(lang)}">'
                          f'<input type="hidden" name="withdraw" value="{esc(row["id"])}">'
                          f'<button class="btn" type="submit">{L(lang, f"consent.withdraw_{ch}")}</button></form>')
            rows.append(f'<li class="card"><p>{label}</p><p>{state}</p>{button}</li>')
        done = req.query.get("done")
        note = (f'<p class="card note" role="status">{L(lang, "consent.done", venue=name, by=i18n.tr(lang, f"consent.by_{done}"))}</p>'
                if done in CHANNELS else "")
        title = i18n.tr(lang, "consent.manage_h")
        inner = (f'<h1>{esc(title)}</h1>{note}<p>{L(lang, "consent.manage_intro", venue=name)}</p>'
                 f'<ul class="list">{"".join(rows)}</ul><p class="muted">{L(lang, "consent.again")}</p>'
                 f'<p><a class="btn" href="/t/{esc(order["id"])}">{L(lang, "consent.back_tickets")}</a></p>')
        return self._page(req, title, inner)

    # --- the privacy page
    def page_privacy(self, req, key):
        vid = None
        if UUID_RE.fullmatch(key):
            vid = key if self.venue(key) else None
        else:
            sites = getattr(self.app, "ext_sites", None)
            site = sites.by_slug(key) if sites is not None else None
            vid = site["venue_id"] if site else None
        if vid is None:
            raise ApiError(404, "not_found", "api.not_found")
        lang, L, esc = req.lang, pages.L, pages.esc
        venue = self.venue(vid)
        name = self.venue_name(lang, vid)
        own = self.settings(vid)["privacy_url"]
        site = self.site(vid)
        title = i18n.tr(lang, "consent.pp_title", venue=name)
        parts = [f"<h1>{esc(title)}</h1>"]
        if own:
            parts.append(f'<p class="card note">{L(lang, "consent.pp_own", venue=name)} '
                         f'<a href="{esc(own)}" rel="noopener noreferrer">{esc(own)}</a></p>')
        else:
            parts.append(f'<p class="card note" role="note"><strong>{L(lang, "consent.pp_template", venue=name)}</strong></p>')
        where = ", ".join(x for x in (venue.get("address"), venue.get("city")) if x)
        tax = i18n.tr(lang, "consent.pp_tax", id=venue["company_tax_id"]) if venue.get("company_tax_id") else ""
        who = name + (f" ({', '.join(x for x in (where, tax) if x)})" if where or tax else "")
        contact = (site or {}).get("contact_email")
        contact_html = (f'<a href="mailto:{esc(contact)}">{esc(contact)}</a>' if contact
                        else f'<strong>{L(lang, "consent.pp_contact_todo")}</strong>')
        about = (f'<p><a href="/v/{esc(site["slug"])}">{L(lang, "consent.pp_about", venue=name)}</a></p>'
                 if site and site.get("slug") else "")
        parts += [
            f'<section class="card"><h2>{L(lang, "consent.pp_who_h")}</h2><p>{L(lang, "consent.pp_who", who=who)}</p>'
            f'<p>{_with_html(lang, "consent.pp_contact", "contact", contact_html)}</p>'
            f'<p>{L(lang, "consent.pp_processor", venue=name)}</p>{about}</section>',
            f'<section class="card"><h2>{L(lang, "consent.pp_mk_h")}</h2><p>{L(lang, "consent.pp_mk", venue=name)}</p>'
            f'<p>{L(lang, "consent.pp_kept")}</p></section>',
            f'<section class="card"><h2>{L(lang, "consent.pp_out_h")}</h2><p>{L(lang, "consent.pp_out")}</p></section>',
            f'<section class="card"><h2>{L(lang, "consent.pp_keep_h")}</h2>'
            f'<p><strong>{L(lang, "consent.pp_keep_todo", venue=name)}</strong></p></section>',
            f'<section class="card"><h2>{L(lang, "consent.pp_rights_h")}</h2><p>{L(lang, "consent.pp_rights")}</p>'
            f'<p><strong>{L(lang, "consent.pp_more_todo", venue=name)}</strong></p></section>',
        ]
        return self._page(req, title, "".join(parts), noindex=not own)

    # ------------------------------------------------------------------ venue API
    def _counts(self, vid: str) -> dict:
        c = self.conn()
        counts = {"email": 0, "sms": 0}
        for r in c.execute("SELECT channel, COUNT(*) AS n FROM marketing_consents WHERE venue_id = ? "
                           "AND withdrawn_at IS NULL AND confirmed_at IS NOT NULL GROUP BY channel", (vid,)):
            counts[r["channel"]] = r["n"]
        cutoff = _iso(self.now() - timedelta(days=CONFIRM_DAYS))
        counts["email_pending"] = c.execute(
            "SELECT COUNT(*) FROM marketing_consents WHERE venue_id = ? AND channel = 'email' AND withdrawn_at IS NULL "
            "AND confirmed_at IS NULL AND given_at >= ?", (vid, cutoff)).fetchone()[0]
        return counts

    def _marketing_json(self, vid: str) -> dict:
        s = self.settings(vid)
        return {"counts": self._counts(vid), "settings": s, "sending_available": False,
                "privacy_page": self.app.base_url + self.privacy_path(vid)}

    def api_marketing(self, req):
        vid = self.app.venue_id(req)
        self._limit("consent_read", vid)
        return json_response(self._marketing_json(vid))

    def api_marketing_put(self, req):
        vid = self.app.venue_id(req)
        self._limit("consent_write", vid)
        b = req.json()
        cur = self.settings(vid)
        doi = b.get("email_double_opt_in", cur["email_double_opt_in"])
        if not isinstance(doi, bool):
            raise _FieldError("consent.v_doi", "email_double_opt_in")
        url = check_privacy_url(b["privacy_url"]) if "privacy_url" in b else cur["privacy_url"]
        with self.tx() as c:
            c.execute("INSERT INTO marketing_settings (venue_id, email_double_opt_in, privacy_url, updated_at) VALUES (?,?,?,?) "
                      "ON CONFLICT (venue_id) DO UPDATE SET email_double_opt_in = excluded.email_double_opt_in, "
                      "privacy_url = excluded.privacy_url, updated_at = excluded.updated_at",
                      (vid, int(doi), url, _iso(self.now())))
        log.info("marketing settings saved: venue=%s double_opt_in=%s", vid, doi)
        return json_response(self._marketing_json(vid))

    def _channel(self, req, required: bool = False) -> str | None:
        ch = req.query.get("channel")
        if ch is None and not required:
            return None
        if ch not in CHANNELS:
            raise _FieldError("consent.v_channel", "channel")
        return ch

    @staticmethod
    def _number(req, name: str, default: int) -> int:
        raw = req.query.get(name)
        if raw is None:
            return default
        if not re.fullmatch(r"[0-9]{1,9}", raw):
            raise ApiError(400, "bad_input", "api.bad_input")
        return int(raw)

    def _audience_rows(self, vid: str, channel: str | None, limit: int, offset: int):
        sql = ("SELECT id, channel, contact, given_at, confirmed_at, source, lang FROM marketing_consents "
               "WHERE venue_id = ? AND withdrawn_at IS NULL AND confirmed_at IS NOT NULL")
        args: list = [vid]
        if channel:
            sql += " AND channel = ?"
            args.append(channel)
        sql += " ORDER BY channel, given_at, id LIMIT ? OFFSET ?"
        return self.conn().execute(sql, (*args, limit, offset)).fetchall()

    @staticmethod
    def _private(resp: Response) -> Response:
        resp.set("Cache-Control", "no-store")
        resp.set("X-Robots-Tag", "noindex, nofollow")
        return resp

    def api_audience(self, req):
        vid = self.app.venue_id(req)                  # 401 without a key or with a wrong one (rate limited by IP)
        self._limit("consent_audience", vid)
        channel = self._channel(req)
        limit = self._number(req, "limit", PAGE_DEFAULT)
        if not 1 <= limit <= PAGE_MAX:
            raise ApiError(400, "bad_input", "api.bad_input")
        offset = self._number(req, "offset", 0)
        rows = self._audience_rows(vid, channel, limit + 1, offset)
        more = len(rows) > limit
        rows = rows[:limit]
        log.info("marketing audience read: venue=%s channel=%s rows=%d", vid, channel or "all", len(rows))
        return self._private(json_response({
            "channel": channel or "all", "counts": self._counts(vid), "limit": limit, "offset": offset, "more": more,
            "contacts": [{"channel": r["channel"], "contact": r["contact"], "given_at": r["given_at"],
                          "confirmed_at": r["confirmed_at"], "source": r["source"], "lang": r["lang"],
                          "unsubscribe_url": self.unsubscribe_url(r["id"])} for r in rows]}))

    def api_audience_csv(self, req):
        vid = self.app.venue_id(req)
        self._limit("consent_export", vid)
        channel = self._channel(req, required=True)
        rows = self._audience_rows(vid, channel, EXPORT_MAX, 0)
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\r\n")
        w.writerow(["channel", "contact", "given_at", "confirmed_at", "source", "language", "unsubscribe_url"])
        for r in rows:
            w.writerow([neutralise_cell(x) for x in (r["channel"], r["contact"], r["given_at"], r["confirmed_at"],
                                                     r["source"], r["lang"], self.unsubscribe_url(r["id"]))])
        log.info("marketing audience export: venue=%s channel=%s rows=%d", vid, channel, len(rows))
        day = self.now().strftime("%Y%m%d")
        resp = Response(200, buf.getvalue().encode("utf-8"), "text/csv; charset=utf-8",
                        [("Content-Disposition", f'attachment; filename="subscribers-{channel}-{day}.csv"')])
        return self._private(resp)


# --------------------------------------------------------------------------- helpers for a future campaign sender

def unsubscribe_url(app, consent_id: str) -> str:
    return app.consents.unsubscribe_url(consent_id)


def list_unsubscribe_headers(app, consent_id: str) -> list[tuple[str, str]]:
    return app.consents.list_unsubscribe_headers(consent_id)


# --------------------------------------------------------------------------- route table

def routes(app):
    c = Consents(app)
    app.consents = c
    app.event_media_hooks.append(c.event_hook)
    app.ticket_hooks.append(c.ticket_hook)
    # POST /api/checkout: whatever handled it before this extension does the sale; this only adds the opt-in afterwards
    prev = next((h for m, rx, h in app.routes if m == "POST" and rx.fullmatch("/api/checkout")), None)
    c.previous_checkout = prev or app.api_checkout
    i = r"([A-Za-z0-9-]{1,64})"
    tok = r"([A-Za-z0-9_-]{1,128})"
    return [
        ("POST", r"/api/checkout", c.checkout),
        ("GET", rf"/unsubscribe/{tok}", c.page_unsubscribe),
        ("POST", rf"/unsubscribe/{tok}", c.page_unsubscribe),
        ("GET", rf"/consent/confirm/{tok}", c.page_confirm),
        ("POST", rf"/consent/confirm/{tok}", c.page_confirm),
        ("GET", rf"/t/{i}/marketing", c.page_manage),
        ("POST", rf"/t/{i}/marketing", c.page_manage),
        ("GET", r"/privacy/([a-z0-9-]{3,64})", c.page_privacy),
        ("GET", r"/api/venues/me/audience", c.api_audience),
        ("GET", r"/api/venues/me/audience\.csv", c.api_audience_csv),
        ("GET", r"/api/venues/me/marketing", c.api_marketing),
        ("PUT", r"/api/venues/me/marketing", c.api_marketing_put),
    ]
