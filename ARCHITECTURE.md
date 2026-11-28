# KronVenue MVP architecture

Owner of this document: the architect (lead agent). Sub-agents build against it and must not change it;
if something here is wrong, report it back instead of working around it.

## Principles

- Python 3.12, standard library first. MVP runs on SQLite (WAL mode) so it needs no server. Every SQL statement
  must stay portable to PostgreSQL (no SQLite-only tricks); `migrations/001_init.sql` is the Postgres target.
- Money is integer bani (RON). Pricing rules live only in `kronvenue/pricing.py`; never duplicate them.
- Payments: the MVP uses a `PaymentProvider` interface with a fake test provider. No real keys, no real charges.
- Secrets come from environment variables (`.env.example`). Never hard-code or commit secrets.
- Oversell is blocked by one conditional UPDATE inside a transaction, plus a CHECK constraint.
- Free tickets (price 0) skip the payment step and are confirmed immediately.

## Engine contract (`kronvenue/engine.py`, class `Engine(db_path: str, master_secret: bytes, clock=time-function)`)

All methods are synchronous, take and return plain dicts / lists / strings, and raise `EngineError(code, message)` on
business-rule failures (codes: `not_found`, `not_active`, `sold_out`, `bad_input`, `forbidden`, `expired`).

Venue and onboarding
- `create_venue(owner_email) -> {venue_id, api_key}`  (api_key shown once, only its hash is stored)
- `authenticate_venue(api_key) -> venue_id | None`
- `save_profile(venue_id, name, address, city, capacity, company_tax_id) -> venue`
- `link_payout(venue_id, account_ref) -> venue`  (marks payout verified; venue becomes `active` when profile is complete)
- `get_venue(venue_id) -> venue`

Events
- `create_event(venue_id, title, starts_at_iso, capacity, price_bani, visibility='public') -> event`
  (private events also return `invite_token` once; only its hash is stored; capacity must not exceed venue capacity)
- `publish_event(event_id) -> event`  (venue must be `active`; atomically claims a free-trial slot if the venue has used
  fewer than `pricing.FREE_EVENTS`, with capacity capped at `FREE_EVENT_MAX_TICKETS`; otherwise `standard` tier with
  `flat_fee_bani = pricing.flat_fee(capacity)`; idempotent for an already published event)
- `list_public_events(city=None) -> [event]`  (public + published + future only; never returns private events)
- `get_event(event_id, invite_token=None) -> event`  (private events need a matching invite token)
- `set_door_code(event_id) -> str`  (6 digits, for scanner staff login)

Checkout
- `reserve(event_id, email, qty, idempotency_key, invite_token=None) -> order`  (holds stock for 10 minutes; order has
  `subtotal_bani, buyer_fee_bani, total_bani, status, hold_expires_at`; same key returns the same order; free orders are
  confirmed immediately and return tickets)
- `confirm_paid(psp_event_id, order_id, psp_ref) -> [ticket]`  (idempotent on `psp_event_id`; computes the venue commission
  from `pricing.commission` using the venue's paid tickets this calendar month; issues tickets)
- `expire_holds() -> int`  (releases stock of unpaid expired orders)
- `get_order(order_id) -> order` including tickets once paid
- `ticket_token(ticket_id) -> str`  (signed QR value from `kronvenue/tokens.py`)

Door
- `scanner_login(event_id, door_code) -> {session, event}`; `scanner_session(session) -> event_id | None`
- `scanner_manifest(event_id) -> {event_key_b64, key_version, ticket_ids, event}`  (for offline use)
- `scan(event_id, token, device_id, scanned_at_iso) -> {result, ticket_id, first_scanned_at}` where result is one of
  `accepted, duplicate, forged, wrong_event, void`. First scan wins: if an earlier `scanned_at` arrives later, it becomes
  the accepted scan and the other is logged as `duplicate`. Re-sending the same scan is harmless.
- `sync_scans(event_id, device_id, scans: [{token, scanned_at}]) -> [{token, result}]`

Reporting
- `venue_dashboard(venue_id) -> {events: [{event, sold, held, remaining, gross_bani, buyer_fees_bani, commission_bani}], month_tickets, month_total_due_bani}`

## REST contract (`kronvenue/api.py`, FastAPI)

Venue calls send `X-Venue-Key: <api_key>`. Scanner calls send `Authorization: Bearer <session>`.
JSON in and out, errors as `{"error": code, "message": text}` with a fitting HTTP status.

- `POST /api/venues` {owner_email} -> {venue_id, api_key}
- `PUT /api/venues/me/profile`, `POST /api/venues/me/payout` (test mode: accepts any account_ref)
- `POST /api/events`, `POST /api/events/{id}/publish`, `POST /api/events/{id}/door-code`
- `GET /api/public/events?city=` and `GET /api/public/events/{id}`
- `POST /api/checkout` {event_id, email, qty, idempotency_key, invite_token?} -> order + payment instructions
- `POST /api/test-payments/{order_id}/complete` (only when `KRONVENUE_ENV=test`; calls `confirm_paid`)
- `GET /api/orders/{id}` -> order with tickets and QR tokens
- `POST /api/scanner/login` {event_id, door_code}; `GET /api/scanner/manifest`; `POST /api/scanner/scan`;
  `POST /api/scanner/sync` {device_id, scans:[{token, scanned_at}]}
- `GET /api/venues/me/dashboard`

## Pages (server-rendered, no framework)

`/` venue landing, `/start` onboarding wizard (4 steps), `/e/{event_id}` public event and checkout,
`/t/{order_id}` ticket page with QR, `/scan` door scanner (installable web app, works offline), `/dashboard`.
Brand: warm charcoal (#211a14) and stage amber (#ffb23e), Romanian first, English second. Plain, direct copy.

## Security rules for everyone

- Parameterised SQL only. Escape every value rendered into HTML. Validate every input.
- Private events must never appear in any list, search, sitemap or error message.
- Rate-limit door-code login and invite-token checks.
- Do not log tokens, door codes or API keys.
