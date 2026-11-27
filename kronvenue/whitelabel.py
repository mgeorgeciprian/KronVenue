"""White-label Brand plan: the per-venue plan and its dates, the logo row, the curated palettes of the site settings and
the operator actions used by scripts/admin.py. No HTTP here: ext_sites.py serves the pages and the API.

Plan rules
  site_plan    'basic' (the default, also for a venue without a row) or 'brand'
  brand_until  the LAST day the Brand plan is active, inclusive, as a Romanian calendar date (YYYY-MM-DD)
  active       site_plan = 'brand' and today (Europe/Bucharest) <= brand_until
While the plan is active the venue's colours, logo, verified custom domain and the "hide the KronVenue mention" switch
are applied. When it lapses nothing is deleted: the saved values simply stop being used and come back on renewal.

Activation is an operator action only: `grant` and `revoke` below, called by scripts/admin.py, which works on the
database file, and by the platform admin API (kronvenue/ext_admin.py, a superuser token with the plans:write scope,
docs/ADMIN-API.md). No venue route writes `venue_plans` (tests/test_whitelabel.py sends every route of the app to prove it).
Billing is not built; the price shown in the UI is `pricing.BRAND_PLAN_MONTHLY_BANI`.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import db, pages, pricing, whitelabel_text  # noqa: F401  (whitelabel_text registers the wl.* texts)

PLANS = ("basic", "brand")
MAX_MONTHS = 36
NOTE_MAX = 200

SCHEMA = """
CREATE TABLE IF NOT EXISTS venue_plans (
  venue_id    TEXT PRIMARY KEY REFERENCES venues(id),
  site_plan   TEXT NOT NULL DEFAULT 'basic' CHECK (site_plan IN ('basic', 'brand')),
  brand_until TEXT CHECK (brand_until IS NULL OR (length(brand_until) = 10
                          AND brand_until GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]')),
  note        TEXT,
  updated_at  TEXT NOT NULL,
  CHECK (site_plan = 'basic' OR brand_until IS NOT NULL)
);
CREATE TABLE IF NOT EXISTS venue_logos (
  venue_id   TEXT PRIMARY KEY REFERENCES venues(id),
  id         TEXT NOT NULL UNIQUE CHECK (length(id) = 32),
  mime       TEXT NOT NULL CHECK (mime IN ('image/jpeg', 'image/png', 'image/webp')),
  width      INTEGER NOT NULL CHECK (width > 0),
  height     INTEGER NOT NULL CHECK (height > 0),
  bytes      INTEGER NOT NULL CHECK (bytes > 0),
  created_at TEXT NOT NULL
);
"""

# Curated palettes offered in the site settings: (id, header/ticket colour, accent). Text colours are derived and
# checked for contrast by ext_sites, so any pair is safe; these are the ones that look good and fit the KronVenue system
# (high contrast, no purple, no neon on neon). The first one is the KronVenue look itself.
PALETTES = (
    ("kronvenue", "#1e252b", "#00f5ad"),
    ("jazz", "#14213d", "#fca311"),
    ("theatre", "#4a0e1c", "#f2c14e"),
    ("pub", "#1b3a2b", "#e9c46a"),
    ("comedy", "#1f2a36", "#ff6b6b"),
    ("cinema", "#0b3c5d", "#ffd166"),
    ("cafe", "#3b2a20", "#f4a259"),
    ("paper", "#f5f1e8", "#b5432a"),
    ("graphite", "#263238", "#4fc3f7"),
    ("chalk", "#ffffff", "#2a9d8f"),
)


def ensure_schema(db_path: str) -> None:
    """Create the two tables if they are missing (idempotent)."""
    conn = db.connect(db_path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


# --------------------------------------------------------------------------- dates

def today(ts: float) -> date:
    """The Romanian calendar date at the Unix time `ts` (the plan's days are Romanian days)."""
    return pages.ro_local(datetime.fromtimestamp(ts, tz=timezone.utc)).date()


def add_months(d: date, n: int) -> date:
    """`d` plus `n` calendar months; the day is clamped to the month's length (31 January + 1 month = 28/29 February)."""
    y, m = divmod(d.month - 1 + n, 12)
    year, month = d.year + y, m + 1
    nxt = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return date(year, month, min(d.day, (nxt - timedelta(days=1)).day))


def parse_day(value) -> date | None:
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


# --------------------------------------------------------------------------- reading the plan

@dataclass(frozen=True)
class PlanState:
    plan: str               # 'basic' or 'brand', as stored ('basic' when there is no row or it is damaged)
    until: date | None      # last active day (inclusive)
    active: bool

    @property
    def expired(self) -> bool:
        return self.plan == "brand" and not self.active

    def as_json(self) -> dict:
        return {"plan": self.plan, "active": self.active, "expired": self.expired,
                "brand_until": self.until.isoformat() if self.until else None}


BASIC = PlanState("basic", None, False)


def read_plan(conn: sqlite3.Connection, venue_id: str, on: date) -> PlanState:
    """The plan of a venue on the day `on`. A missing or damaged row is the Basic plan (never an error)."""
    row = conn.execute("SELECT site_plan, brand_until FROM venue_plans WHERE venue_id = ?", (str(venue_id),)).fetchone()
    if row is None or row["site_plan"] not in PLANS:
        return BASIC
    until = parse_day(row["brand_until"])
    if row["site_plan"] == "basic":
        return PlanState("basic", None, False)
    return PlanState("brand", until, until is not None and on <= until)


# --------------------------------------------------------------------------- operator actions (scripts/admin.py only)

class AdminError(Exception):
    """A refused operator action; the message is shown to the operator as it is."""


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def _open_existing(db_path: str | Path, *, write: bool) -> sqlite3.Connection:
    """The database must already exist and be a KronVenue database: an operator typo never creates an empty file.
    Read-only use (`write=False`) creates nothing, not even the plan tables."""
    path = Path(db_path)
    if not path.is_file():
        raise AdminError(f"database not found: {path}")
    conn = db.connect(str(path))
    try:
        if not _has_table(conn, "venues"):
            raise AdminError(f"not a KronVenue database (no venues table): {path}")
        if write:
            conn.executescript(SCHEMA)
    except BaseException:
        conn.close()
        raise
    return conn


def _plan_or_basic(conn: sqlite3.Connection, venue_id: str, on: date) -> PlanState:
    return read_plan(conn, venue_id, on) if _has_table(conn, "venue_plans") else BASIC


def find_venue(conn: sqlite3.Connection, ref: str) -> dict:
    """A venue by its id or by its owner email (case-insensitive)."""
    ref = (ref or "").strip()
    if not ref or len(ref) > 254:
        raise AdminError("give a venue id or the owner's email")
    row = conn.execute("SELECT id, owner_email, name, city FROM venues WHERE id = ?", (ref,)).fetchone()
    if row is None:
        row = conn.execute("SELECT id, owner_email, name, city FROM venues WHERE lower(owner_email) = lower(?)",
                           (ref,)).fetchone()
    if row is None:
        raise AdminError(f"no venue with the id or owner email {ref!r}")
    return dict(row)


def list_venues(db_path: str | Path, on: date) -> list[dict]:
    """Every venue with its plan on the day `on`, its site address and whether it has a logo."""
    conn = _open_existing(db_path, write=False)
    try:
        slug = "(SELECT s.slug FROM venue_sites s WHERE s.venue_id = v.id)" if _has_table(conn, "venue_sites") else "NULL"
        logo = "(SELECT 1 FROM venue_logos l WHERE l.venue_id = v.id)" if _has_table(conn, "venue_logos") else "NULL"
        rows = conn.execute(
            f"SELECT v.id, v.owner_email, v.name, v.city, v.onboarding, {slug} AS slug, {logo} AS has_logo "
            "FROM venues v ORDER BY v.created_at, v.id").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["has_logo"] = bool(d["has_logo"])
            d.update(_plan_or_basic(conn, r["id"], on).as_json())
            out.append(d)
        return out
    finally:
        conn.close()


def current(db_path: str | Path, venue_ref: str, *, on: date) -> tuple[dict, PlanState]:
    """Read only: a venue and its plan on the day `on` (what a grant or revoke would start from). Writes nothing."""
    conn = _open_existing(db_path, write=False)
    try:
        venue = find_venue(conn, venue_ref)
        return venue, _plan_or_basic(conn, venue["id"], on)
    finally:
        conn.close()


def check_months(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_MONTHS:
        raise AdminError(f"months must be a whole number from 1 to {MAX_MONTHS}")
    return value


def _note(value) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).split())[:NOTE_MAX]
    return text or None


def plan_after_grant(current: PlanState, months: int, on: date) -> date:
    """The new last day: an active plan is extended from its end, any other plan starts today."""
    start = current.until + timedelta(days=1) if current.active and current.until else on
    return add_months(start, check_months(months)) - timedelta(days=1)


def grant(db_path: str | Path, venue_ref: str, months: int | None, *, on: date,
          note: str | None = None, until: date | None = None, inside=None) -> tuple[dict, PlanState, PlanState]:
    """Give a venue the Brand plan for `months` months (extends an active plan). Returns (venue, before, after).
    `until` (instead of months) sets the last active day itself. `inside(conn, venue, before, after)` runs in the same
    transaction before COMMIT (the admin API and the CLI write the audit row and the webhook outbox there; raising in it
    rolls everything back)."""
    if until is None:
        months = check_months(months)
    elif months is not None or not isinstance(until, date):
        raise AdminError("give either months or a last day, not both")
    conn = _open_existing(db_path, write=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            venue = find_venue(conn, venue_ref)
            before = read_plan(conn, venue["id"], on)
            until = plan_after_grant(before, months, on) if until is None else until
            stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            conn.execute(
                "INSERT INTO venue_plans (venue_id, site_plan, brand_until, note, updated_at) VALUES (?, 'brand', ?, ?, ?) "
                "ON CONFLICT(venue_id) DO UPDATE SET site_plan = 'brand', brand_until = excluded.brand_until, "
                "note = excluded.note, updated_at = excluded.updated_at",
                (venue["id"], until.isoformat(), _note(note), stamp))
            after = read_plan(conn, venue["id"], on)
            if inside is not None:
                inside(conn, venue, before, after)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
        return venue, before, after
    finally:
        conn.close()


def revoke(db_path: str | Path, venue_ref: str, *, on: date,
           note: str | None = None, inside=None) -> tuple[dict, PlanState, PlanState]:
    """Put a venue back on the Basic plan now. Its colours, logo and domain stay saved. Returns (venue, before, after).
    `inside`: as for grant."""
    conn = _open_existing(db_path, write=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            venue = find_venue(conn, venue_ref)
            before = read_plan(conn, venue["id"], on)
            stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            conn.execute(
                "INSERT INTO venue_plans (venue_id, site_plan, brand_until, note, updated_at) VALUES (?, 'basic', NULL, ?, ?) "
                "ON CONFLICT(venue_id) DO UPDATE SET site_plan = 'basic', brand_until = NULL, note = excluded.note, "
                "updated_at = excluded.updated_at",
                (venue["id"], _note(note), stamp))
            after = read_plan(conn, venue["id"], on)
            if inside is not None:
                inside(conn, venue, before, after)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
        return venue, before, after
    finally:
        conn.close()


def price_text(lang: str) -> str:
    """'100 RON' (whole lei are written without decimals; anything else as the usual money text)."""
    bani = pricing.BRAND_PLAN_MONTHLY_BANI
    return f"{bani // 100} RON" if bani % 100 == 0 else pages.money(bani, lang)
