"""Personal data retention and a person's requests (kronvenue/privacy.py, scripts/retention.py, scripts/privacy.py):
the periods come from the environment and are checked; nothing changes until KRONVENUE_RETENTION=on; buyer contact
data goes from orders 12 months after the event (30 days for an abandoned checkout) while the order and its amounts
stay; an order whose money is still open is never touched; scans, withdrawn and never-confirmed consents and member
codes go at their time; an erasure covers orders of past events, consents, member cards and the outbox, keeps the
upcoming and money-open orders, names the venues to tell and records the request without the address; an erased
buyer is never e-mailed again."""
import io
import json
import os
import sys
import unittest
import uuid
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_support import ApiCase  # noqa: E402
from kronvenue import db, ext_consent, mailer, privacy  # noqa: E402

PHONE_E164 = "+40722123456"
SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")


def _script(name):
    """A script of scripts/, loaded by its path (scripts/ is never put on sys.path: its names would shadow modules)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(f"kv_script_{name}", os.path.join(SCRIPTS, f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


retention_cli = _script("retention")
privacy_cli = _script("privacy")


class Settings(unittest.TestCase):
    def test_periods_come_from_the_environment_and_are_checked(self):
        self.assertEqual(privacy.Periods.from_env({}), privacy.Periods())
        p = privacy.Periods.from_env({"KRONVENUE_KEEP_BUYER_MONTHS": "24", "KRONVENUE_KEEP_CONSENT_YEARS": " 5 "})
        self.assertEqual((p.buyer_months, p.consent_years, p.scans_months), (24, 5, 12))
        for name, bad in (("KRONVENUE_KEEP_BUYER_MONTHS", "0"), ("KRONVENUE_KEEP_SCANS_MONTHS", "x"),
                          ("KRONVENUE_KEEP_UNCONFIRMED_DAYS", "29"), ("KRONVENUE_KEEP_CONSENT_YEARS", "-1")):
            with self.subTest(name=name), self.assertRaises(privacy.PrivacyError):
                privacy.Periods.from_env({name: bad})

    def test_an_unconfirmed_consent_never_goes_before_its_link_expires(self):
        self.assertEqual(privacy.Periods.ENV["unconfirmed_days"][1], ext_consent.CONFIRM_DAYS)

    def test_switched_on_only_on_purpose(self):
        self.assertFalse(privacy.applying({}))
        self.assertFalse(privacy.applying({"KRONVENUE_RETENTION": "off"}))
        self.assertTrue(privacy.applying({"KRONVENUE_RETENTION": "on"}))

    def test_months_are_calendar_months(self):
        t = datetime(2031, 3, 31, 12, tzinfo=timezone.utc)
        self.assertEqual(privacy.months_before(t, 1).date().isoformat(), "2031-02-28")
        self.assertEqual(privacy.months_before(t, 12).date().isoformat(), "2030-03-31")
        self.assertEqual(privacy.months_before(t, 15).date().isoformat(), "2029-12-31")

    def test_erased_and_door_addresses_are_never_mailed(self):
        self.assertTrue(mailer.undeliverable(privacy.ERASED_EMAIL))
        self.assertTrue(mailer.undeliverable("pos-x-0@pos.kronvenue.invalid"))
        self.assertFalse(mailer.undeliverable("ana@example.ro"))


class PrivacyCase(ApiCase):
    limits = {"venue_create": (1000, 3600), "checkout": (1000, 600), "consent_audience": (1000, 600),
              "consent_export": (1000, 600), "consent_token_fail": (1000, 600), "consent_manage": (1000, 600),
              "consent_read": (1000, 600), "consent_write": (1000, 600)}

    def setUp(self):
        super().setUp()
        self.key = self.venue()
        self.h = {"X-Venue-Key": self.key}
        self.ev = self.event(self.key)                                       # starts 2030-06-01 20:00 UTC

    def conn(self):
        c = db.connect(self.engine.db_path)
        self.addCleanup(c.close)
        return c

    def at(self, iso):
        self.clock.t = datetime.fromisoformat(iso).timestamp()
        return datetime.fromisoformat(iso)

    def buy(self, email="ana@example.ro", ev=None, pay=True, **extra):
        body = {"event_id": (ev or self.ev)["id"], "email": email, "qty": 1, "idempotency_key": f"k-{uuid.uuid4()}",
                "name": "Ana Pop", "phone": "0722 123 456", **extra}
        r = self.req("POST", "/api/checkout", body=body)
        self.assertEqual(r.status, 200, r.text)
        o = r.json()
        if pay and o["status"] == "pending":
            self.assertEqual(self.req("POST", o["payment"]["test_complete_path"]).status, 200)
        return o["order_id"]

    def order(self, oid):
        return dict(self.conn().execute("SELECT * FROM orders WHERE id = ?", (oid,)).fetchone())

    def retain(self, now, apply, **periods):
        return privacy.retention_run(self.conn(), now, privacy.Periods(**periods), apply)


class Retention(PrivacyCase):
    def test_contact_data_goes_twelve_months_after_the_event_and_the_order_stays(self):
        oid = self.buy()
        before = self.order(oid)
        self.assertEqual(self.retain(self.at("2031-06-01T19:00:00+00:00"), True)["orders_anonymised"], 0, "not yet")
        now = self.at("2031-06-02T00:00:00+00:00")
        self.assertEqual(self.retain(now, False)["orders_anonymised"], 1)
        self.assertEqual(self.order(oid)["buyer_email"], "ana@example.ro", "a report changes nothing")
        self.assertEqual(self.retain(now, True)["orders_anonymised"], 1)
        after = self.order(oid)
        self.assertEqual((after["buyer_email"], after["buyer_name"], after["buyer_phone"]),
                         (privacy.ERASED_EMAIL, None, None))
        for k in ("status", "qty", "subtotal_bani", "buyer_fee_bani", "total_bani", "paid_at", "psp_ref"):
            self.assertEqual(after[k], before[k], k)
        self.assertEqual(self.conn().execute("SELECT COUNT(*) FROM tickets WHERE order_id = ?", (oid,)).fetchone()[0], 1)
        self.assertEqual(self.retain(now, True)["orders_anonymised"], 0, "once")

    def test_an_abandoned_checkout_goes_after_thirty_days(self):
        oid = self.buy(pay=False)
        self.clock.t += 601
        self.engine.expire_holds()
        self.assertEqual(self.order(oid)["status"], "expired")
        self.assertEqual(self.retain(self.at("2030-04-08T12:00:00+00:00"), True)["orders_anonymised"], 0)
        self.retain(self.at("2030-04-10T12:01:00+00:00"), True)
        self.assertEqual(self.order(oid)["buyer_email"], privacy.ERASED_EMAIL)

    def test_an_order_whose_money_is_open_is_never_touched(self):
        due, failed, double = self.buy(), self.buy("b@example.ro"), self.buy("c@example.ro")
        c = self.conn()
        c.execute("UPDATE orders SET status = 'refund_due' WHERE id = ?", (due,))
        c.execute("INSERT INTO refund_failures (order_id, venue_id, refund_ref, reason, failed_at) VALUES (?,?,?,?,?)",
                  (failed, self.order(failed)["event_id"], "re_x", "expired_or_canceled_card", "2030-06-10T00:00:00.000000Z"))
        c.execute("INSERT INTO payment_exceptions (id, order_id, psp_event_id, psp_ref, amount_bani, kind, status, created_at) "
                  "VALUES (?,?,?,?,?,'duplicate_payment','open',?)",
                  (str(uuid.uuid4()), double, "evt_x", "test-dup", 100, "2030-06-10T00:00:00.000000Z"))
        self.retain(self.at("2032-01-01T00:00:00+00:00"), True)
        for oid in (due, failed, double):
            self.assertNotEqual(self.order(oid)["buyer_email"], privacy.ERASED_EMAIL)
        c.execute("UPDATE refund_failures SET resolved_at = '2032-01-01T00:00:00.000000Z' WHERE order_id = ?", (failed,))
        self.retain(self.at("2032-01-01T00:00:00+00:00"), True)
        self.assertEqual(self.order(failed)["buyer_email"], privacy.ERASED_EMAIL, "settled: it goes too")

    def test_scans_consents_and_member_codes_go_at_their_time(self):
        oid = self.buy(marketing_email=True, marketing_sms=True, consent_version="v1", consent_lang="ro")
        c = self.conn()
        tid = c.execute("SELECT id FROM tickets WHERE order_id = ?", (oid,)).fetchone()[0]
        c.execute("INSERT INTO scan_logs (ticket_id, event_id, device_id, scanned_at, received_at, result) "
                  "VALUES (?,?,?,?,?,'accepted')", (tid, self.ev["id"], "door-1", "2030-06-01T19:50:00.000000Z",
                                                     "2030-06-01T19:50:01.000000Z"))
        c.execute("INSERT INTO member_challenges (id, venue_id, member_id, code_hash, expires_at, created_at) "
                  "VALUES (?,?,NULL,'h',?,?)", (str(uuid.uuid4()), self.order(oid)["event_id"],
                                                "2030-03-10T12:10:00.000000Z", "2030-03-10T12:00:00.000000Z"))
        rows = {r["channel"]: dict(r) for r in c.execute("SELECT * FROM marketing_consents")}
        self.assertIsNone(rows["email"]["confirmed_at"], "double opt-in: waiting for the click")
        r = self.retain(self.at("2030-04-10T12:01:00+00:00"), True)                 # 31 days later
        self.assertEqual((r["consents_deleted"], r["member_codes_deleted"], r["scans_deleted"]), (1, 1, 0))
        self.assertEqual([x[0] for x in c.execute("SELECT channel FROM marketing_consents")], ["sms"])
        c.execute("UPDATE marketing_consents SET withdrawn_at = '2030-05-01T00:00:00.000000Z', "
                  "withdraw_source = 'ticket_page'")
        r = self.retain(self.at("2033-04-30T00:00:00+00:00"), True)
        self.assertEqual((r["consents_deleted"], r["scans_deleted"]), (0, 1), "the proof stays 3 years; scans 12 months")
        self.assertEqual(self.retain(self.at("2033-05-02T00:00:00+00:00"), True)["consents_deleted"], 1)


class Requests(PrivacyCase):
    def setUp(self):
        super().setUp()
        r = self.req("POST", "/api/events", headers=self.h, body={"title": "Toamna", "starts_at": "2030-09-01T20:00:00+00:00",
                                                                "capacity": 50, "price_bani": 3000})
        self.later = r.json()
        self.assertEqual(self.req("POST", f"/api/events/{self.later['id']}/publish", headers=self.h).status, 200)
        mk = {"marketing_email": True, "marketing_sms": True, "consent_version": "v1", "consent_lang": "ro"}
        self.past_order = self.buy(**mk)
        self.next_order = self.buy(ev=self.later)
        self.other = self.buy("eve@example.ro")
        m = self.req("POST", "/api/members", headers=self.h, body={"card_number": "CLUB-0001", "email": "ana@example.ro",
                                                                    "name": "Ana Pop"})
        self.assertEqual(m.status, 201, m.text)
        self.member = m.json()
        self.now = self.at("2030-06-03T12:00:00+00:00")                       # the first event is over, the second not

    def outbox_to(self, email):
        return privacy._outbox_files(self.outbox, email)

    def test_find_gives_the_person_everything_held_for_the_address(self):
        data = privacy.find(self.conn(), " Ana@Example.ro ")
        self.assertEqual(sorted(o["event"] for o in data["orders"]), ["Concert", "Toamna"])
        o = next(o for o in data["orders"] if o["event"] == "Concert")
        self.assertEqual((o["name"], o["phone"], len(o["tickets"])), ("Ana Pop", PHONE_E164, 1))
        self.assertEqual(sorted(x["channel"] for x in data["marketing_consents"]), ["email", "sms"])
        self.assertEqual([(x["card_number"], x["venue"]) for x in data["memberships"]], [("CLUB-0001", "Club QA")])
        self.assertNotIn("eve@example.ro", json.dumps(data))
        with self.assertRaises(privacy.PrivacyError):
            privacy.find(self.conn(), "not an address")

    def test_erase_keeps_upcoming_and_open_money_and_names_the_venues(self):
        self.assertTrue(self.outbox_to("ana@example.ro"), "the ticket e-mails are in the outbox")
        dry = privacy.erase(self.conn(), "ana@example.ro", self.now, dry_run=True, outbox=self.outbox)
        self.assertEqual((dry["orders_anonymised"], dry["consents_deleted"], dry["member_cards_anonymised"]), (1, 2, 1))
        self.assertEqual(self.order(self.past_order)["buyer_email"], "ana@example.ro", "a dry run changes nothing")
        rep = privacy.erase(self.conn(), "ana@example.ro", self.now, outbox=self.outbox)
        self.assertEqual([o["event"] for o in rep["orders_kept_upcoming"]], ["Toamna"])
        self.assertEqual((rep["venues_to_inform"], rep["owns_venue_accounts"]), (["Club QA"], 0))
        past = self.order(self.past_order)
        self.assertEqual((past["buyer_email"], past["buyer_name"], past["buyer_phone"]), (privacy.ERASED_EMAIL, None, None))
        self.assertEqual(self.order(self.next_order)["buyer_email"], "ana@example.ro", "she can still go in and be told")
        self.assertEqual(self.order(self.other)["buyer_email"], "eve@example.ro", "nobody else is touched")
        c = self.conn()
        self.assertEqual(c.execute("SELECT COUNT(*) FROM marketing_consents").fetchone()[0], 0)
        m = dict(c.execute("SELECT * FROM members WHERE id = ?", (self.member["id"],)).fetchone())
        self.assertEqual((m["email"], m["name"], m["active"]), (privacy.ERASED_EMAIL, "", 0))
        self.assertTrue(m["card_number"].startswith(privacy.ERASED_CARD_PREFIX))
        self.assertEqual(self.outbox_to("ana@example.ro"), [])
        self.assertTrue(self.outbox_to("eve@example.ro"), "another buyer's e-mail stays")
        rep = privacy.erase(self.conn(), "ana@example.ro", self.now, include_upcoming=True, outbox=self.outbox)
        self.assertEqual(rep["orders_anonymised"], 1)
        self.assertEqual(self.order(self.next_order)["buyer_email"], privacy.ERASED_EMAIL)
        self.assertEqual([b["order_id"] for b in self.engine.ticket_buyers(self.later["id"])], [],
                         "a date change of the event e-mails nobody at that address")

    def test_an_order_whose_money_is_open_is_kept_on_erasure(self):
        self.conn().execute("UPDATE orders SET status = 'refund_due' WHERE id = ?", (self.past_order,))
        rep = privacy.erase(self.conn(), "ana@example.ro", self.now)
        self.assertEqual(len(rep["orders_kept_money_open"]), 1)
        self.assertEqual(self.order(self.past_order)["buyer_email"], "ana@example.ro")

    def test_a_venue_owner_is_told_not_erased(self):
        owner = self.conn().execute("SELECT owner_email FROM venues").fetchone()[0]
        rep = privacy.erase(self.conn(), owner, self.now)
        self.assertEqual(rep["owns_venue_accounts"], 1)
        self.assertEqual(self.conn().execute("SELECT COUNT(*) FROM venues WHERE owner_email = ?", (owner,)).fetchone()[0], 1)


class Scripts(PrivacyCase):
    def cli(self, mod, argv, env=None):
        out = io.StringIO()
        code = mod.main(argv, out=out, clock=self.clock, env=env if env is not None else {})
        return code, out.getvalue()

    def test_the_nightly_run_reports_until_switched_on(self):
        oid = self.buy()
        self.at("2031-07-01T00:00:00+00:00")
        code, text = self.cli(retention_cli, ["--db", self.engine.db_path])
        self.assertEqual(code, 0, text)
        self.assertIn("would be done", text)
        self.assertIn("1 order(s) anonymised", text)
        self.assertEqual(self.order(oid)["buyer_email"], "ana@example.ro")
        code, text = self.cli(retention_cli, ["--db", self.engine.db_path, "--dry-run"], {"KRONVENUE_RETENTION": "on"})
        self.assertEqual(self.order(oid)["buyer_email"], "ana@example.ro", "--dry-run wins")
        code, text = self.cli(retention_cli, ["--db", self.engine.db_path], {"KRONVENUE_RETENTION": "on"})
        self.assertEqual((code, self.order(oid)["buyer_email"]), (0, privacy.ERASED_EMAIL))
        self.assertNotIn("ana@example.ro", text)
        self.assertEqual(self.cli(retention_cli, ["--db", self.engine.db_path], {"KRONVENUE_KEEP_SCANS_MONTHS": "0"})[0], 1)
        self.assertEqual(self.cli(retention_cli, ["--db", os.path.join(self._tmp.name, "missing.db")])[0], 1)

    def test_the_request_tool_records_the_request_but_never_the_address(self):
        self.buy()
        out_file = os.path.join(self._tmp.name, "cerere.json")
        code, text = self.cli(privacy_cli, ["find", "ana@example.ro", "--ref", "cererea 12", "--db", self.engine.db_path,
                                            "--out", out_file])
        self.assertEqual(code, 0, text)
        with open(out_file, encoding="utf-8") as f:
            self.assertEqual(len(json.load(f)["orders"]), 1)
        if os.name != "nt":
            self.assertEqual(os.stat(out_file).st_mode & 0o777, 0o600)
        self.at("2030-06-03T12:00:00+00:00")
        code, text = self.cli(privacy_cli, ["erase", "ana@example.ro", "--ref", "cererea 12", "--db", self.engine.db_path,
                                            "--outbox", self.outbox])
        self.assertEqual(code, 0, text)
        self.assertIn("Club QA", text)
        self.assertNotIn("ana@example.ro", text)
        rows = [dict(r) for r in self.conn().execute("SELECT * FROM privacy_requests ORDER BY done_at, kind")]
        self.assertEqual(sorted(r["kind"] for r in rows), ["erase", "export"])
        self.assertTrue(all(r["ref"] == "cererea 12" for r in rows))
        self.assertNotIn("ana@example.ro", json.dumps(rows))
        self.assertEqual(self.cli(privacy_cli, ["erase", "ana@example.ro", "--db", self.engine.db_path])[0], 2,
                         "--ref is required")


class Texts(unittest.TestCase):
    def test_the_policy_and_the_guide_say_what_the_code_does(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "kronvenue", "legal_texts", "confidentialitate.ro.md"), encoding="utf-8") as f:
            policy = f.read()
        self.assertIn("la o comandă neplătită, 30 de zile", policy)
        self.assertIn("un acord pe e-mail neconfirmat se șterge după 30 de zile", policy)
        with open(os.path.join(root, "docs", "DEPLOY.md"), encoding="utf-8") as f:
            guide = f.read()
        for f in privacy.Periods.ENV.values():
            self.assertIn(f[0], guide)
        with open(os.path.join(root, "deploy", "env.template"), encoding="utf-8") as f:
            env = f.read()
        self.assertIn("KRONVENUE_RETENTION=off", env)
        for f in privacy.Periods.ENV.values():
            self.assertIn(f[0] + "=", env)


if __name__ == "__main__":
    unittest.main()
