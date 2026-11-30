"""SQLite storage for the KronVenue MVP.

Equivalent to migrations/001_init.sql (the PostgreSQL target). Differences are only the
type mapping: uuid/timestamptz/bytea/enum columns are TEXT (ISO-8601 UTC strings, hex hashes,
CHECK ... IN (...) lists). Statements stay portable (no INSERT OR REPLACE, ON CONFLICT is used).

Columns beyond 001_init.sql (the migration needs a matching 002 for Postgres):
  venues.api_key_hash, events.door_hash (door code hash; 001 has access_hash), events.published_at,
  orders.paid_at, table scanner_sessions.
Reserved seating adds the tables seat_layouts, event_seats and seat_claims (see migrations/003_seating.sql).
"""
from __future__ import annotations

import re
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS venues (
  id                 TEXT PRIMARY KEY,
  owner_email        TEXT NOT NULL UNIQUE,
  api_key_hash       TEXT NOT NULL UNIQUE,
  name               TEXT,
  address            TEXT,
  city               TEXT,
  lat                REAL,
  lng                REAL,
  capacity           INTEGER CHECK (capacity BETWEEN 1 AND 5000),
  company_tax_id     TEXT UNIQUE,
  onboarding         TEXT NOT NULL DEFAULT 'draft'
                     CHECK (onboarding IN ('draft','profile_done','payout_linked','active')),
  payout_account     TEXT UNIQUE,
  payout_verified_at TEXT,
  free_events_used   INTEGER NOT NULL DEFAULT 0 CHECK (free_events_used BETWEEN 0 AND 2),
  created_at         TEXT NOT NULL,
  CHECK (onboarding <> 'active' OR (name IS NOT NULL AND capacity IS NOT NULL
         AND payout_account IS NOT NULL AND payout_verified_at IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS events (
  id             TEXT PRIMARY KEY,
  venue_id       TEXT NOT NULL REFERENCES venues(id),
  title          TEXT NOT NULL,
  starts_at      TEXT NOT NULL,
  visibility     TEXT NOT NULL DEFAULT 'public' CHECK (visibility IN ('public','private')),
  invite_hash    TEXT,
  access_hash    TEXT,
  capacity       INTEGER NOT NULL CHECK (capacity > 0),
  sold           INTEGER NOT NULL DEFAULT 0,
  price_bani     INTEGER NOT NULL CHECK (price_bani >= 0),
  currency       TEXT NOT NULL DEFAULT 'RON',
  tier           TEXT CHECK (tier IN ('free_trial','standard')),
  flat_fee_bani  INTEGER NOT NULL DEFAULT 0,
  status         TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','published','cancelled')),
  key_version    INTEGER NOT NULL DEFAULT 1,
  published_at   TEXT,
  require_phone  INTEGER NOT NULL DEFAULT 1 CHECK (require_phone IN (0, 1)),
  min_age        INTEGER CHECK (min_age IS NULL OR min_age IN (16, 18)),   -- age limit of the event (kronvenue/age.py); NULL = none
  CHECK (sold >= 0 AND sold <= capacity),
  CHECK (visibility = 'public' OR invite_hash IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS events_public_upcoming ON events (starts_at)
  WHERE visibility = 'public' AND status = 'published';
CREATE INDEX IF NOT EXISTS events_venue ON events (venue_id, starts_at);

CREATE TABLE IF NOT EXISTS orders (
  id              TEXT PRIMARY KEY,
  event_id        TEXT NOT NULL REFERENCES events(id),
  buyer_email     TEXT NOT NULL,
  qty             INTEGER NOT NULL CHECK (qty BETWEEN 0 AND 10),   -- tickets; 0 only for a food & drinks pre-order (bundles)
  subtotal_bani   INTEGER NOT NULL,
  buyer_fee_bani  INTEGER NOT NULL,
  commission_bani INTEGER NOT NULL DEFAULT 0,
  total_bani      INTEGER NOT NULL,
  status          TEXT NOT NULL DEFAULT 'pending'
                  CHECK (status IN ('pending','paid','expired','refunded','refund_due')),
  idempotency_key TEXT NOT NULL,
  psp_ref         TEXT UNIQUE,
  hold_expires_at TEXT NOT NULL,
  created_at      TEXT NOT NULL,
  paid_at         TEXT,
  buyer_name      TEXT,
  buyer_phone     TEXT,
  UNIQUE (event_id, idempotency_key),
  CHECK (total_bani = subtotal_bani + buyer_fee_bani)
);
CREATE INDEX IF NOT EXISTS orders_expiry ON orders (hold_expires_at) WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS tickets (
  id        TEXT PRIMARY KEY,
  order_id  TEXT NOT NULL REFERENCES orders(id),
  event_id  TEXT NOT NULL REFERENCES events(id),
  used_at   TEXT,
  void      INTEGER NOT NULL DEFAULT 0 CHECK (void IN (0,1))
);
CREATE INDEX IF NOT EXISTS tickets_event ON tickets (event_id);

CREATE TABLE IF NOT EXISTS scan_logs (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  ticket_id   TEXT REFERENCES tickets(id),
  event_id    TEXT NOT NULL,
  device_id   TEXT NOT NULL,
  scanned_at  TEXT NOT NULL,
  received_at TEXT NOT NULL,
  result      TEXT NOT NULL CHECK (result IN ('accepted','duplicate','forged','wrong_event','void')),
  UNIQUE (device_id, ticket_id, scanned_at)
);

CREATE TABLE IF NOT EXISTS psp_events (
  id          TEXT PRIMARY KEY,
  received_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scanner_sessions (
  token_hash TEXT PRIMARY KEY,
  event_id   TEXT NOT NULL REFERENCES events(id),
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
);

-- Reserved seating (optional per event; an event with no row in seat_layouts is general admission).
-- Mirrored for PostgreSQL in migrations/003_seating.sql.
CREATE TABLE IF NOT EXISTS seat_layouts (
  event_id           TEXT PRIMARY KEY REFERENCES events(id),
  kind               TEXT NOT NULL,
  meta_json          TEXT NOT NULL,
  seat_count         INTEGER NOT NULL CHECK (seat_count > 0),
  vip_surcharge_bani INTEGER NOT NULL DEFAULT 0 CHECK (vip_surcharge_bani >= 0),
  created_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS event_seats (
  event_id   TEXT NOT NULL REFERENCES events(id),
  seat_id    TEXT NOT NULL,
  seq        INTEGER NOT NULL,
  row_label  TEXT NOT NULL,
  number     INTEGER NOT NULL CHECK (number > 0),
  section    INTEGER NOT NULL DEFAULT 1,
  seat_type  TEXT NOT NULL CHECK (seat_type IN ('standard','vip','wheelchair')),
  price_bani INTEGER NOT NULL CHECK (price_bani >= 0),
  x          REAL NOT NULL,
  y          REAL NOT NULL,
  rot        REAL NOT NULL DEFAULT 0,
  PRIMARY KEY (event_id, seat_id),
  UNIQUE (event_id, seq)
);

-- One row per seat of an order. 'held' while the order waits for payment, 'sold' once tickets exist,
-- 'released' when the hold expired or the order was cancelled. The partial unique index is the guarantee
-- that a seat is never active in two orders, whatever the application code does.
CREATE TABLE IF NOT EXISTS seat_claims (
  order_id   TEXT NOT NULL REFERENCES orders(id),
  event_id   TEXT NOT NULL,
  seat_id    TEXT NOT NULL,
  seq        INTEGER NOT NULL,
  price_bani INTEGER NOT NULL CHECK (price_bani >= 0),
  status     TEXT NOT NULL CHECK (status IN ('held','sold','released')),
  ticket_id  TEXT REFERENCES tickets(id),
  created_at TEXT NOT NULL,
  PRIMARY KEY (order_id, seat_id),
  FOREIGN KEY (event_id, seat_id) REFERENCES event_seats (event_id, seat_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS seat_claims_active ON seat_claims (event_id, seat_id)
  WHERE status IN ('held', 'sold');
CREATE INDEX IF NOT EXISTS seat_claims_ticket ON seat_claims (ticket_id) WHERE ticket_id IS NOT NULL;

-- A second payment on an order that was already paid (a new psp_event_id AND a psp_ref other than the order's own): the
-- buyer was charged twice. The order does not change; the payment is kept here once (psp_ref is unique) until it is refunded
-- at the provider. Mirrored for PostgreSQL in migrations/012_payment_exceptions.sql.
CREATE TABLE IF NOT EXISTS payment_exceptions (
  id           TEXT PRIMARY KEY,
  order_id     TEXT NOT NULL REFERENCES orders(id),
  psp_event_id TEXT NOT NULL UNIQUE,
  psp_ref      TEXT NOT NULL UNIQUE,
  amount_bani  INTEGER CHECK (amount_bani IS NULL OR amount_bani >= 0),
  kind         TEXT NOT NULL DEFAULT 'duplicate_payment' CHECK (kind IN ('duplicate_payment')),
  status       TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved')),
  created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS payment_exceptions_order ON payment_exceptions (order_id);
CREATE INDEX IF NOT EXISTS payment_exceptions_open ON payment_exceptions (created_at) WHERE status = 'open';

-- When a venue's API key was replaced (a new key from the Dashboard, or by the operator for a lost one): the old key
-- stopped working at that moment. No key or hash is kept here. Mirrored for PostgreSQL in migrations/022_venue_key_changes.sql.
CREATE TABLE IF NOT EXISTS venue_key_changes (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  venue_id   TEXT NOT NULL REFERENCES venues(id),
  changed_at TEXT NOT NULL,
  changed_by TEXT NOT NULL CHECK (changed_by IN ('venue', 'admin'))
);
CREATE INDEX IF NOT EXISTS venue_key_changes_venue ON venue_key_changes (venue_id, changed_at);
"""


def connect(path: str) -> sqlite3.Connection:
    """Open a connection: autocommit mode (transactions are explicit), WAL, foreign keys on."""
    conn = sqlite3.connect(path, timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


# Columns added after the first release. A database file made before them gets them here ("add column if missing"),
# so an existing SQLite file keeps working with no manual step. Mirrored for PostgreSQL in migrations/004_buyer.sql.
ADDED_COLUMNS = (
    ("orders", "buyer_name", "TEXT"),                  # personal data: shown to the venue only
    ("orders", "buyer_phone", "TEXT"),                 # E.164, personal data
    ("events", "require_phone", "INTEGER NOT NULL DEFAULT 1 CHECK (require_phone IN (0, 1))"),
)

# Added by the age check (kronvenue/age.py): the venue's age limit of an event. Kept apart from ADDED_COLUMNS because that tuple is
# the exact mirror of migrations/004_buyer.sql (tests/test_buyer.py); this one is mirrored in migrations/007_age_check.sql.
ADDED_COLUMNS_007 = (
    ("events", "min_age", "INTEGER CHECK (min_age IS NULL OR min_age IN (16, 18))"),
)


def upgrade(conn: sqlite3.Connection) -> None:
    for table, column, decl in (*ADDED_COLUMNS, *ADDED_COLUMNS_007):
        if column in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
            continue
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        except sqlite3.OperationalError as e:   # another process added it between the check and the ALTER
            if "duplicate column" not in str(e).lower():
                raise


_OLD_QTY_CHECK = re.compile(r"CHECK\s*\(\s*qty\s+BETWEEN\s+1\s+AND\s+10\s*\)", re.I)


def allow_orders_without_tickets(conn: sqlite3.Connection) -> bool:
    """A database made before food & drinks pre-orders has `CHECK (qty BETWEEN 1 AND 10)` on orders. SQLite cannot change a
    CHECK in place, so the table is rebuilt the documented way (https://www.sqlite.org/lang_altertable.html, 'making other
    kinds of table schema changes'): foreign keys off, ONE transaction, a new table made from the old table's own CREATE
    statement with only that check relaxed to 0..10 (so every column, default, UNIQUE and foreign key stays exactly as it
    was), all rows copied, the old table dropped, the new one renamed, every index and trigger of the table recreated, a
    foreign-key check, commit. Any failure rolls everything back and leaves the old table untouched. Returns True when a
    rebuild was done, False when the table was already current (running it again, or in another process, changes nothing).
    Mirrored for PostgreSQL in migrations/006_food_orders.sql."""
    def old_sql():
        row = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'orders'").fetchone()
        return row[0] if row is not None and row[0] and _OLD_QTY_CHECK.search(row[0]) else None

    if old_sql() is None:
        return False
    conn.execute("PRAGMA foreign_keys = OFF")        # no effect inside a transaction, so it comes first
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            sql = old_sql()                           # read again under the write lock: another process may have done it
            if sql is None:
                conn.execute("ROLLBACK")
                return False
            broken_before = len(conn.execute("PRAGMA foreign_key_check").fetchall())
            extras = [r[0] for r in conn.execute(
                "SELECT sql FROM sqlite_master WHERE tbl_name = 'orders' AND type IN ('index', 'trigger') "
                "AND sql IS NOT NULL").fetchall()]
            new_sql = _OLD_QTY_CHECK.sub("CHECK (qty BETWEEN 0 AND 10)", sql, count=1)
            new_sql = re.sub(r'^\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"?orders"?', "CREATE TABLE orders_rebuild", new_sql,
                             count=1, flags=re.I)
            conn.execute(new_sql)
            conn.execute("INSERT INTO orders_rebuild SELECT * FROM orders")
            conn.execute("DROP TABLE orders")
            conn.execute("ALTER TABLE orders_rebuild RENAME TO orders")
            for stmt in extras:
                conn.execute(stmt)
            broken = len(conn.execute("PRAGMA foreign_key_check").fetchall())
            if broken > broken_before:      # the rebuild itself must not break a reference (older damage is not ours to judge)
                raise sqlite3.IntegrityError(f"foreign key check failed after rebuilding orders: {broken} rows")
            conn.execute("COMMIT")
            return True
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


def create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    upgrade(conn)
    allow_orders_without_tickets(conn)
