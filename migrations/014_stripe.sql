-- KronVenue 014: card payments through Stripe Connect (direct charges on each venue's own Stripe account).
-- Mirrors kronvenue/stripe_connect.py SCHEMA (SQLite creates these tables itself, lazily). PostgreSQL 14+. Safe to run twice.
-- NOT YET EXECUTED against a PostgreSQL server (none is installed in development); tests/test_migrations.py checks the
-- names, the named indexes and the type mapping against the SQLite schema. docs/STRIPE.md is the reference.

-- One connected account per venue, with the flags Stripe last reported (GET /v1/accounts/{id} or account.updated).
CREATE TABLE IF NOT EXISTS stripe_accounts (
  venue_id          uuid PRIMARY KEY REFERENCES venues(id),
  account_id        text NOT NULL UNIQUE,
  charges_enabled   boolean NOT NULL DEFAULT false,
  payouts_enabled   boolean NOT NULL DEFAULT false,
  details_submitted boolean NOT NULL DEFAULT false,
  created_at        timestamptz NOT NULL,
  updated_at        timestamptz NOT NULL
);

-- The Stripe Checkout page of each order (a retried checkout gets the same page back) and the application fee taken.
CREATE TABLE IF NOT EXISTS stripe_checkouts (
  order_id   uuid PRIMARY KEY REFERENCES orders(id),
  account_id text NOT NULL,
  session_id text NOT NULL UNIQUE,
  url        text NOT NULL,
  fee_bani   int NOT NULL CHECK (fee_bani >= 0),
  expires_at timestamptz NOT NULL,
  created_at timestamptz NOT NULL
);
