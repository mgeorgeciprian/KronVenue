-- KronVenue 010: the tables that SQLite creates lazily in its modules and that had no PostgreSQL migration yet:
-- the door POS (kronvenue/ext_pos.py), white-label venue sites and the Brand plan (kronvenue/ext_sites.py,
-- kronvenue/whitelabel.py), event images (kronvenue/ext_posters.py) and marketing consent (kronvenue/ext_consent.py).
-- PostgreSQL 14+. Safe to run twice. NOT YET EXECUTED against a PostgreSQL server (none is installed in development);
-- tests/test_migrations.py checks that every table, column and named index of the SQLite schema is here with the same
-- names and the usual type mapping (uuid / text ids, 0/1 flags as boolean, ISO strings as timestamptz, JSON text as jsonb).
-- All money is integer bani.

-- --------------------------------------------------------------------------- door POS (ext_pos.py)

-- The till's own items (not the merch catalogue of 005): drinks, snacks, merch sold only at the door.
CREATE TABLE IF NOT EXISTS pos_items (
  id           uuid PRIMARY KEY,
  venue_id     uuid NOT NULL REFERENCES venues(id),
  name         text NOT NULL,
  category     text NOT NULL CHECK (category IN ('merch','concession')),
  price_bani   int  NOT NULL CHECK (price_bani >= 0),                     -- price with VAT, as on the label
  vat_rate_bps int  NOT NULL CHECK (vat_rate_bps BETWEEN 0 AND 10000),
  stock        int  CHECK (stock IS NULL OR stock >= 0),                  -- NULL = unlimited; never negative
  active       boolean NOT NULL DEFAULT true,
  created_at   timestamptz NOT NULL,
  updated_at   timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS pos_items_venue ON pos_items (venue_id, active, category, name);

-- A till device (a phone or tablet at the door). The pairing code is stored as a keyed hash, never in clear.
CREATE TABLE IF NOT EXISTS pos_devices (
  id            uuid PRIMARY KEY,
  venue_id      uuid NOT NULL REFERENCES venues(id),
  name          text NOT NULL,
  code_hash     text NOT NULL,
  active        boolean NOT NULL DEFAULT true,
  created_at    timestamptz NOT NULL,
  last_login_at timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS pos_devices_code ON pos_devices (venue_id, code_hash) WHERE active;
CREATE INDEX IF NOT EXISTS pos_devices_venue ON pos_devices (venue_id);

CREATE TABLE IF NOT EXISTS pos_sessions (
  token_hash text PRIMARY KEY,                                          -- sha256 of the session token
  device_id  uuid NOT NULL REFERENCES pos_devices(id),
  venue_id   uuid NOT NULL,
  created_at timestamptz NOT NULL,
  expires_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS pos_sessions_device ON pos_sessions (device_id);

-- One sale at the till. `lines` is the cart as sold (tickets with their order ids, items with names and prices): a snapshot.
CREATE TABLE IF NOT EXISTS pos_sales (
  id              uuid PRIMARY KEY,
  venue_id        uuid NOT NULL REFERENCES venues(id),
  device_id       uuid NOT NULL REFERENCES pos_devices(id),
  idempotency_key text NOT NULL,
  cart_sig        text NOT NULL,                                        -- a retry with the same key must repeat the same cart
  lines           jsonb NOT NULL,
  subtotal_bani   int  NOT NULL CHECK (subtotal_bani >= 0),             -- door sales carry no buyer fee
  method          text NOT NULL CHECK (method IN ('card','cash')),
  status          text NOT NULL CHECK (status IN ('pending','paid','refunded')),
  payment_ref     text,
  created_at      timestamptz NOT NULL,
  paid_at         timestamptz,
  refunded_at     timestamptz,
  UNIQUE (device_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS pos_sales_venue ON pos_sales (venue_id, created_at);
CREATE INDEX IF NOT EXISTS pos_sales_device ON pos_sales (device_id, created_at);

-- --------------------------------------------------------------------------- venue sites and the Brand plan

-- The venue's public site /v/<slug> (ext_sites.py). Colours are checked hex values; the custom domain is lower case.
CREATE TABLE IF NOT EXISTS venue_sites (
  venue_id                uuid PRIMARY KEY REFERENCES venues(id),
  slug                    text NOT NULL UNIQUE,
  display_name            text NOT NULL,
  accent                  text NOT NULL,
  background              text NOT NULL,
  logo_text               text,
  tagline_ro              text,
  tagline_en              text,
  about_ro                text,
  about_en                text,
  contact_email           text,
  contact_phone           text,
  instagram_url           text,
  facebook_url            text,
  custom_domain           text UNIQUE,
  domain_token            text,                                         -- the DNS TXT value the venue must publish
  domain_verified         boolean NOT NULL DEFAULT false,
  hide_kronvenue_branding boolean NOT NULL DEFAULT false,               -- honoured only while the Brand plan is active
  created_at              timestamptz NOT NULL,
  CHECK (NOT domain_verified OR custom_domain IS NOT NULL),
  CHECK (custom_domain IS NULL OR custom_domain = lower(custom_domain))
);

-- The site plan (whitelabel.py). brand_until is the LAST active Romanian calendar day (inclusive); SQLite keeps it as
-- 'YYYY-MM-DD' text with a GLOB check, PostgreSQL as a date.
CREATE TABLE IF NOT EXISTS venue_plans (
  venue_id    uuid PRIMARY KEY REFERENCES venues(id),
  site_plan   text NOT NULL DEFAULT 'basic' CHECK (site_plan IN ('basic', 'brand')),
  brand_until date,
  note        text,                                                     -- the operator's note (scripts/admin.py grant)
  updated_at  timestamptz NOT NULL,
  CHECK (site_plan = 'basic' OR brand_until IS NOT NULL)
);

-- The venue's logo (one per venue; the file lives in KRONVENUE_MEDIA_DIR, a new upload gets a new id).
CREATE TABLE IF NOT EXISTS venue_logos (
  venue_id   uuid PRIMARY KEY REFERENCES venues(id),
  id         text NOT NULL UNIQUE CHECK (length(id) = 32),              -- 32 hex characters, part of the immutable URL
  mime       text NOT NULL CHECK (mime IN ('image/jpeg', 'image/png', 'image/webp')),
  width      int  NOT NULL CHECK (width > 0),
  height     int  NOT NULL CHECK (height > 0),
  bytes      int  NOT NULL CHECK (bytes > 0),
  created_at timestamptz NOT NULL
);

-- --------------------------------------------------------------------------- event posters and galleries (ext_posters.py)

-- Up to 6 images per event; position 1 is the poster. The cleaned file lives in KRONVENUE_MEDIA_DIR.
CREATE TABLE IF NOT EXISTS event_images (
  id         text PRIMARY KEY CHECK (length(id) = 32),                  -- 32 hex characters, part of /media/e/<event>/<image>
  event_id   uuid NOT NULL REFERENCES events(id),
  position   int  NOT NULL CHECK (position >= 1),
  mime       text NOT NULL CHECK (mime IN ('image/jpeg', 'image/png', 'image/webp')),
  width      int  NOT NULL CHECK (width > 0),
  height     int  NOT NULL CHECK (height > 0),
  bytes      int  NOT NULL CHECK (bytes > 0),
  alt_ro     text,
  alt_en     text,
  created_at timestamptz NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS event_images_position ON event_images (event_id, position);

-- --------------------------------------------------------------------------- marketing consent (ext_consent.py)

-- PERSONAL DATA. One row per consent the buyer gave at checkout, for news and offers FROM THAT VENUE only. The exact
-- wording the buyer saw is kept with its version and language; IP and user agent only as keyed hashes, never raw.
CREATE TABLE IF NOT EXISTS marketing_consents (
  id               uuid PRIMARY KEY,
  venue_id         uuid NOT NULL REFERENCES venues(id),
  channel          text NOT NULL CHECK (channel IN ('email','sms')),
  contact          text NOT NULL,                                       -- lower-case email or an E.164 phone
  source           text NOT NULL CHECK (source IN ('checkout')),
  order_id         uuid,                                                -- the order it was given with (no foreign key, as in SQLite)
  text_version     text NOT NULL,
  wording          text NOT NULL,
  lang             text NOT NULL CHECK (lang IN ('ro','en')),
  given_at         timestamptz NOT NULL,
  first_given_at   timestamptz NOT NULL,
  double_opt_in    boolean NOT NULL DEFAULT false,
  confirmed_at     timestamptz,
  confirm_sent_at  timestamptz,
  ip_hash          text,
  user_agent_hash  text,
  withdrawn_at     timestamptz,
  withdraw_source  text CHECK (withdraw_source IS NULL OR withdraw_source IN ('unsubscribe_link','ticket_page')),
  CHECK (channel = 'email' OR contact LIKE '+%'),
  CHECK ((withdrawn_at IS NULL) = (withdraw_source IS NULL))
);
-- One ACTIVE consent per venue, channel and contact; withdrawn rows stay as the record.
CREATE UNIQUE INDEX IF NOT EXISTS marketing_consents_active ON marketing_consents (venue_id, channel, contact)
  WHERE withdrawn_at IS NULL;
CREATE INDEX IF NOT EXISTS marketing_consents_audience ON marketing_consents (venue_id, channel, given_at);
CREATE INDEX IF NOT EXISTS marketing_consents_contact ON marketing_consents (contact);

CREATE TABLE IF NOT EXISTS marketing_settings (
  venue_id            uuid PRIMARY KEY REFERENCES venues(id),
  email_double_opt_in boolean NOT NULL DEFAULT true,
  privacy_url         text,                                             -- the venue's own notice; NULL = the template page
  updated_at          timestamptz NOT NULL
);
