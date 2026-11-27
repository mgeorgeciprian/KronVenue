"""The buyer- and integrator-facing routes of the extensions in /api/openapi.json (ext_apidocs.EXT_OPS): every real answer
of these routes, and of a checkout that uses their fields (lines, age_confirmed, categories, member_token, the news boxes),
validates STRICTLY against the published schema (an undocumented field fails), and so do their own error answers.
tests/test_apidocs.py keeps the general contract (every route documented or classified, the error table, examples)."""
import os
import sys
import unittest
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import qa_support  # noqa: E402
from bundle_support import BundleApiBase  # noqa: E402
from test_apidocs import Schema, response_schema  # noqa: E402
from test_members import MemberCase  # noqa: E402
from test_posters import png  # noqa: E402
from kronvenue import ext_apidocs, ext_consent  # noqa: E402


class Strict:
    def spec(self):
        if not hasattr(self, "_spec"):
            r = self.req("GET", "/api/openapi.json")
            self.assertEqual(r.status, 200)
            self._spec = r.json()
        return self._spec

    def check(self, op_id, r, status=200):
        self.assertEqual(r.status, status, r.text)
        spec = self.spec()
        if status >= 400:
            schema = spec["components"]["schemas"]["Error"]
        else:
            schema = response_schema(spec, op_id, status)
        self.assertEqual(Schema(spec).errors(schema, r.json(), f"{op_id}", strict=True), [])
        return r.json()


class Documented(Strict, qa_support.ApiCase):
    def test_every_extension_route_is_in_the_file(self):
        spec = self.spec()
        got = {(m, p) for p, item in spec["paths"].items() for m in (k.upper() for k in item)}
        for op_id, method, path, _auth, _mod in ext_apidocs.EXT_OPS:
            self.assertIn((method, path), got, op_id)
        co = spec["components"]["schemas"]["CheckoutRequest"]["properties"]
        for field in ("lines", "age_confirmed", "age_lang", "categories", "member_token", "marketing_email",
                      "marketing_sms", "consent_version", "consent_lang"):
            self.assertIn(field, co)
        self.assertNotIn("lines", spec["components"]["schemas"]["CheckoutRequest"]["required"])
        order = spec["components"]["schemas"]["Order"]["properties"]
        for field in ("lines", "ticket_prices", "marketing"):
            self.assertIn(field, order)
        enum = spec["components"]["schemas"]["Error"]["properties"]["error"]["enum"]
        for code in ("age_required", "member_token", "code_wrong", "code_expired", "code_attempts"):
            self.assertIn(code, enum)

    def test_images(self):
        key = self.venue()
        ev = self.event(key)
        empty = self.check("listEventImages", self.req("GET", f"/api/public/events/{ev['id']}/images"))
        self.assertEqual(empty["images"], [])
        up = self.req("POST", f"/api/events/{ev['id']}/images", raw=png(800, 600), ctype="image/png",
                      headers={"X-Venue-Key": key})
        self.assertIn(up.status, (200, 201), up.text)
        got = self.check("listEventImages", self.req("GET", f"/api/public/events/{ev['id']}/images"))
        self.assertEqual((len(got["images"]), got["images"][0]["poster"]), (1, True))
        draft = self.event(key, publish=False)
        self.check("listEventImages", self.req("GET", f"/api/public/events/{draft['id']}/images"), 404)

    def test_order_links(self):
        ev = self.event(self.venue())
        o = self.checkout(ev).json()
        pending = self.check("getOrderLinks", self.req("GET", f"/api/orders/{o['order_id']}/links"))
        self.assertEqual((pending["status"], pending["calendar"], pending["tickets"]), ("pending", None, []))
        self.req("POST", f"/api/test-payments/{o['order_id']}/complete")
        paid = self.check("getOrderLinks", self.req("GET", f"/api/orders/{o['order_id']}/links"))
        self.assertEqual(paid["ticket_page"], f"http://test.local/t/{o['order_id']}")
        self.assertEqual(paid["calendar"], f"http://test.local/t/{o['order_id']}/calendar.ics")
        self.assertEqual(len(paid["tickets"]), 1)
        self.assertEqual(self.req("GET", paid["calendar"].replace("http://test.local", "")).status, 200)
        self.check("getOrderLinks", self.req("GET", f"/api/orders/{uuid.uuid4()}/links"), 404)

    def test_news_boxes_at_checkout(self):
        ev = self.event(self.venue())
        body = {"event_id": ev["id"], "email": "news@example.ro", "qty": 1, "idempotency_key": "k-news-000001",
                "marketing_email": True, "consent_version": ext_consent.CURRENT_VERSION, "consent_lang": "ro",
                **qa_support.BUYER}
        got = self.check("createCheckout", self.req("POST", "/api/checkout", body=body))
        self.assertEqual(got["marketing"], {"email": "pending_confirmation"})


class Bundles(Strict, BundleApiBase):
    def test_catalogue_quote_checkout_and_vouchers(self):
        shirt = self.make_item()
        bundle = self.make_bundle(shirt, perks=[{"label_ro": "Bere", "label_en": "Beer", "qty": 1, "station_kind": "bar"}])
        cat = self.check("listEventBundles", self.req("GET", f"/api/public/events/{self.std['id']}/bundles"))
        self.assertEqual([b["id"] for b in cat["bundles"]], [bundle["id"]])
        lines = self.lines_for(bundle, shirt)
        q = self.check("quoteBundles", self.post(f"/api/public/events/{self.std['id']}/bundle-quote",
                                                  {"qty": 1, "lines": lines}, h={}))
        self.assertEqual(q["tickets"], 2)
        r = self.buy(self.std, lines, qty=1)
        order = self.check("createCheckout", r)
        self.assertEqual((order["subtotal_bani"], order["total_bani"]), (q["subtotal_bani"], q["total_bani"]))
        self.pay(r)
        v = self.check("listOrderVouchers", self.req("GET", f"/api/orders/{order['order_id']}/vouchers"))
        self.assertEqual([x["kind"] for x in v["vouchers"]], ["perk", "merch"])
        self.check("listOrderVouchers", self.req("GET", f"/api/orders/{uuid.uuid4()}/vouchers"), 404)

    def test_age_required_and_its_error_shape(self):
        self.assertEqual(self.req("PUT", f"/api/age/events/{self.std['id']}", headers=self.h,
                                  body={"min_age": 18}).status, 200)
        shirt = self.make_item()
        bundle = self.make_bundle(shirt)
        lines = self.lines_for(bundle, shirt)
        q = self.check("quoteBundles", self.post(f"/api/public/events/{self.std['id']}/bundle-quote",
                                                  {"lines": lines}, h={}))
        self.assertEqual(q["age"], 18)
        e = self.check("createCheckout", self.buy(self.std, lines), 400)
        self.assertEqual((e["error"], e["age"], e["field"]), ("age_required", 18, "age_confirmed"))
        ok = self.check("createCheckout", self.buy(self.std, lines, age_confirmed=True))
        self.assertEqual(ok["lines"][0]["kind"], "bundle")


class Categories(Strict, MemberCase):
    def test_prices_quote_member_check_and_checkout(self):
        ev = self.ev
        p = self.check("listEventPrices", self.req("GET", f"/api/public/events/{ev['id']}/prices?lang=en"))
        self.assertEqual(p["categories"][0]["key"], "adult")
        self.check("quotePrices", self.req("POST", f"/api/public/events/{ev['id']}/price-quote",
                                           body={"categories": ["adult", "child"]}))
        start = self.check("startMemberCheck", self.start())
        wrong = self.check("verifyMemberCheck", self.verify(start["challenge_id"], "000000"
                                                           if self.outbox_code(start["challenge_id"]) != "000000"
                                                           else "111111"), 400)
        self.assertEqual((wrong["error"], wrong["left"]), ("code_wrong", 4))
        ok = self.check("verifyMemberCheck", self.verify(start["challenge_id"], self.outbox_code(start["challenge_id"])))
        token = ok["member_token"]
        mq = self.check("quotePrices", self.req("POST", f"/api/public/events/{ev['id']}/price-quote",
                                                body={"categories": ["adult"], "member_token": token}))
        self.assertIsNotNone(mq["member"])
        order = self.check("createCheckout", self.buy(ev, ["adult", "student"], member_token=token))
        self.assertEqual([t["category"] for t in order["ticket_prices"]], ["adult", "student"])
        bad = self.check("quotePrices", self.req("POST", f"/api/public/events/{ev['id']}/price-quote",
                                                 body={"categories": ["adult"], "member_token": "x" * 40}), 400)
        self.assertEqual(bad["error"], "member_token")
        self.check("listEventPrices", self.req("GET", f"/api/public/events/{uuid.uuid4()}/prices"), 404)

    def test_an_event_without_a_card_lists_no_categories(self):
        plain = self.new_event(title="No card")
        got = self.check("listEventPrices", self.req("GET", f"/api/public/events/{plain['id']}/prices"))
        self.assertEqual((got["categories"], got["members"]), ([], None))


if __name__ == "__main__":
    unittest.main()
