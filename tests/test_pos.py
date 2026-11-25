"""Point of sale (kronvenue/ext_pos.py): sales at the door through the engine, items, devices, cash gate, refunds,
shift reports, RO/EN strings, auth failures and cross-venue access. In-process WSGI, no server."""
import hashlib
import os
import re
import sys
import threading
import unittest
import uuid
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_support import STARTS, ApiCase, EngineCase, Engine, EngineError  # noqa: E402
from kronvenue import api, i18n, payments, pricing  # noqa: E402
from kronvenue.ext_pos import Pos  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
POS_WEB = ROOT / "kronvenue" / "web" / "pos"
UNKNOWN = "00000000-0000-4000-8000-000000000000"


def run_parallel(fns):
    """Run the callables at the same moment, one thread each. Returns their results (or the exception raised)."""
    barrier = threading.Barrier(len(fns))
    out = [None] * len(fns)

    def work(i):
        try:
            barrier.wait(timeout=30)
            out[i] = fns[i]()
        except BaseException as e:  # noqa: BLE001 - reported by the assertions
            out[i] = e

    threads = [threading.Thread(target=work, args=(i,)) for i in range(len(fns))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    return out


class PosCase(ApiCase):
    limits = {"venue_create": (1000, 3600), "checkout": (1000, 600), "login_fail": (1000, 600),
              "auth_fail": (1000, 600)}

    def setUp(self):
        super().setUp()
        self.key = self.venue()
        self.vh = {"X-Venue-Key": self.key}
        self.vid = self.venue_id(self.key)
        self.pos = self.app._pos_ext

    def tearDown(self):
        self.pos.close()
        super().tearDown()

    # ------------------------------------------------------------------ builders
    def venue_id(self, key):
        return self.req("GET", "/api/venues/me", headers={"X-Venue-Key": key}).json()["venue_id"]

    def item(self, key=None, **kw):
        body = {"name": "Popcorn", "category": "concession", "price_bani": 1250, "vat_rate_bps": 1100, "stock": 10}
        body.update(kw)
        r = self.req("POST", "/api/pos/items", headers={"X-Venue-Key": key or self.key}, body=body)
        self.assertEqual(r.status, 201, r.text)
        return r.json()

    def device(self, key=None, name="Casa 1"):
        r = self.req("POST", "/api/pos/devices", headers={"X-Venue-Key": key or self.key}, body={"name": name})
        self.assertEqual(r.status, 201, r.text)
        return r.json()

    def login(self, dev):
        r = self.req("POST", "/api/pos/login", body={"venue_id": dev["venue_id"], "device_code": dev["code"]})
        self.assertEqual(r.status, 200, r.text)
        return {"Authorization": "Bearer " + r.json()["session"]}

    def staff(self, key=None, name="Casa 1"):
        dev = self.device(key, name)
        return self.login(dev), dev

    def make_event(self, key=None, title="Show", starts="2030-03-10T17:00:00+00:00", price=3000, capacity=50,
                   vis="public", publish=True):
        h = {"X-Venue-Key": key or self.key}
        r = self.req("POST", "/api/events", headers=h, body={
            "title": title, "starts_at": starts, "capacity": capacity, "price_bani": price, "visibility": vis})
        self.assertEqual(r.status, 201, r.text)
        ev = r.json()
        if publish:
            self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/publish", headers=h).status, 200)
        return ev

    def sell(self, sh, tickets=(), items=(), method="card", idem=None, path="/api/pos/sales", **extra):
        body = {"idempotency_key": idem or f"pos-{uuid.uuid4()}", "method": method,
                "tickets": [{"event_id": e, "qty": q} for e, q in tickets],
                "items": [{"item_id": i, "qty": q} for i, q in items]}
        body.update(extra)
        return self.req("POST", path, headers=sh, body=body)

    def sold_ok(self, *a, **kw):
        r = self.sell(*a, **kw)
        self.assertEqual(r.status, 201, r.text)
        return r.json()

    def stock(self, item_id):
        return self.pos.conn().execute("SELECT stock FROM pos_items WHERE id = ?", (item_id,)).fetchone()[0]

    def sold(self, event_id):
        return self.engine.get_event(event_id)["sold"]

    def count(self, sql, *params):
        return self.pos.conn().execute(sql, params).fetchone()[0]

    def door(self, ev):
        code = self.req("POST", f"/api/events/{ev['id']}/door-code", headers=self.vh).json()["door_code"]
        sess = self.req("POST", "/api/scanner/login", body={"event_id": ev["id"], "door_code": code}).json()["session"]
        return {"Authorization": "Bearer " + sess}

    def scan(self, auth, token):
        r = self.req("POST", "/api/scanner/scan", headers=auth,
                     body={"token": token, "device_id": "door-1", "scanned_at": "2030-03-10T12:00:01Z"})
        self.assertEqual(r.status, 200, r.text)
        return r.json()["result"]

    def enable_cash(self):
        self.app.env["KRONVENUE_POS_CASH"] = "1"


# =========================================================================== items
class Items(PosCase):
    def test_crud_and_stock_adjustments(self):
        it = self.item()
        self.assertEqual((it["stock"], it["active"], it["vat_rate_bps"]), (10, True, 1100))
        self.assertEqual(len(self.req("GET", "/api/pos/items", headers=self.vh).json()["items"]), 1)
        self.assertEqual(self.req("GET", f"/api/pos/items/{it['id']}", headers=self.vh).status, 200)
        p = self.req("PATCH", f"/api/pos/items/{it['id']}", headers=self.vh,
                     body={"name": "  Popcorn   XL ", "price_bani": 1300, "vat_rate_bps": 900})
        self.assertEqual((p.status, p.json()["name"], p.json()["price_bani"], p.json()["vat_rate_bps"]),
                         (200, "Popcorn XL", 1300, 900))
        # no tracked stock: adjusting it is refused, setting None keeps it untracked
        u = self.req("PUT", f"/api/pos/items/{it['id']}", headers=self.vh, body={"stock": None, "category": "merch"})
        self.assertEqual((u.status, u.json()["stock"], u.json()["category"]), (200, None, "merch"))
        self.assertEqual(self.req("PATCH", f"/api/pos/items/{it['id']}", headers=self.vh,
                                  body={"stock_delta": -1}).status, 409)
        # tracked stock: atomic delta, never below zero
        self.req("PATCH", f"/api/pos/items/{it['id']}", headers=self.vh, body={"stock": 4})
        self.assertEqual(self.req("PATCH", f"/api/pos/items/{it['id']}", headers=self.vh,
                                  body={"stock_delta": -4}).json()["stock"], 0)
        r = self.req("PATCH", f"/api/pos/items/{it['id']}", headers=self.vh, body={"stock_delta": -1})
        self.assertEqual((r.status, self.stock(it["id"])), (409, 0))
        self.assertEqual(self.req("PATCH", f"/api/pos/items/{it['id']}", headers=self.vh,
                                  body={"stock_delta": 5}).json()["stock"], 5)
        self.assertEqual(self.req("PATCH", f"/api/pos/items/{it['id']}", headers=self.vh,
                                  body={"stock": 1, "stock_delta": 1}).status, 400)
        # DELETE only deactivates (past sales keep pointing at it); PATCH can bring it back
        d = self.req("DELETE", f"/api/pos/items/{it['id']}", headers=self.vh)
        self.assertEqual((d.status, d.json()["active"]), (200, False))
        self.assertEqual(self.req("GET", "/api/pos/items?active=1", headers=self.vh).json()["items"], [])
        self.assertEqual(len(self.req("GET", "/api/pos/items?category=merch", headers=self.vh).json()["items"]), 1)
        self.assertTrue(self.req("PATCH", f"/api/pos/items/{it['id']}", headers=self.vh,
                                 body={"active": True}).json()["active"])

    def test_validation_errors_are_translated(self):
        good = {"name": "Poster", "category": "merch", "price_bani": 2500, "vat_rate_bps": 1900}
        bad = [{"name": ""}, {"name": "x" * 81}, {"name": "\x00\x01"}, {"name": 5}, {"category": "bar"},
               {"category": None}, {"price_bani": -1}, {"price_bani": 12.5}, {"price_bani": "100"},
               {"price_bani": True}, {"price_bani": 10_000_001}, {"vat_rate_bps": None}, {"vat_rate_bps": 10_001},
               {"vat_rate_bps": -1}, {"stock": -1}, {"stock": 1.5}, {"stock": True}, {"active": "yes"}]
        for patch in bad:
            body = {**good, **patch}
            r = self.req("POST", "/api/pos/items?lang=en", headers=self.vh, body=body)
            self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"), patch)
            ro = self.req("POST", "/api/pos/items?lang=ro", headers=self.vh, body=body).json()["message"]
            en = r.json()["message"]
            self.assertNotEqual(ro, en, patch)
            self.assertNotIn("pos.", ro + en)
        missing = dict(good)
        del missing["vat_rate_bps"]  # the VAT rate is set by the venue: no silent default
        self.assertEqual(self.req("POST", "/api/pos/items", headers=self.vh, body=missing).status, 400)

    def test_item_limit(self):
        with mock.patch("kronvenue.ext_pos.MAX_ITEMS", 2):
            self.item(name="A")
            self.item(name="B")
            r = self.req("POST", "/api/pos/items", headers=self.vh, body={
                "name": "C", "category": "merch", "price_bani": 1, "vat_rate_bps": 0})
            self.assertEqual(r.status, 409)

    def test_inactive_and_foreign_items_cannot_be_sold(self):
        sh, _ = self.staff()
        it = self.item(stock=3)
        self.req("DELETE", f"/api/pos/items/{it['id']}", headers=self.vh)
        r = self.sell(sh, items=[(it["id"], 1)])
        self.assertEqual((r.status, r.json()["error"]), (409, "not_active"))
        self.assertEqual(self.sell(sh, items=[(UNKNOWN, 1)]).status, 404)
        self.assertEqual(self.count("SELECT COUNT(*) FROM pos_sales"), 0)


# =========================================================================== devices and sessions
class Devices(PosCase):
    def test_code_is_kept_only_as_a_keyed_hash(self):
        dev = self.device()
        self.assertRegex(dev["code"], r"^[0-9]{6}$")
        self.assertIn(f"/pos/?venue={self.vid}", dev["login_url"])
        self.assertNotIn(dev["code"], dev["login_url"])
        row = self.pos.conn().execute("SELECT * FROM pos_devices WHERE id = ?", (dev["id"],)).fetchone()
        self.assertNotIn(dev["code"], " ".join(str(v) for v in tuple(row)))
        for bare in (hashlib.sha256(dev["code"].encode()).hexdigest(),
                     hashlib.sha256(f"{self.vid}/{dev['code']}".encode()).hexdigest()):
            self.assertNotEqual(row["code_hash"], bare)  # 10^6 codes: a bare hash would be brute-forced in a second
        other = Engine(os.path.join(self._tmp.name, "other.db"), b"another-master-secret", clock=self.clock)
        try:
            other_app = api.create_app(other, env={"KRONVENUE_ENV": "test"}, outbox_dir=self.outbox)
            self.assertNotEqual(other_app._pos_ext.code_hash(self.vid, dev["code"]), row["code_hash"])  # keyed
            other_app._pos_ext.close()
        finally:
            other.close()
        listing = self.req("GET", "/api/pos/devices", headers=self.vh)
        self.assertNotIn(dev["code"], listing.text)
        self.assertNotIn("code_hash", listing.text)
        self.assertEqual(self.login(dev)["Authorization"][:7], "Bearer ")

    def test_new_code_and_revoked_device_end_sessions(self):
        sh, dev = self.staff()
        self.assertEqual(self.req("GET", "/api/pos/catalog", headers=sh).status, 200)
        new = self.req("POST", f"/api/pos/devices/{dev['id']}/code", headers=self.vh)
        self.assertEqual(new.status, 200)
        self.assertEqual(self.req("GET", "/api/pos/catalog", headers=sh).status, 401)  # old session is gone
        if new.json()["code"] != dev["code"]:
            self.assertEqual(self.req("POST", "/api/pos/login", body={
                "venue_id": self.vid, "device_code": dev["code"]}).status, 403)
        sh2 = self.login({**dev, "code": new.json()["code"]})
        self.assertEqual(self.req("GET", "/api/pos/catalog", headers=sh2).status, 200)
        gone = self.req("DELETE", f"/api/pos/devices/{dev['id']}", headers=self.vh)
        self.assertEqual((gone.status, gone.json()["active"]), (200, False))
        self.assertEqual(self.req("GET", "/api/pos/catalog", headers=sh2).status, 401)
        self.assertEqual(self.req("POST", "/api/pos/login", body={
            "venue_id": self.vid, "device_code": new.json()["code"]}).status, 403)
        self.assertEqual(self.req("POST", f"/api/pos/devices/{dev['id']}/code", headers=self.vh).status, 404)

    def test_sessions_expire_and_logout_revokes(self):
        sh, _ = self.staff()
        self.assertEqual(self.req("GET", "/api/pos/catalog", headers=sh).status, 200)
        self.clock.t += 12 * 3600 + 1
        r = self.req("GET", "/api/pos/catalog", headers=sh)
        self.assertEqual((r.status, r.json()["error"]), (401, "unauthorized"))
        sh2, dev = self.staff(name="Casa 2")
        self.assertEqual(self.req("POST", "/api/pos/logout", headers=sh2).status, 200)
        self.assertEqual(self.req("GET", "/api/pos/catalog", headers=sh2).status, 401)

    def test_wrong_codes_lock_the_venue_for_a_while(self):
        _, dev = self.staff()
        for _ in range(5):
            r = self.req("POST", "/api/pos/login", body={"venue_id": self.vid, "device_code": "000000"})
            self.assertEqual((r.status, r.json()["error"]), (403, "forbidden"))
        locked = self.req("POST", "/api/pos/login", body={"venue_id": self.vid, "device_code": dev["code"]})
        self.assertEqual(locked.status, 429)  # even the right code waits, like the scanner's door code
        self.assertIn("retry-after", locked.headers)
        self.clock.t += 601
        self.assertEqual(self.req("POST", "/api/pos/login", body={
            "venue_id": self.vid, "device_code": dev["code"]}).status, 200)

    def test_malformed_logins_are_refused_without_crashing(self):
        for body in ({}, {"venue_id": self.vid}, {"device_code": "123456"}, {"venue_id": 5, "device_code": "123456"},
                     {"venue_id": self.vid, "device_code": "12345"}, {"venue_id": self.vid, "device_code": 123456},
                     {"venue_id": "a b", "device_code": "123456"}, {"venue_id": "é" * 3, "device_code": "123456"}):
            r = self.req("POST", "/api/pos/login", body=body)
            self.assertEqual(r.status, 403, body)
        self.assertEqual(self.req("POST", "/api/pos/login", raw=b"{nope", ctype="application/json").status, 400)

    def test_device_limit(self):
        with mock.patch("kronvenue.ext_pos.MAX_DEVICES", 2):
            self.device(name="A")
            self.device(name="B")
            self.assertEqual(self.req("POST", "/api/pos/devices", headers=self.vh, body={"name": "C"}).status, 409)

    def test_device_needs_a_name(self):
        for body in ({}, {"name": ""}, {"name": "x" * 61}, {"name": 4}):
            self.assertEqual(self.req("POST", "/api/pos/devices", headers=self.vh, body=body).status, 400, body)


# =========================================================================== auth failures
class AuthFailures(PosCase):
    def test_manager_endpoints_need_the_venue_key(self):
        x = UNKNOWN
        routes = [("GET", "/api/pos/items"), ("POST", "/api/pos/items"), ("GET", f"/api/pos/items/{x}"),
                  ("PUT", f"/api/pos/items/{x}"), ("PATCH", f"/api/pos/items/{x}"), ("DELETE", f"/api/pos/items/{x}"),
                  ("GET", "/api/pos/devices"), ("POST", "/api/pos/devices"), ("POST", f"/api/pos/devices/{x}/code"),
                  ("DELETE", f"/api/pos/devices/{x}"), ("GET", f"/api/pos/devices/{x}/shift-report"),
                  ("GET", "/api/pos/sales"), ("POST", f"/api/pos/sales/{x}/refund")]
        sh, _ = self.staff()
        for method, path in routes:
            for label, headers in (("no key", {}), ("bad key", {"X-Venue-Key": "kv_nope"}), ("staff token", sh)):
                r = self.req(method, path, headers=headers, body={} if method in ("POST", "PUT", "PATCH") else None)
                self.assertEqual((r.status, r.json()["error"]), (401, "unauthorized"), f"{method} {path} {label}")

    def test_staff_endpoints_need_a_session(self):
        x = UNKNOWN
        routes = [("POST", "/api/pos/logout"), ("GET", "/api/pos/catalog"), ("GET", "/api/pos/shift"),
                  ("POST", "/api/pos/sales"), ("GET", f"/api/pos/sales/{x}")]
        for method, path in routes:
            for label, headers in (("no header", {}), ("garbage", {"Authorization": "Bearer nope"}),
                                   ("empty bearer", {"Authorization": "Bearer "}),
                                   ("basic", {"Authorization": "Basic abc"}), ("venue key as bearer",
                                                                                {"Authorization": "Bearer " + self.key})):
                r = self.req(method, path, headers=headers, body={} if method == "POST" else None)
                self.assertEqual((r.status, r.json()["error"]), (401, "unauthorized"), f"{method} {path} {label}")
        # the venue key in its own header is not a staff session on the staff-only endpoints
        for path in ("/api/pos/catalog", "/api/pos/shift"):
            self.assertEqual(self.req("GET", path, headers=self.vh).status, 401, path)
        self.assertEqual(self.req("POST", "/api/pos/sales", headers=self.vh, body={}).status, 401)

    def test_repeated_bad_tokens_are_rate_limited(self):
        app = api.create_app(self.engine, env={"KRONVENUE_ENV": "test"}, provider=self.provider,
                             outbox_dir=self.outbox, limits={"auth_fail": (3, 600)})
        from qa_support import call
        for _ in range(3):
            self.assertEqual(call(app, "GET", "/api/pos/catalog", headers={"Authorization": "Bearer bad"}).status, 401)
        self.assertEqual(call(app, "GET", "/api/pos/catalog", headers={"Authorization": "Bearer bad"}).status, 429)
        app._pos_ext.close()

    def test_wrong_method_is_405(self):
        self.assertEqual(self.req("PUT", "/api/pos/sales", headers=self.vh, body={}).status, 405)
        self.assertEqual(self.req("DELETE", "/api/pos/sales").status, 405)
        self.assertEqual(self.req("GET", "/api/pos/login").status, 405)


# =========================================================================== selling
class Sales(PosCase):
    def test_tickets_and_items_in_one_sale_without_buyer_fee(self):
        ev = self.make_event(price=3000)
        it = self.item(stock=5)
        sh, dev = self.staff()
        data = self.sold_ok(sh, tickets=[(ev["id"], 2)], items=[(it["id"], 2)])
        sale, receipt = data["sale"], data["receipt"]
        self.assertEqual(sale["status"], "paid")
        self.assertEqual(sale["total_bani"], 6000 + 2500)  # face value only: no buyer fee at the door
        self.assertNotEqual(sale["total_bani"], pricing.quote_order(3000, 2).total + 2500)
        self.assertEqual(self.stock(it["id"]), 3)
        self.assertEqual(self.sold(ev["id"]), 2)  # shared with online sales
        # tickets exist at once, with QR tokens the door scanner accepts
        self.assertEqual(len(receipt["tickets"]), 2)
        auth = self.door(ev)
        for t in receipt["tickets"]:
            self.assertEqual(self.scan(auth, t["token"]), "accepted")
        # sold through the engine: a paid order and a 'pos-<sale id>' provider event id
        order_id = sale["lines"][0]["orders"][0]["order_id"]
        order = self.engine.get_order(order_id)
        self.assertEqual((order["status"], order["qty"], order["subtotal_bani"]), ("paid", 2, 6000))
        c = self.engine._conn()
        self.assertEqual(c.execute("SELECT COUNT(*) FROM psp_events WHERE id = ?", (f"pos-{sale['id']}",)).fetchone()[0], 1)
        # the receipt is never fiscal and says so in both languages
        self.assertFalse(receipt["fiscal"])
        self.assertIn("Nu este bon fiscal", receipt["label"])
        self.assertIn("Not a fiscal receipt", receipt["label"])
        self.assertEqual(receipt["note"], i18n.RO["pos.receipt_note"])
        self.assertEqual(receipt["vat"], [{"vat_rate_bps": 1100, "gross_bani": 2500, "vat_bani": 248}])
        en = self.req("GET", f"/api/pos/sales/{sale['id']}?lang=en", headers=sh).json()["receipt"]
        self.assertEqual(en["note"], i18n.EN["pos.receipt_note"])
        self.assertEqual(en["label"], i18n.EN["pos.receipt_label"])
        self.assertIn("venue must issue", en["note"])

    def test_commission_rules_stay_the_engines(self):
        self.make_event(title="free1")
        self.make_event(title="free2")  # the first two events are the free trial: no commission there
        ev = self.make_event(title="paid", price=3000)
        sh, _ = self.staff()
        data = self.sold_ok(sh, tickets=[(ev["id"], 3)])
        order_id = data["sale"]["lines"][0]["orders"][0]["order_id"]
        got = self.engine._conn().execute("SELECT commission_bani FROM orders WHERE id = ?", (order_id,)).fetchone()[0]
        self.assertEqual(got, pricing.commission(0, 3, 3000))
        self.assertGreater(got, 0)

    def test_cart_validation(self):
        sh, _ = self.staff()
        ev = self.make_event()
        it = self.item()
        e, i = ev["id"], it["id"]
        bad = [{}, {"tickets": [], "items": []}, {"tickets": "x"}, {"items": {"a": 1}},
               {"tickets": [{"event_id": e, "qty": 0}]}, {"tickets": [{"event_id": e, "qty": -1}]},
               {"tickets": [{"event_id": e, "qty": 1.5}]}, {"tickets": [{"event_id": e, "qty": True}]},
               {"tickets": [{"event_id": e, "qty": "2"}]}, {"tickets": [{"event_id": e, "qty": 51}]},
               {"tickets": [{"event_id": e, "qty": 30}, {"event_id": e, "qty": 30}]},
               {"items": [{"item_id": i, "qty": 100}]}, {"items": [{"item_id": i}]},
               {"items": [{"item_id": "a b", "qty": 1}]}, {"items": [{"item_id": 7, "qty": 1}]}, {"items": ["x"]},
               {"items": [{"item_id": i, "qty": 1}] * 31}]
        for cart in bad:
            body = {"idempotency_key": f"pos-{uuid.uuid4()}", "method": "card", **cart}
            r = self.req("POST", "/api/pos/sales", headers=sh, body=body)
            self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"), cart)
        for extra in ({"method": "paypal"}, {"method": None}, {"idempotency_key": "short"}, {"idempotency_key": 5}):
            body = {"idempotency_key": f"pos-{uuid.uuid4()}", "method": "card", "items": [{"item_id": i, "qty": 1}], **extra}
            self.assertEqual(self.req("POST", "/api/pos/sales", headers=sh, body=body).status, 400, extra)
        self.assertEqual(self.count("SELECT COUNT(*) FROM pos_sales"), 0)
        self.assertEqual((self.stock(i), self.sold(e)), (10, 0))

    def test_duplicate_lines_are_merged(self):
        it = self.item(stock=10)
        sh, _ = self.staff()
        data = self.sold_ok(sh, items=[(it["id"], 2), (it["id"], 3)])
        self.assertEqual([ln["qty"] for ln in data["sale"]["lines"]], [5])
        self.assertEqual(self.stock(it["id"]), 5)

    def test_idempotent_replay_changes_nothing(self):
        ev = self.make_event()
        it = self.item(stock=5)
        sh, _ = self.staff()
        first = self.sell(sh, tickets=[(ev["id"], 2)], items=[(it["id"], 1)], idem="same-key-0001")
        again = self.sell(sh, tickets=[(ev["id"], 2)], items=[(it["id"], 1)], idem="same-key-0001")
        self.assertEqual((first.status, again.status), (201, 200))
        self.assertEqual(first.json()["sale"]["id"], again.json()["sale"]["id"])
        self.assertEqual(again.json()["receipt"]["tickets"], first.json()["receipt"]["tickets"])
        self.assertEqual((self.stock(it["id"]), self.sold(ev["id"])), (4, 2))
        diff = self.sell(sh, tickets=[(ev["id"], 1)], items=[(it["id"], 1)], idem="same-key-0001")
        self.assertEqual((diff.status, diff.json()["message"]), (400, i18n.RO["pos.err_idem_reuse"]))
        other, _ = self.staff(name="Casa 2")  # another device may use the same key: it is its own sale
        self.assertEqual(self.sell(other, items=[(it["id"], 1)], idem="same-key-0001").status, 201)

    def test_large_quantities_are_split_into_engine_orders(self):
        paid = self.make_event(title="Big", price=3000, capacity=100)
        free = self.make_event(title="Free", price=0, capacity=100)
        sh, _ = self.staff()
        data = self.sold_ok(sh, tickets=[(paid["id"], 25)])
        line = data["sale"]["lines"][0]
        self.assertEqual([o["qty"] for o in line["orders"]], [10, 10, 5])
        self.assertEqual((len(data["receipt"]["tickets"]), data["sale"]["total_bani"]), (25, 75000))
        sid = data["sale"]["id"]
        c = self.engine._conn()
        ids = {r[0] for r in c.execute("SELECT id FROM psp_events WHERE id LIKE ?", (f"pos-{sid}%",))}
        self.assertEqual(ids, {f"pos-{sid}", f"pos-{sid}-2", f"pos-{sid}-3"})
        self.assertEqual(self.sold(paid["id"]), 25)
        # free tickets: confirmed by the engine at once, nothing to charge even with no payment provider
        self.app.provider = None
        data = self.sold_ok(sh, tickets=[(free["id"], 12)])
        self.assertEqual((len(data["receipt"]["tickets"]), data["sale"]["total_bani"]), (12, 0))
        self.assertEqual(self.sold(free["id"]), 12)

    def test_events_that_cannot_be_sold_at_the_door(self):
        sh, _ = self.staff()
        private = self.make_event(title="Private", vis="private")
        draft = self.make_event(title="Draft", publish=False)
        other_key = self.venue()
        theirs = self.make_event(other_key, title="Theirs")
        public = self.make_event(title="Public")
        r = self.sell(sh, tickets=[(private["id"], 1)])
        self.assertEqual((r.status, r.json()["message"]), (409, i18n.RO["pos.err_event_private"]))
        self.assertEqual(self.sell(sh, tickets=[(draft["id"], 1)]).status, 409)
        r = self.sell(sh, tickets=[(theirs["id"], 1)])  # another venue's event looks like a missing one
        self.assertEqual((r.status, r.json()["message"]), (404, i18n.RO["pos.err_event_unavailable"]))
        self.assertEqual(self.sell(sh, tickets=[(UNKNOWN, 1)]).status, 404)
        self.assertEqual(self.sold(theirs["id"]), 0)
        # reserved seating needs a seat choice the POS does not have
        with mock.patch.object(self.engine, "reserve", side_effect=EngineError("bad_input", "seats are required for this event")):
            r = self.sell(sh, tickets=[(public["id"], 1)])
        self.assertEqual((r.status, r.json()["message"]),
                         (409, i18n.RO["pos.err_event_seated"].format(title="Public")))
        # started (a new session: the clock jumped months ahead)
        self.clock.t = datetime.fromisoformat(STARTS).timestamp() + 1
        sh, _ = self.staff(name="Casa 2")
        r = self.sell(sh, tickets=[(public["id"], 1)])
        self.assertEqual((r.status, r.json()["error"]), (410, "expired"))
        self.assertEqual(self.count("SELECT COUNT(*) FROM pos_sales"), 0)

    def test_manager_and_staff_can_read_a_sale_but_only_their_venues(self):
        it = self.item()
        sh, dev = self.staff()
        sale = self.sold_ok(sh, items=[(it["id"], 1)])["sale"]
        m = self.req("GET", f"/api/pos/sales/{sale['id']}", headers=self.vh)
        s = self.req("GET", f"/api/pos/sales/{sale['id']}", headers=sh)
        self.assertEqual((m.status, s.status), (200, 200))
        self.assertIn("payment_ref", m.json()["sale"])
        self.assertNotIn("payment_ref", s.json()["sale"])
        self.assertEqual(self.req("GET", f"/api/pos/sales/{UNKNOWN}", headers=sh).status, 404)
        self.assertEqual(self.req("GET", "/api/pos/sales/not%20an%20id", headers=sh).status, 404)


# =========================================================================== shared stock and races
class SharedStock(PosCase):
    def test_pos_and_online_buyers_draw_on_the_same_stock(self):
        ev = self.make_event(capacity=5)
        sh, _ = self.staff()
        self.assertEqual(self.checkout(ev, 3, "online@example.ro").status, 200)  # 3 held by an online buyer
        r = self.sell(sh, tickets=[(ev["id"], 3)])
        self.assertEqual((r.status, r.json()["error"]), (409, "sold_out"))
        self.assertEqual(self.sold(ev["id"]), 3)  # nothing leaked by the failed attempt
        self.assertEqual(self.sell(sh, tickets=[(ev["id"], 2)]).status, 201)
        self.assertEqual(self.sold(ev["id"]), 5)
        self.assertEqual(self.checkout(ev, 1, "late@example.ro").status, 409)  # and the online side sees POS sales
        self.clock.t += 700  # the online hold runs out: its tickets are free for the door again
        self.assertEqual(self.sell(sh, tickets=[(ev["id"], 3)]).status, 201)
        self.assertEqual(self.sold(ev["id"]), 5)

    def test_last_tickets_race_with_online_buyers(self):
        ev = self.make_event(capacity=6)
        sh, _ = self.staff()
        pos = [lambda: self.sell(sh, tickets=[(ev["id"], 1)]) for _ in range(6)]
        online = [lambda i=i: self.checkout(ev, 1, f"buyer{i}@example.ro", ip=f"10.1.0.{i}") for i in range(6)]
        out = run_parallel(pos + online)
        self.assertEqual([o for o in out if isinstance(o, BaseException)], [])
        pos_ok = [r for r in out[:6] if r.status == 201]
        online_ok = [r for r in out[6:] if r.status == 200]
        self.assertEqual(len(pos_ok) + len(online_ok), 6)  # exactly the six that exist, never seven
        for r in out:
            self.assertIn(r.status, (200, 201, 409), r.text)
            if r.status == 409:
                self.assertEqual(r.json()["error"], "sold_out")
        self.assertEqual(self.sold(ev["id"]), 6)
        issued = self.engine._conn().execute(
            "SELECT COUNT(*) FROM tickets t JOIN orders o ON o.id = t.order_id WHERE o.buyer_email LIKE 'pos-%'").fetchone()[0]
        self.assertEqual(issued, len(pos_ok))
        for r in pos_ok:
            self.assertEqual(len(r.json()["receipt"]["tickets"]), 1)
        self.assertEqual(self.count("SELECT COUNT(*) FROM pos_sales WHERE status = 'pending'"), 0)

    def test_item_stock_never_goes_negative_under_concurrency(self):
        it = self.item(stock=7)
        sessions = [self.staff(name=f"Casa {n}")[0] for n in range(4)]
        out = run_parallel([lambda n=n: self.sell(sessions[n % 4], items=[(it["id"], 1)]) for n in range(24)])
        self.assertEqual([o for o in out if isinstance(o, BaseException)], [])
        ok = [r for r in out if r.status == 201]
        self.assertEqual(len(ok), 7)
        for r in out:
            if r.status != 201:
                self.assertEqual((r.status, r.json()["error"]), (409, "out_of_stock"))
        self.assertEqual(self.stock(it["id"]), 0)
        self.assertEqual(self.count("SELECT COUNT(*) FROM pos_sales WHERE status = 'paid'"), 7)

    def test_mixed_quantities_never_oversell_an_item(self):
        it = self.item(stock=10)
        sh, _ = self.staff()
        qtys = [1, 2, 3] * 5
        out = run_parallel([lambda q=q: self.sell(sh, items=[(it["id"], q)]) for q in qtys])
        self.assertEqual([o for o in out if isinstance(o, BaseException)], [])
        sold = sum(q for q, r in zip(qtys, out) if r.status == 201)
        left = self.stock(it["id"])
        self.assertGreaterEqual(left, 0)
        self.assertEqual(sold + left, 10)
        self.assertLessEqual(sold, 10)

    def test_a_failed_ticket_part_gives_the_item_stock_back(self):
        ev = self.make_event(capacity=1)
        it = self.item(stock=3)
        sh, _ = self.staff()
        self.assertEqual(self.checkout(ev, 1).status, 200)  # the only ticket is held online
        r = self.sell(sh, tickets=[(ev["id"], 1)], items=[(it["id"], 2)])
        self.assertEqual((r.status, r.json()["error"]), (409, "sold_out"))
        self.assertEqual(self.stock(it["id"]), 3)
        self.assertEqual(self.count("SELECT COUNT(*) FROM pos_sales"), 0)

    def test_an_item_that_is_out_of_stock_leaves_the_tickets_alone(self):
        ev = self.make_event()
        it = self.item(stock=1)
        sh, _ = self.staff()
        r = self.sell(sh, tickets=[(ev["id"], 2)], items=[(it["id"], 2)])
        self.assertEqual((r.status, r.json()["error"]), (409, "out_of_stock"))
        self.assertEqual((self.stock(it["id"]), self.sold(ev["id"])), (1, 0))

    def test_untracked_items_have_no_stock_limit(self):
        it = self.item(stock=None)
        sh, _ = self.staff()
        self.sold_ok(sh, items=[(it["id"], 99)])
        self.sold_ok(sh, items=[(it["id"], 99)])
        self.assertIsNone(self.stock(it["id"]))


# =========================================================================== payment methods
class Payments(PosCase):
    def test_cash_is_off_by_default_and_on_with_the_flag(self):
        it = self.item(stock=5)
        sh, _ = self.staff()
        self.assertFalse(self.req("GET", "/api/pos/catalog", headers=sh).json()["methods"]["cash"])
        r = self.sell(sh, items=[(it["id"], 1)], method="cash")
        self.assertEqual((r.status, r.json()["error"]), (403, "cash_disabled"))
        self.assertEqual(r.json()["message"], i18n.RO["pos.err_cash_disabled"])
        en = self.sell(sh, items=[(it["id"], 1)], method="cash", path="/api/pos/sales?lang=en")
        self.assertEqual(en.json()["message"], i18n.EN["pos.err_cash_disabled"])
        self.assertNotEqual(i18n.RO["pos.err_cash_disabled"], i18n.EN["pos.err_cash_disabled"])
        self.assertEqual((self.stock(it["id"]), self.count("SELECT COUNT(*) FROM pos_sales")), (5, 0))
        for value in ("0", "true", "yes", "", " 2", "on"):  # only the exact value 1 turns it on
            self.app.env["KRONVENUE_POS_CASH"] = value
            self.assertEqual(self.sell(sh, items=[(it["id"], 1)], method="cash").status, 403, repr(value))
        self.enable_cash()
        self.assertTrue(self.req("GET", "/api/pos/catalog", headers=sh).json()["methods"]["cash"])
        data = self.sold_ok(sh, items=[(it["id"], 1)], method="cash")
        self.assertEqual((data["sale"]["method"], data["receipt"]["fiscal"]), ("cash", False))
        self.assertEqual(self.stock(it["id"]), 4)
        del self.app.env["KRONVENUE_POS_CASH"]  # read on every request: switching it off works at once
        self.assertEqual(self.sell(sh, items=[(it["id"], 1)], method="cash").status, 403)

    def test_cash_sells_tickets_through_the_engine_without_a_provider(self):
        self.enable_cash()
        self.app.provider = None
        ev = self.make_event()
        sh, _ = self.staff()
        data = self.sold_ok(sh, tickets=[(ev["id"], 2)], method="cash")
        self.assertEqual(len(data["receipt"]["tickets"]), 2)
        self.assertEqual(self.sold(ev["id"]), 2)

    def test_declined_card_releases_everything_at_once(self):
        ev = self.make_event(capacity=2)
        it = self.item(stock=4)
        sh, _ = self.staff()
        r = self.sell(sh, tickets=[(ev["id"], 2)], items=[(it["id"], 3)], test_card="decline")
        self.assertEqual((r.status, r.json()["error"]), (402, "card_declined"))
        self.assertEqual(r.json()["message"], i18n.RO["pos.err_card_declined"])
        self.assertEqual((self.stock(it["id"]), self.sold(ev["id"])), (4, 0))  # no 10-minute hold left behind
        self.assertEqual(self.count("SELECT COUNT(*) FROM pos_sales"), 0)
        self.assertEqual(self.sell(sh, tickets=[(ev["id"], 2)], items=[(it["id"], 3)]).status, 201)  # next customer

    def test_decline_is_only_a_test_switch(self):
        it = self.item()
        sh, _ = self.staff()
        self.app.env["KRONVENUE_ENV"] = "production"  # the fake provider only approves in test mode
        r = self.sell(sh, items=[(it["id"], 1)], test_card="decline")
        self.assertEqual((r.status, r.json()["error"]), (503, "payments_unavailable"))
        self.assertEqual(self.stock(it["id"]), 10)

    def test_card_needs_a_provider_that_can_approve(self):
        it = self.item()
        sh, _ = self.staff()
        self.app.provider = None
        self.assertEqual(self.sell(sh, items=[(it["id"], 1)]).status, 503)

        class NoTerminal(payments.PaymentProvider):
            name = "stripe"

            def create_checkout(self, order): return {}

            def verify_signature(self, headers, body): return False

            def parse_webhook(self, headers, body): return {}

        self.app.provider = NoTerminal()  # a real provider with no card-present hook: refuse, never fake a payment
        r = self.sell(sh, items=[(it["id"], 1)])
        self.assertEqual((r.status, r.json()["message"]), (503, i18n.RO["pos.err_card_unavailable"]))
        self.assertFalse(self.req("GET", "/api/pos/catalog", headers=sh).json()["methods"]["card"])
        self.assertEqual(self.stock(it["id"]), 10)

        class Terminal(NoTerminal):
            approve = True
            voided = []

            def pos_charge(self, sale):
                return {"approved": self.approve, "psp_ref": "TERM-1"}

            def pos_void(self, info):
                self.voided.append(info)

        term = Terminal()
        self.app.provider = term
        self.assertTrue(self.req("GET", "/api/pos/catalog", headers=sh).json()["methods"]["card"])
        sale = self.sold_ok(sh, items=[(it["id"], 1)])["sale"]
        self.assertEqual(self.req("GET", f"/api/pos/sales/{sale['id']}", headers=self.vh).json()["sale"]["payment_ref"], "TERM-1")
        term.approve = False
        self.assertEqual(self.sell(sh, items=[(it["id"], 1)]).status, 402)
        # approved, then the sale fails: the approval is voided and everything is undone
        term.approve = True
        ev = self.make_event()
        with mock.patch.object(self.engine, "confirm_paid", side_effect=EngineError("bad_input", "x")):
            self.assertEqual(self.sell(sh, tickets=[(ev["id"], 1)], items=[(it["id"], 1)]).status, 400)
        self.assertEqual(len(term.voided), 1)
        self.assertEqual((self.stock(it["id"]), self.sold(ev["id"])), (9, 0))


# =========================================================================== failures half way
class Compensation(PosCase):
    def test_unexpected_failure_undoes_the_whole_sale(self):
        ev = self.make_event()
        it = self.item(stock=5)
        sh, _ = self.staff()
        with mock.patch.object(self.engine, "confirm_paid", side_effect=RuntimeError("boom")):
            with self.assertLogs("kronvenue", level="ERROR"):
                r = self.sell(sh, tickets=[(ev["id"], 2)], items=[(it["id"], 2)])
        self.assertEqual(r.status, 500)
        self.assertEqual((self.stock(it["id"]), self.sold(ev["id"])), (5, 0))
        self.assertEqual(self.count("SELECT COUNT(*) FROM pos_sales"), 0)
        self.assertEqual(self.sell(sh, tickets=[(ev["id"], 2)], items=[(it["id"], 2)]).status, 201)

    def test_second_event_failing_refunds_the_first(self):
        a = self.make_event(title="A")
        b = self.make_event(title="B")
        sh, _ = self.staff()
        real = self.engine.confirm_paid
        calls = []

        def flaky(*args, **kw):
            calls.append(args[1])
            if len(calls) == 2:
                raise EngineError("bad_input", "second order failed")
            return real(*args, **kw)

        with mock.patch.object(self.engine, "confirm_paid", side_effect=flaky):
            r = self.sell(sh, tickets=[(a["id"], 1), (b["id"], 1)])
        self.assertEqual(r.status, 400)
        self.assertEqual((self.sold(a["id"]), self.sold(b["id"])), (0, 0))
        first = self.engine.get_order(calls[0])
        self.assertEqual(first["status"], "refunded")  # it had been confirmed: now voided, not left as a paid ghost
        self.assertTrue(all(t["void"] for t in self.engine._ticket_dicts(self.engine._conn(), calls[0])))

    def test_a_sale_stuck_in_pending_is_swept(self):
        ev = self.make_event()
        it = self.item(stock=5)
        sh, _ = self.staff()
        with mock.patch.object(Pos, "_abort", lambda *a, **k: None):  # the process "dies": no clean-up runs
            with mock.patch.object(self.engine, "confirm_paid", side_effect=RuntimeError("crash")):
                with self.assertLogs("kronvenue", level="ERROR"):
                    self.sell(sh, tickets=[(ev["id"], 2)], items=[(it["id"], 2)], idem="stuck-sale-001")
        self.assertEqual(self.count("SELECT COUNT(*) FROM pos_sales WHERE status = 'pending'"), 1)
        self.assertEqual((self.stock(it["id"]), self.sold(ev["id"])), (3, 2))
        again = self.sell(sh, tickets=[(ev["id"], 2)], items=[(it["id"], 2)], idem="stuck-sale-001")
        self.assertEqual((again.status, again.json()["error"]), (409, "in_progress"))  # in flight: not duplicated
        self.assertEqual(self.pos.sweep(force=True), 0)  # too young
        self.clock.t += 901
        self.assertEqual(self.pos.sweep(force=True), 1)
        self.assertEqual((self.stock(it["id"]), self.sold(ev["id"])), (5, 0))
        self.assertEqual(self.count("SELECT COUNT(*) FROM pos_sales"), 0)
        self.assertEqual(self.sell(sh, tickets=[(ev["id"], 2)], items=[(it["id"], 2)], idem="stuck-sale-001").status, 201)


# =========================================================================== refunds
class Refunds(PosCase):
    def make_sale(self, **kw):
        ev = kw.get("ev") or self.make_event(capacity=10)
        it = kw.get("it") or self.item(stock=5)
        sh, dev = self.staff()
        data = self.sold_ok(sh, tickets=[(ev["id"], 2)], items=[(it["id"], 3)])
        return ev, it, sh, dev, data

    def test_refund_voids_tickets_restores_stock_and_repeats_safely(self):
        ev, it, sh, dev, data = self.make_sale()
        sale = data["sale"]
        tokens = [t["token"] for t in data["receipt"]["tickets"]]
        self.assertEqual((self.stock(it["id"]), self.sold(ev["id"])), (2, 2))
        r = self.req("POST", f"/api/pos/sales/{sale['id']}/refund", headers=self.vh)
        self.assertEqual((r.status, r.json()["sale"]["status"]), (200, "refunded"))
        self.assertIsNotNone(r.json()["sale"]["refunded_at"])
        self.assertEqual((self.stock(it["id"]), self.sold(ev["id"])), (5, 0))  # item stock and seats are back
        auth = self.door(ev)
        for tok in tokens:
            self.assertEqual(self.scan(auth, tok), "void")  # the scanner rejects the refunded tickets
        self.assertEqual(self.engine.get_order(sale["lines"][0]["orders"][0]["order_id"])["status"], "refunded")
        again = self.req("POST", f"/api/pos/sales/{sale['id']}/refund", headers=self.vh)
        self.assertEqual(again.status, 200)
        self.assertEqual((self.stock(it["id"]), self.sold(ev["id"])), (5, 0))  # not restored twice
        self.assertEqual(r.json()["receipt"]["tickets"], [])  # a refunded sale has no usable tickets
        dash = self.req("GET", "/api/venues/me/dashboard", headers=self.vh).json()
        row = [e for e in dash["events"] if e["event"]["id"] == ev["id"]][0]
        self.assertEqual((row["sold"], row["gross_bani"], row["commission_bani"]), (0, 0, 0))
        # the freed tickets can be sold again, online or at the door
        self.assertEqual(self.checkout(ev, 10, "again@example.ro").status, 200)

    def test_a_ticket_already_scanned_keeps_its_seat(self):
        ev, it, sh, dev, data = self.make_sale()
        tokens = [t["token"] for t in data["receipt"]["tickets"]]
        auth = self.door(ev)
        self.assertEqual(self.scan(auth, tokens[0]), "accepted")  # one person is already inside
        self.req("POST", f"/api/pos/sales/{data['sale']['id']}/refund", headers=self.vh)
        self.assertEqual(self.sold(ev["id"]), 1)  # only the unused place returns
        self.assertEqual(self.scan(auth, tokens[1]), "void")

    def test_refund_is_for_the_venue_only(self):
        ev, it, sh, dev, data = self.make_sale()
        sid = data["sale"]["id"]
        self.assertEqual(self.req("POST", f"/api/pos/sales/{sid}/refund", headers=sh).status, 401)  # staff session
        self.assertEqual(self.req("POST", f"/api/pos/sales/{sid}/refund").status, 401)
        other = self.venue()
        r = self.req("POST", f"/api/pos/sales/{sid}/refund", headers={"X-Venue-Key": other})
        self.assertEqual(r.status, 404)
        self.assertEqual(self.req("POST", f"/api/pos/sales/{UNKNOWN}/refund", headers=self.vh).status, 404)
        self.assertEqual((self.stock(it["id"]), self.sold(ev["id"])), (2, 2))  # nothing moved
        status = self.pos.conn().execute("SELECT status FROM pos_sales WHERE id = ?", (sid,)).fetchone()[0]
        self.assertEqual(status, "paid")

    def test_concurrent_refunds_restore_the_stock_once(self):
        ev, it, sh, dev, data = self.make_sale()
        sid = data["sale"]["id"]
        out = run_parallel([lambda: self.req("POST", f"/api/pos/sales/{sid}/refund", headers=self.vh) for _ in range(6)])
        self.assertEqual([o for o in out if isinstance(o, BaseException)], [])
        self.assertEqual({r.status for r in out}, {200})
        self.assertEqual((self.stock(it["id"]), self.sold(ev["id"])), (5, 0))

    def test_refund_does_not_touch_other_sales(self):
        it = self.item(stock=10)
        sh, _ = self.staff()
        a = self.sold_ok(sh, items=[(it["id"], 3)])["sale"]
        b = self.sold_ok(sh, items=[(it["id"], 2)])["sale"]
        self.req("POST", f"/api/pos/sales/{a['id']}/refund", headers=self.vh)
        self.assertEqual(self.stock(it["id"]), 10 - 2)
        self.assertEqual(self.req("GET", f"/api/pos/sales/{b['id']}", headers=sh).json()["sale"]["status"], "paid")

    def test_refunded_stock_returns_even_if_the_item_was_deactivated(self):
        it = self.item(stock=5)
        sh, _ = self.staff()
        sale = self.sold_ok(sh, items=[(it["id"], 2)])["sale"]
        self.req("DELETE", f"/api/pos/items/{it['id']}", headers=self.vh)
        self.req("POST", f"/api/pos/sales/{sale['id']}/refund", headers=self.vh)
        self.assertEqual(self.stock(it["id"]), 5)


# =========================================================================== shift reports
class Reports(PosCase):
    def build(self):
        self.ev = self.make_event(price=3000, capacity=50)
        self.pop = self.item(name="Popcorn", category="concession", price_bani=1250, vat_rate_bps=1100, stock=20)
        self.shirt = self.item(name="Tricou", category="merch", price_bani=8000, vat_rate_bps=1900, stock=5)
        self.enable_cash()
        self.sh_a, self.dev_a = self.staff(name="A")
        self.sh_b, self.dev_b = self.staff(name="B")
        self.s1 = self.sold_ok(self.sh_a, tickets=[(self.ev["id"], 2)], items=[(self.pop["id"], 2)])["sale"]
        self.s2 = self.sold_ok(self.sh_a, items=[(self.shirt["id"], 1)], method="cash")["sale"]
        self.s3 = self.sold_ok(self.sh_a, tickets=[(self.ev["id"], 1)])["sale"]
        self.s4 = self.sold_ok(self.sh_b, items=[(self.shirt["id"], 1), (self.pop["id"], 1)])["sale"]
        self.req("POST", f"/api/pos/sales/{self.s3['id']}/refund", headers=self.vh)

    def test_device_report_totals(self):
        self.build()
        r = self.req("GET", f"/api/pos/devices/{self.dev_a['id']}/shift-report", headers=self.vh)
        self.assertEqual(r.status, 200, r.text)
        d = r.json()
        self.assertEqual(d["from"], "2030-03-09T22:00:00.000000Z")  # the Romanian day that contains "now"
        self.assertEqual(d["to"], "2030-03-10T22:00:00.000000Z")
        self.assertEqual(d["device"]["name"], "A")
        self.assertEqual(d["sales"], {"count": 2, "total_bani": 8500 + 8000})
        self.assertEqual(d["refunded"], {"count": 1, "total_bani": 3000})  # reported apart, not in the totals
        self.assertEqual(d["by_method"], {"card": {"sales": 1, "total_bani": 8500}, "cash": {"sales": 1, "total_bani": 8000}})
        self.assertEqual(d["by_category"], {"ticket": {"units": 2, "total_bani": 6000},
                                            "merch": {"units": 1, "total_bani": 8000},
                                            "concession": {"units": 2, "total_bani": 2500}})
        self.assertEqual((d["tickets_sold"], d["items_sold"]), (2, 3))
        self.assertEqual(d["by_vat_rate"], [{"vat_rate_bps": 1100, "gross_bani": 2500, "vat_bani": 248},
                                            {"vat_rate_bps": 1900, "gross_bani": 8000, "vat_bani": 1277}])
        self.assertEqual([(i["name"], i["qty"], i["total_bani"]) for i in d["items"]],
                         [("Popcorn", 2, 2500), ("Tricou", 1, 8000)])
        b = self.req("GET", f"/api/pos/devices/{self.dev_b['id']}/shift-report", headers=self.vh).json()
        self.assertEqual((b["sales"]["count"], b["sales"]["total_bani"], b["tickets_sold"], b["items_sold"]),
                         (1, 9250, 0, 2))
        self.assertEqual(b["refunded"]["count"], 0)

    def test_staff_sees_only_their_own_device(self):
        self.build()
        a = self.req("GET", "/api/pos/shift", headers=self.sh_a).json()
        b = self.req("GET", "/api/pos/shift", headers=self.sh_b).json()
        self.assertEqual((a["sales"]["total_bani"], b["sales"]["total_bani"]), (16500, 9250))
        self.assertEqual(sorted(r["status"] for r in a["recent"]), ["paid", "paid", "refunded"])
        self.assertEqual({r["id"] for r in a["recent"]}, {self.s1["id"], self.s2["id"], self.s3["id"]})
        self.assertEqual({r["id"] for r in b["recent"]}, {self.s4["id"]})
        manager = self.req("GET", f"/api/pos/devices/{self.dev_a['id']}/shift-report", headers=self.vh).json()
        for k in ("sales", "refunded", "by_method", "by_category", "tickets_sold", "items_sold", "by_vat_rate"):
            self.assertEqual(a[k], manager[k], k)

    def test_time_window(self):
        self.build()
        path = f"/api/pos/devices/{self.dev_a['id']}/shift-report"
        tomorrow = self.req("GET", f"{path}?from=2030-03-11T00:00:00Z", headers=self.vh).json()
        self.assertEqual(tomorrow["sales"]["count"], 0)
        end_exclusive = self.req("GET", f"{path}?from=2030-03-10T00:00:00Z&to=2030-03-10T12:00:00Z", headers=self.vh).json()
        self.assertEqual(end_exclusive["sales"]["count"], 0)
        whole = self.req("GET", f"{path}?from=2030-03-10T00:00:00Z&to=2030-03-10T12:00:00.5Z", headers=self.vh).json()
        self.assertEqual(whole["sales"]["count"], 2)
        for bad in ("from=garbage", "to=2030-13-45", "from=" + "9" * 40):
            r = self.req("GET", f"{path}?{bad}", headers=self.vh)
            self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"), bad)

    def test_manager_sales_list_filters(self):
        self.build()
        everything = self.req("GET", "/api/pos/sales", headers=self.vh).json()
        self.assertEqual(everything["count"], 4)
        by_dev = self.req("GET", f"/api/pos/sales?device_id={self.dev_b['id']}", headers=self.vh).json()
        self.assertEqual([s["id"] for s in by_dev["sales"]], [self.s4["id"]])
        refunded = self.req("GET", "/api/pos/sales?status=refunded", headers=self.vh).json()
        self.assertEqual([s["id"] for s in refunded["sales"]], [self.s3["id"]])
        page = self.req("GET", "/api/pos/sales?limit=2&offset=3", headers=self.vh).json()
        self.assertEqual((len(page["sales"]), page["count"]), (1, 4))
        for bad in ("status=weird", "limit=0", "limit=201", "limit=x", "offset=-1"):
            self.assertEqual(self.req("GET", f"/api/pos/sales?{bad}", headers=self.vh).status, 400, bad)

    def test_empty_shift_has_a_stable_shape(self):
        sh, dev = self.staff()
        d = self.req("GET", "/api/pos/shift", headers=sh).json()
        self.assertEqual(d["sales"], {"count": 0, "total_bani": 0})
        self.assertEqual(set(d["by_method"]), {"card", "cash"})
        self.assertEqual(set(d["by_category"]), {"ticket", "merch", "concession"})
        self.assertEqual((d["tickets_sold"], d["items_sold"], d["recent"]), (0, 0, []))


# =========================================================================== catalog for the picker
class Catalog(PosCase):
    def test_todays_events_and_active_items_only(self):
        self.make_event(title="Today evening", starts="2030-03-10T17:00:00+00:00")
        self.make_event(title="Late edge", starts="2030-03-10T21:59:00+00:00")        # 23:59 Romanian time
        self.make_event(title="After midnight", starts="2030-03-10T22:01:00+00:00")    # 00:01 tomorrow
        self.make_event(title="Tomorrow", starts="2030-03-11T17:00:00+00:00")
        self.make_event(title="Private", starts="2030-03-10T18:00:00+00:00", vis="private")
        self.make_event(title="Draft", starts="2030-03-10T18:00:00+00:00", publish=False)
        other = self.venue()
        self.make_event(other, title="Other venue", starts="2030-03-10T18:00:00+00:00")
        live = self.item(name="Live")
        gone = self.item(name="Gone")
        self.req("DELETE", f"/api/pos/items/{gone['id']}", headers=self.vh)
        sh, dev = self.staff()
        cat = self.req("GET", "/api/pos/catalog", headers=sh).json()
        self.assertEqual([e["title"] for e in cat["events"]], ["Today evening", "Late edge"])
        self.assertEqual([i["id"] for i in cat["items"]], [live["id"]])
        self.assertEqual(cat["venue"]["id"], self.vid)
        self.assertEqual(cat["device"]["id"], dev["id"])
        self.assertTrue(cat["methods"]["card"] and cat["methods"]["test_mode"])
        self.assertEqual(set(cat["events"][0]), {"id", "title", "starts_at", "price_bani", "capacity", "remaining"})
        self.assertNotIn("created_at", cat["items"][0])


# =========================================================================== cross-venue access
class Isolation(PosCase):
    def setUp(self):
        super().setUp()
        self.other_key = self.venue()
        self.other_h = {"X-Venue-Key": self.other_key}
        self.other_vid = self.venue_id(self.other_key)

    def test_one_venue_cannot_touch_anothers_items(self):
        it = self.item(stock=4)
        for method, body in (("GET", None), ("PUT", {"price_bani": 1}), ("PATCH", {"name": "pwned"}),
                             ("DELETE", None)):
            r = self.req(method, f"/api/pos/items/{it['id']}", headers=self.other_h, body=body)
            self.assertEqual((r.status, r.json()["error"]), (404, "not_found"), method)
        row = self.pos.conn().execute("SELECT * FROM pos_items WHERE id = ?", (it["id"],)).fetchone()
        self.assertEqual((row["name"], row["price_bani"], row["active"], row["stock"]), ("Popcorn", 1250, 1, 4))
        self.assertEqual(self.req("GET", "/api/pos/items", headers=self.other_h).json()["items"], [])
        r = self.req("PATCH", f"/api/pos/items/{it['id']}", headers=self.other_h, body={"stock_delta": 100})
        self.assertEqual(r.status, 404)
        self.assertEqual(self.stock(it["id"]), 4)

    def test_one_venue_cannot_touch_anothers_devices_or_sales(self):
        it = self.item(stock=5)
        sh, dev = self.staff()
        sale = self.sold_ok(sh, items=[(it["id"], 1)])["sale"]
        for method, path in (("POST", f"/api/pos/devices/{dev['id']}/code"), ("DELETE", f"/api/pos/devices/{dev['id']}"),
                             ("GET", f"/api/pos/devices/{dev['id']}/shift-report"),
                             ("GET", f"/api/pos/sales/{sale['id']}"), ("POST", f"/api/pos/sales/{sale['id']}/refund")):
            r = self.req(method, path, headers=self.other_h)
            self.assertEqual((r.status, r.json()["error"]), (404, "not_found"), path)
        self.assertEqual(self.req("GET", "/api/pos/devices", headers=self.other_h).json()["devices"], [])
        self.assertEqual(self.req("GET", "/api/pos/sales", headers=self.other_h).json()["count"], 0)
        self.assertEqual(self.req("GET", f"/api/pos/sales?device_id={dev['id']}", headers=self.other_h).json()["sales"], [])
        # still working for its owner, nothing was changed
        self.assertEqual(self.req("GET", "/api/pos/catalog", headers=sh).status, 200)
        self.assertEqual(self.req("GET", f"/api/pos/sales/{sale['id']}", headers=self.vh).json()["sale"]["status"], "paid")

    def test_a_device_code_works_only_for_its_own_venue(self):
        dev = self.device()
        r = self.req("POST", "/api/pos/login", body={"venue_id": self.other_vid, "device_code": dev["code"]})
        self.assertEqual(r.status, 403)
        theirs = self.device(self.other_key, "Theirs")
        self.assertEqual(self.login(theirs)["Authorization"][:7], "Bearer ")

    def test_staff_cannot_sell_or_read_another_venues_things(self):
        mine_item = self.item(stock=5)
        mine_event = self.make_event()
        theirs_item = self.item(self.other_key, name="Theirs", stock=5)
        theirs_event = self.make_event(self.other_key, title="Theirs")
        sh, _ = self.staff()
        their_sh, _ = self.staff(self.other_key)
        r = self.sell(sh, items=[(theirs_item["id"], 1)])
        self.assertEqual((r.status, r.json()["error"]), (404, "not_found"))
        self.assertEqual(self.sell(sh, tickets=[(theirs_event["id"], 1)]).status, 404)
        self.assertEqual(self.sell(their_sh, items=[(mine_item["id"], 1)]).status, 404)
        self.assertEqual(self.sell(their_sh, tickets=[(mine_event["id"], 1)]).status, 404)
        self.assertEqual((self.stock(theirs_item["id"]), self.stock(mine_item["id"])), (5, 5))
        self.assertEqual((self.sold(theirs_event["id"]), self.sold(mine_event["id"])), (0, 0))
        mine_sale = self.sold_ok(sh, items=[(mine_item["id"], 1)])["sale"]
        self.assertEqual(self.req("GET", f"/api/pos/sales/{mine_sale['id']}", headers=their_sh).status, 404)
        cat = self.req("GET", "/api/pos/catalog", headers=their_sh).json()
        self.assertEqual([i["name"] for i in cat["items"]], ["Theirs"])
        # a cart mixing both venues' things sells nothing
        r = self.sell(sh, items=[(mine_item["id"], 1), (theirs_item["id"], 1)])
        self.assertEqual(r.status, 404)
        self.assertEqual(self.stock(mine_item["id"]), 4)

    def test_replay_key_of_another_device_is_not_a_replay(self):
        it = self.item(stock=5)
        sh, _ = self.staff()
        their_sh, _ = self.staff(self.other_key)
        first = self.sold_ok(sh, items=[(it["id"], 1)], idem="shared-key-0001")["sale"]
        r = self.sell(their_sh, items=[(it["id"], 1)], idem="shared-key-0001")
        self.assertEqual(r.status, 404)  # its own item lookup fails: it never sees the first device's sale
        self.assertNotIn(first["id"], r.text)


# =========================================================================== engine.void_order (the one engine addition)
class VoidOrder(EngineCase):
    def paid(self, vid, ev, qty=2, tag="a"):
        o = self.eng.reserve(ev["id"], f"{tag}@example.ro", qty, f"idem-{tag}-0001")
        self.eng.confirm_paid(f"evt-{tag}", o["id"], f"ref-{tag}")
        return self.eng.get_order(o["id"])

    def test_paid_order_is_refunded_its_tickets_voided_and_places_returned(self):
        vid = self.venue()
        ev = self.event(vid, capacity=5)
        order = self.paid(vid, ev, 3)
        door = self.eng.set_door_code(ev["id"])
        self.eng.scanner_login(ev["id"], door)
        got = self.eng.void_order(vid, order["id"])
        self.assertEqual(got, {"order_id": order["id"], "status": "refunded", "seats_returned": 3})
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 0)
        after = self.eng.get_order(order["id"])
        self.assertEqual(after["status"], "refunded")
        for t in order["tickets"]:
            self.assertEqual(self.eng.scan(ev["id"], t["token"], "d1", "2030-03-10T12:00:01Z")["result"], "void")
        self.assertEqual(self.eng.void_order(vid, order["id"])["seats_returned"], 0)  # repeating changes nothing
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 0)
        self.assertEqual(self.code(lambda: self.eng.confirm_paid("evt-other", order["id"], "ref-other")), "bad_input")
        self.assertEqual(self.eng.venue_dashboard(vid)["events"][0]["gross_bani"], 0)
        self.assertEqual(self.eng.reserve(ev["id"], "again@example.ro", 5, "idem-again-001")["qty"], 5)  # places are free

    def test_places_of_scanned_tickets_stay_taken(self):
        vid = self.venue()
        ev = self.event(vid, capacity=5)
        order = self.paid(vid, ev, 2)
        self.assertEqual(self.eng.scan(ev["id"], order["tickets"][0]["token"], "d1", "2030-03-10T12:00:01Z")["result"], "accepted")
        self.assertEqual(self.eng.void_order(vid, order["id"])["seats_returned"], 1)
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 1)

    def test_unpaid_order_is_released(self):
        vid = self.venue()
        ev = self.event(vid, capacity=5)
        o = self.eng.reserve(ev["id"], "p@example.ro", 4, "idem-pending-01")
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 4)
        self.assertEqual(self.eng.void_order(vid, o["id"]),
                         {"order_id": o["id"], "status": "expired", "seats_returned": 4})
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 0)
        self.assertEqual(self.eng.void_order(vid, o["id"])["seats_returned"], 0)
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 0)

    def test_another_venue_or_unknown_order_is_not_found(self):
        vid, other = self.venue(), self.venue()
        ev = self.event(vid, capacity=5)
        order = self.paid(vid, ev, 1)
        self.assertEqual(self.code(lambda: self.eng.void_order(other, order["id"])), "not_found")
        self.assertEqual(self.code(lambda: self.eng.void_order(vid, UNKNOWN)), "not_found")
        self.assertEqual(self.eng.get_order(order["id"])["status"], "paid")
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 1)

    def test_an_order_owed_a_refund_cannot_be_voided_here(self):
        vid = self.venue()
        ev = self.event(vid, capacity=5)
        o = self.eng.reserve(ev["id"], "r@example.ro", 1, "idem-owed-0001")
        self.eng._conn().execute("UPDATE orders SET status = 'refund_due' WHERE id = ?", (o["id"],))
        self.assertEqual(self.code(lambda: self.eng.void_order(vid, o["id"])), "bad_input")


# =========================================================================== page and strings
class Page(PosCase):
    def test_page_renders_in_both_languages(self):
        r = self.req("GET", "/pos")
        self.assertEqual((r.status, r.headers["location"]), (301, "/pos/"))
        for lang in ("ro", "en"):
            r = self.req("GET", f"/pos/?lang={lang}")
            self.assertEqual(r.status, 200)
            markup = r.text
            self.assertIn(f'<html lang="{lang}">', markup)
            self.assertIn("text/html", r.headers["content-type"])
            self.assertIn("noindex", r.headers["x-robots-tag"])
            self.assertIn("script-src 'self'", r.headers["content-security-policy"])
            for key in (k for k in i18n.RO if k.startswith("pos.")):
                self.assertNotIn(key, markup, f"raw key {key} in {lang}")
            self.assertNotIn("{{", markup)
            self.assertIn("Nu este bon fiscal", markup)  # the label carries both languages in either page language
            self.assertIn("Not a fiscal receipt", markup)
            self.assertIn(i18n.tr(lang, "pos.receipt_note"), markup)
            self.assertIsNone(re.search(r"<script(?![^>]*\bsrc=)", markup), "inline script")
            self.assertNotIn(' style="', markup)
            self.assertIsNone(re.search(r"\son[a-z]+\s*=", markup), "inline event handler")
        ro = self.req("GET", "/pos/?lang=ro").text
        en = self.req("GET", "/pos/?lang=en").text
        self.assertIn(i18n.RO["pos.login_h"], ro)
        self.assertIn(i18n.EN["pos.login_h"], en)
        self.assertEqual(self.req("GET", "/pos/index.html").status, 200)
        self.assertNotIn("{{", self.req("GET", "/pos/index.html").text)

    def test_language_follows_cookie_and_header_like_other_pages(self):
        self.assertIn('<html lang="en">', self.req("GET", "/pos/", headers={"Cookie": "kv_lang=en"}).text)
        self.assertIn('<html lang="en">', self.req("GET", "/pos/", headers={"Accept-Language": "en-GB"}).text)
        self.assertIn('<html lang="ro">', self.req("GET", "/pos/").text)
        self.assertIn('id="lang-toggle"', self.req("GET", "/pos/").text)

    def test_static_files_and_traversal(self):
        js = self.req("GET", "/pos/pos.js")
        css = self.req("GET", "/pos/pos.css")
        self.assertEqual((js.status, css.status), (200, 200))
        self.assertIn("javascript", js.headers["content-type"])
        self.assertIn("text/css", css.headers["content-type"])
        for path in ("/pos/../engine.py", "/pos/..%2fengine.py", "/pos/.hidden", "/pos/nope.js", "/pos/%2e%2e/api.py",
                     "/pos/sub/../../db.py"):
            self.assertEqual(self.req("GET", path).status, 404, path)

    def test_the_javascript_never_builds_markup_from_strings(self):
        src = (POS_WEB / "pos.js").read_text(encoding="utf-8")
        for bad in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function",
                    "javascript:", "setAttribute('on", 'setAttribute("on', "setAttribute('style", ".style."):
            self.assertNotIn(bad, src, bad)
        html = (POS_WEB / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("style=", html)
        self.assertIsNone(re.search(r"<script(?![^>]*\bsrc=)", html))

    def test_every_element_the_script_looks_up_exists_in_the_page(self):
        js = (POS_WEB / "pos.js").read_text(encoding="utf-8")
        html = (POS_WEB / "index.html").read_text(encoding="utf-8")
        have = set(re.findall(r'\bid="([^"]+)"', html))
        want = set(re.findall(r"\$\('([a-z0-9-]+)'\)", js))
        for prefix, endings in (("screen-", ("login", "sale", "pay", "receipt", "shift")),
                                ("tab-", ("ticket", "merch", "concession"))):
            self.assertIn(f"$('{prefix}' +", js)
            want |= {prefix + e for e in endings}
        self.assertEqual(sorted(want - have), [], "ids used by pos.js but missing from index.html")
        self.assertEqual(len(re.findall(r'\bid="([^"]+)"', html)), len(have), "duplicate ids in index.html")
        for sel in re.findall(r"querySelectorAll\('\.([a-z-]+)'\)", js):  # '.tab' and '.method' must match something
            self.assertRegex(html, rf'class="[^"]*\b{sel}\b', sel)
        for attr in re.findall(r"getAttribute\('(data-[a-z]+)'\)", js):
            self.assertIn(attr + "=", html, attr)

    def test_page_scripts_are_allowed_by_the_csp(self):
        csp = self.req("GET", "/pos/").headers["content-security-policy"]
        html = (POS_WEB / "index.html").read_text(encoding="utf-8")
        for src in re.findall(r'<script[^>]*\bsrc="([^"]+)"', html):
            self.assertTrue(src.startswith("/") or src in csp, f"{src} would be blocked by the CSP")


class Strings(unittest.TestCase):
    def pos_keys(self, table):
        return {k for k in table if k.startswith("pos.")}

    def test_every_key_exists_in_both_languages_with_the_same_placeholders(self):
        self.assertTrue(self.pos_keys(i18n.RO))
        self.assertEqual(self.pos_keys(i18n.RO), self.pos_keys(i18n.EN))
        self.assertEqual(i18n.missing_keys(), {"ro_only": [], "en_only": []})
        ph = re.compile(r"\{(\w+)\}")
        for key in self.pos_keys(i18n.RO):
            ro, en = i18n.RO[key], i18n.EN[key]
            self.assertTrue(ro.strip() and en.strip(), key)
            self.assertEqual(sorted(ph.findall(ro)), sorted(ph.findall(en)), key)
        for key in ("pos.err_cash_disabled", "pos.receipt_note", "pos.err_card_declined", "pos.err_login",
                    "pos.err_event_private"):
            self.assertNotEqual(i18n.RO[key], i18n.EN[key], key)

    def test_the_label_names_both_languages_and_the_note_says_who_issues_the_fiscal_receipt(self):
        for lang in ("ro", "en"):
            label = i18n.tr(lang, "pos.receipt_label")
            self.assertIn("Nu este bon fiscal", label)
            self.assertIn("Not a fiscal receipt", label)
        self.assertIn("casa de marcat", i18n.RO["pos.receipt_note"])
        self.assertIn("cash register", i18n.EN["pos.receipt_note"])

    def test_every_key_the_code_uses_exists_and_none_is_dead(self):
        py = (ROOT / "kronvenue" / "ext_pos.py").read_text(encoding="utf-8")
        js = (POS_WEB / "pos.js").read_text(encoding="utf-8")
        html = (POS_WEB / "index.html").read_text(encoding="utf-8")
        used = set(re.findall(r'"(pos\.[a-z0-9_]+)"', py)) | set(re.findall(r"'(pos\.[a-z0-9_]+)'", js)) \
            | set(re.findall(r"\{\{(pos\.[a-z0-9_]+)\}\}", html))
        # keys the script builds at run time ('pos.method_' + 'card'): check every value it can build
        prefixes = {"pos.method_": ("card", "cash"), "pos.cat_": ("ticket", "merch", "concession")}
        for prefix, endings in prefixes.items():
            self.assertIn(f"'{prefix}'", js)
            used.discard(prefix)
            used |= {prefix + e for e in endings}
        for key in used:
            self.assertIn(key, i18n.RO, f"missing string {key}")
        for key in self.pos_keys(i18n.RO):
            dynamic = key in used and key.startswith(tuple(prefixes))
            in_py = len(re.findall(rf'"{re.escape(key)}"', py)) >= 3  # RO table + EN table + at least one use
            in_web = f"'{key}'" in js or f"{{{{{key}}}}}" in html
            self.assertTrue(in_py or in_web or dynamic, f"unused string {key}")
        # every JS key from the shared table (common.js / i18n.js) exists too
        for key in set(re.findall(r"\bt\('((?:js|common|lang)\.[a-z0-9_]+)'", js)):
            self.assertIn(key, i18n.RO, key)

    def test_api_errors_come_in_the_requested_language(self):
        # the error texts for the main refusals are not raw keys and differ by language
        self.assertEqual(i18n.tr("en", "pos.err_out_of_stock", name="Popcorn"), "Not enough stock: Popcorn.")
        self.assertEqual(i18n.tr("ro", "pos.err_sold_out", title="Concert"), "Nu mai sunt bilete: Concert.")


class ErrorTexts(PosCase):
    def test_refusals_are_translated(self):
        sh, _ = self.staff()
        it = self.item(stock=1)
        cases = [
            (self.sell(sh, items=[(it["id"], 2)], path="/api/pos/sales?lang=en"), "pos.err_out_of_stock", {"name": "Popcorn"}),
            (self.req("GET", f"/api/pos/items/{UNKNOWN}?lang=en", headers=self.vh), "pos.err_nf_item", {}),
            (self.req("GET", f"/api/pos/sales/{UNKNOWN}?lang=en", headers=self.vh), "pos.err_nf_sale", {}),
            (self.req("POST", "/api/pos/login?lang=en", body={"venue_id": self.vid, "device_code": "111111"}), "pos.err_login", {}),
            (self.req("GET", "/api/pos/sales?limit=0&lang=en", headers=self.vh), "pos.v_range", {"lo": 1, "hi": 200}),
            (self.sell(sh, path="/api/pos/sales?lang=en"), "pos.err_empty_cart", {}),
        ]
        for r, key, params in cases:
            self.assertEqual(r.json()["message"], i18n.tr("en", key, **params), key)
        r = self.sell(sh, items=[(it["id"], 2)], path="/api/pos/sales?lang=ro")
        self.assertEqual(r.json()["message"], i18n.tr("ro", "pos.err_out_of_stock", name="Popcorn"))


if __name__ == "__main__":
    unittest.main()
