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
| Reserved seating (layouts, seat map, per-seat prices, no double-sell) | Built and tested. The venue designs its hall at `/hall/<event id>` (the scanner shows row, seat and VIP / wheelchair on every result, offline too); checked in a browser, not on a real phone |
| Door POS: tickets, merch, concessions, shift report, refunds (`/pos/`) | Built and tested; screen not yet run in a browser; cash off by default. Sells the merch variants of the bundles catalogue from the same stock as online |
| Merch with sizes, bundles (family, ticket + T-shirt, vinyl / CD, stationery, popcorn + drink, free drink on a dance night) and vouchers with QR (`/settings`, `/station/`) | Built and tested; settings, buyer picker, ticket page and station page checked in a browser (camera not available there); not on a real phone. Not for events with reserved seating |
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

Pages: `/` home, `/start` wizard, `/e/<id>` event + checkout, `/t/<order>` tickets, `/dashboard` venue (paste the API key), `/hall/<event id>` hall designer,
`/settings` merch, bundles and stations, `/scan/` door scanner, `/station/` bar and merch-table redeem page, `/pos/` door POS, `/v/<slug>` venue site, `/developers` API docs. Add `?lang=en` or `?lang=ro`.
Emails go to `kronvenue-outbox/`, never sent. Production: `gunicorn kronvenue.api:application` with `TICKET_MASTER_SECRET` set.

## Pricing rules (`kronvenue/pricing.py`)

- First 2 events per venue are free (up to 100 tickets each), no commission.
- After that a flat fee per event: EUR 10 for a small event, EUR 20 for a big one (big = more than 150 tickets; confirm this cut-off).
- Commission paid by the venue, by tickets sold in the calendar month, each band applied only to the tickets inside it:
  1-300: 3.0% (min 0.40 RON) · 301-1,000: 2.5% (min 0.35) · 1,001-3,000: 2.0% (min 0.30) · over 3,000: 1.5% (min 0.25).
- Online buyers pay a processing fee of 2% + 1.20 RON per order, shown in the price from the first screen. Door (POS) sales carry no buyer fee.
- Bundles: the buyer pays the bundle price the venue set. The commission applies only to the TICKET PART (`ticket_value_bani`, default = price minus the items, never below 0 or above the price) split over the bundle's tickets; merch and consumption carry none. The buyer fee is computed on the whole amount charged. Every ticket counts toward the monthly bands.
- All money is integer bani. No floats.

## Layout

| Path | What it is |
|---|---|
| `kronvenue/pricing.py`, `tokens.py` | Money rules; signed ticket QR tokens |
| `kronvenue/engine.py`, `db.py` | Business logic and SQLite schema |
| `kronvenue/api.py`, `pages.py`, `i18n.py` | WSGI app, HTML pages, RO/EN strings (extensions register their own texts) |
| `kronvenue/ext_seating.py`, `ext_pos.py`, `ext_sites.py`, `ext_apidocs.py`, `ext_wallet.py` | Extensions loaded by `App._load_extensions` (`ext_wallet`: Add to Apple/Google Wallet and calendar, see `docs/WALLET.md`) |
| `kronvenue/ext_hall.py` | Hall designer for seated events: page `/hall/<event id>`, `POST /api/layout/preview` (the generator's seats, not saved, rate limited per venue key), `GET /api/venues/me/halls`. Browser parts: `hall.js`, `hall.css`. Hand edits (`overrides`: a seat's type, or removed) and the stage text are kept with the layout by `ext_seating.py`; a hall over the free-trial limit can be published as a paid event (`POST /api/events/{id}/publish` with `{"paid": true}`) |
| `kronvenue/bundles_core.py`, `ext_bundles.py`, `ext_stations.py`, `bundles_text.py` | Merch items with variants (stock per size or format; NULL = unlimited, never negative: one conditional UPDATE inside the checkout transaction, put back when a hold expires or an order is cancelled, voided or refunded), bundles (tickets + items + perks, fixed price, optional stock cap, sale window, per event or all events), `order_lines` (snapshots), and vouchers (one QR per perk unit and per merch unit; the token is signed with a key derived from the master secret with the tag `voucher`, so a ticket never verifies as a voucher). `bundles_core.py` holds the rules and plugs into `Engine.reserve(..., lines=...)` through `Engine.lines`; `ext_bundles.py` is the settings API (`/api/merch/*`, `/api/bundles/*`), the buyer data (`/api/public/events/{id}/bundles`, `.../bundle-quote`), checkout with `lines` and the ticket-page section; `ext_stations.py` has stations (6-digit code as a keyed hash, rate limited, revocable, 12 h sessions), `POST /api/station/redeem` (ONLINE ONLY; accepted / already_redeemed / forged / wrong_station / void / event_over; one conditional UPDATE) and the per-station log. Browser parts: `bundles.js` (picker, preview), `settings.js`, `bundlesdash.js` (pack list on the dashboard), `bundles.css`, `web/station/` (the redeem page) |
| `kronvenue/ext_posters.py` | Event poster and up to 6 images per event: upload API, parser that checks and cleans JPEG/PNG/WebP, `/media/e/<event>/<image>`. Files live in `KRONVENUE_MEDIA_DIR` (default `./kronvenue-media`, back it up with the database); browser parts are `gallery.js` (lightbox) and `imagemgr.js` (dashboard manager) |
| `kronvenue/validation.py`, `buyer.py`, `ext_buyer.py` | Buyer details. `validation.py`: pure rules for email (with typo suggestions), Romanian and international phone (E.164), name, event dates (ISO 8601, naive = Europe/Bucharest, future, at most 730 days) and date of birth; every refusal is a `ValidationError` with a stable `code`. `buyer.py`: what checkout needs (name, email, phone; the phone can be turned off per event with `require_phone`) and the RO/EN texts (`buyer.*`). `ext_buyer.py`: `GET /api/events/{id}/attendees`, venue key only, personal data. The browser has the same rules in `web/static/validate.js` (shared cases: `tests/validation_vectors.json`) |
| `kronvenue/payments.py` | Provider-neutral payment interface + fake provider |
| `kronvenue/web/` | Static files: shared (`static`), scanner (`scan`), POS (`pos`), venue sites (`sites`) |
| `migrations/` | PostgreSQL schema: 001 base, 002 engine, 003 seating, 004 buyer details, 005 bundles, merch and stations (POS and site tables still live in their modules). An older SQLite file gets the new columns by itself (`db.upgrade`) |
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
- **Buyer details are checked, not verified:** an email is not confirmed and a phone gets no SMS code, so a well-formed fake still passes. Name, email and phone are personal data (GDPR): only the venue's attendee list shows them; there is no retention or erasure job yet. Date rules treat a start time without an offset as Romanian time; the browser reads it on the device's clock.
- **Bundles and vouchers:** not for events with reserved seating (a clear error); an order must contain at least one ticket (no merch-only orders); a stand-alone add-on is offered at every event of the venue; a voucher is shared by sharing the ticket page (by design, said on the page); a voucher is good until 18 hours after the event starts (events have no stored end); stations need internet (no offline redeem); no OpenAPI entries yet (the modules are listed in `tests/test_apidocs.py` with a reason); the email lists no vouchers, the ticket page does.
- PostgreSQL migrations for POS and site tables are missing.
- Not tried on real devices: scanner camera, offline caching, POS screen.
