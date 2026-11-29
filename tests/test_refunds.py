"""Online refunds and event cancellation (kronvenue/ext_refunds.py, Engine.refund_order / cancel_event) with the test
payment provider: a full refund of one order, cancelling an event (batches, free orders, holds), the buyer's email, the
venue-only list, the cancelled event page and the refunded ticket page. Stripe's side is in tests/test_stripe.py."""
import json
import os
import re
import sys
import unittest
from email import message_from_bytes
from email.policy import default as email_policy
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_support import ApiCase  # noqa: E402
from kronvenue import ext_refunds, payments, pricing  # noqa: E402


class RefundCase(ApiCase):
    def setUp(self):
        super().setUp()
        self.key = self.venue()
        self.h = {"X-Venue-Key": self.key}

    def paid_order(self, ev, qty=2, email="fan@example.ro"):
        r = self.checkout(ev, qty=qty, email=email)
        self.assertIn(r.status, (200, 201), r.text)
        o = r.json()
        if o["status"] != "paid":
            done = self.req("POST", f"/api/test-payments/{o['order_id']}/complete")
            self.assertEqual(done.status, 200, done.text)
        return o["order_id"]

    def orders(self, ev, key=None):
        r = self.req("GET", f"/api/events/{ev['id']}/orders", headers={"X-Venue-Key": key or self.key})
        self.assertEqual(r.status, 200, r.text)
        return r.json()

    def voids(self, oid):
        return [r[0] for r in self.engine._conn().execute("SELECT void FROM tickets WHERE order_id = ?", (oid,))]

    def mail(self, oid):
        p = Path(self.outbox, f"refund-{oid}.eml")
        return message_from_bytes(p.read_bytes(), policy=email_policy) if p.exists() else None


class OneOrder(RefundCase):
    def test_a_full_refund_gives_everything_back_voids_the_tickets_and_frees_the_places(self):
        ev = self.event(self.key, price=3000, capacity=10)
        oid = self.paid_order(ev, qty=2)
        self.assertEqual(self.engine.get_event(ev["id"])["sold"], 2)
        listing = self.orders(ev)
        (row,) = listing["orders"]
        q = pricing.quote_order(3000, 2)
        self.assertEqual((row["status"], row["total_bani"], row["buyer_fee_bani"], row["qty"]), ("paid", q.total, q.buyer_fee, 2))
        self.assertEqual((row["buyer"], row["email_hint"]), ("Ion Popescu", "fa***@example.ro"))
        self.assertNotIn(oid, json.dumps(listing), "the order id opens the tickets: never in the list")
        self.assertEqual(listing["to_refund"], 0, "nothing is owed while the event goes ahead")
        r = self.req("POST", f"/api/events/{ev['id']}/orders/{row['ref']}/refund", headers=self.h)
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual((r.json()["order"]["status"], r.json()["order"]["refund"]["status"]), ("refunded", "succeeded"))
        self.assertEqual(self.engine.get_order(oid)["status"], "refunded")
        self.assertEqual(self.voids(oid), [1, 1], "both tickets are void")
        self.assertEqual(self.engine.get_event(ev["id"])["sold"], 0, "the places go back on sale")
        again = self.req("POST", f"/api/events/{ev['id']}/orders/{row['ref']}/refund", headers=self.h)
        self.assertEqual(again.status, 200, "a second click changes nothing")
        msg = self.mail(oid)
        self.assertIsNotNone(msg)
        self.assertEqual(msg["To"], "fan@example.ro")
        body = msg.get_content()
        self.assertIn(pricing.quote_order(3000, 2).total and "taxa de procesare", body)
        self.assertNotIn("anulat", msg["Subject"])
        dash = self.req("GET", "/api/venues/me/dashboard", headers=self.h).json()
        (er,) = [x for x in dash["events"] if x["event"]["id"] == ev["id"]]
        self.assertEqual((er["sold"], er["gross_bani"], er["commission_bani"]), (0, 0, 0), "a refunded order earns nothing")

    def test_the_ticket_page_of_a_refunded_order_says_so(self):
        ev = self.event(self.key, price=2000)
        oid = self.paid_order(ev, qty=1)
        ref = self.orders(ev)["orders"][0]["ref"]
        self.req("POST", f"/api/events/{ev['id']}/orders/{ref}/refund", headers=self.h)
        page = self.req("GET", f"/t/{oid}?lang=ro").text
        self.assertIn("Comanda a fost rambursată", page)
        self.assertNotIn('class="qr"', page)

    def test_only_the_owner_sees_and_refunds_and_unknown_refs_are_404(self):
        ev = self.event(self.key)
        self.paid_order(ev)
        ref = self.orders(ev)["orders"][0]["ref"]
        other = self.venue()
        ho = {"X-Venue-Key": other}
        self.assertEqual(self.req("GET", f"/api/events/{ev['id']}/orders").status, 401)
        self.assertEqual(self.req("GET", f"/api/events/{ev['id']}/orders", headers=ho).status, 404)
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/orders/{ref}/refund", headers=ho).status, 404)
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/orders/{'0' * 20}/refund", headers=self.h).status, 404)
        self.assertEqual(self.engine.get_order(self.engine.online_orders(self.engine.get_event(ev["id"])["venue_id"],
                                                                        ev["id"])[0]["order_id"])["status"], "paid")

    def test_a_provider_refusal_changes_nothing_and_is_shown(self):
        ev = self.event(self.key)
        oid = self.paid_order(ev)
        ref = self.orders(ev)["orders"][0]["ref"]
        with mock.patch.object(payments.FakeProvider, "refund", side_effect=payments.PaymentError("refund_failed", "card closed")):
            r = self.req("POST", f"/api/events/{ev['id']}/orders/{ref}/refund?lang=ro", headers=self.h)
        self.assertEqual((r.status, r.json()["error"]), (502, "refund_failed"))
        self.assertIn("card closed", r.json()["message"])
        self.assertEqual(self.engine.get_order(oid)["status"], "paid")
        self.assertIsNone(self.mail(oid))
        row = self.orders(ev)["orders"][0]
        self.assertEqual((row["status"], row["refund"]["status"], row["refund"]["message"]), ("paid", "failed", "card closed"))
        ok = self.req("POST", f"/api/events/{ev['id']}/orders/{ref}/refund", headers=self.h)
        self.assertEqual(ok.status, 200, "a later try goes through")

    def test_a_refund_due_order_is_refunded_without_touching_the_places(self):
        ev = self.event(self.key, capacity=2)
        r = self.checkout(ev, qty=2)
        late = r.json()["order_id"]
        self.engine.cancel_order(late)                       # the hold ran out...
        sold = self.paid_order(ev, qty=2)                    # ...someone else bought the places...
        self.req("POST", f"/api/test-payments/{late}/complete")   # ...and the first payment still arrived
        self.assertEqual(self.engine.get_order(late)["status"], "refund_due")
        rows = {o["status"]: o for o in self.orders(ev)["orders"]}
        self.assertEqual(self.orders(ev)["to_refund"], 1)
        r = self.req("POST", f"/api/events/{ev['id']}/orders/{rows['refund_due']['ref']}/refund", headers=self.h)
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual(self.engine.get_order(late)["status"], "refunded")
        self.assertEqual(self.engine.get_order(sold)["status"], "paid")
        self.assertEqual(self.engine.get_event(ev["id"])["sold"], 2)


class CancelEvent(RefundCase):
    def test_cancelling_stops_sales_refunds_everyone_and_tells_them(self):
        ev = self.event(self.key, price=2500, capacity=40)
        paid = [self.paid_order(ev, qty=1, email=f"b{i}@example.ro") for i in range(3)]
        pending = self.checkout(ev, qty=2, email="late@example.ro").json()["order_id"]
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/cancel", headers=self.h, body={}).status, 400)
        self.assertEqual(self.engine.get_event(ev["id"])["status"], "published", "nothing happens without the confirmation")
        r = self.req("POST", f"/api/events/{ev['id']}/cancel", headers=self.h, body={"confirm": True})
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual(r.json(), {"event_status": "cancelled", "refunded": 3, "failed": [], "remaining": 0})
        self.assertEqual(self.engine.get_event(ev["id"])["status"], "cancelled")
        self.assertEqual(self.engine.get_order(pending)["status"], "expired", "unpaid holds are released")
        for oid in paid:
            self.assertEqual(self.engine.get_order(oid)["status"], "refunded")
            self.assertIn("anulat", self.mail(oid)["Subject"])
        self.assertEqual(self.req("POST", "/api/checkout", body={"event_id": ev["id"], "email": "x@example.ro", "qty": 1,
                                                                 "idempotency_key": "after-cancel-1", "name": "A",
                                                                 "phone": "0722 123 456"}).status // 100, 4)
        page = self.req("GET", f"/e/{ev['id']}?lang=ro")
        self.assertEqual(page.status, 410)
        self.assertIn("Eveniment anulat", page.text)
        self.assertNotIn(ev["id"], self.req("GET", "/api/public/events").text)
        again = self.req("POST", f"/api/events/{ev['id']}/cancel", headers=self.h, body={"confirm": True})
        self.assertEqual(again.json()["remaining"], 0, "repeating is harmless")
        self.assertEqual(self.orders(ev)["event_status"], "cancelled")

    def test_free_orders_are_voided_and_told_without_any_refund_call(self):
        ev = self.event(self.key, price=0)
        oid = self.paid_order(ev, qty=2, email="free@example.ro")
        with mock.patch.object(payments.FakeProvider, "refund") as refund:
            r = self.req("POST", f"/api/events/{ev['id']}/cancel", headers=self.h, body={"confirm": True})
        refund.assert_not_called()
        self.assertEqual(r.json()["refunded"], 1)
        self.assertEqual(self.voids(oid), [1, 1])
        self.assertIn("gratuite", self.mail(oid).get_content())

    def test_refunds_go_in_batches_and_failures_are_left_for_a_retry(self):
        ev = self.event(self.key, price=1500, capacity=60)
        orders = [self.paid_order(ev, qty=1, email=f"c{i}@example.ro") for i in range(5)]
        stuck_id, tries = orders[1], {"stuck": 0}
        real = payments.FakeProvider.refund

        def flaky(provider, order):
            if order["order_id"] == stuck_id:
                tries["stuck"] += 1
                raise payments.PaymentError("refund_failed", "try later")
            return real(provider, order)

        results = []
        with mock.patch.object(ext_refunds, "BATCH", 2), mock.patch.object(payments.FakeProvider, "refund", flaky):
            for _ in range(6):                     # the dashboard goes on while a call makes progress
                r = self.req("POST", f"/api/events/{ev['id']}/cancel", headers=self.h, body={"confirm": True}).json()
                results.append(r)
                if not (r["remaining"] and r["refunded"]):
                    break
        self.assertTrue(all(r["refunded"] + len(r["failed"]) <= 2 for r in results), "at most one batch per call")
        self.assertEqual(sum(r["refunded"] for r in results), 4)
        self.assertEqual(results[-1]["remaining"], 1)
        self.assertLessEqual(tries["stuck"], 3, "an order that failed waits behind the ones never tried")
        listing = self.orders(ev)
        self.assertEqual(listing["to_refund"], 1)
        (stuck,) = [o for o in listing["orders"] if o["status"] == "paid"]
        self.assertEqual((stuck["refund"]["status"], stuck["refund"]["message"]), ("failed", "try later"))
        last = self.req("POST", f"/api/events/{ev['id']}/cancel", headers=self.h, body={"confirm": True}).json()
        self.assertEqual((last["refunded"], last["remaining"]), (1, 0))
        self.assertTrue(all(self.engine.get_order(o)["status"] == "refunded" for o in orders))

    def test_a_draft_cannot_be_cancelled_and_other_venues_get_404(self):
        draft = self.event(self.key, publish=False)
        r = self.req("POST", f"/api/events/{draft['id']}/cancel", headers=self.h, body={"confirm": True})
        self.assertEqual(r.status, 409)
        ev = self.event(self.key)
        other = {"X-Venue-Key": self.venue()}
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/cancel", headers=other, body={"confirm": True}).status, 404)
        self.assertEqual(self.engine.get_event(ev["id"])["status"], "published")

    def test_a_payment_that_lands_after_the_cancellation_becomes_refund_due(self):
        ev = self.event(self.key)
        late = self.checkout(ev, qty=1).json()["order_id"]
        self.req("POST", f"/api/events/{ev['id']}/cancel", headers=self.h, body={"confirm": True})
        self.req("POST", f"/api/test-payments/{late}/complete")
        self.assertEqual(self.engine.get_order(late)["status"], "refund_due")
        self.assertEqual(self.orders(ev)["to_refund"], 1)
        r = self.req("POST", f"/api/events/{ev['id']}/cancel", headers=self.h, body={"confirm": True}).json()
        self.assertEqual((r["refunded"], r["remaining"]), (1, 0))
        self.assertEqual(self.engine.get_order(late)["status"], "refunded")


class LateFailure(RefundCase):
    """The bank refuses a refund that the provider had accepted."""

    def refunded(self):
        ev = self.event(self.key, price=2000)
        oid = self.paid_order(ev, qty=1, email="lost@example.ro")
        ref = self.orders(ev)["orders"][0]["ref"]
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/orders/{ref}/refund", headers=self.h).status, 200)
        return ev, oid, ref

    def test_a_refused_refund_is_shown_until_settled_and_the_buyer_is_told(self):
        ev, oid, ref = self.refunded()
        fail = {"refund_failed": {"refund_ref": f"fake-refund-{oid}", "reason": "lost_or_stolen_card"}}
        self.app.refunds.on_webhook(fail)
        self.app.refunds.on_webhook(fail)                       # a repeated event changes nothing
        row = self.orders(ev)["orders"][0]
        self.assertEqual((row["status"], row["refund"]["status"]), ("refunded", "failed"))
        mails = list(Path(self.outbox).glob("refund-failed-*.eml"))
        self.assertEqual(len(mails), 1)
        self.assertIn("pierdut sau furat", message_from_bytes(mails[0].read_bytes(), policy=email_policy).get_content())
        lst = self.req("GET", "/api/venues/me/refund-failures?lang=ro", headers=self.h).json()["failures"]
        self.assertEqual([(f["ref"], f["email_hint"], f["amount_bani"]) for f in lst], [(ref, "lo***@example.ro", 2000 + 160)])
        self.assertIn("pierdut sau furat", lst[0]["reason"])
        self.assertNotIn(oid, json.dumps(lst))
        other = self.venue()
        self.assertEqual(self.req("GET", "/api/venues/me/refund-failures", headers={"X-Venue-Key": other}).json(),
                         {"failures": []})
        self.assertEqual(self.req("POST", f"/api/venues/me/refund-failures/{ref}/resolve",
                                  headers={"X-Venue-Key": other}, body={}).status, 404)
        r = self.req("POST", f"/api/venues/me/refund-failures/{ref}/resolve", headers=self.h, body={"note": "transfer bancar"})
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual(self.req("GET", "/api/venues/me/refund-failures", headers=self.h).json(), {"failures": []})
        self.assertEqual(self.req("POST", f"/api/venues/me/refund-failures/{ref}/resolve", headers=self.h, body={}).status, 404)

    def test_an_unknown_refund_reference_is_ignored(self):
        self.refunded()
        self.app.refunds.on_webhook({"refund_failed": {"refund_ref": "re_unknown", "reason": "unknown"}})
        self.assertEqual(self.req("GET", "/api/venues/me/refund-failures", headers=self.h).json(), {"failures": []})


class Dashboard(RefundCase):
    def test_the_dashboard_loads_the_refunds_panel(self):
        page = self.req("GET", "/dashboard?lang=ro").text
        self.assertIn("/static/refundsdash.js", page)
        self.assertIn('id="refund-fails"', page)
        js = self.req("GET", "/static/refundsdash.js")
        self.assertEqual(js.status, 200)
        for needle in ("/cancel", "/refund", "KV.refundsDash", "confirm: true"):
            self.assertIn(needle, js.text)
        self.assertIsNone(re.search(r"\bconfirm\([^)]", js.text), "confirmations stay inside the page")

    def test_email_hint(self):
        self.assertEqual(ext_refunds.email_hint("maria.pop@example.ro"), "ma***@example.ro")
        self.assertEqual(ext_refunds.email_hint("a@x.ro"), "a***@x.ro")
        self.assertEqual(ext_refunds.email_hint(None), "***")


if __name__ == "__main__":
    unittest.main()
