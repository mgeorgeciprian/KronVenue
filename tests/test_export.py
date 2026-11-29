"""The accountant's export (kronvenue/accounting.py): the admin's invoice basis per venue and list of every sale and
refund, and the venue's own export from its Dashboard (kronvenue/ext_export.py). Online sales, a refund, a door sale with
an item, the Brand plan, Romanian month boundaries, months that never change, CSV safety and access."""
import csv
import io
import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_pos import PosCase  # noqa: E402
from kronvenue import accounting, admin_auth, whitelabel  # noqa: E402

OWNER = "owner@example.ro"


def parse(body: bytes) -> list[dict]:
    text = body.decode("utf-8")
    assert text.startswith("﻿"), "a BOM, so Excel reads UTF-8"
    return list(csv.DictReader(io.StringIO(text[1:]), delimiter=";"))


class ExportCase(PosCase):
    def setUp(self):
        super().setUp()
        self.make_event(title="Trial one")
        self.make_event(title="Trial two")                       # the free-trial events are used up
        self.ev = self.make_event(title="Concert", price=3000)
        self.paid = [self.pay_online(self.ev, qty=2, email=f"fan{i}@example.ro") for i in range(2)]
        self.conn = admin_auth.open_db(self.engine.db_path, write=True)
        admin_auth.create_user(self.conn, OWNER, "superuser", self.clock.t)
        self.tok, _ = admin_auth.create_token(self.conn, email=OWNER, name="Contabil", scopes=["usage:read"],
                                              expires_days=30, ips=None, now=self.clock.t)

    def tearDown(self):
        self.conn.close()
        c = getattr(self.app.admin_gate._local, "conn", None)
        if c is not None:
            c.close()
        super().tearDown()

    def pay_online(self, ev, qty, email):
        r = self.checkout(ev, qty=qty, email=email)
        oid = r.json()["order_id"]
        self.assertEqual(self.req("POST", f"/api/test-payments/{oid}/complete").status, 200)
        return oid

    def admin(self, kind, month="2030-03"):
        r = self.req("GET", f"/api/admin/v1/export/{kind}.csv?month={month}", headers={"Authorization": f"Bearer {self.tok}"})
        self.assertEqual(r.status, 200, r.text)
        self.assertTrue(r.headers["content-type"].startswith("text/csv"))
        self.assertIn(f"{month}.csv", r.headers["content-disposition"])
        return r

    def venue_export(self, kind, month="2030-03", key=None):
        return self.req("GET", f"/api/venues/me/export/{kind}.csv?month={month}", headers={"X-Venue-Key": key or self.key})

    def refund_first(self):
        ref = self.req("GET", f"/api/events/{self.ev['id']}/orders", headers=self.vh).json()["orders"][0]["ref"]
        self.assertEqual(self.req("POST", f"/api/events/{self.ev['id']}/orders/{ref}/refund", headers=self.vh).status, 200)

    def door_sale(self):
        item = self.item()
        staff, _ = self.staff()
        r = self.req("POST", "/api/pos/sales", headers=staff, body={
            "idempotency_key": "door-sale-0001", "method": "card", "tickets": [{"event_id": self.ev["id"], "qty": 1}],
            "items": [{"item_id": item["id"], "qty": 2}]})
        self.assertEqual(r.status, 201, r.text)
        return r.json()


class InvoiceBasis(ExportCase):
    def test_one_row_per_venue_with_online_door_refunds_and_brand(self):
        self.refund_first()
        self.door_sale()
        whitelabel.grant(self.engine.db_path, self.vid, 1, on=date(2030, 3, 10))
        (row,) = [r for r in parse(self.admin("invoices").body) if r["CUI"]]
        one = self.engine.get_order(self.paid[1])
        fee, comm = one["buyer_fee_bani"], one["commission_bani"]
        self.assertGreater(comm, 0, "a standard event earns commission")

        def ron(bani):
            return accounting._cell(bani, True)
        self.assertEqual((row["Comenzi online"], row["Bilete online"]), ("2", "4"))
        self.assertEqual(row["Valoare comenzi online (RON)"], "120,00")
        self.assertEqual(row["Taxe de procesare (RON)"], ron(2 * fee))
        self.assertEqual(row["Comision online (RON)"], ron(2 * comm))
        self.assertEqual(row["Stornare taxe de procesare (RON)"], ron(-fee), "policy A: the fee goes back")
        self.assertEqual(row["Stornare comision online (RON)"], ron(-comm))
        door = [o for o in self.engine.online_orders(self.vid, self.ev["id"]) if False]   # door orders are not online
        self.assertEqual(door, [])
        self.assertEqual((row["Bilete la ușă"], row["Valoare bilete la ușă (RON)"]), ("1", "30,00"))
        door_comm = row["Comision la ușă (RON)"]
        self.assertNotEqual(door_comm, "0,00")
        self.assertEqual(row["Plan Brand (RON)"], "100,00")
        withheld = 2 * fee + 2 * comm - fee - comm
        self.assertEqual(row["Reținut prin Stripe, net (RON)"], ron(withheld))
        door_bani = int(door_comm.replace(",", ""))
        self.assertEqual(row["De încasat prin transfer (RON)"], ron(door_bani + 10000))
        self.assertEqual(row["Total venit KronVenue (RON)"], ron(withheld + door_bani + 10000))
        self.assertEqual(row["E-mail"], f"qa-owner1@example.ro")

    def test_a_venue_with_only_the_brand_plan_still_gets_a_row(self):
        other = self.venue()
        oid = self.req("GET", "/api/venues/me", headers={"X-Venue-Key": other}).json()["venue_id"]
        whitelabel.grant(self.engine.db_path, oid, 2, on=date(2030, 3, 1))
        rows = {r["CUI"]: r for r in parse(self.admin("invoices").body)}
        brand_only = [r for r in rows.values() if r["Comenzi online"] == "0" and r["Plan Brand (RON)"] == "100,00"]
        self.assertEqual(len(brand_only), 1)
        self.assertEqual(brand_only[0]["De încasat prin transfer (RON)"], "100,00")


class Lines(ExportCase):
    def test_every_sale_and_refund_without_buyer_data_or_order_ids(self):
        self.refund_first()
        sale = self.door_sale()
        body = self.admin("orders").body
        rows = parse(body)
        self.assertEqual(sorted((r["Tip"], r["Canal"]) for r in rows),
                         [("rambursare", "online"), ("vânzare", "la ușă"), ("vânzare", "online"), ("vânzare", "online")])
        refund = next(r for r in rows if r["Tip"] == "rambursare")
        self.assertTrue(refund["Valoare fără taxă (RON)"].startswith("-"))
        self.assertEqual(refund["Bilete"], "-2")
        door = next(r for r in rows if r["Canal"] == "la ușă")
        self.assertEqual((door["Plată"], door["Taxă de procesare (RON)"]), ("card", "0,00"))
        self.assertTrue(door["Referință plată"].startswith("casa "))
        text = body.decode("utf-8")
        for secret in (*self.paid, "fan0@example.ro", "Ion Popescu", sale["receipt"]["sale_id"]):
            self.assertNotIn(secret, text)
        self.assertIn(self.engine.order_ref(self.paid[0]), text)

    def test_months_are_romanian_and_an_exported_month_never_changes(self):
        late = self.paid[1]
        c = self.engine._conn()
        c.execute("UPDATE orders SET paid_at = '2030-03-31T22:30:00.000000Z' WHERE id = ?", (late,))   # 1 April, 01:30 in Romania
        march = [r["Referință comandă"] for r in parse(self.admin("orders").body)]
        april = [r["Referință comandă"] for r in parse(self.admin("orders", "2030-04").body)]
        self.assertNotIn(self.engine.order_ref(late), march)
        self.assertIn(self.engine.order_ref(late), april)
        before = self.admin("orders").body
        self.refund_first()                                   # a refund made later...
        c.execute("UPDATE order_refunds SET updated_at = '2030-04-02T10:00:00.000000Z'")
        self.assertEqual(self.admin("orders").body, before, "...does not change the month that was exported")
        april = parse(self.admin("orders", "2030-04").body)
        self.assertIn("rambursare", [r["Tip"] for r in april])

    def test_text_cells_cannot_run_as_formulas(self):
        ev = self.make_event(title="=HYPERLINK(\"http://x\")", price=1000)
        self.pay_online(ev, qty=1, email="f@example.ro")
        rows = parse(self.admin("orders").body)
        self.assertIn("'=HYPERLINK(\"http://x\")", [r["Eveniment"] for r in rows])


class VenueExport(ExportCase):
    def test_the_venue_gets_its_own_lines_and_its_door_items(self):
        other_key = self.venue()
        ev2 = self.make_event(key=other_key, title="Other place", price=2000)
        self.pay_online(ev2, qty=1, email="o@example.ro")
        self.door_sale()
        r = self.venue_export("tickets")
        self.assertEqual(r.status, 200, r.text)
        self.assertIn("bilete-2030-03.csv", r.headers["content-disposition"])
        rows = parse(r.body)
        self.assertEqual({row["Eveniment"] for row in rows}, {"Concert"})
        self.assertEqual(len(rows), 3)
        items = parse(self.venue_export("items").body)
        (pop,) = items
        self.assertEqual((pop["Articol"], pop["Cantitate"], pop["Valoare (RON)"], pop["Categorie"]),
                         ("Popcorn", "2", "25,00", "gustări și băuturi"))
        self.assertEqual(parse(self.venue_export("tickets", key=other_key).body)[0]["Eveniment"], "Other place")

    def test_access_and_month_checks(self):
        self.assertEqual(self.req("GET", "/api/venues/me/export/tickets.csv?month=2030-03").status, 401)
        self.assertEqual(self.venue_export("tickets", month="2030-13").status, 400)
        self.assertEqual(self.venue_export("tickets", month="2031-01").status, 400, "no future month")
        self.assertEqual(self.req("GET", "/api/venues/me/export/tickets.csv?month=2030-03&x=1",
                                  headers=self.vh).status, 400)
        self.assertEqual(self.req("GET", "/api/admin/v1/export/orders.csv?month=2030-03").status, 401)
        self.assertEqual(self.req("GET", "/api/admin/v1/export/orders.csv?month=2030-03",
                                  headers={"X-Venue-Key": self.key}).status, 401, "a venue key is not an admin token")
        page = self.req("GET", "/dashboard?lang=ro").text
        self.assertIn('id="export-box"', page)
        self.assertIn("/static/exportdash.js", page)
        self.assertIn('id="adm-export-month"', self.req("GET", "/admin?lang=ro").text)


class Format(unittest.TestCase):
    def test_money_and_cells(self):
        self.assertEqual(accounting._cell(123456, True), "1234,56")
        self.assertEqual(accounting._cell(-5, True), "-0,05")
        self.assertEqual(accounting._cell(0, True), "0,00")
        self.assertEqual(accounting._cell("-1+1", False), "'-1+1")
        self.assertEqual(accounting._cell(True, False), "da")

    def test_month_bounds_follow_romanian_time(self):
        self.assertEqual(accounting.month_bounds(2030, 3), ("2030-02-28T22:00:00.000000Z", "2030-03-31T21:00:00.000000Z"))
        self.assertEqual(accounting.month_bounds(2030, 12)[1], "2030-12-31T22:00:00.000000Z")


if __name__ == "__main__":
    unittest.main()
