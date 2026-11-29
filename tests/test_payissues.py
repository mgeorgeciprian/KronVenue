"""Closing a second payment from the Dashboard (kronvenue/ext_payissues.py): give it back through the provider, or mark it
settled; the first payment and the tickets never change. The Stripe call is tested in tests/test_stripe.py."""
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_support import ApiCase  # noqa: E402
from kronvenue import payments  # noqa: E402


class IssueCase(ApiCase):
    limits = {"venue_create": (1000, 3600), "checkout": (1000, 600), "auth_fail": (1000, 600)}

    def webhook(self, body):
        raw = json.dumps(body).encode()
        return self.req("POST", "/api/webhooks/payments", raw=raw, headers={"X-Fake-Signature": self.provider.sign(raw)})

    def setUp(self):
        super().setUp()
        self.key = self.venue()
        self.h = {"X-Venue-Key": self.key}
        self.ev = self.event(self.key, title="Rock")
        o = self.checkout(self.ev, 1, email="twice@example.ro").json()
        self.oid, self.total = o["order_id"], o["total_bani"]
        first = {"psp_event_id": "evt-1", "order_id": self.oid, "psp_ref": "ref-1", "paid": True, "amount_bani": self.total}
        self.assertEqual(self.webhook(first).status, 200)
        self.assertEqual(self.webhook({**first, "psp_event_id": "evt-2", "psp_ref": "ref-2"}).status, 200)
        (self.issue,) = self.dashboard()["payment_issues"]["items"]

    def dashboard(self):
        return self.req("GET", "/api/venues/me/dashboard", headers=self.h).json()

    def post(self, action, body=None, key=None):
        return self.req("POST", f"/api/venues/me/payment-issues/{self.issue['id']}/{action}?lang=ro",
                        headers={"X-Venue-Key": key or self.key}, body=body if body is not None else {})


class Refund(IssueCase):
    def test_the_second_payment_goes_back_and_the_order_stays(self):
        with mock.patch.object(payments.FakeProvider, "refund_payment", autospec=True,
                               side_effect=payments.FakeProvider.refund_payment) as call:
            r = self.post("refund")
        self.assertEqual(r.status, 200, r.text)
        (args, _kw) = call.call_args
        self.assertEqual((args[1]["order_id"], args[2], args[3]), (self.oid, "ref-2", f"dup-{self.issue['id']}"))
        self.assertEqual(r.json()["issue"]["status"], "resolved")
        order = self.engine.get_order(self.oid)
        self.assertEqual((order["status"], order["psp_ref"], len(order["tickets"])), ("paid", "ref-1", 1))
        self.assertEqual(self.dashboard()["payment_issues"]["open"], 0)
        mail = Path(self.outbox, f"dup-refund-{self.issue['id']}.eml")
        self.assertTrue(mail.exists())
        text = mail.read_text(encoding="utf-8", errors="replace")
        self.assertIn("twice@example.ro", text)
        again = self.post("refund")
        self.assertEqual((again.status, again.json()["issue"]["status"]), (200, "resolved"), "repeating is harmless")
        row = self.engine._conn().execute("SELECT resolution, refund_ref FROM payment_issue_actions").fetchone()
        self.assertEqual((row[0], row[1]), ("refunded", f"fake-refund-dup-{self.issue['id']}"))

    def test_a_provider_refusal_keeps_the_issue_open(self):
        with mock.patch.object(payments.FakeProvider, "refund_payment",
                               side_effect=payments.PaymentError("refund_failed", "card closed")):
            r = self.post("refund")
        self.assertEqual((r.status, r.json()["error"]), (502, "refund_failed"))
        self.assertIn("card closed", r.json()["message"])
        self.assertEqual(self.dashboard()["payment_issues"]["open"], 1)
        self.assertFalse(Path(self.outbox, f"dup-refund-{self.issue['id']}.eml").exists())


class Resolve(IssueCase):
    def test_marking_settled_closes_it_without_money_or_mail(self):
        with mock.patch.object(payments.FakeProvider, "refund_payment") as call:
            r = self.post("resolve", {"note": "returnat din Stripe"})
        call.assert_not_called()
        self.assertEqual((r.status, r.json()["issue"]["status"]), (200, "resolved"))
        self.assertEqual(self.dashboard()["payment_issues"]["open"], 0)
        self.assertFalse(Path(self.outbox, f"dup-refund-{self.issue['id']}.eml").exists())
        row = self.engine._conn().execute("SELECT resolution, note FROM payment_issue_actions").fetchone()
        self.assertEqual((row[0], row[1]), ("settled", "returnat din Stripe"))
        self.assertEqual(self.post("refund").json()["issue"]["status"], "resolved", "a closed issue is not refunded later")

    def test_notes_and_access(self):
        self.assertEqual(self.post("resolve", {"note": "x" * 201}).status, 400)
        self.assertEqual(self.req("POST", f"/api/venues/me/payment-issues/{self.issue['id']}/resolve", body={}).status, 401)
        self.assertEqual(self.post("resolve", key=self.venue()).status, 404, "another venue's issue is unknown")
        r = self.req("POST", "/api/venues/me/payment-issues/00000000-0000-4000-8000-000000000000/resolve",
                     headers=self.h, body={})
        self.assertEqual(r.status, 404)
        self.assertEqual(self.dashboard()["payment_issues"]["open"], 1)

    def test_the_dashboard_has_the_buttons(self):
        js = self.req("GET", "/static/dashboard.js").text
        for needle in ("/api/venues/me/payment-issues/", "'/refund'", "'/resolve'", "payiss.ask_refund"):
            self.assertIn(needle, js)


if __name__ == "__main__":
    unittest.main()
