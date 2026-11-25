"""QA: door scanner correctness and session handling. Each test failed before the matching fix."""
import base64
import json
import os
import re
import sys
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_support import ApiCase, EngineCase, MASTER  # noqa: E402
from kronvenue import tokens  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


class Sessions(EngineCase):
    def test_new_door_code_revokes_sessions_made_with_the_old_one(self):
        ev = self.event(self.venue(), 20)
        old = self.eng.scanner_login(ev["id"], self.eng.set_door_code(ev["id"]))["session"]
        self.assertEqual(self.eng.scanner_session(old), ev["id"])
        new_code = self.eng.set_door_code(ev["id"])  # "A new code replaces the old one": e.g. a phone was lost
        self.assertIsNone(self.eng.scanner_session(old))
        self.assertEqual(self.eng.scanner_session(self.eng.scanner_login(ev["id"], new_code)["session"]), ev["id"])

    def test_other_events_sessions_survive(self):
        v = self.venue()
        a, b = self.event(v, 20), self.event(v, 20)
        sb = self.eng.scanner_login(b["id"], self.eng.set_door_code(b["id"]))["session"]
        self.eng.set_door_code(a["id"])
        self.assertEqual(self.eng.scanner_session(sb), b["id"])


class ScanClock(ApiCase):
    def _door(self, qty=2):
        key = self.venue()
        ev = self.event(key)
        order = self.checkout(ev, qty).json()
        self.req("POST", f"/api/test-payments/{order['order_id']}/complete")
        toks = [t["token"] for t in self.engine.get_order(order["order_id"])["tickets"]]
        code = self.req("POST", f"/api/events/{ev['id']}/door-code", headers={"X-Venue-Key": key}).json()["door_code"]
        sess = self.req("POST", "/api/scanner/login", body={"event_id": ev["id"], "door_code": code}).json()["session"]
        return toks, {"Authorization": "Bearer " + sess}

    def scan(self, auth, tok, at, device="dev-1"):
        return self.req("POST", "/api/scanner/scan", headers=auth,
                        body={"token": tok, "device_id": device, "scanned_at": at}).json()

    def test_phone_with_a_future_clock_cannot_admit_a_ticket_twice(self):
        (t1, _), auth = self._door()
        self.assertEqual(self.scan(auth, t1, "2099-01-01T00:00:00Z", "wrong-clock-phone")["result"], "accepted")
        self.clock.t += 30
        # honest phone, real time: the ticket was already used, must NOT be accepted again
        self.assertEqual(self.scan(auth, t1, "2030-03-10T12:00:30Z", "good-phone")["result"], "duplicate")

    def test_sync_cannot_use_a_future_clock_either(self):
        (t1, _), auth = self._door()
        r = self.req("POST", "/api/scanner/sync", headers=auth, body={
            "device_id": "wrong-clock-phone", "scans": [{"token": t1, "scanned_at": "2099-01-01T00:00:00Z"}]})
        self.assertEqual(r.json()["results"][0]["result"], "accepted")
        self.clock.t += 30
        self.assertEqual(self.scan(auth, t1, "2030-03-10T12:00:30Z", "good-phone")["result"], "duplicate")

    def test_an_honest_offline_scan_from_the_past_still_wins(self):
        (t1, _), auth = self._door()
        self.clock.t += 3600
        self.assertEqual(self.scan(auth, t1, "2030-03-10T13:00:00Z", "online-phone")["result"], "accepted")
        r = self.req("POST", "/api/scanner/sync", headers=auth, body={
            "device_id": "offline-phone", "scans": [{"token": t1, "scanned_at": "2030-03-10T12:30:00Z"}]})
        self.assertEqual(r.json()["results"][0]["result"], "accepted")  # earlier scan wins, as documented


class MissingTokenMessageIsTranslated(ApiCase):
    def test_field_name_is_not_a_raw_identifier(self):
        key = self.venue()
        ev = self.event(key)
        code = self.req("POST", f"/api/events/{ev['id']}/door-code", headers={"X-Venue-Key": key}).json()["door_code"]
        sess = self.req("POST", "/api/scanner/login", body={"event_id": ev["id"], "door_code": code}).json()["session"]
        auth = {"Authorization": "Bearer " + sess}
        for lang in ("ro", "en"):
            r = self.req("POST", f"/api/scanner/scan?lang={lang}", headers=auth,
                         body={"device_id": "d", "scanned_at": "2030-03-10T12:00:00Z"})
            self.assertEqual(r.status, 400)
            self.assertNotIn("token", r.json()["message"].lower(), lang)


class JsVerifierMatchesPython(unittest.TestCase):
    """Node is not installed, so token.js is checked by reading: this test re-implements its exact steps
    (regex, base64 handling, constant-time MAC compare on the first 16 bytes) and runs tests/token_vectors.json."""

    TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")

    @staticmethod
    def js_b64_to_bytes(s):
        s = s.replace("-", "+").replace("_", "/").rstrip("=")
        if not re.fullmatch(r"[A-Za-z0-9+/]*", s) or len(s) % 4 == 1:
            return None
        s += "=" * (-len(s) % 4)
        return base64.b64decode(s)

    def js_verify(self, key, token):
        import hashlib
        import hmac
        if not isinstance(token, str) or len(token) != 43 or not self.TOKEN_RE.match(token):
            return None
        raw = self.js_b64_to_bytes(token)
        if raw is None or len(raw) != 32:
            return None
        mac = hmac.new(key, raw[:16], hashlib.sha256).digest()[:16]
        return str(uuid.UUID(bytes=raw[:16])) if hmac.compare_digest(mac, raw[16:]) else None

    def test_vectors(self):
        data = json.loads((ROOT / "tests/token_vectors.json").read_text(encoding="utf-8"))
        key = self.js_b64_to_bytes(data["event_key_b64"])
        self.assertEqual(len(key), 32)
        for v in data["vectors"]:
            self.assertEqual(self.js_verify(key, v["token"]), v["expected_ticket_id"], v["name"])
            py = tokens.verify(key, v["token"])
            self.assertEqual(str(py) if py else None, v["expected_ticket_id"], v["name"])



class ManifestKey(EngineCase):
    def test_server_manifest_key_is_readable_by_the_js_decoder(self):
        ev = self.event(self.venue(), 10)
        m = self.eng.scanner_manifest(ev["id"])
        got = JsVerifierMatchesPython.js_b64_to_bytes(m["event_key_b64"])
        self.assertEqual(got, tokens.event_key(MASTER, ev["id"], 1))


if __name__ == "__main__":
    unittest.main()
