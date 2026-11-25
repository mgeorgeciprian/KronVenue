# KronVenue

Ticketing for small hospitality venues in Romania: ticket pages, a free phone door scanner, a door POS,
reserved seating for small theatres and cinemas, white-label venue sites, and a public API.
Launch city: Brașov. Romanian and English throughout. Python 3.12, standard library only.
SQLite for the MVP, PostgreSQL migrations included (not yet run against Postgres).

## Status: MVP, test mode

Works end to end with a **fake payment provider** (no real money, no real emails sent).
444 automated tests pass. `ARCHITECTURE.md` is the original contract; extensions add to it.

| Area | State |
|---|---|
| Venue onboarding (4-step wizard), free trial, paid events, dashboard | Built and checked in a browser |
| Public event page, checkout (full price incl. fee up front), signed QR tickets | Built and checked in a browser |
| Door scanner (installable web app, works offline, first scan wins) | Built; token check verified in a browser; camera and offline caching not tried on a real phone |
| Reserved seating (layouts, seat map, per-seat prices, no double-sell) | Built and tested; scanner does not show the seat yet |
| Door POS: tickets, merch, concessions, shift report, refunds (`/pos/`) | Built and tested; screen not yet run in a browser; cash off by default |
| White-label venue sites (`/v/<slug>`, custom domains, SEO) | Built and tested; DNS check is a stub, so no custom domain verifies yet |
| Developer docs and OpenAPI (`/developers`, `/api/openapi.json`) | Built; tests execute the documented examples |
| Real payments (Netopia / PayU / Stripe) | **Not built**: provider not chosen, see `docs/payment-provider-quotes.md` |
| Native iOS / Android scanner app | Not built (no mobile toolchain here); the web scanner installs to the home screen |

## Run it

On Windows, plain `python` may be only the Store stub; use the full path if so.

```powershell
python run_dev.py --reset      # http://127.0.0.1:8000  (prints a demo venue API key once)
python -m unittest discover -s tests
```

Pages: `/` home, `/start` wizard, `/e/<id>` event + checkout, `/t/<order>` tickets, `/dashboard` venue (paste the API key),
`/scan/` door scanner, `/pos/` door POS, `/v/<slug>` venue site, `/developers` API docs. Add `?lang=en` or `?lang=ro`.
Emails go to `kronvenue-outbox/`, never sent. Production: `gunicorn kronvenue.api:application` with `TICKET_MASTER_SECRET` set.

## Pricing rules (`kronvenue/pricing.py`)

- First 2 events per venue are free (up to 100 tickets each), no commission.
- After that a flat fee per event: EUR 10 for a small event, EUR 20 for a big one (big = more than 150 tickets; confirm this cut-off).
- Commission paid by the venue, by tickets sold in the calendar month, each band applied only to the tickets inside it:
  1-300: 3.0% (min 0.40 RON) · 301-1,000: 2.5% (min 0.35) · 1,001-3,000: 2.0% (min 0.30) · over 3,000: 1.5% (min 0.25).
- Online buyers pay a processing fee of 2% + 1.20 RON per order, shown in the price from the first screen. Door (POS) sales carry no buyer fee.
- All money is integer bani. No floats.

## Layout

| Path | What it is |
|---|---|
| `kronvenue/pricing.py`, `tokens.py` | Money rules; signed ticket QR tokens |
| `kronvenue/engine.py`, `db.py` | Business logic and SQLite schema |
| `kronvenue/api.py`, `pages.py`, `i18n.py` | WSGI app, HTML pages, RO/EN strings (extensions register their own texts) |
| `kronvenue/ext_seating.py`, `ext_pos.py`, `ext_sites.py`, `ext_apidocs.py` | Extensions loaded by `App._load_extensions` |
| `kronvenue/payments.py` | Provider-neutral payment interface + fake provider |
| `kronvenue/web/` | Static files: shared (`static`), scanner (`scan`), POS (`pos`), venue sites (`sites`) |
| `migrations/` | PostgreSQL schema: 001 base, 002 engine, 003 seating (POS and site tables still live in their modules) |
| `docs/` | `payment-provider-quotes.md`, `DESIGN.md` |
| `tests/` | Unit, API, concurrency, security (QA) and contract tests |

## Known gaps

- **Real payments and fee collection.** Fees are displayed but never collected; card payment at the door only works with the fake provider.
- **Double payment:** a second payment on an already-paid order is ignored and no refund record is made.
- **Abuse limits** are in memory per process; rotating emails or IPs can still hoard holds (needs email verification or a captcha).
- **Door code is 6 digits** and unlocks the event key; no way yet to rotate `key_version` for a lost phone. API keys never rotate.
- **Offline scanners** can admit the same ticket twice until they sync; conflicts show afterwards.
- **API:** no outbound webhooks, no list/edit/refund calls, no pagination, checkout limit is per IP, scanner sync body limit ~680 scans.
- A ticket already scanned keeps its place after a POS refund. Removing the KronVenue footer on venue sites is open to every venue (should be a paid plan).
- Invite tokens travel in the query string. No SRI hashes on the two cdnjs scripts.
- PostgreSQL migrations for POS and site tables are missing.
- Not tried on real devices: scanner camera, offline caching, POS screen.
