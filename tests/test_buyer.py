"""Buyer details: name, email and phone at checkout, the per-event phone setting, strict event dates, the venue-only
attendee list (personal data), the SQLite upgrade of an older database file, and the browser form's markup.

The rules themselves are tested in tests/test_validation.py; this file tests that they are wired in and that the
promises around them hold (server is the authority, personal data stays with the venue, door sales and free tickets
are unchanged).
"""
import os
import re
import sqlite3
import sys
import tempfile
import unittest
import uuid
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_support import BUYER, MASTER, STARTS, T0, ApiCase, Clock, EngineCase, EngineError, api, call  # noqa: E402
from kronvenue import buyer, db, i18n, validation  # noqa: E402
from kronvenue.engine import Engine  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NAME, EMAIL, PHONE = "Zorzon Quibble-Țurcanu", "zorzon.quibble@example.ro", "0733 987 654"
E164 = "+40733987654"


def iso_z(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


# =========================================================================== engine

class EngineBuyer(EngineCase):
    def test_reserve_keeps_the_tidy_name_and_the_e164_phone(self):
        ev = self.event(self.venue())
        o = self.eng.reserve(ev["id"], "Ion@Example.RO", 2, "buyer-key-1", buyer_name="  Ștefan   Țurcanu ",
                             buyer_phone="(0722) 123.456")
        self.assertEqual((o["buyer_name"], o["buyer_phone"], o["buyer_email"]), ("Ștefan Țurcanu", "+40722123456", "ion@example.ro"))
        again = self.eng.get_order(o["id"])
        self.assertEqual((again["buyer_name"], again["buyer_phone"]), ("Ștefan Țurcanu", "+40722123456"))

    def test_reserve_without_buyer_details_still_works_as_before(self):
        """Door sales and old callers pass neither: nothing is required of the engine."""
        ev = self.event(self.venue())
        o = self.eng.reserve(ev["id"], "pos-abc-0@pos.kronvenue.invalid", 1, "pos-abc-0", door_sale=True)
        self.assertEqual((o["buyer_name"], o["buyer_phone"], o["buyer_fee_bani"]), (None, None, 0))
        free = self.event(self.venue(), price=0)
        f = self.eng.reserve(free["id"], "free@example.ro", 2, "free-key-1")
        self.assertEqual((f["status"], len(f["tickets"]), f["buyer_name"]), ("paid", 2, None))

    def test_bad_name_or_phone_is_bad_input_with_the_specific_code(self):
        ev = self.event(self.venue())
        for kw, code, field in (({"buyer_name": "12345"}, "name_invalid", "name"), ({"buyer_name": ""}, "name_required", "name"),
                                ({"buyer_phone": "abc"}, "phone_letters", "phone"), ({"buyer_phone": ""}, "phone_required", "phone"),
                                ({"buyer_phone": "0000000000"}, "phone_junk", "phone")):
            with self.assertRaises(EngineError) as cm:
                self.eng.reserve(ev["id"], "a@example.ro", 1, f"bad-{code}", **kw)
            self.assertEqual(cm.exception.code, "bad_input")
            self.assertEqual((cm.exception.validation.code, cm.exception.validation.field), (code, field))
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 0, "nothing was held")

    def test_the_engine_checks_the_email_with_the_same_strict_rules(self):
        ev = self.event(self.venue())
        for bad in ("a@x", "a..b@x.ro", "a@" + "b" * 64 + ".ro", "a" * 65 + "@x.ro", "a@x.c", "ion@gmail.com\nBcc: x@y.ro"):
            with self.assertRaises(EngineError) as cm:
                self.eng.reserve(ev["id"], bad, 1, "mail-key-1")
            self.assertEqual((cm.exception.code, cm.exception.message), ("bad_input", "a valid email is required"))
        o = self.eng.reserve(ev["id"], "ion@bücher.ro", 1, "mail-key-2")
        self.assertEqual(o["buyer_email"], "ion@xn--bcher-kva.ro")

    def test_idempotent_replay_must_match_the_buyer_details(self):
        ev = self.event(self.venue())
        first = self.eng.reserve(ev["id"], "a@example.ro", 1, "same-key-1", buyer_name="Ion Popescu", buyer_phone="0722 123 456")
        same = self.eng.reserve(ev["id"], "a@example.ro", 1, "same-key-1", buyer_name="  Ion  Popescu", buyer_phone="+40 722 123 456")
        self.assertEqual(same["id"], first["id"], "the same details written differently are the same details")
        for kw in ({"buyer_name": "Ioana Popescu", "buyer_phone": "0722 123 456"},
                   {"buyer_name": "Ion Popescu", "buyer_phone": "0733 123 456"},
                   {"buyer_name": "Ion Popescu"}, {"buyer_phone": "0722 123 456"}, {}):
            with self.assertRaises(EngineError) as cm:
                self.eng.reserve(ev["id"], "a@example.ro", 1, "same-key-1", **kw)
            self.assertEqual((cm.exception.code, cm.exception.message), ("bad_input", "idempotency_key was already used with different details"), kw)
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 1)

    def test_replay_without_details_matches_an_order_without_details(self):
        ev = self.event(self.venue())
        a = self.eng.reserve(ev["id"], "a@example.ro", 1, "plain-key-1")
        self.assertEqual(self.eng.reserve(ev["id"], "a@example.ro", 1, "plain-key-1")["id"], a["id"])
        with self.assertRaises(EngineError):
            self.eng.reserve(ev["id"], "a@example.ro", 1, "plain-key-1", buyer_name="Ion Popescu")

    def test_confirm_paid_keeps_the_details(self):
        ev = self.event(self.venue())
        o = self.eng.reserve(ev["id"], "a@example.ro", 1, "pay-key-1", buyer_name="Ion Popescu", buyer_phone=PHONE)
        self.eng.confirm_paid("psp-1", o["id"], "ref-1")
        paid = self.eng.get_order(o["id"])
        self.assertEqual((paid["status"], paid["buyer_name"], paid["buyer_phone"]), ("paid", "Ion Popescu", E164))


class EngineEvents(EngineCase):
    def test_phone_is_required_by_default_and_a_venue_can_turn_it_off(self):
        vid = self.venue()
        on = self.eng.create_event(vid, "A", STARTS, 10, 1000)
        off = self.eng.create_event(vid, "B", STARTS, 10, 1000, require_phone=False)
        self.assertIs(on["require_phone"], True)
        self.assertIs(off["require_phone"], False)
        self.assertIs(self.eng.get_event(off["id"])["require_phone"], False)
        self.assertEqual(self.eng.publish_event(off["id"])["require_phone"], False)
        for bad in ("no", 0, 1, None, "false"):
            self.assertEqual(self.code(lambda: self.eng.create_event(vid, "C", STARTS, 10, 1000, require_phone=bad)), "bad_input")

    def test_event_dates_use_the_strict_rules(self):
        vid = self.venue()
        make = lambda when: self.eng.create_event(vid, "T", when, 10, 1000)  # noqa: E731
        # no offset = Romanian time: summer +03:00, winter +02:00
        self.assertEqual(make("2030-06-01T20:00:00")["starts_at"], "2030-06-01T17:00:00.000000Z")
        self.assertEqual(make("2030-12-01T20:00:00")["starts_at"], "2030-12-01T18:00:00.000000Z")
        self.assertEqual(make("2030-06-01T20:00:00+00:00")["starts_at"], "2030-06-01T20:00:00.000000Z")
        for when, code in ((iso_z(T0), "date_in_past"), ("2020-01-01T00:00:00Z", "date_in_past"),
                           (iso_z(T0 + timedelta(days=730, seconds=1)), "date_too_far"), ("2100-01-01T00:00:00Z", "date_too_far"),
                           ("2030-02-30T20:00:00Z", "date_invalid"), ("2030-06-01", "date_invalid"), ("tomorrow", "date_invalid"),
                           ("2030-03-31T03:30:00", "date_invalid"),   # the hour the clocks skip, 31 March 2030
                           (None, "date_required"), ("", "date_required"), (5, "date_invalid")):
            with self.assertRaises(EngineError) as cm:
                make(when)
            self.assertEqual(cm.exception.code, "bad_input", when)
            self.assertEqual((cm.exception.validation.code, cm.exception.validation.field), (code, "starts_at"), when)
        self.assertIsNotNone(make(iso_z(T0 + timedelta(days=730))))
        self.assertIsNotNone(make(iso_z(T0 + timedelta(seconds=1))))

    def test_the_old_messages_still_say_what_they_said(self):
        vid = self.venue()
        with self.assertRaises(EngineError) as cm:
            self.eng.create_event(vid, "T", "2020-01-01T00:00:00Z", 10, 1000)
        self.assertEqual(cm.exception.message, "starts_at must be in the future")
        with self.assertRaises(EngineError) as cm:
            self.eng.create_event(vid, "T", "nonsense", 10, 1000)
        self.assertEqual(cm.exception.message, "starts_at is not a valid ISO-8601 time")


class EngineAttendees(EngineCase):
    def setUp(self):
        super().setUp()
        self.vid = self.venue()
        self.ev = self.event(self.vid)

    def buy(self, key, name="Ion Popescu", phone="0722 123 456", email="a@example.ro", qty=1, ev=None):
        self.clock.t += 1   # orders are listed oldest first: give each its own second
        return self.eng.reserve((ev or self.ev)["id"], email, qty, key, buyer_name=name, buyer_phone=phone)

    def test_the_owner_sees_name_email_phone_qty_and_status_and_nothing_else(self):
        o = self.buy("att-1", qty=2)
        self.eng.confirm_paid("psp-att-1", o["id"], "ref-att-1")
        self.buy("att-2", name="Ana Ionescu", phone="0745 000 111", email="ana@example.ro")
        res = self.eng.list_attendees(self.vid, self.ev["id"])
        self.assertEqual(res["event_id"], self.ev["id"])
        self.assertFalse(res["more"])
        self.assertEqual(res["attendees"], [
            {"name": "Ion Popescu", "email": "a@example.ro", "phone": "+40722123456", "qty": 2, "status": "paid"},
            {"name": "Ana Ionescu", "email": "ana@example.ro", "phone": "+40745000111", "qty": 1, "status": "pending"}])
        self.assertNotIn(o["id"], str(res), "an order id opens the tickets: it is never part of the list")

    def test_another_venues_event_is_not_found_exactly_like_an_unknown_one(self):
        other = self.venue()
        self.buy("att-3")
        with self.assertRaises(EngineError) as foreign:
            self.eng.list_attendees(other, self.ev["id"])
        with self.assertRaises(EngineError) as unknown:
            self.eng.list_attendees(other, str(uuid.uuid4()))
        self.assertEqual((foreign.exception.code, foreign.exception.message), (unknown.exception.code, unknown.exception.message))
        self.assertEqual(foreign.exception.code, "not_found")
        with self.assertRaises(EngineError):
            self.eng.list_attendees(str(uuid.uuid4()), self.ev["id"])

    def test_expired_holds_and_door_sales_are_not_attendees(self):
        self.buy("att-4")
        stale = self.buy("att-5", name="Late Comer", email="late@example.ro")
        self.clock.t += 601
        self.eng.expire_holds()
        self.assertEqual(self.eng.get_order(stale["id"])["status"], "expired")
        self.assertEqual(self.eng.list_attendees(self.vid, self.ev["id"])["attendees"], [], "abandoned holds are not attendees")
        fresh = self.buy("att-6", name="Fresh Buyer", email="fresh@example.ro")
        self.eng.reserve(self.ev["id"], "pos-1-0@pos.kronvenue.invalid", 1, "pos-1-0", door_sale=True)
        everything = self.eng.list_attendees(self.vid, self.ev["id"])["attendees"]
        self.assertEqual(len(everything), 2, "a door sale is an order like any other for the engine")
        only_buyers = self.eng.list_attendees(self.vid, self.ev["id"], skip_email_suffix="@pos.kronvenue.invalid")["attendees"]
        self.assertEqual([a["name"] for a in only_buyers], ["Fresh Buyer"])
        self.assertEqual(self.eng.get_order(fresh["id"])["status"], "pending")
        # the suffix is matched literally: LIKE wildcards in it do nothing special
        self.assertEqual(len(self.eng.list_attendees(self.vid, self.ev["id"], skip_email_suffix="%")["attendees"]), 2)
        self.assertEqual(len(self.eng.list_attendees(self.vid, self.ev["id"], skip_email_suffix="_@pos.kronvenue.invalid")["attendees"]), 2)

    def test_status_filter_and_paging(self):
        for i in range(5):
            o = self.buy(f"page-{i}", name=f"Person Number-{chr(65 + i)}", email=f"p{i}@example.ro")
            if i % 2 == 0:
                self.eng.confirm_paid(f"psp-page-{i}", o["id"], f"ref-page-{i}")
        paid = self.eng.list_attendees(self.vid, self.ev["id"], status="paid")["attendees"]
        self.assertEqual([a["name"] for a in paid], ["Person Number-A", "Person Number-C", "Person Number-E"])
        first = self.eng.list_attendees(self.vid, self.ev["id"], limit=2)
        self.assertEqual((len(first["attendees"]), first["more"]), (2, True))
        last = self.eng.list_attendees(self.vid, self.ev["id"], limit=2, offset=4)
        self.assertEqual(([a["name"] for a in last["attendees"]], last["more"]), (["Person Number-E"], False))
        rest = self.eng.list_attendees(self.vid, self.ev["id"], limit=10, offset=2)
        self.assertEqual(len(rest["attendees"]), 3)
        for kw in ({"limit": 0}, {"limit": 1001}, {"limit": "5"}, {"offset": -1}, {"status": "expired"}, {"status": "x"}):
            self.assertEqual(self.code(lambda: self.eng.list_attendees(self.vid, self.ev["id"], **kw)), "bad_input", kw)

    def test_older_orders_without_details_are_listed_with_nulls(self):
        self.eng.reserve(self.ev["id"], "old@example.ro", 1, "old-1")
        self.assertEqual(self.eng.list_attendees(self.vid, self.ev["id"])["attendees"],
                         [{"name": None, "email": "old@example.ro", "phone": None, "qty": 1, "status": "pending"}])


# =========================================================================== SQLite upgrade

class SqliteUpgrade(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = os.path.join(self._tmp.name, "old.db")

    def tearDown(self):
        self._tmp.cleanup()

    def old_database(self):
        """A database file made before this change: the schema without the three new columns, with an event and an order."""
        old = "\n".join(line for line in db.SCHEMA.splitlines() if not re.search(r"\b(buyer_name|buyer_phone|require_phone)\b", line))
        conn = sqlite3.connect(self.path, isolation_level=None)
        conn.executescript(old)
        cols = lambda t: {r[1] for r in conn.execute(f"PRAGMA table_info({t})")}  # noqa: E731
        self.assertNotIn("require_phone", cols("events"))
        self.assertNotIn("buyer_name", cols("orders"))
        conn.execute("INSERT INTO venues (id, owner_email, api_key_hash, name, capacity, created_at) VALUES "
                     "('v1', 'o@example.ro', 'h1', 'Old Club', 100, '2029-01-01T00:00:00.000000Z')")
        conn.execute("INSERT INTO events (id, venue_id, title, starts_at, capacity, price_bani, status, tier) VALUES "
                     "('e1', 'v1', 'Old Concert', '2030-06-01T20:00:00.000000Z', 50, 3000, 'published', 'standard')")
        conn.execute("INSERT INTO orders (id, event_id, buyer_email, qty, subtotal_bani, buyer_fee_bani, total_bani, status, "
                     "idempotency_key, hold_expires_at, created_at) VALUES ('o1', 'e1', 'old@example.ro', 1, 3000, 180, 3180, "
                     "'pending', 'old-key-1', '2030-03-10T12:10:00.000000Z', '2030-03-10T12:00:00.000000Z')")
        conn.execute("UPDATE events SET sold = 1 WHERE id = 'e1'")
        conn.close()

    def test_an_existing_file_gets_the_columns_and_keeps_working(self):
        self.old_database()
        eng = Engine(self.path, MASTER, clock=Clock())
        self.addCleanup(eng.close)
        ev = eng.get_event("e1")
        self.assertIs(ev["require_phone"], True, "an event that existed keeps asking for a phone: the default")
        old = eng.get_order("o1")
        self.assertEqual((old["buyer_email"], old["buyer_name"], old["buyer_phone"]), ("old@example.ro", None, None))
        self.assertEqual(eng.reserve("e1", "old@example.ro", 1, "old-key-1")["id"], "o1", "an old order replays as before")
        eng.clock.t += 5   # after the old order
        new = eng.reserve("e1", "new@example.ro", 1, "new-key-1", buyer_name="Ion Popescu", buyer_phone=PHONE)
        self.assertEqual(new["buyer_phone"], E164)
        rows = eng.list_attendees("v1", "e1")["attendees"]
        self.assertEqual([(a["name"], a["email"]) for a in rows], [(None, "old@example.ro"), ("Ion Popescu", "new@example.ro")])

    def test_the_upgrade_is_safe_to_run_again_and_after_a_race(self):
        self.old_database()
        conn = db.connect(self.path)
        self.addCleanup(conn.close)
        db.create_schema(conn)
        db.create_schema(conn)
        db.upgrade(conn)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(orders)")} | {r[1] for r in conn.execute("PRAGMA table_info(events)")}
        self.assertTrue({"buyer_name", "buyer_phone", "require_phone"} <= cols)
        # another process added a column between the check and the ALTER: that is not an error
        other = db.connect(self.path)
        self.addCleanup(other.close)

        class Racing:
            """Reports the column as missing, so upgrade() runs the ALTER and the database says 'duplicate column'."""
            def execute(self, sql, *a):
                if sql.startswith("PRAGMA"):
                    return []
                return other.execute(sql, *a)
        db.upgrade(Racing())

    def test_the_check_constraint_keeps_the_flag_a_boolean(self):
        self.old_database()
        db.create_schema(db.connect(self.path))
        conn = sqlite3.connect(self.path)
        self.addCleanup(conn.close)
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE events SET require_phone = 2")

    def test_a_fresh_database_has_the_columns_from_the_start(self):
        eng = Engine(os.path.join(self._tmp.name, "new.db"), MASTER, clock=Clock())
        self.addCleanup(eng.close)
        conn = eng._conn()
        self.assertIn("require_phone", {r[1] for r in conn.execute("PRAGMA table_info(events)")})
        self.assertEqual([c[0] for c in db.ADDED_COLUMNS if c[0] == "orders"], ["orders", "orders"])

    def test_the_postgres_migration_adds_the_same_columns(self):
        with open(os.path.join(ROOT, "migrations", "004_buyer.sql"), encoding="utf-8") as f:
            sql = f.read()
        for table, column, _decl in db.ADDED_COLUMNS:
            self.assertRegex(sql, rf"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column}\b")
        self.assertIn("require_phone boolean NOT NULL DEFAULT true", sql)
        self.assertEqual(sql.count("IF NOT EXISTS"), len(db.ADDED_COLUMNS) + 1, "re-runnable, with the attendee index")
        self.assertNotRegex(sql, r"(?im)^\s*(drop|delete|truncate)\b")


# =========================================================================== HTTP: checkout

class Checkout(ApiCase):
    def setUp(self):
        super().setUp()
        self.key = self.venue()
        self.ev = self.event(self.key, price=3000)

    def post(self, ev=None, lang=None, **over):
        body = {"event_id": (ev or self.ev)["id"], "name": NAME, "email": EMAIL, "phone": PHONE, "qty": 1,
                "idempotency_key": f"k-{uuid.uuid4()}"}
        body.update(over)
        body = {k: v for k, v in body.items() if v is not ...}      # ... = leave the field out
        return self.req("POST", "/api/checkout" + (f"?lang={lang}" if lang else ""), body=body)

    def attendees(self, ev=None, key=None, **params):
        qs = "&".join(f"{k}={v}" for k, v in params.items())
        return self.req("GET", f"/api/events/{(ev or self.ev)['id']}/attendees" + (f"?{qs}" if qs else ""),
                        headers={"X-Venue-Key": key or self.key})

    def test_a_complete_checkout_stores_what_the_buyer_typed_tidied(self):
        r = self.post(name="  Zorzon   Quibble-Țurcanu ", phone=" (0733) 987.654 ", email="Zorzon.Quibble@EXAMPLE.ro")
        self.assertEqual(r.status, 200, r.text)
        row = self.attendees().json()["attendees"][0]
        self.assertEqual(row, {"name": NAME, "email": EMAIL, "phone": E164, "qty": 1, "status": "pending"})

    def test_each_missing_or_bad_field_answers_its_own_code_and_names_the_field(self):
        cases = [({"name": ...}, "name_required", "name"), ({"name": ""}, "name_required", "name"), ({"name": "   "}, "name_required", "name"),
                 ({"name": "1234"}, "name_invalid", "name"), ({"name": "<b>x</b>"}, "name_invalid", "name"),
                 ({"name": "A"}, "name_too_short", "name"), ({"name": "A" + "b" * 80}, "name_too_long", "name"),
                 ({"name": None}, "name_required", "name"), ({"name": 7}, "name_invalid", "name"),
                 ({"email": ...}, "email_required", "email"), ({"email": ""}, "email_required", "email"),
                 ({"email": "ion"}, "email_invalid", "email"), ({"email": "a@x"}, "email_invalid", "email"),
                 ({"email": "a b@x.ro"}, "email_invalid", "email"), ({"email": "a" * 70 + "@x.ro"}, "email_too_long", "email"),
                 ({"phone": ...}, "phone_required", "phone"), ({"phone": ""}, "phone_required", "phone"), ({"phone": None}, "phone_required", "phone"),
                 ({"phone": "abc"}, "phone_letters", "phone"), ({"phone": "072212"}, "phone_too_short", "phone"),
                 ({"phone": "07221234567"}, "phone_too_long", "phone"), ({"phone": "0000000000"}, "phone_junk", "phone"),
                 ({"phone": "0712345678"}, "phone_invalid", "phone"), ({"phone": 722123456}, "phone_invalid", "phone")]
        for over, code, field in cases:
            with self.subTest(over=over):
                r = self.post(**over)
                self.assertEqual(r.status, 400, r.text)
                d = r.json()
                self.assertEqual((d["error"], d["field"]), (code, field))
                self.assertEqual(set(d) - {"suggestion"}, {"error", "message", "field"})
        self.assertEqual(self.engine.get_event(self.ev["id"])["sold"], 0, "a refused checkout holds nothing")

    def test_the_first_wrong_field_in_form_order_is_the_one_reported(self):
        r = self.post(name="1", email="nope", phone="abc")
        self.assertEqual(r.json()["field"], "name")
        r = self.post(email="nope", phone="abc")
        self.assertEqual(r.json()["field"], "email")

    def test_messages_come_in_both_languages(self):
        for lang, table in (("ro", i18n.RO), ("en", i18n.EN)):
            for over, code in (({"phone": "abc"}, "phone_letters"), ({"name": "1234"}, "name_invalid"), ({"email": "ion"}, "email_invalid"),
                               ({"phone": ...}, "phone_required")):
                d = self.post(lang=lang, **over).json()
                self.assertEqual(d["message"], table[f"buyer.err_{code}"], (lang, code))
        self.assertNotEqual(i18n.RO["buyer.err_phone_letters"], i18n.EN["buyer.err_phone_letters"])
        accept = self.req("POST", "/api/checkout", headers={"Accept-Language": "en"}, body={
            "event_id": self.ev["id"], "name": "x", "email": EMAIL, "phone": PHONE, "qty": 1, "idempotency_key": "accept-lang-1"})
        self.assertEqual(accept.json()["message"], i18n.EN["buyer.err_name_too_short"])

    def test_a_typo_is_suggested_on_a_refused_address_and_never_corrected(self):
        d = self.post(email="ion@gmail").json()
        self.assertEqual((d["error"], d["field"], d["suggestion"]), ("email_invalid", "email", "ion@gmail.com"))
        self.assertEqual(self.post(email="ion@gmail,com").json()["suggestion"], "ion@gmail.com")
        self.assertNotIn("suggestion", self.post(email="a b@x.ro").json())
        # a well-formed address with a likely typo is accepted exactly as typed: the browser asks, the server never changes it
        r = self.post(email="ion@gmial.com")
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual(self.attendees().json()["attendees"][0]["email"], "ion@gmial.com")

    def test_replay_with_the_same_details_returns_the_same_order(self):
        body = {"event_id": self.ev["id"], "name": NAME, "email": EMAIL, "phone": PHONE, "qty": 2, "idempotency_key": "replay-key-0001"}
        first = self.req("POST", "/api/checkout", body=body).json()
        again = self.req("POST", "/api/checkout", body={**body, "phone": "+40 733 987 654", "name": "  " + NAME}).json()
        self.assertEqual(again["order_id"], first["order_id"])
        self.assertEqual(self.engine.get_event(self.ev["id"])["sold"], 2)

    def test_replay_with_other_details_is_refused(self):
        body = {"event_id": self.ev["id"], "name": NAME, "email": EMAIL, "phone": PHONE, "qty": 1, "idempotency_key": "replay-key-0002"}
        first = self.req("POST", "/api/checkout", body=body).json()
        for change in ({"name": "Someone Else"}, {"phone": "0722 123 456"}, {"email": "other@example.ro"}, {"qty": 2}):
            r = self.req("POST", "/api/checkout", body={**body, **change})
            self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"), change)
            self.assertNotIn(first["order_id"], r.text)
        self.assertEqual(self.engine.get_event(self.ev["id"])["sold"], 1)

    def test_a_free_event_still_issues_tickets_at_once(self):
        free = self.event(self.key, "Jazz", price=0)
        r = self.post(ev=free, qty=3)
        d = r.json()
        self.assertEqual((r.status, d["status"], len(d["tickets"])), (200, "paid", 3))
        self.assertEqual(self.attendees(ev=free).json()["attendees"][0]["status"], "paid")
        self.assertTrue(os.path.exists(os.path.join(self.outbox, f"order-{d['order_id']}.eml")))

    def test_throwaway_domains_are_refused_only_when_the_server_is_told_to(self):
        self.assertEqual(self.post(email="x@mailinator.com").status, 200)
        strict = api.create_app(self.engine, env={"KRONVENUE_ENV": "test", "KRONVENUE_BLOCK_DISPOSABLE_EMAIL": "1"},
                                provider=self.provider, outbox_dir=self.outbox, limits=self.limits)
        r = call(strict, "POST", "/api/checkout", body={"event_id": self.ev["id"], "name": NAME, "email": "y@mailinator.com",
                                                        "phone": PHONE, "qty": 1, "idempotency_key": "strict-key-1"})
        self.assertEqual((r.status, r.json()["error"], r.json()["field"]), (400, "email_disposable", "email"))

    def test_the_hold_and_the_total_are_untouched_by_the_extra_fields(self):
        r = self.post(qty=2).json()
        self.assertEqual((r["status"], r["qty"], r["total_bani"]), ("pending", 2, r["subtotal_bani"] + r["buyer_fee_bani"]))
        self.assertEqual(r["subtotal_bani"], 6000)
        paid = self.req("POST", r["payment"]["test_complete_path"]).json()
        self.assertEqual((paid["status"], len(paid["tickets"])), ("paid", 2))


class PhoneIsOptionalWhenTheVenueTurnsItOff(ApiCase):
    def setUp(self):
        super().setUp()
        self.key = self.venue()
        r = self.req("POST", "/api/events", headers={"X-Venue-Key": self.key}, body={
            "title": "No phone", "starts_at": STARTS, "capacity": 20, "price_bani": 2000, "require_phone": False})
        self.assertEqual(r.status, 201, r.text)
        self.ev = r.json()
        self.assertEqual(self.req("POST", f"/api/events/{self.ev['id']}/publish", headers={"X-Venue-Key": self.key}).status, 200)

    def co(self, **over):
        body = {"event_id": self.ev["id"], "name": "Ion Popescu", "email": "ion@example.ro", "qty": 1, "idempotency_key": f"k-{uuid.uuid4()}"}
        body.update(over)
        return self.req("POST", "/api/checkout", body={k: v for k, v in body.items() if v is not ...})

    def test_the_setting_is_stored_and_public(self):
        self.assertIs(self.ev["require_phone"], False)
        self.assertIs(self.req("GET", f"/api/public/events/{self.ev['id']}").json()["require_phone"], False)
        listed = self.req("GET", "/api/public/events").json()["events"]
        self.assertEqual([e["require_phone"] for e in listed], [False])
        dash = self.req("GET", "/api/venues/me/dashboard", headers={"X-Venue-Key": self.key}).json()
        self.assertIs(dash["events"][0]["event"]["require_phone"], False)

    def test_checkout_works_without_a_phone(self):
        for blank in (..., "", "   ", None):
            r = self.co(phone=blank)
            self.assertEqual(r.status, 200, (blank, r.text))
        rows = self.req("GET", f"/api/events/{self.ev['id']}/attendees", headers={"X-Venue-Key": self.key}).json()["attendees"]
        self.assertEqual({a["phone"] for a in rows}, {None})

    def test_a_phone_that_is_given_must_still_be_valid(self):
        r = self.co(phone="abc")
        self.assertEqual((r.status, r.json()["error"], r.json()["field"]), (400, "phone_letters", "phone"))
        r = self.co(phone="0000000000")
        self.assertEqual(r.json()["error"], "phone_junk")
        r = self.co(phone="0733 987 654")
        self.assertEqual(r.status, 200)
        rows = self.req("GET", f"/api/events/{self.ev['id']}/attendees", headers={"X-Venue-Key": self.key}).json()["attendees"]
        self.assertEqual([a["phone"] for a in rows], [E164])

    def test_name_and_email_are_still_required(self):
        self.assertEqual(self.co(name=...).json()["error"], "name_required")
        self.assertEqual(self.co(email=...).json()["error"], "email_required")

    def test_the_default_is_to_ask(self):
        ev = self.event(self.key)
        self.assertIs(ev["require_phone"], True)
        r = self.req("POST", "/api/checkout", body={"event_id": ev["id"], "name": "Ion Popescu", "email": "ion@example.ro", "qty": 1,
                                                    "idempotency_key": "default-ask-1"})
        self.assertEqual((r.status, r.json()["error"]), (400, "phone_required"))

    def test_the_setting_must_be_a_boolean(self):
        h = {"X-Venue-Key": self.key}
        for bad in ("false", "no", 0, 1, None, [], {}):
            r = self.req("POST", "/api/events", headers=h, body={"title": "x", "starts_at": STARTS, "capacity": 5, "price_bani": 100,
                                                                 "require_phone": bad})
            self.assertEqual((r.status, r.json()["error"], r.json()["field"]), (400, "bad_input", "require_phone"), bad)
        ok = self.req("POST", "/api/events", headers=h, body={"title": "x", "starts_at": STARTS, "capacity": 5, "price_bani": 100,
                                                              "require_phone": True})
        self.assertEqual((ok.status, ok.json()["require_phone"]), (201, True))

    def test_a_seat_map_event_follows_the_same_rule(self):
        h = {"X-Venue-Key": self.key}
        ev = self.req("POST", "/api/events", headers=h, body={"title": "Cinema", "starts_at": STARTS, "capacity": 8, "price_bani": 1500,
                                                              "require_phone": False}).json()
        lay = self.req("POST", f"/api/events/{ev['id']}/layout", headers=h, body={"kind": "screening_room", "rows": 2, "seats_first_row": 4})
        self.assertEqual(lay.status, 200, lay.text)
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/publish", headers=h).status, 200)
        body = {"event_id": ev["id"], "name": "Ion Popescu", "email": "ion@example.ro", "qty": 1, "seats": ["A1"],
                "idempotency_key": "seat-key-0001"}
        self.assertEqual(self.req("POST", "/api/checkout", body=body).status, 200)


class SeatedCheckout(ApiCase):
    def test_seat_checkout_has_the_same_rules_and_errors(self):
        key = self.venue()
        h = {"X-Venue-Key": key}
        ev = self.req("POST", "/api/events", headers=h, body={"title": "Cinema", "starts_at": STARTS, "capacity": 8, "price_bani": 1500}).json()
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/layout", headers=h,
                                  body={"kind": "screening_room", "rows": 2, "seats_first_row": 4}).status, 200)
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/publish", headers=h).status, 200)
        base = {"event_id": ev["id"], "name": NAME, "email": EMAIL, "phone": PHONE, "qty": 1, "seats": ["B2"], "idempotency_key": "seat-key-0001"}
        for over, code, field in (({"name": ""}, "name_required", "name"), ({"email": "x"}, "email_invalid", "email"),
                                  ({"phone": "abc"}, "phone_letters", "phone"), ({"phone": ""}, "phone_required", "phone")):
            r = self.req("POST", "/api/checkout", body={**base, **over})
            self.assertEqual((r.status, r.json()["error"], r.json()["field"]), (400, code, field), over)
        r = self.req("POST", "/api/checkout?lang=en", body=base)
        self.assertEqual(r.status, 200, r.text)
        rows = self.req("GET", f"/api/events/{ev['id']}/attendees", headers=h).json()["attendees"]
        self.assertEqual(rows, [{"name": NAME, "email": EMAIL, "phone": E164, "qty": 1, "status": "pending"}])
        # a replay with another phone is refused, with the same one it is the same order
        self.assertEqual(self.req("POST", "/api/checkout", body={**base, "phone": "0722 123 456"}).status, 400)
        self.assertEqual(self.req("POST", "/api/checkout", body=base).status, 200)
        self.assertEqual(self.engine.get_event(ev["id"])["sold"], 1)


# =========================================================================== HTTP: event dates

class EventDates(ApiCase):
    def setUp(self):
        super().setUp()
        self.key = self.venue()
        self.h = {"X-Venue-Key": self.key}

    def make(self, starts_at, lang=None):
        return self.req("POST", "/api/events" + (f"?lang={lang}" if lang else ""), headers=self.h,
                        body={"title": "T", "starts_at": starts_at, "capacity": 10, "price_bani": 100})

    def test_codes_fields_and_languages(self):
        for when, code in ((iso_z(T0 - timedelta(days=1)), "date_in_past"), (iso_z(T0 + timedelta(days=731)), "date_too_far"),
                           ("2030-02-30T20:00:00Z", "date_invalid"), ("soon", "date_invalid"), ("", "date_required"), (None, "date_required")):
            for lang, table in (("ro", i18n.RO), ("en", i18n.EN)):
                r = self.make(when, lang)
                d = r.json()
                self.assertEqual((r.status, d["error"], d["field"]), (400, code, "starts_at"), when)
                self.assertEqual(d["message"], table[f"buyer.err_{code}"], (when, lang))
        self.assertEqual(self.make(None).json()["error"], "date_required")

    def test_a_start_without_an_offset_is_romanian_time(self):
        r = self.make("2030-06-01T20:00:00")
        self.assertEqual((r.status, r.json()["starts_at"]), (201, "2030-06-01T17:00:00.000000Z"))
        r = self.make("2030-12-01T20:00")
        self.assertEqual(r.json()["starts_at"], "2030-12-01T18:00:00.000000Z")

    def test_the_two_year_limit_sits_on_730_days(self):
        self.assertEqual(self.make(iso_z(T0 + timedelta(days=730))).status, 201)
        self.assertEqual(self.make(iso_z(T0 + timedelta(days=730, seconds=1))).json()["error"], "date_too_far")


# =========================================================================== HTTP: the attendee list

class Attendees(ApiCase):
    def setUp(self):
        super().setUp()
        self.a, self.b = self.venue(), self.venue()
        self.ev_a = self.event(self.a, price=3000)
        self.ev_b = self.event(self.b, price=3000)
        self.paid_a = self.pay(self.ev_a, name=NAME, email=EMAIL, phone=PHONE)
        self.paid_b = self.pay(self.ev_b, name="Other Venue Buyer", email="other.venue@example.ro", phone="0745 111 222")

    def pay(self, ev, **who):
        self.clock.t += 1   # the list is oldest first: every order gets its own second
        body = {"event_id": ev["id"], "qty": 1, "idempotency_key": f"k-{uuid.uuid4()}", **who}
        r = self.req("POST", "/api/checkout", body=body)
        self.assertEqual(r.status, 200, r.text)
        order = r.json()
        done = self.req("POST", order["payment"]["test_complete_path"])
        self.assertEqual(done.status, 200, done.text)
        return done.json()

    def get(self, ev, key=None, qs="", **kw):
        headers = {"X-Venue-Key": key} if key else {}
        return self.req("GET", f"/api/events/{ev['id']}/attendees{qs}", headers=headers, **kw)

    def test_the_owner_gets_the_list(self):
        r = self.get(self.ev_a, self.a)
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual(r.json(), {"event_id": self.ev_a["id"], "more": False, "attendees": [
            {"name": NAME, "email": EMAIL, "phone": E164, "qty": 1, "status": "paid"}]})
        self.assertEqual(r.headers["cache-control"], "no-store")
        self.assertIn("noindex", r.headers["x-robots-tag"])
        self.assertEqual(r.headers["content-type"], "application/json; charset=utf-8")

    def test_no_key_a_wrong_key_and_a_scanner_session_get_nothing(self):
        self.assertEqual(self.get(self.ev_a).status, 401)
        self.assertEqual(self.get(self.ev_a, "kv_wrong").status, 401)
        self.assertEqual(self.get(self.ev_a, "").status, 401)
        code = self.req("POST", f"/api/events/{self.ev_a['id']}/door-code", headers={"X-Venue-Key": self.a}).json()["door_code"]
        sess = self.req("POST", "/api/scanner/login", body={"event_id": self.ev_a["id"], "door_code": code}).json()["session"]
        r = self.req("GET", f"/api/events/{self.ev_a['id']}/attendees", headers={"Authorization": f"Bearer {sess}"})
        self.assertEqual(r.status, 401, "door staff do not see the buyers")
        for r in (self.get(self.ev_a), self.get(self.ev_a, "kv_wrong")):
            self.assertNotIn(NAME, r.text)
            self.assertNotIn(E164, r.text)

    def test_idor_another_venues_key_sees_nothing_and_learns_nothing(self):
        mine, theirs = self.get(self.ev_b, self.a), self.get(self.ev_a, self.b)
        unknown = self.get({"id": str(uuid.uuid4())}, self.a)
        for r in (mine, theirs):
            self.assertEqual(r.status, 404)
            self.assertEqual(r.json(), unknown.json(), "an event of another venue looks exactly like an unknown one")
            self.assertNotIn("Other Venue Buyer", r.text)
            self.assertNotIn(NAME, r.text)
        # a draft of the other venue answers the same
        draft = self.event(self.b, publish=False)
        self.assertEqual(self.get(draft, self.a).json(), unknown.json())
        # and each venue still sees its own
        self.assertEqual(self.get(self.ev_b, self.b).json()["attendees"][0]["name"], "Other Venue Buyer")

    def test_idor_ids_that_are_not_ids(self):
        for bad in ("..", "%2e%2e", "a/b", "x" * 80, "1;DROP"):
            r = self.req("GET", f"/api/events/{bad}/attendees", headers={"X-Venue-Key": self.a})
            self.assertIn(r.status, (404, 405), bad)
            self.assertNotIn(NAME, r.text)

    def test_an_order_id_is_not_a_way_in(self):
        r = self.req("GET", f"/api/events/{self.paid_a['order_id']}/attendees", headers={"X-Venue-Key": self.a})
        self.assertEqual(r.status, 404)

    def test_rate_limit_is_per_venue(self):
        self.app.rl["attendees"] = api.RateLimiter(3, 600)
        self.assertEqual([self.get(self.ev_a, self.a).status for _ in range(5)], [200, 200, 200, 429, 429])
        limited = self.get(self.ev_a, self.a)
        self.assertEqual(limited.json()["error"], "rate_limited")
        self.assertIn("retry-after", limited.headers)
        self.assertNotIn(NAME, limited.text)
        self.assertEqual(self.get(self.ev_b, self.b).status, 200, "another venue is not slowed down by this one")
        self.assertEqual(self.get(self.ev_a, self.a, ip="10.9.9.9").status, 429, "changing address does not help")

    def test_the_default_limit_is_modest(self):
        lim = self.app.rl["attendees"]
        self.assertLessEqual(lim.limit, 60)
        self.assertGreaterEqual(lim.window, 60)

    def test_wrong_keys_are_rate_limited_like_everywhere_else(self):
        for _ in range(20):
            self.get(self.ev_a, "kv_guess")
        r = self.get(self.ev_a, "kv_guess")
        self.assertEqual(r.status, 429)

    def test_paging_and_filters_over_http(self):
        for i in range(3):
            self.req("POST", "/api/checkout", body={"event_id": self.ev_a["id"], "name": f"Pending Person-{chr(65 + i)}",
                                                    "email": f"p{i}@example.ro", "phone": "0722 123 456", "qty": 1,
                                                    "idempotency_key": f"page-key-000{i}"})
        everyone = self.get(self.ev_a, self.a).json()["attendees"]
        self.assertEqual(len(everyone), 4)
        self.assertEqual([a["status"] for a in self.get(self.ev_a, self.a, "?status=paid").json()["attendees"]], ["paid"])
        self.assertEqual(len(self.get(self.ev_a, self.a, "?status=pending").json()["attendees"]), 3)
        page = self.get(self.ev_a, self.a, "?limit=3&offset=0").json()
        self.assertEqual((len(page["attendees"]), page["more"]), (3, True))
        page = self.get(self.ev_a, self.a, "?limit=3&offset=3").json()
        self.assertEqual((len(page["attendees"]), page["more"]), (1, False))
        for qs in ("?limit=0", "?limit=1001", "?limit=x", "?offset=-1", "?offset=x", "?status=expired", "?status=nope", "?limit=1.5"):
            r = self.get(self.ev_a, self.a, qs)
            self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"), qs)

    def test_only_get_is_allowed(self):
        for method in ("POST", "PUT", "DELETE"):
            r = self.req(method, f"/api/events/{self.ev_a['id']}/attendees", headers={"X-Venue-Key": self.a}, body={})
            self.assertEqual(r.status, 405, method)
            self.assertEqual(r.headers["allow"], "GET")

    def test_door_sales_and_abandoned_holds_are_not_in_the_list(self):
        self.engine.reserve(self.ev_a["id"], "pos-77-0@pos.kronvenue.invalid", 1, "pos-77-0", door_sale=True)
        self.pay(self.ev_a, name="Second Buyer", email="second@example.ro", phone="0722 000 123")
        abandoned = self.req("POST", "/api/checkout", body={"event_id": self.ev_a["id"], "name": "Gave Up", "email": "gaveup@example.ro",
                                                            "phone": "0722 333 444", "qty": 1, "idempotency_key": "abandoned-key-1"}).json()
        self.clock.t += 700
        self.engine.expire_holds()
        names = [a["name"] for a in self.get(self.ev_a, self.a).json()["attendees"]]
        self.assertEqual(names, [NAME, "Second Buyer"])
        self.assertEqual(self.engine.get_order(abandoned["order_id"])["status"], "expired")

    def test_personal_data_is_nowhere_else(self):
        """Name, email and phone of a buyer appear in exactly one answer: the venue's own attendee list."""
        needles = [NAME, "Quibble", "Țurcanu", EMAIL, "zorzon", PHONE, "987 654", "987654", E164]
        oid, eid = self.paid_a["order_id"], self.ev_a["id"]
        code = self.req("POST", f"/api/events/{eid}/door-code", headers={"X-Venue-Key": self.a}).json()["door_code"]
        sess = self.req("POST", "/api/scanner/login", body={"event_id": eid, "door_code": code}).json()["session"]
        bearer = {"Authorization": f"Bearer {sess}"}
        answers = {
            "public event": self.req("GET", f"/api/public/events/{eid}"),
            "public list": self.req("GET", "/api/public/events"),
            "order api": self.req("GET", f"/api/orders/{oid}"),
            "ticket page": self.req("GET", f"/t/{oid}"),
            "event page": self.req("GET", f"/e/{eid}"),
            "home page": self.req("GET", "/"),
            "dashboard api": self.req("GET", "/api/venues/me/dashboard", headers={"X-Venue-Key": self.a}),
            "venue me": self.req("GET", "/api/venues/me", headers={"X-Venue-Key": self.a}),
            "manifest": self.req("GET", "/api/scanner/manifest", headers=bearer),
            "scan": self.req("POST", "/api/scanner/scan", headers=bearer, body={
                "token": self.paid_a["tickets"][0]["token"], "device_id": "d1", "scanned_at": "2030-03-10T12:00:00Z"}),
            "openapi": self.req("GET", "/api/openapi.json"),
            "developers": self.req("GET", "/developers"),
            "other venue's dashboard": self.req("GET", "/api/venues/me/dashboard", headers={"X-Venue-Key": self.b}),
        }
        for what, r in answers.items():
            self.assertEqual(r.status, 200, what)
            for needle in needles:
                self.assertNotIn(needle, r.text, f"{needle!r} leaked in: {what}")
        # the confirmation email goes to the buyer and carries neither the name nor the phone number
        with open(os.path.join(self.outbox, f"order-{oid}.eml"), encoding="utf-8", errors="replace") as f:
            eml = f.read()
        self.assertIn(f"To: {EMAIL}", eml)
        for needle in (NAME, "Quibble", PHONE, "987 654", E164):
            self.assertNotIn(needle, eml)
        # and the list that does show them is for the venue only
        self.assertIn(EMAIL, self.get(self.ev_a, self.a).text)
        order_keys = set(self.req("GET", f"/api/orders/{oid}").json())
        self.assertFalse({"buyer_name", "buyer_phone", "buyer_email", "name", "phone", "email"} & order_keys)


# =========================================================================== texts and markup

class Texts(unittest.TestCase):
    def test_every_validation_code_has_a_message_in_both_languages(self):
        for code in validation.CODES:
            key = buyer.message_key(code)
            for table in (i18n.RO, i18n.EN):
                self.assertIn(key, table, code)
                self.assertTrue(table[key].strip())
            self.assertNotEqual(i18n.RO[key], i18n.EN[key], code)
        self.assertEqual(i18n.missing_keys(), {"ro_only": [], "en_only": []})

    def test_codes_the_api_can_answer_are_documented_codes(self):
        self.assertTrue(set(buyer.API_CODES) <= set(validation.CODES))
        for code in buyer.API_CODES:
            self.assertRegex(code, r"^(email|phone|name|date)_")

    def test_new_texts_all_sit_under_the_buyer_prefix(self):
        keys = [k for k in i18n.RO if k.startswith("buyer.")]
        self.assertGreater(len(keys), 30)
        for k in keys:
            self.assertEqual(set(re.findall(r"\{(\w+)\}", i18n.RO[k])), set(re.findall(r"\{(\w+)\}", i18n.EN[k])), k)

    def test_the_browser_gets_the_texts_it_needs(self):
        js = i18n.script_js()
        for key in ("buyer.err_phone_too_short", "buyer.did_you_mean", "buyer.err_date_too_far", "buyer.phone_l"):
            self.assertIn(key, js)


class FormMarkup(ApiCase):
    def setUp(self):
        super().setUp()
        self.key = self.venue()

    def page(self, ev, lang="en"):
        r = self.req("GET", f"/e/{ev['id']}?lang={lang}")
        self.assertEqual(r.status, 200)
        return r.text

    def tag(self, page, fid):
        m = re.search(rf'<input id="{fid}"[^>]*>', page)
        self.assertIsNotNone(m, fid)
        return m.group(0)

    def test_the_three_fields_and_their_attributes(self):
        page = self.page(self.event(self.key))
        name, email, phone = (self.tag(page, f) for f in ("name", "email", "phone"))
        self.assertRegex(name, r'type="text"')
        self.assertIn('autocomplete="name"', name)
        self.assertIn('maxlength="80"', name)
        self.assertRegex(email, r'type="email"')
        self.assertIn('autocomplete="email"', email)
        self.assertIn('inputmode="email"', email)
        self.assertIn('autocapitalize="none"', email)
        self.assertRegex(phone, r'type="tel"')
        self.assertIn('autocomplete="tel"', phone)
        self.assertIn('inputmode="tel"', phone)
        for tag in (name, email, phone):
            self.assertIn("required", tag)
            self.assertRegex(tag, r'aria-describedby="[^"]+"')

    def test_describedby_points_at_elements_that_exist(self):
        page = self.page(self.event(self.key))
        for fid in ("name", "email", "phone"):
            ids = re.search(r'aria-describedby="([^"]+)"', self.tag(page, fid)).group(1).split()
            self.assertIn(f"{fid}-msg", ids)
            for i in ids:
                self.assertRegex(page, rf'id="{i}"', f"{fid} describes itself with a missing id {i}")
        self.assertRegex(page, r'<p class="msg" id="email-msg" role="status"></p>')
        self.assertRegex(page, r'id="email-suggest"')
        self.assertIn('id="email-suggest-line" role="status"', page)

    def test_the_phone_is_optional_in_the_markup_when_the_venue_turned_it_off(self):
        h = {"X-Venue-Key": self.key}
        ev = self.req("POST", "/api/events", headers=h, body={"title": "x", "starts_at": STARTS, "capacity": 5, "price_bani": 0,
                                                              "require_phone": False}).json()
        self.req("POST", f"/api/events/{ev['id']}/publish", headers=h)
        page = self.page(ev)
        self.assertNotIn("required", self.tag(page, "phone"))
        self.assertIn('data-require-phone="0"', page)
        self.assertIn(i18n.EN["buyer.phone_l_opt"], page)
        on = self.page(self.event(self.key))
        self.assertIn('data-require-phone="1"', on)
        self.assertNotIn(i18n.EN["buyer.phone_l_opt"], on)

    def test_labels_and_messages_come_in_both_languages(self):
        ev = self.event(self.key)
        ro, en = self.page(ev, "ro"), self.page(ev, "en")
        for key in ("buyer.name_l", "buyer.phone_l", "buyer.privacy", "buyer.phone_hint", "buyer.name_hint"):
            self.assertIn(i18n.RO[key], ro.replace("&#x27;", "'"))
            self.assertIn(i18n.EN[key], en)
        self.assertNotIn("buyer.", ro + en, "no raw key reaches the page")

    def test_the_rules_script_loads_before_the_page_script(self):
        page = self.page(self.event(self.key))
        self.assertLess(page.index('src="/static/validate.js"'), page.index('src="/static/event.js"'))
        start = self.req("GET", "/start").text
        self.assertLess(start.index('src="/static/validate.js"'), start.index('src="/static/start.js"'))

    def test_the_wizard_offers_the_phone_switch_and_the_date_hint(self):
        start = self.req("GET", "/start?lang=en").text
        self.assertRegex(start, r'<input id="require_phone" name="require_phone" type="checkbox" checked')
        self.assertIn(i18n.EN["buyer.f_require_phone"], start)
        self.assertIn(i18n.EN["buyer.date_hint"], start)
        self.assertRegex(start, r'aria-describedby="starts_at-hint starts_at-msg"')

    def test_the_static_script_is_served_and_is_not_inline(self):
        r = self.req("GET", "/static/validate.js")
        self.assertEqual(r.status, 200)
        self.assertIn("javascript", r.headers["content-type"])
        self.assertIn("window.KV_VALID", r.text)
        page = self.page(self.event(self.key))
        self.assertNotRegex(page, r"<script>[^<]")   # the CSP allows no inline script

    def test_the_page_script_has_no_old_email_regex_left(self):
        for name in ("event.js", "start.js"):
            with open(os.path.join(ROOT, "kronvenue", "web", "static", name), encoding="utf-8") as f:
                src = f.read()
            self.assertNotIn("EMAIL_RE", src, name)
            self.assertIn("KV_VALID", src, name)


if __name__ == "__main__":
    unittest.main()
