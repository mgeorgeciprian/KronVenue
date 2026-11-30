"""KronVenue engine: the business rules behind ARCHITECTURE.md 'Engine contract'.

Standard library only. Money comes from kronvenue.pricing, tickets from kronvenue.tokens.
Each thread gets its own SQLite connection; every write runs in BEGIN IMMEDIATE.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import math
import re
import secrets
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

from . import db, pricing, tokens, validation

HOLD_SECONDS = 600
SESSION_SECONDS = 16 * 3600
MAX_FAILURES = 5
FAILURE_WINDOW_SECONDS = 600
MAX_QTY = 10

# Reserved seating (optional per event, see "reserved seating" below)
SEAT_TYPES = ("standard", "vip", "wheelchair")
MAX_SEATS = 2000
_SEAT_ID_RE = re.compile(r"^[A-Z]{1,2}[0-9]{1,3}$")

# No whitespace, control characters or the characters that add recipients or comments to a mail header
# (, ; : < > ( ) [ ] \ ") in an address: the confirmation email must go to exactly one mailbox.
_ADDR_NOT = '\\s\\x00-\\x1f\\x7f@,;:<>()\\[\\]\\\\"'
_EMAIL_RE = re.compile(f"^[^{_ADDR_NOT}]{{1,64}}@[^{_ADDR_NOT}]{{1,255}}\\.[^{_ADDR_NOT}]{{2,}}$")
EMAIL_RE = _EMAIL_RE  # shared with the HTTP layer


class EngineError(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message or code


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _same(a: str | None, b: str | None) -> bool:
    if a is None or b is None:
        return False
    return hmac.compare_digest(a.encode(), b.encode())


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_iso(value, field: str = "timestamp") -> datetime:
    if not isinstance(value, str) or not value or len(value) > 64:
        raise EngineError("bad_input", f"{field} must be an ISO-8601 string")
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):  # OverflowError: e.g. 0001-01-01T00:00+05:00 or 9999-12-31T23:59-05:00
        raise EngineError("bad_input", f"{field} is not a valid ISO-8601 time") from None


def _invalid(err: "validation.ValidationError", message: str) -> EngineError:
    """bad_input for a value that kronvenue.validation refused. `message` is the stable engine wording (the
    localisation patterns in i18n match it); the API reads `.validation` for the specific code, field and hint."""
    out = EngineError("bad_input", message)
    out.validation = err
    return out


def _text(value, field: str, max_len: int = 200) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > max_len:
        raise EngineError("bad_input", f"{field} is required (max {max_len} characters)")
    return value.strip()


def _int(value, field: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise EngineError("bad_input", f"{field} must be an integer between {lo} and {hi}")
    return value


class _RateLimiter:
    """In-memory failure counter: MAX_FAILURES failures per window per key."""

    def __init__(self, clock):
        self._clock = clock
        self._lock = threading.Lock()
        self._fails: dict[tuple, list[float]] = {}

    def _recent(self, key) -> list[float]:
        cutoff = self._clock() - FAILURE_WINDOW_SECONDS
        recent = [t for t in self._fails.get(key, []) if t > cutoff]
        if recent:
            self._fails[key] = recent
        else:
            self._fails.pop(key, None)
        return recent

    def check(self, key) -> None:
        with self._lock:
            if len(self._recent(key)) >= MAX_FAILURES:
                raise EngineError("forbidden", "too many failed attempts, try again later")

    def fail(self, key) -> None:
        with self._lock:
            self._recent(key)
            self._fails.setdefault(key, []).append(self._clock())

    def clear(self, key) -> None:
        with self._lock:
            self._fails.pop(key, None)


def new_venue_key(c, venue_id: str, by: str, now_s: str) -> str:
    """Inside a transaction: replace the venue's API key (`by` 'venue' from the Dashboard, 'admin' for a lost key: scripts/
    admin.py new-venue-key). The old key stops working at once. Returns the new key; only its hash is stored."""
    key = "kv_" + secrets.token_urlsafe(32)
    if c.execute("UPDATE venues SET api_key_hash = ? WHERE id = ?", (_sha256(key), venue_id)).rowcount != 1:
        raise EngineError("not_found", "venue not found")
    c.execute("INSERT INTO venue_key_changes (venue_id, changed_at, changed_by) VALUES (?, ?, ?)", (venue_id, now_s, by))
    return key


class Engine:
    def __init__(self, db_path: str, master_secret: bytes, clock=time.time):
        if not isinstance(master_secret, (bytes, bytearray)) or len(master_secret) < 8:
            raise ValueError("master_secret must be bytes (at least 8)")
        self.db_path = db_path
        self._master = bytes(master_secret)
        self.clock = clock
        self._local = threading.local()
        self._limiter = _RateLimiter(clock)
        # Set by kronvenue.ext_bundles (an object with the methods of bundles_core.BundleCore): bundles, merch variants
        # and vouchers. None = orders have no lines and every code path below behaves exactly as it always did.
        self.lines = None
        # Set by kronvenue.ext_prices (an object with the methods of price_rules.PriceCore): price cards, ticket categories and
        # member prices. None, or an event without a card = every code path below behaves exactly as it always did.
        self.prices = None
        db.create_schema(self._conn())

    # ------------------------------------------------------------------ plumbing
    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = db.connect(self.db_path)
            self._local.conn = conn
        return conn

    def ping(self) -> bool:
        """True when the database answers (used by GET /healthz for uptime monitoring)."""
        return self._conn().execute("SELECT 1").fetchone()[0] == 1

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    @contextlib.contextmanager
    def _tx(self):
        conn = self._conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")

    def _now(self) -> datetime:
        return datetime.fromtimestamp(self.clock(), tz=timezone.utc)

    def _month_bounds(self, now: datetime) -> tuple[str, str]:
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        nxt = start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)
        return _iso(start), _iso(nxt)

    # ------------------------------------------------------------------ row helpers
    def _venue_row(self, conn, venue_id) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM venues WHERE id = ?", (str(venue_id),)).fetchone()
        if row is None:
            raise EngineError("not_found", "venue not found")
        return row

    @staticmethod
    def _venue_dict(row) -> dict:
        d = dict(row)
        d.pop("api_key_hash", None)
        d["venue_id"] = d["id"]
        return d

    def _event_row(self, conn, event_id) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM events WHERE id = ?", (str(event_id),)).fetchone()
        if row is None:
            raise EngineError("not_found", "event not found")
        return row

    @staticmethod
    def _event_dict(row) -> dict:
        d = dict(row)
        for secret in ("invite_hash", "access_hash"):
            d.pop(secret, None)
        d["event_id"] = d["id"]
        d["remaining"] = d["capacity"] - d["sold"]
        d["require_phone"] = bool(d.get("require_phone", 1))
        return d

    def _ticket_dicts(self, conn, order_id: str) -> list[dict]:
        rows = conn.execute(
            "SELECT t.*, e.key_version FROM tickets t JOIN events e ON e.id = t.event_id "
            "WHERE t.order_id = ? ORDER BY t.rowid", (order_id,)).fetchall()
        seats = {s["ticket_id"]: s for s in self._order_seats(conn, order_id) if s["ticket_id"]}
        cats = self.prices.ticket_categories(conn, order_id) if self.prices is not None else {}
        out = []
        for r in rows:
            key = tokens.event_key(self._master, r["event_id"], r["key_version"])
            t = {"id": r["id"], "ticket_id": r["id"], "order_id": r["order_id"],
                 "event_id": r["event_id"], "used_at": r["used_at"], "void": bool(r["void"]),
                 "token": tokens.sign(key, uuid.UUID(r["id"]))}
            if r["id"] in seats:  # reserved seating only: the ticket is bound to one seat
                t["seat"] = {k: v for k, v in seats[r["id"]].items() if k != "ticket_id"}
            if r["id"] in cats:   # price cards only: the ticket's category and the price it was sold at
                t["category"] = cats[r["id"]]
            out.append(t)
        return out

    def _order_dict(self, conn, row) -> dict:
        d = dict(row)
        d["order_id"] = d["id"]
        if d["status"] == "paid":
            d["tickets"] = self._ticket_dicts(conn, d["id"])
        seats = self._order_seats(conn, d["id"])
        if seats:  # reserved seating only; general-admission orders look exactly as before
            d["seats"] = [{k: v for k, v in s.items() if k != "ticket_id"} for s in seats]
        if self.lines is not None:  # bundles only: what the order bought (names and prices as they were at checkout)
            lines = self.lines.lines_for(conn, d["id"])
            if lines:
                d["lines"] = lines
        if self.prices is not None:  # price cards only: each ticket's category and price as they were at checkout
            items = self.prices.items_for(conn, d["id"])
            if items:
                d["ticket_prices"] = items
        return d

    def _on_paid(self, c, order_id: str, event_id: str, now_s: str) -> None:
        """Vouchers of a paid order with bundle lines (once); price cards bind tickets to their prices and give member points.
        Nothing happens for an ordinary order."""
        if self.lines is not None:
            self.lines.on_paid(c, order_id, event_id, now_s)
        if self.prices is not None:
            self.prices.on_paid(c, order_id, event_id, now_s)

    def _issue_tickets(self, conn, order_id: str, event_id: str, qty: int) -> None:
        claims = conn.execute("SELECT seat_id FROM seat_claims WHERE order_id = ? AND status IN ('held', 'sold') "
                              "ORDER BY seq", (order_id,)).fetchall()
        if claims:  # reserved seating: one ticket per seat, bound to it
            for k in claims:
                tid = str(uuid.uuid4())
                conn.execute("INSERT INTO tickets (id, order_id, event_id) VALUES (?, ?, ?)", (tid, order_id, event_id))
                conn.execute("UPDATE seat_claims SET ticket_id = ?, status = 'sold' WHERE order_id = ? AND seat_id = ?",
                             (tid, order_id, k["seat_id"]))
            return
        for _ in range(qty):
            conn.execute("INSERT INTO tickets (id, order_id, event_id) VALUES (?, ?, ?)",
                         (str(uuid.uuid4()), order_id, event_id))

    # ------------------------------------------------------------------ venue / onboarding
    def create_venue(self, owner_email: str) -> dict:
        try:
            email = validation.email(owner_email, field="owner_email").lower()
        except validation.ValidationError as e:
            raise _invalid(e, "a valid owner email is required") from None
        venue_id = str(uuid.uuid4())
        api_key = "kv_" + secrets.token_urlsafe(32)
        try:
            with self._tx() as c:
                c.execute("INSERT INTO venues (id, owner_email, api_key_hash, created_at) VALUES (?, ?, ?, ?)",
                          (venue_id, email, _sha256(api_key), _iso(self._now())))
        except sqlite3.IntegrityError:
            raise EngineError("bad_input", "this email is already registered") from None
        return {"venue_id": venue_id, "api_key": api_key}

    def rotate_venue_key(self, venue_id) -> dict:
        """A new API key for the venue, asked for with the current one (the Dashboard). The old key stops working at
        once, everywhere: other tabs and phones, scripts, integrations. Returns {venue_id, api_key, changed_at}; the key
        is shown once, only its hash is kept."""
        with self._tx() as c:
            now_s = _iso(self._now())
            key = new_venue_key(c, str(venue_id), "venue", now_s)
        return {"venue_id": str(venue_id), "api_key": key, "changed_at": now_s}

    def authenticate_venue(self, api_key: str) -> str | None:
        if not isinstance(api_key, str) or not api_key or len(api_key) > 256:
            return None
        h = _sha256(api_key)
        row = self._conn().execute("SELECT id, api_key_hash FROM venues WHERE api_key_hash = ?", (h,)).fetchone()
        if row is not None and _same(row["api_key_hash"], h):
            return row["id"]
        return None

    @staticmethod
    def _recompute_onboarding(c, venue_id: str) -> None:
        v = c.execute("SELECT * FROM venues WHERE id = ?", (venue_id,)).fetchone()
        profile = all(v[k] is not None for k in ("name", "address", "city", "capacity", "company_tax_id"))
        payout = v["payout_account"] is not None and v["payout_verified_at"] is not None
        state = ("active" if profile and payout else "profile_done" if profile
                 else "payout_linked" if payout else "draft")
        c.execute("UPDATE venues SET onboarding = ? WHERE id = ?", (state, venue_id))

    def save_profile(self, venue_id, name, address, city, capacity, company_tax_id) -> dict:
        name = _text(name, "name")
        address = _text(address, "address", 300)
        city = _text(city, "city", 100)
        capacity = _int(capacity, "capacity", 1, 5000)
        # One free trial per company: "RO-123 456", "ro123456" and "123456" are the same company.
        tax = re.sub(r"[^A-Z0-9]", "", _text(company_tax_id, "company_tax_id", 32).upper())
        if not tax:
            raise EngineError("bad_input", "company_tax_id is required (max 32 characters)")
        alias = tax[2:] if tax.startswith("RO") and tax[2:].isdigit() else ("RO" + tax if tax.isdigit() else tax)
        try:
            with self._tx() as c:
                self._venue_row(c, venue_id)
                if c.execute("SELECT 1 FROM venues WHERE company_tax_id IN (?, ?) AND id <> ?",
                             (tax, alias, str(venue_id))).fetchone() is not None:
                    raise EngineError("bad_input", "this company tax id is already registered")
                c.execute("UPDATE venues SET name=?, address=?, city=?, capacity=?, company_tax_id=? WHERE id=?",
                          (name, address, city, capacity, tax, str(venue_id)))
                self._recompute_onboarding(c, str(venue_id))
                return self._venue_dict(self._venue_row(c, venue_id))
        except sqlite3.IntegrityError:
            raise EngineError("bad_input", "this company tax id is already registered") from None

    def link_payout(self, venue_id, account_ref) -> dict:
        ref = _text(account_ref, "account_ref", 128)
        try:
            with self._tx() as c:
                self._venue_row(c, venue_id)
                c.execute("UPDATE venues SET payout_account=?, payout_verified_at=? WHERE id=?",
                          (ref, _iso(self._now()), str(venue_id)))
                self._recompute_onboarding(c, str(venue_id))
                return self._venue_dict(self._venue_row(c, venue_id))
        except sqlite3.IntegrityError:
            raise EngineError("bad_input", "this payout account is already linked") from None

    def get_venue(self, venue_id) -> dict:
        return self._venue_dict(self._venue_row(self._conn(), venue_id))

    # ------------------------------------------------------------------ events
    def create_event(self, venue_id, title, starts_at_iso, capacity, price_bani, visibility="public",
                     require_phone=True) -> dict:
        """`require_phone` (default True): checkout asks the buyer for a phone number. A venue can turn it off."""
        title = _text(title, "title")
        try:  # strict ISO 8601; no offset = Europe/Bucharest; in the future, at most 730 days ahead, years 2000-2100
            starts = validation.event_start(starts_at_iso, now=self._now(), field="starts_at")
        except validation.ValidationError as e:
            raise _invalid(e, {"date_required": "starts_at must be an ISO-8601 string",
                               "date_invalid": "starts_at is not a valid ISO-8601 time",
                               "date_in_past": "starts_at must be in the future"}.get(
                                   e.code, "starts_at is outside the allowed range")) from None
        capacity = _int(capacity, "capacity", 1, 5000)
        price_bani = _int(price_bani, "price_bani", 0, 100_000_000)
        if visibility not in ("public", "private"):
            raise EngineError("bad_input", "visibility must be public or private")
        if not isinstance(require_phone, bool):
            raise EngineError("bad_input", "require_phone must be true or false")
        event_id = str(uuid.uuid4())
        invite = secrets.token_urlsafe(24) if visibility == "private" else None
        with self._tx() as c:
            venue = self._venue_row(c, venue_id)
            if venue["capacity"] is None:
                raise EngineError("not_active", "complete the venue profile first")
            if capacity > venue["capacity"]:
                raise EngineError("bad_input", "event capacity exceeds venue capacity")
            c.execute("INSERT INTO events (id, venue_id, title, starts_at, visibility, invite_hash, capacity, "
                      "price_bani, require_phone) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                      (event_id, str(venue_id), title, _iso(starts), visibility,
                       _sha256(invite) if invite else None, capacity, price_bani, 1 if require_phone else 0))
            event = self._event_dict(self._event_row(c, event_id))
        if invite:
            event["invite_token"] = invite
        return event

    def publish_event(self, event_id, paid=False) -> dict:
        """`paid=True`: the venue chooses a paid event (flat fee, commission) and no free-trial slot is taken. It exists for a
        seated hall with more seats than a free-trial event may have, which otherwise cannot be published while a slot is left."""
        with self._tx() as c:
            ev = self._event_row(c, event_id)
            if ev["status"] == "published":
                return self._event_dict(ev)
            if ev["status"] != "draft":
                raise EngineError("not_active", "event cannot be published")
            venue = self._venue_row(c, ev["venue_id"])
            if venue["onboarding"] != "active":
                raise EngineError("not_active", "venue onboarding is not complete")
            now = self._now()
            if ev["starts_at"] <= _iso(now):
                raise EngineError("expired", "event already started")
            # A free-entry event (price 0) costs nothing and never takes a free-trial slot, so it is never capped either.
            free_entry = pricing.is_free_entry(ev["price_bani"])
            # Atomic free-trial claim: only one concurrent publisher can take the last slot.
            claim = None if (paid or free_entry) else c.execute(
                "UPDATE venues SET free_events_used = free_events_used + 1 WHERE id = ? AND free_events_used < ?",
                (venue["id"], pricing.FREE_EVENTS))
            if claim is not None and claim.rowcount == 1:
                tier, flat = "free_trial", 0
                capacity = min(ev["capacity"], pricing.FREE_EVENT_MAX_TICKETS)
            else:
                tier, capacity = "standard", ev["capacity"]
                flat = 0 if free_entry else pricing.flat_fee(ev["capacity"])
            seats = c.execute("SELECT seat_count FROM seat_layouts WHERE event_id = ?", (ev["id"],)).fetchone()
            if seats is not None and seats["seat_count"] != capacity:
                # Reserved seating: capacity must stay equal to the number of seats, so the free-trial cap cannot
                # silently hide some of them. Raising here rolls back the free-trial claim above.
                raise EngineError("bad_input", f"free trial events allow at most {capacity} seats")
            c.execute("UPDATE events SET status='published', tier=?, flat_fee_bani=?, capacity=?, published_at=? "
                      "WHERE id=? AND status='draft'", (tier, flat, capacity, _iso(now), ev["id"]))
            return self._event_dict(self._event_row(c, ev["id"]))

    EDITABLE = ("title", "starts_at", "capacity", "price_bani", "require_phone")

    def update_event(self, venue_id, event_id, changes: dict) -> tuple[dict, dict]:
        """Change an event of this venue (ext_eventedit). Returns (event, before): `before` holds the old value of each
        field that really changed. A draft takes any change. A published event that has not started takes a new title,
        start (the buyers are told by the caller), capacity (not below the tickets sold and held, not above the venue's
        capacity, a free-trial event at most pricing.FREE_EVENT_MAX_TICKETS), price (only while nothing is sold or held,
        so two buyers never pay two prices for one ticket) and the phone setting. A seated event keeps the capacity of
        its hall. A cancelled event takes nothing. Unknown fields are refused."""
        if not isinstance(changes, dict) or not changes:
            raise EngineError("bad_input", "nothing to change")
        unknown = sorted(set(changes) - set(self.EDITABLE))
        if unknown:
            raise EngineError("bad_input", f"{unknown[0]} cannot be changed")
        new: dict = {}
        if "title" in changes:
            new["title"] = _text(changes["title"], "title")
        if "starts_at" in changes:
            try:
                new["starts_at"] = _iso(validation.event_start(changes["starts_at"], now=self._now(), field="starts_at"))
            except validation.ValidationError as e:
                raise _invalid(e, {"date_required": "starts_at must be an ISO-8601 string",
                                   "date_invalid": "starts_at is not a valid ISO-8601 time",
                                   "date_in_past": "starts_at must be in the future"}.get(
                                       e.code, "starts_at is outside the allowed range")) from None
        if "capacity" in changes:
            new["capacity"] = _int(changes["capacity"], "capacity", 1, 5000)
        if "price_bani" in changes:
            new["price_bani"] = _int(changes["price_bani"], "price_bani", 0, 100_000_000)
        if "require_phone" in changes:
            if not isinstance(changes["require_phone"], bool):
                raise EngineError("bad_input", "require_phone must be true or false")
            new["require_phone"] = 1 if changes["require_phone"] else 0
        with self._tx() as c:
            ev = self._event_row(c, event_id)
            if ev["venue_id"] != str(venue_id):
                raise EngineError("not_found", "event not found")
            if ev["status"] == "cancelled":
                raise EngineError("not_active", "a cancelled event cannot be changed")
            published = ev["status"] == "published"
            if published and ev["starts_at"] <= _iso(self._now()):
                raise EngineError("expired", "event already started")
            new = {k: v for k, v in new.items() if v != ev[k]}
            if "capacity" in new:
                if c.execute("SELECT 1 FROM seat_layouts WHERE event_id = ?", (ev["id"],)).fetchone() is not None:
                    raise EngineError("bad_input", "the capacity of a seated event follows its hall")
                venue = self._venue_row(c, ev["venue_id"])
                if new["capacity"] > venue["capacity"]:
                    raise EngineError("bad_input", "event capacity exceeds venue capacity")
                if new["capacity"] < ev["sold"]:
                    raise EngineError("bad_input", f"capacity cannot go below the {ev['sold']} tickets sold or held")
                if ev["tier"] == "free_trial" and new["capacity"] > pricing.FREE_EVENT_MAX_TICKETS:
                    raise EngineError("bad_input", f"a free-trial event has at most {pricing.FREE_EVENT_MAX_TICKETS} tickets")
            if "price_bani" in new and published and ev["sold"] > 0:
                raise EngineError("not_active", "the price can change only while no ticket is sold or held")
            if new:
                sets = ", ".join(f"{k} = ?" for k in new)
                c.execute(f"UPDATE events SET {sets} WHERE id = ?", (*new.values(), ev["id"]))
            before = {k: (bool(ev[k]) if k == "require_phone" else ev[k]) for k in new}
            return self._event_dict(self._event_row(c, ev["id"])), before

    def ticket_buyers(self, event_id) -> list[dict]:
        """{order_id, email} of every paid online order of an event that has tickets (door buyers have no address, and an
        erased buyer's is undeliverable: kronvenue/privacy.py)."""
        rows = self._conn().execute(
            "SELECT id, buyer_email FROM orders WHERE event_id = ? AND status = 'paid' AND qty > 0 AND "
            "(psp_ref IS NULL OR psp_ref NOT LIKE 'pos-%') AND buyer_email NOT LIKE '%.invalid' ORDER BY created_at, id",
            (str(event_id),)).fetchall()
        return [{"order_id": r["id"], "email": r["buyer_email"]} for r in rows]

    def list_public_events(self, city=None) -> list[dict]:
        sql = ("SELECT e.* FROM events e JOIN venues v ON v.id = e.venue_id "
               "WHERE e.visibility = 'public' AND e.status = 'published' AND e.starts_at > ?")
        params: list = [_iso(self._now())]
        if city is not None:
            sql += " AND lower(v.city) = ?"
            params.append(str(city).strip().lower())
        sql += " ORDER BY e.starts_at, e.id"
        return [self._event_dict(r) for r in self._conn().execute(sql, params).fetchall()]

    def _check_access(self, ev, invite_token) -> None:
        """Private events need the invite token; failures are rate-limited per event."""
        if ev["visibility"] != "private":
            return
        key = ("invite", ev["id"])
        self._limiter.check(key)
        if not isinstance(invite_token, str) or not invite_token:
            raise EngineError("forbidden", "invitation required")
        if not _same(ev["invite_hash"], _sha256(invite_token)):
            self._limiter.fail(key)
            raise EngineError("forbidden", "invitation required")

    def get_event(self, event_id, invite_token=None) -> dict:
        ev = self._event_row(self._conn(), event_id)
        self._check_access(ev, invite_token)
        return self._event_dict(ev)

    def set_min_age(self, event_id, min_age) -> dict:
        """The age limit of an event: None (no limit), 16 or 18 (kronvenue/age.py has the rules and the texts). It applies to
        orders made after the change; the engine itself never checks ages (the HTTP layer asks for the buyer's tick)."""
        if min_age is not None and (isinstance(min_age, bool) or min_age not in (16, 18)):
            raise EngineError("bad_input", "min_age must be 16, 18 or null")
        with self._tx() as c:
            ev = self._event_row(c, event_id)
            c.execute("UPDATE events SET min_age = ? WHERE id = ?", (min_age, ev["id"]))
            return self._event_dict(self._event_row(c, ev["id"]))

    def set_door_code(self, event_id) -> str:
        code = f"{secrets.randbelow(10 ** 6):06d}"
        with self._tx() as c:
            ev = self._event_row(c, event_id)
            c.execute("UPDATE events SET access_hash = ? WHERE id = ?", (self._door_hash(ev["id"], code), ev["id"]))
            # "A new code replaces the old one": sessions opened with the old code (a lost or shared phone) end now.
            c.execute("DELETE FROM scanner_sessions WHERE event_id = ?", (ev["id"],))
        return code

    def _door_hash(self, event_id: str, code: str) -> str:
        # Keyed with the master secret: a leaked database alone cannot be brute-forced (only 10^6 codes) into
        # a scanner session, which would hand out the event's signing key.
        return hmac.new(self._master, f"door/{event_id}/{code}".encode(), hashlib.sha256).hexdigest()

    # ------------------------------------------------------------------ checkout
    def reserve(self, event_id, email, qty, idempotency_key, invite_token=None, seats=None, door_sale=False,
                buyer_name=None, buyer_phone=None, lines=None, categories=None, member_id=None,
                use_points=False) -> dict:
        """`seats` (list of seat ids) is for events with a seat layout: it is required there, refused elsewhere,
        and `qty` must equal its length. The seats are held with the order for the same HOLD_SECONDS.
        `lines` (bundles and merch add-ons, see kronvenue/bundles_core.py; needs ext_bundles) adds bundles and add-ons to
        the plain `qty` tickets (which may then be 0, but the order must hold 1 to 10 tickets in all). The order's
        quantity, subtotal and total come from the lines; stock of the chosen variants is taken in this transaction.
        Not for events with seats and not for door sales. A replay must repeat the lines too.
        `door_sale=True` is for the point of sale: the online processing fee is not charged at the door, so the
        order carries no buyer fee (and the dashboard's buyer-fee total stays true).
        `buyer_name` / `buyer_phone` (optional) are checked with kronvenue.validation and stored tidied (the phone as
        E.164). The engine does not insist on them (door sales have no buyer); the HTTP layer requires them. A replay of
        an idempotency key must carry the same email, quantity, seats, name and phone. This is personal data.
        `categories` (price cards, see kronvenue/price_rules.py; needs ext_prices): one category key per ticket; with `seats`
        the n-th category belongs to the n-th seat AS GIVEN. `member_id` (a member the HTTP layer identified, ext_members)
        asks for the member price. Neither goes with `lines`. On an event that has a price card, the card prices every
        ticket (no categories = its default category) and the prices are stored with the order; elsewhere nothing changes.
        `use_points=True` (with `member_id`): the member's points pay what they can of the tickets (price_rules.plan); they
        leave the balance now and come back if the order ends unpaid. A replay must repeat it."""
        qty = _int(qty, "qty", 1 if lines is None else 0, MAX_QTY)
        if lines is not None:
            if seats is not None or door_sale:
                raise EngineError("bad_input", "bundles cannot be combined with seats or a door sale")
            if self.lines is None:
                raise EngineError("bad_input", "bundles are not available")
            if categories is not None or member_id is not None:
                raise EngineError("bad_input", "bundles cannot be combined with ticket categories")
            lines = self.lines.normalize(lines)
        if (categories is not None or member_id is not None) and self.prices is None:
            raise EngineError("bad_input", "ticket categories are not available")
        if categories is not None:
            categories = self.prices.normalize_categories(categories, qty)
        if member_id is not None and (not isinstance(member_id, str) or not 1 <= len(member_id) <= 64):
            raise EngineError("bad_input", "member_id is not valid")
        if not isinstance(use_points, bool):
            raise EngineError("bad_input", "use_points must be true or false")
        if use_points and (member_id is None or lines is not None):
            raise EngineError("bad_input", "points need a verified member and cannot pay for bundles")
        try:
            email = validation.email(email).lower()
        except validation.ValidationError as e:
            raise _invalid(e, "a valid email is required") from None
        try:
            buyer_name = None if buyer_name is None else validation.name(buyer_name)
            buyer_phone = None if buyer_phone is None else validation.phone(buyer_phone)
        except validation.ValidationError as e:
            raise _invalid(e, f"a valid {e.field} is required") from None
        idem = _text(idempotency_key, "idempotency_key", 128)
        seat_ids = None if seats is None else self._clean_seat_ids(seats)
        if seat_ids is not None and len(seat_ids) != qty:
            raise EngineError("bad_input", "qty must equal the number of seats")
        cat_of_seat = None
        if categories is not None and seat_ids is not None:  # each seat keeps the category it was given with
            cat_of_seat = dict(zip((s.strip().upper() for s in seats), categories))
            categories = [cat_of_seat[s] for s in seat_ids]
        price_sig = (self.prices.signature(categories, member_id, seat_ids, use_points=use_points)
                     if self.prices is not None else None)
        ev0 = self._event_row(self._conn(), event_id)
        self._check_access(ev0, invite_token)
        event_id = ev0["id"]
        with self._tx() as c:
            existing = c.execute("SELECT * FROM orders WHERE event_id = ? AND idempotency_key = ?",
                                 (event_id, idem)).fetchone()
            if existing is not None:
                # A key is only a replay for the buyer who made it: a guessed key must not return someone
                # else's order (its id opens the ticket page).
                old_sig = self.lines.sig_of(c, existing["id"]) if self.lines is not None else None
                new_sig = self.lines.signature(qty, lines) if lines is not None else None
                if (existing["buyer_email"] != email or (lines is None and existing["qty"] != qty)
                        or old_sig != new_sig
                        or existing["buyer_name"] != buyer_name or existing["buyer_phone"] != buyer_phone
                        or self._claimed_seat_ids(c, existing["id"]) != (seat_ids or [])
                        or (self.prices is not None and self.prices.sig_of(c, existing["id"]) != price_sig)):
                    raise EngineError("bad_input", "idempotency_key was already used with different details")
                return self._order_dict(c, existing)
            now = self._now()
            now_s = _iso(now)
            # Nothing else frees abandoned holds when no background job runs: do it before counting stock.
            self._release_stale(c, now_s, event_id)
            plan = None
            if lines is not None:  # bundles: validates, prices and takes the variants' stock (may raise)
                plan = self.lines.plan(c, ev0, qty, lines, now_s)
                seat_rows = seat_prices = None
            else:
                seat_rows = self._seats_for_order(c, event_id, seat_ids)  # None for general admission
                seat_prices = [r["price_bani"] for r in seat_rows] if seat_rows is not None else None
            n = qty if plan is None else plan.tickets  # tickets in the order
            pplan = None
            if self.prices is not None and plan is None:  # price card: one price per ticket (None: the event has no card)
                cats = categories if cat_of_seat is None else [cat_of_seat[r["seat_id"]] for r in seat_rows]
                pplan = self.prices.plan(c, ev0, n, cats, seat_rows, member_id, now, use_points=use_points,
                                         door=door_sale)
                if pplan is not None and seat_rows is not None:  # the seats are claimed at the price really charged
                    seat_rows = [dict(r, price_bani=p) for r, p in zip(seat_rows, pplan.prices)]
                    seat_prices = list(pplan.prices)
            if (plan.subtotal if plan is not None else pplan.subtotal if pplan is not None
                    else sum(seat_prices) if seat_prices is not None else ev0["price_bani"]) == 0:
                # Free tickets are confirmed at once and never expire: cap what one buyer can take.
                taken = c.execute("SELECT COALESCE(SUM(qty), 0) FROM orders WHERE event_id = ? AND buyer_email = ? "
                                  "AND status = 'paid'", (event_id, email)).fetchone()[0]
                if taken + n > MAX_QTY:
                    raise EngineError("bad_input", "ticket limit per email reached for this event")
            if seat_rows is not None:
                self._ensure_seats_free(c, event_id, [r["seat_id"] for r in seat_rows])
            # The oversell guard: one conditional UPDATE.
            got = c.execute("UPDATE events SET sold = sold + ? WHERE id = ? AND status = 'published' "
                            "AND starts_at > ? AND sold + ? <= capacity", (n, event_id, now_s, n))
            if got.rowcount != 1:
                ev = self._event_row(c, event_id)
                if ev["status"] != "published":
                    raise EngineError("not_active", "event is not on sale")
                if ev["starts_at"] <= now_s:
                    raise EngineError("expired", "event already started")
                raise EngineError("sold_out", "not enough tickets left")
            price = ev0["price_bani"]
            # Seats have their own prices: the fee is computed on their true sum, not on qty x event price.
            if plan is not None:  # the buyer fee is computed on the whole amount charged (pricing.quote_subtotal)
                quote = pricing.quote_subtotal(plan.subtotal)
            elif pplan is not None:  # price card: the fee on the true sum of the tickets' prices
                quote = pricing.quote_subtotal(pplan.subtotal)
            else:
                quote = (pricing.quote_order(price, qty) if seat_prices is None
                         else pricing.quote_subtotal(sum(seat_prices)))
            if door_sale:
                quote = pricing.Quote(quote.subtotal, 0, quote.subtotal)
            order_id = str(uuid.uuid4())
            free = quote.total == 0
            hold = _iso(now) if free else _iso(datetime.fromtimestamp(now.timestamp() + HOLD_SECONDS, tz=timezone.utc))
            c.execute("INSERT INTO orders (id, event_id, buyer_email, qty, subtotal_bani, buyer_fee_bani, "
                      "commission_bani, total_bani, status, idempotency_key, hold_expires_at, created_at, paid_at, "
                      "buyer_name, buyer_phone) "
                      "VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)",
                      (order_id, event_id, email, n, quote.subtotal, quote.buyer_fee, quote.total,
                       "paid" if free else "pending", idem, hold, now_s, now_s if free else None,
                       buyer_name, buyer_phone))
            if plan is not None:
                self.lines.record(c, order_id, plan, self.lines.signature(qty, lines))
            if pplan is not None:
                self.prices.record(c, order_id, pplan, price_sig, now_s)
            if seat_rows is not None:
                self._claim_seats(c, order_id, event_id, seat_rows, "sold" if free else "held", now_s)
            if free:
                self._issue_tickets(c, order_id, event_id, n)
                self._on_paid(c, order_id, event_id, now_s)
            return self._order_dict(c, c.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone())

    def confirm_paid(self, psp_event_id, order_id, psp_ref, amount_bani=None) -> list[dict]:
        """`amount_bani` is what the payment provider says it collected; when given it must equal the order total."""
        psp_event_id = _text(psp_event_id, "psp_event_id", 200)
        psp_ref = _text(psp_ref, "psp_ref", 200)
        if amount_bani is not None:
            amount_bani = _int(amount_bani, "amount_bani", 0, 2_000_000_000)
        with self._tx() as c:
            order = c.execute("SELECT * FROM orders WHERE id = ?", (str(order_id),)).fetchone()
            if order is None:
                raise EngineError("not_found", "order not found")
            now = self._now()
            if order["status"] in ("paid", "refund_due"):
                # Already paid. A replay of an event seen before changes nothing. A NEW event for the same payment (the
                # order's own psp_ref) changes nothing either. A new event with ANOTHER psp_ref is a second payment: the
                # buyer was charged twice, so it is recorded once (psp_ref is unique) for a refund by hand, whatever its
                # amount, and the order and its tickets stay exactly as they are.
                seen = c.execute("INSERT INTO psp_events (id, received_at) VALUES (?, ?) ON CONFLICT (id) DO NOTHING",
                                 (psp_event_id, _iso(now)))
                if seen.rowcount == 1 and psp_ref != order["psp_ref"]:
                    c.execute("INSERT INTO payment_exceptions (id, order_id, psp_event_id, psp_ref, amount_bani, kind, "
                              "status, created_at) VALUES (?, ?, ?, ?, ?, 'duplicate_payment', 'open', ?) "
                              "ON CONFLICT DO NOTHING",
                              (str(uuid.uuid4()), order["id"], psp_event_id, psp_ref, amount_bani, _iso(now)))
                return self._ticket_dicts(c, order["id"])
            if amount_bani is not None and amount_bani != order["total_bani"]:
                raise EngineError("bad_input", "payment amount does not match the order total")
            seen = c.execute("INSERT INTO psp_events (id, received_at) VALUES (?, ?) ON CONFLICT (id) DO NOTHING",
                             (psp_event_id, _iso(now)))
            if seen.rowcount == 0:
                return self._ticket_dicts(c, order["id"])  # replay: nothing changes
            if order["status"] == "refunded":
                raise EngineError("bad_input", "order was refunded")
            ev = self._event_row(c, order["event_id"])
            if order["status"] == "expired":
                # Late payment: take the stock back if it is still there, else report it (rolls back).
                got = c.execute("UPDATE events SET sold = sold + ? WHERE id = ? AND status = 'published' "
                                "AND sold + ? <= capacity", (order["qty"], ev["id"], order["qty"]))
                gone = got.rowcount != 1
                if not gone and not self._reclaim_seats(c, order["id"], ev["id"]):
                    # reserved seating: somebody else has the seats now, so the stock taken back above goes back too
                    c.execute("UPDATE events SET sold = sold - ? WHERE id = ?", (order["qty"], ev["id"]))
                    gone = True
                if not gone and self.lines is not None and not self.lines.reclaim(c, order["id"]):
                    # bundles: a size or a bundle cap ran out meanwhile; nothing of the order's stock was taken again
                    c.execute("UPDATE events SET sold = sold - ? WHERE id = ?", (order["qty"], ev["id"]))
                    gone = True
                if gone:  # stock gone: the buyer paid, so a refund is due
                    c.execute("UPDATE orders SET status = ?, psp_ref = ? WHERE id = ?",
                              ("refund_due", psp_ref, order["id"]))
                    return []
            commission = self._order_commission(c, order, ev, now)
            try:
                c.execute("UPDATE orders SET status='paid', commission_bani=?, psp_ref=?, paid_at=? WHERE id=?",
                          (commission, psp_ref, _iso(now), order["id"]))
            except sqlite3.IntegrityError:
                raise EngineError("bad_input", "psp_ref already used by another order") from None
            self._issue_tickets(c, order["id"], ev["id"], order["qty"])
            self._on_paid(c, order["id"], ev["id"], _iso(now))
            return self._ticket_dicts(c, order["id"])

    def _order_commission(self, c, order, ev, now: datetime) -> int:
        """The venue's commission on `order` if it were paid now (runs inside a transaction)."""
        if ev["tier"] == "free_trial":
            return 0
        start, end = self._month_bounds(now)
        sold_month = c.execute(
            "SELECT COALESCE(SUM(o.qty), 0) FROM orders o JOIN events e ON e.id = o.event_id "
            "WHERE e.venue_id = ? AND o.status = 'paid' AND o.subtotal_bani > 0 "
            "AND e.tier <> 'free_trial' AND o.paid_at >= ? AND o.paid_at < ?",
            (ev["venue_id"], start, end)).fetchone()[0]
        seat_prices = [s["price_bani"] for s in self._order_seats(c, order["id"])]
        # bundles: commission on the TICKET PART only, one price per ticket (merch and consumption carry none)
        ticket_prices = self.lines.commission_prices(c, order["id"]) if self.lines is not None else None
        # price cards: the real price of every ticket as sold (category, member price, seat surcharge)
        card_prices = self.prices.commission_prices(c, order["id"]) if self.prices is not None else None
        if card_prices is not None:
            return pricing.commission_for_prices(sold_month, card_prices)
        if ticket_prices is not None:
            return pricing.commission_for_prices(sold_month, ticket_prices)
        if seat_prices:  # reserved seating: each ticket pays commission on its own seat price
            return pricing.commission_for_prices(sold_month, seat_prices)
        return pricing.commission(sold_month, order["qty"], ev["price_bani"])

    def platform_fee_estimate(self, order_id) -> int:
        """What the platform keeps from an unpaid order if it is paid now: the buyer fee plus the venue's commission.
        A card provider that splits the payment (Stripe Connect) takes this as its application fee at checkout; the
        commission written when the payment is confirmed is computed the same way (with one commission band, as today,
        the two are always equal)."""
        with self._tx() as c:
            order = c.execute("SELECT * FROM orders WHERE id = ?", (str(order_id),)).fetchone()
            if order is None:
                raise EngineError("not_found", "order not found")
            ev = self._event_row(c, order["event_id"])
            return int(order["buyer_fee_bani"]) + self._order_commission(c, order, ev, self._now())

    def _release_stale(self, c, now_s: str, event_id: str | None = None) -> int:
        """Expire unpaid orders whose hold ran out and give their stock back (runs inside a transaction)."""
        sql = "SELECT id, event_id, qty FROM orders WHERE status = 'pending' AND hold_expires_at <= ?"
        params: list = [now_s]
        if event_id is not None:
            sql += " AND event_id = ?"
            params.append(event_id)
        rows = c.execute(sql, params).fetchall()
        for r in rows:
            c.execute("UPDATE orders SET status = 'expired' WHERE id = ? AND status = 'pending'", (r["id"],))
            c.execute("UPDATE events SET sold = sold - ? WHERE id = ?", (r["qty"], r["event_id"]))
            c.execute("UPDATE seat_claims SET status = 'released' WHERE order_id = ? AND status = 'held'", (r["id"],))
            if self.lines is not None:
                self.lines.release(c, r["id"])  # bundles: sizes and bundle caps go back on the shelf
            if self.prices is not None:
                self.prices.on_release(c, r["id"], now_s)  # member points held by the order go back
        return len(rows)

    def expire_holds(self) -> int:
        now_s = _iso(self._now())
        with self._tx() as c:
            return self._release_stale(c, now_s)

    def cancel_order(self, order_id) -> dict:
        """The buyer gives up an unpaid order: its stock and seats are released at once (same effect as the hold
        running out; the order ends as 'expired'). Cancelling an already expired order is harmless; a paid order
        cannot be cancelled here."""
        with self._tx() as c:
            order = c.execute("SELECT * FROM orders WHERE id = ?", (str(order_id),)).fetchone()
            if order is None:
                raise EngineError("not_found", "order not found")
            if order["status"] == "pending":
                c.execute("UPDATE orders SET status = 'expired' WHERE id = ? AND status = 'pending'", (order["id"],))
                c.execute("UPDATE events SET sold = sold - ? WHERE id = ?", (order["qty"], order["event_id"]))
                c.execute("UPDATE seat_claims SET status = 'released' WHERE order_id = ? AND status = 'held'",
                          (order["id"],))
                if self.lines is not None:
                    self.lines.release(c, order["id"])
                if self.prices is not None:
                    self.prices.on_release(c, order["id"], _iso(self._now()))
            elif order["status"] != "expired":
                raise EngineError("not_active", "only an unpaid order can be cancelled")
            return self._order_dict(c, c.execute("SELECT * FROM orders WHERE id = ?", (order["id"],)).fetchone())

    def get_order(self, order_id) -> dict:
        c = self._conn()
        row = c.execute("SELECT * FROM orders WHERE id = ?", (str(order_id),)).fetchone()
        if row is None:
            raise EngineError("not_found", "order not found")
        return self._order_dict(c, row)

    def ticket_token(self, ticket_id) -> str:
        row = self._conn().execute(
            "SELECT t.id, e.id AS event_id, e.key_version FROM tickets t JOIN events e ON e.id = t.event_id "
            "WHERE t.id = ?", (str(ticket_id),)).fetchone()
        if row is None:
            raise EngineError("not_found", "ticket not found")
        key = tokens.event_key(self._master, row["event_id"], row["key_version"])
        return tokens.sign(key, uuid.UUID(row["id"]))

    # ------------------------------------------------------------------ door
    def scanner_login(self, event_id, door_code) -> dict:
        ev = self._event_row(self._conn(), event_id)
        key = ("door", ev["id"])
        self._limiter.check(key)
        code = door_code if isinstance(door_code, str) else ""
        if not _same(ev["access_hash"], self._door_hash(ev["id"], code)):
            self._limiter.fail(key)
            raise EngineError("forbidden", "wrong door code")
        self._limiter.clear(key)
        session = secrets.token_urlsafe(32)
        now = self._now()
        with self._tx() as c:
            c.execute("INSERT INTO scanner_sessions (token_hash, event_id, created_at, expires_at) VALUES (?,?,?,?)",
                      (_sha256(session), ev["id"], _iso(now),
                       _iso(datetime.fromtimestamp(now.timestamp() + SESSION_SECONDS, tz=timezone.utc))))
        return {"session": session, "event": self._event_dict(ev)}

    def scanner_session(self, session) -> str | None:
        if not isinstance(session, str) or not session or len(session) > 256:
            return None
        h = _sha256(session)
        row = self._conn().execute("SELECT token_hash, event_id, expires_at FROM scanner_sessions "
                                   "WHERE token_hash = ?", (h,)).fetchone()
        if row is None or not _same(row["token_hash"], h) or row["expires_at"] <= _iso(self._now()):
            return None
        return row["event_id"]

    def scanner_manifest(self, event_id) -> dict:
        c = self._conn()
        ev = self._event_row(c, event_id)
        key = tokens.event_key(self._master, ev["id"], ev["key_version"])
        ids = [r["id"] for r in c.execute("SELECT id FROM tickets WHERE event_id = ? AND void = 0 ORDER BY rowid",
                                          (ev["id"],)).fetchall()]
        manifest = {"event_key_b64": base64.urlsafe_b64encode(key).decode(), "key_version": ev["key_version"],
                    "ticket_ids": ids, "event": self._event_dict(ev)}
        labels, kinds = {}, {}
        for r in c.execute("SELECT k.ticket_id, k.seat_id, s.seat_type FROM seat_claims k LEFT JOIN event_seats s "
                           "ON s.event_id = k.event_id AND s.seat_id = k.seat_id "
                           "WHERE k.event_id = ? AND k.ticket_id IS NOT NULL", (ev["id"],)):
            labels[r["ticket_id"]] = r["seat_id"]
            if r["seat_type"] in ("vip", "wheelchair"):
                kinds[r["ticket_id"]] = r["seat_type"]
        if labels:  # reserved seating only: lets an offline scanner show the seat of a ticket (labels, no buyer data)
            manifest["seats"] = labels
            if kinds:  # only the non-standard seats, to keep the payload small: {ticket_id: "vip" | "wheelchair"}
                manifest["seat_types"] = kinds
        if self.prices is not None:  # price cards only: each ticket's category (and "check ID") for the offline scanner
            self.prices.manifest(c, ev["id"], manifest)
        return manifest

    def _log_scan(self, c, ticket_id, event_id, device_id, scanned_s, result) -> None:
        c.execute("INSERT INTO scan_logs (ticket_id, event_id, device_id, scanned_at, received_at, result) "
                  "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (device_id, ticket_id, scanned_at) DO NOTHING",
                  (ticket_id, event_id, device_id, scanned_s, _iso(self._now()), result))

    def _foreign_ticket(self, c, token: str, event_id: str):
        """Ticket row if `token` is a genuine token of a different event, else None."""
        try:
            raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
            tid = str(uuid.UUID(bytes=raw[:16]))
        except Exception:
            return None
        row = c.execute("SELECT t.id, t.event_id, e.key_version FROM tickets t JOIN events e ON e.id = t.event_id "
                        "WHERE t.id = ?", (tid,)).fetchone()
        if row is None or row["event_id"] == event_id:
            return None
        key = tokens.event_key(self._master, row["event_id"], row["key_version"])
        return row if tokens.verify(key, token) is not None else None

    def scan(self, event_id, token, device_id, scanned_at_iso, max_future_skew=None) -> dict:
        """`max_future_skew` (seconds, optional): a scan stamped further ahead than this is a phone with a wrong
        clock, and for the "who was first" decision it counts as happening now. Without it the client time is
        trusted as given. The scan is still logged under the client's own value, so re-sends stay harmless."""
        device_id = _text(device_id, "device_id", 128)
        at = _parse_iso(scanned_at_iso, "scanned_at")
        stamp = _iso(at)  # identity of this scan: a re-send carries the same value
        scanned = stamp   # the time that decides who was first
        if max_future_skew is not None:
            now = self._now()
            if at > now + timedelta(seconds=max_future_skew):
                scanned = _iso(now)
        if not isinstance(token, str):
            token = ""
        with self._tx() as c:
            ev = self._event_row(c, event_id)
            event_id = ev["id"]
            key = tokens.event_key(self._master, event_id, ev["key_version"])
            tid = tokens.verify(key, token[:64])
            ticket = c.execute("SELECT * FROM tickets WHERE id = ?", (str(tid),)).fetchone() if tid else None
            if ticket is None or ticket["event_id"] != event_id:
                other = self._foreign_ticket(c, token[:64], event_id) if tid is None else None
                if other is not None:
                    self._log_scan(c, other["id"], event_id, device_id, stamp, "wrong_event")
                    return {"result": "wrong_event", "ticket_id": other["id"], "first_scanned_at": None}
                self._log_scan(c, None, event_id, device_id, stamp, "forged")
                return {"result": "forged", "ticket_id": None, "first_scanned_at": None}
            tid_s = ticket["id"]
            prior = c.execute("SELECT result FROM scan_logs WHERE device_id = ? AND ticket_id = ? "
                              "AND scanned_at = ?", (device_id, tid_s, stamp)).fetchone()
            seat = self._seat_label(c, tid_s)  # reserved seating only: {"seat": "E7"} shows the door staff the place
            if self.prices is not None:  # price cards only: {"category": {..., "id_check": true}} -> "Check ID: Student"
                seat.update(self.prices.scan_info(c, tid_s))
            if prior is not None:  # same scan re-sent: report what it currently is, change nothing
                return {"result": prior["result"], "ticket_id": tid_s, "first_scanned_at": ticket["used_at"], **seat}
            if ticket["void"]:
                self._log_scan(c, tid_s, event_id, device_id, stamp, "void")
                return {"result": "void", "ticket_id": tid_s, "first_scanned_at": ticket["used_at"], **seat}
            used = ticket["used_at"]
            if used is None or scanned < used:
                if used is not None:  # an earlier scan arrived late: it now wins
                    c.execute("UPDATE scan_logs SET result = 'duplicate' WHERE ticket_id = ? AND result = 'accepted'",
                              (tid_s,))
                c.execute("UPDATE tickets SET used_at = ? WHERE id = ?", (scanned, tid_s))
                self._log_scan(c, tid_s, event_id, device_id, stamp, "accepted")
                return {"result": "accepted", "ticket_id": tid_s, "first_scanned_at": scanned, **seat}
            self._log_scan(c, tid_s, event_id, device_id, stamp, "duplicate")
            return {"result": "duplicate", "ticket_id": tid_s, "first_scanned_at": used, **seat}

    def sync_scans(self, event_id, device_id, scans, max_future_skew=None) -> list[dict]:
        if not isinstance(scans, (list, tuple)) or len(scans) > 5000:
            raise EngineError("bad_input", "scans must be a list (max 5000)")
        parsed = []
        for s in scans:
            if not isinstance(s, dict) or "token" not in s or "scanned_at" not in s:
                raise EngineError("bad_input", "each scan needs token and scanned_at")
            parsed.append((s["token"], s["scanned_at"], _parse_iso(s["scanned_at"], "scanned_at")))
        results: dict[int, dict] = {}
        # Process oldest first so earlier scans win without needing a later correction.
        for idx in sorted(range(len(parsed)), key=lambda i: parsed[i][2]):
            results[idx] = self.scan(event_id, parsed[idx][0], device_id, parsed[idx][1], max_future_skew)
        # A seated ticket also reports its place (`seat`, `seat_info`), a card-priced one its `category`; general admission
        # results keep their two keys.
        return [{"token": parsed[i][0], "result": results[i]["result"],
                 **{k: results[i][k] for k in ("seat", "seat_info", "category") if k in results[i]}}
                for i in range(len(parsed))]

    # ------------------------------------------------------------------ reporting
    def venue_dashboard(self, venue_id) -> dict:
        c = self._conn()
        self._venue_row(c, venue_id)
        events = []
        for ev in c.execute("SELECT * FROM events WHERE venue_id = ? ORDER BY starts_at, id", (str(venue_id),)):
            agg = c.execute(
                "SELECT COALESCE(SUM(CASE WHEN status='paid' THEN qty END),0) AS sold, "
                "COALESCE(SUM(CASE WHEN status='pending' THEN qty END),0) AS held, "
                "COALESCE(SUM(CASE WHEN status='refund_due' THEN 1 END),0) AS refunds, "
                "COALESCE(SUM(CASE WHEN status='paid' THEN subtotal_bani END),0) AS gross, "
                "COALESCE(SUM(CASE WHEN status='paid' THEN buyer_fee_bani END),0) AS fees, "
                "COALESCE(SUM(CASE WHEN status='paid' THEN commission_bani END),0) AS comm "
                "FROM orders WHERE event_id = ?", (ev["id"],)).fetchone()
            events.append({"event": self._event_dict(ev), "sold": agg["sold"], "held": agg["held"], "refund_due_orders": agg["refunds"],
                           "remaining": ev["capacity"] - ev["sold"], "gross_bani": agg["gross"],
                           "buyer_fees_bani": agg["fees"], "commission_bani": agg["comm"]})
        start, end = self._month_bounds(self._now())
        m = c.execute(
            "SELECT COALESCE(SUM(o.qty),0), COALESCE(SUM(o.commission_bani),0) FROM orders o "
            "JOIN events e ON e.id = o.event_id WHERE e.venue_id = ? AND o.status = 'paid' "
            "AND o.subtotal_bani > 0 AND e.tier <> 'free_trial' AND o.paid_at >= ? AND o.paid_at < ?",
            (str(venue_id), start, end)).fetchone()
        flat = c.execute("SELECT COALESCE(SUM(flat_fee_bani),0) FROM events WHERE venue_id = ? "
                         "AND published_at >= ? AND published_at < ?", (str(venue_id), start, end)).fetchone()[0]
        return {"events": events, "month_tickets": m[0], "month_total_due_bani": m[1] + flat}

    PAYMENT_ISSUE_STATUSES = ("open", "resolved")

    def payment_issues(self, venue_id=None, *, status: str | None = "open", limit: int = 50, offset: int = 0) -> dict:
        """Recorded payment exceptions (a second payment on an order that was already paid), newest first: one venue's, or
        every venue's when `venue_id` is None (the platform owner's admin API). `status` 'open', 'resolved' or None (both).
        Returns {"open": open count, "total": matching count, "items": [...]}. Never any buyer data: ids, the event title,
        the provider's reference and event id, the amounts."""
        where, params = ["1 = 1"], []
        if venue_id is not None:
            where.append("e.venue_id = ?")
            params.append(str(venue_id))
        base = ("FROM payment_exceptions x JOIN orders o ON o.id = x.order_id JOIN events e ON e.id = o.event_id "
                "LEFT JOIN venues v ON v.id = e.venue_id WHERE " + " AND ".join(where))
        c = self._conn()
        open_n = c.execute(f"SELECT COUNT(*) {base} AND x.status = 'open'", params).fetchone()[0]
        if status is not None:
            base += " AND x.status = ?"
            params = [*params, status]
        total = c.execute(f"SELECT COUNT(*) {base}", params).fetchone()[0]
        rows = c.execute(
            f"SELECT x.*, o.event_id, o.total_bani AS order_total_bani, o.psp_ref AS order_psp_ref, e.title, e.venue_id, "
            f"v.name AS venue_name {base} ORDER BY x.created_at DESC, x.id LIMIT ? OFFSET ?",
            [*params, int(limit), int(offset)]).fetchall()
        items = [{"id": r["id"], "kind": r["kind"], "status": r["status"], "created_at": r["created_at"],
                  "order_id": r["order_id"], "event_id": r["event_id"], "event_title": r["title"],
                  "venue_id": r["venue_id"], "venue_name": r["venue_name"], "psp_event_id": r["psp_event_id"],
                  "psp_ref": r["psp_ref"], "first_psp_ref": r["order_psp_ref"], "amount_bani": r["amount_bani"],
                  "order_total_bani": r["order_total_bani"]} for r in rows]
        return {"open": open_n, "total": total, "items": items}

    def payment_issue(self, venue_id, issue_id) -> dict:
        """One recorded second payment of this venue's orders (another venue's is 'not found'), with what a refund needs:
        the second payment's reference and amount, the order and its buyer address (for the server only)."""
        r = self._conn().execute(
            "SELECT x.*, o.event_id, o.buyer_email, o.total_bani AS order_total_bani, e.title, e.venue_id "
            "FROM payment_exceptions x JOIN orders o ON o.id = x.order_id JOIN events e ON e.id = o.event_id "
            "WHERE x.id = ?", (str(issue_id),)).fetchone()
        if r is None or r["venue_id"] != str(venue_id):
            raise EngineError("not_found", "payment issue not found")
        return {"id": r["id"], "status": r["status"], "order_id": r["order_id"], "event_id": r["event_id"],
                "event_title": r["title"], "psp_ref": r["psp_ref"], "amount_bani": r["amount_bani"],
                "order_total_bani": r["order_total_bani"], "buyer_email": r["buyer_email"], "created_at": r["created_at"]}

    def resolve_payment_issue(self, venue_id, issue_id) -> dict:
        """Close a second payment of this venue's orders (refunded through the app or settled by hand). Repeating it
        changes nothing. The order and its tickets are not touched."""
        self.payment_issue(venue_id, issue_id)
        with self._tx() as c:
            c.execute("UPDATE payment_exceptions SET status = 'resolved' WHERE id = ? AND status = 'open'", (str(issue_id),))
        return self.payment_issue(venue_id, issue_id)

    ATTENDEE_STATUSES = ("paid", "pending", "refund_due", "refunded")

    def list_attendees(self, venue_id, event_id, *, status=None, limit=500, offset=0,
                       skip_email_suffix=None) -> dict:
        """PERSONAL DATA (name, email, phone of buyers). For the venue that owns the event and nobody else: an event of
        another venue is 'not found', exactly like an unknown id. Abandoned (expired) holds are not attendees. Each
        row is {name, email, phone, qty, status}: never an order id (that id opens the tickets). `skip_email_suffix`
        leaves out orders whose address ends with it (the synthetic buyers of door sales).
        Returns {event_id, attendees, more}; `more` is true when another page follows."""
        limit = _int(limit, "limit", 1, 1000)
        offset = _int(offset, "offset", 0, 10_000_000)
        if status is not None and status not in self.ATTENDEE_STATUSES:
            raise EngineError("bad_input", "status is not valid")
        c = self._conn()
        ev = self._event_row(c, event_id)
        if ev["venue_id"] != str(venue_id):
            raise EngineError("not_found", "event not found")
        sql = ("SELECT buyer_name, buyer_email, buyer_phone, qty, status FROM orders "
               "WHERE event_id = ? AND status <> 'expired' AND qty > 0")   # a food & drinks pre-order has no ticket: no attendee
        params: list = [ev["id"]]
        if status is not None:
            sql += " AND status = ?"
            params.append(status)
        if skip_email_suffix:
            sql += " AND buyer_email NOT LIKE ? ESCAPE '\\'"
            params.append("%" + skip_email_suffix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_"))
        sql += " ORDER BY created_at, id LIMIT ? OFFSET ?"
        rows = c.execute(sql, (*params, limit + 1, offset)).fetchall()
        return {"event_id": ev["id"], "more": len(rows) > limit,
                "attendees": [{"name": r["buyer_name"], "email": r["buyer_email"], "phone": r["buyer_phone"],
                               "qty": r["qty"], "status": r["status"]} for r in rows[:limit]]}

    # ------------------------------------------------------------------ reserved seating
    # Optional per event. An event with no row in seat_layouts is general admission and never touches this code.
    # Layout generation (the geometry) lives in kronvenue/ext_seating.py; the engine stores and sells seats.
    # A seat is "active" in at most one order: seat_claims has a unique index on (event_id, seat_id) for the
    # statuses held and sold, so even a bug here cannot sell a seat twice.
    @staticmethod
    def _clean_seat_ids(seats) -> list[str]:
        """Seat ids as a sorted list of upper-case ids; raises bad_input for anything else."""
        msg = f"seats must be a list of 1 to {MAX_QTY} seat ids"
        if not isinstance(seats, (list, tuple)) or not 1 <= len(seats) <= MAX_QTY:
            raise EngineError("bad_input", msg)
        out = []
        for s in seats:
            s = s.strip().upper() if isinstance(s, str) else ""
            if not _SEAT_ID_RE.match(s):
                raise EngineError("bad_input", msg)
            out.append(s)
        if len(set(out)) != len(out):
            raise EngineError("bad_input", "the same seat was chosen twice")
        return sorted(out)

    @staticmethod
    def _seat_error(code: str, message: str, seats) -> EngineError:
        err = EngineError(code, message)
        err.seats = list(seats)  # which seats the message is about (the API reports them)
        return err

    @staticmethod
    def _active_claims(c, event_id: str, seat_ids, not_order: str = "") -> list[str]:
        """Those of `seat_ids` that are held or sold by an order other than `not_order`."""
        marks = ",".join("?" * len(seat_ids))
        rows = c.execute(f"SELECT seat_id FROM seat_claims WHERE event_id = ? AND seat_id IN ({marks}) "
                         "AND status IN ('held', 'sold') AND order_id <> ?", (event_id, *seat_ids, not_order)).fetchall()
        return sorted(r["seat_id"] for r in rows)

    def _claimed_seat_ids(self, c, order_id: str) -> list[str]:
        return sorted(r["seat_id"] for r in c.execute("SELECT seat_id FROM seat_claims WHERE order_id = ?",
                                                      (order_id,)).fetchall())

    def _seat_rows(self, c, event_id: str, seat_ids) -> list:
        marks = ",".join("?" * len(seat_ids))
        rows = c.execute(f"SELECT * FROM event_seats WHERE event_id = ? AND seat_id IN ({marks}) ORDER BY seq",
                         (event_id, *seat_ids)).fetchall()
        if len(rows) != len(seat_ids):
            known = {r["seat_id"] for r in rows}
            raise self._seat_error("bad_input", "unknown seat", [s for s in seat_ids if s not in known])
        return rows

    def _seats_for_order(self, c, event_id: str, seat_ids):
        """Seat rows (in room order) for an order, or None for general admission. A seat map event needs seats,
        a general-admission event refuses them."""
        seated = c.execute("SELECT 1 FROM seat_layouts WHERE event_id = ?", (event_id,)).fetchone() is not None
        if not seated:
            if seat_ids is not None:
                raise EngineError("bad_input", "this event has no seat map")
            return None
        if seat_ids is None:
            raise EngineError("bad_input", "seats are required for this event")
        return self._seat_rows(c, event_id, seat_ids)

    def _ensure_seats_free(self, c, event_id: str, seat_ids) -> None:
        taken = self._active_claims(c, event_id, seat_ids)
        if taken:
            raise self._seat_error("sold_out", "seat is not available", taken)

    def _claim_seats(self, c, order_id: str, event_id: str, seat_rows, status: str, now_s: str) -> None:
        for i, r in enumerate(seat_rows):
            try:
                c.execute("INSERT INTO seat_claims (order_id, event_id, seat_id, seq, price_bani, status, created_at) "
                          "VALUES (?, ?, ?, ?, ?, ?, ?)",
                          (order_id, event_id, r["seat_id"], i, r["price_bani"], status, now_s))
            except sqlite3.IntegrityError:
                # The unique index on active claims refused a seat the check above did not see: a rival won it.
                taken = self._active_claims(c, event_id, [x["seat_id"] for x in seat_rows], order_id)
                raise self._seat_error("sold_out", "seat is not available", taken or [r["seat_id"]]) from None

    def _reclaim_seats(self, c, order_id: str, event_id: str) -> bool:
        """Late payment on an expired order: hold its released seats again if nobody else has them.
        True when there was nothing to take back (general admission) or all seats are back."""
        ids = [r["seat_id"] for r in c.execute("SELECT seat_id FROM seat_claims WHERE order_id = ? "
                                               "AND status = 'released'", (order_id,)).fetchall()]
        if not ids:
            return True
        if self._active_claims(c, event_id, ids, order_id):
            return False
        try:
            c.execute("UPDATE seat_claims SET status = 'held' WHERE order_id = ? AND status = 'released'", (order_id,))
        except sqlite3.IntegrityError:
            return False
        return True

    @staticmethod
    def _order_seats(c, order_id: str) -> list[dict]:
        """The seats of an order that are still its own (held or sold), in the order of the tickets."""
        rows = c.execute(
            "SELECT k.seat_id, k.ticket_id, k.price_bani, s.row_label, s.number, s.section, s.seat_type "
            "FROM seat_claims k JOIN event_seats s ON s.event_id = k.event_id AND s.seat_id = k.seat_id "
            "WHERE k.order_id = ? AND k.status <> 'released' ORDER BY k.seq", (order_id,)).fetchall()
        return [{"id": r["seat_id"], "row": r["row_label"], "number": r["number"], "section": r["section"],
                 "type": r["seat_type"], "price_bani": r["price_bani"], "ticket_id": r["ticket_id"]} for r in rows]

    @staticmethod
    def _seat_label(c, ticket_id: str) -> dict:
        """{} for general admission; for a seated ticket {"seat": "E7", "seat_info": {id, row, number, type}}.
        `seat` stays the plain id (older clients); the door app builds 'Row E, seat 7' from `seat_info`."""
        row = c.execute("SELECT k.seat_id, s.row_label, s.number, s.seat_type FROM seat_claims k LEFT JOIN event_seats s "
                        "ON s.event_id = k.event_id AND s.seat_id = k.seat_id WHERE k.ticket_id = ?",
                        (ticket_id,)).fetchone()
        if row is None:
            return {}
        info = {"id": row["seat_id"], "row": row["row_label"], "number": row["number"], "type": row["seat_type"]}
        return {"seat": row["seat_id"], "seat_info": info}

    @staticmethod
    def _seat_number(value, field: str, lo: float, hi: float) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not lo <= value <= hi:
            raise EngineError("bad_input", f"seat {field} is not valid")
        return float(value)

    def set_seat_layout(self, event_id, layout, vip_surcharge_bani=0, wheelchair_bani=None) -> dict:
        """Attach (or replace) the seat layout of a DRAFT event. `layout` is what
        `kronvenue.ext_seating.generate_layout` returns ({kind, seats: [{id, row, number, type, x, y, ...}], ...}).

        Prices in bani are fixed here, one per seat: standard = the event price, vip = event price + surcharge,
        wheelchair = `wheelchair_bani` or the event price. Event capacity becomes the number of seats."""
        if not isinstance(layout, dict) or not isinstance(layout.get("seats"), list) \
                or not 1 <= len(layout["seats"]) <= MAX_SEATS:
            raise EngineError("bad_input", f"a seat layout has 1 to {MAX_SEATS} seats")
        kind = _text(layout.get("kind"), "kind", 32)
        surcharge = _int(vip_surcharge_bani, "vip_surcharge_bani", 0, 100_000_000)
        if wheelchair_bani is not None:
            wheelchair_bani = _int(wheelchair_bani, "wheelchair_bani", 0, 100_000_000)
        seats, seen = [], set()
        for i, s in enumerate(layout["seats"]):
            if not isinstance(s, dict) or not isinstance(s.get("id"), str) or not _SEAT_ID_RE.match(s["id"]) \
                    or s.get("type") not in SEAT_TYPES or not isinstance(s.get("row"), str) \
                    or not re.match(r"^[A-Z]{1,2}$", s["row"]) or s["id"] in seen:
                raise EngineError("bad_input", "the seat layout is not valid")
            seen.add(s["id"])
            seats.append((s["id"], i, s["row"], _int(s.get("number"), "seat number", 1, 999),
                          _int(s.get("section", 1), "seat section", 1, 99), s["type"],
                          self._seat_number(s.get("x"), "x", -10_000, 10_000),
                          self._seat_number(s.get("y"), "y", -10_000, 10_000),
                          self._seat_number(s.get("rot", 0), "rotation", -360, 360)))
        meta = {k: layout[k] for k in ("params", "front", "bounds", "rows", "sections", "overrides", "front_label")
                if k in layout}  # overrides / front_label: hand edits of the hall designer, kept so it can reopen the room
        with self._tx() as c:
            ev = self._event_row(c, event_id)
            if ev["status"] != "draft":
                raise EngineError("not_active", "the seat layout can only be changed while the event is a draft")
            venue = self._venue_row(c, ev["venue_id"])
            if venue["capacity"] is not None and len(seats) > venue["capacity"]:
                raise EngineError("bad_input", "the seat layout has more seats than the venue capacity")
            std = ev["price_bani"]
            prices = {"standard": std, "vip": std + surcharge,
                      "wheelchair": std if wheelchair_bani is None else wheelchair_bani}
            for p in prices.values():
                _int(p, "price_bani", 0, 100_000_000)
            if c.execute("SELECT 1 FROM seat_claims WHERE event_id = ?", (ev["id"],)).fetchone() is not None:
                raise EngineError("not_active", "the seat layout can only be changed while the event is a draft")
            c.execute("DELETE FROM event_seats WHERE event_id = ?", (ev["id"],))
            c.execute("DELETE FROM seat_layouts WHERE event_id = ?", (ev["id"],))
            c.execute("INSERT INTO seat_layouts (event_id, kind, meta_json, seat_count, vip_surcharge_bani, created_at) "
                      "VALUES (?, ?, ?, ?, ?, ?)",
                      (ev["id"], kind, json.dumps(meta, separators=(",", ":")), len(seats), surcharge,
                       _iso(self._now())))
            for sid, seq, row, number, section, stype, x, y, rot in seats:
                c.execute("INSERT INTO event_seats (event_id, seat_id, seq, row_label, number, section, seat_type, "
                          "price_bani, x, y, rot) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                          (ev["id"], sid, seq, row, number, section, stype, prices[stype], x, y, rot))
            c.execute("UPDATE events SET capacity = ? WHERE id = ? AND status = 'draft'", (len(seats), ev["id"]))
            return self._event_dict(self._event_row(c, ev["id"]))

    def remove_seat_layout(self, event_id) -> dict:
        """Back to general admission (draft events only). The capacity stays as it is."""
        with self._tx() as c:
            ev = self._event_row(c, event_id)
            if ev["status"] != "draft" or c.execute("SELECT 1 FROM seat_claims WHERE event_id = ?",
                                                    (ev["id"],)).fetchone() is not None:
                raise EngineError("not_active", "the seat layout can only be changed while the event is a draft")
            c.execute("DELETE FROM event_seats WHERE event_id = ?", (ev["id"],))
            c.execute("DELETE FROM seat_layouts WHERE event_id = ?", (ev["id"],))
            return self._event_dict(ev)

    def _card_seat_pricing(self, c, event_id: str, seats: list[dict]) -> dict | None:
        """Price cards (ext_prices): the seats' prices as the checkout makes them (see PriceCore.seat_pricing; `seats` get
        their `price_bani` replaced). None, and nothing changed, without the hook or without a card."""
        if self.prices is None:
            return None
        return self.prices.seat_pricing(c, self._event_row(c, event_id), seats)

    def seat_layout(self, event_id, *, with_pricing: bool = True) -> dict | None:
        """Summary of an event's seat layout, or None for a general-admission event. `prices` is the lowest price per seat
        type; with a price card it is the card's default category plus the seat's surcharge (what a checkout without
        categories charges) and `pricing` says what every category costs per seat type."""
        c = self._conn()
        row = c.execute("SELECT * FROM seat_layouts WHERE event_id = ?", (str(event_id),)).fetchone()
        if row is None:
            return None
        prices = {r["seat_type"]: r["price_bani"] for r in c.execute(
            "SELECT seat_type, MIN(price_bani) AS price_bani FROM event_seats WHERE event_id = ? GROUP BY seat_type",
            (row["event_id"],))}
        out = {"event_id": row["event_id"], "kind": row["kind"], "seat_count": row["seat_count"],
               "vip_surcharge_bani": row["vip_surcharge_bani"], "prices": prices, "meta": json.loads(row["meta_json"])}
        if with_pricing:
            types = [{"type": t, "price_bani": p} for t, p in prices.items()]
            card = self._card_seat_pricing(c, row["event_id"], types)
            if card is not None:
                out["prices"] = {x["type"]: x["price_bani"] for x in types}
                out["pricing"] = card
        return out

    def seat_map(self, event_id) -> dict:
        """Every seat with its status: available, held (an unpaid order holds it) or sold. Never any buyer data.
        A hold whose time ran out shows as available even before the sweep releases it. With a price card every seat's
        `price_bani` is the card's price (default category + the seat's surcharge), never the layout's own number."""
        info = self.seat_layout(event_id, with_pricing=False)
        if info is None:
            raise EngineError("not_found", "seat layout not found")
        rows = self._conn().execute(
            "SELECT s.seat_id, s.row_label, s.number, s.section, s.seat_type, s.price_bani, s.x, s.y, s.rot, "
            "CASE WHEN k.status = 'sold' THEN 'sold' "
            "WHEN k.status = 'held' AND o.hold_expires_at > ? THEN 'held' ELSE 'available' END AS status "
            "FROM event_seats s "
            "LEFT JOIN seat_claims k ON k.event_id = s.event_id AND k.seat_id = s.seat_id AND k.status IN ('held', 'sold') "
            "LEFT JOIN orders o ON o.id = k.order_id WHERE s.event_id = ? ORDER BY s.seq",
            (_iso(self._now()), info["event_id"])).fetchall()
        seats = [{"id": r["seat_id"], "row": r["row_label"], "number": r["number"], "section": r["section"],
                  "type": r["seat_type"], "price_bani": r["price_bani"], "x": r["x"], "y": r["y"], "rot": r["rot"],
                  "status": r["status"]} for r in rows]
        counts = {"available": 0, "held": 0, "sold": 0}
        for s in seats:
            counts[s["status"]] += 1
        card = self._card_seat_pricing(self._conn(), info["event_id"], seats)
        if card is not None:
            info["prices"] = {t: v["price_bani"] for t, v in card["seat_types"].items()}
            info["pricing"] = card
        return {**info, "seats": seats, "counts": counts}

    def seat_quote(self, event_id, seat_ids) -> dict:
        """What these seats cost: per-seat prices, the buyer fee computed on their true sum, the total.
        Says nothing about availability. With a price card the prices are the checkout's own for a body without
        categories (the default category plus each seat's surcharge), not the layout's."""
        ids = self._clean_seat_ids(seat_ids)
        c = self._conn()
        ev = self._event_row(c, event_id)
        if self._seats_for_order(c, ev["id"], ids) is None:
            raise EngineError("bad_input", "seats are required for this event")  # unreachable: no layout, ids given
        rows = self._seat_rows(c, ev["id"], ids)
        plan = self.prices.plan(c, ev, len(rows), None, rows, None, self._now()) if self.prices is not None else None
        prices = plan.prices if plan is not None else [r["price_bani"] for r in rows]
        q = pricing.quote_subtotal(sum(prices))
        return {"qty": len(rows), "subtotal_bani": q.subtotal, "buyer_fee_bani": q.buyer_fee, "total_bani": q.total,
                "seats": [{"id": r["seat_id"], "row": r["row_label"], "number": r["number"], "type": r["seat_type"],
                           "price_bani": p} for r, p in zip(rows, prices)]}

    # ------------------------------------------------------------------ voiding an order (added for the POS)
    def void_order(self, venue_id, order_id) -> dict:
        """Undo an order that belongs to this venue (a point-of-sale refund, or a sale that failed half way).
        A paid order becomes 'refunded': its tickets are voided (the scanner answers 'void') and the places of the
        tickets nobody has used go back on sale. An unpaid order is released like `cancel_order`. Repeating the call
        on a finished order changes nothing. An order of another venue is 'not found'. No money moves here."""
        with self._tx() as c:
            order = c.execute("SELECT o.*, e.venue_id AS ev_venue FROM orders o JOIN events e ON e.id = o.event_id "
                              "WHERE o.id = ?", (str(order_id),)).fetchone()
            if order is None or order["ev_venue"] != str(venue_id):
                raise EngineError("not_found", "order not found")
            status, returned = order["status"], 0
            if status == "pending":
                c.execute("UPDATE orders SET status = 'expired' WHERE id = ? AND status = 'pending'", (order["id"],))
                c.execute("UPDATE events SET sold = sold - ? WHERE id = ?", (order["qty"], order["event_id"]))
                status, returned = "expired", order["qty"]
                if self.lines is not None:
                    self.lines.release(c, order["id"])
                if self.prices is not None:
                    self.prices.on_release(c, order["id"], _iso(self._now()))
            elif status == "paid":
                returned = c.execute("SELECT COUNT(*) FROM tickets WHERE order_id = ? AND void = 0 AND used_at IS NULL",
                                     (order["id"],)).fetchone()[0]
                c.execute("UPDATE tickets SET void = 1 WHERE order_id = ?", (order["id"],))
                c.execute("UPDATE orders SET status = 'refunded' WHERE id = ? AND status = 'paid'", (order["id"],))
                c.execute("UPDATE events SET sold = sold - ? WHERE id = ?", (returned, order["event_id"]))
                status = "refunded"
                if self.lines is not None:  # bundles: unused vouchers void, unredeemed merch back on the shelf
                    self.lines.on_void(c, order["id"])
                if self.prices is not None:  # price cards: a member's points for this order are taken back
                    self.prices.on_void(c, order["id"], _iso(self._now()))
            elif status not in ("expired", "refunded"):
                raise EngineError("bad_input", "order cannot be voided")  # refund_due: money is owed, not stock
            c.execute("UPDATE seat_claims SET status = 'released' WHERE order_id = ? AND status IN ('held', 'sold')",
                      (order["id"],))
            return {"order_id": order["id"], "status": status, "seats_returned": returned}

    # ------------------------------------------------------------------ online refunds and event cancellation (ext_refunds)
    def order_ref(self, order_id) -> str:
        """A stable, opaque reference for an order in the venue's lists. Unlike the order id it opens nothing."""
        return hmac.new(self._master, f"order-ref/{order_id}".encode(), hashlib.sha256).hexdigest()[:20]

    def online_orders(self, venue_id, event_id) -> list[dict]:
        """PERSONAL DATA, for the venue that owns the event only (another venue's event is 'not found'): the orders
        bought online that were paid, are owed a refund or were refunded, oldest first. Door (POS) sales are left out:
        their money never went through the payment provider. Each row has `order_id` for the SERVER only (it opens the
        tickets; never send it to a browser) and `ref` (order_ref) for the venue's screens."""
        c = self._conn()
        ev = self._event_row(c, event_id)
        if ev["venue_id"] != str(venue_id):
            raise EngineError("not_found", "event not found")
        rows = c.execute("SELECT * FROM orders WHERE event_id = ? AND status IN ('paid', 'refund_due', 'refunded') "
                         "AND (psp_ref IS NULL OR psp_ref NOT LIKE 'pos-%') ORDER BY created_at, id", (ev["id"],)).fetchall()
        return [{"order_id": r["id"], "ref": self.order_ref(r["id"]), "name": r["buyer_name"], "email": r["buyer_email"],
                 "qty": r["qty"], "subtotal_bani": r["subtotal_bani"], "buyer_fee_bani": r["buyer_fee_bani"],
                 "total_bani": r["total_bani"], "status": r["status"], "psp_ref": r["psp_ref"],
                 "created_at": r["created_at"], "paid_at": r["paid_at"]} for r in rows]

    def order_for_psp_ref(self, psp_ref) -> dict | None:
        """{order_id, venue_id, status} of the order a provider payment belongs to, or None."""
        if not psp_ref:
            return None
        r = self._conn().execute("SELECT o.id, o.status, e.venue_id FROM orders o JOIN events e ON e.id = o.event_id "
                                 "WHERE o.psp_ref = ?", (str(psp_ref),)).fetchone()
        return {"order_id": r["id"], "venue_id": r["venue_id"], "status": r["status"]} if r else None

    def refund_order(self, venue_id, order_id) -> dict:
        """Record that the buyer got the whole order back. The caller has the payment provider refund the money FIRST.
        A paid order ends like `void_order` (tickets void, unused places back on sale, vouchers void, member points
        taken back). A refund-due order (paid after its places were gone, so it has no tickets) just becomes
        'refunded'. Repeating the call on a refunded order changes nothing; any other order is 'not_active'."""
        with self._tx() as c:
            order = c.execute("SELECT o.*, e.venue_id AS ev_venue FROM orders o JOIN events e ON e.id = o.event_id "
                              "WHERE o.id = ?", (str(order_id),)).fetchone()
            if order is None or order["ev_venue"] != str(venue_id):
                raise EngineError("not_found", "order not found")
            if order["status"] == "refund_due":
                c.execute("UPDATE orders SET status = 'refunded' WHERE id = ? AND status = 'refund_due'", (order["id"],))
                return {"order_id": order["id"], "status": "refunded", "seats_returned": 0}
            if order["status"] not in ("paid", "refunded"):
                raise EngineError("not_active", "only a paid order can be refunded")
        return self.void_order(venue_id, order_id)

    def cancel_event(self, venue_id, event_id) -> dict:
        """The venue calls a published event off: sales stop at once (status 'cancelled'; the event leaves the public
        lists and its page says it was cancelled) and unpaid holds are released, so a payment that still arrives for
        one becomes refund-due. The paid orders are refunded by the caller, one by one (`refund_order`). Repeating
        the call on a cancelled event changes nothing; a draft was never on sale and cannot be cancelled."""
        with self._tx() as c:
            ev = self._event_row(c, event_id)
            if ev["venue_id"] != str(venue_id):
                raise EngineError("not_found", "event not found")
            if ev["status"] == "draft":
                raise EngineError("not_active", "only a published event can be cancelled")
            c.execute("UPDATE events SET status = 'cancelled' WHERE id = ? AND status = 'published'", (ev["id"],))
            pending = [r["id"] for r in c.execute("SELECT id FROM orders WHERE event_id = ? AND status = 'pending'",
                                                  (ev["id"],))]
        for oid in pending:
            self.cancel_order(oid)
        return self._event_dict(self._event_row(self._conn(), event_id))

    def pending_order_ids(self, venue_id, event_id) -> list[str]:
        """The unpaid orders of this venue's event (another venue's event is 'not found'): their payment pages may still
        be open at the provider."""
        c = self._conn()
        ev = self._event_row(c, event_id)
        if ev["venue_id"] != str(venue_id):
            raise EngineError("not_found", "event not found")
        return [r["id"] for r in c.execute("SELECT id FROM orders WHERE event_id = ? AND status = 'pending'", (ev["id"],))]

    def admit_order(self, order_id) -> int:
        """A door sale whose buyer walks in now: every valid, unused ticket of the PAID order is marked used, as if
        scanned (the scanner then answers 'already used', so the QR cannot be handed to someone else). Returns how
        many tickets were marked; repeating changes nothing."""
        with self._tx() as c:
            return c.execute("UPDATE tickets SET used_at = ? WHERE order_id = ? AND void = 0 AND used_at IS NULL AND "
                             "EXISTS (SELECT 1 FROM orders WHERE id = ? AND status = 'paid')",
                             (_iso(self._now()), str(order_id), str(order_id))).rowcount
