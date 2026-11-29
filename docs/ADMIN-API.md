# KronVenue admin API (for the platform owner and the owner's CRM)

The admin API lets the platform owner, and the owner's own CRM, look up venues, see what they owe, and turn the
**Brand plan** on, extend it or revoke it (the CRM's "activate plan" button). It is separate from the venue API:
venue keys (`X-Venue-Key`) never work here, and admin tokens never work on venue routes.

Code: `kronvenue/admin_auth.py` (users, tokens, audit, the `require_admin` gate), `kronvenue/ext_admin.py` (routes and
the `/admin` page), `kronvenue/admin_webhooks.py` (CRM webhooks), `kronvenue/admin_cli.py` (the commands of
`scripts/admin.py`), `scripts/notify.py`, `scripts/deliver_webhooks.py`. PostgreSQL: `migrations/008_admin.sql`.
Tests: `tests/test_admin.py`.

Every address below is a placeholder (`example.com`). Use your own on the server; never put a real address or a real
token in code, documents, tickets or chats.

## 1. Security model in one paragraph

There are **no passwords**. Whoever has shell access to the server is the root of trust: the owner logs in to the
server and creates a superuser and the tokens they need with `scripts/admin.py`. A token is `kva_` followed by 32
random bytes (URL-safe base64, 47 characters in all); it is printed **once** and only its SHA-256 is stored. Each token
has **scopes**, an **expiry** (at most 365 days), an optional **IP allowlist**, and can be **revoked** at once. A
`support` user is read-only. Every successful admin call writes one row to the audit log (who, which token, what,
which venue, a keyed hash of the IP address; never a secret or personal data). Failed tokens are rate limited per IP
address, every token has a request limit, and every refusal of a token looks the same (`401 unauthorized`), so a
caller cannot tell an unknown token from a revoked, expired or IP-blocked one.

## 2. Set up on the server

Run these on the server, in the app's directory, with the same environment as the app (`KRONVENUE_DB`, and
`TICKET_MASTER_SECRET` for the webhook commands). Without `--yes` a command only says what it would do (exit code 2).

```sh
# 1. the owner's superuser (no password)
python3 scripts/admin.py create-superuser --email owner@example.com --yes

# 2. a token for the CRM: only the scopes it needs, 90 days, only from the CRM server's address
python3 scripts/admin.py create-token --email owner@example.com --name CRM \
    --scopes venues:read,plans:write,usage:read --expires-days 90 --ip 203.0.113.10 --yes
```

The second command prints the token **once**, with a warning. Copy it straight into the CRM's **secret store** (an
environment variable or vault of the CRM server). It cannot be shown again; if you lose it, revoke it and make a new one.

Other commands:

| Command | What it does |
|---|---|
| `list-users` | admins, role, state, number of live tokens |
| `list-tokens [--json]` | id, name, owner, state (live, expired, revoked), scopes, expiry, last use, allowlist; never the token |
| `revoke-token ID --yes` | the token stops working at once |
| `disable-user --email EMAIL --yes` | the admin is disabled and every token it has is revoked |
| `create-support --email EMAIL --yes` | a read-only admin (scopes `venues:read`, `usage:read`, `audit:read` only) |
| `add-webhook --url https://crm.example.com/kronvenue/hooks [--events a,b] --yes` | register a CRM endpoint; prints its signing secret once |
| `list-webhooks`, `remove-webhook ID --yes` | endpoints with pending / delivered / dead counts; stop one |
| `grant VENUE --months N --yes`, `revoke VENUE --yes`, `list` | the Brand plan by hand (audited with source `cli`, and they send the CRM webhooks too) |

**Rotation** (every 90 days, or at once if a token may have leaked): create a new token, put it in the CRM's secret
store, check the CRM works (`GET /api/admin/v1/me`), then `revoke-token OLD_ID --yes`.

### Scopes

| Scope | Allows |
|---|---|
| `venues:read` | `GET /venues`, `GET /venues/{id}`, `GET /plans/expiring` |
| `plans:write` | `POST` and `DELETE /venues/{id}/plan` (superuser only) |
| `usage:read` | `GET /usage` |
| `audit:read` | `GET /audit` |
| `webhooks:manage` | `GET`, `POST /webhooks`, `DELETE /webhooks/{id}` (superuser only) |
| `content:write` | the editor pages `/admin/articles` (approve, unpublish, reject guide articles) and `/admin/partners` (partner products: hide, show, add a GetYourGuide / Civitatis link, clicks per day) (superuser only) |

`GET /me` works with any valid token.

A token for the editor pages only:

```sh
python3 scripts/admin.py create-token --email owner@example.com --name Editor --scopes content:write --expires-days 7 --yes
```

## 3. Calling the API (any HTTP client, any CRM)

- Base URL: `https://kronvenue.example.com/api/admin/v1` (your site). HTTPS only in production.
- Every request: header `Authorization: Bearer <token>`. JSON bodies need `Content-Type: application/json`.
- Answers are JSON (UTF-8). Money is integer **bani** (1 RON = 100 bani). Dates are `YYYY-MM-DD` (Romanian calendar
  days for the plan); times are ISO 8601 UTC.
- Errors have the same shape as the rest of the KronVenue API: `{"error": "<code>", "message": "<text>"}`, plus
  `"field"` naming the refused input on a `400`. Add `?lang=en` (or `lang=ro`, the default) for the message language.

| Status | `error` | When |
|---|---|---|
| 400 | `bad_input`, `bad_json` | an invalid or unknown parameter or field (`field` says which) |
| 401 | `unauthorized` | no token, or a token that is unknown, expired, revoked, of a disabled admin or used from an address not in its allowlist |
| 403 | `forbidden` | a valid token without the scope (or a support user on a write) |
| 404 | `not_found` | unknown venue or webhook, or an unknown route |
| 405 | `method_not_allowed` | wrong method |
| 409 | `idempotency_conflict`, `plan_conflict`, `too_many_webhooks` | see the plan call and webhooks |
| 415 | `unsupported_media_type` | a body without `Content-Type: application/json` |
| 429 | `rate_limited` | too many failed tokens from this IP (10 per 10 minutes) or too many calls with this token (120 per minute); wait `Retry-After` seconds |

Lists take `page` (from 1) and `per_page` (1 to 100, default 25) and answer `page`, `per_page`, `total`, `has_more`.
Unknown query parameters are refused (400), so a typo never silently widens a search.

In the examples, the token comes from the CRM's secret store as the environment variable `KV_ADMIN_TOKEN`:

```sh
export KV=https://kronvenue.example.com/api/admin/v1
curl -sS "$KV/me" -H "Authorization: Bearer $KV_ADMIN_TOKEN"
```

### GET /me

Who the token is: `{"source": "token", "role": "superuser", "scopes": [...], "admin_id", "token_id", "token_name",
"email", "legacy_env_token": false, "brand_plan_monthly_bani": 10000, "max_months": 36}`. Use it to test a new token.

### GET /venues (scope venues:read)

```sh
curl -sS "$KV/venues?q=brasov&plan=active&page=1&per_page=25" -H "Authorization: Bearer $KV_ADMIN_TOKEN"
```

Query: `q` (matches the name, the owner email, the city, the CUI digits or the exact venue id; case and Romanian
diacritics are ignored), or the narrower `name`, `email`, `cui`, `city`; `plan` = `basic` | `brand` | `active` |
`expired`; `onboarding` = `draft` | `profile_done` | `payout_linked` | `active`. Newest venues first.
Answer: `{"venues": [{"venue_id", "name", "owner_email", "city", "company_tax_id", "onboarding", "created_at",
"plan": {"plan", "active", "expired", "brand_until"}}], "page", "per_page", "total", "has_more"}`.

### GET /venues/{id} (scope venues:read)

```sh
curl -sS "$KV/venues/1b0c1a52-0000-4000-8000-000000000001" -H "Authorization: Bearer $KV_ADMIN_TOKEN"
```

Answer: `venue` (profile: name, owner email, address, city, capacity, CUI, onboarding state, created, `payout_linked`
true/false, free events used and left), `site` (`slug`, `url`, or null), `plan`, `events` (`total`, `published`,
`draft`, `cancelled`, `upcoming`), `tickets` (`sold`, `scanned`), `this_month` (the fees of the current calendar
month, UTC, like the venue's dashboard: `events_published`, `tickets_sold`, `billable_tickets`, `gross_bani`,
`buyer_fees_bani`, `commission_bani`, `flat_fees_bani`, `total_due_bani` = commission + flat fees). **No buyer personal
data** is ever returned by the admin API: counts and sums only.

### POST /venues/{id}/plan (scope plans:write): grant or extend the Brand plan

A **required** `Idempotency-Key` header (8 to 128 characters: letters, digits, `_ . : -`): generate one per click in
the CRM (a UUID is fine) and send the same key again if you retry. The same key with the same request answers the
first result again (header `Idempotent-Replayed: true`) and changes nothing; the same key with a different request is
`409 idempotency_conflict`.

```sh
# add 3 months (an active plan is extended from its last day; otherwise it starts today)
curl -sS -X POST "$KV/venues/1b0c1a52-0000-4000-8000-000000000001/plan" \
  -H "Authorization: Bearer $KV_ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: crm-order-000123" \
  -d '{"plan": "brand", "months": 3, "note": "CRM order 000123"}'

# or: active up to and including a given day
curl -sS -X POST "$KV/venues/1b0c1a52-0000-4000-8000-000000000001/plan" \
  -H "Authorization: Bearer $KV_ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: crm-order-000124" \
  -d '{"plan": "brand", "until": "2027-12-31"}'
```

Body: `plan` must be `"brand"`; exactly one of `months` (1 to 36) or `until` (a date from today up to 10 years ahead;
for an active plan it must be after its current last day, else `409 plan_conflict`: to shorten a plan, revoke it and
grant again); optional `note` (at most 200 characters, internal, no personal data). Unknown fields are refused.

Month arithmetic: the plan's days are Romanian calendar days and `brand_until` is the **last active day**. Granting
N months from day D ends on (D + N months) - 1 day; the day of month is clamped to the month's length, so a plan that
starts on 31 January for 1 month ends on 27 February (28 in a leap year) and extending a plan whose last day is
30 January 2032 by 1 month ends on 28 February 2032. The answer gives the exact date: always show the CRM user `plan.brand_until`.

Answer `200`: `{"venue_id", "action": "granted" | "extended", "plan": {...after}, "previous": {...before}, "months",
"until"}`.

### DELETE /venues/{id}/plan (scope plans:write): revoke

```sh
curl -sS -X DELETE "$KV/venues/1b0c1a52-0000-4000-8000-000000000001/plan" \
  -H "Authorization: Bearer $KV_ADMIN_TOKEN" -H "Idempotency-Key: crm-cancel-000125"
```

The venue is on the Basic plan from now on (the KronVenue look); its colours, logo and domain stay saved and come back
with the next grant. `Idempotency-Key` is optional here. Answer: `{"venue_id", "action": "revoked" | "unchanged",
"plan", "previous"}`.

### GET /plans/expiring?days=N (scope venues:read)

Active Brand plans whose last day is within N days (1 to 365, default 30), soonest first:
`{"today", "days", "venues": [{"venue_id", "name", "owner_email", "city", "brand_until", "days_left"}]}`
(`days_left` 0 = today is the last day).

### GET /usage?month=YYYY-MM (scope usage:read)

Per venue with activity in that calendar month (UTC; default the current month), most owed first:
`events_published`, `tickets_sold` (paid tickets, door sales included), `billable_tickets` (paid tickets of
non-trial events), `gross_bani`, `buyer_fees_bani`, `commission_bani`, `flat_fees_bani`, `total_due_bani`
(commission + flat fees: what the venue owes); `totals` for all venues; paginated.

```sh
curl -sS "$KV/usage?month=2026-11&per_page=100" -H "Authorization: Bearer $KV_ADMIN_TOKEN"
```

### GET /export/invoices.csv and /export/orders.csv (scope usage:read)

The accountant's monthly files (`kronvenue/accounting.py`), also behind the "Export for the accountant" card on `/admin`.
`?month=YYYY-MM` is a **Romanian** calendar month (Europe/Bucharest); without it, the current month. CSV in UTF-8 with a
BOM, `;` between fields, CRLF, amounts in RON with a decimal comma: they open as they are in a Romanian Excel. Text cells
that a spreadsheet could run as a formula get a leading apostrophe.

- `invoices.csv` (`kronvenue-facturare-YYYY-MM.csv`): one row per venue with a sale, a refund or the Brand plan in the
  month. Venue name, CUI, address, city, owner e-mail; online orders, tickets, value, processing fees and commission
  (KronVenue's part, withheld by Stripe); door tickets, value and commission (invoiced, paid by bank transfer); the Brand
  plan (100 RON when the plan was active on any day of the month); credits for refunds made in the month (negative);
  then the net withheld through Stripe, what to collect by transfer, and KronVenue's total.
- `orders.csv` (`kronvenue-comenzi-YYYY-MM.csv`): every ticket sale PAID in the month and every refund MADE in it (amounts
  negative), online and at the door: date (Romanian time), kind, channel, payment method, venue, event, the order's
  opaque reference (never its id, which opens the tickets), the payment reference (`pi_...` or the door sale number),
  tickets, value, processing fee, commission, free-trial flag.

A sale stays in the month it was paid in whatever happens to it later, and a refund is its own line in its own month, so
an exported month never changes. No buyer data (names, e-mails, phones) is in either file. The legal company name is not
collected at sign-up: look it up by CUI.

```sh
curl -sS -o facturare.csv "$KV/export/invoices.csv?month=2026-11" -H "Authorization: Bearer $KV_ADMIN_TOKEN"
```

### GET /payment-issues (scope usage:read)

Second payments on orders that were already paid: the payment webhook brought a **new** event (`psp_event_id`) with a
payment reference (`psp_ref`) other than the order's own, so the buyer was charged twice. The order and its tickets do
not change; the payment is recorded **once** (a replay of the same event, or another event for the same `psp_ref`,
adds nothing), whatever its amount, as kind `duplicate_payment` with status `open`. The venue sees the open ones on its
dashboard, each with two buttons (`kronvenue/ext_payissues.py`): "Refund the second payment" gives that payment back
whole at the provider (Stripe: its own payment intent, with its application fee) and e-mails the buyer; "Mark as resolved"
closes it when the money was settled another way. Either way the issue becomes `resolved`, what was done is kept in
`payment_issue_actions` (`migrations/018_payment_issue_actions.sql`), and the first payment and the tickets stand.
Nothing is refunded automatically.

```sh
curl -sS "$KV/payment-issues?status=open&page=1&per_page=25" -H "Authorization: Bearer $KV_ADMIN_TOKEN"
```

Query: `status` = `open` (default) | `resolved` | `all`; `venue` (a venue id); `page`, `per_page`. Newest first.
Answer: `{"status", "open" (open issues in the filter's venues), "issues": [{"id", "kind", "status", "created_at",
"order_id", "event_id", "event_title", "venue_id", "venue_name", "psp_event_id", "psp_ref" (the second payment: refund
this one), "first_psp_ref" (the payment that paid the order), "amount_bani" (what the provider said it collected; null
if it did not say), "order_total_bani"}], "page", "per_page", "total", "has_more"}`. No buyer personal data. Audited as
`payment_issues.read`.

### GET /audit (scope audit:read)

Newest first, paginated, optional filters `action` (for example `plan.grant`), `source` (`token`, `env-token`, `cli`)
and `target` (a venue id). Each entry: `id`, `at`, `source`, `action`, `target`, `details`, `admin_id`,
`admin_email`, `token_id`, `token_name`.

### Webhook endpoints over the API (scope webhooks:manage)

`GET /webhooks` lists them; `POST /webhooks` with `{"url": "https://crm.example.com/kronvenue/hooks", "events":
["plan.granted", "plan.expiring"]}` (events optional, default all) answers `201` with `secret` **once**;
`DELETE /webhooks/{id}` stops one. At most 10 active endpoints.

### Generic description for a CRM integration

| CRM action | Request | Success | Show the user |
|---|---|---|---|
| Find the client's venue | `GET /venues?email=<client email>` or `?cui=<CUI>` | 200, `venues[]` | name, city, `plan` |
| Client card | `GET /venues/{venue_id}` | 200 | plan and `brand_until`, onboarding, events, tickets, `this_month.total_due_bani` |
| "Activate plan" button | `POST /venues/{venue_id}/plan`, body `{"plan":"brand","months":N}`, header `Idempotency-Key: <new UUID per click>` | 200 | `plan.brand_until` |
| "Cancel plan" button | `DELETE /venues/{venue_id}/plan` | 200 | `action` |
| Renewals list | `GET /plans/expiring?days=14` | 200 | `venues[]` |
| Monthly invoice data | `GET /usage?month=YYYY-MM` | 200 | per venue `total_due_bani` |

Retry rule: retry a request that timed out or got a `5xx` or `429` (after `Retry-After`) **with the same
Idempotency-Key**; do not retry a `4xx` other than `429`. On `401`, the token is gone or blocked: alert a human.

## 4. Webhooks to the CRM

Register an endpoint with `scripts/admin.py add-webhook ... --yes` (needs `TICKET_MASTER_SECRET` in the environment) or
`POST /webhooks`, and put the printed **signing secret** (`whsec_...`) in the CRM's secret store.

Events:

| Event | When | `data` |
|---|---|---|
| `venue.created` | a venue signed up | `venue_id`, `name`, `city`, `owner_email`, `onboarding`, `created_at` |
| `venue.activated` | its onboarding is complete (profile and payout account) | same |
| `plan.granted` | the Brand plan was given to a venue without an active plan | `venue_id`, `name`, `city`, `plan`, `brand_until`, `previous_until`, `months`, `source` (`api` or `cli`) |
| `plan.extended` | an active plan was extended | same |
| `plan.revoked` | the plan was revoked | same (`brand_until` null) |
| `plan.expiring` | 7 days and again 1 day before the last day (`scripts/notify.py`) | `venue_id`, `name`, `city`, `brand_until`, `days_left`, `notice_days` |

Request: `POST` to your URL, body `{"id": "<event uuid>", "type": "<event>", "created_at": "<ISO UTC>", "data": {...}}`,
headers `Content-Type: application/json`, `KronVenue-Event`, `KronVenue-Event-Id` (the same for every retry: use it to
ignore duplicates), `KronVenue-Delivery`, and `KronVenue-Signature: t=<unix seconds>,v1=<hex>`. Answer any `2xx`
within 10 seconds; anything else (redirects included: they are never followed) is retried after 1, 2, 4, 8 ...
minutes (at most 6 hours apart). After 8 failed attempts the delivery is **dead** (kept in `webhook_outbox`, counted
by `list-webhooks`).

### Verifying a webhook (do it for every request)

1. Read the **raw body bytes** (before any JSON parsing).
2. From `KronVenue-Signature` take `t` and every `v1`.
3. Refuse if `|now - t| > 300` seconds (replay window).
4. Compute `HMAC-SHA256(key = the signing secret as UTF-8, message = "<t>." + raw body)` as lower-case hex.
5. Accept only if it equals one of the `v1` values, compared in **constant time**. Then de-duplicate by `KronVenue-Event-Id`.

Pseudo-code:

```
header  = request.headers["KronVenue-Signature"]
parts   = split header on ","  ->  t = value of "t",  sigs = all values of "v1"
if t is missing or sigs is empty:              reject 400
if abs(now_unix_seconds() - t) > 300:          reject 400
expected = hex(hmac_sha256(secret_utf8, ascii(t) + "." + raw_body_bytes))
if not any(constant_time_equal(expected, s) for s in sigs):   reject 401
if seen_before(request.headers["KronVenue-Event-Id"]):         answer 200 and stop
handle(json_parse(raw_body)); answer 200
```

Python (standard library):

```python
import hashlib, hmac, time

def verify_kronvenue(secret: str, header: str, raw_body: bytes, tolerance: int = 300) -> bool:
    ts, sigs = None, []
    for part in (header or "").split(","):
        key, _, value = part.strip().partition("=")
        if key == "t" and value.isdigit():
            ts = int(value)
        elif key == "v1":
            sigs.append(value)
    if ts is None or not sigs or abs(time.time() - ts) > tolerance:
        return False
    expected = hmac.new(secret.encode(), str(ts).encode() + b"." + raw_body, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, s) for s in sigs)
```

(`kronvenue.admin_webhooks.verify` is the same function; `tests/test_admin.py` signs and verifies with both.)

### The two scheduled jobs

On a server installed with the kit (`deploy/setup.sh`, `docs/DEPLOY.md`) both already run as systemd timers:
`kronvenue-webhooks.timer` every minute and `kronvenue-notify.timer` at 06:05. Without the kit, the cron lines are:

```
# every minute: send what is due
* * * * *  cd /srv/kronvenue && set -a && . /etc/kronvenue/env && set +a && python3 scripts/deliver_webhooks.py
# every morning: plan.expiring notices, missed venue events, old idempotency records
5 6 * * *  cd /srv/kronvenue && set -a && . /etc/kronvenue/env && set +a && python3 scripts/notify.py
```

`/etc/kronvenue/env` is the app's environment file (`KRONVENUE_DB`, `TICKET_MASTER_SECRET`); keep it readable by the
app's user only, and never write the secret into the crontab itself.

### What the delivery guards against (SSRF)

The URL must be `https`, without a user name or password, and must not name `localhost`, a `.local`/`.internal`-style
name or an IP that is private, loopback, link-local (`169.254.169.254`, the cloud metadata address), CGNAT, multicast,
reserved or unspecified (IPv6 too, including `::1`, `fc00::/7`, IPv4-mapped forms); numeric host forms such as
`2130706433` are refused. At every delivery the name is resolved again, **every** address must be public, and the
connection goes to the address that was checked (so DNS rebinding cannot swap it); redirects are never followed.
The signing secret is derived from `TICKET_MASTER_SECRET` and a random per-endpoint value, so the database alone never
holds it. If you ever change `TICKET_MASTER_SECRET`, every webhook secret changes: register the endpoints again.

## 5. The /admin page

`https://kronvenue.example.com/admin`: paste a token once (it stays in that browser tab's `sessionStorage` and is gone
when the tab closes; "Log out" forgets it at once). Venue search, venue details, grant / extend / revoke the Brand plan
with an in-page confirmation, plans that expire soon, and the audit log. It shows only what the token's scopes allow.
Use a short-lived token for the page (for example `--expires-days 7`), not the CRM's token. The page is `noindex` and
loads only its own script (`/static/admin.js`; no inline script, CSP-safe).

## 6. The editor pages and the legacy environment token (KRONVENUE_ADMIN_TOKEN)

`/admin/articles` and `/admin/partners` go through the same gate (`admin_auth.require_admin`) with the scope
`content:write`. Sign in by pasting a `kva_` token into the form: it is checked like an API call (expiry, revocation,
disabled admin, IP allowlist, scope, the failed-token limits; the form adds its own limit of 5 failures per 15 minutes
per IP) and the sign-in is audited (`editor.login`). The session is a cookie (8 hours, `HttpOnly`,
`SameSite=Strict`, `Path=/admin`) that holds the token's **id** and an HMAC keyed from `TICKET_MASTER_SECRET`, never
the token; every request checks the token again, so revoking it (or disabling the admin) ends its sessions at once.
Every form has a CSRF value. Every change is audited (`article.approve`, `article.unpublish`, `article.reject`,
`partner.add`, `partner.hide`, `partner.show`); page views are not. Scripts may send `Authorization: Bearer <token>`
instead of the cookie. A token without `content:write` (or of a support user) gets 403.

The admin API and the editor pages **also** accept the old environment token `KRONVENUE_ADMIN_TOKEN` as a superuser
with every scope; such calls are audited with source `env-token`, and the `/admin` page shows a warning. A session made
with it ends when the variable changes. Replace it: create a superuser token, use it everywhere, then remove
`KRONVENUE_ADMIN_TOKEN` from the environment (an empty or shorter-than-20-characters value is never accepted).

## 7. Security advice

- **Least privilege.** The CRM needs `venues:read,plans:write` (plus `usage:read` for invoices). Give
  `webhooks:manage` and `audit:read` only to a token you use by hand, `content:write` only to the editor's
  short-lived token, and use a `support` user for people who only look.
- **Short expiry and rotation.** 90 days for the CRM, a few days for the `/admin` page; rotate before expiry (create,
  switch, check `GET /me`, revoke the old one). `list-tokens` shows the last use of each token: revoke what is unused.
- **IP allowlist.** Pin the CRM's token to the CRM server's public address (`--ip 203.0.113.10`, repeat for more). If
  the app sits behind a reverse proxy, set `KRONVENUE_TRUST_PROXY=1` so the real client address is used (only when the
  proxy sets `X-Forwarded-For`).
- **Never paste a token or a webhook secret into a chat, an email, a ticket, a document or a screenshot**, and never
  commit it. Keep it in the CRM's secret store only. If it may have leaked: `revoke-token ID --yes` first, questions later.
- **HTTPS only** in production (`KRONVENUE_BASE_URL=https://...`); the token travels in a header on every call.
- **Watch the audit log** (`GET /audit`, or the page): unexpected `plan.grant`, `denied` entries or calls from the
  `env-token` source deserve a look.
- **Verify every webhook** (signature, 5-minute window, de-duplicate by event id) and treat it as a notice: when in
  doubt, ask the API (`GET /venues/{id}`) for the current state.
- Back up the database: admins, tokens (hashes), the audit log and the outbox live there.
