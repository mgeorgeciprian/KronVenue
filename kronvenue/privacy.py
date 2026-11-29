"""Personal data: how long it is kept (the privacy policy's art. 4) and a person's requests (access, erasure: art. 6).

No HTTP here: scripts/retention.py runs `retention_run` every day (kronvenue-retention.timer), scripts/privacy.py is the
operator's tool for a request that came by e-mail. Standard library only.

RETENTION (periods from the environment, defaults = the draft policy; the lawyer and the accountant confirm them):
  KRONVENUE_KEEP_BUYER_MONTHS      12  name, e-mail and phone of an order, counted from the event's start; the order
                                       itself (amounts, tickets) stays for the accounts, without them
  KRONVENUE_KEEP_UNPAID_DAYS       30  the same for an order never paid (an abandoned checkout), from its creation
  KRONVENUE_KEEP_SCANS_MONTHS      12  ticket scans, from the event's start
  KRONVENUE_KEEP_CONSENT_YEARS      3  a WITHDRAWN marketing consent (the proof it was given), from the withdrawal
  KRONVENUE_KEEP_UNCONFIRMED_DAYS  30  an e-mail consent never confirmed (double opt-in), from the tick: its link has
                                       expired by then (ext_consent.CONFIRM_DAYS), it can never become a consent
  KRONVENUE_KEEP_MEMBER_CODES_DAYS 30  member one-time codes (hashes only), from their creation
Nothing is changed unless KRONVENUE_RETENTION=on: without it the daily run only reports what it would do, so the
periods can be agreed first. An order whose money is still open is never touched (refund due, a refund the bank
refused and the venue has not settled, a second payment not closed): the buyer must stay reachable.

ANONYMISED means: buyer_email becomes ERASED_EMAIL (an undeliverable address: nothing is ever sent to it), buyer_name
and buyer_phone become NULL. The order, its amounts, tickets, prices and age confirmation stay, with nothing that names
the buyer. Door-sale orders have no personal data (a synthetic address) and are left alone.

A PERSON'S REQUEST (`find`, `erase`): everything held for one e-mail address, across venues. Erasure anonymises the
orders of events that are over (`include_upcoming` also those still to come: the tickets stay valid by their link, but
no e-mail reaches the buyer any more), deletes the marketing consents given with that address or with a phone of those
orders, anonymises the person's member cards at every venue (the points history stays, anonymous), deletes the person's
e-mails still in the outbox, and lists the venues concerned: for attendee lists, marketing and members the VENUE is the
controller and must be told (GDPR art. 19). A venue account (owner e-mail) is never erased here: it ends with its
contract. Each request handled is recorded in privacy_requests with the operator's reference and the counts, never the
address itself. Stripe keeps its own copy of a payment as an independent controller.
"""
from __future__ import annotations

import calendar
import json
import os
import sqlite3
import uuid
from dataclasses import dataclass, fields
from datetime import datetime, timedelta, timezone
from email.parser import BytesHeaderParser
from email.utils import getaddresses
from pathlib import Path

ERASED_EMAIL = "erased@erased.kronvenue.invalid"
ERASED_CARD_PREFIX = "ERASED-"
OVER_AFTER = timedelta(days=1)          # an event counts as over one day after its start (events have no stored end)
BATCH = 500
MAX_ORDERS_PER_RUN = 50_000

SCHEMA = """
-- One row per person's request handled with scripts/privacy.py: when, which, the operator's reference (the ticket or
-- e-mail subject of the request) and the counts. Never the person's address.
CREATE TABLE IF NOT EXISTS privacy_requests (
  id           TEXT PRIMARY KEY,
  kind         TEXT NOT NULL CHECK (kind IN ('export', 'erase')),
  ref          TEXT NOT NULL DEFAULT '',
  done_at      TEXT NOT NULL,
  summary_json TEXT NOT NULL
);
"""


class PrivacyError(ValueError):
    """A refused request or a bad setting; the message is shown to the operator as it is."""


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def months_before(dt: datetime, n: int) -> datetime:
    """The same moment n calendar months earlier (31 March - 1 month = 28 or 29 February)."""
    y, m = divmod(dt.month - 1 - n, 12)
    year, month = dt.year + y, m + 1
    return dt.replace(year=year, month=month, day=min(dt.day, calendar.monthrange(year, month)[1]))


def has_table(c, name: str) -> bool:
    return c.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


# =============================================================================== settings
@dataclass(frozen=True)
class Periods:
    buyer_months: int = 12
    unpaid_days: int = 30
    scans_months: int = 12
    consent_years: int = 3
    unconfirmed_days: int = 30
    member_codes_days: int = 30

    ENV = {"buyer_months": ("KRONVENUE_KEEP_BUYER_MONTHS", 1, 240),
           "unpaid_days": ("KRONVENUE_KEEP_UNPAID_DAYS", 1, 3650),
           "scans_months": ("KRONVENUE_KEEP_SCANS_MONTHS", 1, 240),
           "consent_years": ("KRONVENUE_KEEP_CONSENT_YEARS", 1, 20),
           "unconfirmed_days": ("KRONVENUE_KEEP_UNCONFIRMED_DAYS", 30, 3650),     # never before the link expires
           "member_codes_days": ("KRONVENUE_KEEP_MEMBER_CODES_DAYS", 1, 3650)}

    @classmethod
    def from_env(cls, env=None) -> "Periods":
        env = os.environ if env is None else env
        vals = {}
        for f in fields(cls):
            name, lo, hi = cls.ENV[f.name]
            raw = (env.get(name) or "").strip()
            if not raw:
                continue
            if not raw.isdigit() or not lo <= int(raw) <= hi:
                raise PrivacyError(f"{name} must be a whole number between {lo} and {hi}")
            vals[f.name] = int(raw)
        return cls(**vals)


def applying(env=None) -> bool:
    """True only when the operator switched the deletions on (KRONVENUE_RETENTION=on)."""
    env = os.environ if env is None else env
    return (env.get("KRONVENUE_RETENTION") or "").strip().lower() in ("on", "1", "yes", "true")


# =============================================================================== orders
_MONEY_OPEN = ("o.status = 'refund_due'",
               "EXISTS (SELECT 1 FROM refund_failures f WHERE f.order_id = o.id AND f.resolved_at IS NULL)",
               "EXISTS (SELECT 1 FROM payment_exceptions x WHERE x.order_id = o.id AND x.status = 'open')")
_HAS_PERSON = "NOT (o.buyer_email LIKE '%.invalid' AND o.buyer_name IS NULL AND o.buyer_phone IS NULL)"


def _money_open_sql(c) -> str:
    parts = [_MONEY_OPEN[0]]
    if has_table(c, "refund_failures"):
        parts.append(_MONEY_OPEN[1])
    if has_table(c, "payment_exceptions"):
        parts.append(_MONEY_OPEN[2])
    return "(" + " OR ".join(parts) + ")"


def anonymise_orders(c, order_ids) -> int:
    """Anonymise these orders (see the module notes). A synthetic door-sale address is kept as it is."""
    n = 0
    ids = list(order_ids)
    for i in range(0, len(ids), BATCH):
        chunk = ids[i:i + BATCH]
        marks = ",".join("?" * len(chunk))
        n += c.execute(f"UPDATE orders SET buyer_email = CASE WHEN buyer_email LIKE '%.invalid' THEN buyer_email ELSE ? END, "
                       f"buyer_name = NULL, buyer_phone = NULL WHERE id IN ({marks})", (ERASED_EMAIL, *chunk)).rowcount
    return n


def _expired_orders(c, now: datetime, p: Periods) -> list[str]:
    """Orders still naming their buyer whose time is up: the event started more than buyer_months ago, or the order was
    never paid and was made more than unpaid_days ago. Never one whose money is still open."""
    buyer_cut = _iso(months_before(now, p.buyer_months))
    unpaid_cut = _iso(now - timedelta(days=p.unpaid_days))
    return [r[0] for r in c.execute(
        f"SELECT o.id FROM orders o JOIN events e ON e.id = o.event_id WHERE {_HAS_PERSON} AND NOT {_money_open_sql(c)} "
        "AND (e.starts_at < ? OR (o.status = 'expired' AND o.created_at < ?)) ORDER BY o.created_at LIMIT ?",
        (buyer_cut, unpaid_cut, MAX_ORDERS_PER_RUN))]


# =============================================================================== the daily run
def retention_run(c, now: datetime, periods: Periods, apply: bool) -> dict:
    """What the periods say must go now: counted, and removed only when `apply`. Each part in its own transaction."""
    out = {"applied": bool(apply)}
    ids = _expired_orders(c, now, periods)
    out["orders_anonymised"] = len(ids)
    if apply and ids:
        with _tx(c):
            out["orders_anonymised"] = anonymise_orders(c, ids)

    scans_cut = _iso(months_before(now, periods.scans_months))
    where = "event_id IN (SELECT id FROM events WHERE starts_at < ?)"
    out["scans_deleted"] = _count_or_delete(c, "scan_logs", where, (scans_cut,), apply)

    if has_table(c, "marketing_consents"):
        where = ("(withdrawn_at IS NOT NULL AND withdrawn_at < ?) OR (withdrawn_at IS NULL AND double_opt_in = 1 "
                 "AND confirmed_at IS NULL AND given_at < ?)")
        args = (_iso(months_before(now, 12 * periods.consent_years)), _iso(now - timedelta(days=periods.unconfirmed_days)))
        out["consents_deleted"] = _count_or_delete(c, "marketing_consents", where, args, apply)
    else:
        out["consents_deleted"] = 0

    if has_table(c, "member_challenges"):
        out["member_codes_deleted"] = _count_or_delete(c, "member_challenges", "created_at < ?",
                                                       (_iso(now - timedelta(days=periods.member_codes_days)),), apply)
    else:
        out["member_codes_deleted"] = 0
    return out


def _count_or_delete(c, table: str, where: str, args: tuple, apply: bool) -> int:
    if not apply:
        return c.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", args).fetchone()[0]
    with _tx(c):
        return c.execute(f"DELETE FROM {table} WHERE {where}", args).rowcount


class _tx:
    def __init__(self, c):
        self.c = c

    def __enter__(self):
        self.c.execute("BEGIN IMMEDIATE")
        return self.c

    def __exit__(self, kind, value, tb):
        self.c.execute("ROLLBACK" if kind else "COMMIT")
        return False


# =============================================================================== a person's request
def clean_email(value) -> str:
    from . import validation
    try:
        return validation.email(value, field="email").lower()
    except validation.ValidationError:
        raise PrivacyError("give the person's e-mail address exactly as they wrote it") from None


def _orders_of(c, email: str) -> list:
    return c.execute("SELECT o.*, e.title AS event_title, e.starts_at AS event_starts_at, e.venue_id AS venue_id, "
                     "v.name AS venue_name FROM orders o JOIN events e ON e.id = o.event_id JOIN venues v ON v.id = e.venue_id "
                     "WHERE lower(o.buyer_email) = ? ORDER BY o.created_at", (email,)).fetchall()


def _phones(orders) -> list[str]:
    return sorted({o["buyer_phone"] for o in orders if o["buyer_phone"]})


def _consents_of(c, email: str, phones: list[str]) -> list:
    if not has_table(c, "marketing_consents"):
        return []
    contacts = [email, *phones]
    marks = ",".join("?" * len(contacts))
    return c.execute(f"SELECT m.*, v.name AS venue_name FROM marketing_consents m JOIN venues v ON v.id = m.venue_id "
                     f"WHERE m.contact IN ({marks}) ORDER BY m.given_at", contacts).fetchall()


def _members_of(c, email: str) -> list:
    if not has_table(c, "members"):
        return []
    return c.execute("SELECT m.*, v.name AS venue_name FROM members m JOIN venues v ON v.id = m.venue_id "
                     "WHERE lower(m.email) = ? ORDER BY m.created_at", (email,)).fetchall()


def _rows(c, sql: str, args: tuple, table: str) -> list[dict]:
    return [dict(r) for r in c.execute(sql, args)] if has_table(c, table) else []


def find(c, email: str) -> dict:
    """Everything held for this address (the person's copy for an access or portability request), as plain JSON."""
    email = clean_email(email)
    orders = _orders_of(c, email)
    out_orders = []
    for o in orders:
        tickets = [dict(r) for r in c.execute("SELECT id AS ticket_id, used_at, void FROM tickets WHERE order_id = ? "
                                              "ORDER BY rowid", (o["id"],))]
        scans = [dict(r) for r in c.execute("SELECT s.scanned_at, s.result FROM scan_logs s JOIN tickets t ON t.id = s.ticket_id "
                                            "WHERE t.order_id = ? ORDER BY s.scanned_at", (o["id"],))]
        out_orders.append({
            "order_id": o["id"], "venue": o["venue_name"], "event": o["event_title"], "event_starts_at": o["event_starts_at"],
            "status": o["status"], "qty": o["qty"], "subtotal_bani": o["subtotal_bani"], "buyer_fee_bani": o["buyer_fee_bani"],
            "total_bani": o["total_bani"], "created_at": o["created_at"], "paid_at": o["paid_at"],
            "name": o["buyer_name"], "email": o["buyer_email"], "phone": o["buyer_phone"], "tickets": tickets, "scans": scans,
            "ticket_categories": _rows(c, "SELECT category, label_ro, unit_price_bani, member_tier FROM order_ticket_prices "
                                          "WHERE order_id = ? ORDER BY seq", (o["id"],), "order_ticket_prices"),
            "age_confirmation": next(iter(_rows(c, "SELECT age, reason, wording, lang, confirmed_at FROM age_confirmations "
                                                   "WHERE order_id = ?", (o["id"],), "age_confirmations")), None)})
    consents = [{"venue": r["venue_name"], "channel": r["channel"], "contact": r["contact"], "source": r["source"],
                 "text_version": r["text_version"], "wording": r["wording"], "lang": r["lang"], "given_at": r["given_at"],
                 "first_given_at": r["first_given_at"], "confirmed_at": r["confirmed_at"], "withdrawn_at": r["withdrawn_at"],
                 "withdraw_source": r["withdraw_source"], "ip_hash": r["ip_hash"], "user_agent_hash": r["user_agent_hash"]}
                for r in _consents_of(c, email, _phones(orders))]
    members = []
    for m in _members_of(c, email):
        members.append({"venue": m["venue_name"], "card_number": m["card_number"], "name": m["name"], "email": m["email"],
                        "tier": m["tier"], "points": m["points"], "active": bool(m["active"]), "created_at": m["created_at"],
                        "points_history": _rows(c, "SELECT kind, points, spend_bani, order_id, at FROM member_points "
                                                   "WHERE member_id = ? ORDER BY at", (m["id"],), "member_points")})
    venues = [{"venue": r["name"], "created_at": r["created_at"]}
              for r in c.execute("SELECT name, created_at FROM venues WHERE lower(owner_email) = ?", (email,))]
    return {"email": email, "orders": out_orders, "marketing_consents": consents, "memberships": members,
            "venue_accounts": venues,
            "note": "Card details never reach KronVenue: Stripe keeps its own record of each payment as an independent "
                    "controller. E-mails sent are kept 30 days, backups 14 days."}


def erase(c, email: str, now: datetime, *, include_upcoming: bool = False, dry_run: bool = False, outbox=None) -> dict:
    """Erase what can be erased for this address (see the module notes). Returns the report; with `dry_run` nothing changes."""
    email = clean_email(email)
    orders = _orders_of(c, email)
    open_ids = {r[0] for r in c.execute(
        f"SELECT o.id FROM orders o WHERE lower(o.buyer_email) = ? AND {_money_open_sql(c)}", (email,))}
    over_before = _iso(now - OVER_AFTER)
    erase_ids, upcoming, money = [], [], []
    for o in orders:
        brief = {"venue": o["venue_name"], "event": o["event_title"], "event_starts_at": o["event_starts_at"],
                 "status": o["status"]}
        if o["id"] in open_ids:
            money.append(brief)
        elif o["event_starts_at"] >= over_before and o["status"] in ("paid", "pending") and not include_upcoming:
            upcoming.append(brief)
        else:
            erase_ids.append(o["id"])
    phones = _phones(o for o in orders if o["id"] in erase_ids)
    consents = _consents_of(c, email, phones)
    members = _members_of(c, email)
    venues = sorted({o["venue_name"] or o["venue_id"] for o in orders if o["id"] in erase_ids}
                    | {r["venue_name"] or r["venue_id"] for r in consents}
                    | {m["venue_name"] or m["venue_id"] for m in members})
    owner = c.execute("SELECT COUNT(*) FROM venues WHERE lower(owner_email) = ?", (email,)).fetchone()[0]
    files = _outbox_files(outbox, email) if outbox else []
    report = {"dry_run": bool(dry_run), "orders_anonymised": len(erase_ids), "orders_kept_upcoming": upcoming,
              "orders_kept_money_open": money, "consents_deleted": len(consents), "member_cards_anonymised": len(members),
              "outbox_files_deleted": len(files), "venues_to_inform": venues, "owns_venue_accounts": owner}
    if dry_run:
        return report
    with _tx(c):
        anonymise_orders(c, erase_ids)
        if consents:
            marks = ",".join("?" * len(consents))
            c.execute(f"DELETE FROM marketing_consents WHERE id IN ({marks})", [r["id"] for r in consents])
        now_s = _iso(now)
        for m in members:
            c.execute("UPDATE members SET email = ?, name = '', card_number = ?, active = 0, updated_at = ? WHERE id = ?",
                      (ERASED_EMAIL, ERASED_CARD_PREFIX + m["id"][:8].upper(), now_s, m["id"]))
            if has_table(c, "member_challenges"):
                c.execute("DELETE FROM member_challenges WHERE member_id = ?", (m["id"],))
    for p in files:
        try:
            p.unlink()
        except OSError:
            report["outbox_files_deleted"] -= 1
    return report


def record(c, kind: str, ref: str, now: datetime, summary: dict) -> str:
    """Keep the trace of a request handled: kind, reference, time and the counts (never the address)."""
    ensure_schema(c)
    rid = str(uuid.uuid4())
    keep = {k: (len(v) if isinstance(v, list) and k != "venues_to_inform" else v) for k, v in summary.items()
            if k not in ("email",)}
    with _tx(c):
        c.execute("INSERT INTO privacy_requests (id, kind, ref, done_at, summary_json) VALUES (?,?,?,?,?)",
                  (rid, kind, (ref or "")[:200], _iso(now), json.dumps(keep, ensure_ascii=False, sort_keys=True)))
    return rid


def export_summary(data: dict) -> dict:
    """The counts of an export, for privacy_requests."""
    return {"orders": len(data["orders"]), "marketing_consents": len(data["marketing_consents"]),
            "memberships": len(data["memberships"]), "venue_accounts": len(data["venue_accounts"])}


def _outbox_files(outbox, email: str) -> list[Path]:
    """The e-mails addressed to this person still in the outbox (waiting, sending, sent or failed)."""
    root = Path(outbox)
    if not root.is_dir():
        return []
    parser, out = BytesHeaderParser(), []
    for p in sorted(root.rglob("*.eml")):
        try:
            with open(p, "rb") as f:
                head = parser.parse(f)
        except OSError:
            continue
        to = [a.lower() for _, a in getaddresses(head.get_all("To", []) + head.get_all("Cc", []))]
        if email in to:
            out.append(p)
    return out
