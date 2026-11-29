"""A venue's loyalty programme: tiers (Bronze, Silver, Gold, Platinum by default; names and order editable), each with a member
price per ticket category, points on paid orders, an optional automatic tier upgrade, and the member list the venue keeps.
No HTTP in here (kronvenue/ext_members.py). The member price is applied by kronvenue/price_rules.py (step 5 of the price
resolution) inside the engine's checkout transaction.

PERSONAL DATA: card number, e-mail and name of members are the venue's data. Only that venue's key reads or changes them;
another venue's member id is 'not found' exactly like a missing one.

IDENTIFYING A MEMBER AT CHECKOUT, WITHOUT A PASSWORD
  1. the buyer types the card number and the e-mail; the server writes a 6-digit code to the outbox (as an e-mail; nothing is
     sent from this build). The answer is the same whether or not the pair matched (no e-mail when it did not), so the form
     cannot be used to find out who is a member.
  2. the code is stored only as an HMAC (keyed with a key derived from the master secret), compared in constant time, lives
     OTP_SECONDS (10 minutes) and allows OTP_ATTEMPTS (5) tries; the HTTP layer rate-limits both steps per IP and per card.
  3. a right code returns a member token (random, stored hashed, TOKEN_SECONDS) that checkout and the price quote accept for
     events of THAT venue only. The member price then applies to at most `max_member_tickets` tickets per member and event
     (default 2), so one card cannot buy discounted tickets for a crowd.
POINTS: `points_per_ron` points per whole RON of the order's ticket subtotal (no buyer fee), once, when the order is paid; a
refund (Engine.void_order) takes them back once. Automatic upgrade (`upgrade_by` points | spend, over the last 365 days)
moves a member UP to the highest tier whose threshold is reached; nothing ever moves a member down by itself.
SPENDING: the venue sets `points_value_bani`, what 100 points are worth in bani (0 = points cannot be spent). A verified
member may pay part or all of the TICKETS with points, online and at the door (price_rules.plan): the points are held when
the order is made (member_point_spends, the balance goes down at once), spent when it is paid, given back when the hold
runs out or the order is cancelled, and returned on a refund. Spending never lowers the progress towards a tier.
"""
from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import re
import secrets
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

from . import i18n, price_rules, validation  # noqa: F401  (price_rules registers the shared price.v_* texts used here)
from .engine import EngineError

OTP_SECONDS = 600
OTP_ATTEMPTS = 5
TOKEN_SECONDS = 1800
MAX_TIERS = 8
MAX_IMPORT_ROWS = 5000
UPGRADE_BY = ("none", "points", "spend")
RULE_MODES = ("price", "percent")
KEY_RE = re.compile(r"^[a-z][a-z0-9_-]{0,23}$")
CARD_RE = re.compile(r"^[A-Z0-9][A-Z0-9-]{3,31}$")
CODE_RE = re.compile(r"^[0-9]{6}$")
CSV_DANGER = ("=", "+", "-", "@", "\t", "\r")
_CTRL = re.compile(r"[\x00-\x1f\x7f-\x9f  ]+")
MAX_PRICE = 100_000_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS member_programs (
  venue_id     TEXT PRIMARY KEY REFERENCES venues(id),
  program_json TEXT NOT NULL,
  updated_at   TEXT NOT NULL
);

-- PERSONAL DATA (the venue's members): card number, e-mail, name.
CREATE TABLE IF NOT EXISTS members (
  id          TEXT PRIMARY KEY,
  venue_id    TEXT NOT NULL REFERENCES venues(id),
  card_number TEXT NOT NULL,
  email       TEXT NOT NULL,
  name        TEXT NOT NULL DEFAULT '',
  tier        TEXT NOT NULL,
  points      INTEGER NOT NULL DEFAULT 0,
  active      INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0,1)),
  created_at  TEXT NOT NULL,
  updated_at  TEXT NOT NULL,
  UNIQUE (venue_id, card_number)
);
CREATE INDEX IF NOT EXISTS members_venue ON members (venue_id, active);

-- Points: one 'earn' per paid order, one 'reverse' per refunded order, 'adjust' by hand (not built yet).
CREATE TABLE IF NOT EXISTS member_points (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  venue_id   TEXT NOT NULL,
  member_id  TEXT NOT NULL REFERENCES members(id),
  order_id   TEXT,
  kind       TEXT NOT NULL CHECK (kind IN ('earn','reverse','adjust')),
  points     INTEGER NOT NULL,
  spend_bani INTEGER NOT NULL DEFAULT 0,
  at         TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS member_points_once ON member_points (order_id, kind) WHERE order_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS member_points_member ON member_points (member_id, at);

-- One-time codes. code_hash = HMAC(key, id:code); member_id NULL = the card/e-mail pair did not match (never verifies).
CREATE TABLE IF NOT EXISTS member_challenges (
  id               TEXT PRIMARY KEY,
  venue_id         TEXT NOT NULL,
  member_id        TEXT,
  code_hash        TEXT NOT NULL,
  attempts         INTEGER NOT NULL DEFAULT 0,
  expires_at       TEXT NOT NULL,
  verified_at      TEXT,
  token_hash       TEXT UNIQUE,
  token_expires_at TEXT,
  created_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS member_challenges_venue ON member_challenges (venue_id, created_at);
-- Points paying for an order's tickets: held when the order is made, spent when it is paid, released when the hold ends
-- unpaid, returned on a refund. `value_bani` is what they took off the tickets.
CREATE TABLE IF NOT EXISTS member_point_spends (
  order_id   TEXT PRIMARY KEY,
  venue_id   TEXT NOT NULL,
  member_id  TEXT NOT NULL,
  points     INTEGER NOT NULL CHECK (points > 0),
  value_bani INTEGER NOT NULL CHECK (value_bani > 0),
  status     TEXT NOT NULL CHECK (status IN ('held', 'spent', 'released', 'returned')),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS member_point_spends_member ON member_point_spends (member_id, created_at);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


class MemberError(EngineError):
    """A refusal with a localisable `key` (+ `params`) and the form `field` it is about."""

    def __init__(self, code: str, message: str, key: str, field: str | None = None, **params):
        super().__init__(code, message)
        self.key, self.params, self.field = key, params, field

    def text(self, lang: str) -> str:
        return i18n.tr(lang, self.key, **self.params)


def _bad(text_key: str, field: str | None = None, **params) -> MemberError:
    return MemberError("bad_input", "the member data is not valid", text_key, field, **params)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _text(value, n: int) -> str:
    return " ".join(_CTRL.sub(" ", value).split()) if isinstance(value, str) else ""


def _int(value, field: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise _bad("price.v_range", field, lo=lo, hi=hi)
    return value


# =============================================================================== the programme
def default_tiers() -> list[dict]:
    rows = (("bronze", 500, 0, 0), ("silver", 1000, 500, 50_000), ("gold", 1500, 1500, 150_000),
            ("platinum", 2000, 4000, 400_000))
    return [{"key": k, "name_ro": i18n.tr("ro", f"price.mem_tier_{k}"), "name_en": i18n.tr("en", f"price.mem_tier_{k}"),
             "default": {"mode": "percent", "value": off}, "categories": {}, "min_points": pts, "min_spend_bani": spend}
            for k, off, pts, spend in rows]


def default_program() -> dict:
    return {"enabled": True, "name_ro": i18n.tr("ro", "price.mem_prog_name"), "name_en": i18n.tr("en", "price.mem_prog_name"),
            "tiers": default_tiers(), "max_member_tickets": 2, "points_per_ron": 1, "upgrade_by": "none",
            "points_value_bani": 0}


def _rule(raw, field: str):
    if raw is None:
        return None
    if not isinstance(raw, dict) or raw.get("mode") not in RULE_MODES:
        raise _bad("price.mem_v_rule", field)
    hi = MAX_PRICE if raw["mode"] == "price" else 10000
    return {"mode": raw["mode"], "value": _int(raw.get("value"), f"{field}.value", 0, hi)}


PROGRAM_KEYS = {"enabled", "name_ro", "name_en", "tiers", "max_member_tickets", "points_per_ron", "upgrade_by",
                "points_value_bani"}
POINTS_VALUE_MAX = 100_000          # bani per 100 points: at most 1000 lei


def clean_program(raw) -> dict:
    """The programme as stored. Missing fields keep the defaults; every refusal names its field."""
    if not isinstance(raw, dict):
        raise _bad("price.mem_v_program", "program")
    unknown = sorted(set(raw) - PROGRAM_KEYS)
    if unknown:
        raise _bad("price.v_unknown", unknown[0], field_name=unknown[0][:40])
    out = default_program()
    if "enabled" in raw:
        if not isinstance(raw["enabled"], bool):
            raise _bad("price.v_bool", "enabled")
        out["enabled"] = raw["enabled"]
    for k in ("name_ro", "name_en"):
        if k in raw:
            v = _text(raw[k], 60)
            if not v or len(v) > 60:
                raise _bad("price.mem_v_name", k, n=60)
            out[k] = v
    if "max_member_tickets" in raw:
        out["max_member_tickets"] = _int(raw["max_member_tickets"], "max_member_tickets", 1, 10)
    if "points_per_ron" in raw:
        out["points_per_ron"] = _int(raw["points_per_ron"], "points_per_ron", 0, 100)
    if "points_value_bani" in raw:
        out["points_value_bani"] = _int(raw["points_value_bani"], "points_value_bani", 0, POINTS_VALUE_MAX)
    if "upgrade_by" in raw:
        if raw["upgrade_by"] not in UPGRADE_BY:
            raise _bad("price.mem_v_upgrade", "upgrade_by", ways=", ".join(UPGRADE_BY))
        out["upgrade_by"] = raw["upgrade_by"]
    if "tiers" in raw:
        tiers, seen = [], set()
        if not isinstance(raw["tiers"], list) or not 1 <= len(raw["tiers"]) <= MAX_TIERS:
            raise _bad("price.mem_v_tiers", "tiers", n=MAX_TIERS)
        for i, t in enumerate(raw["tiers"]):
            f = f"tiers[{i}]"
            if not isinstance(t, dict):
                raise _bad("price.mem_v_tiers", f, n=MAX_TIERS)
            key = t.get("key")
            if not isinstance(key, str) or not KEY_RE.match(key):
                raise _bad("price.v_key", f"{f}.key")
            if key in seen:
                raise _bad("price.v_key_dup", f"{f}.key", dup=key)
            seen.add(key)
            ro, en = _text(t.get("name_ro"), 40), _text(t.get("name_en"), 40)
            ro, en = ro or en or key, en or ro or key
            if len(ro) > 40 or len(en) > 40:
                raise _bad("price.mem_v_name", f"{f}.name_ro", n=40)
            cats = t.get("categories") or {}
            if not isinstance(cats, dict) or len(cats) > 20:
                raise _bad("price.mem_v_rule", f"{f}.categories")
            clean_cats = {}
            for ck, cv in cats.items():
                if not isinstance(ck, str) or not KEY_RE.match(ck):
                    raise _bad("price.v_key", f"{f}.categories")
                clean_cats[ck] = _rule(cv, f"{f}.categories.{ck}")
            tiers.append({"key": key, "name_ro": ro, "name_en": en, "default": _rule(t.get("default"), f"{f}.default"),
                          "categories": clean_cats,
                          "min_points": _int(t.get("min_points", 0), f"{f}.min_points", 0, 1_000_000_000),
                          "min_spend_bani": _int(t.get("min_spend_bani", 0), f"{f}.min_spend_bani", 0, 100_000_000_000)})
        out["tiers"] = tiers
    return out


def program(c, venue_id: str) -> dict:
    row = c.execute("SELECT program_json FROM member_programs WHERE venue_id = ?", (venue_id,)).fetchone()
    return default_program() if row is None else json.loads(row["program_json"])


def save_program(c, venue_id: str, prog: dict, now_s: str) -> None:
    c.execute("INSERT INTO member_programs (venue_id, program_json, updated_at) VALUES (?, ?, ?) "
              "ON CONFLICT (venue_id) DO UPDATE SET program_json = excluded.program_json, updated_at = excluded.updated_at",
              (venue_id, json.dumps(prog, separators=(",", ":"), ensure_ascii=False), now_s))


def tier_of(prog: dict, key: str) -> dict | None:
    return next((t for t in prog["tiers"] if t["key"] == key), None)


def tier_rule(prog: dict, tier_key: str, category_key: str) -> dict | None:
    """The member rule of a tier for a category: its own entry (null there = no member price), else the tier's default."""
    t = tier_of(prog, tier_key)
    if t is None:
        return None
    if category_key in t["categories"]:
        return t["categories"][category_key]
    return t["default"]


# =============================================================================== members
def clean_card_number(value, field: str = "card_number") -> str:
    s = re.sub(r"\s+", "", value).upper() if isinstance(value, str) else ""
    if not CARD_RE.match(s):
        raise _bad("price.mem_v_card", field)
    return s


def clean_email(value, field: str = "email") -> str:
    try:
        return validation.email(value, field=field).lower()
    except validation.ValidationError:
        raise _bad("price.mem_v_email", field) from None


def clean_name(value, field: str = "name") -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise _bad("price.mem_v_member_name", field, n=80)
    v = _text(value, 80)
    if len(v) > 80:
        raise _bad("price.mem_v_member_name", field, n=80)
    return v


def clean_tier(prog: dict, value, field: str = "tier") -> str:
    if value is None or value == "":
        return prog["tiers"][0]["key"]
    if not isinstance(value, str) or tier_of(prog, value) is None:
        raise _bad("price.mem_v_tier", field, tiers=", ".join(t["key"] for t in prog["tiers"]))
    return value


def member_row(c, venue_id: str, member_id: str):
    return c.execute("SELECT * FROM members WHERE id = ? AND venue_id = ?", (member_id, venue_id)).fetchone()


def member_view(r, prog: dict | None = None) -> dict:
    out = {"id": r["id"], "card_number": r["card_number"], "email": r["email"], "name": r["name"], "tier": r["tier"],
           "points": r["points"], "active": bool(r["active"]), "created_at": r["created_at"], "updated_at": r["updated_at"]}
    if prog is not None:
        t = tier_of(prog, r["tier"])
        out["tier_name_ro"], out["tier_name_en"] = (t["name_ro"], t["name_en"]) if t else (r["tier"], r["tier"])
    return out


def add_member(c, venue_id: str, prog: dict, card, email, name, tier, now_s: str) -> str:
    card, email = clean_card_number(card), clean_email(email)
    name, tier = clean_name(name), clean_tier(prog, tier)
    mid = str(uuid.uuid4())
    try:
        c.execute("INSERT INTO members (id, venue_id, card_number, email, name, tier, created_at, updated_at) "
                  "VALUES (?,?,?,?,?,?,?,?)", (mid, venue_id, card, email, name, tier, now_s, now_s))
    except sqlite3.IntegrityError:
        raise MemberError("conflict", "card number already used", "price.mem_err_card_taken", "card_number") from None
    return mid


# =============================================================================== points and upgrades
def award(c, venue_id: str, member_id: str, order_id: str, subtotal_bani: int, now_s: str) -> int:
    """Points for a paid order, once. Returns the points given (0 when already given or nothing to give)."""
    prog = program(c, venue_id)
    pts = max(0, subtotal_bani) * prog["points_per_ron"] // 100
    got = c.execute("INSERT OR IGNORE INTO member_points (venue_id, member_id, order_id, kind, points, spend_bani, at) "
                    "VALUES (?,?,?,'earn',?,?,?)", (venue_id, member_id, order_id, pts, max(0, subtotal_bani), now_s))
    if got.rowcount != 1:
        return 0
    c.execute("UPDATE members SET points = points + ?, updated_at = ? WHERE id = ?", (pts, now_s, member_id))
    maybe_upgrade(c, venue_id, member_id, prog, now_s)
    return pts


def reverse(c, order_id: str, now_s: str) -> int:
    """A refund takes the order's points (and its spend) back, once. Returns the points taken."""
    earn = c.execute("SELECT * FROM member_points WHERE order_id = ? AND kind = 'earn'", (order_id,)).fetchone()
    if earn is None:
        return 0
    got = c.execute("INSERT OR IGNORE INTO member_points (venue_id, member_id, order_id, kind, points, spend_bani, at) "
                    "VALUES (?,?,?,'reverse',?,?,?)", (earn["venue_id"], earn["member_id"], order_id, -earn["points"],
                                                       -earn["spend_bani"], now_s))
    if got.rowcount != 1:
        return 0
    c.execute("UPDATE members SET points = points - ?, updated_at = ? WHERE id = ?", (earn["points"], now_s, earn["member_id"]))
    return earn["points"]


# --------------------------------------------------------------------------- spending points (price_rules calls these)
def points_value(prog: dict) -> int:
    """What 100 points are worth in bani (0: spending is off). Older programmes have no such key."""
    return int(prog.get("points_value_bani") or 0)


def points_for(value_bani: int, discount_bani: int) -> int:
    """The points that pay `discount_bani` when 100 points are worth `value_bani` (rounded up: never a free bani)."""
    return -(-discount_bani * 100 // value_bani)


def hold_spend(c, venue_id: str, member_id: str, order_id: str, points: int, value_bani: int, now_s: str) -> None:
    c.execute("INSERT INTO member_point_spends (order_id, venue_id, member_id, points, value_bani, status, created_at, "
              "updated_at) VALUES (?,?,?,?,?,'held',?,?)", (order_id, venue_id, member_id, points, value_bani, now_s, now_s))
    c.execute("UPDATE members SET points = points - ?, updated_at = ? WHERE id = ?", (points, now_s, member_id))


def _move(c, order_id: str, frm: tuple, to: str, delta_sign: int, now_s: str) -> int:
    row = c.execute("SELECT * FROM member_point_spends WHERE order_id = ?", (order_id,)).fetchone()
    if row is None or row["status"] not in frm:
        return 0
    got = c.execute("UPDATE member_point_spends SET status = ?, updated_at = ? WHERE order_id = ? AND status = ?",
                    (to, now_s, order_id, row["status"]))
    if got.rowcount != 1:
        return 0
    if delta_sign:
        c.execute("UPDATE members SET points = points + ?, updated_at = ? WHERE id = ?",
                  (delta_sign * row["points"], now_s, row["member_id"]))
    return row["points"]


def settle_spend(c, order_id: str, now_s: str) -> int:
    """The order was paid: held points are spent. Points released meanwhile (a payment after the hold ran out) are taken
    again, even below zero: the buyer did pay the lower price."""
    return _move(c, order_id, ("held",), "spent", 0, now_s) or _move(c, order_id, ("released",), "spent", -1, now_s)


def release_spend(c, order_id: str, now_s: str) -> int:
    """The order ended unpaid: its held points go back to the member."""
    return _move(c, order_id, ("held",), "released", 1, now_s)


def return_spend(c, order_id: str, now_s: str) -> int:
    """The paid order was refunded: the points it spent go back to the member."""
    return _move(c, order_id, ("spent",), "returned", 1, now_s)


def spend_of(c, order_id: str):
    try:
        return c.execute("SELECT * FROM member_point_spends WHERE order_id = ?", (order_id,)).fetchone()
    except sqlite3.OperationalError:
        return None


def window_value(c, member_id: str, by: str, now_s: str) -> int:
    since = _iso(datetime.fromisoformat(now_s.replace("Z", "+00:00")) - timedelta(days=365))
    col = "points" if by == "points" else "spend_bani"
    return c.execute(f"SELECT COALESCE(SUM({col}), 0) FROM member_points WHERE member_id = ? AND at >= ?",
                     (member_id, since)).fetchone()[0]


def maybe_upgrade(c, venue_id: str, member_id: str, prog: dict, now_s: str) -> str | None:
    """Move the member UP to the highest tier whose threshold (points or spend over the last 365 days) is reached. Returns
    the new tier key, or None when nothing changed. Never moves anybody down."""
    by = prog.get("upgrade_by", "none")
    if by == "none":
        return None
    m = member_row(c, venue_id, member_id)
    if m is None:
        return None
    value = window_value(c, member_id, by, now_s)
    keys = [t["key"] for t in prog["tiers"]]
    current = keys.index(m["tier"]) if m["tier"] in keys else -1
    target = current
    for i, t in enumerate(prog["tiers"]):
        if (t["min_points"] if by == "points" else t["min_spend_bani"]) <= value:
            target = max(target, i)
    if target > current:
        c.execute("UPDATE members SET tier = ?, updated_at = ? WHERE id = ?", (keys[target], now_s, member_id))
        return keys[target]
    return None


# =============================================================================== one-time codes
def otp_key(master: bytes) -> bytes:
    return hmac.new(bytes(master), b"kronvenue/member-otp/v1", hashlib.sha256).digest()


def _code_hash(key: bytes, challenge_id: str, code: str) -> str:
    return hmac.new(key, f"{challenge_id}:{code}".encode(), hashlib.sha256).hexdigest()


def start_challenge(c, key: bytes, venue_id: str, card: str, email: str, now: datetime):
    """(challenge id, code or None, member row or None). The code is None when the card/e-mail pair is not an active member
    of this venue: a challenge is stored all the same (it can never verify), so both answers look alike."""
    m = c.execute("SELECT * FROM members WHERE venue_id = ? AND card_number = ?", (venue_id, card)).fetchone()
    match = m is not None and bool(m["active"]) and hmac.compare_digest(m["email"].encode(), email.encode())
    cid = str(uuid.uuid4())
    code = f"{secrets.randbelow(10 ** 6):06d}"
    c.execute("INSERT INTO member_challenges (id, venue_id, member_id, code_hash, expires_at, created_at) "
              "VALUES (?,?,?,?,?,?)", (cid, venue_id, m["id"] if match else None, _code_hash(key, cid, code),
                                       _iso(now + timedelta(seconds=OTP_SECONDS)), _iso(now)))
    return cid, (code if match else None), (m if match else None)


def verify_challenge(c, key: bytes, venue_id: str, challenge_id: str, code: str, now: datetime) -> dict:
    """{"ok": True, "token", "member"} or {"ok": False, "reason": wrong|expired|attempts, "left": tries left}. A failed try
    is COUNTED (the caller commits it): never raise out of the transaction that holds it."""
    now_s = _iso(now)
    row = c.execute("SELECT * FROM member_challenges WHERE id = ? AND venue_id = ?", (challenge_id, venue_id)).fetchone()
    if row is None:
        return {"ok": False, "reason": "wrong", "left": 0}
    if row["verified_at"] is not None or row["expires_at"] <= now_s:
        return {"ok": False, "reason": "expired", "left": 0}
    if row["attempts"] >= OTP_ATTEMPTS:
        return {"ok": False, "reason": "attempts", "left": 0}
    good = hmac.compare_digest(row["code_hash"], _code_hash(key, row["id"], code)) and row["member_id"] is not None
    if not good:
        c.execute("UPDATE member_challenges SET attempts = attempts + 1 WHERE id = ? AND attempts < ?",
                  (row["id"], OTP_ATTEMPTS))
        left = OTP_ATTEMPTS - row["attempts"] - 1
        return {"ok": False, "reason": "attempts" if left <= 0 else "wrong", "left": max(0, left)}
    m = member_row(c, venue_id, row["member_id"])
    if m is None or not m["active"]:
        return {"ok": False, "reason": "wrong", "left": 0}
    token = secrets.token_urlsafe(32)
    done = c.execute("UPDATE member_challenges SET verified_at = ?, token_hash = ?, token_expires_at = ? "
                     "WHERE id = ? AND verified_at IS NULL",
                     (now_s, hashlib.sha256(token.encode()).hexdigest(), _iso(now + timedelta(seconds=TOKEN_SECONDS)),
                      row["id"]))
    if done.rowcount != 1:
        return {"ok": False, "reason": "expired", "left": 0}
    return {"ok": True, "token": token, "member": m}


def member_for_token(c, venue_id: str, token, now: datetime):
    """The active member a checkout token belongs to, for THIS venue, or None (unknown, expired, other venue, deactivated)."""
    if not isinstance(token, str) or not 20 <= len(token) <= 100:
        return None
    h = hashlib.sha256(token.encode()).hexdigest()
    row = c.execute("SELECT * FROM member_challenges WHERE token_hash = ?", (h,)).fetchone()
    if row is None or not hmac.compare_digest(row["token_hash"], h) or row["venue_id"] != venue_id \
            or row["token_expires_at"] is None or row["token_expires_at"] <= _iso(now):
        return None
    m = member_row(c, venue_id, row["member_id"])
    return m if m is not None and m["active"] else None


def mask_email(email: str) -> str:
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain}"


# =============================================================================== CSV
CSV_COLUMNS = ("card_number", "email", "name", "tier")
EXPORT_COLUMNS = ("card_number", "email", "name", "tier", "points", "active", "created_at")


def neutralise(value) -> str:
    """A cell a spreadsheet cannot run as a formula: text starting with = + - @ tab or CR gets a leading '."""
    s = "" if value is None else str(value)
    return "'" + s if s.startswith(CSV_DANGER) else s


def export_csv(rows, prog: dict) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(EXPORT_COLUMNS)
    for r in rows:
        w.writerow([neutralise(x) for x in (r["card_number"], r["email"], r["name"], r["tier"], r["points"],
                                             "yes" if r["active"] else "no", r["created_at"])])
    return buf.getvalue()


def parse_csv(text: str, prog: dict) -> tuple[list[dict], list[dict]]:
    """Rows to import and the errors, each {"line", "field", "key"} (line 1 is the header). A header is required: card_number,
    email (required), name, tier (optional), in any order, separated by commas or semicolons. Nothing is written here."""
    if not isinstance(text, str):
        return [], [{"line": 0, "field": "csv", "key": "price.mem_csv_empty"}]
    text = text.lstrip("﻿")
    lines = text.splitlines()
    if not lines or not lines[0].strip():
        return [], [{"line": 1, "field": "csv", "key": "price.mem_csv_empty"}]
    delim = ";" if lines[0].count(";") > lines[0].count(",") else ","
    reader = csv.reader(io.StringIO(text), delimiter=delim)
    try:
        header = [h.strip().lower() for h in next(reader)]
    except (csv.Error, StopIteration):
        return [], [{"line": 1, "field": "csv", "key": "price.mem_csv_header"}]
    if "card_number" not in header or "email" not in header or set(header) - set(CSV_COLUMNS) or len(set(header)) != len(header):
        return [], [{"line": 1, "field": "csv", "key": "price.mem_csv_header"}]
    rows, errors, seen = [], [], {}
    try:
        for n, raw in enumerate(reader, 2):
            if not any(x.strip() for x in raw):
                continue
            if len(rows) + len(errors) >= MAX_IMPORT_ROWS:
                errors.append({"line": n, "field": "csv", "key": "price.mem_csv_too_many"})
                break
            if len(raw) != len(header):
                errors.append({"line": n, "field": "csv", "key": "price.mem_csv_columns"})
                continue
            rec = dict(zip(header, raw))
            try:
                card = clean_card_number(rec["card_number"])
                email = clean_email(rec["email"].strip())
                name = clean_name(rec.get("name", ""))
                tier = clean_tier(prog, (rec.get("tier") or "").strip().lower())
            except MemberError as e:
                errors.append({"line": n, "field": e.field, "key": e.key, "params": e.params})
                continue
            if card in seen:
                errors.append({"line": n, "field": "card_number", "key": "price.mem_csv_dup", "params": {"line": seen[card]}})
                continue
            seen[card] = n
            rows.append({"line": n, "card_number": card, "email": email, "name": name, "tier": tier})
    except csv.Error:
        errors.append({"line": 0, "field": "csv", "key": "price.mem_csv_header"})
    return rows, errors


# =============================================================================== texts
_RO = {
    "price.mem_prog_name": "Club", "price.mem_tier_bronze": "Bronz", "price.mem_tier_silver": "Argint",
    "price.mem_tier_gold": "Aur", "price.mem_tier_platinum": "Platină",
    "price.mem_v_program": "Programul de fidelitate se trimite ca obiect.",
    "price.mem_v_name": "Numele: între 1 și {n} de caractere.",
    "price.mem_v_upgrade": "Trecerea automată la alt nivel: una dintre {ways}.",
    "price.mem_v_tiers": "Programul are între 1 și {n} niveluri.",
    "price.mem_v_rule": "Prețul de membru: „price” (bani) sau „percent” (puncte de bază reducere), sau nimic.",
    "price.mem_v_card": "Numărul cardului: 4-32 de litere, cifre sau cratime.",
    "price.mem_v_email": "Adresa de email nu este validă.",
    "price.mem_v_member_name": "Numele membrului: cel mult {n} de caractere.",
    "price.mem_v_tier": "Nivelul trebuie să fie unul dintre: {tiers}.",
    "price.mem_v_code": "Codul are 6 cifre.",
    "price.mem_err_card_taken": "Există deja un membru cu acest număr de card.",
    "price.mem_err_nf": "Membrul nu a fost găsit.",
    "price.mem_err_token": "Identificarea de membru nu mai este valabilă. Cere un cod nou.",
    "price.mem_err_code": "Codul nu este corect. Mai ai {left} încercări.",
    "price.mem_err_expired": "Codul a expirat sau a fost folosit deja. Cere un cod nou.",
    "price.mem_err_attempts": "Prea multe încercări greșite pentru acest cod. Cere un cod nou.",
    "price.mem_err_disabled": "Această locație nu are un program de membri activ.",
    "price.mem_csv_empty": "Fișierul CSV este gol.",
    "price.mem_csv_header": "Primul rând trebuie să fie antetul: card_number, email și opțional name, tier.",
    "price.mem_csv_columns": "Rândul are alt număr de coloane decât antetul.",
    "price.mem_csv_dup": "Același număr de card apare și pe rândul {line}.",
    "price.mem_csv_too_many": "Un import poate avea cel mult 5000 de rânduri.",
    "price.mem_email_subject": "Codul tău de membru: {code}",
    "price.mem_email_body": "Codul tău pentru prețul de membru la {venue} este {code}. Este valabil 10 minute. "
                            "Dacă nu l-ai cerut tu, ignoră acest mesaj.",
}

_EN = {
    "price.mem_prog_name": "Club", "price.mem_tier_bronze": "Bronze", "price.mem_tier_silver": "Silver",
    "price.mem_tier_gold": "Gold", "price.mem_tier_platinum": "Platinum",
    "price.mem_v_program": "Send the loyalty programme as an object.",
    "price.mem_v_name": "Name: 1 to {n} characters.",
    "price.mem_v_upgrade": "Automatic upgrade: one of {ways}.",
    "price.mem_v_tiers": "The programme has 1 to {n} tiers.",
    "price.mem_v_rule": "Member price: \"price\" (bani) or \"percent\" (basis points off), or nothing.",
    "price.mem_v_card": "Card number: 4-32 letters, digits or dashes.",
    "price.mem_v_email": "The email address is not valid.",
    "price.mem_v_member_name": "Member name: at most {n} characters.",
    "price.mem_v_tier": "The tier must be one of: {tiers}.",
    "price.mem_v_code": "The code has 6 digits.",
    "price.mem_err_card_taken": "A member with this card number already exists.",
    "price.mem_err_nf": "Member not found.",
    "price.mem_err_token": "Your member check is no longer valid. Ask for a new code.",
    "price.mem_err_code": "The code is not right. {left} tries left.",
    "price.mem_err_expired": "The code has expired or was already used. Ask for a new code.",
    "price.mem_err_attempts": "Too many wrong tries for this code. Ask for a new code.",
    "price.mem_err_disabled": "This venue has no active member programme.",
    "price.mem_csv_empty": "The CSV file is empty.",
    "price.mem_csv_header": "The first row must be the header: card_number, email and optionally name, tier.",
    "price.mem_csv_columns": "The row has a different number of columns than the header.",
    "price.mem_csv_dup": "The same card number is also on row {line}.",
    "price.mem_csv_too_many": "An import can have at most 5000 rows.",
    "price.mem_email_subject": "Your member code: {code}",
    "price.mem_email_body": "Your code for the member price at {venue} is {code}. It is valid for 10 minutes. "
                            "If you did not ask for it, ignore this message.",
}

if "price.mem_prog_name" not in i18n.RO:
    i18n.register("price.", _RO, _EN)
