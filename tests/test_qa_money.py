"""QA: money, inventory and checkout-state bugs. Each test failed before the matching fix."""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_support import BUYER, ApiCase, EngineCase, EngineError, SECRET, api, call  # noqa: E402
from kronvenue import pricing  # noqa: E402


class StaleHolds(EngineCase):
    """Production (`kronvenue.api:application`) never runs expire_holds: abandoned checkouts locked stock forever."""

    def test_reserve_releases_expired_holds_of_the_same_event(self):
        ev = self.event(self.venue(), 3)
        self.eng.reserve(ev["id"], "a@example.ro", 3, "hold-key-1")
        self.assertEqual(self.code(lambda: self.eng.reserve(ev["id"], "b@example.ro", 1, "hold-key-2")), "sold_out")
        self.clock.t += 601  # hold over, nobody called expire_holds
        order = self.eng.reserve(ev["id"], "b@example.ro", 1, "hold-key-3")
        self.assertEqual(order["status"], "pending")
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 1)

    def test_expired_hold_is_not_resurrected_as_sold(self):
        ev = self.event(self.venue(), 3)
        first = self.eng.reserve(ev["id"], "a@example.ro", 3, "hold-key-1")
        self.clock.t += 601
        self.eng.reserve(ev["id"], "b@example.ro", 3, "hold-key-2")
        self.assertEqual(self.eng.get_order(first["id"])["status"], "expired")
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 3)  # not 6: oversell would trip the CHECK


class StaleHoldsApi(ApiCase):
    def test_web_layer_sweeps_without_a_background_job(self):
        key = self.venue()
        ev = self.event(key, capacity=2)
        self.assertEqual(self.checkout(ev, 2).status, 200)
        self.assertIn("Epuizat", self.req("GET", f"/e/{ev['id']}").text)  # held: shown as sold out
        self.clock.t += 700
        page = self.req("GET", f"/e/{ev['id']}")
        self.assertNotIn("Epuizat", page.text)
        self.assertEqual(self.req("GET", f"/api/public/events/{ev['id']}").json()["remaining"], 2)
        self.assertEqual(self.checkout(ev, 2).status, 200)


class IdempotencyHijack(EngineCase):
    def test_same_key_other_buyer_cannot_read_the_order(self):
        ev = self.event(self.venue(), 20)
        mine = self.eng.reserve(ev["id"], "victim@example.ro", 1, "predictable-key-1")
        self.assertEqual(self.code(lambda: self.eng.reserve(ev["id"], "attacker@example.ro", 1, "predictable-key-1")),
                         "bad_input")
        self.assertEqual(self.code(lambda: self.eng.reserve(ev["id"], "victim@example.ro", 3, "predictable-key-1")),
                         "bad_input")
        again = self.eng.reserve(ev["id"], "Victim@Example.ro", 1, "predictable-key-1")  # real retry still works
        self.assertEqual(again["id"], mine["id"])
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 1)


class IdempotencyHijackApi(ApiCase):
    def test_attacker_gets_no_order_id_back(self):
        ev = self.event(self.venue())
        victim = self.checkout(ev, 1, "victim@example.ro", idem="shop-order-0001").json()
        r = self.checkout(ev, 1, "attacker@example.ro", idem="shop-order-0001")
        self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"))
        self.assertNotIn(victim["order_id"], r.text)


class FreeTicketHoarding(EngineCase):
    def test_one_email_cannot_take_all_free_tickets(self):
        ev = self.event(self.venue(), 50, price=0)
        self.assertEqual(self.eng.reserve(ev["id"], "hog@example.ro", 10, "free-hog-0")["status"], "paid")
        self.assertEqual(self.code(lambda: self.eng.reserve(ev["id"], "hog@example.ro", 1, "free-hog-1")), "bad_input")
        self.assertEqual(self.code(lambda: self.eng.reserve(ev["id"], "HOG@example.ro", 1, "free-hog-2")), "bad_input")
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 10)
        self.assertEqual(self.eng.reserve(ev["id"], "other@example.ro", 10, "free-other-0")["status"], "paid")

    def test_small_free_orders_add_up_to_the_cap_too(self):
        ev = self.event(self.venue(), 50, price=0)
        for i in range(10):
            self.eng.reserve(ev["id"], "hog@example.ro", 1, f"free-small-{i}")
        self.assertEqual(self.code(lambda: self.eng.reserve(ev["id"], "hog@example.ro", 1, "free-small-x")), "bad_input")

    def test_replaying_a_free_order_is_not_counted_twice(self):
        ev = self.event(self.venue(), 50, price=0)
        o1 = self.eng.reserve(ev["id"], "a@example.ro", 10, "free-replay-1")
        o2 = self.eng.reserve(ev["id"], "a@example.ro", 10, "free-replay-1")
        self.assertEqual(o1["id"], o2["id"])


class WebhookAmount(ApiCase):
    def _hook(self, oid, **extra):
        body = json.dumps({"psp_event_id": f"evt-{extra.get('amount_bani')}", "order_id": oid, "psp_ref": f"ref-{extra.get('amount_bani')}",
                           "paid": True, **extra}).encode()
        return self.req("POST", "/api/webhooks/payments", raw=body, headers={"X-Fake-Signature": self.provider.sign(body)})

    def test_underpayment_does_not_issue_tickets(self):
        ev = self.event(self.venue())
        order = self.checkout(ev, 2).json()
        total = pricing.quote_order(3000, 2).total
        self.assertEqual(order["total_bani"], total)
        r = self._hook(order["order_id"], amount_bani=1)
        self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"))
        self.assertEqual(self.engine.get_order(order["order_id"])["status"], "pending")
        self.assertEqual(self._hook(order["order_id"], amount_bani=total).status, 200)
        self.assertEqual(self.engine.get_order(order["order_id"])["status"], "paid")

    def test_non_integer_amount_is_rejected(self):
        ev = self.event(self.venue())
        order = self.checkout(ev, 1).json()
        for bad in ("3000", 30.5, True, [], -5):
            r = self._hook(order["order_id"], amount_bani=bad)
            self.assertEqual(r.status, 400, bad)
        self.assertEqual(self.engine.get_order(order["order_id"])["status"], "pending")


class NoProviderNoHold(ApiCase):
    def test_paid_checkout_without_payment_provider_does_not_hold_stock(self):
        key = self.venue()
        ev = self.event(key, capacity=5)
        live = api.create_app(self.engine, env={"KRONVENUE_ENV": "production"}, outbox_dir=self.outbox)
        r = call(live, "POST", "/api/checkout", body={"event_id": ev["id"], "email": "b@example.ro", "qty": 4,
                                                       "idempotency_key": "no-provider-1", **BUYER})
        self.assertEqual(r.status, 503)
        self.assertEqual(self.engine.get_event(ev["id"])["sold"], 0)


class FreeTrialFarming(EngineCase):
    """The tax id is the 'one free trial per company' key: formatting tricks must not make a second company."""

    def test_same_company_written_differently_is_rejected(self):
        a = self.eng.create_venue("a@example.ro")["venue_id"]
        self.eng.save_profile(a, "A", "x", "Cluj", 100, "RO12345678")
        for i, alias in enumerate(("12345678", "ro 12345678", "RO-1234-5678", "ro12345678", " RO12345678 ")):
            b = self.eng.create_venue(f"b{i}@example.ro")["venue_id"]
            self.assertEqual(self.code(lambda: self.eng.save_profile(b, "B", "x", "Cluj", 100, alias)), "bad_input", alias)
        c = self.eng.create_venue("c@example.ro")["venue_id"]
        self.assertEqual(self.eng.save_profile(c, "C", "x", "Cluj", 100, "RO 87654321")["company_tax_id"], "RO87654321")

    def test_resaving_my_own_profile_is_fine(self):
        a = self.eng.create_venue("a@example.ro")["venue_id"]
        self.eng.save_profile(a, "A", "x", "Cluj", 100, "RO12345678")
        self.assertEqual(self.eng.save_profile(a, "A2", "x", "Cluj", 100, "12345678")["name"], "A2")

    def test_punctuation_only_is_not_a_tax_id(self):
        a = self.eng.create_venue("a@example.ro")["venue_id"]
        self.assertEqual(self.code(lambda: self.eng.save_profile(a, "A", "x", "Cluj", 100, "---")), "bad_input")


class DateOverflow(EngineCase):
    def test_extreme_dates_are_bad_input_not_a_crash(self):
        vid = self.venue()
        for bad in ("9999-12-31T23:59:59-05:00", "0001-01-01T00:00:00+05:00"):
            self.assertEqual(self.code(lambda: self.eng.create_event(vid, "x", bad, 10, 100)), "bad_input")


if __name__ == "__main__":
    unittest.main()
