-- KronVenue initial schema. PostgreSQL 14+. All money is integer bani (RON) or euro cents.
-- Oversell is blocked by a CHECK constraint plus one conditional UPDATE at reservation time.

CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TYPE onboarding_state AS ENUM ('draft','profile_done','payout_linked','active');
CREATE TYPE visibility       AS ENUM ('public','private');
CREATE TYPE event_status     AS ENUM ('draft','published','cancelled');
CREATE TYPE pricing_tier     AS ENUM ('free_trial','standard');
CREATE TYPE order_status     AS ENUM ('pending','paid','expired','refunded');
CREATE TYPE scan_result      AS ENUM ('accepted','duplicate','forged','wrong_event','void');

CREATE TABLE venues (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  owner_email        text NOT NULL UNIQUE,
  name               text,
  address            text,
  city               text,
  lat                double precision,
  lng                double precision,
  capacity           int CHECK (capacity BETWEEN 1 AND 5000),
  company_tax_id     text UNIQUE,              -- CUI: one free trial per company
  onboarding         onboarding_state NOT NULL DEFAULT 'draft',
  payout_account     text UNIQUE,              -- Stripe connected account id
  payout_verified_at timestamptz,
  free_events_used   smallint NOT NULL DEFAULT 0 CHECK (free_events_used BETWEEN 0 AND 2),
  created_at         timestamptz NOT NULL DEFAULT now(),
  CHECK (onboarding <> 'active' OR (name IS NOT NULL AND capacity IS NOT NULL
         AND payout_account IS NOT NULL AND payout_verified_at IS NOT NULL))
);

CREATE TABLE events (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  venue_id       uuid NOT NULL REFERENCES venues(id),
  title          text NOT NULL,
  starts_at      timestamptz NOT NULL,
  visibility     visibility NOT NULL DEFAULT 'public',
  invite_hash    bytea,                         -- sha256 of invitation token, private events only
  access_hash    bytea,
  capacity       int NOT NULL CHECK (capacity > 0),
  sold           int NOT NULL DEFAULT 0,        -- sold plus held (pending) tickets
  price_bani     int NOT NULL CHECK (price_bani >= 0),
  currency       char(3) NOT NULL DEFAULT 'RON',
  tier           pricing_tier,                  -- set when the event is published
  flat_fee_bani  int NOT NULL DEFAULT 0,        -- set at publish: EUR 10 small / EUR 20 big, 0 in trial
  status         event_status NOT NULL DEFAULT 'draft',
  key_version    int NOT NULL DEFAULT 1,        -- bump to cut off lost scanner phones
  CHECK (sold >= 0 AND sold <= capacity),
  CHECK (visibility = 'public' OR invite_hash IS NOT NULL)
);
CREATE INDEX events_public_upcoming ON events (starts_at)
  WHERE visibility = 'public' AND status = 'published';
CREATE INDEX events_venue ON events (venue_id, starts_at);

-- The only surface public APIs may read. Private events cannot leak through it.
CREATE VIEW public_events AS
  SELECT id, venue_id, title, starts_at, price_bani, currency, capacity - sold AS remaining
  FROM events
  WHERE visibility = 'public' AND status = 'published' AND starts_at > now();

CREATE TABLE orders (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  event_id        uuid NOT NULL REFERENCES events(id),
  buyer_email     text NOT NULL,
  qty             int NOT NULL CHECK (qty BETWEEN 1 AND 10),
  subtotal_bani   int NOT NULL,                 -- tickets at face value, goes to the venue
  buyer_fee_bani  int NOT NULL,                 -- paid by buyer, kept by the platform
  commission_bani int NOT NULL DEFAULT 0,       -- venue's commission, fixed when payment completes
  total_bani      int NOT NULL,
  status          order_status NOT NULL DEFAULT 'pending',
  idempotency_key text NOT NULL,
  psp_ref         text UNIQUE,
  hold_expires_at timestamptz NOT NULL,
  created_at      timestamptz NOT NULL DEFAULT now(),
  UNIQUE (event_id, idempotency_key),
  CHECK (total_bani = subtotal_bani + buyer_fee_bani)
);
CREATE INDEX orders_expiry ON orders (hold_expires_at) WHERE status = 'pending';

CREATE TABLE tickets (
  id        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  order_id  uuid NOT NULL REFERENCES orders(id),
  event_id  uuid NOT NULL REFERENCES events(id),
  used_at   timestamptz,                        -- earliest accepted scan time (first scan wins)
  void      boolean NOT NULL DEFAULT false
);
CREATE INDEX tickets_event ON tickets (event_id);

CREATE TABLE scan_logs (
  id          bigserial PRIMARY KEY,
  ticket_id   uuid REFERENCES tickets(id),
  event_id    uuid NOT NULL,
  device_id   text NOT NULL,
  scanned_at  timestamptz NOT NULL,             -- device clock
  received_at timestamptz NOT NULL DEFAULT now(),
  result      scan_result NOT NULL,
  UNIQUE (device_id, ticket_id, scanned_at)     -- re-uploading the same batch is harmless
);

CREATE TABLE psp_events (                       -- payment webhook replay protection
  id          text PRIMARY KEY,
  received_at timestamptz NOT NULL DEFAULT now()
);

-- Tickets a venue has sold in a calendar month: drives the commission bands.
CREATE VIEW venue_month_tickets AS
  SELECT e.venue_id, date_trunc('month', o.created_at) AS month, sum(o.qty)::int AS tickets
  FROM orders o JOIN events e ON e.id = o.event_id
  WHERE o.status = 'paid' AND o.subtotal_bani > 0
  GROUP BY e.venue_id, date_trunc('month', o.created_at);
