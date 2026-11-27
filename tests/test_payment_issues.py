"""A second payment on an order that is already paid (engine.confirm_paid -> payment_exceptions).

A replay of an event already seen changes nothing and records nothing. A new event with the order's own psp_ref is the same
payment (nothing). A new event with another psp_ref is a second payment: the order and its tickets do not change, and the
payment is recorded ONCE (whatever events repeat it) as an open 'duplicate_payment', shown on the venue's dashboard and in
the admin API (GET /api/admin/v1/payment-issues, scope usage:read)."""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import qa_support  # noqa: E402
from kronvenue import admin_auth, i18n, pages  # noqa: E402

STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "kronvenue", "web", "static")


class Engine(qa_support.EngineCase):
    def paid(self):
        ev = self.event(self.venue())
        o = self.eng.reserve(ev["id"], "buyer@example.ro", 2, "k-dup-0001")
        self.eng.confirm_paid("evt-1", o["id"], "ref-1", amount_bani=o["total_bani"])
        return o

    def rows(self):
        return [dict(r) for r in self.eng._conn().execute("SELECT * FROM payment_exceptions ORDER BY created_at")]

    def test_replay_of_the_same_event_is_still_ignored(self):
        o = self.paid()
        before = self.eng.get_order(o["id"])
        for _ in range(3):
            self.eng.confirm_paid("evt-1", o["id"], "ref-1", amount_bani=o["total_bani"])
        self.assertEqual(self.rows(), [])
        after = self.eng.get_order(o["id"])
        self.assertEqual([t["id"] for t in after["tickets"]], [t["id"] for t in before["tickets"]])

    def test_a_new_event_for_the_same_payment_records_nothing(self):
        o = self.paid()
        self.eng.confirm_paid("evt-1b", o["id"], "ref-1", amount_bani=o["total_bani"])   # e.g. 'charge.succeeded' after 'payment.succeeded'
        self.assertEqual(self.rows(), [])

    def test_a_genuinely_different_payment_is_recorded_once(self):
        o = self.paid()
        self.clock.t += 60
        self.eng.confirm_paid("evt-2", o["id"], "ref-2", amount_bani=o["total_bani"])
        self.eng.confirm_paid("evt-2", o["id"], "ref-2", amount_bani=o["total_bani"])     # replay of that event
        self.eng.confirm_paid("evt-2b", o["id"], "ref-2", amount_bani=o["total_bani"])    # another event, same payment
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual((r["order_id"], r["psp_event_id"], r["psp_ref"], r["amount_bani"], r["kind"], r["status"]),
                         (o["id"], "evt-2", "ref-2", o["total_bani"], "duplicate_payment", "open"))
        order = self.eng.get_order(o["id"])
        self.assertEqual((order["status"], len(order["tickets"])), ("paid", 2))   # the order is not touched
        self.assertEqual(self.eng._conn().execute("SELECT psp_ref FROM orders WHERE id = ?", (o["id"],)).fetchone()[0],
                         "ref-1")
        # a third payment is a second row
        self.eng.confirm_paid("evt-3", o["id"], "ref-3", amount_bani=None)
        self.assertEqual([(r["psp_ref"], r["amount_bani"]) for r in self.rows()], [("ref-2", o["total_bani"]), ("ref-3", None)])

    def test_any_amount_counts_on_a_paid_order_but_not_on_a_pending_one(self):
        o = self.paid()
        self.eng.confirm_paid("evt-x", o["id"], "ref-x", amount_bani=1)       # money arrived: it must be refunded
        self.assertEqual([r["amount_bani"] for r in self.rows()], [1])
        ev = self.event(self.venue())
        p = self.eng.reserve(ev["id"], "other@example.ro", 1, "k-dup-0002")
        self.assertEqual(self.code(lambda: self.eng.confirm_paid("evt-y", p["id"], "ref-y", amount_bani=1)), "bad_input")
        self.assertEqual(self.eng.get_order(p["id"])["status"], "pending")
        self.assertEqual(len(self.rows()), 1)

    def test_a_refund_due_order_paid_again_is_recorded(self):
        ev = self.event(self.venue(), capacity=1)
        a = self.eng.reserve(ev["id"], "a@example.ro", 1, "k-dup-0003")
        self.clock.t += 60 * 60
        self.eng.expire_holds()
        self.eng.reserve(ev["id"], "b@example.ro", 1, "k-dup-0004")          # the only place is gone
        self.eng.confirm_paid("late-1", a["id"], "late-ref-1", amount_bani=a["total_bani"])
        self.assertEqual(self.eng.get_order(a["id"])["status"], "refund_due")
        self.assertEqual(self.rows(), [])
        self.eng.confirm_paid("late-2", a["id"], "late-ref-2", amount_bani=a["total_bani"])
        self.assertEqual([r["psp_ref"] for r in self.rows()], ["late-ref-2"])

    def test_the_list_per_venue_and_for_everyone(self):
        o = self.paid()
        self.eng.confirm_paid("evt-2", o["id"], "ref-2", amount_bani=o["total_bani"])
        vid = self.eng._conn().execute("SELECT e.venue_id FROM orders o JOIN events e ON e.id = o.event_id WHERE o.id = ?",
                                       (o["id"],)).fetchone()[0]
        mine = self.eng.payment_issues(vid)
        self.assertEqual((mine["open"], mine["total"]), (1, 1))
        it = mine["items"][0]
        self.assertEqual((it["order_id"], it["psp_ref"], it["first_psp_ref"], it["event_title"]),
                         (o["id"], "ref-2", "ref-1", "Concert"))
        self.assertNotIn("buyer_email", json.dumps(mine))
        self.assertEqual(self.eng.payment_issues(self.venue())["open"], 0)       # another venue sees nothing
        self.assertEqual(self.eng.payment_issues(None)["open"], 1)
        self.eng._conn().execute("UPDATE payment_exceptions SET status = 'resolved'")
        self.assertEqual(self.eng.payment_issues(vid)["open"], 0)
        self.assertEqual(self.eng.payment_issues(vid, status="resolved")["total"], 1)
        self.assertEqual(self.eng.payment_issues(vid, status=None)["total"], 1)


class Http(qa_support.ApiCase):
    limits = {"venue_create": (1000, 3600), "checkout": (1000, 600), "auth_fail": (1000, 600)}

    def webhook(self, body):
        raw = json.dumps(body).encode()
        return self.req("POST", "/api/webhooks/payments", raw=raw, headers={"X-Fake-Signature": self.provider.sign(raw)})

    def setUp(self):
        super().setUp()
        self.key = self.venue()
        self.ev = self.event(self.key)
        o = self.checkout(self.ev, 1).json()
        self.oid, self.total = o["order_id"], o["total_bani"]
        base = {"psp_event_id": "evt-1", "order_id": self.oid, "psp_ref": "ref-1", "paid": True, "amount_bani": self.total}
        self.assertEqual(self.webhook(base).status, 200)

    def dashboard(self):
        r = self.req("GET", "/api/venues/me/dashboard", headers={"X-Venue-Key": self.key})
        self.assertEqual(r.status, 200, r.text)
        return r.json()

    def test_webhook_replay_vs_second_payment_on_the_dashboard(self):
        again = {"psp_event_id": "evt-1", "order_id": self.oid, "psp_ref": "ref-1", "paid": True, "amount_bani": self.total}
        self.assertEqual(self.webhook(again).json(), {"ok": True})
        self.assertEqual(self.dashboard()["payment_issues"], {"open": 0, "items": []})
        second = {**again, "psp_event_id": "evt-2", "psp_ref": "ref-2"}
        for _ in range(2):
            r = self.webhook(second)
            self.assertEqual((r.status, r.json()), (200, {"ok": True}))
        p = self.dashboard()["payment_issues"]
        self.assertEqual(p["open"], 1)
        self.assertEqual(set(p["items"][0]), {"id", "created_at", "order_id", "event_id", "event_title", "psp_ref",
                                              "amount_bani", "order_total_bani"})
        self.assertEqual((p["items"][0]["order_id"], p["items"][0]["psp_ref"], p["items"][0]["amount_bani"]),
                         (self.oid, "ref-2", self.total))
        o = self.req("GET", f"/api/orders/{self.oid}").json()
        self.assertEqual((o["status"], len(o["tickets"])), ("paid", 1))

    def test_dashboard_answer_matches_the_published_schema(self):
        from test_apidocs import Schema, response_schema
        self.webhook({"psp_event_id": "evt-2", "order_id": self.oid, "psp_ref": "ref-2", "paid": True})   # no amount
        spec = self.req("GET", "/api/openapi.json").json()
        d = self.dashboard()
        self.assertIsNone(d["payment_issues"]["items"][0]["amount_bani"])
        self.assertEqual(Schema(spec).errors(response_schema(spec, "getDashboard", 200), d, strict=True), [])

    def test_the_dashboard_page_and_script_show_the_count_and_the_list(self):
        for lang in ("ro", "en"):
            page = self.req("GET", f"/dashboard?lang={lang}").text
            self.assertIn('id="pay-issues"', page)
            self.assertIn(pages.L(lang, "dash.pay_issues_p"), page)
            self.assertRegex(page, r'<section class="card pay-issues" id="pay-issues"[^>]* hidden>')
        for k in ("dash.pay_issues_h", "dash.pay_issues_p", "dash.pay_issue_line", "dash.pay_issue_noamount"):
            self.assertNotEqual(i18n.RO[k], i18n.EN[k], k)
        with open(os.path.join(STATIC, "dashboard.js"), encoding="utf-8") as f:
            js = f.read()
        for needle in ("payIssues(d.payment_issues)", "'dash.pay_issues_h'", "'dash.pay_issue_line'", "box.hidden = open === 0"):
            self.assertIn(needle, js)
        self.assertNotIn("innerHTML", js)

    def test_admin_api_lists_them_with_usage_read(self):
        self.webhook({"psp_event_id": "evt-2", "order_id": self.oid, "psp_ref": "ref-2", "paid": True,
                      "amount_bani": self.total})
        conn = admin_auth.open_db(self.engine.db_path, write=True)
        self.addCleanup(conn.close)
        self.addCleanup(lambda: getattr(self.app.admin_gate._local, "conn", None) and self.app.admin_gate._local.conn.close())
        admin_auth.create_user(conn, "owner@example.ro", "superuser", self.clock.t)
        tok, _ = admin_auth.create_token(conn, email="owner@example.ro", name="CRM", scopes="usage:read", expires_days=30,
                                         now=self.clock.t)
        other, _ = admin_auth.create_token(conn, email="owner@example.ro", name="Venues", scopes="venues:read",
                                           expires_days=30, now=self.clock.t)
        h = {"Authorization": f"Bearer {tok}"}
        r = self.req("GET", "/api/admin/v1/payment-issues", headers=h)
        self.assertEqual(r.status, 200, r.text)
        j = r.json()
        self.assertEqual((j["status"], j["open"], j["total"], j["page"], j["has_more"]), ("open", 1, 1, 1, False))
        it = j["issues"][0]
        self.assertEqual((it["order_id"], it["psp_ref"], it["kind"], it["status"], it["venue_name"]),
                         (self.oid, "ref-2", "duplicate_payment", "open", "Club QA"))
        self.assertNotIn("buyer", json.dumps(j))
        self.assertEqual(self.req("GET", f"/api/admin/v1/payment-issues?venue={it['venue_id']}&status=all",
                                  headers=h).json()["total"], 1)
        self.assertEqual(self.req("GET", "/api/admin/v1/payment-issues?status=resolved", headers=h).json()["total"], 0)
        for bad in ("status=closed", "venue=../x", "nope=1", "per_page=0"):
            r = self.req("GET", f"/api/admin/v1/payment-issues?{bad}", headers=h)
            self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"), bad)
        self.assertEqual(self.req("GET", "/api/admin/v1/payment-issues",
                                  headers={"Authorization": f"Bearer {other}"}).status, 403)
        self.assertEqual(self.req("GET", "/api/admin/v1/payment-issues").status, 401)
        self.assertEqual(self.req("GET", "/api/admin/v1/payment-issues", headers={"X-Venue-Key": self.key}).status, 401)
        audit = conn.execute("SELECT action FROM admin_audit WHERE action = 'payment_issues.read'").fetchall()
        self.assertGreaterEqual(len(audit), 1)

    def test_the_admin_guide_has_the_section(self):
        doc_path = os.path.join(os.path.dirname(STATIC), "..", "..", "docs", "ADMIN-API.md")
        with open(doc_path, encoding="utf-8") as f:
            doc = f.read()
        self.assertIn("### GET /payment-issues (scope usage:read)", doc)
        self.assertIn("duplicate_payment", doc)


if __name__ == "__main__":
    unittest.main()
