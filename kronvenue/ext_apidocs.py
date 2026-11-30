"""Developer documentation for integrators (extension module, see App.EXTENSIONS in api.py).

Routes added:
  GET /api/openapi.json   OpenAPI 3.1 document of the public integrator surface (English, built from Python data)
  GET /developers         server-rendered, bilingual (RO/EN) documentation page
  GET /developers/docs.css, /developers/docs.js   the page's own stylesheet and a small copy-button script
                          (the CSP allows only 'self', so they are served from here instead of inline)

Single source of truth: the OpenAPI examples, the quick-start answers on the page and the curl commands are all built
from the `Examples` class and the constants below; numbers come from pricing.py, engine.py and api.py (never typed
twice). tests/test_apidocs.py runs the documented curl flow and the Python example against the real WSGI app,
validates every answer against the OpenAPI schemas, and fails when a route or field changes without the docs.

Nothing here reads the database or prints a secret: every id, key and token in an example is an obvious fake.
"""
from __future__ import annotations

import json
import re
from datetime import timedelta

from . import api, buyer, engine, i18n, pages, pricing

try:  # reserved seating is an optional extension: its part of the docs exists only when the app really serves it
    from . import ext_seating
except ImportError as _e:
    if _e.name != "kronvenue.ext_seating":
        raise
    ext_seating = None

API_VERSION = "1.0.0"
ISO_FMT = "%Y-%m-%dT%H:%M:%S.%fZ"      # how the engine writes timestamps (engine._iso)
ISO_IN_FMT = "%Y-%m-%dT%H:%M:%SZ"      # a shorter form that is also accepted on input

# Validation limits that engine.py/api.py apply with inline literals (there is no constant to import). They are
# probed against the real behaviour by tests/test_apidocs.py (BoundaryProbes), so a change there fails a test here.
CAPACITY_MAX = 5000
PRICE_MAX_BANI = 100_000_000
TITLE_MAX = 200
NAME_MAX = 200
ADDRESS_MAX = 300
CITY_MAX = 100
TAX_ID_MAX = 32
ACCOUNT_MAX = 128
EMAIL_MAX = 254
SHORT_FIELD_MAX = 128       # invite token, scanner token, device_id, scanned_at
SYNC_MAX = 1000             # scans per sync call (api.api_scanner_sync)


def sync_practical_limit() -> int:
    """How many realistic scans (43-character token, millisecond timestamp) fit in one request body. The body limit
    (api.MAX_BODY) bites long before SYNC_MAX does; the tests send exactly this many and one batch of SYNC_MAX."""
    entry = len(json.dumps({"token": "A" * 43, "scanned_at": "2030-03-10T12:00:00.000Z"}, separators=(",", ":"))) + 1
    return (api.MAX_BODY - 64) // entry // 10 * 10


_m = re.search(r"\{(\d+),(\d+)\}", api.IDEM_RE.pattern)
IDEM_MIN, IDEM_MAX = (int(_m.group(1)), int(_m.group(2))) if _m else (8, 128)

# --------------------------------------------------------------------------- the operations (one table for the
# OpenAPI paths and the endpoint reference on the page). auth: none | venue | session | signature | test
BASE_OPS = [
    ("createVenue", "POST", "/api/venues", "none"),
    ("getVenue", "GET", "/api/venues/me", "venue"),
    ("replaceVenueKey", "POST", "/api/venues/me/api-key", "venue"),
    ("saveProfile", "PUT", "/api/venues/me/profile", "venue"),
    ("linkPayout", "POST", "/api/venues/me/payout", "venue"),
    ("getDashboard", "GET", "/api/venues/me/dashboard", "venue"),
    ("createEvent", "POST", "/api/events", "venue"),
    ("publishEvent", "POST", "/api/events/{event_id}/publish", "venue"),
    ("createDoorCode", "POST", "/api/events/{event_id}/door-code", "venue"),
    ("listPublicEvents", "GET", "/api/public/events", "none"),
    ("getPublicEvent", "GET", "/api/public/events/{event_id}", "none"),
    ("createCheckout", "POST", "/api/checkout", "none"),
    ("getOrder", "GET", "/api/orders/{order_id}", "none"),
    ("completeTestPayment", "POST", "/api/test-payments/{order_id}/complete", "test"),
    ("receivePaymentWebhook", "POST", "/api/webhooks/payments", "signature"),
    ("scannerLogin", "POST", "/api/scanner/login", "none"),
    ("scannerManifest", "GET", "/api/scanner/manifest", "session"),
    ("scannerScan", "POST", "/api/scanner/scan", "session"),
    ("scannerSync", "POST", "/api/scanner/sync", "session"),
]
# reserved seating (ext_seating.py); documented only when the app serves these routes
SEAT_OPS = [
    ("createSeatLayout", "POST", "/api/events/{event_id}/layout", "venue"),
    ("getSeatLayout", "GET", "/api/events/{event_id}/layout", "venue"),
    ("deleteSeatLayout", "DELETE", "/api/events/{event_id}/layout", "venue"),
    ("getSeatMap", "GET", "/api/public/events/{event_id}/seats", "none"),
    ("quoteSeats", "GET", "/api/public/events/{event_id}/quote", "none"),
    ("cancelOrder", "POST", "/api/orders/{order_id}/cancel", "none"),
]
OPS = BASE_OPS + SEAT_OPS   # everything this module can document; see ops(app) for what one app gets


def seating_on(app) -> bool:
    """True when the app serves the reserved-seating routes (ext_seating loaded)."""
    if ext_seating is None:
        return False
    return any(m == "POST" and rx.fullmatch("/api/events/x/layout") for m, rx, _h in app.routes)


# Buyer- and integrator-facing routes of other extensions, documented when the app serves them; the last item names the
# module that must answer the path (tests/test_apidocs.py checks it). Their venue-admin routes (settings, editors, member
# lists, the venue-only price preview) are not part of the integrator contract: tests/test_apidocs.py lists why.
EXT_OPS = [
    ("listEventImages", "GET", "/api/public/events/{event_id}/images", "none", "kronvenue.ext_posters"),
    ("listEventBundles", "GET", "/api/public/events/{event_id}/bundles", "none", "kronvenue.ext_bundles"),
    ("quoteBundles", "POST", "/api/public/events/{event_id}/bundle-quote", "none", "kronvenue.ext_bundles"),
    ("listOrderVouchers", "GET", "/api/orders/{order_id}/vouchers", "none", "kronvenue.ext_bundles"),
    ("listEventPrices", "GET", "/api/public/events/{event_id}/prices", "none", "kronvenue.ext_prices"),
    ("quotePrices", "POST", "/api/public/events/{event_id}/price-quote", "none", "kronvenue.ext_prices"),
    ("startMemberCheck", "POST", "/api/public/events/{event_id}/member/start", "none", "kronvenue.ext_members"),
    ("verifyMemberCheck", "POST", "/api/public/events/{event_id}/member/verify", "none", "kronvenue.ext_members"),
    ("getOrderLinks", "GET", "/api/orders/{order_id}/links", "none", "kronvenue.ext_wallet"),
]
# error codes these routes add (code, status, text key, retry key, the operation that brings it)
EXT_ERROR_ROWS = [
    ("age_required", "400", "docs.er_age_required", "docs.er_retry_no", "listEventBundles"),
    ("member_token", "400", "docs.er_member_token", "docs.er_retry_no", "quotePrices"),
    ("code_wrong", "400", "docs.er_code_wrong", "docs.er_retry_no", "verifyMemberCheck"),
    ("code_expired", "400", "docs.er_code_expired", "docs.er_retry_no", "verifyMemberCheck"),
    ("code_attempts", "400", "docs.er_code_attempts", "docs.er_retry_no", "verifyMemberCheck"),
]


def _served_by(app, method: str, path: str) -> str | None:
    """The module of the handler that answers `method path` first (as App.dispatch would), or None."""
    sample = re.sub(r"\{\w+\}", "x", path)
    for m, rx, handler in app.routes:
        if m == method and rx.fullmatch(sample):
            return getattr(handler, "__module__", None)
    return None


def _handler_globals(app, method: str, path: str) -> dict:
    """The module globals of the handler that serves `method path` (its constants, without importing the module)."""
    sample = re.sub(r"\{\w+\}", "x", path)
    for m, rx, handler in app.routes:
        if m == method and rx.fullmatch(sample):
            return getattr(handler, "__func__", handler).__globals__
    return {}


def ext_ops(app) -> list:
    """The EXT_OPS rows this app serves: the module named in the row answers the path."""
    return [op for op in EXT_OPS if _served_by(app, op[1], op[2]) == op[4]]


def ext_served(app) -> set:
    """Operation ids of the served EXT_OPS, plus 'consent' when ext_consent wraps the checkout (its optional fields)."""
    out = {op[0] for op in ext_ops(app)}
    if _served_by(app, "GET", "/api/venues/me/marketing") == "kronvenue.ext_consent":
        out.add("consent")
    return out


def ops(app) -> list:
    return BASE_OPS + (SEAT_OPS if seating_on(app) else []) + [op[:4] for op in ext_ops(app)]


OP_TAG = {
    "createSeatLayout": "Seating", "getSeatLayout": "Seating", "deleteSeatLayout": "Seating",
    "getSeatMap": "Seating", "quoteSeats": "Seating", "cancelOrder": "Orders",
    "createVenue": "Venue", "getVenue": "Venue", "replaceVenueKey": "Venue", "saveProfile": "Venue", "linkPayout": "Venue",
    "getDashboard": "Venue", "createEvent": "Events", "publishEvent": "Events", "createDoorCode": "Events",
    "listPublicEvents": "Public events", "getPublicEvent": "Public events", "createCheckout": "Checkout",
    "getOrder": "Orders", "completeTestPayment": "Test mode", "receivePaymentWebhook": "Webhooks",
    "scannerLogin": "Scanner", "scannerManifest": "Scanner", "scannerScan": "Scanner", "scannerSync": "Scanner",
    "listEventImages": "Public events", "listEventBundles": "Bundles", "quoteBundles": "Bundles",
    "listOrderVouchers": "Orders", "listEventPrices": "Ticket categories", "quotePrices": "Ticket categories",
    "startMemberCheck": "Ticket categories", "verifyMemberCheck": "Ticket categories", "getOrderLinks": "Orders",
}

# --------------------------------------------------------------------------- page texts (Romanian + English)

_EN = {
    # --- shell
    "docs.title": "Developer documentation",
    "docs.h1": "KronVenue ticketing API",
    "docs.lead": "Sell and scan tickets from your own website, POS or app. You use only the ticketing part of "
                 "KronVenue: events, checkout, tickets and the door scanner.",
    "docs.btn_openapi": "OpenAPI 3.1 file (JSON)", "docs.btn_quick": "Quick start",
    "docs.mode_test": "This server is in test mode: payments use a fake provider, no real money moves and no email is "
                      "sent (emails are saved to a folder on the server). Fees are calculated and reported but not "
                      "collected yet.",
    "docs.mode_live": "This server is not in test mode. Payments are real and the test-payment call answers 404.",
    "docs.toc_aria": "On this page",
    "docs.s_overview": "At a glance", "docs.s_quick": "Quick start", "docs.s_auth": "Authentication",
    "docs.s_pricing": "Pricing for integrators", "docs.s_events": "Events and private events",
    "docs.s_checkout": "Checkout, orders and idempotency", "docs.s_tickets": "Tickets",
    "docs.s_webhooks": "Payment webhooks", "docs.s_scanner": "Door scanner", "docs.s_errors": "Errors",
    "docs.s_limits": "Limits and rate limits", "docs.s_sandbox": "Sandbox and test mode",
    "docs.s_security": "Security notes", "docs.s_python": "Python example (standard library only)",
    "docs.s_reference": "Endpoint reference", "docs.s_gaps": "Known limits", "docs.s_seating": "Reserved seating",
    "docs.col_meaning": "Meaning",
    # --- overview
    "docs.ov_base": "Base URL", "docs.ov_format": "Format",
    "docs.ov_format_v": "JSON in and out, UTF-8. Send `Content-Type: application/json` on every call that has a body. "
                        "Body size: at most {kib} KiB. The body must be a JSON object.",
    "docs.ov_auth_v": "Venue calls: the `X-Venue-Key` header. Door scanner calls: `Authorization: Bearer SESSION`. "
                      "Public calls (events, checkout, orders): no credentials.",
    "docs.ov_money": "Money",
    "docs.ov_money_v": "Integer bani (1 RON = 100 bani), never decimals. The currency is always RON.",
    "docs.ov_time": "Dates",
    "docs.ov_time_v": "ISO-8601. Responses are always UTC with a trailing Z, for example "
                      "`2030-06-01T20:00:00.000000Z`. An event start sent without a time zone counts as Romanian "
                      "time (Europe/Bucharest); at most 730 days ahead.",
    "docs.ov_errors": "Errors",
    "docs.ov_errors_v": "Every error is JSON with `error` and `message`. Branch on `error` (a stable code); show "
                        "`message` to people (the text can change).",
    "docs.ov_lang": "Language",
    "docs.ov_lang_v": "Add `?lang=ro` or `?lang=en` to any call (or send `Accept-Language`). Only the text of "
                      "`message` changes.",
    "docs.ov_spec": "Machine-readable contract",
    "docs.ov_spec_v": "The OpenAPI 3.1 file describes every endpoint on this page, with schemas and examples:",
    # --- quick start
    "docs.qs_intro": "{n} calls take you from nothing to a scanned ticket. The commands use `curl` in a POSIX shell "
                     "(bash, zsh, Git Bash, WSL). On PowerShell use the Python example further down. Every command "
                     "and every answer shown here is run against this server's code by an automated test.",
    "docs.qs_answer": "Answer: HTTP {status}",
    "docs.qs_keep": "Keep from the answer:",
    "docs.qs0_h": "0. Set the server address",
    "docs.qs0_p": "Use the address of the server you are testing against. Nothing else is needed: no account and no "
                  "key yet.",
    "docs.qs1_h": "1. Create a venue",
    "docs.qs1_p": "Returns the API key. It is shown once and only its hash is stored: copy `api_key` into `KEY` now "
                  "and keep it on your server. A second venue needs another email.",
    "docs.qs2_h": "2. Save the venue profile",
    "docs.qs2_p": "Name, address, city, capacity (people, 1 to {cap}) and company tax ID. The tax ID must be unique, "
                  "so change it if you run this twice. The venue is now `profile_done`.",
    "docs.qs3_h": "3. Link the payout account",
    "docs.qs3_p": "A test server accepts any text. A live server needs a valid IBAN. With profile and payout done "
                  "the venue is `active` and can publish.",
    "docs.qs4_h": "4. Create the event",
    "docs.qs4_p": "`price_bani` is in bani: 3000 is 30.00 RON, 0 is free. `starts_at` must be in the future and "
                  "`capacity` at most the venue capacity. The event is a draft until you publish it. For "
                  "`visibility` private the answer also holds `invite_token` and `invite_url`, once.",
    "docs.qs5_h": "5. Publish the event",
    "docs.qs5_p": "Your first {n} published paid events are the free trial: no flat fee, no commission, capacity "
                  "capped at {m} tickets. A free-entry event (price 0) never takes a trial slot. Publishing twice is "
                  "safe.",
    "docs.qs6_h": "6. Read the public price",
    "docs.qs6_p": "No key needed. `quotes` is what a buyer pays for 1 to 10 tickets, fee included, so you can show "
                  "the final price before checkout. The list is shortened here.",
    "docs.qs7_h": "7. Start a checkout",
    "docs.qs7_p": "A public call, no key. `idempotency_key` makes a retry safe: the same key with the same buyer details and "
                  "quantity returns the same order. The tickets are held for {min} minutes (`hold_expires_at`). A "
                  "paid event answers with `status` pending and a `payment` object.",
    "docs.qs8_h": "8. Confirm the payment (webhook)",
    "docs.qs8_p": "In production your payment provider calls this endpoint. Here you play the provider: sign the "
                  "exact body bytes with HMAC-SHA256 and send the hex digest in `X-Fake-Signature`. The server must "
                  "be started with the same secret in `KRONVENUE_FAKE_WEBHOOK_SECRET`. No secret? Call "
                  "`POST /api/test-payments/ORDER_ID/complete` instead (test mode only).",
    "docs.qs9_h": "9. Get the tickets",
    "docs.qs9_p": "`tickets` appears once the order is `paid`. Each `token` is what the QR code encodes. Repeat this "
                  "call until `status` is `paid`: KronVenue does not call you back.",
    "docs.qs10_h": "10. At the door: door code and scanner login",
    "docs.qs10_p": "The venue asks for a 6-digit door code per event (a new code replaces the old one and ends its "
                   "scanner sessions). Door staff log in with it and get a session for that one event, valid for "
                   "{h} hours.",
    "docs.qs11_h": "11. Scan a ticket",
    "docs.qs11_p": "The first scan of a ticket is `accepted`. The other results are `duplicate`, `forged`, "
                   "`wrong_event` and `void`.",
    "docs.qs11b_h": "Scan the same ticket on another phone",
    "docs.qs11b_p": "The same ticket shown to a second phone (`device_id` `door-phone-2`): it is already used.",
    # --- authentication
    "docs.au_venue_h": "Venue API key",
    "docs.au_venue_p": "Create a venue with `POST /api/venues` to get the key. Send it as `X-Venue-Key: kv_...` on "
                       "every venue call (profile, payout, events, publish, door code, dashboard). Treat it as an "
                       "opaque string of at most 256 characters. A missing or wrong key gives `401 unauthorized`. "
                       "There is one key per venue and it can do everything the venue can. Replace it with "
                       "`POST /api/venues/me/api-key` (the old one stops working at once).",
    "docs.au_scanner_h": "Scanner session",
    "docs.au_scanner_p": "Door staff trade the event's 6-digit door code for a session at `POST /api/scanner/login`. "
                         "The session is sent as `Authorization: Bearer SESSION`. It is valid for one event only, "
                         "lasts {h} hours and ends as soon as a new door code is generated for that event.",
    "docs.au_public_h": "Public calls",
    "docs.au_public_p": "No credentials: list and read public events, checkout, read an order. The order id is the "
                        "secret that protects the tickets of that order. The payment webhook is protected by a "
                        "signature instead (see the webhook section).",
    "docs.au_fail_p": "Wrong keys and sessions count against a limit per IP address: {n} failures in {min} minutes, "
                      "then `429 rate_limited`.",
    # --- pricing
    "docs.pr_intro": "These numbers are read from the server's pricing rules, so this page always matches the "
                     "server. The API uses integer bani; the tables show RON for reading.",
    "docs.pr_venue_h": "What the venue pays", "docs.pr_buyer_h": "What the buyer pays",
    "docs.pr_col_item": "Item", "docs.pr_col_rule": "Rule", "docs.pr_col_amount": "Amount",
    "docs.pr_trial": "Free trial",
    "docs.pr_trial_v": "The first {n} paid events a venue publishes: no flat fee and no commission. Capacity is capped at "
                       "{m} tickets per event (the publish answer shows the capped number). A free-entry event (price 0) "
                       "costs nothing, never takes a trial slot and is never capped.",
    "docs.pr_flat_small": "Flat fee, small event",
    "docs.pr_flat_small_v": "Per event published after the trial, with a capacity of up to {big_min} tickets.",
    "docs.pr_flat_big": "Flat fee, big event",
    "docs.pr_flat_big_v": "Per event published after the trial, with a capacity of more than {big_min} tickets.",
    "docs.pr_flat_none": "Fee per event",
    "docs.pr_flat_none_v": "No fee: after the trial the venue pays only the commission.",
    "docs.pr_comm_one_v": "Per paid ticket. Free tickets and trial events carry none. It never exceeds the ticket price.",
    "docs.pr_comm_one_amount": "{pct}%, at least {min}",
    "docs.pr_band_all": "Every paid ticket",
    "docs.pr_band_one_h": "Commission rate",
    "docs.pr_example_one_p2": "The venue's commission is {c1} per ticket.",
    "docs.pr_comm": "Commission",
    "docs.pr_comm_v": "Per paid ticket, by how many paid tickets the venue sold in the calendar month. Each band "
                      "applies only to the tickets inside it. Free tickets and trial events carry none. It never "
                      "exceeds the ticket price.",
    "docs.pr_comm_amount": "see bands",
    "docs.pr_band_h": "Commission bands",
    "docs.pr_band_col_tickets": "Tickets sold in the month", "docs.pr_band_col_rate": "Commission",
    "docs.pr_band_col_min": "Minimum per ticket",
    "docs.pr_band_range": "{lo} - {hi}", "docs.pr_band_over": "Over {lo}",
    "docs.pr_by_venue": "set by the venue",
    "docs.pr_buyer_ticket": "Ticket price",
    "docs.pr_buyer_ticket_v": "Set by the venue in `price_bani` (0 to {max} bani).",
    "docs.pr_buyer_fee": "Processing fee",
    "docs.pr_buyer_fee_v": "{pct}% of the ticket subtotal plus {fixed} per order. The fixed part is charged once per "
                           "order, not per ticket. Free orders pay no fee.",
    "docs.pr_fee_amount": "{pct}% + {fixed}",
    "docs.pr_buyer_total": "Total",
    "docs.pr_buyer_total_v": "Subtotal plus fee. It is shown in `quotes` before checkout and in the order. Nothing is "
                             "added at payment.",
    "docs.pr_total_amount": "subtotal + fee",
    "docs.pr_example_h": "Worked example: a ticket of {price}",
    "docs.pr_example_p1": "One ticket: the buyer pays {tot1} ({sub1} ticket + {fee1} fee). Four tickets in one order: "
                          "{tot4} ({sub4} + {fee4}), because the fixed part is charged once.",
    "docs.pr_example_p2": "The venue's commission is {c1} on the first paid ticket of the month and {c301} on ticket "
                          "number 301.",
    "docs.pr_note_collect": "Fees are calculated and shown by `GET /api/venues/me/dashboard` (`commission_bani`, "
                            "`month_total_due_bani`). In this test-mode version they are not collected yet.",
    "docs.pr_note_seats": "Reserved seating: seats can cost different amounts (VIP, wheelchair spaces). The buyer fee "
                          "is computed on the true sum of the seat prices and the commission on the price of each "
                          "seat, with the same bands.",
    "docs.li_seatmap": "Seat map, seat price and cancel calls",
    # --- events
    "docs.ev_life_p": "An event starts as `draft` and becomes `published` with `POST /api/events/ID/publish` (safe to "
                      "repeat). Only public, published, upcoming events are in the public list. There is no call yet "
                      "to delete an event. A venue changes one (title, date, tickets, price while nothing is sold) or "
                      "cancels it in its Dashboard; a cancelled event's page answers `410 event_cancelled`. When KronVenue publishes a new version of the venue "
                      "contract, a venue that accepted an earlier version gets `403 contract_required` from publish "
                      "until it accepts the new one in its Dashboard; events already published keep selling.",
    "docs.ev_cap_p": "`capacity` is at most the venue capacity (1 to {cap}). `remaining` is capacity minus tickets sold "
                     "and held. During the free trial the capacity is lowered to {m} when you publish.",
    "docs.ev_private_h": "Private events",
    "docs.ev_private_p1": "Create the event with `visibility` private. The answer holds `invite_token` and "
                          "`invite_url` once; only a hash is stored, so if you lose them nobody can recover them.",
    "docs.ev_private_p2": "A private event is never in the public list or in any search. Reading it without a token, "
                          "with a wrong token or while it is a draft gives the same `404 not_found` as an event that "
                          "does not exist.",
    "docs.ev_private_p3": "Send the token as the `X-Invite-Token` header when you read the event and as "
                          "`invite_token` in the checkout body. `?invite=TOKEN` also works when reading, but query "
                          "strings end up in server logs, so prefer the header. Wrong tokens are rate limited: {n} "
                          "wrong tries in {min} minutes per IP address and {m} per event, then `429`.",
    # --- checkout
    "docs.co_p1": "`POST /api/checkout` needs `event_id`, the buyer's `name`, `email` and `phone` (the phone is "
                  "optional only for an event with `require_phone` false), `qty` (1 to {max}) and "
                  "`idempotency_key`. A refused name, email or phone answers `400` with its own `error` code "
                  "(`name_invalid`, `email_invalid`, `phone_too_short` ...) and `field`; an email with a likely typo "
                  "also carries a `suggestion`. You never send a price: the server prices the order from the event.",
    "docs.co_idem_h": "Idempotency (`idempotency_key`)",
    "docs.co_idem_p1": "Required. {lo} to {hi} characters: letters, digits and `_ . : -`. It is scoped to one event.",
    "docs.co_idem_p2": "Same key, same email, name, phone and quantity: you get the same order back and nothing new is "
                       "held or charged. Use this to retry after a timeout or a dropped connection.",
    "docs.co_idem_p3": "Same key with a different email, name, phone or quantity: `400 bad_input`. Generate a new random key (a "
                       "UUID is fine) for every new cart and reuse it only to retry that same cart.",
    "docs.co_hold_p": "An order that needs payment holds its tickets for {min} minutes (`hold_expires_at`). If it is "
                      "not paid in time its `status` becomes `expired` and the tickets go back on sale. Free events "
                      "skip payment: the order is `paid` at once and the answer holds the tickets (at most {max} "
                      "tickets per email per event).",
    "docs.co_pay_p": "For a pending order, `payment` tells you how to collect the money: send the buyer to "
                     "`payment.redirect_url` when it exists, otherwise show `payment.instructions`. "
                     "`payment.test_mode` is true on a test server.",
    "docs.co_states_h": "Order status", "docs.co_col_status": "status",
    "docs.st_pending": "Waiting for payment. The tickets are held until `hold_expires_at`.",
    "docs.st_paid": "Paid. `tickets` is present.",
    "docs.st_expired": "Not paid in time and the tickets were released. A payment that still arrives is honoured if "
                       "the tickets are free, otherwise the order becomes `refund_due`.",
    "docs.st_refund_due": "Paid after expiry, when the tickets were already gone. The money must be returned by hand: "
                          "there is no refund call yet. Counted in `refund_due_orders` of the dashboard.",
    "docs.st_refunded": "Refunded: the venue voided the order (for example a point-of-sale refund) and its tickets now "
                        "answer `void` at the door. There is no refund call in this API.",
    "docs.co_seats_p": "For an event with numbered seats add `seats` to the request (see Reserved seating).",
    "docs.co_poll_p": "KronVenue sends no webhooks to you. After checkout, repeat `GET /api/orders/ID` every few "
                      "seconds until it is `paid` or `hold_expires_at` has passed, or let the buyer open `/t/ID`. "
                      "Treat the order id as a secret: anyone who has it can read the tickets.",
    # --- tickets
    "docs.tk_p1": "Tickets exist only in a `paid` order: `tickets` holds `ticket_id`, `token`, `used_at` (null until "
                  "scanned) and `void`. They are in the checkout answer for free events and in "
                  "`GET /api/orders/ID` for every paid order.",
    "docs.tk_p2": "`token` is 43 URL-safe base64 characters without padding: the 16-byte ticket id followed by the "
                  "first 16 bytes of an HMAC-SHA256 made with a key that exists only for that event. Draw it as a QR "
                  "code (any QR library) and also print it as text: the order page `/t/ID` shows both.",
    "docs.tk_p3": "A token is a bearer secret: whoever shows it first at the door gets in. You cannot check it "
                  "without the server or the event key, so do not validate the format yourself; scan it with the "
                  "scanner calls.",
    "docs.tk_p4": "The buyer also gets a confirmation email with the link and the text codes (written to the server's "
                  "outbox folder, and sent only when the server has an SMTP provider configured).",
    # --- webhooks
    "docs.wh_p1": "Payment webhooks are inbound only: your payment provider calls `POST /api/webhooks/payments` when "
                  "a payment succeeds. You normally do not call this endpoint, you configure its URL at the "
                  "provider. KronVenue sends no webhooks to your systems. In the sandbox you play the provider.",
    "docs.wh_sig_h": "Signature",
    "docs.wh_sig_p": "The test provider signs the raw request body with HMAC-SHA256 and sends the lower-case hex "
                     "digest in `X-Fake-Signature`. Compute it over the exact bytes you send, before any parsing. The "
                     "check is constant-time. A missing or wrong signature gives `401 bad_signature` and changes "
                     "nothing. A real provider will use its own header and scheme on the same URL.",
    "docs.wh_fields_h": "Payload", "docs.wh_col_field": "Field", "docs.wh_col_type": "Type",
    "docs.wh_f_psp_event": "Unique id of this provider event, at most 200 characters. Used for idempotency.",
    "docs.wh_f_order": "The `order_id` you got at checkout.",
    "docs.wh_f_psp_ref": "The provider's payment reference, at most 200 characters. Unique per order.",
    "docs.wh_f_paid": "Only `true` confirms the order. `false` is acknowledged and ignored.",
    "docs.wh_f_amount": "What the provider collected. It must equal `total_bani`, otherwise `400 bad_input` and the "
                        "order stays pending.",
    "docs.wh_f_currency": "Optional. Only `RON` is accepted.",
    "docs.wh_idem_h": "Idempotency and retries",
    "docs.wh_idem_p1": "`psp_event_id` is remembered. Sending the same event again answers `200` with `ok` true and "
                       "changes nothing, so the provider may retry as often as it likes. A different event for an "
                       "order that is already paid never changes the order; when its `psp_ref` is not the order's own it "
                       "is a second payment, recorded once as an open payment issue on the venue's dashboard so the "
                       "money can be refunded at the provider.",
    "docs.wh_idem_p2": "Answers: `200` handled (replays and `paid` false too); `400 bad_payload` unreadable body or "
                       "missing fields; `400 bad_input` wrong amount or refunded order; `401 bad_signature`; "
                       "`404 not_found` unknown order. Providers retry on non-2xx answers on their own schedule; "
                       "treat 400 and 404 as permanent and 5xx as temporary.",
    "docs.wh_late_p": "If the hold already expired when the payment arrives, the tickets are issued when there is "
                      "still room. Otherwise the order becomes `refund_due`.",
    # --- scanner
    "docs.sc_p1": "A door app needs three things: the event's door code, a session and tickets to check. All door "
                  "calls are for one event.",
    "docs.sc_s1": "`POST /api/events/ID/door-code` (venue key) makes a new 6-digit door code. It is shown once and "
                  "replaces the previous one; sessions opened with the old code end.",
    "docs.sc_s2": "`POST /api/scanner/login` with `event_id` and `door_code` returns a `session` ({h} hours).",
    "docs.sc_s3": "`GET /api/scanner/manifest` returns the event key and the ticket ids, for offline checking.",
    "docs.sc_s4": "`POST /api/scanner/scan` checks one ticket online. `POST /api/scanner/sync` sends scans collected "
                  "offline: at most {n} per call, and in practice about {k}, because the whole body may not exceed "
                  "{kib} KiB.",
    "docs.sc_res_h": "Scan results", "docs.sc_col_result": "result",
    "docs.sc_r_accepted": "First valid scan of this ticket.",
    "docs.sc_r_duplicate": "Already scanned. `first_scanned_at` says when.",
    "docs.sc_r_forged": "Not a genuine ticket.",
    "docs.sc_r_wrong_event": "Genuine, but for another event.",
    "docs.sc_r_void": "The ticket was cancelled.",
    "docs.sc_p2": "First scan wins, by the `scanned_at` time the phone reports: when an offline phone syncs an "
                  "earlier scan, it becomes the `accepted` one and the later one turns into `duplicate`. A "
                  "`scanned_at` more than {s} seconds ahead of the server counts as now, so a wrong phone clock "
                  "cannot win. Sending the same scan again (same device, ticket and time) is harmless: you get the "
                  "first answer back.",
    "docs.sc_p3": "`device_id` is any label you choose for the phone (at most {dev} characters). Failed logins are "
                  "limited: {n} per {min} minutes per IP address and {m} per event.",
    # --- errors
    "docs.er_p1": "Errors are JSON with two fields, `error` and `message`, and the matching HTTP status. Branch on "
                  "`error`: it is a stable code. `message` is for people and is translated (see `?lang`). Success is "
                  "200, or 201 when something is created (venue, event).",
    "docs.er_col_code": "error", "docs.er_col_http": "HTTP", "docs.er_col_when": "When",
    "docs.er_col_retry": "Retry?",
    "docs.er_bad_input": "A field is missing or has the wrong type or range, a value is already taken (email, tax ID, "
                         "payout account) or a rule failed (for example capacity above the venue's).",
    "docs.er_bad_json": "The body is not valid JSON or not a JSON object.",
    "docs.er_bad_payload": "Webhook body unreadable or fields missing.",
    "docs.er_unauthorized": "Venue key or scanner session missing or wrong.",
    "docs.er_bad_signature": "Webhook signature missing or wrong.",
    "docs.er_forbidden": "Scanner login failed: wrong event or door code.",
    "docs.er_not_found": "Unknown id, another venue's event, or a private event without the right invite token.",
    "docs.er_method": "The path exists, but not for this method. The `Allow` header lists the right ones.",
    "docs.er_not_active": "Not allowed in the current state: the venue has not finished onboarding, the event is not "
                          "published or not on sale, the seat layout can no longer be changed, or a paid order was "
                          "cancelled.",
    "docs.er_seat_taken": "A chosen seat is held or sold. `seats` lists the seat ids that are no longer available; "
                          "nothing was held.",
    "docs.er_sold_out": "Not enough tickets left for the quantity asked.",
    "docs.er_expired": "The event already started (publish or checkout).",
    "docs.er_event_cancelled": "The organiser cancelled the event: no more sales; online buyers are refunded in full.",
    "docs.er_too_large": "The body is larger than {kib} KiB.",
    "docs.er_unsupported": "`Content-Type: application/json` is missing.",
    "docs.er_rate": "Too many calls or failed attempts. Wait the seconds in `Retry-After`.",
    "docs.er_server": "Unexpected server error. Details are never shown.",
    "docs.er_payments": "A paid checkout while no payment provider is configured. Nothing was held.",
    "docs.er_age_required": "The event has an age limit or a line holds an 18+ item, and `age_confirmed` was not `true`. "
                            "`age` says which age to confirm; nothing was held.",
    "docs.er_member_token": "The `member_token` is wrong or expired, or belongs to another venue: check again.",
    "docs.er_code_wrong": "Member check: the code is wrong. `left` says how many tries are left.",
    "docs.er_code_expired": "Member check: the code expired or is unknown. Ask for a new one.",
    "docs.er_code_attempts": "Member check: no tries left for this code. Ask for a new one.",
    "docs.er_retry_no": "No, fix the request", "docs.er_retry_wait": "Yes, after waiting",
    "docs.er_retry_yes": "Yes, same request", "docs.er_retry_seats": "Yes, with other seats",
    "docs.er_email": "The buyer's email is refused (`field` is `email`): missing, malformed, too long, or a throwaway "
                     "domain on a server that blocks those. A likely typo in the domain comes back as `suggestion`.",
    "docs.er_phone": "The phone number is refused (`field` is `phone`): missing on an event that asks for it, letters, a "
                     "wrong length, a prefix that does not exist, or junk such as 0000000000.",
    "docs.er_name": "The buyer's name is refused (`field` is `name`): missing, shorter than 2 or longer than 80 "
                    "characters, or characters a name does not have (digits, `<`, links).",
    "docs.er_date": "The event start is refused (`field` is `starts_at`): missing, not ISO 8601, a date that does not "
                    "exist, in the past, more than 730 days ahead, or outside the years 2000 to 2100.",
    # --- limits
    "docs.li_p1": "Limits count per client IP address, live in the server's memory and reset when it restarts. "
                  "Servers that call from one address share one budget. On `429` wait the seconds in `Retry-After`.",
    "docs.li_col_what": "What", "docs.li_col_limit": "Limit",
    "docs.li_venue_create": "Create a venue", "docs.li_checkout": "Checkout calls",
    "docs.li_auth": "Wrong API keys or sessions (failures only)",
    "docs.li_login": "Wrong door codes at scanner login (failures only)",
    "docs.li_invite": "Wrong invite tokens (failures only)",
    "docs.li_body": "Request body size", "docs.li_qty": "Tickets per order",
    "docs.li_scans": "Scans per sync call",
    "docs.li_rate": "{n} per {min} minutes", "docs.li_kib": "{kib} KiB", "docs.li_range": "1 to {max}",
    # --- sandbox
    "docs.sb_p1": "A test server runs with `KRONVENUE_ENV=test` (the dev server `python run_dev.py` does). It uses a "
                  "fake payment provider: no real money and no real emails.",
    "docs.sb_li1": "Payments: confirm an order with the signed webhook from step 8 or, without any secret, with "
                   "`POST /api/test-payments/ORDER_ID/complete` (it exists only in test mode and answers `404` "
                   "elsewhere).",
    "docs.sb_li2": "Webhook secret: set `KRONVENUE_FAKE_WEBHOOK_SECRET` before you start the server. If it is not set a "
                   "random secret is used and only the test-payments shortcut works.",
    "docs.sb_li3": "Payout: any text is accepted as `account_ref`. A live server requires a valid IBAN.",
    "docs.sb_li4": "Checkout answers carry `payment.test_mode` true and `payment.test_complete_path`.",
    "docs.sb_li5": "Emails are saved as `.eml` files in the server's outbox folder; they are sent only if the server "
                   "has SMTP configured.",
    "docs.sb_li6": "`python run_dev.py --reset` creates a demo venue and prints its API key once. Do not put real "
                   "customer data on a test server.",
    # --- security
    "docs.se_li1": "Keep `X-Venue-Key` on your server only. Never put it in a web page, mobile app, code repository "
                   "or log. If it leaks, the venue's events, door codes and reports are exposed: replace it at once "
                   "(`replaceVenueKey`, or the Dashboard's Access key).",
    "docs.se_li2": "These API calls send no CORS headers, so browsers on other sites cannot call them. Call KronVenue "
                   "from your backend and give your front end only what it needs.",
    "docs.se_li3": "Use HTTPS in production.",
    "docs.se_li4": "Ticket tokens, order ids, invite tokens, door codes and scanner sessions are bearer secrets. Send "
                   "them only over HTTPS, do not log them and keep them out of analytics.",
    "docs.se_li5": "The manifest holds the event's signing key. Keep it on the door device only. Lost phone: make a "
                   "new door code (it ends the phone's session); the event key itself cannot be changed yet.",
    "docs.se_li6": "Validate and escape everything you show from the API: event titles and venue names are text typed "
                   "by venues.",
    "docs.se_li7": "Do not retry calls without idempotency blindly: `POST /api/venues` and `POST /api/events` have no "
                   "idempotency key, so a retry after a timeout can create a duplicate or fail as already "
                   "registered. Read first (`GET /api/venues/me/dashboard`), then decide.",
    # --- python
    "docs.py_p": "A complete flow with `urllib` from the standard library: it creates a test venue and an event, "
                 "starts a checkout, confirms it with a signed webhook and scans the ticket twice. Set "
                 "`KRONVENUE_URL` and `KRONVENUE_FAKE_WEBHOOK_SECRET`. Run it only against a test server.",
    # --- reference
    "docs.rf_col_method": "Method", "docs.rf_col_path": "Path", "docs.rf_col_auth": "Auth",
    "docs.rf_col_what": "What it does",
    "docs.auth_none": "none", "docs.auth_key": "venue key", "docs.auth_session": "scanner session",
    "docs.auth_sig": "signature", "docs.auth_test": "none, test mode only",
    "docs.op_createVenue": "Create a venue and get its API key (shown once).",
    "docs.op_getVenue": "Read the venue profile, onboarding state and free-trial counters.",
    "docs.op_replaceVenueKey": "Replace the venue's API key; the old one stops working at once.",
    "docs.op_saveProfile": "Save name, address, city, capacity and company tax ID.",
    "docs.op_linkPayout": "Link the payout account (any text in test mode, an IBAN on a live server).",
    "docs.op_getDashboard": "Sales totals per event, fees and this month's amount due.",
    "docs.op_createEvent": "Create a draft event, public or private.",
    "docs.op_publishEvent": "Publish a draft event. Takes a free-trial slot while one is left.",
    "docs.op_createDoorCode": "Make a new 6-digit door code for the event.",
    "docs.op_listPublicEvents": "List public, published, upcoming events. Optional city filter.",
    "docs.op_getPublicEvent": "Read one event with price quotes for 1 to 10 tickets.",
    "docs.op_createCheckout": "Reserve tickets and start payment. Idempotent by idempotency_key.",
    "docs.op_getOrder": "Read an order and, once it is paid, its tickets.",
    "docs.op_completeTestPayment": "Mark an order paid without a provider. Test mode only.",
    "docs.op_receivePaymentWebhook": "Receive a signed payment event from the payment provider.",
    "docs.op_scannerLogin": "Trade the door code for a scanner session.",
    "docs.op_scannerManifest": "Download the event key and ticket ids for offline scanning.",
    "docs.op_scannerScan": "Check one ticket.",
    "docs.op_scannerSync": "Send many scans collected offline.",
    "docs.op_createSeatLayout": "Generate and attach a seat layout to a draft event.",
    "docs.op_getSeatLayout": "Read the layout and the status of every seat.",
    "docs.op_deleteSeatLayout": "Remove the layout: back to general admission.",
    "docs.op_getSeatMap": "Public seat map with the status of every seat.",
    "docs.op_quoteSeats": "Price a selection of seats, buyer fee included.",
    "docs.op_cancelOrder": "Give up an unpaid order and free its seats at once.",
    "docs.op_listEventImages": "The poster and gallery of a public event.",
    "docs.op_listEventBundles": "Bundles and add-ons on sale for an event (merch, food and drinks, family packs).",
    "docs.op_quoteBundles": "Price bundles and add-ons before checkout, buyer fee included.",
    "docs.op_listOrderVouchers": "The vouchers (QR codes) of a paid order with bundles.",
    "docs.op_listEventPrices": "Ticket categories of an event with a price card, priced for its start.",
    "docs.op_quotePrices": "Price tickets by category (and seat, and member) before checkout.",
    "docs.op_startMemberCheck": "Member check, step 1: card number and e-mail, a code goes by e-mail.",
    "docs.op_verifyMemberCheck": "Member check, step 2: the code, for a member token.",
    "docs.op_getOrderLinks": "Ticket page, calendar file and Add to Wallet links of an order.",
    # --- known limits
    "docs.gp_p": "What this version cannot do yet, and limits to design for. Nothing here is a promise or a date: do "
                 "not build on a feature before it appears in the OpenAPI file.",
    "docs.gp_tag_na": "Not available yet", "docs.gp_tag_limit": "Limit today",
    "docs.gp_li1": "No outbound webhooks: repeat `GET /api/orders/ID`.",
    "docs.gp_li2": "No call to list orders or tickets, to unpublish an event or to void a single ticket. Changing, "
                   "cancelling an event and refunding orders (always in full) are done by the venue in its Dashboard, "
                   "not through this documented API. The dashboard call gives totals per event only.",
    "docs.gp_li3": "The public event list has no pagination and one filter only, `city`.",
    "docs.gp_li4": "An API key can be replaced but not limited: there is no API versioning, no per-key limit and no "
                   "scoped key.",
    "docs.gp_li5": "Fees are calculated but not collected, and only a fake payment provider exists. A real "
                   "provider's webhook scheme will be documented when it is chosen.",
    "docs.gp_li6": "Checkout is limited per IP address ({n} calls in {min} minutes, every caller counted): a server "
                   "that sells for many venues shares one budget. There is no per-venue or per-key quota yet.",
    "docs.gp_li7": "`POST /api/scanner/sync` accepts {n} scans per call, but the {kib} KiB body limit stops a call at "
                   "about {k}. Send several calls.",
    "docs.gp_li8": "The OpenAPI file is in English only; only error messages are translated.",
    # --- reserved seating
    "docs.sx_p1": "A venue with numbered seats (a theatre or a cinema) gives the event a seat layout. The server "
                  "generates the room from a few parameters, so you never draw seats. An event without a layout "
                  "works exactly as before.",
    "docs.sx_venue_h": "Attach a layout (venue key)",
    "docs.sx_venue_p1": "`POST /api/events/ID/layout` generates the seats and attaches them to a draft event (calling "
                        "it again replaces them). Send `kind` and any parameters below. `vip_surcharge_bani` is added "
                        "to the price of VIP seats, and `wheelchair_bani` sets the price of wheelchair spaces "
                        "(default: the event price). The event `capacity` becomes the number of seats, which cannot "
                        "exceed the venue capacity.",
    "docs.sx_venue_p2": "`GET /api/events/ID/layout` returns the layout and the status of every seat, in any event "
                        "state. `DELETE /api/events/ID/layout` goes back to general admission. Changing or removing "
                        "a layout needs a draft event that never had a seat held or sold, otherwise `409 not_active`.",
    "docs.sx_kinds_h": "Layout kinds", "docs.sx_col_kind": "kind", "docs.sx_col_front": "Front",
    "docs.sx_col_defaults": "Defaults",
    "docs.sx_front_stage": "stage", "docs.sx_front_screen": "screen",
    "docs.sx_params_h": "Layout parameters", "docs.sx_col_param": "Parameter", "docs.sx_col_range": "Allowed",
    "docs.sx_param_rows": "Number of rows. Rows are named A B C D E F G H J K L M N P Q R S T U V W X Y Z, then AA BB "
                          "and so on (no I and O).",
    "docs.sx_param_seats_first_row": "Seats in the first row.",
    "docs.sx_param_extra_per_row": "Seats each row has more than the row before it (negative: fewer). Every row "
                                   "must keep 1 to {per_row} seats.",
    "docs.sx_param_arc_deg": "Curved kinds: the arc the rows follow, in degrees. Straight rows ignore it.",
    "docs.sx_param_aisles": "Gaps that split every row into aisles + 1 sections. The first row needs at least that "
                            "many seats.",
    "docs.sx_param_vip_rows": "Number of VIP rows, at most the number of rows.",
    "docs.sx_param_vip_from": "Which end of the room the VIP rows are at.",
    "docs.sx_param_wheelchair": "Wheelchair spaces, taken from the two ends of the first row (at most the seats of "
                                "that row).",
    "docs.sx_total": "A layout has at most {max} seats in total.",
    "docs.sx_range": "{lo} to {hi}",
    "docs.sx_seat_h": "Seats and prices",
    "docs.sx_seat_p": "A seat id is its row and number, for example `E7`. Each seat has a `type` (`standard`, `vip` or "
                      "`wheelchair`), a `section`, a `price_bani` and drawing coordinates `x`, `y` and `rot` in seat "
                      "widths (the stage or screen is at the top). Standard seats cost the event price, VIP seats add "
                      "`vip_surcharge_bani`, wheelchair spaces cost `wheelchair_bani` or the event price. Prices are "
                      "fixed when the layout is attached.",
    "docs.sx_buyer_h": "Show the map and sell seats",
    "docs.sx_buyer_p1": "`GET /api/public/events/ID` of a seated event has no `quotes` (the price depends on the "
                        "seats) but a `seating` object with `seat_count`, `kind`, `prices`, `seats_url` and "
                        "`quote_url`.",
    "docs.sx_buyer_p2": "`GET /api/public/events/ID/seats` returns every seat with its `status` (`available`, `held` "
                        "or `sold`) and `counts`. A hold that ran out shows as available at once, and it never shows "
                        "who holds a seat. Private events need the invite token as usual. The seat calls are limited "
                        "to {n} per {min} minute per IP address.",
    "docs.sx_buyer_p3": "`GET /api/public/events/ID/quote?seats=E7,E8` prices a selection of 1 to {max} seats: the "
                        "price of each seat, the buyer fee on their true sum and the total. It says nothing about "
                        "availability.",
    "docs.sx_checkout_h": "Checkout with seats",
    "docs.sx_checkout_p1": "`POST /api/checkout` takes `seats`, for example `[\"E7\", \"E8\"]`. It is required for a "
                           "seated event and refused for any other, and `qty` must equal the number of seats. The "
                           "seats are held for {min} minutes together with the order.",
    "docs.sx_checkout_p2": "If a seat is gone the answer is `409 seat_taken` with `seats` listing the seat ids that "
                           "are no longer available. Nothing is held: choose other seats and try again. The same "
                           "`idempotency_key` with the same email, quantity and seats returns the same order; with "
                           "other seats it is `400 bad_input`.",
    "docs.sx_checkout_p3": "The order answer then has `seats` (id, row, number, section, type, price), and once the "
                           "order is `paid` each ticket has its `seat`. The total is the sum of the seat prices plus "
                           "the buyer fee on that sum; the venue's commission uses each seat's own price with the "
                           "usual bands.",
    "docs.sx_cancel_h": "Giving up an order",
    "docs.sx_cancel_p": "`POST /api/orders/ID/cancel` (no key: the order id is the secret) gives up an unpaid order. "
                        "It ends as `expired` and its seats are free again at once, instead of after {min} minutes. "
                        "Cancelling an expired order is harmless; a paid order cannot be cancelled (`409 not_active`). "
                        "It works for every event, seated or not.",
    "docs.sx_trial_h": "Free trial rule",
    "docs.sx_trial_p": "During the free trial the capacity is capped at {m} tickets, and a seated event cannot be "
                       "capped without hiding seats. So publishing a seated event with more than {m} seats while a "
                       "free-trial slot is left answers `400 bad_input`, and the slot is not used. Attach a layout of "
                       "at most {m} seats to trial events.",
    "docs.sx_flow_h": "Seated quick start",
    "docs.sx_flow_p": "Continue with the same `BASE` and `KEY`. {n} calls: a draft event, a layout, publish, the map, "
                      "a price, a checkout with seats, a second buyer who loses a seat, giving up an order, checking "
                      "out again and paying (the test-mode shortcut).",
    "docs.sq1_h": "A. Create a draft event",
    "docs.sq1_p": "The layout will replace its capacity.",
    "docs.sq2_h": "B. Attach a layout",
    "docs.sq2_p": "A screening room of {rows} rows with {per_row} seats each, the last row VIP (+{vip}) and {wheel} "
                  "wheelchair spaces: {seats} seats, so `capacity` becomes {seats}. The answer holds the event and the "
                  "full seat map (shortened here).",
    "docs.sq3_h": "C. Publish",
    "docs.sq3_p": "A trial event may have at most {m} seats; this layout has {seats}.",
    "docs.sq4_h": "D. Read the seat map",
    "docs.sq4_p": "No key. Every seat with its status (shortened here).",
    "docs.sq5_h": "E. Price a selection",
    "docs.sq5_p": "`B2` is a standard seat and `D3` a VIP seat: the fee is computed on their sum.",
    "docs.sq6_h": "F. Check out with seats",
    "docs.sq6_p": "`qty` equals the number of seats. The seats are held for {min} minutes.",
    "docs.sq7_h": "G. A second buyer wants a held seat",
    "docs.sq7_p": "`409 seat_taken` lists the seats that are no longer available.",
    "docs.sq8_h": "H. Give up the first order",
    "docs.sq8_p": "Its seats are free again at once.",
    "docs.sq9_h": "I. Check out again",
    "docs.sq9_p": "The same seats with a new idempotency key: it works now.",
    "docs.sq10_h": "J. Pay and read the tickets",
    "docs.sq10_p": "Test servers only. Each ticket now has its `seat`.",
}

_RO = {
    "docs.title": "Documentație pentru dezvoltatori",
    "docs.h1": "API-ul de ticketing KronVenue",
    "docs.lead": "Vinde și scanează bilete din propriul site, sistem POS sau aplicație. Folosești doar partea de "
                 "ticketing din KronVenue: evenimente, plată, bilete și scanerul de la ușă.",
    "docs.btn_openapi": "Fișier OpenAPI 3.1 (JSON)", "docs.btn_quick": "Pornire rapidă",
    "docs.mode_test": "Acest server este în mod test: plățile folosesc un furnizor fals, nu se mută bani reali și nu "
                      "se trimite niciun email (emailurile se salvează într-un dosar de pe server). Taxele se "
                      "calculează și se raportează, dar încă nu se încasează.",
    "docs.mode_live": "Acest server nu este în mod test. Plățile sunt reale, iar apelul de plată de test răspunde 404.",
    "docs.toc_aria": "Pe această pagină",
    "docs.s_overview": "Pe scurt", "docs.s_quick": "Pornire rapidă", "docs.s_auth": "Autentificare",
    "docs.s_pricing": "Prețuri pentru integratori", "docs.s_events": "Evenimente și evenimente private",
    "docs.s_checkout": "Plată, comenzi și idempotență", "docs.s_tickets": "Bilete",
    "docs.s_webhooks": "Webhook-uri de plată", "docs.s_scanner": "Scaner la ușă", "docs.s_errors": "Erori",
    "docs.s_limits": "Limite și rate limiting", "docs.s_sandbox": "Sandbox și mod test",
    "docs.s_security": "Note de securitate", "docs.s_python": "Exemplu Python (doar biblioteca standard)",
    "docs.s_reference": "Referință endpoint-uri", "docs.s_gaps": "Limite cunoscute",
    "docs.s_seating": "Locuri numerotate",
    "docs.col_meaning": "Înțeles",
    "docs.ov_base": "Adresa de bază", "docs.ov_format": "Format",
    "docs.ov_format_v": "JSON la intrare și la ieșire, UTF-8. Trimite `Content-Type: application/json` la fiecare "
                        "cerere cu corp. Dimensiunea corpului: cel mult {kib} KiB. Corpul trebuie să fie un obiect "
                        "JSON.",
    "docs.ov_auth_v": "Apeluri de locație: antetul `X-Venue-Key`. Apeluri de scaner: `Authorization: Bearer "
                      "SESIUNE`. Apeluri publice (evenimente, plată, comenzi): fără credențiale.",
    "docs.ov_money": "Bani",
    "docs.ov_money_v": "Bani întregi (1 RON = 100 bani), niciodată zecimale. Moneda este mereu RON.",
    "docs.ov_time": "Date",
    "docs.ov_time_v": "ISO-8601. Răspunsurile sunt mereu în UTC, cu Z la final, de exemplu "
                      "`2030-06-01T20:00:00.000000Z`. Un început de eveniment trimis fără fus orar se consideră oră "
                      "românească (Europe/Bucharest); cel mult 730 de zile de acum.",
    "docs.ov_errors": "Erori",
    "docs.ov_errors_v": "Orice eroare este JSON cu `error` și `message`. Decide după `error` (cod stabil); arată "
                        "`message` oamenilor (textul se poate schimba).",
    "docs.ov_lang": "Limba",
    "docs.ov_lang_v": "Adaugă `?lang=ro` sau `?lang=en` la orice apel (sau trimite `Accept-Language`). Se schimbă "
                      "doar textul din `message`.",
    "docs.ov_spec": "Contract citibil de mașini",
    "docs.ov_spec_v": "Fișierul OpenAPI 3.1 descrie fiecare endpoint de pe această pagină, cu scheme și exemple:",
    "docs.qs_intro": "{n} apeluri te duc de la zero la un bilet scanat. Comenzile folosesc `curl` într-un shell POSIX "
                     "(bash, zsh, Git Bash, WSL). În PowerShell folosește exemplul Python de mai jos. Fiecare comandă "
                     "și fiecare răspuns de aici sunt rulate de un test automat pe codul acestui server.",
    "docs.qs_answer": "Răspuns: HTTP {status}",
    "docs.qs_keep": "Păstrează din răspuns:",
    "docs.qs0_h": "0. Setează adresa serverului",
    "docs.qs0_p": "Folosește adresa serverului pe care testezi. Nu ai nevoie de altceva: nici cont, nici cheie încă.",
    "docs.qs1_h": "1. Creează o locație",
    "docs.qs1_p": "Primești cheia API. Se afișează o singură dată și se păstrează doar hash-ul ei: copiază `api_key` "
                  "în `KEY` acum și ține-o pe serverul tău. Pentru o a doua locație ai nevoie de alt email.",
    "docs.qs2_h": "2. Salvează profilul locației",
    "docs.qs2_p": "Nume, adresă, oraș, capacitate (persoane, de la 1 la {cap}) și cod fiscal. Codul fiscal trebuie să "
                  "fie unic, deci schimbă-l dacă rulezi exemplul a doua oară. Locația este acum `profile_done`.",
    "docs.qs3_h": "3. Leagă contul de încasări",
    "docs.qs3_p": "Un server de test acceptă orice text. Un server real cere un IBAN valid. Cu profilul și contul "
                  "legate, locația devine `active` și poate publica.",
    "docs.qs4_h": "4. Creează evenimentul",
    "docs.qs4_p": "`price_bani` este în bani: 3000 înseamnă 30,00 RON, 0 înseamnă gratuit. `starts_at` trebuie să fie "
                  "în viitor, iar `capacity` cel mult capacitatea locației. Evenimentul este ciornă până îl publici. "
                  "Pentru `visibility` private, răspunsul conține și `invite_token` și `invite_url`, o singură dată.",
    "docs.qs5_h": "5. Publică evenimentul",
    "docs.qs5_p": "Primele {n} evenimente cu plată publicate sunt perioada gratuită: fără taxă fixă, fără comision, "
                  "cu capacitatea limitată la {m} de bilete. Un eveniment cu intrare liberă (preț 0) nu consumă un "
                  "eveniment de probă. Publicarea repetată este sigură.",
    "docs.qs6_h": "6. Citește prețul public",
    "docs.qs6_p": "Fără cheie. `quotes` arată ce plătește un cumpărător pentru 1 până la 10 bilete, cu taxa inclusă, "
                  "ca să afișezi prețul final înainte de plată. Aici lista este scurtată.",
    "docs.qs7_h": "7. Pornește plata",
    "docs.qs7_p": "Apel public, fără cheie. `idempotency_key` face reîncercarea sigură: aceeași cheie cu aceleași "
                  "date ale cumpărătorului și aceeași cantitate întoarce aceeași comandă. Biletele se rețin {min} minute "
                  "(`hold_expires_at`). Un eveniment cu plată răspunde cu `status` pending și un obiect `payment`.",
    "docs.qs8_h": "8. Confirmă plata (webhook)",
    "docs.qs8_p": "În producție, furnizorul tău de plăți apelează acest endpoint. Aici joci rolul furnizorului: "
                  "semnează exact octeții corpului cu HMAC-SHA256 și trimite rezumatul hex în `X-Fake-Signature`. "
                  "Serverul trebuie pornit cu același secret în `KRONVENUE_FAKE_WEBHOOK_SECRET`. Nu ai secretul? "
                  "Apelează în schimb `POST /api/test-payments/ORDER_ID/complete` (doar în mod test).",
    "docs.qs9_h": "9. Ia biletele",
    "docs.qs9_p": "`tickets` apare după ce comanda este `paid`. Fiecare `token` este ce codifică codul QR. Repetă "
                  "apelul până când `status` este `paid`: KronVenue nu te apelează înapoi.",
    "docs.qs10_h": "10. La ușă: cod de ușă și autentificarea scanerului",
    "docs.qs10_p": "Locația cere un cod de ușă de 6 cifre pentru fiecare eveniment (un cod nou îl înlocuiește pe cel "
                   "vechi și închide sesiunile lui). Personalul se autentifică cu el și primește o sesiune doar "
                   "pentru acel eveniment, valabilă {h} ore.",
    "docs.qs11_h": "11. Scanează un bilet",
    "docs.qs11_p": "Prima scanare a unui bilet este `accepted`. Celelalte rezultate sunt `duplicate`, `forged`, "
                   "`wrong_event` și `void`.",
    "docs.qs11b_h": "Scanează același bilet pe alt telefon",
    "docs.qs11b_p": "Același bilet arătat unui al doilea telefon (`device_id` `door-phone-2`): este deja folosit.",
    "docs.au_venue_h": "Cheia API a locației",
    "docs.au_venue_p": "Creezi o locație cu `POST /api/venues` și primești cheia. Trimite-o ca `X-Venue-Key: kv_...` la "
                       "fiecare apel de locație (profil, încasări, evenimente, publicare, cod de ușă, panou). "
                       "Tratează-o ca pe un șir opac de cel mult 256 de caractere. O cheie lipsă sau greșită dă "
                       "`401 unauthorized`. Există o singură cheie pe locație și poate face tot ce poate locația. O "
                       "înlocuiești cu `POST /api/venues/me/api-key` (cea veche nu mai merge din acel moment).",
    "docs.au_scanner_h": "Sesiunea scanerului",
    "docs.au_scanner_p": "Personalul de la ușă schimbă codul de ușă de 6 cifre al evenimentului pe o sesiune, la "
                         "`POST /api/scanner/login`. Sesiunea se trimite ca `Authorization: Bearer SESIUNE`. Este "
                         "valabilă pentru un singur eveniment, ține {h} ore și se încheie când se generează un cod "
                         "de ușă nou pentru acel eveniment.",
    "docs.au_public_h": "Apeluri publice",
    "docs.au_public_p": "Fără credențiale: lista și detaliul evenimentelor publice, plata, citirea unei comenzi. "
                        "Identificatorul comenzii este secretul care protejează biletele comenzii. Webhook-ul de "
                        "plată este protejat de o semnătură (vezi secțiunea despre webhook-uri).",
    "docs.au_fail_p": "Cheile și sesiunile greșite se numără pe adresa IP: {n} eșecuri în {min} minute, apoi "
                      "`429 rate_limited`.",
    "docs.pr_intro": "Cifrele sunt citite din regulile de preț ale serverului, deci această pagină se potrivește "
                     "mereu cu serverul. API-ul folosește bani întregi; tabelele arată RON, pentru citit.",
    "docs.pr_venue_h": "Ce plătește locația", "docs.pr_buyer_h": "Ce plătește cumpărătorul",
    "docs.pr_col_item": "Element", "docs.pr_col_rule": "Regulă", "docs.pr_col_amount": "Sumă",
    "docs.pr_trial": "Perioadă gratuită",
    "docs.pr_trial_v": "Primele {n} evenimente cu plată publicate de o locație: fără taxă fixă și fără comision. "
                       "Capacitatea este limitată la {m} de bilete pe eveniment (răspunsul de publicare arată numărul "
                       "limitat). Un eveniment cu intrare liberă (preț 0) nu costă nimic, nu consumă un eveniment de "
                       "probă și nu are limită.",
    "docs.pr_flat_small": "Taxă fixă, eveniment mic",
    "docs.pr_flat_small_v": "Pe eveniment publicat după perioada gratuită, cu o capacitate de cel mult {big_min} de "
                            "bilete.",
    "docs.pr_flat_big": "Taxă fixă, eveniment mare",
    "docs.pr_flat_big_v": "Pe eveniment publicat după perioada gratuită, cu o capacitate de peste {big_min} de bilete.",
    "docs.pr_flat_none": "Taxă pe eveniment",
    "docs.pr_flat_none_v": "Niciuna: după perioada gratuită, locația plătește doar comisionul.",
    "docs.pr_comm_one_v": "Pe bilet plătit. Biletele gratuite și evenimentele din perioada gratuită nu au comision. Nu "
                          "depășește niciodată prețul biletului.",
    "docs.pr_comm_one_amount": "{pct}%, cel puțin {min}",
    "docs.pr_band_all": "Orice bilet plătit",
    "docs.pr_band_one_h": "Rata comisionului",
    "docs.pr_example_one_p2": "Comisionul locației este {c1} pe bilet.",
    "docs.pr_comm": "Comision",
    "docs.pr_comm_v": "Pe bilet plătit, în funcție de câte bilete plătite a vândut locația în luna calendaristică. "
                      "Fiecare treaptă se aplică doar biletelor din ea. Biletele gratuite și evenimentele din "
                      "perioada gratuită nu au comision. Nu depășește niciodată prețul biletului.",
    "docs.pr_comm_amount": "vezi treptele",
    "docs.pr_band_h": "Trepte de comision",
    "docs.pr_band_col_tickets": "Bilete vândute în lună", "docs.pr_band_col_rate": "Comision",
    "docs.pr_band_col_min": "Minim pe bilet",
    "docs.pr_band_range": "{lo} - {hi}", "docs.pr_band_over": "Peste {lo}",
    "docs.pr_by_venue": "stabilit de locație",
    "docs.pr_buyer_ticket": "Prețul biletului",
    "docs.pr_buyer_ticket_v": "Îl stabilește locația în `price_bani` (de la 0 la {max} bani).",
    "docs.pr_buyer_fee": "Taxă de procesare",
    "docs.pr_buyer_fee_v": "{pct}% din subtotalul biletelor plus {fixed} pe comandă. Partea fixă se plătește o dată "
                           "pe comandă, nu pe bilet. Comenzile gratuite nu au taxă.",
    "docs.pr_fee_amount": "{pct}% + {fixed}",
    "docs.pr_buyer_total": "Total",
    "docs.pr_buyer_total_v": "Subtotal plus taxă. Apare în `quotes` înainte de plată și în comandă. La plată nu se "
                             "adaugă nimic.",
    "docs.pr_total_amount": "subtotal + taxă",
    "docs.pr_example_h": "Exemplu calculat: un bilet de {price}",
    "docs.pr_example_p1": "Un bilet: cumpărătorul plătește {tot1} ({sub1} bilet + {fee1} taxă). Patru bilete într-o "
                          "comandă: {tot4} ({sub4} + {fee4}), pentru că partea fixă se plătește o singură dată.",
    "docs.pr_example_p2": "Comisionul locației este {c1} pentru primul bilet plătit al lunii și {c301} pentru biletul "
                          "cu numărul 301.",
    "docs.pr_note_collect": "Taxele se calculează și apar în `GET /api/venues/me/dashboard` (`commission_bani`, "
                            "`month_total_due_bani`). În această versiune de test nu se încasează încă.",
    "docs.pr_note_seats": "Locuri numerotate: locurile pot costa sume diferite (VIP, locuri pentru scaun cu rotile). "
                          "Taxa cumpărătorului se calculează pe suma reală a prețurilor locurilor, iar comisionul pe "
                          "prețul fiecărui loc, cu aceleași trepte.",
    "docs.li_seatmap": "Harta locurilor, prețul locurilor și anulările",
    "docs.ev_life_p": "Un eveniment începe ca `draft` și devine `published` prin `POST /api/events/ID/publish` (se "
                      "poate repeta fără risc). În lista publică apar doar evenimentele publice, publicate și "
                      "viitoare. Încă nu există apel pentru ștergerea unui eveniment. Localul îl modifică (titlu, dată, bilete, preț "
                      "cât nu s-a vândut nimic) sau îl anulează din Panou; pagina unui eveniment anulat răspunde `410 "
                      "event_cancelled`. Când "
                      "KronVenue publică o versiune nouă a contractului pentru localuri, un local care a acceptat o "
                      "versiune anterioară primește `403 contract_required` la publicare până acceptă noua versiune "
                      "în Panou; evenimentele deja publicate se vând în continuare.",
    "docs.ev_cap_p": "`capacity` este cel mult capacitatea locației (de la 1 la {cap}). `remaining` este capacitatea "
                     "minus biletele vândute și rezervate. În perioada gratuită, capacitatea se reduce la {m} când "
                     "publici.",
    "docs.ev_private_h": "Evenimente private",
    "docs.ev_private_p1": "Creezi evenimentul cu `visibility` private. Răspunsul conține o singură dată `invite_token` "
                          "și `invite_url`; se păstrează doar un hash, deci dacă le pierzi nu le mai poate recupera "
                          "nimeni.",
    "docs.ev_private_p2": "Un eveniment privat nu apare niciodată în lista publică sau în vreo căutare. Citirea lui "
                          "fără token, cu un token greșit sau cât timp este ciornă dă același `404 not_found` ca "
                          "pentru un eveniment care nu există.",
    "docs.ev_private_p3": "Trimite tokenul în antetul `X-Invite-Token` când citești evenimentul și ca `invite_token` "
                          "în corpul plății. `?invite=TOKEN` merge și la citire, dar adresele ajung în jurnalele "
                          "serverului, deci preferă antetul. Tokenurile greșite sunt limitate: {n} încercări greșite "
                          "în {min} minute pe adresă IP și {m} pe eveniment, apoi `429`.",
    "docs.co_p1": "`POST /api/checkout` cere `event_id`, `name`, `email` și `phone` cumpărătorului (telefonul este "
                  "opțional doar la un eveniment cu `require_phone` false), `qty` (de la 1 la {max}) și "
                  "`idempotency_key`. Un nume, email sau telefon refuzat primește `400` cu propriul cod `error` "
                  "(`name_invalid`, `email_invalid`, `phone_too_short` ...) și `field`; un email cu o greșeală probabilă "
                  "are și `suggestion`. Nu trimiți niciodată un preț: serverul calculează comanda pe baza "
                  "evenimentului.",
    "docs.co_idem_h": "Idempotență (`idempotency_key`)",
    "docs.co_idem_p1": "Obligatorie. Între {lo} și {hi} de caractere: litere, cifre și `_ . : -`. Este valabilă pentru "
                       "un singur eveniment.",
    "docs.co_idem_p2": "Aceeași cheie, același email, nume, telefon și aceeași cantitate: primești aceeași comandă, iar "
                       "în plus nu se reține și nu se taxează nimic. Folosește asta ca să reîncerci după un timeout sau "
                       "o conexiune întreruptă.",
    "docs.co_idem_p3": "Aceeași cheie cu alt email, alt nume, alt telefon sau altă cantitate: `400 bad_input`. Generează o cheie nouă, "
                       "aleatoare (un UUID e potrivit), pentru fiecare coș nou și refolosește-o doar ca să "
                       "reîncerci același coș.",
    "docs.co_hold_p": "O comandă care cere plată reține biletele {min} minute (`hold_expires_at`). Dacă nu se plătește "
                      "la timp, `status` devine `expired`, iar biletele revin la vânzare. Evenimentele gratuite sar "
                      "peste plată: comanda este `paid` imediat, iar răspunsul conține biletele (cel mult {max} "
                      "bilete pe email și eveniment).",
    "docs.co_pay_p": "Pentru o comandă pending, `payment` spune cum încasezi banii: trimite cumpărătorul la "
                     "`payment.redirect_url` dacă există, altfel arată `payment.instructions`. `payment.test_mode` "
                     "este true pe un server de test.",
    "docs.co_states_h": "Starea comenzii", "docs.co_col_status": "status",
    "docs.st_pending": "În așteptarea plății. Biletele sunt reținute până la `hold_expires_at`.",
    "docs.st_paid": "Plătită. `tickets` este prezent.",
    "docs.st_expired": "Neplătită la timp, iar biletele au fost eliberate. O plată care totuși sosește este onorată "
                       "dacă biletele mai sunt libere, altfel comanda devine `refund_due`.",
    "docs.st_refund_due": "Plătită după expirare, când biletele nu mai erau. Banii trebuie returnați manual: încă nu "
                          "există apel de rambursare. Se numără în `refund_due_orders` din panou.",
    "docs.st_refunded": "Rambursată: locația a anulat comanda (de exemplu o rambursare la casa POS), iar biletele ei "
                        "răspund acum `void` la ușă. Acest API nu are apel de rambursare.",
    "docs.co_seats_p": "Pentru un eveniment cu locuri numerotate adaugă `seats` în cerere (vezi Locuri numerotate).",
    "docs.co_poll_p": "KronVenue nu îți trimite webhook-uri. După plată, repetă `GET /api/orders/ID` la câteva "
                      "secunde, până când este `paid` sau trece `hold_expires_at`, sau lasă cumpărătorul să "
                      "deschidă `/t/ID`. Tratează identificatorul comenzii ca pe un secret: oricine îl are poate "
                      "citi biletele.",
    "docs.tk_p1": "Biletele există doar într-o comandă `paid`: `tickets` conține `ticket_id`, `token`, `used_at` "
                  "(null până la scanare) și `void`. Sunt în răspunsul plății pentru evenimentele gratuite și în "
                  "`GET /api/orders/ID` pentru orice comandă plătită.",
    "docs.tk_p2": "`token` are 43 de caractere base64 sigure pentru URL, fără completare: id-ul biletului (16 octeți) "
                  "urmat de primii 16 octeți ai unui HMAC-SHA256 făcut cu o cheie care există doar pentru acel "
                  "eveniment. Desenează-l ca cod QR (orice bibliotecă QR) și afișează-l și ca text: pagina comenzii "
                  "`/t/ID` le arată pe amândouă.",
    "docs.tk_p3": "Tokenul este un secret la purtător: cine îl arată primul la ușă intră. Nu îl poți verifica fără "
                  "server sau fără cheia evenimentului, deci nu valida singur formatul; scanează-l cu apelurile de "
                  "scaner.",
    "docs.tk_p4": "Cumpărătorul primește și un email de confirmare cu linkul și codurile text (se scrie în dosarul de "
                  "ieșire al serverului și se trimite doar dacă serverul are configurat un furnizor SMTP).",
    "docs.wh_p1": "Webhook-urile de plată sunt doar de intrare: furnizorul tău de plăți apelează "
                  "`POST /api/webhooks/payments` când o plată reușește. De obicei nu apelezi tu acest endpoint, ci "
                  "îi configurezi adresa la furnizor. KronVenue nu trimite webhook-uri către sistemele tale. În "
                  "sandbox joci tu rolul furnizorului.",
    "docs.wh_sig_h": "Semnătură",
    "docs.wh_sig_p": "Furnizorul de test semnează corpul brut al cererii cu HMAC-SHA256 și trimite rezumatul hex cu "
                     "litere mici în `X-Fake-Signature`. Calculează-l pe exact octeții pe care îi trimiți, înainte "
                     "de orice parsare. Verificarea este în timp constant. O semnătură lipsă sau greșită dă "
                     "`401 bad_signature` și nu schimbă nimic. Un furnizor real va folosi propriul antet și propria "
                     "schemă, pe aceeași adresă.",
    "docs.wh_fields_h": "Conținut", "docs.wh_col_field": "Câmp", "docs.wh_col_type": "Tip",
    "docs.wh_f_psp_event": "Id-ul unic al acestui eveniment de la furnizor, cel mult 200 de caractere. Folosit pentru "
                           "idempotență.",
    "docs.wh_f_order": "`order_id` primit la plată.",
    "docs.wh_f_psp_ref": "Referința plății la furnizor, cel mult 200 de caractere. Unică pe comandă.",
    "docs.wh_f_paid": "Doar `true` confirmă comanda. `false` este primit și ignorat.",
    "docs.wh_f_amount": "Suma încasată de furnizor. Trebuie să fie egală cu `total_bani`, altfel `400 bad_input` iar "
                        "comanda rămâne pending.",
    "docs.wh_f_currency": "Opțional. Se acceptă doar `RON`.",
    "docs.wh_idem_h": "Idempotență și reîncercări",
    "docs.wh_idem_p1": "`psp_event_id` este reținut. Dacă trimiți același eveniment din nou, răspunsul este `200` cu "
                       "`ok` true și nu se schimbă nimic, deci furnizorul poate reîncerca oricât. Un alt eveniment "
                       "pentru o comandă deja plătită nu schimbă niciodată comanda; când `psp_ref` nu este al comenzii, "
                       "este o a doua plată, înregistrată o singură dată ca problemă de plată deschisă în panoul locației, "
                       "ca banii să fie returnați din contul furnizorului.",
    "docs.wh_idem_p2": "Răspunsuri: `200` tratat (și reluările, și `paid` false); `400 bad_payload` corp ilizibil sau "
                       "câmpuri lipsă; `400 bad_input` sumă greșită sau comandă rambursată; `401 bad_signature`; "
                       "`404 not_found` comandă necunoscută. Furnizorii reîncearcă la răspunsuri non-2xx după "
                       "propriul program; tratează 400 și 404 ca definitive și 5xx ca temporare.",
    "docs.wh_late_p": "Dacă rezervarea a expirat când sosește plata, biletele se emit dacă mai este loc. Altfel "
                      "comanda devine `refund_due`.",
    "docs.sc_p1": "O aplicație de ușă are nevoie de trei lucruri: codul de ușă al evenimentului, o sesiune și "
                  "biletele de verificat. Toate apelurile de ușă sunt pentru un singur eveniment.",
    "docs.sc_s1": "`POST /api/events/ID/door-code` (cheia locației) generează un cod de ușă nou de 6 cifre. Se "
                  "afișează o singură dată și îl înlocuiește pe cel vechi; sesiunile deschise cu codul vechi se "
                  "închid.",
    "docs.sc_s2": "`POST /api/scanner/login` cu `event_id` și `door_code` întoarce o `session` ({h} ore).",
    "docs.sc_s3": "`GET /api/scanner/manifest` întoarce cheia evenimentului și id-urile biletelor, pentru verificare "
                  "offline.",
    "docs.sc_s4": "`POST /api/scanner/scan` verifică un bilet online. `POST /api/scanner/sync` trimite scanări "
                  "strânse offline: cel mult {n} pe apel, iar în practică cam {k}, pentru că tot corpul nu poate "
                  "depăși {kib} KiB.",
    "docs.sc_res_h": "Rezultatele scanării", "docs.sc_col_result": "result",
    "docs.sc_r_accepted": "Prima scanare validă a biletului.",
    "docs.sc_r_duplicate": "Deja scanat. `first_scanned_at` spune când.",
    "docs.sc_r_forged": "Nu este un bilet autentic.",
    "docs.sc_r_wrong_event": "Autentic, dar pentru alt eveniment.",
    "docs.sc_r_void": "Biletul a fost anulat.",
    "docs.sc_p2": "Prima scanare câștigă, după ora `scanned_at` raportată de telefon: când un telefon offline "
                  "sincronizează o scanare mai veche, aceasta devine cea `accepted`, iar cea de după devine "
                  "`duplicate`. Un `scanned_at` cu mai mult de {s} de secunde în fața serverului se consideră acum, "
                  "deci un ceas greșit nu poate câștiga. Trimiterea aceleiași scanări din nou (același dispozitiv, "
                  "bilet și oră) este inofensivă: primești înapoi primul răspuns.",
    "docs.sc_p3": "`device_id` este orice etichetă alegi pentru telefon (cel mult {dev} de caractere). "
                  "Autentificările eșuate sunt limitate: {n} la {min} minute pe adresă IP și {m} pe eveniment.",
    "docs.er_p1": "Erorile sunt JSON cu două câmpuri, `error` și `message`, plus statusul HTTP potrivit. Decide după "
                  "`error`: este un cod stabil. `message` este pentru oameni și este tradus (vezi `?lang`). Succesul "
                  "este 200, sau 201 când se creează ceva (locație, eveniment).",
    "docs.er_col_code": "error", "docs.er_col_http": "HTTP", "docs.er_col_when": "Când",
    "docs.er_col_retry": "Reîncerci?",
    "docs.er_bad_input": "Un câmp lipsește sau are tipul ori intervalul greșit, o valoare este deja folosită (email, "
                         "cod fiscal, cont de încasări) sau o regulă a eșuat (de exemplu capacitatea depășește "
                         "capacitatea locației).",
    "docs.er_bad_json": "Corpul nu este JSON valid sau nu este un obiect JSON.",
    "docs.er_bad_payload": "Corpul webhook-ului este ilizibil sau lipsesc câmpuri.",
    "docs.er_unauthorized": "Cheia locației sau sesiunea scanerului lipsește ori este greșită.",
    "docs.er_bad_signature": "Semnătura webhook-ului lipsește sau este greșită.",
    "docs.er_forbidden": "Autentificarea scanerului a eșuat: eveniment sau cod de ușă greșit.",
    "docs.er_not_found": "Id necunoscut, eveniment al altei locații sau eveniment privat fără tokenul de invitație "
                         "corect.",
    "docs.er_method": "Adresa există, dar nu pentru această metodă. Antetul `Allow` arată metodele corecte.",
    "docs.er_not_active": "Nepermis în starea curentă: locația nu a terminat înscrierea, evenimentul nu este publicat "
                          "ori nu este la vânzare, sala nu se mai poate schimba sau s-a încercat anularea unei "
                          "comenzi plătite.",
    "docs.er_seat_taken": "Un loc ales este ținut sau vândut. `seats` listează id-urile locurilor care nu mai sunt "
                          "disponibile; nu s-a reținut nimic.",
    "docs.er_sold_out": "Nu mai sunt destule bilete pentru cantitatea cerută.",
    "docs.er_expired": "Evenimentul a început deja (publicare sau plată).",
    "docs.er_event_cancelled": "Organizatorul a anulat evenimentul: nu se mai vinde; cumpărătorii online primesc banii înapoi integral.",
    "docs.er_too_large": "Corpul depășește {kib} KiB.",
    "docs.er_unsupported": "Lipsește `Content-Type: application/json`.",
    "docs.er_rate": "Prea multe apeluri sau încercări eșuate. Așteaptă numărul de secunde din `Retry-After`.",
    "docs.er_server": "Eroare neașteptată pe server. Detaliile nu se afișează niciodată.",
    "docs.er_payments": "Plată cerută cât timp nu este configurat niciun furnizor de plăți. Nu s-a reținut nimic.",
    "docs.er_age_required": "Evenimentul are o limită de vârstă sau o linie are un produs 18+, iar `age_confirmed` nu "
                            "a fost `true`. `age` spune ce vârstă trebuie confirmată; nu s-a reținut nimic.",
    "docs.er_member_token": "`member_token` este greșit, a expirat sau este al altei locații: verifică din nou.",
    "docs.er_code_wrong": "Verificarea de membru: codul este greșit. `left` spune câte încercări au rămas.",
    "docs.er_code_expired": "Verificarea de membru: codul a expirat sau nu există. Cere unul nou.",
    "docs.er_code_attempts": "Verificarea de membru: nu mai sunt încercări pentru acest cod. Cere unul nou.",
    "docs.er_retry_no": "Nu, corectează cererea", "docs.er_retry_wait": "Da, după așteptare",
    "docs.er_retry_yes": "Da, aceeași cerere", "docs.er_retry_seats": "Da, cu alte locuri",
    "docs.er_email": "Emailul cumpărătorului este refuzat (`field` este `email`): lipsește, are formă greșită, este prea "
                     "lung sau este un domeniu temporar pe un server care le blochează. O greșeală probabilă în domeniu "
                     "vine ca `suggestion`.",
    "docs.er_phone": "Telefonul este refuzat (`field` este `phone`): lipsește la un eveniment care îl cere, are litere, "
                     "lungime greșită, un prefix care nu există sau cifre fără sens, ca 0000000000.",
    "docs.er_name": "Numele cumpărătorului este refuzat (`field` este `name`): lipsește, are mai puțin de 2 sau mai mult "
                    "de 80 de caractere ori caractere pe care un nume nu le are (cifre, `<`, linkuri).",
    "docs.er_date": "Începutul evenimentului este refuzat (`field` este `starts_at`): lipsește, nu este ISO 8601, o dată "
                    "care nu există, în trecut, peste 730 de zile sau în afara anilor 2000-2100.",
    "docs.li_p1": "Limitele se numără pe adresa IP a clientului, trăiesc în memoria serverului și se resetează la "
                  "repornire. Serverele care apelează de la aceeași adresă împart același buget. La `429` așteaptă "
                  "numărul de secunde din `Retry-After`.",
    "docs.li_col_what": "Ce", "docs.li_col_limit": "Limita",
    "docs.li_venue_create": "Crearea unei locații", "docs.li_checkout": "Apeluri de plată",
    "docs.li_auth": "Chei API sau sesiuni greșite (doar eșecurile)",
    "docs.li_login": "Coduri de ușă greșite la autentificarea scanerului (doar eșecurile)",
    "docs.li_invite": "Tokenuri de invitație greșite (doar eșecurile)",
    "docs.li_body": "Dimensiunea corpului cererii", "docs.li_qty": "Bilete pe comandă",
    "docs.li_scans": "Scanări pe apel de sincronizare",
    "docs.li_rate": "{n} la {min} minute", "docs.li_kib": "{kib} KiB", "docs.li_range": "de la 1 la {max}",
    "docs.sb_p1": "Un server de test pornește cu `KRONVENUE_ENV=test` (serverul de dezvoltare `python run_dev.py` o "
                  "face). Folosește un furnizor de plăți fals: fără bani reali și fără emailuri reale.",
    "docs.sb_li1": "Plăți: confirmă o comandă cu webhook-ul semnat din pasul 8 sau, fără niciun secret, cu "
                   "`POST /api/test-payments/ORDER_ID/complete` (există doar în mod test și răspunde `404` în rest).",
    "docs.sb_li2": "Secretul webhook-ului: setează `KRONVENUE_FAKE_WEBHOOK_SECRET` înainte să pornești serverul. "
                   "Dacă nu este setat, se folosește un secret aleator și merge doar scurtătura test-payments.",
    "docs.sb_li3": "Încasări: orice text se acceptă ca `account_ref`. Un server real cere un IBAN valid.",
    "docs.sb_li4": "Răspunsurile plății conțin `payment.test_mode` true și `payment.test_complete_path`.",
    "docs.sb_li5": "Emailurile se salvează ca fișiere `.eml` în dosarul de ieșire al serverului; se trimit doar dacă "
                   "serverul are SMTP configurat.",
    "docs.sb_li6": "`python run_dev.py --reset` creează o locație demo și afișează o singură dată cheia ei API. Nu "
                   "pune date reale ale clienților pe un server de test.",
    "docs.se_li1": "Ține `X-Venue-Key` doar pe serverul tău. Nu o pune niciodată într-o pagină web, aplicație "
                   "mobilă, depozit de cod sau jurnal. Dacă se scurge, evenimentele, codurile de ușă și rapoartele "
                   "locației sunt expuse: înlocuiește-o imediat (`replaceVenueKey` sau „Cheia de acces” din Panou).",
    "docs.se_li2": "Aceste apeluri API nu trimit antete CORS, deci browserele de pe alte site-uri nu le pot apela. "
                   "Apelează KronVenue din backend-ul tău și dă front-end-ului doar ce are nevoie.",
    "docs.se_li3": "Folosește HTTPS în producție.",
    "docs.se_li4": "Tokenurile biletelor, identificatorii comenzilor, tokenurile de invitație, codurile de ușă și "
                   "sesiunile scanerului sunt secrete la purtător. Trimite-le doar prin HTTPS, nu le loga și nu le "
                   "pune în analytics.",
    "docs.se_li5": "Manifestul conține cheia de semnare a evenimentului. Ține-l doar pe dispozitivul de la ușă. "
                   "Telefon pierdut: generează un cod de ușă nou (închide sesiunea telefonului); cheia evenimentului "
                   "în sine încă nu poate fi schimbată.",
    "docs.se_li6": "Validează și escapează tot ce afișezi din API: titlurile evenimentelor și numele locațiilor sunt "
                   "text scris de locații.",
    "docs.se_li7": "Nu reîncerca orb apelurile fără idempotență: `POST /api/venues` și `POST /api/events` nu au cheie "
                   "de idempotență, deci o reîncercare după un timeout poate crea un duplicat sau poate eșua cu „deja "
                   "înregistrat”. Citește mai întâi (`GET /api/venues/me/dashboard`) și abia apoi decide.",
    "docs.py_p": "Un flux complet cu `urllib` din biblioteca standard: creează o locație de test și un eveniment, "
                 "pornește plata, o confirmă cu un webhook semnat și scanează biletul de două ori. Setează "
                 "`KRONVENUE_URL` și `KRONVENUE_FAKE_WEBHOOK_SECRET`. Rulează-l doar pe un server de test.",
    "docs.rf_col_method": "Metodă", "docs.rf_col_path": "Cale", "docs.rf_col_auth": "Autentificare",
    "docs.rf_col_what": "Ce face",
    "docs.auth_none": "fără", "docs.auth_key": "cheia locației", "docs.auth_session": "sesiune scaner",
    "docs.auth_sig": "semnătură", "docs.auth_test": "fără, doar în mod test",
    "docs.op_createVenue": "Creează o locație și primește cheia API (afișată o singură dată).",
    "docs.op_getVenue": "Citește profilul locației, starea înscrierii și contoarele perioadei gratuite.",
    "docs.op_replaceVenueKey": "Înlocuiește cheia API a locației; cea veche nu mai merge din acel moment.",
    "docs.op_saveProfile": "Salvează numele, adresa, orașul, capacitatea și codul fiscal.",
    "docs.op_linkPayout": "Leagă contul de încasări (orice text în mod test, un IBAN pe un server real).",
    "docs.op_getDashboard": "Totaluri de vânzări pe eveniment, taxe și suma de plată a lunii.",
    "docs.op_createEvent": "Creează un eveniment ciornă, public sau privat.",
    "docs.op_publishEvent": "Publică o ciornă. Ocupă un loc din perioada gratuită cât timp mai există.",
    "docs.op_createDoorCode": "Generează un cod de ușă nou de 6 cifre pentru eveniment.",
    "docs.op_listPublicEvents": "Listează evenimentele publice, publicate și viitoare. Filtru opțional după oraș.",
    "docs.op_getPublicEvent": "Citește un eveniment, cu prețuri pentru 1 până la 10 bilete.",
    "docs.op_createCheckout": "Reține bilete și pornește plata. Idempotent prin idempotency_key.",
    "docs.op_getOrder": "Citește o comandă și, după plată, biletele ei.",
    "docs.op_completeTestPayment": "Marchează o comandă ca plătită fără furnizor. Doar în mod test.",
    "docs.op_receivePaymentWebhook": "Primește un eveniment de plată semnat de la furnizorul de plăți.",
    "docs.op_scannerLogin": "Schimbă codul de ușă pe o sesiune de scaner.",
    "docs.op_scannerManifest": "Descarcă cheia evenimentului și id-urile biletelor pentru scanare offline.",
    "docs.op_scannerScan": "Verifică un bilet.",
    "docs.op_scannerSync": "Trimite mai multe scanări strânse offline.",
    "docs.op_createSeatLayout": "Generează și atașează o sală cu locuri unui eveniment ciornă.",
    "docs.op_getSeatLayout": "Citește sala și starea fiecărui loc.",
    "docs.op_deleteSeatLayout": "Șterge sala: înapoi la intrare liberă.",
    "docs.op_getSeatMap": "Harta publică a sălii, cu starea fiecărui loc.",
    "docs.op_quoteSeats": "Calculează prețul unei selecții de locuri, cu taxa cumpărătorului.",
    "docs.op_cancelOrder": "Renunță la o comandă neplătită și eliberează locurile imediat.",
    "docs.op_listEventImages": "Afișul și galeria unui eveniment public.",
    "docs.op_listEventBundles": "Pachetele și produsele separate de vânzare la un eveniment (merch, mâncare și băuturi, "
                                "pachete de familie).",
    "docs.op_quoteBundles": "Calculează prețul pachetelor și al produselor înainte de plată, cu taxa cumpărătorului.",
    "docs.op_listOrderVouchers": "Voucherele (coduri QR) ale unei comenzi plătite cu pachete.",
    "docs.op_listEventPrices": "Categoriile de bilete ale unui eveniment cu cartelă de prețuri, pentru ora lui de început.",
    "docs.op_quotePrices": "Calculează prețul biletelor pe categorii (și pe locuri, și pentru membri) înainte de plată.",
    "docs.op_startMemberCheck": "Verificarea de membru, pasul 1: numărul cardului și emailul; un cod pleacă pe email.",
    "docs.op_verifyMemberCheck": "Verificarea de membru, pasul 2: codul, în schimbul unui token de membru.",
    "docs.op_getOrderLinks": "Pagina biletelor, fișierul de calendar și linkurile Add to Wallet ale unei comenzi.",
    "docs.gp_p": "Ce nu poate încă această versiune și limite la care să te aștepți. Nimic de aici nu este o promisiune "
                 "sau o dată: nu construi pe o funcție înainte să apară în fișierul OpenAPI.",
    "docs.gp_tag_na": "Încă indisponibil", "docs.gp_tag_limit": "Limită acum",
    "docs.gp_li1": "Fără webhook-uri de ieșire: repetă `GET /api/orders/ID`.",
    "docs.gp_li2": "Nu există apel pentru listarea comenzilor sau a biletelor, pentru retragerea unui eveniment ori "
                   "pentru anularea unui singur bilet. Modificarea și anularea unui eveniment și rambursarea comenzilor "
                   "(mereu integrală) le face localul din Panou, nu prin acest API documentat. Panoul dă doar totaluri "
                   "pe eveniment.",
    "docs.gp_li3": "Lista publică de evenimente nu are paginare și are un singur filtru, `city`.",
    "docs.gp_li4": "O cheie API se poate înlocui, dar nu se poate limita: nu există versionare a API-ului, limite pe "
                   "cheie sau chei cu drepturi limitate.",
    "docs.gp_li5": "Taxele se calculează, dar nu se încasează, și există doar un furnizor de plăți fals. Schema "
                   "webhook-ului unui furnizor real va fi documentată când se alege furnizorul.",
    "docs.gp_li6": "Plata este limitată pe adresă IP ({n} apeluri în {min} minute, se numără toți apelanții): un "
                   "server care vinde pentru mai multe locații împarte același buget. Încă nu există cotă pe locație "
                   "sau pe cheie.",
    "docs.gp_li7": "`POST /api/scanner/sync` primește {n} scanări pe apel, dar limita de {kib} KiB a corpului oprește "
                   "un apel la cam {k}. Trimite mai multe apeluri.",
    "docs.gp_li8": "Fișierul OpenAPI este doar în engleză; se traduc doar mesajele de eroare.",
    "docs.sx_p1": "O locație cu locuri numerotate (un teatru sau un cinema) dă evenimentului o sală cu locuri. "
                  "Serverul generează sala din câțiva parametri, deci nu desenezi niciodată locuri. Un eveniment fără "
                  "sală funcționează exact ca înainte.",
    "docs.sx_venue_h": "Atașează o sală (cheia locației)",
    "docs.sx_venue_p1": "`POST /api/events/ID/layout` generează locurile și le atașează unui eveniment ciornă (dacă îl "
                        "apelezi din nou, le înlocuiește). Trimite `kind` și parametrii de mai jos. "
                        "`vip_surcharge_bani` se adaugă la prețul locurilor VIP, iar `wheelchair_bani` stabilește "
                        "prețul locurilor pentru scaun cu rotile (implicit: prețul evenimentului). `capacity` devine "
                        "numărul de locuri, care nu poate depăși capacitatea locației.",
    "docs.sx_venue_p2": "`GET /api/events/ID/layout` întoarce sala și starea fiecărui loc, în orice stare a "
                        "evenimentului. `DELETE /api/events/ID/layout` revine la intrare liberă. Schimbarea sau "
                        "ștergerea sălii cere un eveniment ciornă la care nu s-a ținut sau vândut niciodată un loc, "
                        "altfel `409 not_active`.",
    "docs.sx_kinds_h": "Tipuri de sală", "docs.sx_col_kind": "kind", "docs.sx_col_front": "Față",
    "docs.sx_col_defaults": "Valori implicite",
    "docs.sx_front_stage": "scenă", "docs.sx_front_screen": "ecran",
    "docs.sx_params_h": "Parametrii sălii", "docs.sx_col_param": "Parametru", "docs.sx_col_range": "Permis",
    "docs.sx_param_rows": "Numărul de rânduri. Rândurile se numesc A B C D E F G H J K L M N P Q R S T U V W X Y Z, "
                          "apoi AA BB și tot așa (fără I și O).",
    "docs.sx_param_seats_first_row": "Locurile din primul rând.",
    "docs.sx_param_extra_per_row": "Câte locuri are un rând în plus față de cel dinainte (negativ: mai puține). "
                                   "Fiecare rând trebuie să rămână cu 1 până la {per_row} locuri.",
    "docs.sx_param_arc_deg": "Tipurile curbe: arcul pe care stau rândurile, în grade. Rândurile drepte îl ignoră.",
    "docs.sx_param_aisles": "Spații care împart fiecare rând în culoare + 1 secțiuni. Primul rând are nevoie de cel "
                            "puțin atâtea locuri.",
    "docs.sx_param_vip_rows": "Numărul de rânduri VIP, cel mult numărul de rânduri.",
    "docs.sx_param_vip_from": "La ce capăt al sălii sunt rândurile VIP.",
    "docs.sx_param_wheelchair": "Locuri pentru scaun cu rotile, luate de la cele două capete ale primului rând (cel "
                                "mult locurile acelui rând).",
    "docs.sx_total": "O sală are cel mult {max} de locuri în total.",
    "docs.sx_range": "de la {lo} la {hi}",
    "docs.sx_seat_h": "Locuri și prețuri",
    "docs.sx_seat_p": "Id-ul unui loc este rândul și numărul lui, de exemplu `E7`. Fiecare loc are un `type` "
                      "(`standard`, `vip` sau `wheelchair`), o `section`, un `price_bani` și coordonate de desen `x`, "
                      "`y` și `rot`, în lățimi de loc (scena sau ecranul este sus). Locurile standard costă cât "
                      "evenimentul, cele VIP adaugă `vip_surcharge_bani`, iar cele pentru scaun cu rotile costă "
                      "`wheelchair_bani` sau cât evenimentul. Prețurile se fixează când se atașează sala.",
    "docs.sx_buyer_h": "Arată harta și vinde locuri",
    "docs.sx_buyer_p1": "`GET /api/public/events/ID` al unui eveniment cu locuri nu are `quotes` (prețul depinde de "
                        "locuri), ci un obiect `seating` cu `seat_count`, `kind`, `prices`, `seats_url` și "
                        "`quote_url`.",
    "docs.sx_buyer_p2": "`GET /api/public/events/ID/seats` întoarce fiecare loc cu `status` (`available`, `held` sau "
                        "`sold`) și `counts`. O rezervare expirată apare imediat ca liberă, iar harta nu arată "
                        "niciodată cine ține un loc. Evenimentele private cer tokenul de invitație, ca de obicei. "
                        "Apelurile pentru locuri sunt limitate la {n} pe {min} minut pe adresă IP.",
    "docs.sx_buyer_p3": "`GET /api/public/events/ID/quote?seats=E7,E8` calculează prețul unei selecții de 1 până la "
                        "{max} locuri: prețul fiecărui loc, taxa cumpărătorului pe suma lor reală și totalul. Nu "
                        "spune nimic despre disponibilitate.",
    "docs.sx_checkout_h": "Plata cu locuri",
    "docs.sx_checkout_p1": "`POST /api/checkout` primește `seats`, de exemplu `[\"E7\", \"E8\"]`. Este obligatoriu "
                           "pentru un eveniment cu locuri și refuzat la oricare altul, iar `qty` trebuie să fie egal "
                           "cu numărul de locuri. Locurile se rețin {min} minute, împreună cu comanda.",
    "docs.sx_checkout_p2": "Dacă un loc a fost luat, răspunsul este `409 seat_taken`, cu `seats` care listează "
                           "id-urile locurilor ce nu mai sunt disponibile. Nu se reține nimic: alege alte locuri și "
                           "încearcă din nou. Aceeași `idempotency_key` cu același email, aceeași cantitate și "
                           "aceleași locuri întoarce aceeași comandă; cu alte locuri este `400 bad_input`.",
    "docs.sx_checkout_p3": "Răspunsul comenzii are apoi `seats` (id, rând, număr, secțiune, tip, preț), iar după ce "
                           "comanda este `paid` fiecare bilet are `seat`. Totalul este suma prețurilor locurilor plus "
                           "taxa cumpărătorului pe acea sumă; comisionul locației folosește prețul fiecărui loc, cu "
                           "aceleași trepte.",
    "docs.sx_cancel_h": "Renunțarea la o comandă",
    "docs.sx_cancel_p": "`POST /api/orders/ID/cancel` (fără cheie: identificatorul comenzii este secretul) renunță la "
                        "o comandă neplătită. Comanda devine `expired`, iar locurile ei sunt libere imediat, nu după "
                        "{min} minute. Anularea unei comenzi expirate este inofensivă; o comandă plătită nu poate fi "
                        "anulată (`409 not_active`). Merge pentru orice eveniment, cu locuri sau nu.",
    "docs.sx_trial_h": "Regula perioadei gratuite",
    "docs.sx_trial_p": "În perioada gratuită capacitatea este limitată la {m} de bilete, iar un eveniment cu locuri nu "
                       "poate fi limitat fără să ascundă locuri. Deci publicarea unui eveniment cu mai mult de {m} de "
                       "locuri cât timp mai există un loc gratuit răspunde `400 bad_input`, iar locul gratuit nu se "
                       "consumă. Atașează evenimentelor din perioada gratuită o sală de cel mult {m} de locuri.",
    "docs.sx_flow_h": "Pornire rapidă cu locuri",
    "docs.sx_flow_p": "Continuă cu același `BASE` și `KEY`. {n} apeluri: un eveniment ciornă, o sală, publicarea, "
                      "harta, un preț, o plată cu locuri, un al doilea cumpărător care pierde un loc, renunțarea la o "
                      "comandă, o nouă plată și achitarea (scurtătura din modul test).",
    "docs.sq1_h": "A. Creează un eveniment ciornă",
    "docs.sq1_p": "Sala îi va înlocui capacitatea.",
    "docs.sq2_h": "B. Atașează o sală",
    "docs.sq2_p": "O sală de proiecție cu {rows} rânduri a câte {per_row} locuri, ultimul rând VIP (+{vip}) și {wheel} "
                  "locuri pentru scaun cu rotile: {seats} de locuri, deci `capacity` devine {seats}. Răspunsul "
                  "conține evenimentul și harta completă (scurtată aici).",
    "docs.sq3_h": "C. Publică",
    "docs.sq3_p": "Un eveniment din perioada gratuită poate avea cel mult {m} de locuri; această sală are {seats}.",
    "docs.sq4_h": "D. Citește harta sălii",
    "docs.sq4_p": "Fără cheie. Fiecare loc, cu starea lui (scurtat aici).",
    "docs.sq5_h": "E. Calculează prețul unei selecții",
    "docs.sq5_p": "`B2` este un loc standard și `D3` un loc VIP: taxa se calculează pe suma lor.",
    "docs.sq6_h": "F. Plătește cu locuri",
    "docs.sq6_p": "`qty` este egal cu numărul de locuri. Locurile se rețin {min} minute.",
    "docs.sq7_h": "G. Un al doilea cumpărător vrea un loc ținut",
    "docs.sq7_p": "`409 seat_taken` listează locurile care nu mai sunt disponibile.",
    "docs.sq8_h": "H. Renunță la prima comandă",
    "docs.sq8_p": "Locurile ei sunt din nou libere imediat.",
    "docs.sq9_h": "I. Plătește din nou",
    "docs.sq9_p": "Aceleași locuri cu o nouă cheie de idempotență: acum merge.",
    "docs.sq10_h": "J. Achită și citește biletele",
    "docs.sq10_p": "Doar pe servere de test. Fiecare bilet are acum `seat`.",
}

i18n.register("docs.", _RO, _EN)

# --------------------------------------------------------------------------- small rendering helpers

_CODE = re.compile(r"`([^`]+)`")
esc = pages.esc


def T(lang: str, key: str, **kw) -> str:
    """Escaped text from the strings table; `code` between backticks becomes <code>code</code> (escaped first)."""
    return _CODE.sub(r"<code>\1</code>", esc(i18n.tr(lang, key, **kw)))


def _num(n: int, lang: str) -> str:
    return f"{n:,}".replace(",", "." if lang == "ro" else ",")


def _pct(bps: int, lang: str) -> str:
    whole, rem = divmod(bps, 100)
    txt = str(whole) if rem == 0 else f"{whole}.{rem:02d}".rstrip("0")
    return txt.replace(".", ",") if lang == "ro" else txt


def _table(caption: str, head: list[str], rows: list[list[str]], *, hide_caption: bool = False,
           row_header: bool = True) -> str:
    cap_cls = ' class="sr"' if hide_caption else ""
    th = "".join(f'<th scope="col">{h}</th>' for h in head)
    body = []
    for r in rows:
        cells = []
        for i, c in enumerate(r):
            cells.append(f'<th scope="row">{c}</th>' if i == 0 and row_header else f"<td>{c}</td>")
        body.append("<tr>" + "".join(cells) + "</tr>")
    return (f'<div class="tablewrap" tabindex="0" role="region" aria-label="{caption}">'
            f'<table class="ref"><caption{cap_cls}>{caption}</caption><thead><tr>{th}</tr></thead>'
            f'<tbody>{"".join(body)}</tbody></table></div>')


def _codebox(text: str, label: str, attrs: dict | None = None) -> str:
    extra = "".join(f' data-{k}="{esc(v)}"' for k, v in (attrs or {}).items())
    return (f'<div class="codebox"><div class="codebar"><span class="tag">{esc(label)}</span></div>'
            f'<pre class="code" tabindex="0"{extra}><code>{esc(text.rstrip(chr(10)))}</code></pre></div>')


def _rl(app, name: str) -> tuple[int, int]:
    """(limit, window in minutes) of one of the app's rate limiters: the live numbers, not copies."""
    rl = app.rl[name]
    return rl.limit, max(1, round(rl.window / 60))


def _fake_id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


# --------------------------------------------------------------------------- examples (all values are fake)

class Examples:
    """Well-formed fake values for the OpenAPI examples and the page. Ids, key, token, session and door code are
    obvious placeholders (zeros, EXAMPLE_...), so none of them can open a real venue, order or door."""

    KEY = "kv_" + "EXAMPLE_NOT_A_REAL_KEY_" + "0" * 20          # same shape as a real key: kv_ + 43 characters
    SESSION = "EXAMPLE_SESSION_NOT_REAL_" + "0" * 18             # 43 characters like a real session
    TOKEN = "A" * 43                                             # base64url of 32 zero bytes: never a real ticket
    EVENT_KEY = "A" * 43 + "="
    DOOR_CODE = "123456"
    VENUE_ID, EVENT_ID, ORDER_ID, TICKET_ID = _fake_id(1), _fake_id(2), _fake_id(3), _fake_id(4)
    EMAIL, TITLE, PRICE, CAPACITY, VENUE_CAPACITY = "owner@example.com", "Concert Indie Live", 3000, 50, 120
    IBAN = "RO49AAAA1B31007593840000"

    def __init__(self, app):
        now = app.now()
        start = (now + timedelta(days=30)).replace(hour=20, minute=0, second=0, microsecond=0)
        self.start_in = start.strftime(ISO_IN_FMT)
        self.start = start.strftime(ISO_FMT)
        self.now = now.strftime(ISO_FMT)
        self.hold = (now + timedelta(seconds=engine.HOLD_SECONDS)).strftime(ISO_FMT)
        self.quote = pricing.quote_order(self.PRICE, 1)

    # --- venue
    def venue(self, onboarding: str = "active") -> dict:
        paid = onboarding == "active"
        return {"venue_id": self.VENUE_ID, "owner_email": self.EMAIL, "name": "Club Demo",
                "address": "Str. Exemplu 1", "city": "Brasov", "capacity": self.VENUE_CAPACITY,
                "company_tax_id": "RO12345678", "onboarding": onboarding, "payout_linked": paid,
                "payout_masked": "..." + self.IBAN[-4:] if paid else None,
                "free_events_used": 0, "free_events_left": pricing.FREE_EVENTS,
                "free_events_total": pricing.FREE_EVENTS, "free_event_max_tickets": pricing.FREE_EVENT_MAX_TICKETS}

    # --- events
    def event(self, *, status: str = "published", owner: bool = False, quotes: bool = False) -> dict:
        out = {"id": self.EVENT_ID, "event_id": self.EVENT_ID, "title": self.TITLE, "starts_at": self.start,
               "price_bani": self.PRICE, "currency": "RON", "capacity": self.CAPACITY, "remaining": self.CAPACITY,
               "visibility": "public", "status": status,
               "venue": {"name": "Club Demo", "address": "Str. Exemplu 1", "city": "Brasov"}, "require_phone": True,
               "min_age": None}
        if quotes:
            out["quotes"] = [{"qty": q, "subtotal_bani": z.subtotal, "buyer_fee_bani": z.buyer_fee,
                              "total_bani": z.total}
                             for q in range(1, engine.MAX_QTY + 1) for z in [pricing.quote_order(self.PRICE, q)]]
        if owner:
            published = status == "published"
            out.update({"sold": 0, "tier": "free_trial" if published else None, "flat_fee_bani": 0,
                        "published_at": self.now if published else None})
        return out

    def event_summary(self) -> dict:
        return {"id": self.EVENT_ID, "title": self.TITLE, "starts_at": self.start}

    # --- orders
    def payment(self) -> dict:
        return {"provider": "fake",
                "instructions": "Test mode: no real payment. Use the test button to mark this order as paid.",
                "test_complete_path": f"/api/test-payments/{self.ORDER_ID}/complete", "test_mode": True}

    def ticket(self) -> dict:
        return {"ticket_id": self.TICKET_ID, "id": self.TICKET_ID, "token": self.TOKEN, "used_at": None,
                "void": False}

    def order(self, *, paid: bool = False) -> dict:
        q = self.quote
        out = {"status": "paid" if paid else "pending", "qty": 1, "subtotal_bani": q.subtotal,
               "buyer_fee_bani": q.buyer_fee, "total_bani": q.total, "hold_expires_at": self.hold,
               "event_id": self.EVENT_ID, "order_id": self.ORDER_ID, "id": self.ORDER_ID}
        if paid:
            out["tickets"] = [self.ticket()]
        else:
            out["payment"] = self.payment()
        out["event"] = self.event_summary()
        return out

    # --- door
    def scan(self, result: str = "accepted") -> dict:
        return {"result": result, "ticket_id": self.TICKET_ID, "first_scanned_at": self.now}

    def webhook(self) -> dict:
        return {"psp_event_id": "evt_0001", "order_id": self.ORDER_ID, "psp_ref": "ref_0001", "paid": True,
                "amount_bani": self.quote.total, "currency": "RON"}

    def dashboard(self) -> dict:
        row = self.event(owner=True)
        row["sold"], row["remaining"] = 1, self.CAPACITY - 1
        return {"venue": self.venue(), "events": [{
            "event": row, "sold": 1, "held": 0, "remaining": self.CAPACITY - 1, "gross_bani": self.PRICE,
            "buyer_fees_bani": self.quote.buyer_fee, "commission_bani": 0, "refund_due_orders": 0}],
            "month_tickets": 0, "month_total_due_bani": 0, "payment_issues": {"open": 0, "items": []}}

    # --- reserved seating (built from ext_seating's own generator, so the example is a real layout)
    SEAT_EVENT_ID, SEAT_ORDER_ID = _fake_id(5), _fake_id(6)
    SEAT_TICKETS = (_fake_id(7), _fake_id(8))
    SEAT_TITLE = "Cinema night"
    SEAT_KIND = "screening_room"
    SEAT_PARAMS = {"rows": 4, "seats_first_row": 6, "vip_rows": 1, "wheelchair": 2}
    VIP_SURCHARGE = 1000
    SEAT_PICK = ("B2", "D3")

    def seat_layout(self) -> dict:
        return ext_seating.generate_layout(self.SEAT_KIND, self.SEAT_PARAMS)

    def seat_price(self, seat_type: str) -> int:
        return self.PRICE + (self.VIP_SURCHARGE if seat_type == "vip" else 0)

    def seat_count(self) -> int:
        return len(self.seat_layout()["seats"])

    def seat_event(self, *, status: str = "published", capacity: int | None = None, owner: bool = True) -> dict:
        out = self.event(status=status, owner=owner)
        cap = self.seat_count() if capacity is None else capacity
        out.update({"id": self.SEAT_EVENT_ID, "event_id": self.SEAT_EVENT_ID, "title": self.SEAT_TITLE,
                    "capacity": cap, "remaining": cap})
        return out

    def seat_prices(self) -> dict:
        types = sorted({s["type"] for s in self.seat_layout()["seats"]})
        return {t: self.seat_price(t) for t in types}

    def seat_map(self) -> dict:
        lay = self.seat_layout()
        seats = [{"id": s["id"], "row": s["row"], "number": s["number"], "section": s["section"], "type": s["type"],
                  "price_bani": self.seat_price(s["type"]), "x": s["x"], "y": s["y"], "rot": s["rot"],
                  "status": "available"} for s in lay["seats"]]
        return {"event_id": self.SEAT_EVENT_ID, "kind": lay["kind"], "seat_count": len(seats),
                "hold_seconds": engine.HOLD_SECONDS,
                "layout": {"front": lay["front"], "sections": lay["sections"], "rows": lay["rows"],
                           "bounds": lay["bounds"], "params": lay["params"]},
                "prices": self.seat_prices(), "counts": {"available": len(seats), "held": 0, "sold": 0},
                "seats": seats}

    def seat_detail(self) -> dict:
        out = self.seat_event(owner=False)
        out["seating"] = {"seat_count": self.seat_count(), "kind": self.SEAT_KIND, "prices": self.seat_prices(),
                          "seats_url": f"/api/public/events/{self.SEAT_EVENT_ID}/seats",
                          "quote_url": f"/api/public/events/{self.SEAT_EVENT_ID}/quote"}
        return out

    def _picked(self) -> list:
        by_id = {s["id"]: s for s in self.seat_layout()["seats"]}
        return [by_id[i] for i in self.SEAT_PICK]

    def seat_quote(self) -> dict:
        picked = self._picked()
        q = pricing.quote_subtotal(sum(self.seat_price(s["type"]) for s in picked))
        return {"event_id": self.SEAT_EVENT_ID, "qty": len(picked), "subtotal_bani": q.subtotal,
                "buyer_fee_bani": q.buyer_fee, "total_bani": q.total,
                "seats": [{"id": s["id"], "row": s["row"], "number": s["number"], "type": s["type"],
                           "price_bani": self.seat_price(s["type"])} for s in picked]}

    def order_seats(self) -> list:
        return [{"id": s["id"], "row": s["row"], "number": s["number"], "section": s["section"], "type": s["type"],
                 "price_bani": self.seat_price(s["type"])} for s in self._picked()]

    def seat_order(self, status: str = "pending", *, plain: bool = False) -> dict:
        """A seated order: pending (with `payment`), paid (tickets bound to seats) or expired (after cancel).
        `plain` is the shape the test-payment shortcut answers with: no `event`, no `seats`, tickets without `seat`."""
        q = self.seat_quote()
        out = {"status": status, "qty": q["qty"], "subtotal_bani": q["subtotal_bani"],
               "buyer_fee_bani": q["buyer_fee_bani"], "total_bani": q["total_bani"], "hold_expires_at": self.hold,
               "event_id": self.SEAT_EVENT_ID, "order_id": self.SEAT_ORDER_ID, "id": self.SEAT_ORDER_ID}
        seats = self.order_seats()
        if status == "paid":
            out["tickets"] = [{"ticket_id": tid, "id": tid, "token": self.TOKEN, "used_at": None, "void": False,
                               **({} if plain else {"seat": seat})} for tid, seat in zip(self.SEAT_TICKETS, seats)]
        if status == "pending":
            pay = self.payment()
            pay["test_complete_path"] = f"/api/test-payments/{self.SEAT_ORDER_ID}/complete"
            out["payment"] = pay
        if not plain:
            out["event"] = {"id": self.SEAT_EVENT_ID, "title": self.SEAT_TITLE, "starts_at": self.start}
            out["seats"] = seats if status != "expired" else []
        return out

    @classmethod
    def seat_taken_example(cls) -> dict:
        return {"error": "seat_taken", "message": i18n.EN["seat.e_taken"].format(seats=cls.SEAT_PICK[0]),
                "seats": [cls.SEAT_PICK[0]]}

    def seat_taken(self) -> dict:
        return self.seat_taken_example()


# --------------------------------------------------------------------------- pricing facts (from pricing.py)

def _band_rows() -> list[tuple[int, int | None, int, int]]:
    """(first ticket, last ticket or None for open-ended, bps, min_bani) per commission band."""
    rows, lo = [], 1
    for i, b in enumerate(pricing.BANDS):
        last = i == len(pricing.BANDS) - 1
        rows.append((lo, None if last else b.up_to, b.bps, b.min_bani))
        lo = b.up_to + 1
    return rows


def pricing_facts() -> dict:
    return {
        "currency": "RON", "unit": "bani",
        "free_trial": {"events_per_venue": pricing.FREE_EVENTS, "max_tickets_per_event": pricing.FREE_EVENT_MAX_TICKETS,
                       "flat_fee_bani": 0, "commission": "none",
                       "applies_to": "paid events; a free-entry event (price_bani 0) never takes a slot and is never capped"},
        "flat_fee_after_trial": {"small_event_bani": pricing.FLAT_FEE_SMALL_BANI, "big_event_bani": pricing.FLAT_FEE_BIG_BANI,
                                 "big_event_if_capacity_above": pricing.BIG_EVENT_MIN_CAPACITY},
        "commission_bands": [{"from_ticket": lo, "to_ticket": hi, "rate_bps": bps, "min_bani_per_ticket": mn}
                             for lo, hi, bps, mn in _band_rows()],
        "commission_scope": "paid tickets sold by the venue in the calendar month, each band applies only to the "
                            "tickets inside it; free tickets and free-trial events carry none",
        "buyer_fee": {"rate_bps": pricing.BUYER_FEE_BPS, "fixed_bani_per_order": pricing.BUYER_FEE_FIXED_BANI,
                      "applies_to": "paid orders only (a free order has no fee)"},
        "collected": False,
        "note": "Fees are calculated and reported (dashboard) but not collected yet in this version.",
    }


# --------------------------------------------------------------------------- OpenAPI: schemas

def _ref(name: str) -> dict:
    return {"$ref": f"#/components/schemas/{name}"}


def _t(type_, description: str | None = None, **kw) -> dict:
    d = {"type": type_}
    if description:
        d["description"] = description
    d.update(kw)
    return d


def _obj(props: dict, required: list | None = None, description: str | None = None) -> dict:
    d = {"type": "object"}
    if description:
        d["description"] = description
    d["required"] = list(props if required is None else required)
    d["properties"] = props
    return d


ERROR_CODES = ["bad_input", "bad_json", "bad_payload", "unauthorized", "bad_signature", "forbidden", "not_found",
               "method_not_allowed", "not_active", "sold_out", "expired", "event_cancelled", "too_large", "unsupported_media_type",
               "rate_limited", "server_error", "payments_unavailable", *buyer.API_CODES]
SEAT_ERROR_CODES = ["seat_taken"]
ORDER_STATUSES = ["pending", "paid", "expired", "refund_due", "refunded"]
SCAN_RESULTS = ["accepted", "duplicate", "forged", "wrong_event", "void"]
SEAT_TYPES = ["standard", "vip", "wheelchair"]
SEAT_STATUSES = ["available", "held", "sold"]


def error_codes(seating: bool, extra=frozenset()) -> list:
    """`extra`: the EXT_OPS operation ids the app serves (their error codes join the list)."""
    return ERROR_CODES + (SEAT_ERROR_CODES if seating else []) + [r[0] for r in EXT_ERROR_ROWS if r[4] in extra]


def _schemas(seating: bool = False, extra=frozenset()) -> dict:
    s = _base_schemas()
    if seating:
        _add_seating_schemas(s)
    if extra:
        _add_extra_schemas(s, extra)
    s["Error"]["properties"]["error"]["enum"] = error_codes(seating, extra)
    return s


def _nullable_obj(props: dict, required: list | None = None, description: str | None = None) -> dict:
    d = _obj(props, required, description)
    d["type"] = ["object", "null"]
    return d


# the schemas _add_extra_schemas may add (tests/test_apidocs.py compares the plain app's document with this list)
EXTRA_SCHEMAS = ("EventImage", "EventImages", "BundleVariant", "BundleCatalogue", "BundleLine", "BundleQuoteRequest",
                 "BundleQuote", "OrderLine", "Voucher", "OrderVouchers", "PriceCategory", "EventPrices",
                 "PriceQuoteRequest", "PricePoints", "PriceTicket", "PriceQuote", "MemberStartRequest", "MemberStart",
                 "MemberVerifyRequest", "MemberVerify", "OrderLinks")


def _add_extra_schemas(s: dict, extra: set) -> None:
    """Schemas of the EXT_OPS routes the app serves, and the optional checkout fields and answer parts they bring.
    Shapes are the handlers' own (ext_posters.list_json, ext_bundles.public_data / line_texts / voucher_json,
    ext_prices.public_categories / ticket_lines, ext_members.api_start / api_verify, ext_wallet.links)."""
    ident, bani, ts = _ref("Id"), _ref("Bani"), _ref("Timestamp")
    num = _t("integer", minimum=0)
    yes = _t("boolean")
    text = _t("string")
    co, order = s["CheckoutRequest"]["properties"], s["Order"]["properties"]
    err = s["Error"]["properties"]
    if "listEventImages" in extra:
        s["EventImage"] = _obj({
            "id": _t("string", "32 hex characters.", pattern="^[0-9a-f]{32}$"), "event_id": ident,
            "position": _t("integer", "1 is the poster.", minimum=1), "poster": yes,
            "mime": _t("string", enum=["image/jpeg", "image/png", "image/webp"]), "width": num, "height": num,
            "bytes": num, "alt": _obj({"ro": _t(["string", "null"]), "en": _t(["string", "null"])},
                                      description="Alternative text per language (null: not set)."),
            "url": _t("string", "Path of the image file (immutable: a new upload gets a new id)."), "created_at": ts})
        s["EventImages"] = _obj({
            "event_id": ident, "images": _t("array", "In order; the first one is the poster.", items=_ref("EventImage")),
            "limits": _obj({"max_images": num, "min_side": num, "max_side": num, "max_bytes": num,
                            "types": _t("array", items=text)}, description="What an upload may be (venue side).")})
    if "listEventBundles" in extra:
        s["BundleVariant"] = _obj({"id": ident, "label": _t("string", "'M', 'Vinyl'; empty for an item without "
                                                                     "options."),
                                   "left": _t(["integer", "null"], "Stock left; null = unlimited.", minimum=0),
                                   "sold_out": yes})
        item = _obj({"id": _t("string", "The bundle item's id: the key of `choices` in a bundle line.",
                              pattern=api.ID_RE.pattern),
                     "name": text, "qty": num, "option": _t("string", "The option's name ('Size'), or empty."),
                     "chooses": _t("boolean", "The buyer picks the variant (send it in `choices`)."),
                     "per_person": _t("boolean", "Family packs: multiplied by the number of people."),
                     "variants": _t("array", items=_ref("BundleVariant")), "age_restricted": yes})
        perk = _obj({"label": text, "qty": num, "station_kind": _t("string", enum=["bar", "merch", "other"]),
                     "per_person": yes, "age_restricted": yes})
        size = _obj({"size": _t("integer", minimum=1), "price_bani": bani, "separate_bani": bani, "save_bani": bani})
        bundle = _obj({
            "id": ident, "kind": _t("string", enum=["custom", "food", "ticket_food", "ticket_merch", "family"]),
            "name": text, "description": text, "note": text,
            "price_bani": _t("integer", "Family packs: the price of the smallest size.", minimum=0),
            "ticket_qty": _t("integer", "Tickets in one bundle (0: food and drinks, no ticket).", minimum=0),
            "sizes": _t("array", "Family packs only: one price per number of people.", items=size),
            "separate_bani": _t("integer", "What the same things cost bought one by one.", minimum=0),
            "save_bani": bani, "max_per_order": num, "left": _t(["integer", "null"], minimum=0),
            "sold_out": yes, "age_restricted": _t("boolean", "Holds an 18+ item or perk: checkout then needs "
                                                              "`age_confirmed`."),
            "items": _t("array", items=item), "perks": _t("array", "Vouchers for the bar or the merch table.",
                                                       items=perk)})
        addon = _obj({"id": ident, "name": text, "description": text, "price_bani": bani,
                      "option": text, "category": _t("string", enum=["merch", "stationery", "media", "concession",
                                                                     "other"]),
                      "variants": _t("array", items=_ref("BundleVariant")), "age_restricted": yes})
        s["BundleCatalogue"] = _obj({
            "event_id": ident, "seated": _t("boolean", "Bundles are not sold for events with numbered seats (both "
                                                        "lists are then empty)."),
            "ticket_price_bani": bani, "max_tickets": num, "min_age": _t(["integer", "null"], enum=[16, 18, None]),
            "bundles": _t("array", items=bundle), "addons": _t("array", "Items sold on their own.", items=addon)},
            description="What the event offers besides plain tickets, in the request's language.")
        s["BundleLine"] = _obj({
            "kind": _t("string", enum=["bundle", "addon"]),
            "bundle_id": _t("string", "kind bundle.", pattern=api.ID_RE.pattern),
            "choices": _t("object", "kind bundle: bundle item id to the chosen variant id.",
                          additionalProperties=_t("string", pattern=api.ID_RE.pattern)),
            "size": _t("integer", "kind bundle, family packs only: the number of people (one of `sizes`).",
                       minimum=1, maximum=engine.MAX_QTY),
            "item_id": _t("string", "kind addon.", pattern=api.ID_RE.pattern),
            "variant_id": _t("string", "kind addon.", pattern=api.ID_RE.pattern),
            "qty": _t("integer", minimum=1, maximum=engine.MAX_QTY)}, required=["kind", "qty"],
            description="A bundle: `kind`, `bundle_id`, `qty`, `choices` (and `size`). An add-on: `kind`, `item_id`, "
                        "`variant_id`, `qty`. Other fields are refused.")
        s["BundleQuoteRequest"] = _obj({
            "qty": _t("integer", "Plain tickets besides the bundles (default 0).", minimum=0, maximum=engine.MAX_QTY),
            "lines": _t("array", items=_ref("BundleLine"))}, required=["lines"])
        s["OrderLine"] = _obj({
            "kind": _t("string", enum=["tickets", "bundle", "addon"]), "name": text,
            "variant": _t("string", "Add-ons: the chosen variant."),
            "detail": _t("array", "Bundles: the included items with the chosen options.", items=text),
            "qty": _t("integer", minimum=1), "size": _t(["integer", "null"], "Family packs: the number of people."),
            "unit_price_bani": bani, "total_bani": bani},
            description="A line as the buyer reads it (names and prices as they were at checkout).")
        s["BundleQuote"] = _obj({
            "tickets": _t("integer", "Tickets the order would issue.", minimum=0), "subtotal_bani": bani,
            "buyer_fee_bani": bani, "total_bani": bani, "lines": _t("array", items=_ref("OrderLine")),
            "age": _t(["integer", "null"], "The age the buyer must confirm at checkout (`age_confirmed`), or null.",
                      enum=[16, 18, None])})
        s["Voucher"] = _obj({
            "id": ident, "kind": _t("string", enum=["perk", "merch"]), "label": text, "variant_label": text,
            "station_kind": _t("string", enum=["bar", "merch", "other"]),
            "status": _t("string", enum=["unused", "redeemed", "void"]),
            "redeemed_at": _t(["string", "null"], format="date-time"), "age_restricted": yes,
            "token": _t("string", "What the voucher's QR code encodes (a bearer secret). A ticket token never works "
                                  "as a voucher.")})
        s["OrderVouchers"] = _obj({"order_id": ident, "vouchers": _t("array", "Empty until the order is paid.",
                                                                       items=_ref("Voucher"))})
        co["lines"] = _t("array", "Bundles and add-ons (see `listEventBundles`). Not for events with numbered seats; "
                                  "not together with `categories` or `member_token`.", maxItems=20,
                         items=_ref("BundleLine"))
        co["age_confirmed"] = _t("boolean", "The buyer ticked \"I confirm that I am N or older\". Needed (only JSON "
                                            "`true` counts) when the event has `min_age` or the lines hold an 18+ item; "
                                            "otherwise `400 age_required`.")
        co["age_lang"] = _t("string", "The language of the sentence the buyer saw.", enum=["ro", "en"])
        co["lines"]["description"] += (" With `lines`, `qty` counts the plain tickets besides them and may be 0 (a food "
                                       "and drinks pre-order, or tickets that all come in bundles).")
        order["qty"] = _t("integer", "Tickets; 0 for a food and drinks pre-order.", minimum=0, maximum=engine.MAX_QTY)
        order["lines"] = _t("array", "Checkout with `lines` only: what the order bought.", items=_ref("OrderLine"))
        err["age"] = _t("integer", "Only with `age_required`: the age to confirm.", enum=[16, 18])
    if "listEventPrices" in extra:
        s["PriceCategory"] = _obj({"key": text, "label": _t("string", "With the ages when the category has them."),
                                   "price_bani": bani, "requires_id_check": _t("boolean", "The door checks an ID.")})
        s["EventPrices"] = _obj({
            "event_id": ident, "seated": yes, "format": _t(["string", "null"], "2D, 3D, IMAX, 4DX, live, other."),
            "band": _t(["string", "null"], "The time band of the start, in the request's language."),
            "day_rule": _t(["string", "null"], "The day rule that applies (weekend, a holiday ...)."),
            "categories": _t("array", "Empty: the event has no price card (one price for everyone). The first one is "
                                      "the default.", items=_ref("PriceCategory")),
            "max_tickets": num,
            "members": _nullable_obj({"name": text, "max_tickets": _t("integer", "Member-price tickets per member and "
                                                                                 "event.", minimum=0)},
                                     description="The venue's loyalty programme, when it has members (else null).")},
            required=["event_id", "seated", "format", "categories", "max_tickets", "members"])
        s["PriceQuoteRequest"] = _obj({
            "categories": _t("array", "One category key per ticket (seats: in the order of `seats`).", minItems=1,
                             maxItems=engine.MAX_QTY, items=text),
            "seats": _t("array", "Seated events: the seat ids.", minItems=1, maxItems=engine.MAX_QTY, items=text),
            "member_token": _t("string", "From `verifyMemberCheck`."),
            "use_points": _t("boolean", "With a `member_token`: the member's points pay what they can of the tickets "
                                        "(see `PricePoints`).")}, required=[])
        s["PricePoints"] = _nullable_obj({
            "balance": _t("integer", "The member's points before this order.", minimum=0),
            "value_bani": _t("integer", "What 100 points are worth at this venue, in bani (0: points cannot pay).",
                             minimum=0),
            "used": _t("integer", "Points this order uses (`use_points`).", minimum=0),
            "bani": _t("integer", "What they take off the tickets.", minimum=0)},
            description="With a `member_token`. Points pay the dearest ticket first; what is left to pay by card is "
                        "never under 2.00 RON (then fewer points are used). They are held when the order is made and "
                        "come back if it is never paid or is refunded.")
        s["PriceTicket"] = _obj({
            "category": text, "label": text, "price_bani": _t("integer", "What is paid for this ticket.", minimum=0),
            "points_bani": _t("integer", "What points paid of this ticket (price quote; 0 otherwise).", minimum=0),
            "category_bani": _t("integer", "The category's price before the member price and the seat.", minimum=0),
            "surcharge_bani": _t("integer", "The seat's difference to a standard seat (VIP surcharge), added."),
            "member": _t("boolean", "This ticket got the member price."), "requires_id_check": yes,
            "seat": _t(["string", "null"], "The seat id, or null.")})
        s["PriceQuote"] = _obj({
            "event_id": ident, "tickets": _t("array", items=_ref("PriceTicket")), "subtotal_bani": bani,
            "buyer_fee_bani": bani, "total_bani": bani,
            "member": _nullable_obj({"tier": text, "applied": num, "left": num},
                                    description="With a `member_token`: how many tickets got the member price."),
            "points": _ref("PricePoints")})
        co["categories"] = _t("array", "Events with a price card: one category key per ticket (`qty` of them; with "
                                       "seats, the n-th belongs to the n-th seat). Without it every ticket is the "
                                       "default category.", minItems=1, maxItems=engine.MAX_QTY, items=text)
        co["member_token"] = _t("string", "From `verifyMemberCheck`: member prices on at most `max_tickets` tickets. A "
                                          "bad or expired token is `400 member_token`.")
        co["use_points"] = _t("boolean", "With `member_token`: pay part or all of the tickets with the member's points "
                                         "(as `quotePrices` shows them).")
        order["points"] = _t("object", "Checkout with `use_points` only: the points the order holds or spent.",
                             properties={"used": num, "bani": bani,
                                         "status": _t("string", enum=["held", "spent", "released", "returned"])})
        order["ticket_prices"] = _t("array", "Checkout with `categories` or `member_token` only: each ticket's "
                                             "category and price.", items=_ref("PriceTicket"))
    if "startMemberCheck" in extra:
        s["MemberStartRequest"] = _obj({"card_number": text, "email": _t("string", format="email")})
        s["MemberStart"] = _obj({"challenge_id": ident, "expires_in": _t("integer", "Seconds.", minimum=1),
                                 "sent_to": _t("string", "The address masked (o***@example.com).")},
                                description="The same answer whether or not the card and e-mail matched.")
        s["MemberVerifyRequest"] = _obj({"challenge_id": ident, "code": _t("string", pattern="^[0-9]{6}$")})
        s["MemberVerify"] = _obj({
            "member_token": _t("string", "Send it as `member_token` (price quote, checkout). Only at this venue."),
            "expires_in": _t("integer", "Seconds.", minimum=1), "tier": text, "tier_name": text,
            "max_tickets": num, "left": _t("integer", "Member-price tickets still allowed at this event.", minimum=0),
            "points": _t("integer", "The member's points.", minimum=0),
            "points_value_bani": _t("integer", "What 100 points are worth here, in bani (0: they cannot pay).",
                                    minimum=0)})
        err["left"] = _t("integer", "Only with `code_wrong`: tries left.", minimum=0)
    if "getOrderLinks" in extra:
        s["OrderLinks"] = _obj({
            "order_id": ident, "status": _t("string", enum=ORDER_STATUSES),
            "ticket_page": _t("string", "The buyer's ticket page (absolute URL)."),
            "calendar": _t(["string", "null"], "An .ics file for the event; null until the order is paid with a valid "
                                               "ticket."),
            "tickets": _t("array", "Valid tickets of a paid order.", items=_obj({
                "ticket_id": ident,
                "apple_wallet": _t(["string", "null"], "Add to Apple Wallet (.pkpass), when it is configured and the "
                                                       "ticket was not scanned yet; else null."),
                "google_wallet": _t(["string", "null"], "Add to Google Wallet (a redirect), same rule.")}))})
    if "consent" in extra:          # ext_consent: the two optional news boxes, stored only after a successful sale
        co["marketing_email"] = _t("boolean", "The buyer ticked the venue's (optional, never pre-ticked) news box for "
                                              "e-mail. Only JSON `true` counts; it never changes the sale.")
        co["marketing_sms"] = _t("boolean", "The same for SMS (needs a valid phone).")
        co["consent_version"] = _t("string", "The version of the wording the buyer saw (the event page's "
                                             "`data-version`); an unknown one stores nothing.")
        co["consent_lang"] = _t("string", "The language of the wording shown.", enum=["ro", "en"])
        state = _t("string", enum=["subscribed", "pending_confirmation", "unknown_text_version", "needs_email",
                                   "needs_phone"])
        order["marketing"] = _obj({"email": state, "sms": state}, required=[],
                                  description="Only when a news box was ticked: what was stored per channel "
                                              "(`pending_confirmation`: the e-mail confirmation link was sent).")


def _add_seating_schemas(s: dict) -> None:
    """Reserved seating: new schemas, plus optional fields on Error, PublicEventDetail, CheckoutRequest, Order, Ticket."""
    ident, bani = _ref("Id"), _ref("Bani")
    kinds, vip_from = list(ext_seating.KINDS), list(ext_seating.VIP_FROM)
    seat_pattern = engine._SEAT_ID_RE.pattern          # 1-2 row letters and 1-3 digits
    seat_id = _t("string", "Seat id: the row letters and the number, e.g. E7.", pattern=seat_pattern)
    seat_in = _t("string", "Seat id, e.g. E7 (letters in any case).", pattern=seat_pattern.replace("A-Z", "A-Za-z"))
    seat_type = _t("string", enum=SEAT_TYPES)
    s["Error"]["properties"]["error"]["enum"] = error_codes(True)
    s["Error"]["properties"]["seats"] = _t("array", "Only with `seat_taken`: the seat ids that are no longer "
                                           "available.", items=_t("string"))
    detail = s["PublicEventDetail"]
    detail["properties"]["seating"] = _ref("SeatSummary")
    detail["required"] = [k for k in detail["required"] if k != "quotes"]  # a seated event has no quotes
    detail["description"] = ("`quotes` for general-admission events; `seating` instead for events with numbered "
                             "seats (the price depends on the seats chosen).")
    s["CheckoutRequest"]["properties"]["seats"] = _t(
        "array", "Seat ids, e.g. [\"E7\", \"E8\"]. Required for an event with a seat layout, refused for any other; "
        "`qty` must equal the number of seats.", minItems=1, maxItems=engine.MAX_QTY, items=seat_in)
    s["Ticket"]["properties"]["seat"] = _ref("OrderSeat")
    s["Order"]["properties"]["seats"] = _t(
        "array", "Seated orders only: the seats of the order (empty after the order was given up).",
        items=_ref("OrderSeat"))
    s["OrderSeat"] = _obj({"id": seat_id, "row": _t("string"), "number": _t("integer", minimum=1),
                           "section": _t("integer", minimum=1), "type": seat_type, "price_bani": bani},
                          description="One seat of an order or ticket.")
    # The door scanner: a seated ticket also says where its seat is. General-admission answers are unchanged.
    scan_seat = _obj({"id": seat_id, "row": _t("string"), "number": _t("integer", minimum=1), "type": seat_type},
                     description="Seated tickets only: the row and number to show the door staff (the app writes "
                                 "'Row E, seat 7' from them, so it also works offline).")
    for props in (s["ScanResult"]["properties"], s["SyncResponse"]["properties"]["results"]["items"]["properties"]):
        props["seat"] = _t("string", "Seated tickets only: the seat id, e.g. E7.", pattern=seat_pattern)
        props["seat_info"] = scan_seat
    s["Manifest"]["properties"]["seats"] = _t(
        "object", "Seated events only: ticket id to seat id (e.g. E7), so an offline scanner can show the seat. "
        "Labels only, never buyer data.", additionalProperties=seat_id)
    s["Manifest"]["properties"]["seat_types"] = _t(
        "object", "Seated events only: ticket id to `vip` or `wheelchair`, for those seats only (standard seats are "
        "not listed).", additionalProperties=_t("string", enum=["vip", "wheelchair"]))
    s["QuoteSeat"] = _obj({"id": seat_id, "row": _t("string"), "number": _t("integer", minimum=1), "type": seat_type,
                           "price_bani": bani})
    s["SeatPrices"] = _obj({t: bani for t in SEAT_TYPES}, required=[],
                           description="Lowest seat price per seat type present in the room.")
    s["SeatSummary"] = _obj({
        "seat_count": _t("integer", minimum=1), "kind": _t("string", enum=kinds), "prices": _ref("SeatPrices"),
        "seats_url": _t("string", "Path of the seat map."), "quote_url": _t("string", "Path of the seat price quote.")},
        description="Present on a seated event instead of `quotes`.")
    params = {name: _t("integer", minimum=lo, maximum=hi) for name, (lo, hi) in ext_seating.PARAM_RANGES.items()}
    params["arc_deg"] = _t("integer", "0 for kinds with straight rows.", minimum=0,
                           maximum=ext_seating.PARAM_RANGES["arc_deg"][1])
    params["vip_from"] = _t("string", enum=vip_from)
    s["SeatLayoutParams"] = _obj(params, description="Every layout parameter in effect (defaults filled in).")
    num = _t("number")
    s["SeatLayoutInfo"] = _obj({
        "front": _t("string", "Where the stage or screen is (the top of the map).", enum=["stage", "screen"]),
        "sections": _t("integer", minimum=1), "rows": _t("array", items=_t("string")),
        "bounds": _obj({"min_x": num, "min_y": num, "max_x": num, "max_y": num},
                       description="Bounding box of the seat centres, in seat widths."),
        "params": _ref("SeatLayoutParams")})
    s["SeatLayoutInfo"]["properties"]["overrides"] = _t(
        "object", "Only when the venue edited seats by hand: seat id to `standard`, `vip`, `wheelchair` or `blocked`. "
        "Blocked seats are not in `seats`.", additionalProperties=_t("string", enum=list(ext_seating.OVERRIDE_TYPES)))
    s["SeatLayoutInfo"]["properties"]["front_label"] = _t(
        "string", "Only when the venue set its own text for the stage or screen.", maxLength=ext_seating.MAX_STAGE_LABEL)
    s["SeatMapSeat"] = _obj({
        "id": seat_id, "row": _t("string"), "number": _t("integer", minimum=1), "section": _t("integer", minimum=1),
        "type": seat_type, "price_bani": bani, "x": _t("number", "Seat widths from the centre line."),
        "y": _t("number", "Seat widths from the stage or screen; grows towards the back."),
        "rot": _t("number", "Degrees the seat faces (curved rows)."), "status": _t("string", enum=SEAT_STATUSES)})
    s["SeatMap"] = _obj({
        "event_id": ident, "kind": _t("string", enum=kinds), "seat_count": _t("integer", minimum=1),
        "hold_seconds": _t("integer", "How long an unpaid order holds its seats."),
        "layout": _ref("SeatLayoutInfo"), "prices": _ref("SeatPrices"),
        "counts": _obj({k: _t("integer", minimum=0) for k in SEAT_STATUSES}),
        "seats": _t("array", "In room order.", items=_ref("SeatMapSeat"))},
        description="The room and the status of every seat. It never says who holds or bought a seat.")
    # price cards: with a card the seat prices are the card's (default category + the seat's difference), and `pricing`
    # says what every category costs per seat type. Optional: an event without a card answers exactly as before.
    s["SeatPricing"] = _obj({
        "default_category": _t("string", "The category a checkout without `categories` gives every ticket."),
        "categories": _t("array", "The card's categories for this event's start, without seat differences.", items=_obj({
            "key": _t("string"), "label_ro": _t("string"), "label_en": _t("string"), "price_bani": bani,
            "requires_id_check": _t("boolean")})),
        "seat_types": _t("object", "Per seat type present in the room.", additionalProperties=_obj({
            "surcharge_bani": _t("integer", "The seat's difference to a standard seat, added to every category (VIP: the "
                                            "surcharge; may be negative for a cheaper wheelchair space)."),
            "price_bani": _t("integer", "With the default category.", minimum=0),
            "from_bani": _t("integer", "The cheapest category on this seat type.", minimum=0),
            "prices": _t("object", "Category key to the price of one ticket on this seat type.",
                         additionalProperties=bani)}))},
        description="Only for an event with a price card: the prices the checkout charges (a member price, which needs the "
                    "member's code, is not in it). The seats' `price_bani` and `prices` use the default category.")
    s["SeatMap"]["properties"]["pricing"] = _ref("SeatPricing")
    s["SeatSummary"]["properties"]["pricing"] = _ref("SeatPricing")
    req = {"kind": _t("string", enum=kinds)}
    req.update({name: _t("integer", minimum=lo, maximum=hi) for name, (lo, hi) in ext_seating.PARAM_RANGES.items()})
    req["vip_from"] = _t("string", enum=vip_from, default=vip_from[0])
    req["vip_surcharge_bani"] = _t("integer", "Added to the price of VIP seats.", minimum=0, maximum=PRICE_MAX_BANI,
                                   default=0)
    req["wheelchair_bani"] = _t("integer", "Price of wheelchair spaces (default: the event price).", minimum=0,
                                maximum=PRICE_MAX_BANI)
    req["overrides"] = _t(
        "object", "Hand edits after the room is generated: seat id to `standard`, `vip`, `wheelchair` or `blocked` (the "
        "seat is removed; the numbers of the other seats do not change). An unknown seat id is `400 bad_input`. The "
        "answer's `layout.overrides` lists the edits that really change a seat.",
        additionalProperties=_t("string", enum=list(ext_seating.OVERRIDE_TYPES)))
    req["stage_label"] = _t("string", "Text shown on the stage or screen instead of STAGE or SCREEN (plain text, at most "
                            f"{ext_seating.MAX_STAGE_LABEL} characters).", maxLength=ext_seating.MAX_STAGE_LABEL)
    s["LayoutRequest"] = _obj(req, required=["kind"],
                              description="Unknown fields are refused. Omitted parameters take the defaults of `kind`.")
    s["LayoutAttached"] = _obj({"event": _ref("OwnerEvent"), "layout": _ref("SeatMap")})
    s["LayoutRemoved"] = _obj({"event": _ref("OwnerEvent")})
    s["SeatQuote"] = _obj({
        "event_id": ident, "qty": _t("integer", minimum=1, maximum=engine.MAX_QTY), "subtotal_bani": bani,
        "buyer_fee_bani": bani, "total_bani": bani, "seats": _t("array", items=_ref("QuoteSeat"))},
        description="What the selection costs, fee on the true sum. Says nothing about availability.")


def _base_schemas() -> dict:
    ts = _ref("Timestamp")
    bani = _ref("Bani")
    ident = _ref("Id")
    venue_summary = _obj({"name": _t(["string", "null"]), "address": _t(["string", "null"]),
                          "city": _t(["string", "null"])},
                         description="Public facts about the venue. Contact data and tax IDs are never exposed.")
    public_props = {
        "id": ident, "event_id": _t("string", "Same value as `id`."), "title": _t("string"),
        "starts_at": ts, "price_bani": bani, "currency": _t("string", enum=["RON"]),
        "capacity": _t("integer", "Tickets on sale for this event (lowered at publish during the free trial)."),
        "remaining": _t("integer", "Capacity minus tickets sold and held right now."),
        "visibility": _t("string", enum=["public", "private"]),
        "status": _t("string", enum=["draft", "published", "cancelled"]),
        "venue": _ref("VenueSummary"),
        "require_phone": _t("boolean", "`true`: checkout needs the buyer's phone number (the default). A venue can turn "
                            "it off per event; then `phone` is optional."),
        "min_age": _t(["integer", "null"], "The venue's age limit for this event: `16`, `18` or `null` (none). With a limit, "
                      "checkout needs `age_confirmed: true` and the door scanner shows \"Check age\".", enum=[16, 18, None]),
    }
    owner_props = {
        "sold": _t("integer", "Paid tickets."),
        "tier": _t(["string", "null"], "`free_trial` or `standard`, null until published.",
                   enum=["free_trial", "standard", None]),
        "flat_fee_bani": _t("integer", "Flat fee charged for this event (0 during the free trial).", minimum=0),
        "published_at": _t(["string", "null"], format="date-time"),
    }
    quote = _obj({"qty": _t("integer", minimum=1, maximum=engine.MAX_QTY), "subtotal_bani": bani,
                  "buyer_fee_bani": bani, "total_bani": bani},
                 description="What a buyer pays for `qty` tickets. total_bani = subtotal_bani + buyer_fee_bani.")
    ticket = _obj({
        "ticket_id": ident, "id": _t("string", "Same value as `ticket_id`."),
        "token": _t("string", "The value the QR code encodes: 43 base64url characters (16-byte ticket id + 16-byte "
                    "HMAC). A bearer secret.", pattern="^[A-Za-z0-9_-]{43}$"),
        "used_at": _t(["string", "null"], "When the first accepted scan happened.", format="date-time"),
        "void": _t("boolean")})
    payment = _obj({
        "provider": _t("string", "Provider name (`fake` in test mode)."),
        "instructions": _t("string", "Text to show the buyer when there is no redirect."),
        "redirect_url": _t("string", "Send the buyer here to pay (real providers)."),
        "test_complete_path": _t("string", "Test mode only: POST here to mark the order paid."),
        "test_mode": _t("boolean")}, required=["test_mode"],
        description="How to collect the money for a pending order. The shape depends on the provider: use "
                    "`redirect_url` when present, else `instructions`.")
    order = _obj({
        "status": _t("string", enum=ORDER_STATUSES), "qty": _t("integer", minimum=1, maximum=engine.MAX_QTY),
        "subtotal_bani": bani, "buyer_fee_bani": bani, "total_bani": bani,
        "hold_expires_at": _t("string", "Tickets of a pending order are held until then. For a free order it is the "
                              "creation time.", format="date-time"),
        "event_id": ident, "order_id": ident, "id": _t("string", "Same value as `order_id`."),
        "tickets": _t("array", "Present only when `status` is `paid`.", items=_ref("Ticket")),
        "payment": _ref("Payment"),
        "event": _ref("EventSummary")},
        required=["status", "qty", "subtotal_bani", "buyer_fee_bani", "total_bani", "hold_expires_at", "event_id",
                  "order_id", "id"],
        description="An order. The buyer's email is never returned.")
    return {
        "Error": _obj({"error": _t("string", "Stable machine code. Branch on this.", enum=ERROR_CODES),
                       "message": _t("string", "Human text in the language chosen with `lang` (ro or en)."),
                       "field": _t("string", "Only when a value was refused: the input to mark (`name`, `email`, "
                                   "`phone`, `starts_at`, `require_phone`)."),
                       "suggestion": _t("string", "Only with `email_invalid`: a likely correction of a mistyped "
                                        "address. Offer it to the buyer; never apply it yourself.")},
                      required=["error", "message"],
                      description="Every error response, whatever the status."),
        "Ok": _obj({"ok": _t("boolean", enum=[True])}),
        "Bani": _t("integer", "Money as integer bani (1 RON = 100 bani). Never a float.", minimum=0),
        "Timestamp": _t("string", "ISO-8601 in UTC, e.g. 2030-06-01T20:00:00.000000Z. An event start without a time "
                        "zone counts as Romanian time (Europe/Bucharest).", format="date-time"),
        "Id": _t("string", "Identifier (a UUID).", pattern=api.ID_RE.pattern),
        "VenueSummary": venue_summary,
        "Venue": _obj({
            "venue_id": ident, "owner_email": _t("string"), "name": _t(["string", "null"]),
            "address": _t(["string", "null"]), "city": _t(["string", "null"]),
            "capacity": _t(["integer", "null"], "People the venue holds (1 to %d)." % CAPACITY_MAX),
            "company_tax_id": _t(["string", "null"], "Normalised: upper case, letters and digits only."),
            "onboarding": _t("string", "`active` = profile and payout done: the venue can publish.",
                             enum=["draft", "profile_done", "payout_linked", "active"]),
            "payout_linked": _t("boolean"), "payout_masked": _t(["string", "null"], "`...` and the last 4 characters."),
            "free_events_used": _t("integer", minimum=0), "free_events_left": _t("integer", minimum=0),
            "free_events_total": _t("integer", minimum=0), "free_event_max_tickets": _t("integer", minimum=1)}),
        "CreateVenueRequest": _obj({"owner_email": _t("string", "Must be unique.", format="email",
                                                      maxLength=EMAIL_MAX)}),
        "CreateVenueResponse": _obj({"venue_id": ident, "api_key": _t("string", "Shown once. Only its hash is "
                                                                       "stored: it cannot be recovered, only replaced "
                                                                       "(`replaceVenueKey`).")}),
        "NewKeyRequest": _obj({"confirm": _t("boolean", "Must be `true`: the key you send stops working.", enum=[True])}),
        "NewKey": _obj({"venue_id": ident, "api_key": _t("string", "The new key, shown once. Only its hash is stored."),
                        "changed_at": _ref("Timestamp")}),
        "ProfileRequest": _obj({
            "name": _t("string", minLength=1, maxLength=NAME_MAX), "address": _t("string", minLength=1,
                                                                               maxLength=ADDRESS_MAX),
            "city": _t("string", minLength=1, maxLength=CITY_MAX),
            "capacity": _t("integer", minimum=1, maximum=CAPACITY_MAX),
            "company_tax_id": _t("string", "Unique per company (RO prefix and punctuation are ignored when "
                                 "comparing).", minLength=1, maxLength=TAX_ID_MAX)}),
        "PayoutRequest": _obj({"account_ref": _t("string", "An IBAN on a live server (checksum verified); any text "
                                                 "in test mode. Unique per venue.", minLength=1, maxLength=ACCOUNT_MAX)}),
        "PublicEvent": _obj(public_props),
        "PublicEventDetail": _obj({**public_props, "quotes": _t("array", "Buyer price for 1 to 10 tickets.",
                                                                items=_ref("Quote"))}),
        "OwnerEvent": _obj({**public_props, **owner_props}),
        "OwnerEventCreated": _obj({**public_props, **owner_props,
                                   "invite_token": _t("string", "Private events only, shown once."),
                                   "invite_url": _t("string", "Private events only: the event page with the token.")},
                                  required=[*public_props, *owner_props]),
        "Quote": quote,
        "CreateEventRequest": _obj({
            "title": _t("string", minLength=1, maxLength=TITLE_MAX),
            "starts_at": _t("string", "ISO-8601 with an offset or Z, in the future and at most 730 days ahead; a value "
                            "without an offset is Romanian time (Europe/Bucharest).", format="date-time"),
            "capacity": _t("integer", "At most the venue capacity.", minimum=1, maximum=CAPACITY_MAX),
            "price_bani": _t("integer", "0 = free tickets.", minimum=0, maximum=PRICE_MAX_BANI),
            "visibility": _t("string", enum=["public", "private"], default="public"),
            "require_phone": _t("boolean", "Ask buyers for a phone number at checkout (default `true`).",
                                default=True)},
            required=["title", "starts_at", "capacity", "price_bani"]),
        "EventList": _obj({"events": _t("array", items=_ref("PublicEvent"))}),
        "DoorCode": _obj({"event_id": ident, "door_code": _t("string", "6 digits, shown once.",
                                                             pattern="^[0-9]{6}$")}),
        "CheckoutRequest": _obj({
            "event_id": ident,
            "name": _t("string", "The buyer's name, 2 to 80 characters: letters of any alphabet, spaces, hyphen, "
                       "apostrophe and dot. Only the venue sees it.", minLength=2, maxLength=80),
            "email": _t("string", "The buyer. Tickets and the confirmation go here.",
                        format="email", maxLength=EMAIL_MAX),
            "phone": _t("string", "Required unless the event has `require_phone` false. A Romanian number in any common "
                        "writing (0722 123 456, +40 722 123 456) or another country's with + or 00 and 8 to 15 digits; "
                        "stored as E.164. Only the venue sees it.", maxLength=40),
            "qty": _t("integer", minimum=1, maximum=engine.MAX_QTY),
            "idempotency_key": _t("string", "Per event. Same key + same email, name, phone and qty = same order.",
                                  pattern=api.IDEM_RE.pattern, minLength=IDEM_MIN, maxLength=IDEM_MAX),
            "invite_token": _t("string", "Private events only.", maxLength=SHORT_FIELD_MAX)},
            required=["event_id", "name", "email", "qty", "idempotency_key"]),
        "Payment": payment, "Ticket": ticket, "EventSummary": _obj({"id": ident, "title": _t("string"),
                                                                    "starts_at": ts}),
        "Order": order,
        "WebhookPayload": _obj({
            "psp_event_id": _t("string", "Unique per provider event: the idempotency key of the webhook.",
                               minLength=1, maxLength=200),
            "order_id": ident, "psp_ref": _t("string", "Provider payment reference, unique per order.", minLength=1,
                                             maxLength=200),
            "paid": _t("boolean", "Only `true` confirms the order."),
            "amount_bani": _t("integer", "What the provider collected. Must equal the order's total_bani.",
                              minimum=0, maximum=2_000_000_000),
            "currency": _t("string", "Only RON is accepted.", enum=["RON"])},
            required=["psp_event_id", "order_id", "psp_ref", "paid"]),
        "DashboardRow": _obj({
            "event": _ref("OwnerEvent"), "sold": _t("integer"), "held": _t("integer"), "remaining": _t("integer"),
            "gross_bani": bani, "buyer_fees_bani": bani, "commission_bani": bani,
            "refund_due_orders": _t("integer", "Orders paid after expiry that need a manual refund.")}),
        "Dashboard": _obj({"venue": _ref("Venue"), "events": _t("array", items=_ref("DashboardRow")),
                           "month_tickets": _t("integer", "Paid tickets this calendar month (free-trial events and "
                                               "free tickets excluded)."),
                           "month_total_due_bani": _t("integer", "Commission plus flat fees due this month."),
                           "payment_issues": _obj({
                               "open": _t("integer", "Open payment issues of the venue.", minimum=0),
                               "items": _t("array", "The open ones, newest first (at most 50).", items=_obj({
                                   "id": ident, "created_at": ts, "order_id": ident, "event_id": ident,
                                   "event_title": _t("string"),
                                   "psp_ref": _t("string", "The provider's reference of the SECOND payment: refund this one."),
                                   "amount_bani": _t(["integer", "null"], "What the provider said it collected (null: it "
                                                     "did not say).", minimum=0),
                                   "order_total_bani": bani}))},
                               description="Second payments on orders that were already paid (the buyer was charged "
                                           "twice). The order and its tickets do not change; refund the payment at the "
                                           "provider.")}),
        "ScannerLoginRequest": _obj({"event_id": ident, "door_code": _t("string", pattern="^[0-9]{6}$")}),
        "ScannerLoginResponse": _obj({"session": _t("string", "Bearer token, valid for one event."),
                                      "event": _ref("PublicEvent")}),
        "Manifest": _obj({
            "event_key_b64": _t("string", "The event's signing key (base64url). Keep it on the door device only."),
            "key_version": _t("integer"), "ticket_ids": _t("array", "Ids of all non-void tickets.",
                                                           items=_t("string")),
            "event": _ref("PublicEvent")}),
        "ScanRequest": _obj({
            "token": _t("string", "The ticket token read from the QR code.", maxLength=SHORT_FIELD_MAX),
            "device_id": _t("string", "Any label for the phone.", maxLength=SHORT_FIELD_MAX),
            "scanned_at": _t("string", "When the phone scanned it (ISO-8601).", maxLength=SHORT_FIELD_MAX)}),
        "ScanResult": _obj({
            "result": _t("string", enum=SCAN_RESULTS),
            "ticket_id": _t(["string", "null"]),
            "first_scanned_at": _t(["string", "null"], "When the ticket was first accepted.")}),
        "SyncRequest": _obj({
            "device_id": _t("string", maxLength=SHORT_FIELD_MAX),
            "scans": _t("array", maxItems=SYNC_MAX, items=_obj({"token": _t("string"), "scanned_at": _t("string")}))}),
        "SyncResponse": _obj({"results": _t("array", "In the same order as the request.", items=_obj({
            "token": _t("string"), "result": _t("string", enum=SCAN_RESULTS)}))}),
    }


# --------------------------------------------------------------------------- OpenAPI: operations

def _err_example(code: str, key: str) -> dict:
    return {"error": code, "message": i18n.EN[key]}


def _error_responses(seating: bool = False) -> dict:
    out = _base_error_responses()
    if seating:
        taken = Examples.seat_taken_example()
        out["SeatTaken"] = {
            "description": "A chosen seat is held or sold (`seat_taken`, with `seats` listing the seat ids that are no "
                           "longer available; nothing was held), or the event is not on sale (`not_active`) or "
                           "sold out (`sold_out`).",
            "content": {"application/json": {"schema": _ref("Error"), "example": taken}}}
    return out


def _base_error_responses() -> dict:
    def r(desc, code, key):
        return {"description": desc, "content": {"application/json": {"schema": _ref("Error"),
                                                                       "example": _err_example(code, key)}}}
    limited = r("Too many calls or failed attempts. Wait `Retry-After` seconds.", "rate_limited", "api.rate_limited")
    limited["headers"] = {"Retry-After": {"description": "Seconds to wait.", "schema": {"type": "integer"}}}
    return {
        "BadRequest": r("The request is invalid: a field is missing, malformed or out of range, a value is already "
                        "taken, or a business rule failed. Code `bad_input` (or `bad_json`).", "bad_input",
                        "api.v_email"),
        "UnauthorizedKey": r("`X-Venue-Key` is missing or wrong.", "unauthorized", "api.unauthorized"),
        "UnauthorizedSession": r("The scanner session is missing, wrong or expired.", "unauthorized", "api.session"),
        "Forbidden": r("Wrong event or door code (every login failure looks the same).", "forbidden",
                       "api.login_failed"),
        "NotFound": r("Unknown id, not your event, or a private event without the right invite token.", "not_found",
                      "api.nf_event"),
        "Conflict": r("Not allowed in the current state (`not_active`) or not enough tickets (`sold_out`).",
                      "sold_out", "api.e_not_enough"),
        "Gone": r("The event already started (`expired`).", "expired", "api.e_started"),
        "TooLarge": r(f"The body is larger than {api.MAX_BODY // 1024} KiB.", "too_large", "api.too_large"),
        "UnsupportedMedia": r("`Content-Type: application/json` is missing.", "unsupported_media_type",
                              "api.unsupported"),
        "RateLimited": limited,
        "Unavailable": r("A paid checkout was asked for while no payment provider is configured.",
                         "payments_unavailable", "api.no_payments"),
    }


def _parameters(seating: bool = False) -> dict:
    params = _all_parameters()
    if not seating:
        del params["Seats"]
    return params


def _all_parameters() -> dict:
    return {
        "Lang": {"name": "lang", "in": "query", "required": False,
                 "description": "Language of the `message` field of errors: `ro` or `en`. Also read from the "
                                "`kv_lang` cookie and `Accept-Language`. Default `ro`.",
                 "schema": {"type": "string", "enum": ["ro", "en"]}},
        "EventId": {"name": "event_id", "in": "path", "required": True, "schema": _ref("Id")},
        "OrderId": {"name": "order_id", "in": "path", "required": True,
                    "description": "The order id is the capability that protects its tickets: keep it private.",
                    "schema": _ref("Id")},
        "InviteHeader": {"name": "X-Invite-Token", "in": "header", "required": False,
                         "description": "Invite token of a private event (preferred over the query parameter).",
                         "schema": {"type": "string", "maxLength": SHORT_FIELD_MAX}},
        "InviteQuery": {"name": "invite", "in": "query", "required": False,
                        "description": "Invite token as a query parameter. Works, but query strings end up in logs: "
                                       "prefer the header.",
                        "schema": {"type": "string", "maxLength": SHORT_FIELD_MAX}},
        "City": {"name": "city", "in": "query", "required": False,
                 "description": "Only events of venues in this city (case-insensitive, exact).",
                 "schema": {"type": "string", "maxLength": CITY_MAX}},
        "Seats": {"name": "seats", "in": "query", "required": True,
                  "description": "Comma-separated seat ids, 1 to %d (for example `E7,E8`)." % engine.MAX_QTY,
                  "schema": {"type": "string"}},
    }


def _resp_ref(name: str) -> dict:
    return {"$ref": f"#/components/responses/{name}"}


def _ok(description: str, schema: str, example) -> dict:
    return {"description": description,
            "content": {"application/json": {"schema": _ref(schema), "example": example}}}


def _body(schema: str, example, description: str | None = None) -> dict:
    d = {"required": True, "content": {"application/json": {"schema": _ref(schema), "example": example}}}
    if description:
        d["description"] = description
    return d


def _limit_text(app, name: str) -> str:
    n, minutes = _rl(app, name)
    return f"{n} per minute" if minutes == 1 else f"{n} per {minutes} minutes"


def _paths(app, ex: Examples) -> dict:
    en = i18n.EN
    bad, unauth_k, unauth_s = _resp_ref("BadRequest"), _resp_ref("UnauthorizedKey"), _resp_ref("UnauthorizedSession")
    notfound, conflict, gone = _resp_ref("NotFound"), _resp_ref("Conflict"), _resp_ref("Gone")
    big, media, limited = _resp_ref("TooLarge"), _resp_ref("UnsupportedMedia"), _resp_ref("RateLimited")
    lang = {"$ref": "#/components/parameters/Lang"}
    event_id = {"$ref": "#/components/parameters/EventId"}
    order_id = {"$ref": "#/components/parameters/OrderId"}
    hold_min = engine.HOLD_SECONDS // 60
    session_h = engine.SESSION_SECONDS // 3600
    auth_n, auth_min = _rl(app, "auth_fail")
    inv_n, inv_min = _rl(app, "invite_fail")

    d = {  # operationId -> (description, params, requestBody, responses)
        "createVenue": (
            "Creates a venue owned by `owner_email` and returns its API key. The key is shown **once**: only its "
            "hash is stored, it cannot be recovered and there is no rotation yet. Keep it on your server.\n\n"
            f"Not idempotent: the same email twice gives `400 bad_input` (already registered). Rate limit: "
            f"{_limit_text(app, 'venue_create')} per IP address.",
            [], _body("CreateVenueRequest", {"owner_email": ex.EMAIL}),
            {"201": _ok("Venue created.", "CreateVenueResponse", {"venue_id": ex.VENUE_ID, "api_key": ex.KEY}),
             "400": bad, "413": big, "415": media, "429": limited}),
        "getVenue": (
            "The venue behind the key: profile, onboarding state (`active` means it can publish) and the free-trial "
            "counters.", [], None,
            {"200": _ok("The venue.", "Venue", ex.venue()), "401": unauth_k, "429": limited}),
        "replaceVenueKey": (
            "Replaces the venue's API key: the key you send stops working **at once**, everywhere (other tabs, phones, "
            "scripts, integrations), and the answer holds the new one, shown once. Use it when the key may have leaked. "
            "A venue that lost its key asks the platform from the owner's e-mail. At most 5 new keys per venue per hour "
            "(`429 rate_limited`).", [], _body("NewKeyRequest", {"confirm": True}),
            {"200": _ok("The new key.", "NewKey", {"venue_id": ex.VENUE_ID, "api_key": ex.KEY,
                                                    "changed_at": "2030-03-10T12:00:00.000000Z"}),
             "400": bad, "401": unauth_k, "413": big, "415": media, "429": limited}),
        "saveProfile": (
            "Saves the venue profile. The company tax ID must be unique (one free trial per company). With profile "
            "and payout done the venue becomes `active`.", [], _body("ProfileRequest", {
                "name": "Club Demo", "address": "Str. Exemplu 1", "city": "Brasov", "capacity": ex.VENUE_CAPACITY,
                "company_tax_id": "RO12345678"}),
            {"200": _ok("The updated venue.", "Venue", ex.venue("profile_done")), "400": bad, "401": unauth_k,
             "413": big, "415": media, "429": limited}),
        "linkPayout": (
            "Links the account that receives the venue's money. On a live server `account_ref` must be a valid IBAN "
            "(it is stored normalised and only its last 4 characters are ever shown). In test mode any text is "
            "accepted. One payout account can belong to one venue only.", [],
            _body("PayoutRequest", {"account_ref": ex.IBAN}),
            {"200": _ok("The updated venue.", "Venue", ex.venue()), "400": bad, "401": unauth_k, "413": big,
             "415": media, "429": limited}),
        "getDashboard": (
            "Totals per event (sold, held, remaining, gross, buyer fees, commission) and the amount due this "
            "calendar month. Fees are calculated here but not collected yet. `payment_issues` counts and lists the open "
            "second payments on orders that were already paid (the buyer was charged twice): refund them at the "
            "payment provider.", [], None,
            {"200": _ok("The dashboard.", "Dashboard", ex.dashboard()), "401": unauth_k, "429": limited}),
        "createEvent": (
            "Creates a **draft** event. `starts_at` must be in the future and `capacity` at most the venue capacity. "
            "For `visibility` `private` the answer also holds `invite_token` and `invite_url`, shown once (only a "
            "hash is stored). Not idempotent: a retry after a timeout creates a second event.\n\n"
            "Errors: `409 not_active` when the venue profile is not done yet.", [],
            _body("CreateEventRequest", {"title": ex.TITLE, "starts_at": ex.start_in, "capacity": ex.CAPACITY,
                                         "price_bani": ex.PRICE, "visibility": "public"}),
            {"201": _ok("The draft event.", "OwnerEventCreated", ex.event(status="draft", owner=True)),
             "400": bad, "401": unauth_k, "409": conflict, "413": big, "415": media, "429": limited}),
        "publishEvent": (
            "Publishes a draft event. The venue must be `active`. While the venue has used fewer than "
            f"{pricing.FREE_EVENTS} free-trial events this one takes a slot (`tier` `free_trial`, no flat fee, no "
            f"commission, capacity capped at {pricing.FREE_EVENT_MAX_TICKETS}); after that `tier` is `standard` and "
            "`flat_fee_bani` is charged. A free-entry event (`price_bani` 0) never takes a slot and is never capped: "
            "`tier` `standard`, `flat_fee_bani` 0. Idempotent: publishing a published event returns it unchanged.\n\n"
            "Errors: `404` if the event is not yours, `409 not_active` (onboarding not complete or event cannot be "
            "published), `410 expired` (the event already started).", [event_id], None,
            {"200": _ok("The published event.", "OwnerEvent", ex.event(owner=True)), "401": unauth_k, "404": notfound,
             "409": conflict, "410": gone, "429": limited}),
        "createDoorCode": (
            "Makes a new 6-digit door code for the event, shown once. It replaces the previous code and **ends all "
            "scanner sessions of this event**. Works for any of your events, draft or published.", [event_id], None,
            {"200": _ok("The new door code.", "DoorCode", {"event_id": ex.EVENT_ID, "door_code": ex.DOOR_CODE}),
             "401": unauth_k, "404": notfound, "429": limited}),
        "listPublicEvents": (
            "Public, published, upcoming events of all venues, soonest first. Private events and drafts never "
            "appear. No pagination yet.", [{"$ref": "#/components/parameters/City"}], None,
            {"200": _ok("The events.", "EventList", {"events": [ex.event()]})}),
        "getPublicEvent": (
            "One event with `quotes`: what a buyer pays for 1 to 10 tickets, fee included, so the final price can "
            "be shown before checkout.\n\n**Private events:** pass the invite token as the `X-Invite-Token` header "
            "(or `invite` query parameter). A private event without the right token, an unknown id and a draft all "
            f"answer the same `404 not_found`. Wrong tokens are rate limited ({inv_n} failures per {inv_min} minutes "
            f"per IP address, {engine.MAX_FAILURES} per event).",
            [event_id, {"$ref": "#/components/parameters/InviteHeader"}, {"$ref": "#/components/parameters/InviteQuery"}],
            None, {"200": _ok("The event.", "PublicEventDetail", ex.event(quotes=True)), "404": notfound,
                   "429": limited}),
        "createCheckout": (
            "Reserves tickets and starts payment. No authentication. The server prices the order from the event; you "
            "never send a price.\n\n**Idempotency.** `idempotency_key` is required "
            f"({IDEM_MIN} to {IDEM_MAX} characters of `A-Za-z0-9_.:-`, scoped to the event). The same key with the "
            "same email, name, phone and `qty` returns the same order (safe retry). The same key with a different "
            "email, name, phone or quantity gives `400 bad_input`. Use a fresh random key per cart.\n\n"
            "**Buyer details.** `name`, `email` and `phone` are checked on the server. The phone is required unless the "
            "event has `require_phone` false; any phone given must be valid. A refused value answers `400` with its own "
            "`error` code (`name_invalid`, `email_too_long`, `phone_too_short`, `phone_junk` ...) and `field`, the input "
            "to mark. An address with a likely typo in the domain also carries `suggestion`: offer it, never apply it. "
            "The details are shown to the venue only and never come back in the order.\n\n"
            f"**Holds.** A pending order holds its tickets for {hold_min} minutes (`hold_expires_at`); after that it "
            "becomes `expired` and the tickets go back on sale. A free event (`price_bani` 0) is `paid` at once and "
            f"returns the tickets; at most {engine.MAX_QTY} free tickets per email per event.\n\n"
            "**Payment.** For a pending order follow `payment.redirect_url` or show `payment.instructions`, then poll "
            "`GET /api/orders/{order_id}`: KronVenue sends no webhooks to you. Answers 200 (not 201) also for a new "
            f"order. Rate limit: {_limit_text(app, 'checkout')} per IP address.\n\n"
            "Errors: `404` unknown event or private event without token, `409 sold_out` / `not_active`, `410 expired`, "
            "`503 payments_unavailable`.", [],
            _body("CheckoutRequest", {"event_id": ex.EVENT_ID, "name": "Ion Popescu", "email": "buyer@example.com",
                                      "phone": "0722 123 456", "qty": 1, "idempotency_key": "cart-0001-attempt-1"}),
            {"200": _ok("The order (new, or the same one for a repeated `idempotency_key`).", "Order", ex.order()),
             "400": bad, "404": notfound, "409": conflict, "410": gone, "413": big, "415": media, "429": limited,
             "503": _resp_ref("Unavailable")}),
        "getOrder": (
            "An order with its status and, once `paid`, its tickets (`tickets[].token` is what the QR code "
            "encodes). The order id is the only protection, so treat it as a secret. The buyer's email is never "
            "returned. The same data as a web page: `/t/{order_id}`.", [order_id], None,
            {"200": _ok("The order.", "Order", ex.order(paid=True)), "404": notfound}),
        "completeTestPayment": (
            "**Test mode only** (`KRONVENUE_ENV=test`): marks a pending order paid without a payment provider and "
            "issues the tickets. On any other server this path answers `404`. Idempotent.", [order_id], None,
            {"200": _ok("The paid order.", "Order", {k: v for k, v in ex.order(paid=True).items() if k != "event"}),
             "404": notfound}),
        "receivePaymentWebhook": (
            "Called by the **payment provider**, not by integrators (in the sandbox you play the provider). The body "
            "is signed: the test provider sends the lower-case hex HMAC-SHA256 of the **raw body bytes** in "
            "`X-Fake-Signature`; a real provider will use its own scheme on this URL. Compute the signature over "
            "the exact bytes you send, before parsing.\n\n"
            "**Idempotency:** `psp_event_id` is stored; a repeated event answers `200 {\"ok\": true}` and changes "
            "nothing, so providers may retry freely. `paid` false is acknowledged and ignored. `amount_bani` must "
            "equal the order total (`400 bad_input` otherwise). A payment that arrives after the hold expired still "
            "issues the tickets when there is room, else the order becomes `refund_due`.\n\n"
            "**Second payment.** A new event for an order that is already paid, with a `psp_ref` other than the "
            "order's own, is a second payment: the order does not change, the payment is recorded once (whatever its "
            "amount) and shows in the venue's dashboard (`payment_issues`) for a refund at the provider. A new event "
            "with the order's own `psp_ref` is the same payment and changes nothing.\n\n"
            "Treat 400 and 404 as permanent, 5xx as temporary. KronVenue sends no webhooks to integrators.", [],
            _body("WebhookPayload", ex.webhook(), "The raw body is what is signed."),
            {"200": _ok("Handled (also for replays).", "Ok", {"ok": True}),
             "400": {"description": "Unreadable body (`bad_payload`), wrong amount or refunded order (`bad_input`).",
                     "content": {"application/json": {"schema": _ref("Error"), "example": {
                         "error": "bad_payload", "message": en["api.bad_payload"]}}}},
             "401": {"description": "Signature missing or wrong (`bad_signature`).",
                     "content": {"application/json": {"schema": _ref("Error"), "example": {
                         "error": "bad_signature", "message": en["api.bad_signature"]}}}},
             "404": notfound}),
        "scannerLogin": (
            "Trades the event's 6-digit door code for a scanner session (`Authorization: Bearer ...`) valid for one "
            f"event and {session_h} hours; a new door code ends it. Every failure answers the same `403 forbidden`. "
            f"Failures are limited: {_limit_text(app, 'login_fail')} per IP address and {engine.MAX_FAILURES} per "
            "event.", [], _body("ScannerLoginRequest", {"event_id": ex.EVENT_ID, "door_code": ex.DOOR_CODE}),
            {"200": _ok("The session.", "ScannerLoginResponse", {"session": ex.SESSION, "event": ex.event()}),
             "403": _resp_ref("Forbidden"), "413": big, "415": media, "429": limited}),
        "scannerManifest": (
            "Everything a phone needs to check tickets offline: the event signing key (a secret: keep it on the door "
            "device) and the ids of all non-void tickets. Verify a token locally with the key, then send the scans "
            "with `scannerSync`.", [], None,
            {"200": _ok("The manifest.", "Manifest", {"event_key_b64": ex.EVENT_KEY, "key_version": 1,
                                                      "ticket_ids": [ex.TICKET_ID], "event": ex.event()}),
             "401": unauth_s, "429": limited}),
        "scannerScan": (
            "Checks one ticket online. Results: `accepted` (first valid scan), `duplicate` (`first_scanned_at` says "
            "when), `forged`, `wrong_event`, `void`. The first scan wins by `scanned_at`: an earlier scan that "
            f"arrives later becomes the accepted one. A `scanned_at` more than {api.SCAN_FUTURE_SKEW} seconds ahead "
            "of the server counts as now. Re-sending the same scan (same device, ticket, time) is harmless.", [],
            _body("ScanRequest", {"token": ex.TOKEN, "device_id": "door-phone-1", "scanned_at": ex.now}),
            {"200": _ok("The result.", "ScanResult", ex.scan()), "400": bad, "401": unauth_s, "413": big,
             "415": media, "429": limited}),
        "scannerSync": (
            f"Sends scans collected offline: at most {SYNC_MAX} per call, and in practice about "
            f"{sync_practical_limit()} because the request body may not exceed {api.MAX_BODY // 1024} KiB "
            "(`413 too_large`). They are processed oldest first, with the same rules as `scannerScan`. Results come "
            "back in the order sent.", [],
            _body("SyncRequest", {"device_id": "door-phone-1", "scans": [{"token": ex.TOKEN,
                                                                           "scanned_at": ex.now}]}),
            {"200": _ok("One result per scan.", "SyncResponse", {"results": [{"token": ex.TOKEN,
                                                                               "result": "accepted"}]}),
             "400": bad, "401": unauth_s, "413": big, "415": media, "429": limited}),
    }
    seating = seating_on(app)
    if seating:
        _seating_operations(app, ex, d)
    extra = ext_served(app)
    if extra:
        _extra_operations(app, ex, d, extra)
    security = {"none": [], "test": [], "venue": [{"VenueKey": []}], "session": [{"ScannerSession": []}],
                "signature": [{"PaymentSignature": []}]}
    paths: dict = {}
    for op_id, method, path, auth in ops(app):
        desc, params, body, responses = d[op_id]
        op = {"operationId": op_id, "tags": [OP_TAG[op_id]], "summary": en[f"docs.op_{op_id}"], "description": desc,
              "security": security[auth], "parameters": [*params, lang]}
        if auth == "venue":
            op["description"] += (f"\n\nAuthentication: `X-Venue-Key`. Wrong keys are limited ({auth_n} failures per "
                                  f"{auth_min} minutes per IP address).")
        if body:
            op["requestBody"] = body
        op["responses"] = responses
        if op_id == "completeTestPayment":
            op["x-test-mode-only"] = True
        paths.setdefault(path, {})[method.lower()] = op
    return paths


def _seating_operations(app, ex: Examples, d: dict) -> None:
    """Reserved seating: six new operations, and notes on the checkout, publish, event and order operations that
    ext_seating extends. `d` is the operationId -> (description, parameters, requestBody, responses) table."""
    bad, unauth_k = _resp_ref("BadRequest"), _resp_ref("UnauthorizedKey")
    notfound, conflict = _resp_ref("NotFound"), _resp_ref("Conflict")
    big, media, limited = _resp_ref("TooLarge"), _resp_ref("UnsupportedMedia"), _resp_ref("RateLimited")
    event_id = {"$ref": "#/components/parameters/EventId"}
    order_id = {"$ref": "#/components/parameters/OrderId"}
    invite = [{"$ref": "#/components/parameters/InviteHeader"}, {"$ref": "#/components/parameters/InviteQuery"}]
    hold_min = engine.HOLD_SECONDS // 60
    trial_cap = pricing.FREE_EVENT_MAX_TICKETS
    seat_rl = _limit_text(app, "seat_map") if "seat_map" in app.rl else "a generous limit"
    sample = {"kind": ex.SEAT_KIND, **ex.SEAT_PARAMS, "vip_surcharge_bani": ex.VIP_SURCHARGE}

    d["createSeatLayout"] = (
        "Generates the seats of a room and attaches them to a **draft** event; calling it again replaces the "
        "layout. Send `kind` and any parameters: omitted ones take the defaults of the kind. `vip_surcharge_bani` is "
        "added to the price of VIP seats and `wheelchair_bani` sets the price of wheelchair spaces (default: the "
        "event price). Seat prices are fixed now. The event `capacity` becomes the number of seats (at most the "
        f"venue capacity and {ext_seating.MAX_SEATS}). Answers 200, not 201.\n\n"
        "Errors: `400 bad_input` (unknown field, parameter out of range, too many seats, more seats than the venue "
        "capacity), `404` (not your event), `409 not_active` (the event is not a draft, or a seat was already held or "
        "sold).", [event_id], _body("LayoutRequest", sample),
        {"200": _ok("The event (its capacity is now the seat count) and the seat map.", "LayoutAttached",
                    {"event": ex.seat_event(status="draft"), "layout": ex.seat_map()}),
         "400": bad, "401": unauth_k, "404": notfound, "409": conflict, "413": big, "415": media, "429": limited})
    d["getSeatLayout"] = (
        "The room and the status of every seat, for any event state (a draft included). It never shows who holds or "
        "bought a seat. `404` when the event is not yours or has no seat layout.", [event_id], None,
        {"200": _ok("The seat map.", "SeatMap", ex.seat_map()), "401": unauth_k, "404": notfound, "429": limited})
    d["deleteSeatLayout"] = (
        "Back to general admission (the capacity stays as it is). Only a draft event that never had a seat held or "
        "sold: `409 not_active` otherwise.", [event_id], None,
        {"200": _ok("The event.", "LayoutRemoved", {"event": ex.seat_event(status="draft", capacity=ex.seat_count())}),
         "401": unauth_k, "404": notfound, "409": conflict, "429": limited})
    d["getSeatMap"] = (
        "The public seat map of a published event: every seat with its `type`, `price_bani`, drawing position and "
        "`status` (`available`, `held`, `sold`), plus `counts`. A hold whose time ran out shows as `available` at "
        "once. It never shows buyers.\n\n**Private events:** like `getPublicEvent`, pass the invite token; a wrong "
        f"token, a draft, an unknown id and an event without numbered seats all answer `404 not_found`. Rate limit "
        f"of the seat calls (map, quote, cancel): {seat_rl} per IP address.", [event_id, *invite], None,
        {"200": _ok("The seat map.", "SeatMap", ex.seat_map()), "404": notfound, "429": limited})
    d["quoteSeats"] = (
        "What a selection of 1 to "
        f"{engine.MAX_QTY} seats costs: the price of each seat, the buyer fee computed on their true sum, and the "
        "total. It says nothing about availability (use the seat map or checkout for that). `400 bad_input` for a "
        "missing or malformed `seats` list, a duplicate, an unknown seat or an event without numbered seats. Same "
        f"privacy and rate limit as the seat map ({seat_rl} per IP address).",
        [event_id, {"$ref": "#/components/parameters/Seats"}, *invite], None,
        {"200": _ok("The price of the selection.", "SeatQuote", ex.seat_quote()), "400": bad, "404": notfound,
         "429": limited})
    d["cancelOrder"] = (
        "The buyer gives up an **unpaid** order: it ends as `expired` and its tickets and seats are free again at "
        f"once, instead of after {hold_min} minutes. Cancelling an already expired order is harmless; a paid order "
        "cannot be cancelled (`409 not_active`). No authentication: the order id is the secret. Works for every "
        f"event, seated or not. Rate limit: {seat_rl} per IP address.", [order_id], None,
        {"200": _ok("The order, now expired (`seats` is empty).", "Order", ex.seat_order("expired")),
         "404": notfound, "409": conflict, "429": limited})

    # notes on operations that exist without seating
    desc, params, body, responses = d["publishEvent"]
    d["publishEvent"] = (
        desc + "\n\n**Reserved seating:** a seated event cannot be capped without hiding seats, so publishing one "
        f"with more than {trial_cap} seats while a free-trial slot is left answers `400 bad_input` and the slot is "
        f"not used. Attach a layout of at most {trial_cap} seats to trial events, or send `{{\"paid\": true}}` to "
        "publish the event as a paid one (`tier` `standard`, the flat fee and commission apply) without using a "
        "free-trial slot.",
        params, {"required": False, "content": {"application/json": {
            "schema": _obj({"paid": _t("boolean", "`true`: publish as a paid event, no free-trial slot is taken. Default "
                                       "`false`.", default=False)}, required=[]),
            "example": {"paid": True}}}}, {**responses, "400": bad})
    desc, params, body, responses = d["getPublicEvent"]
    ok = responses["200"]["content"]["application/json"]
    responses = {**responses, "200": {"description": "The event.", "content": {"application/json": {
        "schema": ok["schema"], "examples": {
            "general_admission": {"summary": "An event without numbered seats", "value": ok["example"]},
            "seated": {"summary": "An event with numbered seats: `seating` instead of `quotes`",
                       "value": ex.seat_detail()}}}}}}
    d["getPublicEvent"] = (
        desc + "\n\n**Reserved seating:** an event with numbered seats has no `quotes` (the price depends on the "
        "seats chosen) but a `seating` object with `seat_count`, `kind`, `prices`, `seats_url` and `quote_url`.",
        params, body, responses)
    desc, params, body, responses = d["createCheckout"]
    d["createCheckout"] = (
        desc + "\n\n**Reserved seating.** For an event with a seat layout `seats` (seat ids such as `E7`) is required "
        "and `qty` must equal its length; for any other event `seats` is refused (`400 bad_input`). The seats are "
        f"held for {hold_min} minutes with the order. If a seat was taken the answer is `409 seat_taken` with "
        "`seats` listing the seat ids that are no longer available, and nothing is held. The same "
        "`idempotency_key` with the same email, quantity and seats returns the same order; with other seats it is "
        "`400 bad_input`. The order total is the sum of the seat prices plus the buyer fee on that sum; the answer "
        "has `seats`, and once paid each ticket has its `seat`.",
        params, body, {**responses, "409": _resp_ref("SeatTaken")})
    desc, params, body, responses = d["getOrder"]
    d["getOrder"] = (
        desc + "\n\nA seated order also has `seats`, and once paid each ticket has its `seat`.", params, body,
        responses)
    desc, params, body, responses = d["completeTestPayment"]
    d["completeTestPayment"] = (
        desc + " For a seated order this answer has no `seats` and no ticket `seat`: read `GET /api/orders/{order_id}` "
        "for them.", params, body, responses)


def _extra_operations(app, ex: Examples, d: dict, extra: set) -> None:
    """The EXT_OPS routes this app serves (images, bundles, vouchers, ticket categories, the member check, the buyer
    links), and notes on the checkout and order operations they extend. Same table shape as `_paths`."""
    bad, notfound, conflict = _resp_ref("BadRequest"), _resp_ref("NotFound"), _resp_ref("Conflict")
    big, media, limited = _resp_ref("TooLarge"), _resp_ref("UnsupportedMedia"), _resp_ref("RateLimited")
    event_id = {"$ref": "#/components/parameters/EventId"}
    order_id = {"$ref": "#/components/parameters/OrderId"}
    invite = [{"$ref": "#/components/parameters/InviteHeader"}, {"$ref": "#/components/parameters/InviteQuery"}]
    item_id, var_m, var_l, bundle_id, bitem = _fake_id(20), _fake_id(21), _fake_id(22), _fake_id(23), _fake_id(24)
    voucher_id, challenge = _fake_id(25), _fake_id(26)
    seat_note = (" Not for events with numbered seats." if seating_on(app) else "")

    def err(code: str, key: str, desc: str, words: dict, **kw) -> dict:
        body = {"error": code, "message": i18n.tr("en", key, **words), **kw}
        return {"description": desc, "content": {"application/json": {"schema": _ref("Error"), "example": body}}}

    if "listEventImages" in extra:
        po = _handler_globals(app, "GET", "/api/public/events/{event_id}/images")   # ext_posters' own constants
        limits = {"max_images": po["MAX_IMAGES"], "min_side": po["MIN_SIDE"], "max_side": po["MAX_SIDE"],
                  "max_bytes": po["MAX_BYTES"], "types": list(po["ALLOWED_TYPES"])}
        img = "0" * 31 + "1"
        d["listEventImages"] = (
            "The poster and gallery of a published public event, in order (the first one is the poster), with each "
            "image's size, alternative text in both languages and the path of the file (an immutable URL: a new "
            "upload gets a new id). A private event, a draft and an unknown id answer `404 not_found`; with its own "
            "`X-Venue-Key` the venue also sees the images of its drafts. Uploading and ordering images is the venue "
            "dashboard's own API, not part of this file.", [event_id], None,
            {"200": _ok("The images.", "EventImages", {
                "event_id": ex.EVENT_ID, "images": [{
                    "id": img, "event_id": ex.EVENT_ID, "position": 1, "poster": True, "mime": "image/jpeg",
                    "width": 1200, "height": 1600, "bytes": 245000,
                    "alt": {"ro": "Afișul concertului", "en": "The concert poster"},
                    "url": f"/media/e/{ex.EVENT_ID}/{img}", "created_at": ex.now}], "limits": limits}),
             "404": notfound, "429": limited})
    if "listEventBundles" in extra:
        line = {"kind": "bundle", "bundle_id": bundle_id, "qty": 1, "choices": {bitem: var_m}}
        d["listEventBundles"] = (
            "What an event offers besides plain tickets, in the request's language: **bundles** (a fixed price for "
            "tickets plus merch, food and drinks or perks; `kind` `food` has no ticket, `family` has a price per "
            "number of people in `sizes`) and **add-ons** (items sold on their own). For every item the buyer chooses "
            "(`chooses`), `variants` lists the options with the stock left. `separate_bani` / `save_bani` compare with "
            "buying the same things one by one. Private events need the invite token, like `getPublicEvent`." + seat_note,
            [event_id, *invite], None,
            {"200": _ok("The bundles and add-ons on sale.", "BundleCatalogue", {
                "event_id": ex.EVENT_ID, "seated": False, "ticket_price_bani": ex.PRICE, "max_tickets": engine.MAX_QTY,
                "min_age": None, "bundles": [{
                    "id": bundle_id, "kind": "ticket_merch", "name": "Ticket + T-shirt", "description": "",
                    "note": "", "price_bani": 6500, "ticket_qty": 1, "sizes": [], "separate_bani": ex.PRICE + 4000,
                    "save_bani": ex.PRICE + 4000 - 6500, "max_per_order": 10, "left": None, "sold_out": False,
                    "age_restricted": False,
                    "items": [{"id": bitem, "name": "T-shirt", "qty": 1, "option": "Size", "chooses": True,
                               "per_person": False, "age_restricted": False,
                               "variants": [{"id": var_m, "label": "M", "left": 12, "sold_out": False},
                                            {"id": var_l, "label": "L", "left": 0, "sold_out": True}]}],
                    "perks": [{"label": "Welcome drink", "qty": 1, "station_kind": "bar", "per_person": False,
                               "age_restricted": False}]}],
                "addons": [{"id": item_id, "name": "Poster", "description": "", "price_bani": 2000, "option": "",
                            "category": "merch", "age_restricted": False,
                            "variants": [{"id": _fake_id(27), "label": "", "left": None, "sold_out": False}]}]}),
             "404": notfound})
        q = pricing.quote_subtotal(6500)
        d["quoteBundles"] = (
            "Prices a selection before checkout, nothing is held: `lines` (bundles and add-ons, the same shape as "
            "in checkout) plus `qty` plain tickets. The answer has the buyer fee on the whole amount, each line as the "
            "buyer reads it, and `age`: the age the buyer must confirm with `age_confirmed` at checkout (an event "
            "limit or an 18+ item), or null. Errors: `400 bad_input` (a malformed line, a size that is not offered, "
            "an event with numbered seats), `404 not_found` (a bundle or item of another venue or event), "
            "`409 not_active` (not on sale) / `sold_out` (stock). Rate limited per IP address." + seat_note,
            [event_id, *invite], _body("BundleQuoteRequest", {"qty": 0, "lines": [line]}),
            {"200": _ok("The price of the selection.", "BundleQuote", {
                "tickets": 1, "subtotal_bani": q.subtotal, "buyer_fee_bani": q.buyer_fee, "total_bani": q.total,
                "lines": [{"kind": "bundle", "name": "Ticket + T-shirt", "variant": "", "detail": ["T-shirt (M)"],
                           "qty": 1, "size": None, "unit_price_bani": 6500, "total_bani": 6500}], "age": None}),
             "400": bad, "404": notfound, "409": conflict, "413": big, "415": media, "429": limited})
        d["listOrderVouchers"] = (
            "The vouchers of a paid order: one QR per perk unit (a drink at the bar) and per merch unit, with the "
            "station that redeems it and its status. Draw `token` as a QR code; a ticket token never works as a "
            "voucher and the other way round. Empty while the order is not paid. The order id is the secret, like "
            "`getOrder`; an unknown id is `404 not_found`.", [order_id], None,
            {"200": _ok("The vouchers.", "OrderVouchers", {"order_id": ex.ORDER_ID, "vouchers": [{
                "id": voucher_id, "kind": "perk", "label": "Welcome drink", "variant_label": "", "station_kind": "bar",
                "status": "unused", "redeemed_at": None, "age_restricted": False, "token": "B" * 43}]}),
             "404": notfound})
    if "listEventPrices" in extra:
        d["listEventPrices"] = (
            "The ticket categories of an event with a price card (adult, child, student ...), priced for its start "
            "time (format, time band and day rule applied), in the request's language; the first one is the "
            "default. `categories` is empty when the event has one price for everyone. `members` names the venue's "
            "loyalty programme when it has members (see `startMemberCheck`). Private events need the invite token.",
            [event_id, *invite], None,
            {"200": _ok("The categories.", "EventPrices", {
                "event_id": ex.EVENT_ID, "seated": False, "format": "2D", "band": "Evening", "day_rule": None,
                "categories": [{"key": "adult", "label": "Adult", "price_bani": ex.PRICE, "requires_id_check": False},
                               {"key": "student", "label": "Student", "price_bani": 2200, "requires_id_check": True}],
                "max_tickets": engine.MAX_QTY, "members": None}),
             "404": notfound})
        q = pricing.quote_subtotal(ex.PRICE + 2200)
        d["quotePrices"] = (
            "The price of tickets by category before checkout, nothing is held: `categories` (one key per ticket) "
            "and, for an event with numbered seats, `seats` (the n-th category belongs to the n-th seat; a VIP seat "
            "adds its surcharge, shown in `surcharge_bani`). With a `member_token` the member price applies to at "
            "most the programme's number of tickets, where it saves most; with `use_points` too, the member's points "
            "pay what they can (`points`). Errors: `400 bad_input` (an unknown "
            "category, counts that do not match, an event without a card), `400 member_token` (a bad or expired "
            "token). Rate limited per IP address.", [event_id, *invite],
            _body("PriceQuoteRequest", {"categories": ["adult", "student"]}),
            {"200": _ok("The price.", "PriceQuote", {
                "event_id": ex.EVENT_ID, "tickets": [
                    {"category": "adult", "label": "Adult", "price_bani": ex.PRICE, "points_bani": 0,
                     "category_bani": ex.PRICE, "surcharge_bani": 0, "member": False, "requires_id_check": False,
                     "seat": None},
                    {"category": "student", "label": "Student", "price_bani": 2200, "points_bani": 0,
                     "category_bani": 2200, "surcharge_bani": 0, "member": False, "requires_id_check": True,
                     "seat": None}],
                "subtotal_bani": q.subtotal, "buyer_fee_bani": q.buyer_fee, "total_bani": q.total, "member": None,
                "points": None}),
             "400": bad, "404": notfound, "413": big, "415": media, "429": limited})
    if "startMemberCheck" in extra:
        d["startMemberCheck"] = (
            "Step 1 of the member check: the buyer's card number and e-mail. A 6-digit code goes to that e-mail "
            "(written to the server's outbox and sent when SMTP is configured) when the pair belongs to an active member. The "
            "answer is the same whether or not it matched, so nobody can find out who is a member. "
            "`409 not_active` when the venue has no programme. Rate limited per IP address and per card.",
            [event_id, *invite], _body("MemberStartRequest", {"card_number": "KV-000123", "email": "buyer@example.com"}),
            {"200": _ok("The challenge.", "MemberStart", {"challenge_id": challenge, "expires_in": 600,
                                                          "sent_to": "b***@example.com"}),
             "400": bad, "404": notfound, "409": conflict, "413": big, "415": media, "429": limited})
        d["verifyMemberCheck"] = (
            "Step 2: the code. A right code answers a `member_token` for checkout and the price quote (this venue "
            "only, for a limited time). A wrong code is `400 code_wrong` with `left` tries; after the last try, or "
            "after the time ran out, `400 code_attempts` / `400 code_expired`: start again. Rate limited per IP "
            "address.", [event_id, *invite], _body("MemberVerifyRequest", {"challenge_id": challenge, "code": "123456"}),
            {"200": _ok("The member token.", "MemberVerify", {
                "member_token": "EXAMPLE_MEMBER_TOKEN_NOT_REAL", "expires_in": 1800, "tier": "gold",
                "tier_name": "Gold", "max_tickets": 2, "left": 2, "points": 120, "points_value_bani": 100}),
             "400": err("code_wrong", "price.mem_err_code", "A wrong, expired or used-up code (`code_wrong` with "
                        "`left`, `code_expired`, `code_attempts`), or a malformed code (`bad_input`).", {"left": 2},
                        left=2),
             "404": notfound, "413": big, "415": media, "429": limited})
    if "getOrderLinks" in extra:
        d["getOrderLinks"] = (
            "The links a buyer's ticket screen needs, as absolute URLs: the ticket page, the calendar file (.ics) "
            "once the order is paid, and per valid ticket the Add to Apple Wallet / Google Wallet links of the "
            "providers this server has configured (null otherwise, and null for a ticket already scanned). The "
            "order id is the secret; an unknown id is `404 not_found`.", [order_id], None,
            {"200": _ok("The links.", "OrderLinks", {
                "order_id": ex.ORDER_ID, "status": "paid", "ticket_page": f"{app.base_url}/t/{ex.ORDER_ID}",
                "calendar": f"{app.base_url}/t/{ex.ORDER_ID}/calendar.ics",
                "tickets": [{"ticket_id": ex.TICKET_ID, "apple_wallet": None, "google_wallet": None}]}),
             "404": notfound})

    # notes on the checkout and order operations these routes extend
    desc, params, body, responses = d["createCheckout"]
    notes = []
    if "listEventBundles" in extra:
        notes.append("**Bundles.** `lines` buys bundles and add-ons (see `listEventBundles` and `quoteBundles`), for "
                     "example `\"qty\": 0, \"lines\": [{\"kind\": \"bundle\", \"bundle_id\": \"...\", \"qty\": 1, "
                     "\"choices\": {\"<bundle item id>\": \"<variant id>\"}}]`; `qty` is then the plain tickets "
                     "besides them and may be 0 (a food and drinks pre-order has no ticket at all). The answer lists "
                     "`lines`. **Age check:** when the event has `min_age` or a line holds an 18+ item, "
                     "`age_confirmed: true` is needed (the buyer ticked the box), else `400 age_required` with `age` "
                     "and nothing is held.")
        responses = {**responses, "400": err("age_required", "age.err_required", "Invalid request (see `BadRequest`), "
                                             "or the age confirmation is missing (`age_required`, with `age`).",
                                             {"n": 18}, field="age_confirmed", age=18)}
    if "listEventPrices" in extra:
        notes.append("**Ticket categories.** For an event with a price card, `categories` gives each ticket its category "
                     "(see `listEventPrices`), for example `\"qty\": 2, \"categories\": [\"adult\", \"student\"]`; "
                     "without it every ticket is the default category. `member_token` (from `verifyMemberCheck`) "
                     "applies the member price (`400 member_token` when it is bad or expired), and `use_points: "
                     "true` lets the member's points pay what they can (`400 bad_input` without a member or where the "
                     "venue takes no points). The answer lists `ticket_prices` (and `points`). Categories do not "
                     "combine with `lines` (`400 bad_input`).")
    if "consent" in extra:
        notes.append("**News from the venue.** `marketing_email` / `marketing_sms` (only JSON `true`) are the two "
                     "optional boxes, with `consent_version` and `consent_lang` of the wording shown; they are stored "
                     "after a successful sale and never change it. The answer then has `marketing`.")
    if notes:
        d["createCheckout"] = (desc + "\n\n" + "\n\n".join(notes), params, body, responses)
    desc, params, body, responses = d["getOrder"]
    more = [x for x, op in (("`listOrderVouchers` (its vouchers)", "listOrderVouchers"),
                            ("`getOrderLinks` (ticket page, calendar and wallet links)", "getOrderLinks")) if op in extra]
    if more:
        d["getOrder"] = (desc + "\n\nSee also " + " and ".join(more) + ".", params, body, responses)


def build_openapi(app) -> dict:
    """The OpenAPI 3.1 document of the public integrator surface, as a plain dict (JSON-serialisable)."""
    ex = Examples(app)
    seating = seating_on(app)
    extra = ext_served(app)
    facts = pricing_facts()
    bands = "; ".join(
        f"tickets {lo}-{hi if hi else 'and up'}: {bps / 100:g}% (min {mn / 100:.2f} RON)"
        for lo, hi, bps, mn in _band_rows())
    if len(pricing.BANDS) == 1:
        b = pricing.BANDS[0]
        comm_line = (f"- Commission: {b.bps / 100:g}% of every paid ticket, at least {b.min_bani / 100:.2f} RON and never "
                     "more than the ticket price. Free tickets and trial events carry none.")
    else:
        comm_line = ("- Commission per paid ticket by the venue's paid tickets in the calendar month, each band only on "
                     f"the tickets inside it: {bands}. Free tickets and trial events carry none.")
    flat_line = (f"- After the trial each published event pays a flat fee: {pricing.FLAT_FEE_SMALL_BANI} bani, or "
                 f"{pricing.FLAT_FEE_BIG_BANI} bani when its capacity is above {pricing.BIG_EVENT_MIN_CAPACITY}."
                 if pricing.has_flat_fee() else "- After the trial there is no fee per event: the venue pays only the commission.")
    rl = {name: f"{_rl(app, name)[0]} per {_rl(app, name)[1]} minutes per IP address"
          for name in ("venue_create", "checkout", "auth_fail", "login_fail", "invite_fail")}
    description = f"""\
Ticketing API for integrators: create a venue, publish events, sell tickets (checkout and payment webhook) and scan them at the door.
Human documentation with a quick start, curl and Python examples: `/developers`.

## Conventions
- JSON in and out (UTF-8). Send `Content-Type: application/json` on every call with a body (at most {api.MAX_BODY // 1024} KiB, a JSON object).
- **Money** is an integer number of **bani** (1 RON = 100 bani), never a float. The currency is always RON.
- **Errors** are `{{"error": code, "message": text}}` with a fitting HTTP status. Branch on `error`; `message` is for people and is translated with `?lang=ro|en` (or `Accept-Language`).
- **Auth**: venue calls send `X-Venue-Key`; door scanner calls send `Authorization: Bearer <session>`; public calls (events, checkout, orders) send nothing; the payment webhook is signed.
- **Idempotency**: `POST /api/checkout` by `idempotency_key` (same key + email + name + phone + qty returns the same order); the payment webhook by `psp_event_id`; publishing is repeatable. `POST /api/venues` and `POST /api/events` are NOT idempotent.
- **Private events** are never listed. A missing, wrong or unneeded invite token on a private event looks exactly like an unknown event (`404 not_found`).
- **Rate limits** (per IP address, in memory, `429` + `Retry-After`): create venue {rl['venue_create']}; checkout {rl['checkout']}; wrong keys or sessions {rl['auth_fail']}; wrong door codes {rl['login_fail']}; wrong invite tokens {rl['invite_fail']}.

## Free trial and pricing (what affects an integrator)
- The first {pricing.FREE_EVENTS} paid events a venue publishes are a free trial: no flat fee, no commission, capacity capped at {pricing.FREE_EVENT_MAX_TICKETS} tickets (the publish answer shows the capped capacity). A free-entry event (`price_bani` 0) costs nothing, never takes a trial slot and is never capped (`tier` `standard`, `flat_fee_bani` 0).
{flat_line}
{comm_line}
- The buyer pays the ticket subtotal plus a processing fee of {pricing.BUYER_FEE_BPS / 100:g}% plus {pricing.BUYER_FEE_FIXED_BANI} bani per order (free orders: no fee). `quotes` on the public event shows the exact total for 1 to {engine.MAX_QTY} tickets. Machine-readable copy: `x-pricing`.
- In this version fees are calculated and reported (dashboard) but not collected.

## Test mode
A server started with `KRONVENUE_ENV=test` uses a fake payment provider: no real money, no real email, any text is accepted as payout account and `POST /api/test-payments/{{order_id}}/complete` marks an order paid. On any other server that path answers 404.
"""
    if seating:
        description += f"""
## Reserved seating
An event can have a seat layout (a theatre or a cinema room generated by `POST /api/events/{{event_id}}/layout`, draft events only). Its public detail then has `seating` instead of `quotes`; the map is `GET /api/public/events/{{event_id}}/seats` and a price is `GET /api/public/events/{{event_id}}/quote?seats=E7,E8`. Checkout takes `seats` (and `qty` must equal their number); a taken seat answers `409 seat_taken` with the list of seats. `POST /api/orders/{{order_id}}/cancel` frees an unpaid order's seats at once. A seated event with more than {pricing.FREE_EVENT_MAX_TICKETS} seats cannot take a free-trial slot (`400 bad_input` at publish). Seat prices can differ (VIP, wheelchair): the buyer fee is computed on their true sum, the commission on each seat's own price.
"""
    return {
        "openapi": "3.1.0",
        "jsonSchemaDialect": "https://spec.openapis.org/oas/3.1/dialect/base",
        "info": {"title": "KronVenue ticketing API", "version": API_VERSION,
                 "summary": "Events, checkout, tickets and door scanning for integrators.",
                 "description": description},
        "servers": [{"url": app.base_url, "description": "This server"}],
        "tags": [{"name": "Venue", "description": "Create a venue, its profile and payout account."},
                 {"name": "Events", "description": "Create and publish events, make door codes."},
                 {"name": "Public events", "description": "Read events without credentials."},
                 *([{"name": "Seating", "description": "Numbered seats: generate a room, read the seat map, price "
                                                       "a selection."}] if seating else []),
                 {"name": "Checkout", "description": "Reserve tickets and start payment."},
                 *([{"name": "Bundles", "description": "Merch, food and drinks and ticket bundles of an event, and "
                                                        "their price."}] if "listEventBundles" in extra else []),
                 *([{"name": "Ticket categories", "description": "Price cards: ticket categories (adult, child ...), "
                                                                  "their price, and the member check."}]
                   if "listEventPrices" in extra else []),
                 {"name": "Orders", "description": "Read an order and its tickets; give up an unpaid order."},
                 {"name": "Scanner", "description": "Door scanning, online and offline."},
                 {"name": "Webhooks", "description": "Payment provider callbacks."},
                 {"name": "Test mode", "description": "Only on servers started with KRONVENUE_ENV=test."}],
        "paths": _paths(app, ex),
        "components": {
            "securitySchemes": {
                "VenueKey": {"type": "apiKey", "in": "header", "name": "X-Venue-Key",
                             "description": "The venue's API key from `POST /api/venues` (shown once). Server side "
                                            "only: never in a browser or mobile app."},
                "ScannerSession": {"type": "http", "scheme": "bearer", "bearerFormat": "opaque session token",
                                   "description": "From `POST /api/scanner/login`; valid for one event."},
                "PaymentSignature": {"type": "apiKey", "in": "header", "name": "X-Fake-Signature",
                                     "description": "Lower-case hex HMAC-SHA256 of the raw request body, key = the "
                                                    "webhook secret (test provider). A real provider will define its "
                                                    "own scheme."}},
            "parameters": _parameters(seating),
            "responses": _error_responses(seating),
            "schemas": _schemas(seating, extra)},
        "x-pricing": facts,
        "x-rate-limits": {name: {"limit": _rl(app, name)[0], "window_minutes": _rl(app, name)[1], "scope": "ip"}
                          for name in rate_limit_names(app)},
    }


def rate_limit_names(app) -> list:
    """The limiters an integrator can run into. `seat_map` exists only when reserved seating is served."""
    names = ["venue_create", "checkout", "auth_fail", "login_fail", "invite_fail"]
    return names + (["seat_map"] if seating_on(app) and "seat_map" in app.rl else [])


# --------------------------------------------------------------------------- the quick start (curl) as data
# Each block is run by tests/test_apidocs.py exactly as printed (a small POSIX-shell subset: NAME=value, printf, the
# openssl HMAC pipeline, `$(date ...)` and curl with -X/-H/-d/--data-binary @- heredocs). Keep to that subset.

_SH_VENUE = r'''curl -sS -X POST "$BASE/api/venues" \
  -H "Content-Type: application/json" \
  -d '{"owner_email":"owner@example.com"}'
'''
_SH_PROFILE = r'''curl -sS -X PUT "$BASE/api/venues/me/profile" \
  -H "X-Venue-Key: $KEY" \
  -H "Content-Type: application/json" \
  -d '{"name":"Club Demo","address":"Str. Exemplu 1","city":"Brasov","capacity":@VCAP@,"company_tax_id":"RO12345678"}'
'''
_SH_PAYOUT = r'''curl -sS -X POST "$BASE/api/venues/me/payout" \
  -H "X-Venue-Key: $KEY" \
  -H "Content-Type: application/json" \
  -d '{"account_ref":"@IBAN@"}'
'''
_SH_EVENT = r'''curl -sS -X POST "$BASE/api/events" \
  -H "X-Venue-Key: $KEY" \
  -H "Content-Type: application/json" \
  -d '{"title":"@TITLE@","starts_at":"@START@","capacity":@CAP@,"price_bani":@PRICE@,"visibility":"public"}'
'''
_SH_PUBLISH = r'''curl -sS -X POST "$BASE/api/events/$EVENT_ID/publish" \
  -H "X-Venue-Key: $KEY"
'''
_SH_PUBLIC = r'''curl -sS "$BASE/api/public/events/$EVENT_ID"
'''
_SH_CHECKOUT = r'''curl -sS -X POST "$BASE/api/checkout" \
  -H "Content-Type: application/json" \
  --data-binary @- <<EOF
{"event_id":"$EVENT_ID","name":"Ion Popescu","email":"buyer@example.com","phone":"0722 123 456","qty":1,"idempotency_key":"cart-$EVENT_ID-1"}
EOF
'''
_SH_WEBHOOK = r'''# the secret the server was started with (KRONVENUE_FAKE_WEBHOOK_SECRET), for example:
#   export KRONVENUE_FAKE_WEBHOOK_SECRET=the-secret-you-chose
BODY=$(printf '{"psp_event_id":"evt_%s","order_id":"%s","psp_ref":"ref_%s","paid":true,"amount_bani":%s,"currency":"RON"}' "$ORDER_ID" "$ORDER_ID" "$ORDER_ID" "$TOTAL")
SIG=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "$KRONVENUE_FAKE_WEBHOOK_SECRET" | sed 's/^.* //')
curl -sS -X POST "$BASE/api/webhooks/payments" \
  -H "Content-Type: application/json" \
  -H "X-Fake-Signature: $SIG" \
  -d "$BODY"
'''
_SH_ORDER = r'''curl -sS "$BASE/api/orders/$ORDER_ID"
'''
_SH_DOOR = r'''curl -sS -X POST "$BASE/api/events/$EVENT_ID/door-code" \
  -H "X-Venue-Key: $KEY"
'''
_SH_LOGIN = r'''curl -sS -X POST "$BASE/api/scanner/login" \
  -H "Content-Type: application/json" \
  --data-binary @- <<EOF
{"event_id":"$EVENT_ID","door_code":"$DOOR_CODE"}
EOF
'''
_SH_SCAN = r'''curl -sS -X POST "$BASE/api/scanner/scan" \
  -H "Authorization: Bearer $SESSION" \
  -H "Content-Type: application/json" \
  --data-binary @- <<EOF
{"token":"$TOKEN","device_id":"@DEV@","scanned_at":"$(date -u +%Y-%m-%dT%H:%M:%SZ)"}
EOF
'''


_SH_SEAT_EVENT = r'''curl -sS -X POST "$BASE/api/events" \
  -H "X-Venue-Key: $KEY" \
  -H "Content-Type: application/json" \
  -d '{"title":"@STITLE@","starts_at":"@START@","capacity":@CAP@,"price_bani":@PRICE@}'
'''
_SH_SEAT_LAYOUT = r'''curl -sS -X POST "$BASE/api/events/$SEAT_EVENT_ID/layout" \
  -H "X-Venue-Key: $KEY" \
  -H "Content-Type: application/json" \
  -d '{"kind":"@KIND@","rows":@ROWS@,"seats_first_row":@PERROW@,"vip_rows":@VIPROWS@,"wheelchair":@WHEEL@,"vip_surcharge_bani":@VIP@}'
'''
_SH_SEAT_PUBLISH = r'''curl -sS -X POST "$BASE/api/events/$SEAT_EVENT_ID/publish" \
  -H "X-Venue-Key: $KEY"
'''
_SH_SEAT_MAP = r'''curl -sS "$BASE/api/public/events/$SEAT_EVENT_ID/seats"
'''
_SH_SEAT_QUOTE = r'''curl -sS "$BASE/api/public/events/$SEAT_EVENT_ID/quote?seats=@PICK@"
'''
_SH_SEAT_CHECKOUT = r'''curl -sS -X POST "$BASE/api/checkout" \
  -H "Content-Type: application/json" \
  --data-binary @- <<EOF
{"event_id":"$SEAT_EVENT_ID","name":"Ion Popescu","email":"@MAIL@","phone":"0722 123 456","qty":@QTY@,"seats":[@SEATS@],"idempotency_key":"@IDEM@-$SEAT_EVENT_ID"}
EOF
'''
_SH_SEAT_CANCEL = r'''curl -sS -X POST "$BASE/api/orders/$SEAT_ORDER_ID/cancel"
'''
_SH_SEAT_PAY = r'''curl -sS -X POST "$BASE/api/test-payments/$SEAT_ORDER_ID/complete"
'''
_SH_SEAT_ORDER = r'''curl -sS "$BASE/api/orders/$SEAT_ORDER_ID"
'''


def _fill(text: str, **vals) -> str:
    for k, v in vals.items():
        text = text.replace(f"@{k}@", str(v))
    return text


def quick_steps(app, ex: Examples | None = None) -> list[dict]:
    """The quick start as data: heading/text keys plus blocks (shell text, the documented answer, captured variables)."""
    ex = ex or Examples(app)
    fill = {"VCAP": ex.VENUE_CAPACITY, "IBAN": ex.IBAN, "TITLE": ex.TITLE, "START": ex.start_in, "CAP": ex.CAPACITY,
            "PRICE": ex.PRICE}
    detail = ex.event(quotes=True)
    detail["quotes"] = detail["quotes"][:3]     # shortened on the page; the OpenAPI example has all 10
    paid = ex.order(paid=True)
    hold_min = engine.HOLD_SECONDS // 60

    def blk(bid, op, status, sh, answer, capture=""):
        return {"id": bid, "op": op, "status": status, "sh": _fill(sh, **fill), "answer": answer, "capture": capture}

    return [
        {"h": "docs.qs0_h", "p": "docs.qs0_p", "kw": {}, "blocks": [
            {"id": "setup", "op": None, "status": None, "sh": f"BASE={app.base_url}\n", "answer": None, "capture": ""}]},
        {"h": "docs.qs1_h", "p": "docs.qs1_p", "kw": {}, "blocks": [
            blk("create-venue", "createVenue", 201, _SH_VENUE, {"venue_id": ex.VENUE_ID, "api_key": ex.KEY},
                "KEY=api_key")]},
        {"h": "docs.qs2_h", "p": "docs.qs2_p", "kw": {"cap": CAPACITY_MAX}, "blocks": [
            blk("save-profile", "saveProfile", 200, _SH_PROFILE, ex.venue("profile_done"))]},
        {"h": "docs.qs3_h", "p": "docs.qs3_p", "kw": {}, "blocks": [
            blk("link-payout", "linkPayout", 200, _SH_PAYOUT, ex.venue())]},
        {"h": "docs.qs4_h", "p": "docs.qs4_p", "kw": {}, "blocks": [
            blk("create-event", "createEvent", 201, _SH_EVENT, ex.event(status="draft", owner=True), "EVENT_ID=id")]},
        {"h": "docs.qs5_h", "p": "docs.qs5_p", "kw": {"n": pricing.FREE_EVENTS, "m": pricing.FREE_EVENT_MAX_TICKETS},
         "blocks": [blk("publish-event", "publishEvent", 200, _SH_PUBLISH, ex.event(owner=True))]},
        {"h": "docs.qs6_h", "p": "docs.qs6_p", "kw": {}, "blocks": [
            blk("read-event", "getPublicEvent", 200, _SH_PUBLIC, detail)]},
        {"h": "docs.qs7_h", "p": "docs.qs7_p", "kw": {"min": hold_min}, "blocks": [
            blk("checkout", "createCheckout", 200, _SH_CHECKOUT, ex.order(), "ORDER_ID=order_id;TOTAL=total_bani")]},
        {"h": "docs.qs8_h", "p": "docs.qs8_p", "kw": {}, "blocks": [
            blk("webhook", "receivePaymentWebhook", 200, _SH_WEBHOOK, {"ok": True})]},
        {"h": "docs.qs9_h", "p": "docs.qs9_p", "kw": {}, "blocks": [
            blk("get-order", "getOrder", 200, _SH_ORDER, paid, "TOKEN=tickets.0.token")]},
        {"h": "docs.qs10_h", "p": "docs.qs10_p", "kw": {"h": engine.SESSION_SECONDS // 3600}, "blocks": [
            blk("door-code", "createDoorCode", 200, _SH_DOOR, {"event_id": ex.EVENT_ID, "door_code": ex.DOOR_CODE},
                "DOOR_CODE=door_code"),
            blk("login", "scannerLogin", 200, _SH_LOGIN, {"session": ex.SESSION, "event": ex.event()},
                "SESSION=session")]},
        {"h": "docs.qs11_h", "p": "docs.qs11_p", "kw": {}, "blocks": [
            blk("scan", "scannerScan", 200, _fill(_SH_SCAN, DEV="door-phone-1"), ex.scan())]},
        {"h": "docs.qs11b_h", "p": "docs.qs11b_p", "kw": {}, "blocks": [
            blk("scan-again", "scannerScan", 200, _fill(_SH_SCAN, DEV="door-phone-2"), ex.scan("duplicate"))]},
    ]


def seat_steps(app, ex: Examples | None = None) -> list[dict]:
    """The reserved-seating quick start (same shape as quick_steps). Empty when the app does not serve seating."""
    if not seating_on(app):
        return []
    ex = ex or Examples(app)
    p = ex.SEAT_PARAMS
    fill = {"STITLE": ex.SEAT_TITLE, "START": ex.start_in, "CAP": ex.CAPACITY, "PRICE": ex.PRICE, "KIND": ex.SEAT_KIND,
            "ROWS": p["rows"], "PERROW": p["seats_first_row"], "VIPROWS": p["vip_rows"], "WHEEL": p["wheelchair"],
            "VIP": ex.VIP_SURCHARGE}
    pick = ",".join(ex.SEAT_PICK)
    seats_json = ",".join(f'"{s}"' for s in ex.SEAT_PICK)
    short_map = ex.seat_map()
    short_map["seats"] = short_map["seats"][:3]     # shortened on the page; the OpenAPI example has every seat
    n_seats = ex.seat_count()
    hold_min = engine.HOLD_SECONDS // 60

    def blk(bid, op, status, sh, answer, capture="", **extra):
        return {"id": bid, "op": op, "status": status, "sh": _fill(sh, **fill, **extra), "answer": answer,
                "capture": capture}

    def checkout(bid, status, answer, idem, mail, seats, qty, capture=""):
        return blk(bid, "createCheckout", status, _SH_SEAT_CHECKOUT, answer, capture,
                   IDEM=idem, MAIL=mail, SEATS=seats, QTY=qty)
    return [
        {"h": "docs.sq1_h", "p": "docs.sq1_p", "kw": {}, "blocks": [
            blk("seat-event", "createEvent", 201, _SH_SEAT_EVENT, ex.seat_event(status="draft", capacity=ex.CAPACITY),
                "SEAT_EVENT_ID=id")]},
        {"h": "docs.sq2_h", "p": "docs.sq2_p", "kw": {
            "rows": p["rows"], "per_row": p["seats_first_row"], "vip": lambda lang: pages.money(ex.VIP_SURCHARGE, lang),
            "wheel": p["wheelchair"], "seats": n_seats}, "blocks": [
            blk("seat-layout", "createSeatLayout", 200, _SH_SEAT_LAYOUT,
                {"event": ex.seat_event(status="draft"), "layout": short_map})]},
        {"h": "docs.sq3_h", "p": "docs.sq3_p", "kw": {"m": pricing.FREE_EVENT_MAX_TICKETS, "seats": n_seats},
         "blocks": [blk("seat-publish", "publishEvent", 200, _SH_SEAT_PUBLISH, ex.seat_event())]},
        {"h": "docs.sq4_h", "p": "docs.sq4_p", "kw": {}, "blocks": [
            blk("seat-map", "getSeatMap", 200, _SH_SEAT_MAP, short_map)]},
        {"h": "docs.sq5_h", "p": "docs.sq5_p", "kw": {}, "blocks": [
            blk("seat-quote", "quoteSeats", 200, _SH_SEAT_QUOTE, ex.seat_quote(), PICK=pick)]},
        {"h": "docs.sq6_h", "p": "docs.sq6_p", "kw": {"min": hold_min}, "blocks": [
            checkout("seat-checkout", 200, ex.seat_order("pending"), "seat-a", "buyer@example.com", seats_json,
                     len(ex.SEAT_PICK), "SEAT_ORDER_ID=order_id")]},
        {"h": "docs.sq7_h", "p": "docs.sq7_p", "kw": {}, "blocks": [
            checkout("seat-conflict", 409, ex.seat_taken(), "seat-b", "other@example.com", f'"{ex.SEAT_PICK[0]}"',
                     1)]},
        {"h": "docs.sq8_h", "p": "docs.sq8_p", "kw": {}, "blocks": [
            blk("seat-cancel", "cancelOrder", 200, _SH_SEAT_CANCEL, ex.seat_order("expired"))]},
        {"h": "docs.sq9_h", "p": "docs.sq9_p", "kw": {}, "blocks": [
            checkout("seat-checkout-2", 200, ex.seat_order("pending"), "seat-c", "buyer@example.com", seats_json,
                     len(ex.SEAT_PICK), "SEAT_ORDER_ID=order_id")]},
        {"h": "docs.sq10_h", "p": "docs.sq10_p", "kw": {}, "blocks": [
            blk("seat-pay", "completeTestPayment", 200, _SH_SEAT_PAY, ex.seat_order("paid", plain=True)),
            blk("seat-order", "getOrder", 200, _SH_SEAT_ORDER, ex.seat_order("paid"))]},
    ]


PY_EXAMPLE = r'''import hashlib
import hmac
import json
import os
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

BASE = os.environ.get("KRONVENUE_URL", "http://127.0.0.1:8000").rstrip("/")
SECRET = os.environ["KRONVENUE_FAKE_WEBHOOK_SECRET"].encode()  # the test server's webhook secret


def call(method, path, body=None, headers=None, raw=None):
    """One HTTP call. Returns (status, decoded JSON). 4xx and 5xx also carry a JSON body."""
    data = raw if raw is not None else (json.dumps(body).encode("utf-8") if body is not None else None)
    req = urllib.request.Request(BASE + path, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    for name, value in (headers or {}).items():
        req.add_header(name, value)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read() or b"{}")


def ok(result, expected=200):
    status, data = result
    if status != expected:
        raise SystemExit(f"HTTP {status}: {data}")
    return data


tag = uuid.uuid4().hex[:8]  # a venue email and a tax ID can be used once, so make them unique per run
venue = ok(call("POST", "/api/venues", {"owner_email": f"owner-{tag}@example.com"}), 201)
key = {"X-Venue-Key": venue["api_key"]}  # server side only, never in a browser
ok(call("PUT", "/api/venues/me/profile", {"name": "Club Demo", "address": "Str. Exemplu 1", "city": "Brasov",
                                          "capacity": 120, "company_tax_id": f"RO{int(tag, 16)}"}, key))
ok(call("POST", "/api/venues/me/payout", {"account_ref": f"test-account-{tag}"}, key))  # test server: any text

starts = datetime.now(timezone.utc) + timedelta(days=30)
event = ok(call("POST", "/api/events", {"title": "Concert Indie Live", "starts_at": starts.isoformat(),
                                        "capacity": 50, "price_bani": 3000}, key), 201)
ok(call("POST", f"/api/events/{event['id']}/publish", headers=key))

order = ok(call("POST", "/api/checkout", {"event_id": event["id"], "name": "Ion Popescu", "email": "buyer@example.com",
                                          "phone": "0722 123 456", "qty": 1, "idempotency_key": f"cart-{uuid.uuid4()}"}))
print("order", order["order_id"], order["status"], order["total_bani"], "bani")

# Play the payment provider: sign the exact bytes you send.
raw = json.dumps({"psp_event_id": f"evt-{tag}", "order_id": order["order_id"], "psp_ref": f"ref-{tag}",
                  "paid": True, "amount_bani": order["total_bani"], "currency": "RON"}).encode("utf-8")
signature = hmac.new(SECRET, raw, hashlib.sha256).hexdigest()
ok(call("POST", "/api/webhooks/payments", raw=raw, headers={"X-Fake-Signature": signature}))

order = ok(call("GET", f"/api/orders/{order['order_id']}"))
token = order["tickets"][0]["token"]
print("ticket token", token)

code = ok(call("POST", f"/api/events/{event['id']}/door-code", headers=key))["door_code"]
session = ok(call("POST", "/api/scanner/login", {"event_id": event["id"], "door_code": code}))["session"]
door = {"Authorization": f"Bearer {session}"}
for phone in (1, 2):  # the same ticket shown to two phones: the first scan wins
    scan = ok(call("POST", "/api/scanner/scan", {"token": token, "device_id": f"door-phone-{phone}",
                                                 "scanned_at": datetime.now(timezone.utc).isoformat()}, door))
    print("scan", phone, scan["result"])  # accepted, then duplicate
'''


# --------------------------------------------------------------------------- the page

SECTIONS = ["overview", "quick", "auth", "pricing", "events", "checkout", "seating", "tickets", "webhooks",
            "scanner", "errors", "limits", "sandbox", "security", "python", "reference", "gaps"]


def sections(app) -> list:
    """The page sections this app gets: all of them, minus reserved seating when it is not served."""
    return [s for s in SECTIONS if s != "seating" or seating_on(app)]


SECTION_KEY = {"overview": "docs.s_overview", "quick": "docs.s_quick", "auth": "docs.s_auth",
               "pricing": "docs.s_pricing", "events": "docs.s_events", "checkout": "docs.s_checkout",
               "seating": "docs.s_seating", "tickets": "docs.s_tickets", "webhooks": "docs.s_webhooks", "scanner": "docs.s_scanner",
               "errors": "docs.s_errors", "limits": "docs.s_limits", "sandbox": "docs.s_sandbox",
               "security": "docs.s_security", "python": "docs.s_python", "reference": "docs.s_reference",
               "gaps": "docs.s_gaps"}
AUTH_KEY = {"none": "docs.auth_none", "venue": "docs.auth_key", "session": "docs.auth_session",
            "signature": "docs.auth_sig", "test": "docs.auth_test"}
# (error code, HTTP statuses, text key, retry key)
ERROR_ROWS = [
    ("bad_input", "400", "docs.er_bad_input", "docs.er_retry_no"),
    *[(code, "400", f"docs.er_{code.split('_')[0]}", "docs.er_retry_no") for code in buyer.API_CODES],
    ("bad_json", "400", "docs.er_bad_json", "docs.er_retry_no"),
    ("bad_payload", "400", "docs.er_bad_payload", "docs.er_retry_no"),
    ("unauthorized", "401", "docs.er_unauthorized", "docs.er_retry_no"),
    ("bad_signature", "401", "docs.er_bad_signature", "docs.er_retry_no"),
    ("forbidden", "403", "docs.er_forbidden", "docs.er_retry_no"),
    ("not_found", "404", "docs.er_not_found", "docs.er_retry_no"),
    ("method_not_allowed", "405", "docs.er_method", "docs.er_retry_no"),
    ("not_active", "409", "docs.er_not_active", "docs.er_retry_no"),
    ("sold_out", "409", "docs.er_sold_out", "docs.er_retry_no"),
    ("expired", "410", "docs.er_expired", "docs.er_retry_no"),
    ("event_cancelled", "410", "docs.er_event_cancelled", "docs.er_retry_no"),
    ("too_large", "413", "docs.er_too_large", "docs.er_retry_no"),
    ("unsupported_media_type", "415", "docs.er_unsupported", "docs.er_retry_no"),
    ("rate_limited", "429", "docs.er_rate", "docs.er_retry_wait"),
    ("server_error", "500", "docs.er_server", "docs.er_retry_yes"),
    ("payments_unavailable", "503", "docs.er_payments", "docs.er_retry_wait"),
]
SEAT_ERROR_ROWS = [("seat_taken", "409", "docs.er_seat_taken", "docs.er_retry_seats")]


def error_rows(app) -> list:
    """The error table of this app: reserved seating adds `seat_taken` (409) when it is served."""
    rows = list(ERROR_ROWS)
    if seating_on(app):
        at = next(i for i, r in enumerate(rows) if r[0] == "sold_out") + 1
        rows[at:at] = SEAT_ERROR_ROWS
    served = ext_served(app)
    extra = [r[:4] for r in EXT_ERROR_ROWS if r[4] in served]   # bundles' age check, ticket categories, member check
    if extra:
        at = next(i for i, r in enumerate(rows) if r[0] == "bad_payload") + 1
        rows[at:at] = extra
    return rows


class _Page:
    def __init__(self, app, lang: str):
        self.app, self.lang = app, lang
        self.ex = Examples(app)

    def t(self, key: str, **kw) -> str:
        return T(self.lang, key, **kw)

    def money(self, bani: int) -> str:
        return pages.money(bani, self.lang)

    def section(self, sid: str, inner: str) -> str:
        return (f'<section id="{sid}" aria-labelledby="{sid}-h"><h2 id="{sid}-h">{self.t(SECTION_KEY[sid])}</h2>'
                f"{inner}</section>")

    def ul(self, keys: list[str], **kw) -> str:
        return '<ul class="plain">' + "".join(f"<li>{self.t(k, **kw)}</li>" for k in keys) + "</ul>"

    # --- sections
    def overview(self) -> str:
        t = self.t
        rows = [
            [t("docs.ov_base"), f"<code>{esc(self.app.base_url)}</code>"],
            [t("docs.ov_format"), t("docs.ov_format_v", kib=api.MAX_BODY // 1024)],
            [t("docs.s_auth"), t("docs.ov_auth_v")],
            [t("docs.ov_money"), t("docs.ov_money_v")],
            [t("docs.ov_time"), t("docs.ov_time_v")],
            [t("docs.ov_errors"), t("docs.ov_errors_v")],
            [t("docs.ov_lang"), t("docs.ov_lang_v")],
            [t("docs.ov_spec"), f'{t("docs.ov_spec_v")} <a href="/api/openapi.json">/api/openapi.json</a>'],
        ]
        return self.section("overview", self._kv_table(t("docs.s_overview"), rows))

    def _kv_table(self, caption: str, rows: list[list[str]]) -> str:
        body = "".join(f'<tr><th scope="row">{a}</th><td>{b}</td></tr>' for a, b in rows)
        return (f'<div class="tablewrap" tabindex="0" role="region" aria-label="{caption}"><table class="ref kv">'
                f'<caption class="sr">{caption}</caption><tbody>{body}</tbody></table></div>')

    def steps_html(self, steps: list) -> str:
        """Headings, texts, runnable curl blocks and documented answers of a step list (see quick_steps)."""
        t = self.t
        out = []
        for s in steps:
            kw = {k: (v(self.lang) if callable(v) else v) for k, v in s["kw"].items()}
            out.append(f'<div class="step"><h3>{t(s["h"])}</h3><p>{t(s["p"], **kw)}</p>')
            for b in s["blocks"]:
                attrs = {"step": b["id"]}
                if b["op"]:
                    attrs.update({"op": b["op"], "status": str(b["status"]), "capture": b["capture"]})
                out.append(_codebox(b["sh"], "bash", attrs))
                if b["answer"] is not None:
                    out.append(f'<p class="hint">{t("docs.qs_answer", status=b["status"])}</p>')
                    out.append(_codebox(json.dumps(b["answer"], indent=2, ensure_ascii=False), "json",
                                        {"answer": b["id"]}))
                if b["capture"]:
                    keep = ", ".join(
                        f"<code>{esc(var)}</code> = <code>{esc(re.sub(r'[.](\d+)', r'[\1]', path))}</code>"
                        for var, path in (c.split("=", 1) for c in b["capture"].split(";")))
                    out.append(f'<p class="hint">{t("docs.qs_keep")} {keep}</p>')
            out.append("</div>")
        return "".join(out)

    def quick(self) -> str:
        steps = quick_steps(self.app, self.ex)
        n = sum(1 for s in steps for b in s["blocks"] if b["op"])
        return self.section("quick", f"<p>{self.t('docs.qs_intro', n=n)}</p>" + self.steps_html(steps))

    def seating(self) -> str:
        t, lang = self.t, self.lang
        sn, smin = _rl(self.app, "seat_map") if "seat_map" in self.app.rl else (0, 1)
        kinds = [[f"<code>{k}</code>", t(f"docs.sx_front_{spec['front']}"),
                  "<code>" + esc(", ".join(f"{n} {v}" for n, v in spec["defaults"].items())) + "</code>"]
                 for k, spec in ext_seating.KINDS.items()]
        per_row = ext_seating.MAX_PER_ROW
        ranges = []
        for name, (lo, hi) in ext_seating.PARAM_RANGES.items():
            ranges.append([f"<code>{name}</code>", t("docs.sx_range", lo=lo, hi=hi),
                           t(f"docs.sx_param_{name}", per_row=per_row)])
        ranges.append(["<code>vip_from</code>", "<code>" + " | ".join(ext_seating.VIP_FROM) + "</code>",
                       t("docs.sx_param_vip_from")])
        steps = seat_steps(self.app, self.ex)
        flow_n = sum(1 for s in steps for b in s["blocks"] if b["op"])
        return self.section("seating", (
            f'<p>{t("docs.sx_p1")}</p>'
            f'<h3>{t("docs.sx_venue_h")}</h3><p>{t("docs.sx_venue_p1")}</p><p>{t("docs.sx_venue_p2")}</p>'
            + _table(t("docs.sx_kinds_h"), [t("docs.sx_col_kind"), t("docs.sx_col_front"), t("docs.sx_col_defaults")],
                     kinds)
            + _table(t("docs.sx_params_h"), [t("docs.sx_col_param"), t("docs.sx_col_range"), t("docs.pr_col_rule")],
                     ranges)
            + f'<p>{t("docs.sx_total", max=_num(ext_seating.MAX_SEATS, lang))}</p>'
            f'<h3>{t("docs.sx_seat_h")}</h3><p>{t("docs.sx_seat_p")}</p>'
            f'<h3>{t("docs.sx_buyer_h")}</h3><p>{t("docs.sx_buyer_p1")}</p>'
            f'<p>{t("docs.sx_buyer_p2", n=sn, min=smin)}</p><p>{t("docs.sx_buyer_p3", max=engine.MAX_QTY)}</p>'
            f'<h3>{t("docs.sx_checkout_h")}</h3><p>{t("docs.sx_checkout_p1", min=engine.HOLD_SECONDS // 60)}</p>'
            f'<p>{t("docs.sx_checkout_p2")}</p><p>{t("docs.sx_checkout_p3")}</p>'
            f'<h3>{t("docs.sx_cancel_h")}</h3><p>{t("docs.sx_cancel_p", min=engine.HOLD_SECONDS // 60)}</p>'
            f'<h3>{t("docs.sx_trial_h")}</h3><p>{t("docs.sx_trial_p", m=pricing.FREE_EVENT_MAX_TICKETS)}</p>'
            f'<h3>{t("docs.sx_flow_h")}</h3><p>{t("docs.sx_flow_p", n=flow_n)}</p>' + self.steps_html(steps)))

    def auth(self) -> str:
        t = self.t
        n, mins = _rl(self.app, "auth_fail")
        sess_h = engine.SESSION_SECONDS // 3600
        return self.section("auth", (
            f'<h3>{t("docs.au_venue_h")}</h3><p>{t("docs.au_venue_p")}</p>'
            f'<h3>{t("docs.au_scanner_h")}</h3><p>{t("docs.au_scanner_p", h=sess_h)}</p>'
            f'<h3>{t("docs.au_public_h")}</h3><p>{t("docs.au_public_p")}</p>'
            f'<p>{t("docs.au_fail_p", n=n, min=mins)}</p>'))

    def pricing(self) -> str:
        t, lang, m = self.t, self.lang, self.money
        small_bani, big_bani = pricing.FLAT_FEE_SMALL_BANI, pricing.FLAT_FEE_BIG_BANI
        one_band = len(pricing.BANDS) == 1
        head = [t("docs.pr_col_item"), t("docs.pr_col_rule"), t("docs.pr_col_amount")]
        venue_rows = [[t("docs.pr_trial"), t("docs.pr_trial_v", n=pricing.FREE_EVENTS, m=pricing.FREE_EVENT_MAX_TICKETS),
                       m(0)]]
        if pricing.has_flat_fee():
            venue_rows += [
                [t("docs.pr_flat_small"), t("docs.pr_flat_small_v", big_min=pricing.BIG_EVENT_MIN_CAPACITY), m(small_bani)],
                [t("docs.pr_flat_big"), t("docs.pr_flat_big_v", big_min=pricing.BIG_EVENT_MIN_CAPACITY), m(big_bani)],
            ]
        else:
            venue_rows.append([t("docs.pr_flat_none"), t("docs.pr_flat_none_v"), m(0)])
        if one_band:
            band = pricing.BANDS[0]
            venue_rows.append([t("docs.pr_comm"), t("docs.pr_comm_one_v"),
                               t("docs.pr_comm_one_amount", pct=_pct(band.bps, lang), min=m(band.min_bani))])
        else:
            venue_rows.append([t("docs.pr_comm"), t("docs.pr_comm_v"), t("docs.pr_comm_amount")])
        band_rows = []
        for lo, hi, bps, mn in _band_rows():
            span = (t("docs.pr_band_all") if one_band
                    else t("docs.pr_band_over", lo=_num(lo - 1, lang)) if hi is None
                    else t("docs.pr_band_range", lo=_num(lo, lang), hi=_num(hi, lang)))
            band_rows.append([span, f"{_pct(bps, lang)}%", m(mn)])
        pct = _pct(pricing.BUYER_FEE_BPS, lang)
        fixed = m(pricing.BUYER_FEE_FIXED_BANI)
        buyer_rows = [
            [t("docs.pr_buyer_ticket"), t("docs.pr_buyer_ticket_v", max=_num(PRICE_MAX_BANI, lang)),
             t("docs.pr_by_venue")],
            [t("docs.pr_buyer_fee"), t("docs.pr_buyer_fee_v", pct=pct, fixed=fixed),
             t("docs.pr_fee_amount", pct=pct, fixed=fixed)],
            [t("docs.pr_buyer_total"), t("docs.pr_buyer_total_v"), t("docs.pr_total_amount")],
        ]
        price = self.ex.PRICE
        q1, q4 = pricing.quote_order(price, 1), pricing.quote_order(price, 4)
        c1, c301 = pricing.commission(0, 1, price), pricing.commission(300, 1, price)
        return self.section("pricing", (
            f'<p>{t("docs.pr_intro")}</p>'
            + _table(t("docs.pr_venue_h"), head, venue_rows)
            + _table(t("docs.pr_band_one_h") if one_band else t("docs.pr_band_h"),
                     [t("docs.pr_band_col_tickets"), t("docs.pr_band_col_rate"),
                                          t("docs.pr_band_col_min")], band_rows)
            + _table(t("docs.pr_buyer_h"), head, buyer_rows)
            + f'<h3>{t("docs.pr_example_h", price=m(price))}</h3>'
            + f'<p>{t("docs.pr_example_p1", tot1=m(q1.total), sub1=m(q1.subtotal), fee1=m(q1.buyer_fee), tot4=m(q4.total), sub4=m(q4.subtotal), fee4=m(q4.buyer_fee))}</p>'
            + (f'<p>{t("docs.pr_example_one_p2", c1=m(c1))}</p>' if one_band
               else f'<p>{t("docs.pr_example_p2", c1=m(c1), c301=m(c301))}</p>')
            + (f'<p>{t("docs.pr_note_seats")}</p>' if seating_on(self.app) else "")
            + f'<p class="card note">{t("docs.pr_note_collect")}</p>'))

    def events(self) -> str:
        t = self.t
        n, mins = _rl(self.app, "invite_fail")
        return self.section("events", (
            f'<p>{t("docs.ev_life_p")}</p>'
            f'<p>{t("docs.ev_cap_p", cap=_num(CAPACITY_MAX, self.lang), m=pricing.FREE_EVENT_MAX_TICKETS)}</p>'
            f'<h3>{t("docs.ev_private_h")}</h3><p>{t("docs.ev_private_p1")}</p><p>{t("docs.ev_private_p2")}</p>'
            f'<p>{t("docs.ev_private_p3", n=n, min=mins, m=engine.MAX_FAILURES)}</p>'))

    def checkout(self) -> str:
        t = self.t
        status_rows = [[f"<code>{s}</code>", t(f"docs.st_{s}")] for s in ORDER_STATUSES]
        return self.section("checkout", (
            f'<p>{t("docs.co_p1", max=engine.MAX_QTY)}</p>'
            f'<h3>{t("docs.co_idem_h")}</h3><p>{t("docs.co_idem_p1", lo=IDEM_MIN, hi=IDEM_MAX)}</p>'
            f'<p>{t("docs.co_idem_p2")}</p><p>{t("docs.co_idem_p3")}</p>'
            f'<p>{t("docs.co_hold_p", min=engine.HOLD_SECONDS // 60, max=engine.MAX_QTY)}</p>'
            f'<p>{t("docs.co_pay_p")}</p>'
            + (f'<p>{t("docs.co_seats_p")}</p>' if seating_on(self.app) else "")
            + _table(t("docs.co_states_h"), [t("docs.co_col_status"), t("docs.col_meaning")], status_rows)
            + f'<p>{t("docs.co_poll_p")}</p>'))

    def tickets(self) -> str:
        t = self.t
        return self.section("tickets", "".join(f'<p>{t(k)}</p>' for k in ("docs.tk_p1", "docs.tk_p2", "docs.tk_p3",
                                                                          "docs.tk_p4")))

    def webhooks(self) -> str:
        t = self.t
        fields = [
            ["<code>psp_event_id</code>", "<code>string</code>", t("docs.wh_f_psp_event")],
            ["<code>order_id</code>", "<code>string</code>", t("docs.wh_f_order")],
            ["<code>psp_ref</code>", "<code>string</code>", t("docs.wh_f_psp_ref")],
            ["<code>paid</code>", "<code>boolean</code>", t("docs.wh_f_paid")],
            ["<code>amount_bani</code>", "<code>integer</code>", t("docs.wh_f_amount")],
            ["<code>currency</code>", "<code>string</code>", t("docs.wh_f_currency")],
        ]
        return self.section("webhooks", (
            f'<p>{t("docs.wh_p1")}</p><h3>{t("docs.wh_sig_h")}</h3><p>{t("docs.wh_sig_p")}</p>'
            f'<h3>{t("docs.wh_fields_h")}</h3>'
            + _table(t("docs.wh_fields_h"), [t("docs.wh_col_field"), t("docs.wh_col_type"), t("docs.pr_col_rule")],
                     fields)
            + _codebox(json.dumps(self.ex.webhook(), indent=2), "json")
            + f'<h3>{t("docs.wh_idem_h")}</h3><p>{t("docs.wh_idem_p1")}</p><p>{t("docs.wh_idem_p2")}</p>'
              f'<p>{t("docs.wh_late_p")}</p>'))

    def scanner(self) -> str:
        t = self.t
        n_login, mins = _rl(self.app, "login_fail")
        res_rows = [[f"<code>{r}</code>", t(f"docs.sc_r_{r}")] for r in SCAN_RESULTS]
        return self.section("scanner", (
            f'<p>{t("docs.sc_p1")}</p><ol>'
            f'<li>{t("docs.sc_s1")}</li><li>{t("docs.sc_s2", h=engine.SESSION_SECONDS // 3600)}</li>'
            f'<li>{t("docs.sc_s3")}</li>'
            f'<li>{t("docs.sc_s4", n=SYNC_MAX, k=sync_practical_limit(), kib=api.MAX_BODY // 1024)}</li></ol>'
            + _table(t("docs.sc_res_h"), [t("docs.sc_col_result"), t("docs.col_meaning")], res_rows)
            + f'<p>{t("docs.sc_p2", s=api.SCAN_FUTURE_SKEW)}</p>'
              f'<p>{t("docs.sc_p3", dev=SHORT_FIELD_MAX, n=n_login, min=mins, m=engine.MAX_FAILURES)}</p>'))

    def errors(self) -> str:
        t = self.t
        rows = [[f"<code>{code}</code>", status, t(text, kib=api.MAX_BODY // 1024), t(retry)]
                for code, status, text, retry in error_rows(self.app)]
        example = {"error": "not_found", "message": i18n.tr(self.lang, "api.nf_event")}
        return self.section("errors", (
            f'<p>{t("docs.er_p1")}</p>'
            + _codebox(json.dumps(example, indent=2, ensure_ascii=False), "json")
            + _table(t("docs.s_errors"), [t("docs.er_col_code"), t("docs.er_col_http"), t("docs.er_col_when"),
                                          t("docs.er_col_retry")], rows)))

    def limits(self) -> str:
        t, app = self.t, self.app

        def rate(name):
            n, mins = _rl(app, name)
            return t("docs.li_rate", n=n, min=mins)
        rows = [
            [t("docs.li_venue_create"), rate("venue_create")], [t("docs.li_checkout"), rate("checkout")],
            [t("docs.li_auth"), rate("auth_fail")], [t("docs.li_login"), rate("login_fail")],
            [t("docs.li_invite"), rate("invite_fail")],
            [t("docs.li_body"), t("docs.li_kib", kib=api.MAX_BODY // 1024)],
            [t("docs.li_qty"), t("docs.li_range", max=engine.MAX_QTY)],
            [t("docs.li_scans"), str(SYNC_MAX)],
        ]
        if seating_on(app) and "seat_map" in app.rl:
            rows.insert(2, [t("docs.li_seatmap"), rate("seat_map")])
        return self.section("limits", f'<p>{t("docs.li_p1")}</p>' + _table(
            t("docs.s_limits"), [t("docs.li_col_what"), t("docs.li_col_limit")], rows))

    def sandbox(self) -> str:
        t = self.t
        return self.section("sandbox", f'<p>{t("docs.sb_p1")}</p>' + self.ul(
            [f"docs.sb_li{i}" for i in range(1, 7)]))

    def security(self) -> str:
        return self.section("security", self.ul([f"docs.se_li{i}" for i in range(1, 8)]))

    def python(self) -> str:
        return self.section("python", f'<p>{self.t("docs.py_p")}</p>' + _codebox(PY_EXAMPLE, "python",
                                                                                 {"example": "python"}))

    def reference(self) -> str:
        t = self.t
        rows = []
        for op_id, method, path, auth in ops(self.app):
            rows.append([f'<span class="m m-{method.lower()}">{method}</span>', f"<code>{esc(path)}</code>",
                         t(AUTH_KEY[auth]), t(f"docs.op_{op_id}")])
        return self.section("reference", _table(
            t("docs.s_reference"), [t("docs.rf_col_method"), t("docs.rf_col_path"), t("docs.rf_col_auth"),
                                    t("docs.rf_col_what")], rows, row_header=False, hide_caption=True))

    def gaps(self) -> str:
        """Known limits: what the API cannot do yet (marked 'not available yet') and limits to design for."""
        t = self.t
        n, mins = _rl(self.app, "checkout")
        na, lim = "docs.gp_tag_na", "docs.gp_tag_limit"
        items = [(na, t("docs.gp_li1")), (na, t("docs.gp_li2")), (na, t("docs.gp_li3")), (na, t("docs.gp_li4")),
                 (na, t("docs.gp_li5")), (lim, t("docs.gp_li6", n=n, min=mins)),
                 (lim, t("docs.gp_li7", n=SYNC_MAX, k=sync_practical_limit(), kib=api.MAX_BODY // 1024)),
                 (lim, t("docs.gp_li8"))]
        lis = "".join(f'<li><span class="badge{" bad" if tag == na else ""}">{t(tag)}</span> {text}</li>'
                      for tag, text in items)
        return self.section("gaps", f'<p>{t("docs.gp_p")}</p><ul class="plain">{lis}</ul>')

    # --- whole page
    def render(self) -> str:
        t, lang = self.t, self.lang
        toc = "".join(f'<li><a href="#{sid}">{t(SECTION_KEY[sid])}</a></li>' for sid in sections(self.app))
        mode = "docs.mode_test" if self.app.test_mode() else "docs.mode_live"
        body = f"""<div class="docs">
<section class="hero docs-hero">
  <h1>{t('docs.h1')}</h1>
  <p class="lead">{t('docs.lead')}</p>
  <p class="btns"><a class="btn primary big" href="#quick">{t('docs.btn_quick')}</a>
     <a class="btn big" href="/api/openapi.json">{t('docs.btn_openapi')}</a></p>
  <p class="card note" role="note">{t(mode)}</p>
</section>
<nav class="card toc" aria-labelledby="toc-h"><h2 id="toc-h">{t('docs.toc_aria')}</h2><ul>{toc}</ul></nav>
{''.join(getattr(self, sid)() for sid in sections(self.app))}
</div>"""
        markup = pages.layout(lang, i18n.tr(lang, "docs.title"), body, page="docs")
        head = (f'<meta name="description" content="{esc(i18n.tr(lang, "docs.lead"))}">\n'
                '<link rel="stylesheet" href="/developers/docs.css">\n')
        markup = markup.replace("</head>", head + "</head>", 1)
        return markup.replace("</body>", '<script src="/developers/docs.js" defer></script>\n</body>', 1)


def render_page(app, lang: str) -> str:
    return _Page(app, lang).render()


# --------------------------------------------------------------------------- stylesheet and script (CSP: 'self')

CSS = """/* KronVenue developer docs: extra styles on top of /static/app.css. Served from this site (CSP style-src 'self'). */
.sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; }
.docs .btns { display: flex; gap: 8px; flex-wrap: wrap; }
.docs section { margin: 0 0 8px; }
.docs h2 { scroll-margin-top: 12px; margin-top: 30px; padding-top: 14px; border-top: 1px solid var(--line); }
.docs .toc h2 { border-top: 0; margin-top: 0; padding-top: 0; font-size: 1.05rem; }
.docs h3 { margin-top: 20px; }
.docs ol, .docs ul.plain { padding-left: 22px; margin: 0 0 12px; }
.docs li { margin: 0 0 6px; }
.toc ul { list-style: none; margin: 0; padding: 0; display: grid; grid-template-columns: 1fr; gap: 0 16px; }
@media (min-width: 640px) { .toc ul { grid-template-columns: repeat(2, 1fr); } }
.toc a { display: inline-block; padding: 6px 0; }
.docs code { font-size: .9em; background: var(--bg); border: 1px solid var(--line); border-radius: 4px; padding: 0 4px; overflow-wrap: anywhere; }
.docs pre code { background: none; border: 0; padding: 0; font-size: inherit; overflow-wrap: normal; }
pre.code { white-space: pre; overflow-x: auto; word-break: normal; font-size: .85rem; line-height: 1.45; tab-size: 2; margin: 0; padding: 12px; }
.codebox { margin: 0 0 14px; }
.codebar { display: flex; justify-content: space-between; align-items: center; gap: 8px; min-height: 36px; }
.codebar .tag { color: var(--muted); font-size: .75rem; font-weight: 700; text-transform: uppercase; letter-spacing: .06em; }
.tablewrap { overflow-x: auto; border: 1px solid var(--line); border-radius: 8px; background: var(--card); margin: 0 0 16px; }
table.ref { border-collapse: collapse; width: 100%; min-width: 520px; font-size: .92rem; }
table.ref caption { text-align: left; font-weight: 700; padding: 10px 12px 4px; }
table.ref th, table.ref td { text-align: left; vertical-align: top; padding: 8px 12px; border-top: 1px solid var(--line); }
table.ref thead th { color: var(--muted); font-size: .75rem; text-transform: uppercase; letter-spacing: .04em; }
table.ref thead tr:first-child th { border-top: 0; }
table.ref tbody th { font-weight: 600; }
table.kv { min-width: 0; }
table.kv th { width: 9.5em; color: var(--muted); font-weight: 600; }
.m { display: inline-block; min-width: 3.8em; text-align: center; font: 700 .72rem/1 ui-monospace, Consolas, Menlo, monospace; padding: 5px 6px; border-radius: 4px; border: 1px solid currentColor; }
.m-get { color: var(--ok); } .m-post { color: var(--focus); } .m-put { color: var(--warn); }
.step { margin: 0 0 8px; }
@media print { .codebar .btn { display: none; } pre.code { white-space: pre-wrap; } }
"""

JS = """/* KronVenue developer docs: adds a Copy button to every code block. Needs /static/common.js (window.KV). */
(function () {
  'use strict';
  var KV = window.KV;
  if (!KV) return;
  Array.prototype.forEach.call(document.querySelectorAll('.codebox'), function (box) {
    var bar = box.querySelector('.codebar'), pre = box.querySelector('pre');
    if (!bar || !pre) return;
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'btn small';
    btn.textContent = KV.t('common.copy');
    btn.addEventListener('click', function () { KV.copy(pre.textContent, btn); });
    bar.appendChild(btn);
  });
})();
"""


# --------------------------------------------------------------------------- routes

class _Docs:
    def __init__(self, app):
        self.app = app

    def openapi(self, req):
        body = json.dumps(build_openapi(self.app), indent=2, ensure_ascii=False).encode("utf-8")
        resp = api.Response(200, body, "application/json; charset=utf-8")
        resp.set("Access-Control-Allow-Origin", "*")   # a public, read-only document: lets Swagger UI / Redoc load it
        return resp

    def page(self, req):
        return api.html_response(render_page(self.app, req.lang))

    def redirect(self, req):
        return api.Response(301, b"", "text/plain; charset=utf-8", [("Location", "/developers")])

    def css(self, req):
        resp = api.Response(200, CSS.encode("utf-8"), api.MIME[".css"])
        resp.set("Cache-Control", "no-cache")
        return resp

    def js(self, req):
        resp = api.Response(200, JS.encode("utf-8"), api.MIME[".js"])
        resp.set("Cache-Control", "no-cache")
        return resp


def routes(app):
    d = _Docs(app)
    return [
        ("GET", r"/api/openapi\.json", d.openapi),
        ("GET", r"/developers", d.page),
        ("GET", r"/developers/", d.redirect),
        ("GET", r"/developers/docs\.css", d.css),
        ("GET", r"/developers/docs\.js", d.js),
    ]
