-- KronVenue 011: the public event directory and its guide ("Ghid Brașov", kronvenue/directory/store.py). PostgreSQL 14+.
-- Mirrors store.SCHEMA (SQLite creates these tables itself, lazily, on the directory's first use). Safe to run twice.
-- NOT YET EXECUTED against a PostgreSQL server (none is installed in development); tests/test_migrations.py checks the
-- names, the named indexes and the type mapping against the SQLite schema. These tables never touch the ticketing ones.

-- The registry: who may be read, how and how often, and the last result. A source is read only when it is enabled, its
-- robots.txt allows it and (for an aggregator) a written agreement is noted.
CREATE TABLE IF NOT EXISTS directory_sources (
  id                   bigserial PRIMARY KEY,
  name                 text NOT NULL UNIQUE,
  kind                 text NOT NULL CHECK (kind IN ('institution','venue','restaurant','aggregator')),
  homepage             text NOT NULL,
  events_url           text,
  method               text NOT NULL CHECK (method IN ('jsonld','microdata','ical','rss','adapter')),
  adapter              text,
  enabled              boolean NOT NULL DEFAULT false,
  robots_allowed       boolean NOT NULL DEFAULT false,
  terms_note           text,
  verdict              text,
  default_city         text,
  default_category     text,
  venue_name           text,
  venue_address        text,
  crawl_interval_hours int NOT NULL DEFAULT 24 CHECK (crawl_interval_hours BETWEEN 1 AND 720),
  last_run             timestamptz,
  last_status          text,
  created_at           timestamptz NOT NULL,
  CHECK (NOT enabled OR robots_allowed),
  CHECK (NOT enabled OR events_url IS NOT NULL),
  CHECK (kind <> 'aggregator' OR NOT enabled OR terms_note LIKE 'AGREEMENT:%')
);

-- One row per real-world event (facts only), deduplicated across sources. local_date is the Bucharest calendar day.
CREATE TABLE IF NOT EXISTS directory_events (
  id            uuid PRIMARY KEY,
  title         text NOT NULL,
  title_key     text NOT NULL,                                          -- folded title, for matching
  starts_at     timestamptz NOT NULL,
  local_date    date NOT NULL,
  all_day       boolean NOT NULL DEFAULT false,
  ends_at       timestamptz,
  venue_name    text,
  venue_key     text NOT NULL DEFAULT '',
  venue_slug    text,
  address       text,
  city          text NOT NULL,
  category      text NOT NULL,
  price_text    text,
  is_free       boolean,                                                -- NULL = the source did not say
  origin_source bigint REFERENCES directory_sources(id),
  first_seen    timestamptz NOT NULL,
  last_seen     timestamptz NOT NULL,
  removed_at    timestamptz
);
CREATE INDEX IF NOT EXISTS directory_events_date ON directory_events (local_date);
CREATE INDEX IF NOT EXISTS directory_events_venue ON directory_events (venue_slug);

-- Which source reported which event, with the ORIGINAL event URL (attribution).
CREATE TABLE IF NOT EXISTS directory_event_links (
  event_id   uuid NOT NULL REFERENCES directory_events(id) ON DELETE CASCADE,
  source_id  bigint NOT NULL REFERENCES directory_sources(id),
  ext_key    text NOT NULL,
  url        text NOT NULL,
  first_seen timestamptz NOT NULL,
  last_seen  timestamptz NOT NULL,
  gone_at    timestamptz,
  PRIMARY KEY (source_id, ext_key)
);
CREATE INDEX IF NOT EXISTS directory_event_links_event ON directory_event_links (event_id);

CREATE TABLE IF NOT EXISTS directory_venues (
  slug       text PRIMARY KEY,
  name       text NOT NULL,
  address    text,
  city       text,
  updated_at timestamptz NOT NULL
);

-- Conditional requests: the validators of the last answer per URL (last_modified is the HTTP header text as received).
CREATE TABLE IF NOT EXISTS directory_http_cache (
  url           text PRIMARY KEY,
  etag          text,
  last_modified text,
  checked_at    timestamptz NOT NULL
);

-- Guide articles: always created as 'draft'; only an editor publishes one.
CREATE TABLE IF NOT EXISTS directory_articles (
  id           uuid PRIMARY KEY,
  slug         text NOT NULL UNIQUE,
  template     text NOT NULL,
  period_key   text NOT NULL,
  status       text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','published','rejected')),
  title_ro     text NOT NULL,
  title_en     text NOT NULL,
  intro_ro     text NOT NULL,
  intro_en     text NOT NULL,
  summary_ro   text,
  summary_en   text,
  intro_source text NOT NULL DEFAULT 'template' CHECK (intro_source IN ('template','ai')),
  items_json   jsonb NOT NULL,
  created_at   timestamptz NOT NULL,
  updated_at   timestamptz NOT NULL,
  approved_by  text,
  published_at timestamptz,
  UNIQUE (template, period_key),
  CHECK (status <> 'published' OR (published_at IS NOT NULL AND approved_by IS NOT NULL))
);
