"""Input validation for KronVenue: pure functions, standard library only, no I/O.

    email(value)            -> normalised address            (raises ValidationError)
    suggest_email(value)    -> a likely fix, or None         (never changes anything by itself)
    phone(value)            -> E.164 string, e.g. '+40722123456'
    format_phone(e164)      -> '0722 123 456' for Romanian numbers
    name(value)             -> clean display name
    event_start(value, now) -> aware UTC datetime of an event start
    date_of_birth(value)    -> datetime.date, optionally checked against a minimum age
    age_on(dob, day)        -> whole years on that day

Every check either returns the normalised value or raises `ValidationError` with a stable machine `code`
(the API turns the code into a Romanian or English message), the `field` it belongs to, and sometimes a
`suggestion` (a typo fix for an email address). The browser has the same rules in
kronvenue/web/static/validate.js; tests/validation_vectors.json is the shared table of cases for both.

Clock-dependent functions take `now` / `today` as arguments (the engine passes its own clock, so tests can
control it). When it is left out they read the system clock once.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime, timedelta, timezone

__all__ = [
    "ValidationError", "CODES", "email", "suggest_email", "phone", "format_phone", "name", "event_start",
    "date_of_birth", "age_on", "bucharest_today", "MAX_DAYS_AHEAD", "YEAR_MIN", "YEAR_MAX", "EMAIL_MAX",
    "NAME_MIN", "NAME_MAX", "KNOWN_EMAIL_DOMAINS", "DISPOSABLE_DOMAINS",
]

# Stable machine codes. The API and the browser map each one to a sentence in both languages (i18n 'buyer.err_*').
CODES = (
    "email_required", "email_invalid", "email_too_long", "email_disposable",
    "phone_required", "phone_invalid", "phone_letters", "phone_too_short", "phone_too_long", "phone_junk",
    "name_required", "name_invalid", "name_too_short", "name_too_long",
    "date_required", "date_invalid", "date_in_past", "date_too_far", "date_out_of_range",
    "dob_invalid", "dob_in_future", "dob_too_old", "age_below_minimum",
)


class ValidationError(ValueError):
    """A value was refused. `code` is stable (see CODES); `message` is English text for logs and developers."""

    def __init__(self, code: str, message: str = "", *, field: str | None = None, suggestion: str | None = None):
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.field = field
        self.suggestion = suggestion

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"ValidationError({self.code!r}, field={self.field!r})"


def _blank(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


# ============================================================================ email

EMAIL_MAX = 254          # whole address
LOCAL_MAX = 64
LABEL_MAX = 63
_RAW_MAX = 320           # anything longer is refused before any further work is done on it

_LOCAL_RE = re.compile(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*")
_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")
_TLD_RE = re.compile(r"(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})")   # letters only, or the punycode form of an IDN TLD

# Throwaway-mail domains. OFF by default: pass block_disposable=True (the API reads KRONVENUE_BLOCK_DISPOSABLE_EMAIL).
# Kept short on purpose; a venue that needs more can pass its own `blocked_domains`.
DISPOSABLE_DOMAINS = frozenset({
    "mailinator.com", "guerrillamail.com", "guerrillamail.net", "sharklasers.com", "10minutemail.com",
    "tempmail.com", "temp-mail.org", "yopmail.com", "trashmail.com", "getnada.com", "maildrop.cc",
    "throwawaymail.com", "dispostable.com", "fakeinbox.com", "mailnesia.com", "tempail.com",
})


def _has_bad_char(s: str) -> bool:
    """Whitespace, control, format (zero-width, bidi) and separator characters anywhere in the text."""
    for ch in s:
        if ch.isspace() or unicodedata.category(ch)[0] in "CZ":
            return True
    return False


def _split_address(s: str) -> tuple[str, str]:
    """(local, ascii lower-case domain) of a syntactically valid address, else ValidationError."""
    if s.count("@") != 1:
        raise ValidationError("email_invalid", "an address has exactly one @")
    local, domain = s.split("@")
    if not local:
        raise ValidationError("email_invalid", "the part before @ is missing")
    if len(local) > LOCAL_MAX:
        raise ValidationError("email_too_long", f"the part before @ has at most {LOCAL_MAX} characters")
    if not _LOCAL_RE.fullmatch(local):   # also refuses a leading, trailing or doubled dot
        raise ValidationError("email_invalid", "the part before @ has a character or dot that is not allowed")
    if not domain:
        raise ValidationError("email_invalid", "the domain is missing")
    if not domain.isascii():   # internationalised domain: store the punycode (xn--) form that mail servers use
        if any(part.startswith("-") or part.endswith("-") for part in domain.split(".")):
            raise ValidationError("email_invalid", "a part of the domain cannot start or end with a hyphen")
        try:
            domain = domain.encode("idna").decode("ascii")
        except UnicodeError:
            raise ValidationError("email_invalid", "the domain name is not valid") from None
    domain = domain.lower()
    labels = domain.split(".")
    if len(labels) < 2:
        raise ValidationError("email_invalid", "the domain needs a dot, as in example.com")
    for label in labels:
        if len(label) > LABEL_MAX:
            raise ValidationError("email_too_long", f"a part of the domain has at most {LABEL_MAX} characters")
        if not _LABEL_RE.fullmatch(label):
            raise ValidationError("email_invalid", "the domain has an empty or malformed part")
    if not _TLD_RE.fullmatch(labels[-1]):
        raise ValidationError("email_invalid", "the domain must end in letters, as in .com or .ro")
    return local, domain


def _domain_blocked(domain: str, blocked) -> bool:
    parts = domain.split(".")
    return any(".".join(parts[i:]) in blocked for i in range(len(parts) - 1))


def _email_core(value, block_disposable: bool = False, blocked_domains=()) -> str:
    if not isinstance(value, str):
        raise ValidationError("email_invalid", "email must be text")
    s = value.strip()
    if len(s) > _RAW_MAX:
        raise ValidationError("email_too_long", f"an email address has at most {EMAIL_MAX} characters")
    if _has_bad_char(s):
        raise ValidationError("email_invalid", "no spaces or control characters are allowed")
    local, domain = _split_address(s)
    out = f"{local}@{domain}"
    if len(out) > EMAIL_MAX:
        raise ValidationError("email_too_long", f"an email address has at most {EMAIL_MAX} characters")
    blocked = set(blocked_domains or ())
    if block_disposable:
        blocked |= DISPOSABLE_DOMAINS
    if blocked and _domain_blocked(domain, {d.lower() for d in blocked}):
        raise ValidationError("email_disposable", "disposable email domains are not accepted")
    return out


def email(value, *, field: str = "email", block_disposable: bool = False, blocked_domains=()) -> str:
    """Strict but practical. One @; local part 1 to 64 characters of letters, digits and !#$%&'*+/=?^_`{|}~-
    with single dots inside only; domain of 2+ labels, each 1 to 63 letters, digits or inner hyphens, ending in a
    TLD of 2+ letters; at most 254 characters; no whitespace or control characters. An internationalised domain
    is converted to its punycode form. Returns local part as typed + '@' + lower-case ASCII domain.
    A refused address that is one slip away from a good one carries it as `suggestion`."""
    if _blank(value):
        raise ValidationError("email_required", "email is required", field=field)
    try:
        return _email_core(value, block_disposable, blocked_domains)
    except ValidationError as e:
        e.field = field
        if e.code == "email_invalid":
            e.suggestion = suggest_email(value)
        raise


# --- typo suggestions: "did you mean ...?" (a hint only, nothing is ever corrected automatically)

# Big providers a typo is compared with. Only these are ever suggested.
KNOWN_EMAIL_DOMAINS = ("gmail.com", "yahoo.com", "yahoo.ro", "outlook.com", "hotmail.com", "icloud.com")
# Real domains that sit one edit away from the list above (mail.com / gmail.com): never "corrected".
_SAFE_DOMAINS = frozenset({
    "mail.com", "gmx.com", "gmx.net", "gmx.de", "aol.com", "msn.com", "live.com", "ymail.com", "me.com",
    "mac.com", "proton.me", "pm.me", "protonmail.com", "yandex.com", "yandex.ru", "zoho.com", "hey.com",
    "fastmail.com", "tutanota.com", "web.de", "t-online.de", "libero.it", "yahoo.fr", "yahoo.de", "yahoo.es",
    "yahoo.it", "yahoo.co.uk", "hotmail.fr", "hotmail.it", "hotmail.de", "hotmail.es", "hotmail.co.uk",
    "outlook.fr", "outlook.de", "outlook.es", "outlook.it", "googlemail.com", "gmail.co.uk",
})
_CANONICAL_TLD = {"gmail": "com", "outlook": "com", "hotmail": "com", "icloud": "com", "yahoo": "com"}
_WRONG_TLDS = frozenset({"ro", "net", "org", "eu", "co", "cm", "con", "cmo", "vom", "xom", "om", "comm", "cpm"})


def _osa(a: str, b: str) -> int:
    """Edit distance counting insert, delete, replace and swapping two neighbours as one step each."""
    if a == b:
        return 0
    la, lb = len(a), len(b)
    prev2: list[int] = []
    prev = list(range(lb + 1))
    for i in range(1, la + 1):
        cur = [i] + [0] * lb
        for j in range(1, lb + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        prev2, prev = prev, cur
    return prev[lb]


def _closest_provider(domain: str) -> str | None:
    if domain in KNOWN_EMAIL_DOMAINS or domain in _SAFE_DOMAINS:
        return None
    sld, _, tld = domain.partition(".")
    if sld in _CANONICAL_TLD and (not tld or tld in _WRONG_TLDS):   # 'gmail', 'gmail.ro', 'gmail.con'
        return f"{sld}.{_CANONICAL_TLD[sld]}"
    best, best_d = None, 99
    for known in KNOWN_EMAIL_DOMAINS:
        ksld, _, ktld = known.partition(".")
        d_all = _osa(domain, known)
        d_sld, d_tld = _osa(sld, ksld), _osa(tld, ktld)
        # one slip anywhere, or one slip in the name plus one in the ending ('hotnail.con')
        if len(domain) >= 6 and (d_all <= 1 or (len(ksld) >= 5 and d_sld <= 1 and d_tld <= 1)):
            d = max(d_all, d_sld + d_tld) if d_all > 1 else d_all
            if d < best_d:
                best, best_d = known, d
    return best


def _repair_domain(domain: str) -> str:
    d = re.sub(r"[,;\s]+", ".", domain.strip().lower())   # 'gmail,com' and 'gmail .com'
    return re.sub(r"\.{2,}", ".", d).strip(".")


def suggest_email(value) -> str | None:
    """A likely correction for a mistyped address, or None. Handles mistakes in the domain only: a comma or space
    for the dot, a doubled @, a missing or wrong ending ('gmail', 'gmail.con') and near-misses of the big
    providers ('gmial.com', 'yahho.com', 'hotnail.com', 'outlok.com'). The result is always a valid address that
    differs from the input; the caller shows it as a question and the buyer decides."""
    if not isinstance(value, str):
        return None
    s = value.strip()
    if len(s) > _RAW_MAX:
        return None
    s = re.sub(r"@{2,}", "@", s)
    if s.count("@") != 1:
        return None
    local, domain = s.split("@")
    if not local or not domain:
        return None
    fixed = _repair_domain(domain)
    close = _closest_provider(fixed)
    try:
        suggestion = _email_core(f"{local}@{close or fixed}")
    except ValidationError:
        return None
    try:
        if _email_core(value) == suggestion:   # the input is already good (only the case of the domain differed)
            return None
    except ValidationError:
        pass
    return suggestion


# ============================================================================ phone

# Romanian numbering: 10 digits nationally (0 + 9), 9 after +40. Mobile 07[2-8]x, landline 02x / 03x.
_RO_NSN_RE = re.compile(r"(?:7[2-8]\d{7}|[23][1-9]\d{7})")
_PHONE_OK = set("0123456789  .-()/+")


def _junk(digits: str) -> bool:
    """Digits that cannot be a real subscriber number: at most two different digits, or six equal in a row."""
    return len(set(digits)) <= 2 or re.search(r"(\d)\1{5}", digits) is not None


def phone(value, *, field: str = "phone") -> str:
    """Normalise a phone number to E.164. Romanian numbers may be written 0722 123 456, 0722.123.456, 0722-123-456,
    (0722) 123 456, +40 722 123 456, +40 (0) 722 123 456 or 0040722123456 and must have a real prefix (mobile
    07[2-8]x, landline 02x or 03x) and the right length. Numbers of other countries are accepted only with a leading
    + or 00 and 8 to 15 digits (E.164: the first digit is not 0). Letters, junk like 0000000000, and wrong lengths
    are refused with their own code."""
    if _blank(value):
        raise ValidationError("phone_required", "phone is required", field=field)
    try:
        return _phone(value)
    except ValidationError as e:
        e.field = field
        raise


def _phone(value) -> str:
    if not isinstance(value, str):
        raise ValidationError("phone_invalid", "phone must be text")
    s = value.strip()
    if len(s) > 40:
        raise ValidationError("phone_too_long", "that is too long for a phone number")
    if any(ch.isalpha() for ch in s):
        raise ValidationError("phone_letters", "a phone number has digits only (no letters)")
    if any(ch not in _PHONE_OK for ch in s):
        raise ValidationError("phone_invalid", "a phone number has digits, spaces, dots, dashes and brackets only")
    opens = s.count("(")
    if "+" in s[1:] or opens != s.count(")") or opens > 1 or (opens and s.index(")") < s.index("(")):
        raise ValidationError("phone_invalid", "the + and the brackets are in the wrong place")
    digits = "".join(c for c in s if "0" <= c <= "9")
    international = s.startswith("+")
    if not international and digits.startswith("00"):
        international, digits = True, digits[2:]
    if not digits:
        raise ValidationError("phone_too_short", "a phone number needs digits")
    if international and digits.startswith("40"):          # Romania written with its country code
        rest = digits[2:]
        if rest.startswith("0"):                           # +40 (0)722... or +40 0722...: the trunk zero is dropped
            rest = rest[1:]
        return _romanian(rest)
    if international:
        if len(digits) < 8:
            raise ValidationError("phone_too_short", "a phone number has at least 8 digits with the country code")
        if len(digits) > 15:
            raise ValidationError("phone_too_long", "a phone number has at most 15 digits")
        if _junk(digits):
            raise ValidationError("phone_junk", "that does not look like a real number")
        if digits.startswith("0"):
            raise ValidationError("phone_invalid", "a number with a country code does not start with 0")
        return "+" + digits
    # national writing: only Romanian numbers, 0 + 9 digits
    if len(digits) < 10:
        raise ValidationError("phone_too_short", "a Romanian number has 10 digits, as in 0722 123 456")
    if len(digits) > 10:
        raise ValidationError("phone_too_long", "a Romanian number has 10 digits, as in 0722 123 456")
    if not digits.startswith("0"):
        raise ValidationError("phone_invalid", "a Romanian number starts with 0, as in 0722 123 456")
    return _romanian(digits[1:])


def _romanian(nsn: str) -> str:
    """`nsn` = the 9 digits after the 0 / +40."""
    if len(nsn) < 9:
        raise ValidationError("phone_too_short", "a Romanian number has 9 digits after 0 or +40")
    if len(nsn) > 9:
        raise ValidationError("phone_too_long", "a Romanian number has 9 digits after 0 or +40")
    if _junk(nsn):
        raise ValidationError("phone_junk", "that does not look like a real number")
    if not _RO_NSN_RE.fullmatch(nsn):
        raise ValidationError("phone_invalid", "Romanian numbers start 072-078 (mobile) or 02x / 03x (landline)")
    return "+40" + nsn


def format_phone(e164: str) -> str:
    """Display form: '0722 123 456' (mobile), '021 123 4567' (Bucharest), '0268 123 456' (other landlines).
    Numbers of other countries come back as '+<digits>' unchanged. Expects the output of `phone()`."""
    if not isinstance(e164, str) or not re.fullmatch(r"\+40\d{9}", e164):
        return e164 if isinstance(e164, str) else ""
    n = "0" + e164[3:]
    if n[1] == "7":
        return f"{n[:4]} {n[4:7]} {n[7:]}"
    if n[:3] in ("021", "031"):
        return f"{n[:3]} {n[3:6]} {n[6:]}"
    return f"{n[:4]} {n[4:7]} {n[7:]}"


# ============================================================================ name

NAME_MIN, NAME_MAX = 2, 80
_NAME_PUNCT = frozenset("-'.’‐‑")
_NAME_URL_RE = re.compile(r"http|www\.|\.(?:com|net|org|ro|eu|io|info|biz|xyz|ru|cn|top|me|co|app|shop|site|online)\b",
                          re.I | re.A)   # re.A: \b means the same as in JavaScript (ASCII words)
_NAME_DOUBLE_RE = re.compile(r"([-'.’‐‑])\1")


def name(value, *, field: str = "name") -> str:
    """A person's name for the ticket list: 2 to 80 characters after tidying; letters of any alphabet (Romanian
    diacritics included, both comma and cedilla forms), spaces, hyphen, apostrophe and dot. Composed form (NFC),
    runs of whitespace become one space, ends are trimmed. Digits, control and invisible characters, '<' '>',
    links ('http', 'www.') and names that do not start with a letter are refused."""
    if _blank(value):
        raise ValidationError("name_required", "name is required", field=field)
    try:
        return _name(value)
    except ValidationError as e:
        e.field = field
        raise


def _name(value) -> str:
    if not isinstance(value, str):
        raise ValidationError("name_invalid", "name must be text")
    if len(value) > 400:
        raise ValidationError("name_too_long", f"a name has at most {NAME_MAX} characters")
    s = unicodedata.normalize("NFC", value)
    chars: list[str] = []
    for ch in s:
        cat = unicodedata.category(ch)
        if ch == "\t" or cat == "Zs":
            chars.append(" ")
        elif cat[0] in "CZ":   # control, invisible (zero-width, bidi), private use, line and paragraph separators
            raise ValidationError("name_invalid", "a name has no control or invisible characters")
        else:
            chars.append(ch)
    s = re.sub(r" {2,}", " ", "".join(chars)).strip()
    if len(s) < NAME_MIN:
        raise ValidationError("name_too_short", f"a name has at least {NAME_MIN} characters")
    if len(s) > NAME_MAX:
        raise ValidationError("name_too_long", f"a name has at most {NAME_MAX} characters")
    letters, prev_letter = 0, False
    for ch in s:
        cat = unicodedata.category(ch)
        if cat[0] == "L":
            letters += 1
            prev_letter = True
            continue
        if cat in ("Mn", "Mc") and prev_letter:
            continue
        prev_letter = False
        if ch == " " or ch in _NAME_PUNCT:
            continue
        raise ValidationError("name_invalid", "a name has letters, spaces, hyphens, apostrophes and dots only")
    first, last = s[0], s[-1]
    if unicodedata.category(first)[0] != "L" or not (unicodedata.category(last)[0] in "LM" or last == "."):
        raise ValidationError("name_invalid", "a name starts with a letter and ends with a letter or a dot")
    if letters < 2 or _NAME_DOUBLE_RE.search(s) or _NAME_URL_RE.search(s):
        raise ValidationError("name_invalid", "that does not look like a name")
    return s


# ============================================================================ dates

MAX_DAYS_AHEAD = 730
YEAR_MIN, YEAR_MAX = 2000, 2100
_UTC = timezone.utc

_ISO_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,9}))?)?(Z|[+-]\d{2}(?::?\d{2})?)?",
                     re.ASCII)

_ZONE_UNSET = object()
_zone = _ZONE_UNSET


def _bucharest_zone():
    """zoneinfo's Europe/Bucharest when the system has timezone data, else None (the fixed EU rule below applies)."""
    global _zone
    if _zone is _ZONE_UNSET:
        try:
            from zoneinfo import ZoneInfo
            _zone = ZoneInfo("Europe/Bucharest")
        except Exception:   # ZoneInfoNotFoundError on Windows without tzdata, ImportError on odd builds
            _zone = None
    return _zone


def _last_sunday(year: int, month: int) -> date:
    d = date(year, month, 31)   # March and October both have 31 days
    return d - timedelta(days=(d.weekday() + 1) % 7)


def _dst_bounds(year: int) -> tuple[datetime, datetime]:
    """Summer time in Romania (the EU rule): from the last Sunday of March 01:00 UTC to the last Sunday of October
    01:00 UTC. Local clocks go 03:00 -> 04:00 (EET to EEST) and 04:00 -> 03:00 (EEST back to EET)."""
    start, end = _last_sunday(year, 3), _last_sunday(year, 10)
    return (datetime(year, 3, start.day, 1, 0, tzinfo=_UTC), datetime(year, 10, end.day, 1, 0, tzinfo=_UTC))


def _fallback_offset_hours(utc: datetime) -> int:
    start, end = _dst_bounds(utc.year)
    return 3 if start <= utc < end else 2


def _fallback_local_to_utc(local: datetime) -> datetime | None:
    """Naive Bucharest wall time -> UTC by the fixed rule. A time that does not exist (the hour skipped in spring)
    gives None; a time that happens twice (the hour repeated in autumn) is read as the first, summer-time one."""
    start, end = _dst_bounds(local.year)
    as_summer = (local - timedelta(hours=3)).replace(tzinfo=_UTC)
    as_winter = (local - timedelta(hours=2)).replace(tzinfo=_UTC)
    summer_ok = start <= as_summer < end
    winter_ok = not (start <= as_winter < end)
    if summer_ok:
        return as_summer
    return as_winter if winter_ok else None


def _local_to_utc(local: datetime, *, use_zoneinfo: bool = True) -> datetime | None:
    zone = _bucharest_zone() if use_zoneinfo else None
    if zone is None:
        return _fallback_local_to_utc(local)
    aware = local.replace(tzinfo=zone, fold=0)
    utc = aware.astimezone(_UTC)
    return utc if utc.astimezone(zone).replace(tzinfo=None) == local else None   # None: that time never happened


def _utc_to_local(utc: datetime, *, use_zoneinfo: bool = True) -> datetime:
    zone = _bucharest_zone() if use_zoneinfo else None
    if zone is not None:
        return utc.astimezone(zone).replace(tzinfo=None)
    return (utc + timedelta(hours=_fallback_offset_hours(utc))).replace(tzinfo=None)


def bucharest_today(now: datetime | None = None) -> date:
    """Today's date on the clocks of Romania (`now` must be aware; default: the system clock)."""
    now = now or datetime.now(_UTC)
    return _utc_to_local(now.astimezone(_UTC)).date()


def _parse_offset(text: str, field: str) -> timezone:
    sign = -1 if text[0] == "-" else 1
    body = text[1:].replace(":", "")
    hh, mm = int(body[:2]), int(body[2:4] or 0)
    minutes = hh * 60 + mm
    if mm > 59 or not (-12 * 60 <= sign * minutes <= 14 * 60):
        raise ValidationError("date_invalid", "the UTC offset is not a real one", field=field)
    return timezone(timedelta(minutes=sign * minutes))


def event_start(value, *, now: datetime | None = None, allow_past: bool = False, max_days: int | None = MAX_DAYS_AHEAD,
                field: str = "starts_at", use_zoneinfo: bool = True) -> datetime:
    """Strict start of an event as an aware UTC datetime.

    Accepts ISO 8601 'YYYY-MM-DDTHH:MM[:SS[.fff]]' with an offset (+02:00, +0200, +02) or Z. A value without an
    offset is Europe/Bucharest wall time (zoneinfo when the system has it, else the EU summer-time rule); a local time
    that never happens (03:30 on the night the clocks go forward) is refused, one that happens twice (03:30 on the
    night they go back) means the first. Refuses: impossible dates (30 February, 24:00, second 60), a start that is
    not after `now` (unless allow_past), one more than `max_days` ahead (default 730), and years outside 2000-2100."""
    if _blank(value):
        raise ValidationError("date_required", "a start date and time is required", field=field)
    now = (now or datetime.now(_UTC)).astimezone(_UTC)
    if not isinstance(value, str) or len(value) > 64:
        raise ValidationError("date_invalid", "the start must be an ISO 8601 date and time", field=field)
    m = _ISO_RE.fullmatch(value.strip())
    if not m:
        raise ValidationError("date_invalid", "the start must look like 2030-06-01T20:00:00+03:00", field=field)
    y, mo, d, hh, mi, ss, frac, off = m.groups()
    try:
        local = datetime(int(y), int(mo), int(d), int(hh), int(mi), int(ss or 0),
                         int(((frac or "") + "000000")[:6]))
    except ValueError:
        raise ValidationError("date_invalid", "that date or time does not exist", field=field) from None
    try:
        if off is None:
            utc = _local_to_utc(local, use_zoneinfo=use_zoneinfo)
            if utc is None:
                raise ValidationError("date_invalid", "that local time does not exist (clocks go forward)", field=field)
        elif off == "Z":
            utc = local.replace(tzinfo=_UTC)
        else:
            utc = local.replace(tzinfo=_parse_offset(off, field)).astimezone(_UTC)
    except OverflowError:   # year 2000 with a +14:00 offset is fine; the edges of datetime are not
        raise ValidationError("date_invalid", "that date or time does not exist", field=field) from None
    if not allow_past and utc <= now:
        raise ValidationError("date_in_past", "starts_at must be in the future", field=field)
    if max_days is not None and utc > now + timedelta(days=max_days):
        raise ValidationError("date_too_far", f"starts_at must be at most {max_days} days ahead", field=field)
    if not YEAR_MIN <= local.year <= YEAR_MAX:
        raise ValidationError("date_out_of_range", f"the year must be between {YEAR_MIN} and {YEAR_MAX}", field=field)
    return utc


# --- date of birth (for age-restricted events)

_DOB_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})", re.ASCII)
MAX_AGE = 120


def age_on(dob: date, on: date) -> int:
    """Whole years of age on the day `on`. A birthday on 29 February is reached on 1 March in a common year."""
    return on.year - dob.year - ((on.month, on.day) < (dob.month, dob.day))


def date_of_birth(value, *, today: date | None = None, min_age: int | None = None, max_age: int = MAX_AGE,
                  field: str = "date_of_birth") -> date:
    """A real calendar date ('YYYY-MM-DD' or a date), not in the future, not more than `max_age` years back. With
    `min_age` the person must be at least that old on `today` (code age_below_minimum)."""
    if _blank(value):
        raise ValidationError("date_required", "a date of birth is required", field=field)
    today = today or bucharest_today()
    if isinstance(value, datetime):
        raise ValidationError("dob_invalid", "a date of birth is a date, not a time", field=field)
    if isinstance(value, date):
        dob = value
    elif isinstance(value, str) and (m := _DOB_RE.fullmatch(value.strip())):
        try:
            dob = date(int(m[1]), int(m[2]), int(m[3]))
        except ValueError:
            raise ValidationError("dob_invalid", "that date does not exist", field=field) from None
    else:
        raise ValidationError("dob_invalid", "a date of birth looks like 1990-02-28", field=field)
    if dob > today:
        raise ValidationError("dob_in_future", "a date of birth cannot be in the future", field=field)
    if age_on(dob, today) > max_age:
        raise ValidationError("dob_too_old", f"a date of birth cannot be more than {max_age} years back", field=field)
    if min_age is not None and age_on(dob, today) < min_age:
        raise ValidationError("age_below_minimum", f"you must be at least {min_age} years old", field=field)
    return dob
