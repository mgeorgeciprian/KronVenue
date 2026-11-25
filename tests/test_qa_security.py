"""QA: security and robustness bugs. Each test failed before the matching fix."""
import hashlib
import os
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_support import ApiCase, EngineCase  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


class Robustness(ApiCase):
    def test_too_many_query_parameters_do_not_crash_the_app(self):
        qs = "&".join(f"p{i}=1" for i in range(40))
        for path in (f"/?{qs}", f"/api/public/events?{qs}", f"/e/nope?{qs}"):
            r = self.req("GET", path)  # used to raise ValueError out of the WSGI callable
            self.assertIn(r.status, (200, 404), path)
            self.assertEqual(r.headers["x-content-type-options"], "nosniff")

    def test_deeply_nested_json_is_a_400(self):
        raw = b"[" * 30000 + b"]" * 30000
        r = self.req("POST", "/api/venues", raw=raw, ctype="application/json")
        self.assertEqual((r.status, r.json()["error"]), (400, "bad_json"))

    def test_extreme_event_date_over_http_is_a_400(self):
        key = self.venue()
        r = self.req("POST", "/api/events", headers={"X-Venue-Key": key}, body={
            "title": "x", "starts_at": "9999-12-31T23:59:59-05:00", "capacity": 10, "price_bani": 100})
        self.assertEqual((r.status, r.json()["error"], r.json()["field"]), (400, "date_invalid", "starts_at"))


class EmailInjection(ApiCase):
    BAD = ("x,evil@example.ro", "a<b>@example.ro", '"a b"@example.ro', "a;b@example.ro", "a(b)@example.ro",
           "nul\x00@example.ro", "a\\b@example.ro")

    def test_checkout_rejects_addresses_that_add_recipients(self):
        ev = self.event(self.venue(), price=0)
        for bad in self.BAD:
            r = self.checkout(ev, 1, bad)
            self.assertEqual((r.status, r.json()["error"], r.json()["field"]), (400, "email_invalid", "email"), repr(bad))
        self.assertEqual(self.checkout(ev, 1, "ana.popescu+bilete@example.ro").status, 200)

    def test_venue_signup_rejects_them_too(self):
        for bad in self.BAD:
            r = self.req("POST", "/api/venues", body={"owner_email": bad})
            self.assertEqual(r.status, 400, repr(bad))



class EmailInjectionEngine(EngineCase):
    def test_engine_rejects_them_too(self):
        for bad in EmailInjection.BAD:
            self.assertEqual(self.code(lambda: self.eng.create_venue(bad)), "bad_input", repr(bad))
        ev = self.event(self.venue(), 20)
        for bad in EmailInjection.BAD:
            self.assertEqual(self.code(lambda: self.eng.reserve(ev["id"], bad, 1, "mail-key-001")), "bad_input", repr(bad))


class EmailSubject(ApiCase):
    def test_odd_separator_characters_in_a_title_do_not_kill_the_confirmation_email(self):
        key = self.venue()
        ev = self.event(key, title="Seara\x0bde\x85jazz live", price=0)
        order = self.checkout(ev, 1, "fan@example.ro").json()
        self.assertEqual(order["status"], "paid")
        self.assertTrue(os.path.exists(os.path.join(self.outbox, f"order-{order['order_id']}.eml")))


class Csp(ApiCase):
    def test_script_sources_are_pinned_to_the_two_libraries_not_the_whole_cdn(self):
        csp = self.req("GET", "/").headers["content-security-policy"]
        self.assertNotRegex(csp, r"https://cdnjs\.cloudflare\.com(?=[\s;]|$)")
        self.assertIn("https://cdnjs.cloudflare.com/ajax/libs/qrcode-generator/1.4.4/qrcode.min.js", csp)
        self.assertIn("https://cdnjs.cloudflare.com/ajax/libs/jsQR/1.4.0/jsQR.min.js", csp)


class DoorHash(EngineCase):
    def test_door_code_hash_is_not_a_bare_sha256_of_six_digits(self):
        ev = self.event(self.venue(), 20)
        code = self.eng.set_door_code(ev["id"])
        stored = self.eng._conn().execute("SELECT access_hash FROM events WHERE id = ?", (ev["id"],)).fetchone()[0]
        self.assertNotEqual(stored, hashlib.sha256(f"door/{ev['id']}/{code}".encode()).hexdigest())
        self.assertIn("session", self.eng.scanner_login(ev["id"], code))  # and it still works


class StaticChecks(unittest.TestCase):
    def test_event_js_does_not_follow_protocol_relative_redirects(self):
        src = (ROOT / "kronvenue/web/static/event.js").read_text(encoding="utf-8")
        self.assertRegex(src, r"charAt\(1\)\s*!==\s*'/'", "redirect_url '//evil.example' would be an open redirect")


if __name__ == "__main__":
    unittest.main()
