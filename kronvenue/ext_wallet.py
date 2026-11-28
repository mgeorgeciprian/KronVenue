"""'Add to Wallet' for tickets: Apple Wallet (.pkpass), Google Wallet (save link) and an always-available calendar file.

Extension module (see `App.EXTENSIONS` in api.py): `routes(app)` returns the routes, registers a ticket-page hook in
`app.ticket_hooks` and only calls documented Engine methods (`get_order`, `get_event`, `get_venue`).

Routes (the order id is the bearer secret, exactly like the ticket page; the ticket must belong to the order and the order
must be paid; a refunded, voided, unpaid or foreign ticket is a plain 404):
  GET /t/<order>/wallet/apple/<ticket>.pkpass   signed Apple Wallet pass for one ticket
  GET /t/<order>/wallet/google/<ticket>         302 to https://pay.google.com/gp/v/save/<JWT>
  GET /t/<order>/calendar.ics                   RFC 5545 calendar file for the event (no account, no credentials)
  GET /api/orders/<order>/links                 the same links as JSON for integrators (in /api/openapi.json)

NOTHING HERE HAS BEEN TESTED AGAINST REAL APPLE OR GOOGLE SERVICES. The tests check the structure of what is produced and
that the cryptographic signatures verify with the openssl command line. The pass and JWT field names below follow the
documentation as we know it; re-check them against Apple's PassKit documentation and Google's current "Add to Google
Wallet" / Wallet Objects API documentation (EventTicketClass, EventTicketObject) once the real accounts exist.

Credentials are never in the repository. They come from the environment (`app.env`) as PATHS to files, read per request:
  Apple:   KRONVENUE_APPLE_PASS_CERT   PEM file with the Pass Type ID certificate
           KRONVENUE_APPLE_PASS_KEY    PEM file with its private key
           KRONVENUE_APPLE_WWDR        PEM file with Apple's WWDR intermediate certificate
           KRONVENUE_APPLE_PASS_TYPE_ID, KRONVENUE_APPLE_TEAM_ID
           KRONVENUE_APPLE_PASS_KEY_PASSWORD   optional, when the key file is encrypted
  Google:  KRONVENUE_GOOGLE_WALLET_ISSUER_ID, KRONVENUE_GOOGLE_WALLET_SA_EMAIL
           KRONVENUE_GOOGLE_WALLET_KEY_FILE    the service account key: the downloaded JSON file or a PEM private key
           KRONVENUE_GOOGLE_WALLET_LOGO_URL    optional public https image; without it the pass has no logo
  Other:   KRONVENUE_OPENSSL (path of the openssl binary; otherwise PATH, then the Git for Windows copy)
           KRONVENUE_WALLET_DEMO=1            dev/test only, see below

Signing is done by the `openssl` command line (no Python crypto library is installed): `smime -sign` for the Apple
manifest and `dgst -sha256 -sign` for the Google JWT. openssl runs without a shell, with a timeout, in a private temporary
folder that is removed afterwards. A key password travels in an environment variable of the child process, never on the
command line, and nothing secret is ever logged or sent to the browser.

Visibility rule: the buttons on the ticket page appear only for a provider whose credentials are complete and usable (and
openssl is found), so production never shows a dead button. Without credentials the endpoints answer 501.

Demo mode (KRONVENUE_WALLET_DEMO=1): signs with a throwaway self-signed certificate that is created once per process with
openssl, so the whole flow can be shown on a developer machine. The passes are marked DEMO and no wallet accepts them.
It is refused (and an error is logged) unless KRONVENUE_ENV is 'test'.
"""
from __future__ import annotations

import atexit
import base64
import contextlib
import hashlib
import io
import json
import logging
import os
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import zipfile
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from . import i18n, pages
from .api import ApiError, RateLimiter, Response, json_response
from .engine import EngineError

log = logging.getLogger("kronvenue.wallet")

# --------------------------------------------------------------------------- texts (Romanian and English)

STR_RO = {
    "wallet.apple": "Adaugă în Apple Wallet",
    "wallet.google": "Adaugă în Google Wallet",
    "wallet.apple_n": "Adaugă în Apple Wallet, biletul {n}",
    "wallet.google_n": "Adaugă în Google Wallet, biletul {n}",
    "wallet.group_n": "Biletul {n} în telefon",
    "wallet.calendar": "Adaugă în calendar",
    "wallet.save_hint": "Salvează biletul: fă o captură de ecran a codului QR sau adaugă evenimentul în calendar. "
                        "Nu ai nevoie de niciun cont.",
    "wallet.demo_note": "DEMO: bilet de probă, nu este valid într-un portofel real.",
    "wallet.not_configured": "Wallet nu este configurat pe acest server.",
    "wallet.failed": "Biletul pentru Wallet nu a putut fi creat acum. Încearcă din nou mai târziu.",
    "wallet.cal_alarm": "{title} începe în 2 ore",
    "wallet.cal_desc": "Bilet KronVenue. Număr de bilete: {n}. Arată codul QR la intrare.",
    "wallet.pass_desc": "Bilet: {title}",
    "wallet.pass_demo": "DEMO: bilet de probă, nu este valid într-un portofel real.",
    "wallet.f_event": "EVENIMENT", "wallet.f_venue": "LOCAȚIE", "wallet.f_date": "DATA ȘI ORA",
    "wallet.f_seat": "LOC", "wallet.f_ticket": "BILET", "wallet.f_address": "Adresă",
    "wallet.f_howto": "La intrare",
    "wallet.howto": "Arată codul QR al acestui bilet la intrare. Biletul este personal, nu îl distribui.",
    "wallet.ticket_of": "{n} din {total}",
}

STR_EN = {
    "wallet.apple": "Add to Apple Wallet",
    "wallet.google": "Add to Google Wallet",
    "wallet.apple_n": "Add to Apple Wallet, ticket {n}",
    "wallet.google_n": "Add to Google Wallet, ticket {n}",
    "wallet.group_n": "Ticket {n} on your phone",
    "wallet.calendar": "Add to calendar",
    "wallet.save_hint": "Save ticket: take a screenshot of the QR code or add the event to your calendar. "
                        "You do not need an account.",
    "wallet.demo_note": "DEMO: sample ticket, not valid in a real wallet.",
    "wallet.not_configured": "Wallet is not configured on this server.",
    "wallet.failed": "The wallet ticket could not be created right now. Please try again later.",
    "wallet.cal_alarm": "{title} starts in 2 hours",
    "wallet.cal_desc": "KronVenue ticket. Number of tickets: {n}. Show the QR code at the entrance.",
    "wallet.pass_desc": "Ticket: {title}",
    "wallet.pass_demo": "DEMO: sample ticket, not valid in a real wallet.",
    "wallet.f_event": "EVENT", "wallet.f_venue": "VENUE", "wallet.f_date": "DATE AND TIME",
    "wallet.f_seat": "SEAT", "wallet.f_ticket": "TICKET", "wallet.f_address": "Address",
    "wallet.f_howto": "At the door",
    "wallet.howto": "Show this ticket's QR code at the entrance. The ticket is personal, do not share it.",
    "wallet.ticket_of": "{n} of {total}",
}

if "wallet.apple" not in i18n.RO:      # a reload of this module must not register twice
    i18n.register("wallet.", STR_RO, STR_EN)

# --------------------------------------------------------------------------- constants

ID = r"([A-Za-z0-9-]{1,64})"
GOOGLE_SAVE_URL = "https://pay.google.com/gp/v/save/"
GOOGLE_URL_SOFT_LIMIT = 1800        # Google documents a limit of about this size for the save link
EVENT_DURATION = timedelta(hours=3)  # the end of an event is not stored: assume three hours
ALARM_TRIGGER = "-PT2H"
OPENSSL_TIMEOUT = 20                 # seconds per openssl call
OPENSSL_SLOTS = 4                    # openssl processes running at once
DOWNLOADS_PER_MINUTE = 30            # per client IP
PASSWORD_VAR = "KV_WALLET_KEY_PASSWORD"   # name of the child-process variable that carries a key password

BRAND_BG, BRAND_FG, BRAND_LABEL = "rgb(33, 26, 20)", "rgb(255, 255, 255)", "rgb(255, 178, 62)"
BRAND_ACCENT = (255, 178, 62)
GOOGLE_BG = "#211a14"

APPLE_ENV = {"cert": "KRONVENUE_APPLE_PASS_CERT", "key": "KRONVENUE_APPLE_PASS_KEY", "wwdr": "KRONVENUE_APPLE_WWDR",
             "type": "KRONVENUE_APPLE_PASS_TYPE_ID", "team": "KRONVENUE_APPLE_TEAM_ID"}
APPLE_PASSWORD_ENV = "KRONVENUE_APPLE_PASS_KEY_PASSWORD"
GOOGLE_ENV = {"issuer": "KRONVENUE_GOOGLE_WALLET_ISSUER_ID", "email": "KRONVENUE_GOOGLE_WALLET_SA_EMAIL",
              "key": "KRONVENUE_GOOGLE_WALLET_KEY_FILE"}
GOOGLE_LOGO_ENV = "KRONVENUE_GOOGLE_WALLET_LOGO_URL"

PASS_TYPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,126}$")
TEAM_RE = re.compile(r"^[A-Za-z0-9]{10}$")
ISSUER_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
EMAIL_RE = re.compile(r"^[^@\s]{1,128}@[^@\s]{1,128}$")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]")
_WIN_OPENSSL = (r"C:\Program Files\Git\usr\bin\openssl.exe", r"C:\Program Files\Git\mingw64\bin\openssl.exe",
                r"C:\Program Files (x86)\Git\usr\bin\openssl.exe")


class WalletError(Exception):
    """Signing or building failed. The message never reaches a client and never holds a secret."""


@dataclass(frozen=True)
class AppleCreds:
    cert: str
    key: str
    wwdr: str
    pass_type_id: str
    team_id: str
    password: str | None = field(default=None, repr=False)   # never shown, even if an object is printed by mistake
    demo: bool = False


@dataclass(frozen=True)
class GoogleCreds:
    issuer_id: str
    sa_email: str
    key_file: str
    logo_url: str | None = None
    demo: bool = False


# --------------------------------------------------------------------------- configuration

def find_openssl(env=None) -> str | None:
    """Path of the openssl command line or None. KRONVENUE_OPENSSL wins, then PATH, then Git for Windows."""
    env = os.environ if env is None else env
    forced = (env.get("KRONVENUE_OPENSSL") or "").strip()
    if forced:
        return forced if os.path.isfile(forced) else None
    found = shutil.which("openssl")
    if found:
        return found
    if os.name == "nt":
        for cand in _WIN_OPENSSL:
            if os.path.isfile(cand):
                return cand
    return None


def apple_from_env(env) -> tuple[AppleCreds | None, list[str]]:
    """(credentials, problems). Problems name the variables only, never their values."""
    vals = {k: (env.get(name) or "").strip() for k, name in APPLE_ENV.items()}
    problems = [f"{APPLE_ENV[k]} is not set" for k in APPLE_ENV if not vals[k]]
    if problems:
        return None, problems
    for k in ("cert", "key", "wwdr"):
        if not os.path.isfile(vals[k]):
            problems.append(f"{APPLE_ENV[k]} is not a readable file")
    if not PASS_TYPE_RE.match(vals["type"]):
        problems.append(f"{APPLE_ENV['type']} is not a valid pass type identifier")
    if not TEAM_RE.match(vals["team"]):
        problems.append(f"{APPLE_ENV['team']} must be the 10 character team identifier")
    if problems:
        return None, problems
    return AppleCreds(vals["cert"], vals["key"], vals["wwdr"], vals["type"], vals["team"],
                      env.get(APPLE_PASSWORD_ENV) or None), []


def https_url(value: str | None) -> str | None:
    """`value` if it is a plain https URL with a host (no spaces, quotes or credentials), else None."""
    value = (value or "").strip()
    if not value or len(value) > 500 or re.search(r"[\s\"'<>\\]", value):
        return None
    try:
        u = urlsplit(value)
    except ValueError:
        return None
    return value if u.scheme == "https" and u.hostname and not u.username and not u.password else None


def google_from_env(env) -> tuple[GoogleCreds | None, list[str]]:
    vals = {k: (env.get(name) or "").strip() for k, name in GOOGLE_ENV.items()}
    problems = [f"{GOOGLE_ENV[k]} is not set" for k in GOOGLE_ENV if not vals[k]]
    if problems:
        return None, problems
    if not ISSUER_RE.match(vals["issuer"]):
        problems.append(f"{GOOGLE_ENV['issuer']} is not a valid issuer id")
    if not EMAIL_RE.match(vals["email"]):
        problems.append(f"{GOOGLE_ENV['email']} is not an email address")
    if not os.path.isfile(vals["key"]):
        problems.append(f"{GOOGLE_ENV['key']} is not a readable file")
    if problems:
        return None, problems
    return GoogleCreds(vals["issuer"], vals["email"], vals["key"], https_url(env.get(GOOGLE_LOGO_ENV))), []


# --------------------------------------------------------------------------- running openssl

_slots = threading.BoundedSemaphore(OPENSSL_SLOTS)


@contextlib.contextmanager
def private_dir():
    """A temporary folder only this user can read (mkdtemp makes it 0700 on POSIX), removed on exit."""
    d = tempfile.mkdtemp(prefix="kv-wallet-")
    try:
        yield Path(d)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _child_env(extra: dict | None = None) -> dict:
    """The environment of an openssl child: ours without the application's secrets, plus `extra`."""
    drop = ("KRONVENUE_", "TICKET_MASTER_SECRET", "STRIPE_", "DATABASE_URL", "KV_WALLET_")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(drop)}
    env.update(extra or {})
    return env


def run_openssl(openssl: str, args: list[str], *, data: bytes | None = None, password: str | None = None) -> bytes:
    """Run `openssl <args>` and return its stdout. Raises WalletError with no detail from the process: a failure is
    logged with the sub-command, the exit code and the first line of openssl's message (password and file paths
    scrubbed). `password` reaches the child through an environment variable, so the caller refers to it as
    `-passin env:KV_WALLET_KEY_PASSWORD`."""
    if not _slots.acquire(timeout=10):
        raise WalletError("openssl busy")
    try:
        kw: dict = {"input": data} if data is not None else {"stdin": subprocess.DEVNULL}
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        res = subprocess.run([openssl, *args], capture_output=True, timeout=OPENSSL_TIMEOUT, shell=False, check=False,
                             env=_child_env({PASSWORD_VAR: password or ""}), creationflags=flags, **kw)
    except subprocess.TimeoutExpired:
        log.error("wallet: openssl %s timed out", args[0] if args else "")
        raise WalletError("openssl timeout") from None
    except OSError as e:
        log.error("wallet: openssl could not be started: %s", type(e).__name__)
        raise WalletError("openssl missing") from None
    finally:
        _slots.release()
    if res.returncode != 0:
        # The first line of stderr says why (wrong password, unreadable file). It holds no secret; the password is
        # scrubbed in any case.
        first = next((ln for ln in res.stderr.decode("utf-8", "replace").splitlines() if ln.strip()), "")
        if password:
            first = first.replace(password, "***")
        for a in args:   # file locations are not secrets, but they do not belong in a log either
            if a and os.path.isabs(a):
                first = first.replace(a, "<file>")
        log.error("wallet: openssl %s failed (exit %s): %s", args[0] if args else "", res.returncode, first[:160])
        raise WalletError("openssl failed")
    return res.stdout


def sign_manifest(openssl: str, creds: AppleCreds, manifest: bytes) -> bytes:
    """Detached PKCS#7/CMS DER signature of manifest.json: openssl smime -binary -sign ... -outform DER."""
    with private_dir() as d:
        src, out = d / "manifest.json", d / "signature"
        try:
            src.write_bytes(manifest)
            run_openssl(openssl, ["smime", "-binary", "-sign", "-md", "sha256", "-certfile", creds.wwdr,
                                  "-signer", creds.cert, "-inkey", creds.key, "-passin", f"env:{PASSWORD_VAR}",
                                  "-in", str(src), "-out", str(out), "-outform", "DER"], password=creds.password)
            sig = out.read_bytes()
        except OSError:
            raise WalletError("temporary file problem") from None
    if len(sig) < 64 or sig[0] != 0x30:   # a DER SEQUENCE
        raise WalletError("bad signature")
    return sig


@contextlib.contextmanager
def google_key_path(key_file: str):
    """Path of a PEM private key for `dgst -sign`. The key file may be the service account JSON that Google lets you
    download: then its `private_key` is written to a private temporary file for the duration of the signature."""
    try:
        raw = Path(key_file).read_bytes()[:65536]
    except OSError:
        raise WalletError("key unreadable") from None
    if not raw.lstrip().startswith(b"{"):
        yield key_file
        return
    try:
        pem = json.loads(raw.decode("utf-8"))["private_key"]
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        raise WalletError("key file is not a service account key") from None
    if not isinstance(pem, str) or "BEGIN" not in pem:
        raise WalletError("key file has no private key")
    with private_dir() as d:
        p = d / "sa.pem"
        try:
            p.write_text(pem, encoding="ascii")
        except (UnicodeEncodeError, OSError):
            raise WalletError("key file has no usable private key") from None
        yield str(p)


def rs256_sign(openssl: str, key_file: str, signing_input: bytes) -> bytes:
    """RSASSA-PKCS1-v1_5 with SHA-256 over `signing_input`: openssl dgst -sha256 -sign."""
    with google_key_path(key_file) as path:
        sig = run_openssl(openssl, ["dgst", "-sha256", "-sign", path, "-passin", f"env:{PASSWORD_VAR}"],
                          data=signing_input)
    if len(sig) < 128:
        raise WalletError("bad signature")
    return sig


# --------------------------------------------------------------------------- demo credentials (dev/test only)

_DEMO_CONF = """[req]
distinguished_name = dn
prompt = no
x509_extensions = v3
[dn]
O = KronVenue DEMO
CN = KronVenue DEMO pass - NOT VALID
[v3]
basicConstraints = critical,CA:FALSE
"""
_demo_lock = threading.Lock()
_demo_cache: dict = {}


def _demo_materials(openssl: str):
    """(AppleCreds, GoogleCreds) built on a throwaway key and self-signed certificate, made once per process."""
    with _demo_lock:
        if "creds" in _demo_cache:
            return _demo_cache["creds"]
        d = Path(tempfile.mkdtemp(prefix="kv-wallet-demo-"))
        atexit.register(shutil.rmtree, str(d), True)
        (d / "demo.cnf").write_text(_DEMO_CONF, encoding="ascii")
        run_openssl(openssl, ["req", "-x509", "-newkey", "rsa:2048", "-nodes", "-sha256", "-days", "30", "-config",
                              str(d / "demo.cnf"), "-keyout", str(d / "key.pem"), "-out", str(d / "cert.pem")])
        apple = AppleCreds(str(d / "cert.pem"), str(d / "key.pem"), str(d / "cert.pem"),
                           "pass.invalid.kronvenue.demo", "DEMO000000", None, True)
        google = GoogleCreds("demo-issuer", "kronvenue-demo@demo.invalid", str(d / "key.pem"), None, True)
        _demo_cache["creds"] = (apple, google)
        return apple, google


# --------------------------------------------------------------------------- small helpers

def clean(value, limit: int = 200) -> str:
    """Text for a pass or a calendar: control and bidi-override characters out, one line, cut to `limit`."""
    text = _CTRL_RE.sub(" ", "" if value is None else str(value))
    return " ".join(text.split())[:limit]


def parse_start(event: dict) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(event.get("starts_at")))
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def venue_local(start_utc: datetime) -> datetime:
    """The start as Romanian wall time with its UTC offset (EET/EEST by the EU rule, like the rest of the site)."""
    local = pages.ro_local(start_utc)
    offset = local - start_utc.replace(tzinfo=None)
    return local.replace(tzinfo=timezone(offset))


def venue_coords(venue: dict) -> tuple[float, float] | None:
    try:
        lat, lng = float(venue.get("lat")), float(venue.get("lng"))
    except (TypeError, ValueError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lng <= 180) or (lat == 0 and lng == 0):
        return None
    return lat, lng


def venue_line(venue: dict) -> str:
    return ", ".join(clean(venue.get(k), 150) for k in ("name", "address", "city") if venue.get(k))


# --------------------------------------------------------------------------- the images of the pass (pure Python PNG)

def _ticket_glyph(x: float, y: float) -> bool:
    """Is the point (unit square) inside the amber ticket: rounded body, two notches and a dashed perforation?"""
    x0, y0, x1, y1, r = 0.03, 0.20, 0.97, 0.80, 0.09
    if not (x0 <= x <= x1 and y0 <= y <= y1):
        return False
    cx, cy = min(max(x, x0 + r), x1 - r), min(max(y, y0 + r), y1 - r)
    if (x - cx) ** 2 + (y - cy) ** 2 > r * r:
        return False
    px = 0.70
    if any((x - px) ** 2 + (y - ny) ** 2 < 0.085 ** 2 for ny in (y0, y1)):
        return False
    return not (abs(x - px) < 0.018 and 0.30 < y < 0.70 and (y - 0.30) % 0.09 < 0.05)


@lru_cache(maxsize=8)
def ticket_png(size: int) -> bytes:
    """A square RGBA PNG with the amber ticket glyph on a transparent background (3x3 supersampling)."""
    ss = 3
    rows = []
    for py in range(size):
        row = bytearray([0])  # filter type 0 (none)
        for px in range(size):
            hits = sum(_ticket_glyph((px + (sx + .5) / ss) / size, (py + (sy + .5) / ss) / size)
                       for sy in range(ss) for sx in range(ss))
            row += bytes(BRAND_ACCENT) + bytes([round(255 * hits / (ss * ss))])
        rows.append(bytes(row))

    def chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows), 9)) + chunk(b"IEND", b""))


def pass_images() -> dict[str, bytes]:
    return {"icon.png": ticket_png(29), "icon@2x.png": ticket_png(58),
            "logo.png": ticket_png(50), "logo@2x.png": ticket_png(100)}


# --------------------------------------------------------------------------- Apple Wallet

def _pass_rgb(value, default: str) -> str:
    """'#211a14' -> 'rgb(33, 26, 20)' (the pass.json colour format); anything that is not a checked hex colour: default."""
    if not (isinstance(value, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", value)):
        return default
    return "rgb(%d, %d, %d)" % (int(value[1:3], 16), int(value[3:5], 16), int(value[5:7], 16))


def brand_logo_png(brand: dict | None) -> bytes | None:
    """The venue's logo file for logo.png when its Brand plan is active (ext_sites). Wallet needs PNG: a JPEG or WebP
    logo keeps the KronVenue glyph. The file was parsed and cleaned at upload (ext_posters)."""
    logo = (brand or {}).get("logo") or {}
    if logo.get("mime") != "image/png" or not logo.get("file"):
        return None
    try:
        return Path(logo["file"]).read_bytes()
    except OSError:
        return None


def build_pass_json(creds: AppleCreds, *, lang: str, order: dict, ticket: dict, number: int, count: int, event: dict,
                    venue: dict, brand: dict | None = None) -> dict:
    """pass.json for one ticket (style eventTicket). The QR message is the signed ticket token. The order id (the
    bearer secret of every ticket in the order) is deliberately NOT in the pass: a pass can be shared on its own.
    `brand` (ext_sites, active Brand plan): the venue's name next to its logo and its checked colours."""
    t = lambda key, **kw: i18n.tr(lang, key, **kw)  # noqa: E731
    title = clean(event.get("title"), 120) or "KronVenue"
    place = clean(venue.get("name"), 100)
    bc = (brand or {}).get("colours") or {}
    start = parse_start(event)
    barcode = {"format": "PKBarcodeFormatQR", "message": ticket["token"], "messageEncoding": "iso-8859-1",
               "altText": f"{t('wallet.f_ticket')} {number}"}
    secondary = []
    if start:
        local = venue_local(start)
        secondary.append({"key": "date", "label": t("wallet.f_date"), "value": local.isoformat(),
                          "dateStyle": "PKDateStyleMedium", "timeStyle": "PKDateStyleShort", "ignoresTimeZone": True})
    if place:
        secondary.append({"key": "venue", "label": t("wallet.f_venue"), "value": place})
    auxiliary = []
    if ticket.get("seat"):
        auxiliary.append({"key": "seat", "label": t("wallet.f_seat"), "value": clean(pages._seat_text(lang, ticket["seat"]), 80)})
    auxiliary.append({"key": "ticket", "label": t("wallet.f_ticket"), "value": t("wallet.ticket_of", n=number, total=count)})
    back = [{"key": "howto", "label": t("wallet.f_howto"), "value": t("wallet.howto")}]
    if venue_line(venue):
        back.append({"key": "address", "label": t("wallet.f_address"), "value": venue_line(venue)})
    # The buyer's name is deliberately not on the Apple pass (data minimisation: nothing asked for it); Google's
    # ticketHolderName is set in build_google_payload.
    ticket_style: dict = {"primaryFields": [{"key": "event", "label": t("wallet.f_event"), "value": title}],
                          "secondaryFields": secondary, "auxiliaryFields": auxiliary, "backFields": back}
    description = t("wallet.pass_desc", title=title)
    if creds.demo:
        ticket_style["headerFields"] = [{"key": "demo", "label": "DEMO", "value": "NOT VALID"}]
        back.insert(0, {"key": "demo", "label": "DEMO", "value": t("wallet.pass_demo")})
        description = f"DEMO - {description}"
    out: dict = {
        "formatVersion": 1,
        "passTypeIdentifier": creds.pass_type_id,
        "teamIdentifier": creds.team_id,
        "serialNumber": ticket["id"],
        "organizationName": "KronVenue (DEMO)" if creds.demo else "KronVenue",
        "description": description,
        "logoText": (clean(brand.get("name"), 40) or "KronVenue") if brand else "KronVenue",
        "backgroundColor": _pass_rgb(bc.get("bg"), BRAND_BG), "foregroundColor": _pass_rgb(bc.get("fg"), BRAND_FG),
        "labelColor": _pass_rgb(bc.get("label"), BRAND_LABEL),
        "barcodes": [barcode],
        "barcode": barcode,   # legacy key for iOS 8 and earlier
        "eventTicket": ticket_style,
    }
    if start:
        out["relevantDate"] = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    coords = venue_coords(venue)
    if coords:
        loc = {"latitude": coords[0], "longitude": coords[1]}
        if place:
            loc["relevantText"] = place
        out["locations"] = [loc]
    return out


def build_pkpass(pass_json: dict, sign, logo_png: bytes | None = None) -> bytes:
    """The .pkpass zip: pass.json, the images, manifest.json (SHA-1 of every other file) and `signature`, the
    detached signature of manifest.json produced by `sign(manifest_bytes)`. `logo_png`: the venue's logo (Brand plan),
    used for logo.png and logo@2x.png (Wallet scales it into the logo area)."""
    files = {"pass.json": json.dumps(pass_json, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
             **pass_images()}
    if logo_png:
        files["logo.png"] = files["logo@2x.png"] = logo_png
    manifest = {name: hashlib.sha1(body, usedforsecurity=False).hexdigest() for name, body in files.items()}
    manifest_bytes = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    files["manifest.json"] = manifest_bytes
    files["signature"] = sign(manifest_bytes)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, body in files.items():
            info = zipfile.ZipInfo(name, date_time=(2024, 1, 1, 0, 0, 0))   # fixed time: same input, same bytes
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            z.writestr(info, body)
    return buf.getvalue()


# --------------------------------------------------------------------------- Google Wallet

def b64url(raw: bytes) -> str:
    """Base64url without padding (RFC 7515)."""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _localized(lang: str, value: str) -> dict:
    return {"defaultValue": {"language": "ro-RO" if lang == "ro" else "en-US", "value": value}}


def build_google_payload(creds: GoogleCreds, *, lang: str, order: dict, ticket: dict, number: int, event: dict,
                         venue: dict, brand: dict | None = None) -> dict:
    """The `payload` of the 'Add to Google Wallet' JWT: one event ticket class and one object, both defined inline.

    The class and object schema (EventTicketClass / EventTicketObject) must be re-checked against Google's current
    documentation when the real issuer account exists: field names, required fields (`reviewStatus` of a class) and
    the allowed values are taken from the public docs as we know them and have not been tried against Google."""
    title = clean(event.get("title"), 120) or "KronVenue"
    class_id = f"{creds.issuer_id}.kronvenue-event-{event['id']}"
    start = parse_start(event)
    cls: dict = {
        "id": class_id,
        "issuerName": "KronVenue (DEMO)" if creds.demo else "KronVenue",
        "reviewStatus": "UNDER_REVIEW",
        "eventName": _localized(lang, f"DEMO - {title}" if creds.demo else title),
        "hexBackgroundColor": GOOGLE_BG,
    }
    bg = ((brand or {}).get("colours") or {}).get("bg")
    if isinstance(bg, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", bg):   # the venue's colour (Brand plan)
        cls["hexBackgroundColor"] = bg
    if clean(venue.get("name")):
        cls["venue"] = {"name": _localized(lang, clean(venue.get("name"), 100)),
                        "address": _localized(lang, ", ".join(clean(venue.get(k), 120) for k in ("address", "city")
                                                              if venue.get(k)) or clean(venue.get("name"), 100))}
    if start:
        cls["dateTime"] = {"start": venue_local(start).isoformat()}
    brand_logo = ((brand or {}).get("logo") or {}).get("url") or ""
    if brand_logo.startswith("https://"):   # the venue's logo (Brand plan); Google fetches it, so https only
        cls["logo"] = {"sourceUri": {"uri": brand_logo}}
    elif creds.logo_url:   # a public https image only; without one the pass simply has no logo
        cls["logo"] = {"sourceUri": {"uri": creds.logo_url}}
    coords = venue_coords(venue)
    if coords:
        cls["locations"] = [{"latitude": coords[0], "longitude": coords[1]}]
    obj: dict = {
        "id": f"{creds.issuer_id}.{ticket['id']}",
        "classId": class_id,
        "state": "ACTIVE",
        "barcode": {"type": "QR_CODE", "value": ticket["token"]},
    }
    if ticket.get("seat"):
        obj["seatInfo"] = {"row": _localized(lang, clean(ticket["seat"].get("row"), 10)),
                           "seat": _localized(lang, clean(ticket["seat"].get("number"), 10))}
    holder = clean(order.get("buyer_name"), 80)   # only when the orders table has such a column
    if holder:
        obj["ticketHolderName"] = holder
    return {"eventTicketClasses": [cls], "eventTicketObjects": [obj]}


def build_google_jwt(openssl: str, creds: GoogleCreds, payload: dict, *, origin: str, issued_at: int) -> str:
    """header.payload.signature, base64url without padding, signed RS256 with the service account key."""
    header = {"alg": "RS256", "typ": "JWT"}
    claims = {"iss": creds.sa_email, "aud": "google", "typ": "savetowallet", "iat": issued_at,
              "origins": [origin], "payload": payload}
    enc = lambda obj: b64url(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))  # noqa: E731
    signing_input = f"{enc(header)}.{enc(claims)}"
    return f"{signing_input}.{b64url(rs256_sign(openssl, creds.key_file, signing_input.encode('ascii')))}"


# --------------------------------------------------------------------------- calendar (RFC 5545)

def ics_text(value) -> str:
    """Escape a TEXT value: backslash, semicolon, comma and line breaks (RFC 5545 section 3.3.11)."""
    s = ("" if value is None else str(value)).replace("\r\n", "\n").replace("\r", "\n")
    s = "\n".join(_CTRL_RE.sub(" ", part) for part in s.split("\n"))   # other control characters never get through
    return s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def ics_fold(line: str) -> str:
    """One content line folded at 75 octets (not characters; never inside a UTF-8 sequence), CRLF at the end.
    A continuation line starts with one space, which counts toward its 75."""
    if len(line.encode("utf-8")) <= 75:
        return line + "\r\n"
    parts: list[bytes] = []
    cur, limit = b"", 75
    for ch in line:
        b = ch.encode("utf-8")
        if len(cur) + len(b) > limit:
            parts.append(cur)
            cur, limit = b"", 74
        cur += b
    parts.append(cur)
    return "\r\n ".join(p.decode("utf-8") for p in parts) + "\r\n"


def _utc_stamp(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def ics_uid(order_id: str, host: str) -> str:
    """Stable for the order (a second download updates the entry in the calendar instead of adding another) and it does
    not repeat the order id, which is the secret of the ticket page."""
    return f"kv-{hashlib.sha256(('kronvenue/calendar/' + order_id).encode()).hexdigest()[:32]}@{host}"


def build_ics(*, lang: str, order: dict, event: dict, venue: dict, base_url: str, now: datetime) -> bytes:
    start = parse_start(event)
    if start is None:
        raise WalletError("event has no valid start")
    host = re.sub(r"[^A-Za-z0-9.-]", "", urlsplit(base_url).hostname or "") or "kronvenue.invalid"
    title = clean(event.get("title"), 200) or "KronVenue"
    live = [t for t in order.get("tickets", []) if not t.get("void")]
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//KronVenue//Tickets//EN", "CALSCALE:GREGORIAN", "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:{ics_uid(order['id'], host)}",
        f"DTSTAMP:{_utc_stamp(now)}",
        f"DTSTART:{_utc_stamp(start)}",
        f"DTEND:{_utc_stamp(start + EVENT_DURATION)}",
        f"SUMMARY:{ics_text(title)}",
    ]
    where = venue_line(venue)
    if where:
        lines.append(f"LOCATION:{ics_text(where)}")
    coords = venue_coords(venue)
    if coords:
        lines.append(f"GEO:{coords[0]:.6f};{coords[1]:.6f}")   # the semicolon separates latitude and longitude
    lines += [
        f"DESCRIPTION:{ics_text(i18n.tr(lang, 'wallet.cal_desc', n=len(live)))}",
        f"URL:{base_url.rstrip('/')}/t/{order['id']}",
        "STATUS:CONFIRMED", "SEQUENCE:0", "TRANSP:OPAQUE",
        "BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{ics_text(i18n.tr(lang, 'wallet.cal_alarm', title=title))}",
        f"TRIGGER:{ALARM_TRIGGER}", "END:VALARM",
        "END:VEVENT", "END:VCALENDAR",
    ]
    return "".join(ics_fold(ln) for ln in lines).encode("utf-8")


# --------------------------------------------------------------------------- the extension

class Wallet:
    """Per-application state: configuration is read from `app.env` on every use, so a test (or an operator who
    restarts nothing) sees changes at once; only the demo certificate is made once, at start-up."""

    def __init__(self, app):
        self.app = app
        self.limiter = RateLimiter(DOWNLOADS_PER_MINUTE, 60)
        self.demo = False
        self._demo_apple: AppleCreds | None = None
        self._demo_google: GoogleCreds | None = None
        self._setup_demo()
        self._log_status()

    # ------------------------------------------------------------------ configuration
    @property
    def env(self):
        return self.app.env

    def openssl(self) -> str | None:
        return find_openssl(self.env)

    def _setup_demo(self) -> None:
        if (self.env.get("KRONVENUE_WALLET_DEMO") or "").strip() != "1":
            return
        if self.env.get("KRONVENUE_ENV") != "test":
            log.error("wallet: KRONVENUE_WALLET_DEMO is refused because KRONVENUE_ENV is not 'test'; demo passes stay off")
            return
        openssl = self.openssl()
        if not openssl:
            log.error("wallet: KRONVENUE_WALLET_DEMO needs the openssl command line, which was not found")
            return
        try:
            self._demo_apple, self._demo_google = _demo_materials(openssl)
        except (WalletError, OSError):
            log.error("wallet: the demo certificate could not be created")
            return
        self.demo = True
        log.warning("wallet: DEMO mode is on: passes are signed with a throwaway certificate and are not valid anywhere")

    def apple(self) -> AppleCreds | None:
        """Usable Apple credentials (real ones first, then the demo ones), or None."""
        if not self.openssl():
            return None
        creds, _ = apple_from_env(self.env)
        return creds or self._demo_apple

    def google(self) -> GoogleCreds | None:
        if not self.openssl():
            return None
        creds, _ = google_from_env(self.env)
        return creds or self._demo_google

    def _log_status(self) -> None:
        apple, a_problems = apple_from_env(self.env)
        google, g_problems = google_from_env(self.env)
        log.info("wallet: apple=%s google=%s demo=%s openssl=%s",
                 "ready" if apple else "off", "ready" if google else "off", self.demo,
                 "found" if self.openssl() else "missing")
        for name, names, creds, problems in (("apple", APPLE_ENV.values(), apple, a_problems),
                                             ("google", GOOGLE_ENV.values(), google, g_problems)):
            if creds is None and any((self.env.get(n) or "").strip() for n in names):
                log.warning("wallet: %s is only partly configured: %s", name, "; ".join(problems))   # names only

    # ------------------------------------------------------------------ lookups
    def _paid_order(self, order_id: str) -> dict:
        try:
            order = self.app.engine.get_order(order_id)
        except EngineError:
            raise ApiError(404, "not_found", "api.not_found") from None
        if order["status"] != "paid":
            raise ApiError(404, "not_found", "api.not_found")
        return order

    @staticmethod
    def _live_ticket(order: dict, ticket_id: str) -> tuple[dict, int]:
        """The ticket and its 1-based number in the order; a ticket of another order or a void one is not found."""
        for n, t in enumerate(order.get("tickets", []), 1):
            if t["id"] == ticket_id and not t["void"]:
                return t, n
        raise ApiError(404, "not_found", "api.not_found")

    def _event_venue(self, order: dict) -> tuple[dict, dict]:
        eng = self.app.engine
        try:
            try:
                ev = eng.get_event(order["event_id"])
            except EngineError as e:
                if e.code != "forbidden":
                    raise
                ev = eng.scanner_manifest(order["event_id"])["event"]   # a private event: the order id is the key here
            return ev, eng.get_venue(ev["venue_id"])
        except EngineError:
            raise ApiError(404, "not_found", "api.not_found") from None

    def _throttle(self, req) -> None:
        self.limiter.check(req.ip)
        self.limiter.add(req.ip)

    def _brand(self, order: dict, lang: str) -> dict | None:
        """The venue's logo and colours while its Brand plan is active (ext_sites through App.brand_for), else None."""
        brand_for = getattr(self.app, "brand_for", None)
        return brand_for(order["event_id"], lang) if brand_for else None

    # ------------------------------------------------------------------ handlers
    def apple_pass(self, req, order_id: str, ticket_id: str) -> Response:
        creds, openssl = self.apple(), self.openssl()
        if creds is None or openssl is None:
            raise ApiError(501, "not_configured", "wallet.not_configured")
        self._throttle(req)
        order = self._paid_order(order_id)
        ticket, number = self._live_ticket(order, ticket_id)
        event, venue = self._event_venue(order)
        brand = self._brand(order, req.lang)
        try:
            body = build_pkpass(build_pass_json(creds, lang=req.lang, order=order, ticket=ticket, number=number,
                                                count=len(order["tickets"]), event=event, venue=venue, brand=brand),
                                lambda manifest: sign_manifest(openssl, creds, manifest), logo_png=brand_logo_png(brand))
        except WalletError:
            raise ApiError(500, "wallet_failed", "wallet.failed") from None
        return Response(200, body, "application/vnd.apple.pkpass", [
            ("Content-Disposition", f'attachment; filename="kronvenue-ticket-{number}.pkpass"'),
            ("Cache-Control", "no-store"), ("X-Robots-Tag", "noindex, nofollow")])

    def google_save(self, req, order_id: str, ticket_id: str) -> Response:
        creds, openssl = self.google(), self.openssl()
        if creds is None or openssl is None:
            raise ApiError(501, "not_configured", "wallet.not_configured")
        self._throttle(req)
        order = self._paid_order(order_id)
        ticket, number = self._live_ticket(order, ticket_id)
        event, venue = self._event_venue(order)
        try:
            jwt = build_google_jwt(openssl, creds, build_google_payload(creds, lang=req.lang, order=order, ticket=ticket,
                                                                       number=number, event=event, venue=venue,
                                                                       brand=self._brand(order, req.lang)),
                                   origin=self.app.base_url, issued_at=int(self.app.engine.clock()))
        except WalletError:
            raise ApiError(500, "wallet_failed", "wallet.failed") from None
        url = GOOGLE_SAVE_URL + jwt
        if len(url) > GOOGLE_URL_SOFT_LIMIT:
            log.warning("wallet: the Google save link is %d characters long, above the documented limit", len(url))
        return Response(302, b"", "text/plain; charset=utf-8", [("Location", url), ("Cache-Control", "no-store"),
                                                                ("X-Robots-Tag", "noindex, nofollow")])

    def calendar(self, req, order_id: str) -> Response:
        order = self._paid_order(order_id)
        if not any(not t["void"] for t in order.get("tickets", [])):
            raise ApiError(404, "not_found", "api.not_found")
        event, venue = self._event_venue(order)
        try:
            body = build_ics(lang=req.lang, order=order, event=event, venue=venue, base_url=self.app.base_url,
                             now=self.app.now())
        except WalletError:
            raise ApiError(404, "not_found", "api.not_found") from None
        return Response(200, body, "text/calendar; charset=utf-8", [
            ("Content-Disposition", 'inline; filename="kronvenue-event.ics"'), ("Cache-Control", "no-store"),
            ("X-Robots-Tag", "noindex, nofollow")])

    # ------------------------------------------------------------------ the links as JSON (integrators)
    def links(self, req, order_id: str) -> Response:
        """GET /api/orders/<order>/links: what the ticket page links to, for an integrator's own ticket screen. The ticket
        page always; the calendar file once the order is paid and has a valid ticket; per valid ticket the Add to Wallet
        links of the providers that are configured (null otherwise, and null for a ticket already scanned, like the
        buttons). The order id is the bearer secret, exactly like /t/<order>. Unknown order: 404."""
        try:
            order = self.app.engine.get_order(order_id)
        except EngineError:
            raise ApiError(404, "not_found", "api.not_found") from None
        base, oid = self.app.base_url, order["id"]
        live = [t for t in order.get("tickets", []) if not t["void"]] if order["status"] == "paid" else []
        apple, google = self.apple() is not None, self.google() is not None
        tickets = [{"ticket_id": t["id"],
                    "apple_wallet": f"{base}/t/{oid}/wallet/apple/{t['id']}.pkpass" if apple and not t["used_at"] else None,
                    "google_wallet": f"{base}/t/{oid}/wallet/google/{t['id']}" if google and not t["used_at"] else None}
                   for t in live]
        return json_response({"order_id": oid, "status": order["status"], "ticket_page": f"{base}/t/{oid}",
                              "calendar": f"{base}/t/{oid}/calendar.ics" if live else None, "tickets": tickets})

    # ------------------------------------------------------------------ the ticket page
    def ticket_hook(self, lang: str, order: dict, event: dict | None) -> dict:
        """What the ticket page adds: wallet buttons under each valid ticket (only for a provider that is ready), and
        below the list the calendar button and the 'save' hint, which need no account and are always there."""
        if order.get("status") != "paid":
            return {}
        tickets = order.get("tickets", [])
        if not any(not t.get("void") for t in tickets):
            return {}
        oid = pages.esc(order["id"])
        a_creds, g_creds = self.apple(), self.google()
        apple, google = a_creds is not None, g_creds is not None
        demo = bool((a_creds and a_creds.demo) or (g_creds and g_creds.demo))
        per_ticket: dict[str, str] = {}
        for n, t in enumerate(tickets, 1):
            if t.get("void") or t.get("used_at") or not (apple or google):
                continue
            tid = pages.esc(t["id"])
            links = []
            if apple:
                links.append(f'<a class="btn" href="/t/{oid}/wallet/apple/{tid}.pkpass" '
                             f'aria-label="{pages.L(lang, "wallet.apple_n", n=n)}">{pages.L(lang, "wallet.apple")}</a>')
            if google:
                links.append(f'<a class="btn" href="/t/{oid}/wallet/google/{tid}" '
                             f'aria-label="{pages.L(lang, "wallet.google_n", n=n)}">{pages.L(lang, "wallet.google")}</a>')
            note = f'<p class="wallet-note">{pages.L(lang, "wallet.demo_note")}</p>' if demo else ""
            per_ticket[t["id"]] = (f'<div class="wallet-actions" role="group" aria-label="{pages.L(lang, "wallet.group_n", n=n)}">'
                                   f'{"".join(links)}</div>{note}')
        after = (f'<div class="wallet-more"><p><a class="btn" href="/t/{oid}/calendar.ics" type="text/calendar">'
                 f'{pages.L(lang, "wallet.calendar")}</a></p>'
                 f'<p class="muted">{pages.L(lang, "wallet.save_hint")}</p></div>')
        return {"per_ticket": per_ticket, "after": after, "styles": ("wallet.css",)}


def routes(app):
    wallet = Wallet(app)
    app.wallet = wallet
    hooks = getattr(app, "ticket_hooks", None)
    if hooks is not None:
        hooks.append(wallet.ticket_hook)
    return [
        ("GET", rf"/t/{ID}/wallet/apple/{ID}\.pkpass", wallet.apple_pass),
        ("GET", rf"/t/{ID}/wallet/google/{ID}", wallet.google_save),
        ("GET", rf"/t/{ID}/calendar\.ics", wallet.calendar),
        ("GET", rf"/api/orders/{ID}/links", wallet.links),
    ]
