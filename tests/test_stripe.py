"""Card payments through Stripe Connect (kronvenue/stripe_connect.py, kronvenue/ext_stripe.py) against a small fake of the
Stripe API run by the test: venue sign-up, the wizard, the checkout as a direct charge with the platform's application
fee, signed webhooks, refusals and failures. Stripe itself is never contacted."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from datetime import datetime, timedelta, timezone  # noqa: E402

from qa_support import BUYER, MASTER, call  # noqa: E402
from kronvenue import api, pricing, stripe_connect  # noqa: E402
from kronvenue.engine import Engine  # noqa: E402

WHSEC = "whsec_test_secret_for_kronvenue"


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, status, obj):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _record(self, form):
        self.server.calls.append({"method": self.command, "path": self.path, "form": form,
                                  "headers": {k.lower(): v for k, v in self.headers.items()}})

    def do_GET(self):
        self._record({})
        s = self.server
        if self.path.startswith("/v1/accounts/"):
            acct = self.path.rsplit("/", 1)[1]
            return self._send(200, {"id": acct, "object": "account", "charges_enabled": s.charges_enabled,
                                    "payouts_enabled": s.charges_enabled, "details_submitted": s.charges_enabled})
        self._send(404, {"error": {"code": "resource_missing", "message": "no"}})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        form = dict(parse_qsl(self.rfile.read(n).decode()))
        self._record(form)
        s = self.server
        if s.fail_next:
            s.fail_next = False
            return self._send(500, {"error": {"type": "api_error", "message": "boom"}})
        if self.path == "/v1/accounts":
            return self._send(200, {"id": "acct_test1", "object": "account", "charges_enabled": False,
                                    "payouts_enabled": False, "details_submitted": False})
        if self.path == "/v1/account_links":
            return self._send(200, {"object": "account_link", "url": "https://connect.stripe.test/setup/e/abc",
                                    "expires_at": int(time.time()) + 300})
        if self.path == "/v1/checkout/sessions":
            total = sum(int(v) for k, v in form.items() if k.endswith("[unit_amount]"))
            s.sessions += 1
            return self._send(200, {"id": f"cs_test_{s.sessions}", "object": "checkout.session",
                                    "url": f"https://checkout.stripe.test/c/pay/cs_test_{s.sessions}",
                                    "amount_total": total, "currency": "ron", "payment_status": "unpaid",
                                    "payment_intent": None, "expires_at": int(form.get("expires_at", 0))})
        if self.path.startswith("/v1/checkout/sessions/") and self.path.endswith("/expire"):
            return self._send(200, {"id": self.path.split("/")[4], "object": "checkout.session", "status": "expired"})
        if self.path == "/v1/refunds":
            if s.refund_error:
                code, s.refund_error = s.refund_error, None
                return self._send(400, {"error": {"type": "invalid_request_error", "code": code, "message": "refused"}})
            s.refunds += 1
            return self._send(200, {"id": f"re_test_{s.refunds}", "object": "refund", "status": s.refund_status,
                                    "amount": s.refund_amount, "payment_intent": form.get("payment_intent")})
        self._send(404, {"error": {"code": "resource_missing", "message": "no"}})


class FakeStripe(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.calls, self.charges_enabled, self.fail_next, self.sessions = [], False, False, 0
        self.refunds, self.refund_error, self.refund_amount, self.refund_status = 0, None, None, "succeeded"
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def base(self):
        return f"http://127.0.0.1:{self.server_address[1]}"

    def posts(self, path):
        return [c for c in self.calls if c["method"] == "POST" and c["path"] == path]


class StripeCase(unittest.TestCase):
    env_mode = "production"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.stripe = FakeStripe()
        self.addCleanup(self.stripe.server_close)
        self.addCleanup(self.stripe.shutdown)
        self.engine = Engine(os.path.join(self._tmp.name, "kv.db"), MASTER)
        self.outbox = os.path.join(self._tmp.name, "outbox")
        env = {"KRONVENUE_ENV": self.env_mode, "STRIPE_SECRET_KEY": "sk_test_kronvenue123", "STRIPE_WEBHOOK_SECRET": WHSEC,
               "STRIPE_API_BASE": self.stripe.base}
        self.app = api.create_app(self.engine, env=env, outbox_dir=self.outbox, base_url="https://kronvenue.test",
                                  limits={"venue_create": (1000, 3600), "checkout": (1000, 600)})
        self.n = 0

    def tearDown(self):
        self.engine.close()
        self._tmp.cleanup()

    def req(self, method, path, **kw):
        return call(self.app, method, path, **kw)

    def venue_with_profile(self):
        self.n += 1
        r = self.req("POST", "/api/venues", body={"owner_email": f"owner{self.n}@example.ro"})
        key = r.json()["api_key"]
        h = {"X-Venue-Key": key}
        p = self.req("PUT", "/api/venues/me/profile", headers=h, body={
            "name": "Pub Stripe", "address": "Str. Unu 1", "city": "Brașov", "capacity": 300,
            "company_tax_id": f"RO{7000 + self.n}"})
        self.assertEqual(p.status, 200, p.text)
        return key, h

    def active_venue(self):
        key, h = self.venue_with_profile()
        self.assertEqual(self.req("POST", "/api/venues/me/stripe/onboard", headers=h, body={}).status, 200)
        self.stripe.charges_enabled = True
        s = self.req("GET", "/api/venues/me/stripe", headers=h)
        self.assertEqual(s.json()["venue"]["onboarding"], "active", s.text)
        return key, h

    def event(self, h, price=3000, capacity=50):
        starts = (datetime.now(timezone.utc) + timedelta(days=30)).replace(microsecond=0).isoformat()  # real clock here
        r = self.req("POST", "/api/events", headers=h, body={"title": "Concert", "starts_at": starts,
                                                             "capacity": capacity, "price_bani": price})
        ev = r.json()
        self.assertEqual(r.status, 201, r.text)
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/publish", headers=h).status, 200)
        return ev

    def checkout(self, ev, qty=2, idem=None):
        return self.req("POST", "/api/checkout", body={"event_id": ev["id"], "email": "fan@example.ro", "qty": qty,
                                                       "idempotency_key": idem or f"k-{uuid.uuid4()}", **BUYER})

    def webhook(self, event: dict, *, t=None, secret=WHSEC):
        raw = json.dumps(event).encode()
        sig = stripe_connect.sign(secret, raw, int(time.time()) if t is None else t)
        return self.req("POST", "/api/webhooks/payments", raw=raw, headers={"Stripe-Signature": sig},
                        ctype="application/json")

    def paid_event(self, order_id, amount, *, currency="ron", pi="pi_test_1", evt=None):
        return {"id": evt or f"evt_{uuid.uuid4().hex[:12]}", "type": "checkout.session.completed", "account": "acct_test1",
                "data": {"object": {"id": "cs_test_1", "object": "checkout.session", "payment_status": "paid",
                                    "amount_total": amount, "currency": currency, "payment_intent": pi,
                                    "client_reference_id": order_id, "metadata": {"kronvenue_order_id": order_id}}}}


class Onboarding(StripeCase):
    def test_wizard_sends_the_venue_to_stripe_instead_of_asking_an_iban(self):
        page = self.req("GET", "/start?lang=ro").text
        self.assertIn('data-payout="stripe"', page)
        self.assertIn('id="stripe-go"', page)
        self.assertNotIn('id="iban"', page)

    def test_account_with_platform_paid_fees_and_a_reused_account(self):
        key, h = self.venue_with_profile()
        r = self.req("POST", "/api/venues/me/stripe/onboard", headers=h, body={})
        self.assertEqual(r.status, 200, r.text)
        self.assertTrue(r.json()["url"].startswith("https://connect.stripe.test/"))
        (acc,) = self.stripe.posts("/v1/accounts")
        f = acc["form"]
        self.assertEqual((f["country"], f["controller[fees][payer]"], f["controller[losses][payments]"],
                          f["controller[stripe_dashboard][type]"], f["controller[requirement_collection]"]),
                         ("RO", "application", "application", "express", "stripe"))
        self.assertEqual(f["capabilities[card_payments][requested]"], "true")
        self.assertEqual(acc["headers"]["authorization"], "Bearer sk_test_kronvenue123")
        self.assertTrue(acc["headers"]["idempotency-key"].startswith("kv-account-"))
        (link,) = self.stripe.posts("/v1/account_links")
        self.assertEqual((link["form"]["account"], link["form"]["type"]), ("acct_test1", "account_onboarding"))
        self.assertEqual(link["form"]["return_url"], "https://kronvenue.test/start?stripe=return")
        self.req("POST", "/api/venues/me/stripe/onboard", headers=h, body={})
        self.assertEqual(len(self.stripe.posts("/v1/accounts")), 1, "the account is created once")
        self.assertEqual(len(self.stripe.posts("/v1/account_links")), 2, "a fresh link every time")

    def test_the_venue_becomes_active_only_when_stripe_enables_charges(self):
        key, h = self.venue_with_profile()
        self.req("POST", "/api/venues/me/stripe/onboard", headers=h, body={})
        s = self.req("GET", "/api/venues/me/stripe", headers=h).json()
        self.assertEqual((s["connected"], s["charges_enabled"], s["venue"]["onboarding"]), (True, False, "profile_done"))
        self.stripe.charges_enabled = True
        s = self.req("GET", "/api/venues/me/stripe", headers=h).json()
        self.assertEqual((s["charges_enabled"], s["venue"]["onboarding"]), (True, "active"))

    def test_account_updated_webhook_activates_the_venue(self):
        key, h = self.venue_with_profile()
        self.req("POST", "/api/venues/me/stripe/onboard", headers=h, body={})
        evt = {"id": "evt_acct_1", "type": "account.updated", "account": "acct_test1",
               "data": {"object": {"id": "acct_test1", "object": "account", "charges_enabled": True,
                                   "payouts_enabled": True, "details_submitted": True}}}
        self.assertEqual(self.webhook(evt).status, 200)
        me = self.req("GET", "/api/venues/me", headers=h).json()
        self.assertEqual(me["onboarding"], "active")

    def test_routes_need_a_venue_key(self):
        self.assertEqual(self.req("POST", "/api/venues/me/stripe/onboard", body={}).status, 401)
        self.assertEqual(self.req("GET", "/api/venues/me/stripe").status, 401)

    def test_stripe_down_is_a_clear_502(self):
        key, h = self.venue_with_profile()
        self.stripe.fail_next = True
        r = self.req("POST", "/api/venues/me/stripe/onboard", headers=h, body={})
        self.assertEqual((r.status, r.json()["error"]), (502, "stripe_unavailable"))
        self.assertNotIn("sk_test", r.text)


class Checkout(StripeCase):
    def test_direct_charge_with_the_application_fee_then_paid_by_webhook(self):
        key, h = self.active_venue()
        self.event(h), self.event(h)                       # the 2 free-trial events
        ev = self.event(h, price=3000)                     # a standard event: 2% commission
        r = self.checkout(ev, qty=2)
        self.assertEqual(r.status, 200, r.text)
        o = r.json()
        self.assertEqual(o["status"], "pending")
        self.assertTrue(o["payment"]["redirect_url"].startswith("https://checkout.stripe.test/"))
        (sess,) = self.stripe.posts("/v1/checkout/sessions")
        f = sess["form"]
        self.assertEqual(sess["headers"]["stripe-account"], "acct_test1")
        q = pricing.quote_order(3000, 2)
        commission = pricing.commission(0, 2, 3000)
        self.assertEqual(int(f["payment_intent_data[application_fee_amount]"]), q.buyer_fee + commission)
        self.assertEqual(int(f["line_items[0][price_data][unit_amount]"]) + int(f["line_items[1][price_data][unit_amount]"]),
                         q.total)
        self.assertEqual((f["line_items[0][price_data][currency]"], f["mode"]), ("ron", "payment"))
        self.assertEqual(f["metadata[kronvenue_order_id]"], o["order_id"])
        self.assertEqual(f["success_url"], f"https://kronvenue.test/t/{o['order_id']}")
        w = self.webhook(self.paid_event(o["order_id"], q.total))
        self.assertEqual(w.status, 200, w.text)
        paid = self.engine.get_order(o["order_id"])
        self.assertEqual((paid["status"], len(paid["tickets"]), paid["commission_bani"], paid["psp_ref"]),
                         ("paid", 2, commission, "pi_test_1"))
        self.assertTrue(Path(self.outbox, f"order-{o['order_id']}.eml").exists())

    def test_free_trial_event_fee_is_the_buyer_fee_only(self):
        key, h = self.active_venue()
        ev = self.event(h, price=3000)
        self.checkout(ev, qty=1)
        (sess,) = self.stripe.posts("/v1/checkout/sessions")
        self.assertEqual(int(sess["form"]["payment_intent_data[application_fee_amount]"]),
                         pricing.quote_order(3000, 1).buyer_fee)

    def test_a_retried_checkout_gets_the_same_stripe_page(self):
        key, h = self.active_venue()
        ev = self.event(h)
        a = self.checkout(ev, idem="same-key-123").json()
        b = self.checkout(ev, idem="same-key-123").json()
        self.assertEqual(a["payment"]["redirect_url"], b["payment"]["redirect_url"])
        self.assertEqual(len(self.stripe.posts("/v1/checkout/sessions")), 1)

    def test_a_venue_without_card_payments_gives_the_tickets_back(self):
        key, h = self.venue_with_profile()
        self.req("POST", "/api/venues/me/payout", headers=h, body={"account_ref": "RO49AAAA1B31007593840000"})
        ev = self.event(h)                                  # active with an IBAN, but no Stripe account
        r = self.checkout(ev, qty=3)
        self.assertEqual((r.status, r.json()["error"]), (503, "payments_unavailable"))
        self.assertEqual(self.engine.get_event(ev["id"])["sold"], 0, "the hold is released at once")

    def test_stripe_failing_gives_the_tickets_back(self):
        key, h = self.active_venue()
        ev = self.event(h)
        self.stripe.fail_next = True
        r = self.checkout(ev, qty=2)
        self.assertEqual(r.status, 503)
        self.assertEqual(self.engine.get_event(ev["id"])["sold"], 0)

    def test_free_tickets_never_touch_stripe(self):
        key, h = self.active_venue()
        ev = self.event(h, price=0)
        r = self.checkout(ev, qty=2)
        self.assertEqual(r.json()["status"], "paid")
        self.assertEqual(self.stripe.posts("/v1/checkout/sessions"), [])


class Webhooks(StripeCase):
    def order(self):
        key, h = self.active_venue()
        ev = self.event(h)
        o = self.checkout(ev, qty=1).json()
        return o["order_id"], pricing.quote_order(3000, 1).total

    def test_bad_or_old_signatures_are_refused(self):
        oid, total = self.order()
        self.assertEqual(self.webhook(self.paid_event(oid, total), secret="whsec_wrong").status, 401)
        self.assertEqual(self.webhook(self.paid_event(oid, total), t=int(time.time()) - 600).status, 401)
        raw = json.dumps(self.paid_event(oid, total)).encode()
        self.assertEqual(self.req("POST", "/api/webhooks/payments", raw=raw, ctype="application/json").status, 401)
        self.assertEqual(self.engine.get_order(oid)["status"], "pending")

    def test_currency_and_amount_must_match(self):
        oid, total = self.order()
        self.assertEqual(self.webhook(self.paid_event(oid, total, currency="eur")).status, 400)
        self.assertEqual(self.webhook(self.paid_event(oid, total - 1)).status, 400)
        self.assertEqual(self.engine.get_order(oid)["status"], "pending")

    def test_a_replayed_event_changes_nothing_and_unpaid_sessions_wait(self):
        oid, total = self.order()
        unpaid = self.paid_event(oid, total)
        unpaid["data"]["object"]["payment_status"] = "unpaid"
        self.assertEqual(self.webhook(unpaid).status, 200)
        self.assertEqual(self.engine.get_order(oid)["status"], "pending")
        evt = self.paid_event(oid, total, evt="evt_once")
        self.assertEqual(self.webhook(evt).status, 200)
        self.assertEqual(self.webhook(evt).status, 200)
        o = self.engine.get_order(oid)
        self.assertEqual((o["status"], len(o["tickets"])), ("paid", 1))

    def test_other_events_are_acknowledged(self):
        self.assertEqual(self.webhook({"id": "evt_x", "type": "payout.paid", "data": {"object": {}}}).status, 200)


class Refunds(StripeCase):
    """Full refunds on the venue's account, with the platform's fee given back (venue contract art. 2.7)."""

    def paid(self):
        key, h = self.active_venue()
        ev = self.event(h, price=3000)
        oid = self.checkout(ev, qty=2).json()["order_id"]
        total = pricing.quote_order(3000, 2).total
        self.assertEqual(self.webhook(self.paid_event(oid, total, pi="pi_test_9")).status, 200)
        self.stripe.refund_amount = total
        ref = self.req("GET", f"/api/events/{ev['id']}/orders", headers=h).json()["orders"][0]["ref"]
        return h, ev, oid, ref, total

    def refund(self, h, ev, ref):
        return self.req("POST", f"/api/events/{ev['id']}/orders/{ref}/refund", headers=h)

    def test_the_whole_charge_is_refunded_with_the_application_fee_on_the_venue_account(self):
        h, ev, oid, ref, total = self.paid()
        r = self.refund(h, ev, ref)
        self.assertEqual(r.status, 200, r.text)
        (call_,) = self.stripe.posts("/v1/refunds")
        f = call_["form"]
        self.assertEqual((f["payment_intent"], f["refund_application_fee"], f["reason"]),
                         ("pi_test_9", "true", "requested_by_customer"))
        self.assertNotIn("amount", f, "no amount: Stripe refunds the whole charge")
        self.assertEqual(call_["headers"]["stripe-account"], "acct_test1")
        self.assertEqual(call_["headers"]["idempotency-key"], f"kv-refund-{oid}")
        self.assertEqual(self.engine.get_order(oid)["status"], "refunded")
        self.assertTrue(Path(self.outbox, f"refund-{oid}.eml").exists())
        self.assertEqual(self.refund(h, ev, ref).status, 200)
        self.assertEqual(len(self.stripe.posts("/v1/refunds")), 1, "a refunded order is not sent to Stripe again")

    def test_a_charge_already_refunded_in_stripe_counts_as_refunded(self):
        h, ev, oid, ref, total = self.paid()
        self.stripe.refund_error = "charge_already_refunded"
        self.assertEqual(self.refund(h, ev, ref).status, 200)
        self.assertEqual(self.engine.get_order(oid)["status"], "refunded")

    def test_a_stripe_failure_leaves_the_order_paid_and_says_why(self):
        h, ev, oid, ref, total = self.paid()
        self.stripe.refund_error = "insufficient_funds"
        r = self.refund(h, ev, ref)
        self.assertEqual((r.status, r.json()["error"]), (502, "refund_failed"))
        self.assertEqual(self.engine.get_order(oid)["status"], "paid")
        self.assertFalse(Path(self.outbox, f"refund-{oid}.eml").exists())
        self.stripe.refund_status = "failed"
        self.assertEqual(self.refund(h, ev, ref).status, 502, "a refund Stripe marks failed is not a refund")
        self.assertEqual(self.engine.get_order(oid)["status"], "paid")

    def test_a_second_payment_is_given_back_on_its_own_payment_intent(self):
        h, ev, oid, ref, total = self.paid()
        self.assertEqual(self.webhook(self.paid_event(oid, total, pi="pi_test_dup")).status, 200)
        (issue,) = self.req("GET", "/api/venues/me/dashboard", headers=h).json()["payment_issues"]["items"]
        r = self.req("POST", f"/api/venues/me/payment-issues/{issue['id']}/refund", headers=h, body={})
        self.assertEqual(r.status, 200, r.text)
        (call_,) = self.stripe.posts("/v1/refunds")
        self.assertEqual((call_["form"]["payment_intent"], call_["form"]["refund_application_fee"]), ("pi_test_dup", "true"))
        self.assertEqual(call_["headers"]["stripe-account"], "acct_test1")
        self.assertEqual(call_["headers"]["idempotency-key"], f"kv-refund-dup-{issue['id']}")
        o = self.engine.get_order(oid)
        self.assertEqual((o["status"], o["psp_ref"]), ("paid", "pi_test_9"), "the first payment and the tickets stand")

    def test_a_refund_the_bank_refuses_later_is_recorded(self):
        h, ev, oid, ref, total = self.paid()
        self.assertEqual(self.refund(h, ev, ref).status, 200)
        evt = {"id": f"evt_{uuid.uuid4().hex[:12]}", "type": "charge.refund.updated", "account": "acct_test1",
               "data": {"object": {"id": "re_test_1", "object": "refund", "status": "failed",
                                   "failure_reason": "expired_or_canceled_card", "payment_intent": "pi_test_9"}}}
        self.assertEqual(self.webhook(evt).status, 200)
        fails = self.req("GET", "/api/venues/me/refund-failures?lang=ro", headers=h).json()["failures"]
        self.assertEqual(len(fails), 1)
        self.assertIn("expirat", fails[0]["reason"])
        self.assertTrue(Path(self.outbox, f"refund-failed-{oid}.eml").exists())

    def test_cancelling_closes_the_open_stripe_payment_pages(self):
        h, ev, oid, ref, total = self.paid()
        waiting = self.checkout(ev, qty=1).json()["order_id"]      # an unpaid order with its own Stripe page
        r = self.req("POST", f"/api/events/{ev['id']}/cancel", headers=h, body={"confirm": True})
        self.assertEqual(r.status, 200, r.text)
        (expire,) = [c for c in self.stripe.calls if c["method"] == "POST" and c["path"].endswith("/expire")]
        sess = self.engine._conn().execute("SELECT session_id FROM stripe_checkouts WHERE order_id = ?", (waiting,)).fetchone()[0]
        self.assertEqual(expire["path"], f"/v1/checkout/sessions/{sess}/expire")
        self.assertEqual(expire["headers"]["stripe-account"], "acct_test1")
        self.assertEqual(self.engine.get_order(waiting)["status"], "expired")
        self.assertEqual(self.engine.get_order(oid)["status"], "refunded")

    def charge_refunded(self, pi, full=True):
        return {"id": f"evt_{uuid.uuid4().hex[:12]}", "type": "charge.refunded", "account": "acct_test1",
                "data": {"object": {"id": "ch_test_1", "object": "charge", "payment_intent": pi, "refunded": full,
                                    "refunds": {"data": [{"id": "re_dash_1"}]}}}}

    def test_a_refund_made_in_the_stripe_dashboard_is_applied(self):
        h, ev, oid, ref, total = self.paid()
        self.assertEqual(self.webhook(self.charge_refunded("pi_test_9", full=False)).status, 200)
        self.assertEqual(self.engine.get_order(oid)["status"], "paid", "a partial refund is left to the venue")
        self.assertEqual(self.webhook(self.charge_refunded("pi_test_unknown")).status, 200)
        self.assertEqual(self.webhook(self.charge_refunded("pi_test_9")).status, 200)
        self.assertEqual(self.engine.get_order(oid)["status"], "refunded")
        row = self.req("GET", f"/api/events/{ev['id']}/orders", headers=h).json()["orders"][0]
        self.assertEqual((row["status"], row["refund"]["status"]), ("refunded", "succeeded"))
        self.assertTrue(Path(self.outbox, f"refund-{oid}.eml").exists())
        self.assertEqual(self.webhook(self.charge_refunded("pi_test_9")).status, 200, "a repeated event is harmless")
        self.assertEqual(self.stripe.posts("/v1/refunds"), [])


class TestModeSafety(StripeCase):
    env_mode = "test"

    def test_the_fake_payment_route_is_off_with_stripe_keys(self):
        key, h = self.active_venue()
        ev = self.event(h)
        oid = self.checkout(ev).json()["order_id"]
        self.assertEqual(self.req("POST", f"/api/test-payments/{oid}/complete").status, 404)
        self.assertEqual(self.engine.get_order(oid)["status"], "pending")


class Settings(unittest.TestCase):
    def test_from_env(self):
        base = {"STRIPE_SECRET_KEY": "sk_test_1", "STRIPE_WEBHOOK_SECRET": WHSEC}
        fee = lambda oid: 0  # noqa: E731
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            path = os.path.join(d, "kv.db")
            Engine(path, MASTER).close()
            self.assertIsNone(stripe_connect.from_env({}, path, "https://x.test", fee))
            p = stripe_connect.from_env(base, path, "https://x.test", fee)
            self.assertFalse(p.live)
            with self.assertRaises(RuntimeError):
                stripe_connect.from_env({**base, "STRIPE_SECRET_KEY": "sk_live_1", "KRONVENUE_ENV": "test"}, path,
                                        "https://x.test", fee)
            with self.assertRaises(RuntimeError):
                stripe_connect.from_env({**base, "STRIPE_WEBHOOK_SECRET": ""}, path, "https://x.test", fee)
            with self.assertRaises(ValueError):
                stripe_connect.from_env({**base, "STRIPE_API_BASE": "https://evil.example"}, path, "https://x.test", fee)
            with self.assertRaises(ValueError):
                stripe_connect.from_env({**base, "STRIPE_SECRET_KEY": "pk_test_1"}, path, "https://x.test", fee)

    def test_signature_rules(self):
        body, now = b'{"id":"evt_1"}', 1_800_000_000
        good = stripe_connect.sign(WHSEC, body, now)
        self.assertTrue(stripe_connect.verify_signature(WHSEC, good, body, now))
        other = stripe_connect.sign("whsec_old", body, now).split(",")[1]
        self.assertTrue(stripe_connect.verify_signature(WHSEC, f"t={now},{other},{good.split(',')[1]},v0=abc", body, now))
        self.assertFalse(stripe_connect.verify_signature(WHSEC, good, body + b" ", now))
        self.assertFalse(stripe_connect.verify_signature(WHSEC, good, body, now + 301))
        self.assertFalse(stripe_connect.verify_signature(WHSEC, f"v1={good.split('v1=')[1]}", body, now))
        self.assertFalse(stripe_connect.verify_signature("", good, body, now))

    def test_form_encoding(self):
        self.assertEqual(stripe_connect.flatten({"a": {"b": 1, "c": True}, "l": [{"d": "x"}], "n": None}),
                         [("a[b]", "1"), ("a[c]", "true"), ("l[0][d]", "x")])


if __name__ == "__main__":
    unittest.main()
