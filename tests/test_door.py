"""Selling at the door for real (kronvenue/ext_pos.py): the venue's own choice of cash and/or a card on its own terminal
(with the fiscal-receipt confirmation), "admit now" for door tickets, and the manager's setup page /door."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_pos import PosCase  # noqa: E402


class DoorCase(PosCase):
    def settings(self, **body):
        return self.req("PUT", "/api/pos/settings", headers=self.vh, body=body)

    def sell(self, staff, method, ev, qty=1, admit=False, key="door-sale-0001"):
        return self.req("POST", "/api/pos/sales", headers=staff, body={
            "idempotency_key": key, "method": method, "tickets": [{"event_id": ev["id"], "qty": qty}], "items": [],
            "admit": admit})


class Payments(DoorCase):
    def test_settings_start_off_and_need_the_fiscal_confirmation(self):
        s = self.req("GET", "/api/pos/settings", headers=self.vh).json()
        self.assertEqual((s["cash"], s["terminal"], s["fiscal_ack_at"]), (False, False, None))
        r = self.settings(cash=True, terminal=False)
        self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"))
        self.assertEqual(self.settings(cash="yes", terminal=False, fiscal_ack=True).status, 400)
        r = self.settings(cash=True, terminal=True, fiscal_ack=True)
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual((r.json()["cash"], r.json()["terminal"]), (True, True))
        self.assertIsNotNone(r.json()["fiscal_ack_at"])
        self.assertEqual(self.req("PUT", "/api/pos/settings", body={"cash": False, "terminal": False}).status, 401)
        off = self.settings(cash=False, terminal=False)
        self.assertEqual(off.status, 200, "turning off needs no confirmation")
        self.assertIsNotNone(off.json()["fiscal_ack_at"], "the confirmation stays on record")

    def test_cash_is_the_venues_choice(self):
        ev = self.make_event()
        staff, _ = self.staff()
        self.assertEqual(self.sell(staff, "cash", ev).status, 403)
        self.settings(cash=True, terminal=False, fiscal_ack=True)
        cat = self.req("GET", "/api/pos/catalog", headers=staff).json()["methods"]
        self.assertTrue(cat["cash"])
        r = self.sell(staff, "cash", ev, key="door-sale-0002")
        self.assertEqual(r.status, 201, r.text)
        other = self.venue()                             # another venue keeps its own (off) setting
        self.assertFalse(self.req("GET", "/api/pos/settings", headers={"X-Venue-Key": other}).json()["cash"])

    def test_without_a_card_reader_in_production_the_venues_terminal_still_sells(self):
        ev = self.make_event(price=4000)
        staff, _ = self.staff()
        with mock.patch.object(self.app, "test_mode", return_value=False):   # production: the fake card is gone
            cat = self.req("GET", "/api/pos/catalog", headers=staff).json()["methods"]
            self.assertEqual((cat["card"], cat["card_kind"]), (False, None))
            self.assertEqual(self.sell(staff, "card", ev).status, 503)
            self.settings(cash=False, terminal=True, fiscal_ack=True)
            cat = self.req("GET", "/api/pos/catalog", headers=staff).json()["methods"]
            self.assertEqual((cat["card"], cat["card_kind"]), (True, "terminal"))
            r = self.sell(staff, "card", ev, key="door-sale-0003")
        self.assertEqual(r.status, 201, r.text)
        rc = r.json()["receipt"]
        self.assertTrue(rc["card_terminal"])
        self.assertEqual((rc["method"], rc["total_bani"]), ("card", 4000))
        sale = self.req("GET", f"/api/pos/sales/{r.json()['sale']['id']}", headers=self.vh).json()
        self.assertEqual(sale["sale"]["payment_ref"], "terminal")

    def test_the_venues_terminal_wins_over_the_simulated_card_in_test_mode(self):
        self.settings(cash=False, terminal=True, fiscal_ack=True)
        staff, _ = self.staff()
        self.assertEqual(self.req("GET", "/api/pos/catalog", headers=staff).json()["methods"]["card_kind"], "terminal")


class AdmitNow(DoorCase):
    def test_admitted_tickets_count_as_scanned_and_say_so(self):
        ev = self.make_event()
        staff, _ = self.staff()
        r = self.sell(staff, "card", ev, qty=2, admit=True)
        self.assertEqual(r.status, 201, r.text)
        rc = r.json()["receipt"]
        self.assertEqual([tk["admitted"] for tk in rc["tickets"]], [True, True])
        ids = [tk["ticket_id"] for tk in rc["tickets"]]
        used = [row[0] for row in self.engine._conn().execute(
            f"SELECT used_at FROM tickets WHERE id IN ({','.join('?' * len(ids))})", ids)]
        self.assertTrue(all(used))
        again = self.sell(staff, "card", ev, qty=2, admit=True)          # the same key: the same sale, nothing twice
        self.assertEqual(again.status, 200)

    def test_without_admit_the_tickets_wait_for_the_scanner(self):
        ev = self.make_event()
        staff, _ = self.staff()
        rc = self.sell(staff, "card", ev, qty=1).json()["receipt"]
        self.assertEqual([tk["admitted"] for tk in rc["tickets"]], [False])
        self.assertEqual(self.req("POST", "/api/pos/sales", headers=staff, body={
            "idempotency_key": "door-sale-0009", "method": "card", "tickets": [{"event_id": ev["id"], "qty": 1}],
            "items": [], "admit": "yes"}).status, 400)


class SetupPage(DoorCase):
    def test_the_door_page_and_its_script(self):
        page = self.req("GET", "/door?lang=ro")
        self.assertEqual(page.status, 200)
        for needle in ('id="door-cash"', 'id="door-terminal"', 'id="door-ack"', 'id="door-dev-add"', "/static/posadmin.js",
                       "Casa de la ușă"):
            self.assertIn(needle, page.text)
        for needle in ('id="door-items"', 'id="door-item-form"', 'id="door-it-vat"', 'id="door-sales"', "Vânzările de la ușă"):
            self.assertIn(needle, page.text)
        js = self.req("GET", "/static/posadmin.js")
        self.assertEqual(js.status, 200)
        for needle in ("/api/pos/settings", "/api/pos/items", "/api/pos/sales?limit=50", "/refund"):
            self.assertIn(needle, js.text)
        self.assertNotIn("confirm(", js.text.replace("confirmation", ""), "confirmations stay inside the page")
        self.assertIn('href="/door"', self.req("GET", "/dashboard?lang=ro").text, "the venue menu leads to the setup")
        till = self.req("GET", "/pos/?lang=ro").text
        self.assertIn('id="pay-admit"', till)


if __name__ == "__main__":
    unittest.main()
