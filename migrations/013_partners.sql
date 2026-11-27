-- KronVenue 013: partner offers (tours, day trips, museums, attractions, events from affiliate partners) shown in the guide.
-- Mirrors kronvenue/partners/store.py SCHEMA (SQLite creates these tables itself, lazily). PostgreSQL 14+. Safe to run twice.
-- NOT YET EXECUTED against a PostgreSQL server (none is installed in development); tests/test_migrations.py checks the
-- names, the named indexes and the type mapping against the SQLite schema. docs/PARTNERS.md is the reference.

-- One row per product per provider: FACTS ONLY, the affiliate URL, when it was fetched and until when it may be shown
-- (`expires_at` from the provider's cache rule; NULL for a curated link) and `hidden` (an editor's choice).
CREATE TABLE IF NOT EXISTS partner_products (
  id            uuid PRIMARY KEY,
  provider      text NOT NULL,
  external_id   text NOT NULL,
  source        text NOT NULL DEFAULT 'api' CHECK (source IN ('api', 'manual')),
  title         text NOT NULL,
  category      text NOT NULL CHECK (category IN ('tour', 'daytrip', 'museum', 'attraction', 'event')),
  facts         jsonb NOT NULL DEFAULT '{}'::jsonb,
  price_from    int CHECK (price_from IS NULL OR price_from >= 0),       -- minor units (cents) of `currency`, not bani
  currency      text,
  rating        double precision,
  rating_count  int,
  duration_min  int,
  duration_max  int,
  location      text,
  starts_at     timestamptz,                                           -- events only
  product_url   text NOT NULL,
  affiliate_url text NOT NULL,
  image_url     text,
  fetched_at    timestamptz NOT NULL,
  expires_at    timestamptz,
  hidden        boolean NOT NULL DEFAULT false,
  created_at    timestamptz NOT NULL,
  updated_at    timestamptz NOT NULL,
  UNIQUE (provider, external_id),
  CHECK (price_from IS NULL OR currency IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS partner_products_show ON partner_products (hidden, category, expires_at);

-- Clicks on /go/<id> per product and Bucharest calendar day: a count, nothing else (no IP, no user agent, no cookie).
CREATE TABLE IF NOT EXISTS partner_clicks (
  product_id uuid NOT NULL REFERENCES partner_products(id) ON DELETE CASCADE,
  day        date NOT NULL,
  clicks     int NOT NULL DEFAULT 0 CHECK (clicks >= 0),
  PRIMARY KEY (product_id, day)
);
