# Card payments: Stripe Connect

KronVenue takes card payments through Stripe Connect with **direct charges**: the ticket money settles in each venue's
own Stripe account (the venue is the merchant), and KronVenue's part is taken at the same moment as the Stripe
application fee. KronVenue never holds venue money. Code: `kronvenue/stripe_connect.py` (provider, API client, webhook
signature), `kronvenue/ext_stripe.py` (venue sign-up routes), tests in `tests/test_stripe.py` (against a fake of the
Stripe API; Stripe itself has not been called yet). The setup steps in Romanian are in `docs/DEPLOY.md`, step 9.

## Money flow

| Who | Pays or gets |
| --- | --- |
| Buyer | ticket subtotal + buyer fee (2% + 1.20 RON per order), on Stripe Checkout, in RON |
| Venue | gets the total minus the application fee, in its Stripe balance, paid out to its bank by Stripe |
| KronVenue | application fee = buyer fee + the venue's commission (`Engine.platform_fee_estimate`, 2% per ticket, at least 0.30 RON, none on free-trial events) |
| KronVenue | pays Stripe's processing fees (about 1.5% + 1 RON per card payment), and the Connect fees: 10 RON per active venue per month and 0.25% + 1.50 RON per payout (Stripe Romania pricing, 28 November 2026) |

The connected accounts are created with controller properties (Stripe docs: "migrate to controller properties"):
`fees.payer=application` (the platform pays Stripe's fees on direct charges), `losses.payments=application` (required
with that fee setting: **the platform is liable for chargebacks and negative balances**, so the venue contract must let
KronVenue recover them), `requirement_collection=stripe` (Stripe runs the identity checks) and
`stripe_dashboard.type=express` (the venue sees its payments and payouts in Stripe's Express dashboard). Country `RO`,
capabilities `card_payments` and `transfers`.

## Flows

1. **Venue sign-up.** In the wizard (`/start`), step 2 shows "Connect the Stripe account" when the server has Stripe keys.
   `POST /api/venues/me/stripe/onboard` creates the connected account on first use and returns a one-time Stripe
   onboarding link. Stripe sends the venue back to `/start?stripe=return` (or `?stripe=refresh` when the link expired);
   the wizard calls `GET /api/venues/me/stripe`, which reads the account from Stripe. When `charges_enabled` is true the
   venue's payout is linked as `stripe:<account id>` and its onboarding becomes `active`. Stripe's `account.updated`
   webhook does the same without the venue coming back.
2. **Checkout.** For a pending order, `create_checkout` creates a Checkout Session on the venue's account (header
   `Stripe-Account`) with two lines (the tickets, the processing fee), `payment_intent_data[application_fee_amount]`,
   `metadata[kronvenue_order_id]`, `success_url=/t/<order>`, `cancel_url=/e/<event>`, a 31-minute life (Stripe's
   minimum is 30) and `Idempotency-Key: kv-checkout-<order>`. A retried checkout returns the stored page. If the venue
   cannot take payments yet, or Stripe fails, the order is cancelled at once (its stock goes back) and the buyer gets 503.
3. **Payment.** `checkout.session.completed` (or `checkout.session.async_payment_succeeded`) with
   `payment_status=paid`, currency `ron` and `amount_total` equal to the order total marks the order paid
   (`Engine.confirm_paid`, idempotent by event id) and queues the ticket e-mail. A payment that arrives after the
   10-minute hold ran out is the engine's late-payment path: the tickets are taken back if still free, else the order
   becomes `refund_due` and shows as a payment issue.
4. **Refund.** From the venue's Dashboard ("Orders and refunds" under an event, or "Cancel the event"),
   `ext_refunds` asks Stripe for the whole charge back: `POST /v1/refunds` on the venue's account with
   `payment_intent`, `refund_application_fee=true` (KronVenue's fee and commission go back to the venue, so the buyer gets
   ticket price and processing fee) and `Idempotency-Key: kv-refund-<order>`. Only when Stripe accepts it is the order
   marked refunded (tickets void, places back on sale) and the buyer e-mailed. Stripe keeps its own processing fee, which
   the platform paid. `charge_already_refunded` counts as done. A whole refund made in the Stripe Dashboard arrives as
   `charge.refunded` and is applied the same way; a partial one is left alone.

## Settings (`/etc/kronvenue/env`)

| Variable | Value |
| --- | --- |
| `STRIPE_SECRET_KEY` | `sk_test_...` in pilot (the app refuses a live key when `KRONVENUE_ENV=test`), `sk_live_...` in production |
| `STRIPE_WEBHOOK_SECRET` | `whsec_...` of the endpoint below |

Webhook endpoint (Stripe Dashboard, Developers, Webhooks): URL `https://<domain>/api/webhooks/payments`, events from
**connected accounts**, events `checkout.session.completed`, `checkout.session.async_payment_succeeded`,
`account.updated`, `charge.refunded`, `charge.refund.updated`, `refund.updated`, `refund.failed`. Signatures are checked on every call (`Stripe-Signature`, HMAC-SHA256, any `v1`, 5 minutes).

Without `STRIPE_SECRET_KEY` nothing changes: test mode keeps the fake provider, production answers 503 to paid checkouts.
With Stripe keys the fake `/api/test-payments` route is off, even in test mode.

## Known gaps

- **Refunds** are whole orders only (KronVenue's policy). A refund the buyer's bank refuses later (a closed or lost card:
  Stripe reports the refund as `failed` and the money returns to the venue's balance) is recorded, the buyer is e-mailed
  that the organiser will pay them back another way, and the venue sees it on its Dashboard until it marks it settled.
- Cancelling an event closes the Stripe Checkout pages still open for it (`POST /v1/checkout/sessions/{id}/expire`); a
  payment that still slips through becomes refund-due and is refunded from the Dashboard.
- A refund is paid from the venue's Stripe balance; when the balance is short, Stripe debits the venue's next payouts
  and the platform carries the negative balance meanwhile (venue contract art. 2.8).
- A venue must finish the Stripe sign-up before it can publish anything, free events included (the same rule as the
  IBAN before).
- Venues that linked an IBAN in pilot have no Stripe account: they sign up again from the wizard before selling.
- Not tried against real Stripe yet: run the test-mode checklist in `docs/DEPLOY.md`, step 9, before going live.
