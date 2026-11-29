"""Changing an event after it was created (kronvenue/ext_eventedit.py, Engine.update_event): what a draft and a published
event accept, the buyers' e-mail when the date moves, and who may change what."""
import os
import sys
import unittest
from email import message_from_bytes
from email.policy import default as email_policy
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_support import ApiCase  # noqa: E402
from kronvenue import pricing  # noqa: E402


class EditCase(ApiCase):
    def setUp(self):
        super().setUp()
        self.key = self.venue()
        self.h = {"X-Venue-Key": self.key}

    def patch(self, ev, body, key=None, lang="ro"):
        return self.req("PATCH", f"/api/events/{ev['id']}?lang={lang}", headers={"X-Venue-Key": key or self.key}, body=body)

    def paid(self, ev, qty=1, email="fan@example.ro"):
        r = self.checkout(ev, qty=qty, email=email)
        oid = r.json()["order_id"]
        if r.json()["status"] != "paid":
            self.assertEqual(self.req("POST", f"/api/test-payments/{oid}/complete").status, 200)
        return oid

    def mails(self, prefix="moved-"):
        return sorted(Path(self.outbox).glob(f"{prefix}*.eml")) if Path(self.outbox).exists() else []


class Draft(EditCase):
    def test_a_draft_takes_every_field(self):
        ev = self.event(self.key, publish=False)
        r = self.patch(ev, {"title": "Concert nou", "starts_at": "2030-06-08T21:00:00", "capacity": 80,
                            "price_bani": 4500, "require_phone": False})
        self.assertEqual(r.status, 200, r.text)
        d = r.json()
        self.assertEqual(d["changed"], ["capacity", "price_bani", "require_phone", "starts_at", "title"])
        e = d["event"]
        self.assertEqual((e["title"], e["capacity"], e["price_bani"], e["require_phone"]), ("Concert nou", 80, 4500, False))
        self.assertEqual(e["starts_at"], "2030-06-08T18:00:00.000000Z", "no offset = Romanian time (summer, +03:00)")
        self.assertEqual(d["notified"], 0)
        same = self.patch(ev, {"title": "Concert nou"})
        self.assertEqual((same.status, same.json()["changed"]), (200, []), "the same value is not a change")

    def test_bad_input_is_refused_in_the_page_language(self):
        ev = self.event(self.key, publish=False)
        r = self.patch(ev, {})
        self.assertEqual((r.status, r.json()["message"]), (400, "Nu ai trimis nimic de schimbat."))
        r = self.patch(ev, {"venue_id": "x"})
        self.assertEqual(r.status, 400)
        self.assertIn("venue_id", r.json()["message"])
        self.assertEqual(self.patch(ev, {"starts_at": "2020-01-01T10:00:00"}).status, 400)
        self.assertEqual(self.patch(ev, {"capacity": 0}).status, 400)
        r = self.patch(ev, {"capacity": 501})
        self.assertEqual((r.status, r.json()["message"]), (400, "Capacitatea depășește capacitatea locației."))
        self.assertEqual(self.patch(ev, {"require_phone": "no"}).status, 400)


class Published(EditCase):
    def test_price_is_locked_once_something_is_sold_and_capacity_never_goes_below_it(self):
        ev = self.event(self.key, capacity=50)
        self.assertEqual(self.patch(ev, {"price_bani": 3500}).status, 200, "nothing sold yet: the price may change")
        self.paid(ev, qty=2)
        r = self.patch(ev, {"price_bani": 4000})
        self.assertEqual((r.status, r.json()["error"]), (409, "not_active"))
        self.assertIn("Prețul se poate schimba doar", r.json()["message"])
        r = self.patch(ev, {"capacity": 1})
        self.assertEqual(r.status, 400)
        self.assertIn("sub cele 2 bilete", r.json()["message"])
        self.assertEqual(self.patch(ev, {"capacity": 60}).json()["event"]["remaining"], 58)

    def test_a_free_trial_event_stays_within_its_ticket_limit(self):
        ev = self.event(self.key, capacity=50)
        self.assertEqual(self.engine.get_event(ev["id"])["tier"], "free_trial")
        r = self.patch(ev, {"capacity": pricing.FREE_EVENT_MAX_TICKETS + 1})
        self.assertEqual(r.status, 400)
        self.assertIn(str(pricing.FREE_EVENT_MAX_TICKETS), r.json()["message"])
        self.assertEqual(self.patch(ev, {"capacity": pricing.FREE_EVENT_MAX_TICKETS}).status, 200)

    def test_a_new_date_tells_every_buyer_once_and_the_tickets_stay_valid(self):
        ev = self.event(self.key, title="Jazz")
        a = self.paid(ev, qty=2, email="ana@example.ro")
        b = self.paid(ev, qty=1, email="bogdan@example.ro")
        r = self.patch(ev, {"starts_at": "2030-06-15T21:00:00"})
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual((r.json()["changed"], r.json()["notified"]), (["starts_at"], 2))
        mails = self.mails()
        self.assertEqual(len(mails), 2)
        msg = message_from_bytes(mails[0].read_bytes(), policy=email_policy)
        self.assertEqual(msg["Subject"], "Data s-a schimbat: Jazz")
        body = msg.get_content()
        self.assertIn("Data nouă: 15 iunie 2030", body)
        self.assertIn("Data veche: 1 iunie 2030", body)
        self.assertIn("rămân valabile", body)
        self.assertIn("rambursarea integrală", body)
        self.assertEqual({str(m["To"]) for m in (message_from_bytes(p.read_bytes(), policy=email_policy) for p in mails)},
                         {"ana@example.ro", "bogdan@example.ro"})
        for oid in (a, b):
            self.assertEqual(self.engine.get_order(oid)["status"], "paid")
        again = self.patch(ev, {"starts_at": "2030-06-15T21:00:00"})
        self.assertEqual((again.json()["changed"], again.json()["notified"]), ([], 0))
        self.assertEqual(len(self.mails()), 2, "the same change is told once")
        moved = self.patch(ev, {"starts_at": "2030-06-22T20:00:00"})
        self.assertEqual(moved.json()["notified"], 2)
        self.assertEqual(len(self.mails()), 4, "a second new date is a new notice")

    def test_a_new_title_reaches_the_ticket_page_and_tells_nobody(self):
        ev = self.event(self.key, title="Vechi")
        oid = self.paid(ev)
        self.assertIn("Vechi", self.req("GET", f"/t/{oid}?lang=ro").text)
        r = self.patch(ev, {"title": "Titlu nou"})
        self.assertEqual(r.json()["notified"], 0)
        self.assertIn("Titlu nou", self.req("GET", f"/t/{oid}?lang=ro").text)
        self.assertEqual(self.mails(), [])

    def test_door_buyers_and_refunded_orders_get_no_notice(self):
        ev = self.event(self.key)
        refunded = self.paid(ev, email="gone@example.ro")
        ref = self.req("GET", f"/api/events/{ev['id']}/orders", headers=self.h).json()["orders"][0]["ref"]
        self.req("POST", f"/api/events/{ev['id']}/orders/{ref}/refund", headers=self.h)
        self.assertEqual(self.engine.get_order(refunded)["status"], "refunded")
        self.assertEqual(self.patch(ev, {"starts_at": "2030-06-15T21:00:00"}).json()["notified"], 0)


class Closed(EditCase):
    def test_cancelled_and_started_events_cannot_change(self):
        ev = self.event(self.key)
        self.req("POST", f"/api/events/{ev['id']}/cancel", headers=self.h, body={"confirm": True})
        r = self.patch(ev, {"title": "x"})
        self.assertEqual((r.status, r.json()["error"]), (409, "not_active"))
        live = self.event(self.key, title="Acum")
        self.clock.t = 1907000000.0                      # 7 June 2030: after the 1 June start
        r = self.patch(live, {"title": "Prea târziu"})
        self.assertEqual((r.status, r.json()["error"]), (410, "expired"))

    def test_only_the_owner_with_a_key(self):
        ev = self.event(self.key)
        self.assertEqual(self.req("PATCH", f"/api/events/{ev['id']}", body={"title": "x"}).status, 401)
        other = self.venue()
        self.assertEqual(self.patch(ev, {"title": "x"}, key=other).status, 404)
        self.assertEqual(self.engine.get_event(ev["id"])["title"], "Concert")


class Page(EditCase):
    def test_the_dashboard_loads_the_edit_panel(self):
        page = self.req("GET", "/dashboard?lang=ro").text
        self.assertIn("/static/editdash.js", page)
        js = self.req("GET", "/static/editdash.js")
        self.assertEqual(js.status, 200)
        self.assertIn("KV.editDash", js.text)
        self.assertIn("method: 'PATCH'", js.text)


if __name__ == "__main__":
    unittest.main()
