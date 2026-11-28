import os
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from pricing_support import legacy_prices  # noqa: E402
from kronvenue import pricing, tokens  # noqa: E402
from kronvenue.engine import Engine, EngineError  # noqa: E402

MASTER = b"test-master-secret"
T0 = datetime(2030, 3, 10, 12, 0, tzinfo=timezone.utc)
STARTS = "2030-06-01T20:00:00+00:00"


class Clock:
    def __init__(self):
        self.t = T0.timestamp()

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.clock = Clock()
        self.path = os.path.join(self._tmp.name, "kv.db")
        self.eng = Engine(self.path, MASTER, clock=self.clock)
        self.n = 0

    def tearDown(self):
        self.eng.close()
        self._tmp.cleanup()

    def venue(self, capacity=500, active=True):
        self.n += 1
        v = self.eng.create_venue(f"owner{self.n}@example.ro")
        vid = v["venue_id"]
        if active:
            self.eng.save_profile(vid, "Club Test", "Str. Unu 1", "Cluj-Napoca", capacity, f"RO{1000 + self.n}")
            self.eng.link_payout(vid, f"acct_{self.n}")
        return vid

    def event(self, vid, capacity=100, price=5000, visibility="public", publish=True):
        ev = self.eng.create_event(vid, "Concert", STARTS, capacity, price, visibility)
        if publish:
            pub = self.eng.publish_event(ev["id"])
            pub["invite_token"] = ev.get("invite_token")
            return pub
        return ev

    def buy(self, ev, qty=1, key=None, email="buyer@example.ro", invite=None):
        key = key or f"k-{uuid.uuid4()}"
        order = self.eng.reserve(ev["id"], email, qty, key, invite_token=invite)
        if order["status"] == "paid":
            return order, order["tickets"]
        return order, self.eng.confirm_paid(f"evt-{uuid.uuid4()}", order["id"], f"ref-{uuid.uuid4()}")

    def code(self, e):
        with self.assertRaises(EngineError) as cm:
            e()
        return cm.exception.code


class Onboarding(Base):
    def test_onboarding_to_active(self):
        v = self.eng.create_venue("Owner@Example.ro")
        vid, key = v["venue_id"], v["api_key"]
        self.assertEqual(self.eng.get_venue(vid)["onboarding"], "draft")
        self.assertEqual(self.eng.authenticate_venue(key), vid)
        self.assertIsNone(self.eng.authenticate_venue(key + "x"))
        self.assertIsNone(self.eng.authenticate_venue(""))
        self.assertEqual(self.eng.save_profile(vid, "Club", "Str 1", "Cluj", 300, "RO123")["onboarding"], "profile_done")
        self.assertEqual(self.eng.link_payout(vid, "acct_1")["onboarding"], "active")

    def test_payout_first_then_profile_is_active(self):
        vid = self.venue(active=False)
        self.assertEqual(self.eng.link_payout(vid, "acct_x")["onboarding"], "payout_linked")
        self.assertEqual(self.eng.save_profile(vid, "Club", "Str 1", "Cluj", 300, "RO9")["onboarding"], "active")

    def test_api_key_stored_only_as_hash(self):
        v = self.eng.create_venue("hash@example.ro")
        rows = self.eng._conn().execute("SELECT * FROM venues").fetchall()
        self.assertNotIn(v["api_key"], [str(x) for r in rows for x in tuple(r)])

    def test_validation_and_duplicates(self):
        self.eng.create_venue("dup@example.ro")
        self.assertEqual(self.code(lambda: self.eng.create_venue("dup@example.ro")), "bad_input")
        self.assertEqual(self.code(lambda: self.eng.create_venue("nope")), "bad_input")
        a = self.eng.create_venue("a@example.ro")["venue_id"]
        b = self.eng.create_venue("b@example.ro")["venue_id"]
        self.eng.save_profile(a, "A", "x", "y", 10, "RO1")
        self.assertEqual(self.code(lambda: self.eng.save_profile(b, "B", "x", "y", 10, "RO1")), "bad_input")
        self.assertEqual(self.code(lambda: self.eng.save_profile(b, "B", "x", "y", 0, "RO2")), "bad_input")
        self.assertEqual(self.code(lambda: self.eng.get_venue("missing")), "not_found")

    def test_publish_needs_active_venue(self):
        vid = self.venue(active=False)
        self.eng.save_profile(vid, "Club", "Str 1", "Cluj", 300, "RO55")
        ev = self.eng.create_event(vid, "X", STARTS, 50, 1000)
        self.assertEqual(self.code(lambda: self.eng.publish_event(ev["id"])), "not_active")

    def test_event_capacity_cannot_exceed_venue(self):
        vid = self.venue(capacity=100)
        self.assertEqual(self.code(lambda: self.eng.create_event(vid, "X", STARTS, 101, 1000)), "bad_input")


class Publishing(Base):
    @legacy_prices()   # the flat fee recorded at publish time (there is none today, the mechanism stays)
    def test_trial_then_standard(self):
        vid = self.venue(capacity=500)
        e1, e2 = self.event(vid, 80), self.event(vid, 80)
        e3 = self.event(vid, 150)
        e4 = self.event(vid, 151)
        for e in (e1, e2):
            self.assertEqual((e["tier"], e["flat_fee_bani"]), ("free_trial", 0))
        self.assertEqual((e3["tier"], e3["flat_fee_bani"]), ("standard", 5000))
        self.assertEqual((e4["tier"], e4["flat_fee_bani"]), ("standard", 10000))
        self.assertEqual(self.eng.get_venue(vid)["free_events_used"], 2)

    def test_trial_capacity_cap(self):
        vid = self.venue(capacity=500)
        e = self.event(vid, 300)
        self.assertEqual(e["tier"], "free_trial")
        self.assertEqual(e["capacity"], pricing.FREE_EVENT_MAX_TICKETS)
        e2 = self.event(vid, 300)
        e3 = self.event(vid, 300)
        self.assertEqual(e3["tier"], "standard")
        self.assertEqual(e3["capacity"], 300)

    def test_free_entry_event_takes_no_trial_slot_and_is_not_capped(self):
        vid = self.venue(capacity=500)
        free = self.event(vid, 300, price=0)
        self.assertEqual((free["tier"], free["flat_fee_bani"], free["capacity"]), ("standard", 0, 300))
        self.assertEqual(self.eng.get_venue(vid)["free_events_used"], 0)
        paid = self.event(vid, 80)                  # the trial is still there for the first paid event
        self.assertEqual(paid["tier"], "free_trial")
        self.assertEqual(self.eng.get_venue(vid)["free_events_used"], 1)
        o, tickets = self.buy(free, 3)
        self.assertEqual(len(tickets), 3)
        self.assertEqual(self.eng.get_order(o["id"])["commission_bani"], 0)
        self.assertEqual(self.eng.venue_dashboard(vid)["month_total_due_bani"], 0)

    @legacy_prices()
    def test_free_entry_event_never_pays_a_flat_fee(self):
        vid = self.venue(capacity=500)
        self.event(vid, 80)
        self.event(vid, 80)                         # trial used up
        free = self.event(vid, 300, price=0)
        paid = self.event(vid, 300)
        self.assertEqual((free["tier"], free["flat_fee_bani"]), ("standard", 0))
        self.assertEqual((paid["tier"], paid["flat_fee_bani"]), ("standard", pricing.flat_fee(300)))

    def test_publish_idempotent_keeps_trial_slot(self):
        vid = self.venue()
        e = self.event(vid, 50)
        again = self.eng.publish_event(e["id"])
        self.assertEqual(again["tier"], "free_trial")
        self.assertEqual(self.eng.get_venue(vid)["free_events_used"], 1)

    def test_past_start_rejected(self):
        vid = self.venue()
        self.assertEqual(self.code(lambda: self.eng.create_event(vid, "X", "2020-01-01T10:00:00Z", 10, 100)),
                         "bad_input")

    def test_public_list(self):
        vid = self.venue()
        pub = self.event(vid, 50)
        self.event(vid, 50, publish=False)
        self.assertEqual([e["id"] for e in self.eng.list_public_events()], [pub["id"]])
        self.assertEqual(len(self.eng.list_public_events(city="cluj-napoca")), 1)
        self.assertEqual(self.eng.list_public_events(city="Iasi"), [])
        self.clock.advance(120 * 86400)  # past the event start
        self.assertEqual(self.eng.list_public_events(), [])


class Checkout(Base):
    def test_reserve_idempotent(self):
        ev = self.event(self.venue(), 50)
        o1 = self.eng.reserve(ev["id"], "a@example.ro", 2, "key-1")
        o2 = self.eng.reserve(ev["id"], "a@example.ro", 2, "key-1")
        self.assertEqual(o1["id"], o2["id"])
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 2)
        q = pricing.quote_order(5000, 2)
        self.assertEqual((o1["subtotal_bani"], o1["buyer_fee_bani"], o1["total_bani"]),
                         (q.subtotal, q.buyer_fee, q.total))
        self.assertEqual(o1["status"], "pending")
        o3 = self.eng.reserve(ev["id"], "a@example.ro", 2, "key-2")
        self.assertNotEqual(o1["id"], o3["id"])
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 4)

    def test_sold_out_and_input_validation(self):
        ev = self.event(self.venue(), 3)
        self.eng.reserve(ev["id"], "a@example.ro", 3, "k1")
        self.assertEqual(self.code(lambda: self.eng.reserve(ev["id"], "b@example.ro", 1, "k2")), "sold_out")
        self.assertEqual(self.code(lambda: self.eng.reserve(ev["id"], "b@example.ro", 0, "k3")), "bad_input")
        self.assertEqual(self.code(lambda: self.eng.reserve(ev["id"], "b@example.ro", 11, "k3")), "bad_input")
        self.assertEqual(self.code(lambda: self.eng.reserve(ev["id"], "bad", 1, "k3")), "bad_input")
        self.assertEqual(self.code(lambda: self.eng.reserve(ev["id"], "b@example.ro", 1, "")), "bad_input")
        self.assertEqual(self.code(lambda: self.eng.reserve("nope", "b@example.ro", 1, "k4")), "not_found")

    def test_draft_event_not_on_sale(self):
        ev = self.event(self.venue(), 10, publish=False)
        self.assertEqual(self.code(lambda: self.eng.reserve(ev["id"], "a@example.ro", 1, "k")), "not_active")

    def test_hold_expiry_returns_stock(self):
        ev = self.event(self.venue(), 10)
        o = self.eng.reserve(ev["id"], "a@example.ro", 4, "k1")
        self.assertEqual(self.eng.get_event(ev["id"])["remaining"], 6)
        self.clock.advance(599)
        self.assertEqual(self.eng.expire_holds(), 0)
        self.clock.advance(2)
        self.assertEqual(self.eng.expire_holds(), 1)
        self.assertEqual(self.eng.expire_holds(), 0)
        self.assertEqual(self.eng.get_event(ev["id"])["remaining"], 10)
        self.assertEqual(self.eng.get_order(o["id"])["status"], "expired")

    def test_confirm_paid_idempotent_and_issues_tickets(self):
        ev = self.event(self.venue(), 20)
        o = self.eng.reserve(ev["id"], "a@example.ro", 2, "k1")
        t1 = self.eng.confirm_paid("evt-1", o["id"], "ref-1")
        t2 = self.eng.confirm_paid("evt-1", o["id"], "ref-1")
        t3 = self.eng.confirm_paid("evt-other", o["id"], "ref-2")
        self.assertEqual(len(t1), 2)
        self.assertEqual([t["id"] for t in t1], [t["id"] for t in t2])
        self.assertEqual([t["id"] for t in t1], [t["id"] for t in t3])
        paid = self.eng.get_order(o["id"])
        self.assertEqual(paid["status"], "paid")
        self.assertEqual(len(paid["tickets"]), 2)
        self.assertEqual(paid["commission_bani"], 0)  # first event is a free-trial event
        key = tokens.event_key(MASTER, ev["id"], 1)
        for t in t1:
            self.assertEqual(tokens.verify(key, t["token"]), uuid.UUID(t["id"]))
            self.assertEqual(self.eng.ticket_token(t["id"]), t["token"])
        self.assertEqual(self.eng._conn().execute("SELECT COUNT(*) FROM tickets").fetchone()[0], 2)

    def test_confirm_unknown_order(self):
        self.assertEqual(self.code(lambda: self.eng.confirm_paid("e", "nope", "r")), "not_found")

    def test_late_payment_after_expiry_retakes_stock(self):
        ev = self.event(self.venue(), 10)
        o = self.eng.reserve(ev["id"], "a@example.ro", 2, "k1")
        self.clock.advance(700)
        self.eng.expire_holds()
        self.assertEqual(len(self.eng.confirm_paid("e1", o["id"], "r1")), 2)
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 2)

    def test_trial_event_has_no_commission_and_does_not_count_toward_bands(self):
        vid = self.venue(capacity=500)
        trial1, trial2 = self.event(vid, 50, price=10000), self.event(vid, 50, price=10000)
        std = self.event(vid, 100, price=10000)
        self.assertEqual(std["tier"], "standard")
        for i in range(5):
            o, _ = self.buy(trial1, 10, key=f"t{i}")
            paid = self.eng.get_order(o["id"])
            self.assertEqual(paid["commission_bani"], 0)
            self.assertGreater(paid["buyer_fee_bani"], 0)
        o, _ = self.buy(std, 1, key="s1")
        self.assertEqual(self.eng.get_order(o["id"])["commission_bani"], pricing.commission(0, 1, 10000))
        dash = self.eng.venue_dashboard(vid)
        self.assertEqual(dash["month_tickets"], 1)
        self.assertEqual(dash["month_total_due_bani"], pricing.commission(0, 1, 10000) + pricing.flat_fee(100))

    def test_late_payment_stock_gone_marks_refund_due(self):
        vid = self.venue()
        ev = self.event(vid, 5)
        o = self.eng.reserve(ev["id"], "a@example.ro", 3, "k1")
        self.clock.advance(700)
        self.assertEqual(self.eng.expire_holds(), 1)
        self.eng.reserve(ev["id"], "b@example.ro", 5, "k2")  # takes everything
        self.assertEqual(self.eng.confirm_paid("evt-late", o["id"], "ref-late"), [])
        self.assertEqual(self.eng.confirm_paid("evt-late", o["id"], "ref-late"), [])
        self.assertEqual(self.eng.confirm_paid("evt-late2", o["id"], "ref-late"), [])
        order = self.eng.get_order(o["id"])
        self.assertEqual(order["status"], "refund_due")
        self.assertNotIn("tickets", order)
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 5)
        self.assertEqual(self.eng._conn().execute("SELECT COUNT(*) FROM tickets").fetchone()[0], 0)
        row = self.eng.venue_dashboard(vid)["events"][0]
        self.assertEqual(row["refund_due_orders"], 1)

    def test_free_order_confirmed_immediately(self):
        ev = self.event(self.venue(), 10, price=0)
        o = self.eng.reserve(ev["id"], "a@example.ro", 3, "k1")
        self.assertEqual(o["status"], "paid")
        self.assertEqual((o["subtotal_bani"], o["buyer_fee_bani"], o["total_bani"], o["commission_bani"]), (0, 0, 0, 0))
        self.assertEqual(len(o["tickets"]), 3)
        again = self.eng.reserve(ev["id"], "a@example.ro", 3, "k1")
        self.assertEqual([t["id"] for t in again["tickets"]], [t["id"] for t in o["tickets"]])
        self.assertEqual(self.eng.expire_holds(), 0)
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 3)

    @legacy_prices()   # several monthly bands, to test that they apply across orders
    def test_month_commission_bands_across_orders(self):
        vid = self.venue(capacity=1000)
        self.event(vid, 10)
        self.event(vid, 10)  # use up the trial so the 400-seat event is not capped
        ev = self.event(vid, 400, price=10000)
        sold = 0
        for i in range(31):
            o, _ = self.buy(ev, 10, key=f"o{i}")
            paid = self.eng.get_order(o["id"])
            self.assertEqual(paid["commission_bani"], pricing.commission(sold, 10, 10000), f"order {i}")
            sold += 10
        last = self.eng.get_order(o["id"])["commission_bani"]
        self.assertEqual(last, pricing.commission(300, 10, 10000))
        self.assertNotEqual(last, pricing.commission(0, 10, 10000))
        dash = self.eng.venue_dashboard(vid)
        self.assertEqual(dash["month_tickets"], 310)
        total_comm = sum(pricing.commission(i * 10, 10, 10000) for i in range(31))
        row = next(r for r in dash["events"] if r["event"]["id"] == ev["id"])
        self.assertEqual(row["commission_bani"], total_comm)
        self.assertEqual(dash["month_total_due_bani"], total_comm + pricing.flat_fee(400))  # trial events: no flat fee
        self.assertEqual(row["sold"], 310)
        # next calendar month starts the bands over
        self.clock.advance(35 * 86400)
        o, _ = self.buy(ev, 10, key="next-month")
        self.assertEqual(self.eng.get_order(o["id"])["commission_bani"], pricing.commission(0, 10, 10000))

    def test_straddling_order_uses_both_bands(self):
        vid = self.venue(capacity=1000)
        self.event(vid, 10)
        self.event(vid, 10)  # use up the trial so the 400-seat event is not capped
        ev = self.event(vid, 400, price=10000)
        for i in range(29):
            self.buy(ev, 10, key=f"o{i}")
        self.buy(ev, 5, key="part")  # 295 sold
        o, _ = self.buy(ev, 10, key="cross")  # tickets 296..305
        self.assertEqual(self.eng.get_order(o["id"])["commission_bani"], pricing.commission(295, 10, 10000))

    def test_dashboard_held_and_remaining(self):
        vid = self.venue()
        ev = self.event(vid, 20)
        self.buy(ev, 2)
        self.eng.reserve(ev["id"], "a@example.ro", 3, "pending-1")
        row = self.eng.venue_dashboard(vid)["events"][0]
        self.assertEqual((row["sold"], row["held"], row["remaining"]), (2, 3, 15))
        self.assertEqual(row["gross_bani"], 10000)
        self.assertEqual(row["buyer_fees_bani"], pricing.quote_order(5000, 2).buyer_fee)


class PrivateEvents(Base):
    def test_private_hidden_and_invite_required(self):
        vid = self.venue()
        ev = self.event(vid, 20, visibility="private")
        tok = ev["invite_token"]
        self.assertTrue(tok)
        self.assertNotIn("invite_hash", ev)
        self.assertEqual(self.eng.list_public_events(), [])
        self.assertEqual(self.code(lambda: self.eng.get_event(ev["id"])), "forbidden")
        self.assertEqual(self.code(lambda: self.eng.get_event(ev["id"], "wrong")), "forbidden")
        self.assertEqual(self.eng.get_event(ev["id"], tok)["id"], ev["id"])
        self.assertEqual(self.code(lambda: self.eng.reserve(ev["id"], "a@example.ro", 1, "k1")), "forbidden")
        self.assertEqual(self.eng.reserve(ev["id"], "a@example.ro", 1, "k1", invite_token=tok)["status"], "pending")
        stored = [str(x) for r in self.eng._conn().execute("SELECT * FROM events").fetchall() for x in tuple(r)]
        self.assertNotIn(tok, stored)

    def test_invite_attempts_rate_limited(self):
        ev = self.event(self.venue(), 20, visibility="private")
        for _ in range(5):
            self.assertEqual(self.code(lambda: self.eng.get_event(ev["id"], "guess")), "forbidden")
        self.assertEqual(self.code(lambda: self.eng.get_event(ev["id"], ev["invite_token"])), "forbidden")
        self.clock.advance(601)
        self.assertEqual(self.eng.get_event(ev["id"], ev["invite_token"])["id"], ev["id"])


class Door(Base):
    def setUp(self):
        super().setUp()
        self.vid = self.venue()
        self.ev = self.event(self.vid, 50)
        self.ev2 = self.event(self.vid, 50)
        self.order, self.tickets = self.buy(self.ev, 2)

    def test_door_login(self):
        self.assertEqual(self.code(lambda: self.eng.scanner_login(self.ev["id"], "123456")), "forbidden")
        code = self.eng.set_door_code(self.ev["id"])
        self.assertRegex(code, r"^\d{6}$")
        login = self.eng.scanner_login(self.ev["id"], code)
        self.assertEqual(self.eng.scanner_session(login["session"]), self.ev["id"])
        self.assertIsNone(self.eng.scanner_session("garbage"))
        self.clock.advance(17 * 3600)
        self.assertIsNone(self.eng.scanner_session(login["session"]))

    def test_door_code_rate_limited(self):
        code = self.eng.set_door_code(self.ev["id"])
        bad = "000000" if code != "000000" else "111111"
        for _ in range(5):
            self.assertEqual(self.code(lambda: self.eng.scanner_login(self.ev["id"], bad)), "forbidden")
        self.assertEqual(self.code(lambda: self.eng.scanner_login(self.ev["id"], code)), "forbidden")
        self.clock.advance(601)
        self.assertIn("session", self.eng.scanner_login(self.ev["id"], code))

    def test_manifest(self):
        m = self.eng.scanner_manifest(self.ev["id"])
        self.assertEqual(set(m["ticket_ids"]), {t["id"] for t in self.tickets})
        self.assertEqual(m["key_version"], 1)
        self.assertTrue(m["event_key_b64"])

    def test_scan_results(self):
        t = self.tickets[0]
        a = "2030-03-10T12:00:00+00:00"
        r = self.eng.scan(self.ev["id"], t["token"], "dev1", a)
        self.assertEqual((r["result"], r["ticket_id"]), ("accepted", t["id"]))
        r2 = self.eng.scan(self.ev["id"], t["token"], "dev1", "2030-03-10T12:05:00+00:00")
        self.assertEqual(r2["result"], "duplicate")
        self.assertEqual(r2["first_scanned_at"], r["first_scanned_at"])
        self.assertEqual(self.eng.scan(self.ev["id"], t["token"], "dev2", "2030-03-10T12:06:00Z")["result"],
                         "duplicate")
        self.assertEqual(self.eng.scan(self.ev["id"], "x" * 43, "dev1", a)["result"], "forged")
        self.assertEqual(self.eng.scan(self.ev["id"], "short", "dev1", a)["result"], "forged")
        key = tokens.event_key(b"other-master", self.ev["id"], 1)
        fake = tokens.sign(key, uuid.UUID(t["id"]))
        self.assertEqual(self.eng.scan(self.ev["id"], fake, "dev1", a)["result"], "forged")
        wrong = self.eng.scan(self.ev2["id"], t["token"], "dev1", a)
        self.assertEqual((wrong["result"], wrong["ticket_id"]), ("wrong_event", t["id"]))
        self.assertIsNone(self.eng._conn().execute("SELECT used_at FROM tickets WHERE id = ?",
                                                   (self.tickets[1]["id"],)).fetchone()[0])
        t2 = self.tickets[1]
        self.eng._conn().execute("UPDATE tickets SET void = 1 WHERE id = ?", (t2["id"],))
        self.assertEqual(self.eng.scan(self.ev["id"], t2["token"], "dev1", a)["result"], "void")

    def test_scan_resend_is_idempotent(self):
        t = self.tickets[0]
        a = "2030-03-10T12:00:00Z"
        r1 = self.eng.scan(self.ev["id"], t["token"], "dev1", a)
        r2 = self.eng.scan(self.ev["id"], t["token"], "dev1", a)
        self.assertEqual(r1, r2)
        self.assertEqual(r1["result"], "accepted")
        n = self.eng._conn().execute("SELECT COUNT(*) FROM scan_logs WHERE ticket_id = ?", (t["id"],)).fetchone()[0]
        self.assertEqual(n, 1)

    def test_offline_sync_earlier_scan_wins(self):
        t = self.tickets[0]
        late = "2030-03-10T12:05:00+00:00"
        early = "2030-03-10T12:01:00+00:00"
        self.assertEqual(self.eng.scan(self.ev["id"], t["token"], "devB", late)["result"], "accepted")
        res = self.eng.sync_scans(self.ev["id"], "devA", [{"token": t["token"], "scanned_at": early}])
        self.assertEqual(res, [{"token": t["token"], "result": "accepted"}])
        c = self.eng._conn()
        self.assertEqual(c.execute("SELECT used_at FROM tickets WHERE id = ?", (t["id"],)).fetchone()[0],
                         "2030-03-10T12:01:00.000000Z")
        logs = dict(c.execute("SELECT device_id, result FROM scan_logs WHERE ticket_id = ?", (t["id"],)).fetchall())
        self.assertEqual(logs, {"devA": "accepted", "devB": "duplicate"})
        again = self.eng.sync_scans(self.ev["id"], "devA", [{"token": t["token"], "scanned_at": early}])
        self.assertEqual(again, res)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM scan_logs WHERE ticket_id = ?", (t["id"],)).fetchone()[0], 2)

    def test_sync_batch_out_of_order(self):
        t = self.tickets[1]
        scans = [{"token": t["token"], "scanned_at": "2030-03-10T12:09:00Z"},
                 {"token": t["token"], "scanned_at": "2030-03-10T12:02:00Z"},
                 {"token": "bogus" * 8 + "abc", "scanned_at": "2030-03-10T12:03:00Z"}]
        res = self.eng.sync_scans(self.ev["id"], "devC", scans)
        self.assertEqual([r["result"] for r in res], ["duplicate", "accepted", "forged"])
        self.assertEqual([r["token"] for r in res], [s["token"] for s in scans])


if __name__ == "__main__":
    unittest.main()
