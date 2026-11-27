-- KronVenue 008: platform admins, their API tokens, the admin audit log, idempotency records and the CRM webhooks
-- (kronvenue/admin_auth.py, kronvenue/admin_webhooks.py, kronvenue/ext_admin.py; SQLite creates the same tables by
-- itself, lazily). PostgreSQL 14+. Safe to run twice. docs/ADMIN-API.md is the owner's guide.

-- No passwords anywhere: an admin signs in with tokens created on the server (scripts/admin.py create-token).
CREATE TABLE IF NOT EXISTS admin_users (
  id          uuid PRIMARY KEY,
  email       text NOT NULL UNIQUE,                 -- lower case
  role        text NOT NULL CHECK (role IN ('superuser', 'support')),   -- support = read-only scopes
  created_at  timestamptz NOT NULL,
  disabled_at timestamptz
);

-- The token itself ('kva_' + 32 random bytes, URL-safe base64) is shown once; only its SHA-256 (hex) is stored.
CREATE TABLE IF NOT EXISTS admin_tokens (
  id           uuid PRIMARY KEY,
  admin_id     uuid NOT NULL REFERENCES admin_users(id),
  name         text NOT NULL,                       -- what uses it, e.g. 'CRM'
  token_hash   text NOT NULL UNIQUE CHECK (length(token_hash) = 64),
  scopes       jsonb NOT NULL,                      -- ["venues:read", "plans:write", "usage:read", "audit:read", "webhooks:manage"]
  created_at   timestamptz NOT NULL,
  last_used_at timestamptz,
  expires_at   timestamptz NOT NULL,
  revoked_at   timestamptz,
  ip_allowlist jsonb                                -- ["203.0.113.0/24", ...]; NULL = any address
);
CREATE INDEX IF NOT EXISTS admin_tokens_admin ON admin_tokens (admin_id);

-- One row per successful admin call (and per refused scope). `details` never holds a secret or personal data;
-- `ip_hash` is an HMAC of the address with a key derived from the master secret, never the address itself.
CREATE TABLE IF NOT EXISTS admin_audit (
  id       bigserial PRIMARY KEY,
  admin_id uuid,                                    -- NULL for the legacy environment token and the command line
  token_id uuid,
  source   text NOT NULL CHECK (source IN ('token', 'env-token', 'cli')),
  action   text NOT NULL,
  target   text,
  details  jsonb NOT NULL DEFAULT '{}'::jsonb,
  ip_hash  text,
  at       timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS admin_audit_at ON admin_audit (at);

-- Idempotency-Key of plan changes: the same key with the same request answers the stored response again.
CREATE TABLE IF NOT EXISTS admin_idempotency (
  scope       text NOT NULL,                        -- 'token:<id>' or 'env-token'
  key         text NOT NULL,
  fingerprint text NOT NULL,                        -- SHA-256 of method, path and body
  status      int NOT NULL,
  response    jsonb NOT NULL,
  created_at  timestamptz NOT NULL,
  PRIMARY KEY (scope, key)
);

-- CRM webhooks. The signing secret is derived from TICKET_MASTER_SECRET and `secret_salt`; it is never stored.
CREATE TABLE IF NOT EXISTS webhook_endpoints (
  id          uuid PRIMARY KEY,
  url         text NOT NULL,                        -- https, public host (checked again at every delivery)
  events      jsonb NOT NULL,
  secret_salt text NOT NULL,
  created_at  timestamptz NOT NULL,
  disabled_at timestamptz
);

CREATE TABLE IF NOT EXISTS webhook_outbox (
  id              uuid PRIMARY KEY,
  endpoint_id     uuid NOT NULL REFERENCES webhook_endpoints(id),
  event_id        uuid NOT NULL,
  event_type      text NOT NULL,
  dedupe_key      text NOT NULL,
  payload         jsonb NOT NULL,
  status          text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'delivered', 'dead')),
  attempts        int NOT NULL DEFAULT 0,
  next_attempt_at timestamptz NOT NULL,
  lease_until     timestamptz,
  last_status     int,
  last_error      text,
  created_at      timestamptz NOT NULL,
  delivered_at    timestamptz,
  UNIQUE (endpoint_id, dedupe_key)
);
CREATE INDEX IF NOT EXISTS webhook_outbox_due ON webhook_outbox (next_attempt_at) WHERE status = 'pending';
