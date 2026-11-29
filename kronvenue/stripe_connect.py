"""Card payments through Stripe Connect: direct charges on each venue's own Stripe account (docs/STRIPE.md).

Money flow: the buyer pays on Stripe Checkout, the ticket money settles in the VENUE's Stripe account (the venue is the
merchant; KronVenue never holds it), and KronVenue's part (the buyer fee plus the venue's commission,
Engine.platform_fee_estimate) is taken at the same moment as the Stripe application fee. The connected accounts are
created with controller properties so that the PLATFORM pays Stripe's processing fees (fees.payer=application) and is
liable for losses such as chargebacks (losses.payments=application, which Stripe requires with that fee setting); the
venue signs up on Stripe's hosted onboarding and sees its money in the Express dashboard.

Plain HTTPS to api.stripe.com with the standard library: form-encoded POSTs, `Authorization: Bearer <secret key>`,
`Stripe-Account` for calls on a venue's account, `Idempotency-Key` on every POST. Webhooks are verified with the
`Stripe-Signature` header (HMAC-SHA256 over "<t>.<raw body>", any v1 value, 300 s tolerance).

Settings: STRIPE_SECRET_KEY (sk_test_... or sk_live_...), STRIPE_WEBHOOK_SECRET (whsec_... of the Connect endpoint).
Nothing logs a key, a signature or a buyer's address.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from . import db
from .payments import PaymentError, PaymentProvider

log = logging.getLogger("kronvenue.stripe")

API_BASE = "https://api.stripe.com"
TOLERANCE = 300                  # seconds a webhook signature stays valid
CHECKOUT_MINUTES = 30            # Stripe's shortest Checkout Session life
MIN_CHARGE_BANI = 200            # Stripe's minimum charge in RON

SCHEMA = """
CREATE TABLE IF NOT EXISTS stripe_accounts (
  venue_id          TEXT PRIMARY KEY REFERENCES venues(id),
  account_id        TEXT NOT NULL UNIQUE,
  charges_enabled   INTEGER NOT NULL DEFAULT 0 CHECK (charges_enabled IN (0, 1)),
  payouts_enabled   INTEGER NOT NULL DEFAULT 0 CHECK (payouts_enabled IN (0, 1)),
  details_submitted INTEGER NOT NULL DEFAULT 0 CHECK (details_submitted IN (0, 1)),
  created_at        TEXT NOT NULL,
  updated_at        TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS stripe_checkouts (
  order_id   TEXT PRIMARY KEY REFERENCES orders(id),
  account_id TEXT NOT NULL,
  session_id TEXT NOT NULL UNIQUE,
  url        TEXT NOT NULL,
  fee_bani   INTEGER NOT NULL CHECK (fee_bani >= 0),
  expires_at TEXT NOT NULL,
  created_at TEXT NOT NULL
);
"""


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class StripeError(Exception):
    """A call to Stripe failed. `status` is the HTTP status (0 = network), `code` Stripe's error code if any."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{status} {code}: {message}"[:300])
        self.status, self.code, self.message = status, code, message[:300]


class NotReady(Exception):
    """The venue cannot take card payments yet (no Stripe account, or Stripe has not enabled charges)."""


def flatten(params: dict, prefix: str = "") -> list[tuple[str, str]]:
    """Stripe's form encoding: {"a": {"b": 1}, "c": [{"d": 2}]} -> a[b]=1, c[0][d]=2. Booleans become true/false."""
    out: list[tuple[str, str]] = []
    for key, value in params.items():
        name = f"{prefix}[{key}]" if prefix else str(key)
        if value is None:
            continue
        if isinstance(value, dict):
            out += flatten(value, name)
        elif isinstance(value, (list, tuple)):
            for i, item in enumerate(value):
                if isinstance(item, dict):
                    out += flatten(item, f"{name}[{i}]")
                else:
                    out.append((f"{name}[{i}]", str(item)))
        elif isinstance(value, bool):
            out.append((name, "true" if value else "false"))
        else:
            out.append((name, str(value)))
    return out


class StripeClient:
    def __init__(self, secret_key: str, base: str = API_BASE, timeout: float = 20.0):
        if not secret_key.startswith(("sk_test_", "sk_live_", "rk_test_", "rk_live_")):
            raise ValueError("STRIPE_SECRET_KEY must start with sk_test_ or sk_live_")
        base = base.rstrip("/")
        if base != API_BASE and not base.startswith(("http://127.0.0.1:", "http://localhost:")):
            raise ValueError("the Stripe API base must be https://api.stripe.com (or a local test double)")
        self._key = secret_key
        self.base = base
        self.timeout = timeout
        self.live = "_live_" in secret_key

    def request(self, method: str, path: str, params: dict | None = None, *, account: str | None = None,
                idempotency_key: str | None = None) -> dict:
        url = self.base + path
        data = None
        headers = {"Authorization": f"Bearer {self._key}", "User-Agent": "KronVenue/1.0"}
        if method == "GET" and params:
            url += "?" + urllib.parse.urlencode(flatten(params))
        elif params is not None:
            data = urllib.parse.urlencode(flatten(params)).encode("ascii")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if account:
            headers["Stripe-Account"] = account
        if idempotency_key and method == "POST":
            headers["Idempotency-Key"] = idempotency_key
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read(4 * 1024 * 1024)
        except urllib.error.HTTPError as e:
            raw = e.read(64 * 1024)
            try:
                err = json.loads(raw.decode("utf-8")).get("error", {})
            except (ValueError, UnicodeDecodeError, AttributeError):
                err = {}
            raise StripeError(e.code, str(err.get("code") or err.get("type") or "error"),
                              str(err.get("message") or "Stripe refused the request")) from None
        except (urllib.error.URLError, OSError) as e:
            raise StripeError(0, "network", type(e).__name__) from None
        try:
            out = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise StripeError(502, "bad_response", "Stripe answered something that is not JSON") from None
        if not isinstance(out, dict):
            raise StripeError(502, "bad_response", "Stripe answered something that is not an object")
        return out


def verify_signature(secret: str, header: str, body: bytes, now: float, tolerance: int = TOLERANCE) -> bool:
    """Stripe-Signature: t=<unix>,v1=<hex>[,v1=...]. True when one v1 matches and t is within the tolerance."""
    if not secret or not header:
        return False
    t, sigs = None, []
    for part in header.split(","):
        k, _, v = part.strip().partition("=")
        if k == "t":
            t = v
        elif k == "v1":
            sigs.append(v)
    if not t or not t.isdigit() or not sigs:
        return False
    if abs(now - int(t)) > tolerance:
        return False
    expected = hmac.new(secret.encode(), t.encode() + b"." + body, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, s) for s in sigs)


def sign(secret: str, body: bytes, t: int) -> str:
    """A valid Stripe-Signature header value (tests and local tools)."""
    return f"t={t},v1=" + hmac.new(secret.encode(), str(t).encode() + b"." + body, hashlib.sha256).hexdigest()


class Store:
    """The two Stripe tables, on a connection per thread."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._local = threading.local()
        conn = self.conn()
        conn.executescript(SCHEMA)

    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = db.connect(self.db_path)
            self._local.conn = c
        return c

    def account_for_venue(self, venue_id: str) -> sqlite3.Row | None:
        return self.conn().execute("SELECT * FROM stripe_accounts WHERE venue_id = ?", (venue_id,)).fetchone()

    def venue_for_account(self, account_id: str) -> str | None:
        r = self.conn().execute("SELECT venue_id FROM stripe_accounts WHERE account_id = ?", (account_id,)).fetchone()
        return r["venue_id"] if r else None

    def save_account(self, venue_id: str, account_id: str, now: float) -> None:
        self.conn().execute("INSERT INTO stripe_accounts (venue_id, account_id, created_at, updated_at) VALUES (?, ?, ?, ?) "
                            "ON CONFLICT (venue_id) DO NOTHING", (venue_id, account_id, _iso(now), _iso(now)))

    def update_flags(self, account_id: str, acct: dict, now: float) -> None:
        self.conn().execute(
            "UPDATE stripe_accounts SET charges_enabled = ?, payouts_enabled = ?, details_submitted = ?, updated_at = ? "
            "WHERE account_id = ?",
            (int(acct.get("charges_enabled") is True), int(acct.get("payouts_enabled") is True),
             int(acct.get("details_submitted") is True), _iso(now), account_id))

    def checkout_for_order(self, order_id: str) -> sqlite3.Row | None:
        return self.conn().execute("SELECT * FROM stripe_checkouts WHERE order_id = ?", (order_id,)).fetchone()

    def save_checkout(self, order_id, account_id, session, fee, now) -> None:
        self.conn().execute(
            "INSERT INTO stripe_checkouts (order_id, account_id, session_id, url, fee_bani, expires_at, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (order_id) DO NOTHING",
            (order_id, account_id, session["id"], session["url"], fee, _iso(int(session.get("expires_at") or now)),
             _iso(now)))

    def venue_of_order(self, order_id: str) -> tuple[str, str] | None:
        """(venue id, event title) of an order."""
        r = self.conn().execute("SELECT e.venue_id, e.title FROM orders o JOIN events e ON e.id = o.event_id "
                                "WHERE o.id = ?", (order_id,)).fetchone()
        return (r["venue_id"], r["title"]) if r else None


class StripeConnectProvider(PaymentProvider):
    """PaymentProvider for Stripe Connect direct charges (see the module docstring)."""

    name = "stripe"

    def __init__(self, secret_key: str, webhook_secret: str, db_path: str, base_url: str, fee_for, *,
                 api_base: str = API_BASE, clock=time.time):
        self.client = StripeClient(secret_key, api_base)
        self.webhook_secret = webhook_secret
        self.store = Store(db_path)
        self.base_url = base_url.rstrip("/")
        self.fee_for = fee_for                # order id -> bani the platform keeps (Engine.platform_fee_estimate)
        self.clock = clock

    @property
    def live(self) -> bool:
        return self.client.live

    # ---------------------------------------------------------------- venue accounts
    def ensure_account(self, venue: dict) -> str:
        """The venue's connected account id, created on first use (country RO, Express dashboard, platform pays fees)."""
        row = self.store.account_for_venue(venue["id"])
        if row is not None:
            return row["account_id"]
        params = {
            "country": "RO",
            "email": venue.get("owner_email") or None,
            "controller": {"fees": {"payer": "application"}, "losses": {"payments": "application"},
                           "requirement_collection": "stripe", "stripe_dashboard": {"type": "express"}},
            "capabilities": {"card_payments": {"requested": True}, "transfers": {"requested": True}},
            "business_profile": {"name": venue.get("name") or None, "mcc": "7922",   # theatrical producers, ticket agencies
                                 "product_description": "Bilete la evenimente vândute prin KronVenue"},
            "metadata": {"kronvenue_venue_id": venue["id"]},
        }
        acct = self.client.request("POST", "/v1/accounts", params, idempotency_key=f"kv-account-{venue['id']}")
        account_id = str(acct.get("id") or "")
        if not account_id.startswith("acct_"):
            raise StripeError(502, "bad_response", "Stripe did not return an account id")
        self.store.save_account(venue["id"], account_id, self.clock())
        self.store.update_flags(account_id, acct, self.clock())
        return account_id

    def onboarding_link(self, account_id: str, return_url: str, refresh_url: str) -> str:
        link = self.client.request("POST", "/v1/account_links", {
            "account": account_id, "type": "account_onboarding", "return_url": return_url, "refresh_url": refresh_url,
            "collection_options": {"fields": "eventually_due"}})
        url = str(link.get("url") or "")
        if not url.startswith("https://"):
            raise StripeError(502, "bad_response", "Stripe did not return an onboarding link")
        return url

    def refresh_account(self, account_id: str) -> dict:
        """Read the account from Stripe, store its flags and return them."""
        acct = self.client.request("GET", f"/v1/accounts/{urllib.parse.quote(account_id)}")
        self.store.update_flags(account_id, acct, self.clock())
        return {k: acct.get(k) is True for k in ("charges_enabled", "payouts_enabled", "details_submitted")}

    # ---------------------------------------------------------------- PaymentProvider
    def create_checkout(self, order: dict) -> dict:
        oid = str(order.get("order_id") or order.get("id"))
        old = self.store.checkout_for_order(oid)
        if old is not None:                        # a retried checkout gets the same Stripe page back
            return {"provider": self.name, "redirect_url": old["url"]}
        venue = self.store.venue_of_order(oid)
        if venue is None:
            raise NotReady("unknown order")
        venue_id, title = venue
        acct = self.store.account_for_venue(venue_id)
        if acct is None or not acct["charges_enabled"]:
            raise NotReady("the venue has not finished its Stripe sign-up")
        total, subtotal, fee_buyer = int(order["total_bani"]), int(order["subtotal_bani"]), int(order["buyer_fee_bani"])
        if total < MIN_CHARGE_BANI:
            raise NotReady("the order is below Stripe's minimum card payment (2.00 RON)")
        fee = int(self.fee_for(oid))
        fee = max(1, min(fee, total - 1))          # Stripe: positive and below the charge
        now = self.clock()
        lines = [{"price_data": {"currency": "ron", "unit_amount": subtotal,
                                 "product_data": {"name": str(title)[:250] or "KronVenue"}}, "quantity": 1}]
        if fee_buyer > 0:
            lines.append({"price_data": {"currency": "ron", "unit_amount": fee_buyer,
                                         "product_data": {"name": "Taxă de procesare / Processing fee"}}, "quantity": 1})
        session = self.client.request("POST", "/v1/checkout/sessions", {
            "mode": "payment",
            "line_items": lines,
            "payment_intent_data": {"application_fee_amount": fee, "metadata": {"kronvenue_order_id": oid}},
            "customer_email": order.get("buyer_email") or None,
            "client_reference_id": oid,
            "metadata": {"kronvenue_order_id": oid},
            "success_url": f"{self.base_url}/t/{oid}",
            "cancel_url": f"{self.base_url}/e/{order.get('event_id')}",
            "expires_at": int(now) + CHECKOUT_MINUTES * 60 + 60,
            "locale": "auto",
        }, account=acct["account_id"], idempotency_key=f"kv-checkout-{oid}")
        if not str(session.get("url") or "").startswith("https://") or not session.get("id"):
            raise StripeError(502, "bad_response", "Stripe did not return a checkout page")
        if int(session.get("amount_total") or total) != total:
            raise StripeError(502, "bad_response", "Stripe computed another total")
        self.store.save_checkout(oid, acct["account_id"], session, fee, now)
        return {"provider": self.name, "redirect_url": session["url"]}

    def refund(self, order: dict) -> dict:
        """Refund the whole charge on the venue's account, with `refund_application_fee` so KronVenue's fee and
        commission go back to the venue and the buyer gets everything (venue contract art. 2.7). Stripe keeps its own
        processing fee, which the platform paid. Idempotent per order (`kv-refund-<order>`): a retry, a double click or
        a second server answers with the same refund."""
        oid = str(order.get("order_id") or order.get("id"))
        return self._refund(oid, str(order.get("psp_ref") or ""), f"kv-refund-{oid}", order.get("total_bani"))

    def expire_checkout(self, order: dict) -> bool:
        """Close the Stripe Checkout page of an unpaid order (an event was cancelled), so it takes no more money.
        Returns whether Stripe closed it; a page that is already complete or expired is simply left as it is."""
        oid = str(order.get("order_id") or order.get("id"))
        row = self.store.checkout_for_order(oid)
        if row is None:
            return False
        try:
            self.client.request("POST", f"/v1/checkout/sessions/{urllib.parse.quote(row['session_id'])}/expire", {},
                                account=row["account_id"], idempotency_key=f"kv-expire-{oid}")
        except StripeError as e:
            log.info("checkout not expired (%s)", e.code or e.status)
            return False
        return True

    def refund_payment(self, order: dict, psp_ref: str, key: str) -> dict:
        """Give back ONE payment of an order: a second payment on an order that was already paid (a payment issue).
        Whole, with its application fee; idempotent per `key` (the issue id). The order itself is not touched."""
        oid = str(order.get("order_id") or order.get("id"))
        return self._refund(oid, str(psp_ref or ""), f"kv-refund-{key}", None)

    def _refund(self, oid: str, ref: str, idem: str, expected) -> dict:
        row = self.store.checkout_for_order(oid)
        if row is None:
            raise PaymentError("not_refundable", "this order was not paid through Stripe")
        acct = row["account_id"]
        try:
            if ref.startswith("cs_"):              # kept when Stripe sent no payment intent with the session
                session = self.client.request("GET", f"/v1/checkout/sessions/{urllib.parse.quote(ref)}", account=acct)
                ref = str(session.get("payment_intent") or "")
            if not ref.startswith("pi_"):
                raise PaymentError("not_refundable", "no Stripe payment to refund")
            refund = self.client.request("POST", "/v1/refunds", {
                "payment_intent": ref, "refund_application_fee": True, "reason": "requested_by_customer",
                "metadata": {"kronvenue_order_id": oid}}, account=acct, idempotency_key=idem)
        except StripeError as e:
            if e.code == "charge_already_refunded":  # refunded earlier, for example in the Stripe Dashboard
                return {"refund_ref": "", "status": "succeeded"}
            raise PaymentError("refund_failed", e.message or e.code) from None
        rid, status = str(refund.get("id") or ""), refund.get("status")
        if not rid.startswith("re_") or status in ("failed", "canceled"):
            raise PaymentError("refund_failed", f"Stripe refund status: {status}")
        if expected is not None and refund.get("amount") != expected:
            log.warning("refund amount differs from the order total for one order")
        return {"refund_ref": rid, "status": "pending" if status in ("pending", "requires_action") else "succeeded"}

    def verify_signature(self, headers: dict, body: bytes) -> bool:
        return verify_signature(self.webhook_secret, str((headers or {}).get("stripe-signature", "")), body, self.clock())

    def parse_webhook(self, headers: dict, body: bytes) -> dict:
        if not self.verify_signature(headers, body):
            raise PaymentError("bad_signature", "invalid webhook signature")
        try:
            event = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise PaymentError("bad_payload", "webhook body is not valid JSON") from None
        if not isinstance(event, dict) or not isinstance(event.get("id"), str):
            raise PaymentError("bad_payload", "not a Stripe event")
        kind = event.get("type")
        obj = (event.get("data") or {}).get("object") or {}
        out = {"psp_event_id": event["id"][:200], "order_id": "", "psp_ref": "", "paid": False, "amount_bani": None,
               "stripe_type": kind}
        if kind == "account.updated" and isinstance(obj, dict) and str(obj.get("id", "")).startswith("acct_"):
            self.store.update_flags(obj["id"], obj, self.clock())
            out["stripe_account"] = {"id": obj["id"], "charges_enabled": obj.get("charges_enabled") is True,
                                     "venue_id": self.store.venue_for_account(obj["id"])}
            return out
        if kind in ("checkout.session.completed", "checkout.session.async_payment_succeeded") and isinstance(obj, dict):
            if obj.get("payment_status") != "paid":
                return out                         # a delayed payment method: async_payment_succeeded follows
            oid = (obj.get("metadata") or {}).get("kronvenue_order_id") or obj.get("client_reference_id")
            if not isinstance(oid, str) or not oid:
                return out                         # a session KronVenue did not create
            if str(obj.get("currency", "")).lower() != "ron":
                raise PaymentError("bad_payload", "only RON payments are accepted")
            amount = obj.get("amount_total")
            if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
                raise PaymentError("bad_payload", "amount_total is missing")
            out.update(order_id=oid[:200], psp_ref=str(obj.get("payment_intent") or obj.get("id"))[:200], paid=True,
                       amount_bani=amount)
            return out
        if kind in ("charge.refund.updated", "refund.updated", "refund.failed") and isinstance(obj, dict):
            rid = str(obj.get("id") or "")
            if rid.startswith("re_") and obj.get("status") == "failed":   # the bank sent the money back to the venue
                out["refund_failed"] = {"refund_ref": rid[:200],
                                        "reason": str(obj.get("failure_reason") or "unknown")[:100]}
            return out
        if kind == "charge.refunded" and isinstance(obj, dict):
            pi = obj.get("payment_intent")              # the order's psp_ref
            if isinstance(pi, str) and pi.startswith("pi_"):
                refunds = obj.get("refunds") if isinstance(obj.get("refunds"), dict) else {}
                data = refunds.get("data") if isinstance(refunds.get("data"), list) else []
                rid = data[0].get("id") if data and isinstance(data[0], dict) else ""
                out["refund"] = {"psp_ref": pi[:200], "full": obj.get("refunded") is True,
                                 "refund_ref": str(rid or "")[:200]}
        return out


def from_env(env, db_path: str, base_url: str, fee_for, *, clock=time.time) -> StripeConnectProvider | None:
    """The provider when STRIPE_SECRET_KEY is set, else None. Refuses a live key on a test-mode server."""
    key = (env.get("STRIPE_SECRET_KEY") or "").strip()
    if not key:
        return None
    if env.get("KRONVENUE_ENV") == "test" and "_live_" in key:
        raise RuntimeError("a live Stripe key on a test-mode server (KRONVENUE_ENV=test): use sk_test_ keys there")
    secret = (env.get("STRIPE_WEBHOOK_SECRET") or "").strip()
    if not secret.startswith("whsec_"):
        raise RuntimeError("STRIPE_WEBHOOK_SECRET (whsec_...) is required with STRIPE_SECRET_KEY")
    return StripeConnectProvider(key, secret, db_path, base_url, fee_for,
                                 api_base=(env.get("STRIPE_API_BASE") or API_BASE), clock=clock)
