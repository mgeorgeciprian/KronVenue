"""Add to Wallet (kronvenue/ext_wallet.py): Apple .pkpass, Google Wallet save link, calendar file, ticket page buttons.

The tests that sign things use the `openssl` command line and throwaway self-signed certificates made inside the test;
they are skipped, with a message, when openssl cannot be found (put it on PATH or set KRONVENUE_OPENSSL).
NOTHING here talks to Apple or Google: the passes and the JWT are checked for structure and for a valid signature only.
"""
import base64
import glob
import hashlib
import io
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import unittest
import uuid
import zipfile
import zlib
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_support import MASTER, SECRET, STARTS, Clock, call  # noqa: E402
from kronvenue import api, ext_wallet, i18n, payments  # noqa: E402
from kronvenue.engine import Engine  # noqa: E402

OPENSSL = ext_wallet.find_openssl({})
needs_openssl = unittest.skipUnless(
    OPENSSL, "openssl command line not found (put it on PATH or set KRONVENUE_OPENSSL): wallet signing tests skipped")

logging.getLogger("kronvenue.wallet").addHandler(logging.NullHandler())   # the tests provoke warnings on purpose

PASSWORD = "S3cret-Passphrase-Zz9!"        # a key password that must never show up anywhere
TYPE_ID, TEAM_ID = "pass.test.kronvenue", "ABCDE12345"
ISSUER, SA_EMAIL = "3388000000012345678", "wallet@kronvenue-test.iam.gserviceaccount.com"
BASE = "http://test.local"


# --------------------------------------------------------------------------- throwaway certificates (made by openssl)

def ossl(*args, input=None, env=None):
    res = subprocess.run([OPENSSL, *args], capture_output=True, timeout=60, input=input,
                         stdin=None if input is not None else subprocess.DEVNULL, env=env)
    return res


class Material:
    """A self-signed 'Pass Type ID' certificate with its key, a stand-in for Apple's WWDR certificate, and the same
    key used as a Google service account key. Everything lives in one temporary folder."""

    def __init__(self, password=None):
        self.dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        d = Path(self.dir.name)
        self.password = password
        self.key, self.cert, self.wwdr = str(d / "key.pem"), str(d / "cert.pem"), str(d / "wwdr.pem")
        env = dict(os.environ, KV_TEST_PW=password or "")
        for cn, key, cert, extra in (("KronVenue Test Pass", self.key, self.cert,
                                      ["-passout", "env:KV_TEST_PW"] if password else ["-nodes"]),
                                     ("KronVenue Test WWDR", str(d / "wkey.pem"), self.wwdr, ["-nodes"])):
            cnf = d / "t.cnf"
            cnf.write_text(f"[req]\ndistinguished_name = dn\nprompt = no\nx509_extensions = v3\n[dn]\nCN = {cn}\n"
                           "[v3]\nbasicConstraints = critical,CA:FALSE\n", encoding="ascii")
            r = ossl("req", "-x509", "-newkey", "rsa:2048", "-sha256", "-days", "2", "-config", str(cnf),
                     "-keyout", key, "-out", cert, *extra, env=env)
            assert r.returncode == 0, r.stderr
        # the same key as a Google service account key file: PEM, and the JSON that Google lets you download
        self.pub = str(d / "pub.pem")
        assert ossl("pkey", "-in", self.key, "-passin", "env:KV_TEST_PW", "-pubout", "-out", self.pub, env=env).returncode == 0
        self.json_key = str(d / "service-account.json")
        if not password:
            Path(self.json_key).write_text(json.dumps({"type": "service_account", "client_email": SA_EMAIL,
                                                       "private_key": Path(self.key).read_text()}), encoding="utf-8")

    def apple_env(self, **over):
        env = {"KRONVENUE_APPLE_PASS_CERT": self.cert, "KRONVENUE_APPLE_PASS_KEY": self.key,
               "KRONVENUE_APPLE_WWDR": self.wwdr, "KRONVENUE_APPLE_PASS_TYPE_ID": TYPE_ID,
               "KRONVENUE_APPLE_TEAM_ID": TEAM_ID}
        if self.password:
            env["KRONVENUE_APPLE_PASS_KEY_PASSWORD"] = self.password
        env.update(over)
        return env

    def google_env(self, key_file=None, **over):
        env = {"KRONVENUE_GOOGLE_WALLET_ISSUER_ID": ISSUER, "KRONVENUE_GOOGLE_WALLET_SA_EMAIL": SA_EMAIL,
               "KRONVENUE_GOOGLE_WALLET_KEY_FILE": key_file or self.key}
        env.update(over)
        return env

    def cleanup(self):
        self.dir.cleanup()


_plain = _locked = None


def plain() -> Material:
    global _plain
    if _plain is None:
        _plain = Material()
    return _plain


def locked() -> Material:
    global _locked
    if _locked is None:
        _locked = Material(PASSWORD)
    return _locked


def tearDownModule():
    for m in (_plain, _locked):
        if m is not None:
            m.cleanup()


# --------------------------------------------------------------------------- base class

class WalletCase(unittest.TestCase):
    """An application on a temporary database; `self.make_app(env)` builds apps on the same engine."""
    wallet_env: dict = {}
    limits = {"venue_create": (1000, 3600), "checkout": (1000, 600)}

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.clock = Clock()
        self.engine = Engine(os.path.join(self._tmp.name, "kv.db"), MASTER, clock=self.clock)
        self.app = self.make_app({"KRONVENUE_ENV": "test", **self.wallet_env})
        self.n = 0

    def tearDown(self):
        self.engine.close()
        self._tmp.cleanup()

    def make_app(self, env):
        return api.create_app(self.engine, env=env, provider=payments.FakeProvider(SECRET),
                              outbox_dir=os.path.join(self._tmp.name, "outbox"), base_url=BASE, limits=self.limits)

    def req(self, method, path, app=None, **kw):
        return call(app or self.app, method, path, **kw)

    # --- data
    def venue(self, capacity=500):
        self.n += 1
        vid = self.engine.create_venue(f"wallet-owner{self.n}@example.ro")["venue_id"]
        self.engine.save_profile(vid, "Club QA", "Str. Unu 1", "Cluj-Napoca", capacity, f"RO{4000 + self.n}")
        self.engine.link_payout(vid, f"acct_w{self.n}")
        return vid

    def event(self, vid=None, title="Concert", price=3000, capacity=50):
        vid = vid or self.venue()
        ev = self.engine.create_event(vid, title, STARTS, capacity, price)
        return self.engine.publish_event(ev["id"])

    def paid(self, ev=None, qty=1, **kw):
        """A paid order (dict from the engine, with its tickets)."""
        ev = ev or self.event()
        order = self.engine.reserve(ev["id"], "buyer@example.ro", qty, f"idem-{uuid.uuid4()}", **kw)
        if order["status"] != "paid":
            self.engine.confirm_paid(f"psp-{order['id']}", order["id"], f"ref-{order['id']}")
        return self.engine.get_order(order["id"])

    def pending(self, ev=None):
        return self.engine.reserve((ev or self.event())["id"], "late@example.ro", 1, f"idem-{uuid.uuid4()}")

    def apple_url(self, order, n=0):
        return f"/t/{order['id']}/wallet/apple/{order['tickets'][n]['id']}.pkpass"

    def google_url(self, order, n=0):
        return f"/t/{order['id']}/wallet/google/{order['tickets'][n]['id']}"

    def ics_url(self, order):
        return f"/t/{order['id']}/calendar.ics"


class Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(self.format(record))

    @property
    def text(self):
        return "\n".join(self.records)


class LogCase(WalletCase):
    """Collects every log line of the run (root logger, DEBUG) so tests can prove that no secret reaches a log."""

    def setUp(self):
        super().setUp()
        self.log = Capture()
        root = logging.getLogger()
        self._old_level = root.level
        root.addHandler(self.log)
        root.setLevel(logging.DEBUG)

    def tearDown(self):
        root = logging.getLogger()
        root.removeHandler(self.log)
        root.setLevel(self._old_level)
        super().tearDown()


# --------------------------------------------------------------------------- readers for what we produce

def b64url_decode(part: str) -> bytes:
    assert "=" not in part, "base64url must have no padding"
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def read_zip(body: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(body)) as z:
        assert z.testzip() is None
        return {i.filename: z.read(i.filename) for i in z.infolist()}


def unfold(raw: bytes) -> list[str]:
    """Check the physical format of an iCalendar file, then return its logical lines."""
    text = raw.decode("utf-8")   # a UTF-8 sequence cut in two by folding would fail here
    assert text.endswith("\r\n")
    assert not re.search(r"(?<!\r)\n|\r(?!\n)", text), "every line break must be CRLF"
    physical = text.split("\r\n")[:-1]
    for ln in physical:
        assert len(ln.encode("utf-8")) <= 75, f"line longer than 75 octets: {ln!r}"
        assert not re.search(r"[\x00-\x08\x0b-\x1f\x7f]", ln), "control character in a line"
    return text.replace("\r\n ", "").split("\r\n")[:-1]


def ics_event(raw: bytes) -> dict:
    """Properties of the VEVENT, with the VALARM folded under 'ALARM'. Also checks BEGIN/END nesting."""
    lines = unfold(raw)
    assert lines[0] == "BEGIN:VCALENDAR" and lines[-1] == "END:VCALENDAR"
    stack, ev, alarm = [], {}, {}
    for ln in lines:
        if ln.startswith("BEGIN:"):
            stack.append(ln[6:])
        elif ln.startswith("END:"):
            assert stack and stack.pop() == ln[4:], "BEGIN/END do not match"
        else:
            name, _, value = ln.partition(":")
            if stack and stack[-1] == "VEVENT":
                ev.setdefault(name, value)
            elif stack and stack[-1] == "VALARM":
                alarm.setdefault(name, value)
            elif stack == ["VCALENDAR"]:
                ev.setdefault("CAL:" + name, value)
    assert not stack
    ev["ALARM"] = alarm
    return ev


def ics_unescape(value: str) -> str:
    return re.sub(r"\\(.)", lambda m: "\n" if m.group(1) in "nN" else m.group(1), value)


# =========================================================================== pure functions (no openssl)

class PngImages(unittest.TestCase):
    def test_images_are_valid_pngs(self):
        for name, size in (("icon.png", 29), ("icon@2x.png", 58), ("logo.png", 50), ("logo@2x.png", 100)):
            png = ext_wallet.pass_images()[name]
            self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
            pos, chunks, idat = 8, [], b""
            while pos < len(png):
                n = int.from_bytes(png[pos:pos + 4], "big")
                tag, body = png[pos + 4:pos + 8], png[pos + 8:pos + 8 + n]
                self.assertEqual(int.from_bytes(png[pos + 8 + n:pos + 12 + n], "big"), zlib.crc32(tag + body) & 0xFFFFFFFF, name)
                chunks.append(tag)
                idat += body if tag == b"IDAT" else b""
                if tag == b"IHDR":
                    self.assertEqual((int.from_bytes(body[:4], "big"), int.from_bytes(body[4:8], "big"), body[8], body[9]),
                                     (size, size, 8, 6), name)
                pos += 12 + n
            self.assertEqual(chunks, [b"IHDR", b"IDAT", b"IEND"])
            self.assertEqual(len(zlib.decompress(idat)), size * (1 + 4 * size), name)

    def test_glyph_is_amber_and_not_blank(self):
        raw = zlib.decompress(b"".join(
            ext_wallet.ticket_png(58)[i + 8:i + 8 + int.from_bytes(ext_wallet.ticket_png(58)[i:i + 4], "big")]
            for i in (33,)))   # the IDAT chunk of a 58 px image follows the 25 byte IHDR chunk
        px = [raw[1 + y * 233 + x * 4: 1 + y * 233 + x * 4 + 4] for y in range(58) for x in range(58)]
        solid = [p for p in px if p[3] == 255]
        self.assertGreater(len(solid), 58 * 58 // 3)
        self.assertEqual({tuple(p[:3]) for p in solid}, {(255, 178, 62)})
        self.assertIn(0, {p[3] for p in px})   # transparent corners


def fake_ticket(**over):
    t = {"id": "11111111-2222-4333-8444-555555555555", "ticket_id": "11111111-2222-4333-8444-555555555555",
         "token": "A" * 43, "void": False, "used_at": None, "order_id": "ord-secret-0001"}
    t.update(over)
    return t


EVENT = {"id": "ev-1", "title": "Seară de jazz", "starts_at": "2030-06-01T20:00:00.000000Z", "venue_id": "v1"}
VENUE = {"name": "Club QA", "address": "Str. Unu 1", "city": "Brașov", "lat": None, "lng": None}
APPLE = ext_wallet.AppleCreds("c.pem", "k.pem", "w.pem", TYPE_ID, TEAM_ID, "pw-never-shown")
GOOGLE = ext_wallet.GoogleCreds(ISSUER, SA_EMAIL, "k.pem")


class PassJson(unittest.TestCase):
    def build(self, lang="en", venue=None, ticket=None, order=None, creds=APPLE):
        return ext_wallet.build_pass_json(creds, lang=lang, order=order or {"id": "ord-secret-0001"},
                                          ticket=ticket or fake_ticket(), number=2, count=3, event=EVENT,
                                          venue=VENUE if venue is None else venue)

    def test_required_fields_and_brand_colours(self):
        p = self.build()
        for key in ("formatVersion", "passTypeIdentifier", "teamIdentifier", "serialNumber", "organizationName",
                    "description", "eventTicket", "barcodes", "barcode"):
            self.assertIn(key, p)
        self.assertEqual((p["formatVersion"], p["passTypeIdentifier"], p["teamIdentifier"]), (1, TYPE_ID, TEAM_ID))
        self.assertEqual(p["serialNumber"], fake_ticket()["id"])
        self.assertEqual((p["backgroundColor"], p["foregroundColor"], p["labelColor"]),
                         ("rgb(33, 26, 20)", "rgb(255, 255, 255)", "rgb(255, 178, 62)"))
        self.assertEqual(p["relevantDate"], "2030-06-01T20:00:00Z")
        for f in ("primaryFields", "secondaryFields", "auxiliaryFields", "backFields"):
            self.assertTrue(p["eventTicket"][f], f)
            for field in p["eventTicket"][f]:
                self.assertTrue({"key", "label", "value"} <= set(field))
        self.assertEqual(p["eventTicket"]["primaryFields"][0]["value"], "Seară de jazz")

    def test_qr_barcode_carries_the_signed_token_in_both_keys(self):
        p = self.build()
        want = {"format": "PKBarcodeFormatQR", "message": "A" * 43, "messageEncoding": "iso-8859-1"}
        self.assertEqual(len(p["barcodes"]), 1)
        for bc in (p["barcodes"][0], p["barcode"]):
            self.assertTrue(want.items() <= bc.items(), bc)
        self.assertEqual(p["barcodes"][0], p["barcode"])

    def test_date_is_venue_wall_time_and_venue_is_a_field(self):
        sec = {f["key"]: f for f in self.build()["eventTicket"]["secondaryFields"]}
        self.assertEqual(sec["date"]["value"], "2030-06-01T23:00:00+03:00")   # Romania is UTC+3 in summer
        self.assertTrue(sec["date"]["ignoresTimeZone"])
        self.assertEqual(sec["venue"]["value"], "Club QA")

    def test_locations_only_with_coordinates(self):
        self.assertNotIn("locations", self.build())
        for bad in ({"lat": 91, "lng": 10}, {"lat": "x", "lng": 10}, {"lat": 0, "lng": 0}, {"lat": 45.6}):
            self.assertNotIn("locations", self.build(venue={**VENUE, **bad}), bad)
        p = self.build(venue={**VENUE, "lat": 45.6427, "lng": 25.5887})
        self.assertEqual(p["locations"], [{"latitude": 45.6427, "longitude": 25.5887, "relevantText": "Club QA"}])

    def test_seat_field_only_for_a_seated_ticket(self):
        keys = lambda p: [f["key"] for f in p["eventTicket"]["auxiliaryFields"]]  # noqa: E731
        self.assertNotIn("seat", keys(self.build()))
        seat = {"id": "B2", "row": "B", "number": 2, "type": "vip", "section": 1}
        p = self.build(lang="en", ticket=fake_ticket(seat=seat))
        self.assertIn("seat", keys(p))
        value = {f["key"]: f["value"] for f in p["eventTicket"]["auxiliaryFields"]}["seat"]
        self.assertIn("B", value)
        self.assertIn("2", value)

    def test_no_price_no_order_id_no_credentials_in_the_pass(self):
        text = json.dumps(self.build(order={"id": "ord-secret-0001", "total_bani": 3600, "subtotal_bani": 3000}))
        for forbidden in ("ord-secret-0001", "price", "3600", "3000", "RON", "pw-never-shown", "k.pem", "c.pem"):
            self.assertNotIn(forbidden, text)

    def test_the_buyer_name_is_not_put_on_the_apple_pass(self):
        p = self.build(order={"id": "o1", "buyer_name": "Ioana Pop", "buyer_phone": "+40722123456"})
        self.assertNotIn("Ioana", json.dumps(p))
        self.assertNotIn("40722", json.dumps(p))

    def test_languages_differ_and_demo_is_marked(self):
        ro, en = self.build("ro"), self.build("en")
        self.assertNotEqual(ro["eventTicket"]["secondaryFields"][0]["label"], en["eventTicket"]["secondaryFields"][0]["label"])
        demo = ext_wallet.AppleCreds("c", "k", "w", "pass.invalid.kronvenue.demo", "DEMO000000", None, True)
        p = self.build(creds=demo)
        self.assertIn("DEMO", p["description"])
        self.assertIn("DEMO", p["organizationName"])
        self.assertIn("DEMO", json.dumps(p["eventTicket"]["headerFields"]))

    def test_hostile_text_is_flattened(self):
        ev = dict(EVENT, title="Show\r\n‮evil\x00" + "x" * 500)
        p = ext_wallet.build_pass_json(APPLE, lang="en", order={"id": "o"}, ticket=fake_ticket(), number=1, count=1,
                                       event=ev, venue=VENUE)
        value = p["eventTicket"]["primaryFields"][0]["value"]
        self.assertLessEqual(len(value), 120)
        self.assertNotRegex(value, r"[\x00-\x1f‮]")


class PkpassBuild(unittest.TestCase):
    def test_zip_manifest_and_signature_slot(self):
        seen = []
        body = ext_wallet.build_pkpass({"a": 1}, lambda manifest: (seen.append(manifest), b"\x30" + b"s" * 70)[1])
        files = read_zip(body)
        self.assertEqual(set(files), {"pass.json", "manifest.json", "signature", "icon.png", "icon@2x.png", "logo.png",
                                      "logo@2x.png"})
        manifest = json.loads(files["manifest.json"])
        self.assertEqual(set(manifest), {"pass.json", "icon.png", "icon@2x.png", "logo.png", "logo@2x.png"})
        for name, digest in manifest.items():
            self.assertEqual(digest, hashlib.sha1(files[name]).hexdigest(), name)
            self.assertRegex(digest, r"^[0-9a-f]{40}$")
        self.assertEqual(seen, [files["manifest.json"]])   # the signature is made over exactly these bytes
        self.assertEqual(files["signature"][:1], b"\x30")
        self.assertEqual(json.loads(files["pass.json"]), {"a": 1})
        self.assertEqual(ext_wallet.build_pkpass({"a": 1}, lambda m: b"\x30" + b"s" * 70), body)   # reproducible


class GooglePayload(unittest.TestCase):
    def build(self, creds=GOOGLE, **kw):
        args = dict(lang="en", order={"id": "ord-secret-0001"}, ticket=fake_ticket(), number=1, event=EVENT, venue=VENUE)
        args.update(kw)
        return ext_wallet.build_google_payload(creds, **args)

    def test_class_and_object_are_inline_with_the_documented_ids(self):
        p = self.build()
        self.assertEqual(set(p), {"eventTicketClasses", "eventTicketObjects"})
        cls, obj = p["eventTicketClasses"][0], p["eventTicketObjects"][0]
        self.assertEqual(cls["id"], f"{ISSUER}.kronvenue-event-ev-1")
        self.assertEqual(obj["id"], f"{ISSUER}.{fake_ticket()['id']}")
        self.assertEqual(obj["classId"], cls["id"])
        self.assertEqual(obj["state"], "ACTIVE")
        self.assertEqual(obj["barcode"], {"type": "QR_CODE", "value": "A" * 43})
        self.assertEqual(cls["eventName"]["defaultValue"]["value"], "Seară de jazz")
        self.assertEqual(cls["venue"]["name"]["defaultValue"]["value"], "Club QA")
        self.assertIn("Str. Unu 1", cls["venue"]["address"]["defaultValue"]["value"])
        self.assertEqual(cls["dateTime"], {"start": "2030-06-01T23:00:00+03:00"})
        self.assertEqual(cls["reviewStatus"], "UNDER_REVIEW")

    def test_logo_only_for_a_public_https_image(self):
        self.assertNotIn("logo", self.build()["eventTicketClasses"][0])
        with_logo = ext_wallet.GoogleCreds(ISSUER, SA_EMAIL, "k.pem", "https://img.example.com/logo.png")
        self.assertEqual(self.build(with_logo)["eventTicketClasses"][0]["logo"]["sourceUri"]["uri"],
                         "https://img.example.com/logo.png")
        for bad in ("http://img.example.com/l.png", "ftp://x/y.png", "https://", "javascript:alert(1)", "//x/y.png",
                    "https://user:pw@x.example.com/l.png", "https://x.example.com/a b.png", ""):
            self.assertIsNone(ext_wallet.https_url(bad), bad)

    def test_holder_name_and_seat_info_only_when_present(self):
        obj = lambda **kw: self.build(**kw)["eventTicketObjects"][0]  # noqa: E731
        self.assertNotIn("ticketHolderName", obj())
        self.assertNotIn("seatInfo", obj())
        self.assertEqual(obj(order={"id": "o", "buyer_name": "Ioana Pop"})["ticketHolderName"], "Ioana Pop")
        seat = {"id": "B2", "row": "B", "number": 2, "type": "standard"}
        info = obj(ticket=fake_ticket(seat=seat))["seatInfo"]
        self.assertEqual(info["row"]["defaultValue"]["value"], "B")
        self.assertEqual(info["seat"]["defaultValue"]["value"], "2")

    def test_no_secret_and_no_order_id_in_the_payload(self):
        text = json.dumps(self.build())
        for forbidden in ("ord-secret-0001", "k.pem", SA_EMAIL, "PRIVATE"):
            self.assertNotIn(forbidden, text)


class IcsHelpers(unittest.TestCase):
    def test_text_escaping(self):
        self.assertEqual(ext_wallet.ics_text("a,b;c\\d"), "a\\,b\\;c\\\\d")
        self.assertEqual(ext_wallet.ics_text("one\r\ntwo\rthree\nfour"), "one\\ntwo\\nthree\\nfour")
        self.assertEqual(ext_wallet.ics_text("x\x00y\x1bz‮w"), "x y z w")

    def test_folding_counts_octets_and_never_cuts_a_character(self):
        for text in ("a" * 200, "ă" * 90, "😀" * 40, "șț" * 37 + "x", "b" * 74, "b" * 75, "b" * 76):
            line = "SUMMARY:" + text
            folded = ext_wallet.ics_fold(line)
            self.assertTrue(folded.endswith("\r\n"))
            phys = folded.split("\r\n")[:-1]
            self.assertTrue(all(len(p.encode()) <= 75 for p in phys), text[:5])
            self.assertTrue(all(p.startswith(" ") for p in phys[1:]))
            self.assertEqual(folded.replace("\r\n ", "").removesuffix("\r\n"), line)
        self.assertEqual(ext_wallet.ics_fold("X:" + "a" * 73), "X:" + "a" * 73 + "\r\n")   # exactly 75 octets: not folded


class I18nParity(unittest.TestCase):
    def test_every_wallet_text_exists_in_both_languages_with_the_same_placeholders(self):
        self.assertEqual(i18n.missing_keys(), {"ro_only": [], "en_only": []})
        keys = [k for k in i18n.RO if k.startswith("wallet.")]
        self.assertGreaterEqual(len(keys), 20)
        self.assertEqual(set(keys), {k for k in i18n.EN if k.startswith("wallet.")})
        for k in keys:
            self.assertEqual(sorted(re.findall(r"{(\w+)}", i18n.RO[k])), sorted(re.findall(r"{(\w+)}", i18n.EN[k])), k)
            self.assertNotEqual(i18n.RO[k], i18n.EN[k], f"{k} is not translated")
            self.assertTrue(i18n.RO[k].strip() and i18n.EN[k].strip())

    def test_the_unconfigured_message_is_the_agreed_wording(self):
        self.assertEqual(i18n.EN["wallet.not_configured"], "Wallet is not configured on this server.")
        self.assertIn("Wallet", i18n.RO["wallet.not_configured"])
        self.assertIn("nu este configurat", i18n.RO["wallet.not_configured"])


# =========================================================================== without credentials

class Unconfigured(WalletCase):
    """Production default: no credentials. No wallet button, 501 on the endpoints, the calendar still works."""

    def test_endpoints_answer_501_in_both_languages(self):
        o = self.paid()
        for url in (self.apple_url(o), self.google_url(o)):
            for lang in ("ro", "en"):
                r = self.req("GET", f"{url}?lang={lang}")
                self.assertEqual(r.status, 501, url)
                self.assertIn(i18n.tr(lang, "wallet.not_configured"), r.text.replace("&#x27;", "'"))
                self.assertIn("text/html", r.headers["content-type"])
                self.assertEqual(r.headers["cache-control"], "no-store")
        self.assertIn("Wallet is not configured on this server", self.req("GET", self.apple_url(o) + "?lang=en").text)

    def test_501_does_not_confirm_whether_an_order_exists(self):
        a = self.req("GET", f"/t/{uuid.uuid4()}/wallet/google/{uuid.uuid4()}")
        b = self.req("GET", self.google_url(self.paid()))
        self.assertEqual((a.status, b.status), (501, 501))

    def test_ticket_page_has_no_wallet_buttons_but_has_calendar_and_save_hint(self):
        o = self.paid(qty=2)
        for lang in ("ro", "en"):
            page = self.req("GET", f"/t/{o['id']}?lang={lang}").text
            self.assertNotIn("/wallet/", page)
            self.assertNotIn(i18n.tr(lang, "wallet.apple"), page)
            self.assertNotIn(i18n.tr(lang, "wallet.google"), page)
            self.assertEqual(page.count(f'href="/t/{o["id"]}/calendar.ics"'), 1)
            self.assertIn(i18n.tr(lang, "wallet.calendar"), page)
            self.assertIn(i18n.tr(lang, "wallet.save_hint"), page)
            self.assertNotIn("wallet-actions", page)

    def test_calendar_works_without_any_account(self):
        r = self.req("GET", self.ics_url(self.paid()))
        self.assertEqual(r.status, 200)
        self.assertTrue(r.headers["content-type"].startswith("text/calendar"))

    def test_partial_configuration_shows_nothing(self):
        m_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(m_dir.cleanup)
        files = {}
        for name in ("cert", "key", "wwdr"):
            p = Path(m_dir.name) / f"{name}.pem"
            p.write_text("not a real file\n")
            files[name] = str(p)
        full = {"KRONVENUE_APPLE_PASS_CERT": files["cert"], "KRONVENUE_APPLE_PASS_KEY": files["key"],
                "KRONVENUE_APPLE_WWDR": files["wwdr"], "KRONVENUE_APPLE_PASS_TYPE_ID": TYPE_ID,
                "KRONVENUE_APPLE_TEAM_ID": TEAM_ID}
        o = self.paid()
        variants = [{k: v for k, v in full.items() if k != gone} for gone in full]
        variants.append({**full, "KRONVENUE_APPLE_PASS_CERT": str(Path(m_dir.name) / "missing.pem")})
        variants.append({**full, "KRONVENUE_APPLE_TEAM_ID": "short"})
        variants.append({"KRONVENUE_GOOGLE_WALLET_ISSUER_ID": ISSUER})
        for env in variants:
            app = self.make_app({"KRONVENUE_ENV": "test", **env})
            self.assertEqual(self.req("GET", f"/t/{o['id']}", app=app).text.count("/wallet/"), 0, env)
            self.assertEqual(self.req("GET", self.apple_url(o), app=app).status, 501)
            self.assertEqual(self.req("GET", self.google_url(o), app=app).status, 501)

    def test_complete_credentials_but_no_openssl_show_nothing(self):
        """Without openssl a button would be dead, so it is not shown."""
        m_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(m_dir.cleanup)
        p = Path(m_dir.name) / "x.pem"
        p.write_text("x\n")
        env = {"KRONVENUE_ENV": "test", "KRONVENUE_OPENSSL": str(Path(m_dir.name) / "no-such-openssl"),
               "KRONVENUE_APPLE_PASS_CERT": str(p), "KRONVENUE_APPLE_PASS_KEY": str(p), "KRONVENUE_APPLE_WWDR": str(p),
               "KRONVENUE_APPLE_PASS_TYPE_ID": TYPE_ID, "KRONVENUE_APPLE_TEAM_ID": TEAM_ID,
               "KRONVENUE_GOOGLE_WALLET_ISSUER_ID": ISSUER, "KRONVENUE_GOOGLE_WALLET_SA_EMAIL": SA_EMAIL,
               "KRONVENUE_GOOGLE_WALLET_KEY_FILE": str(p)}
        app = self.make_app(env)
        o = self.paid()
        self.assertEqual(self.req("GET", f"/t/{o['id']}", app=app).text.count("/wallet/"), 0)
        self.assertEqual(self.req("GET", self.apple_url(o), app=app).status, 501)
        self.assertEqual(self.req("GET", self.google_url(o), app=app).status, 501)

    def test_wallet_stylesheet_is_served_and_is_free_of_inline_styles(self):
        css = self.req("GET", "/static/wallet.css")
        self.assertEqual(css.status, 200)
        self.assertTrue(css.headers["content-type"].startswith("text/css"))
        page = self.req("GET", f"/t/{self.paid()['id']}").text
        self.assertIn('href="/static/wallet.css"', page)
        self.assertNotIn("style=", page)


# =========================================================================== the calendar file

class Calendar(WalletCase):
    def test_ics_is_standards_shaped(self):
        o = self.paid(qty=2)
        r = self.req("GET", self.ics_url(o) + "?lang=en")
        self.assertEqual(r.status, 200)
        self.assertTrue(r.headers["content-type"].startswith("text/calendar"))
        self.assertEqual(r.headers["cache-control"], "no-store")
        ev = ics_event(r.body)   # also checks CRLF, 75 octets and BEGIN/END
        self.assertEqual(ev["CAL:VERSION"], "2.0")
        self.assertTrue(ev["CAL:PRODID"])
        for name in ("UID", "DTSTAMP", "DTSTART", "DTEND", "SUMMARY", "URL"):
            self.assertIn(name, ev)
        self.assertEqual(ev["SUMMARY"], "Concert")
        self.assertEqual(ev["DTSTART"], "20300601T200000Z")              # 20:00 UTC, as stored
        self.assertEqual(ev["DTEND"], "20300601T230000Z")                # unknown end: start + 3 h
        self.assertEqual(ev["DTSTAMP"], "20300310T120000Z")              # the application clock, in UTC
        for name in ("DTSTAMP", "DTSTART", "DTEND"):
            self.assertRegex(ev[name], r"^\d{8}T\d{6}Z$")
        self.assertEqual(ev["URL"], f"{BASE}/t/{o['id']}")
        self.assertEqual(ics_unescape(ev["LOCATION"]), "Club QA, Str. Unu 1, Cluj-Napoca")
        self.assertIn("Club QA\\, Str. Unu 1", r.text.replace("\r\n ", ""))   # commas are escaped in the file
        self.assertEqual(ev["ALARM"], {"ACTION": "DISPLAY", "DESCRIPTION": "Concert starts in 2 hours", "TRIGGER": "-PT2H"})

    def test_description_follows_the_language(self):
        o = self.paid()
        ro = ics_event(self.req("GET", self.ics_url(o) + "?lang=ro").body)
        en = ics_event(self.req("GET", self.ics_url(o) + "?lang=en").body)
        self.assertEqual(ics_unescape(ro["ALARM"]["DESCRIPTION"]), i18n.tr("ro", "wallet.cal_alarm", title="Concert"))
        self.assertEqual(ics_unescape(en["ALARM"]["DESCRIPTION"]), i18n.tr("en", "wallet.cal_alarm", title="Concert"))
        self.assertNotEqual(ro["DESCRIPTION"], en["DESCRIPTION"])

    def test_uid_is_stable_per_order_and_does_not_leak_the_order_id(self):
        ev = self.event()
        a, b = self.paid(ev), self.paid(ev)
        uid = lambda o: ics_event(self.req("GET", self.ics_url(o)).body)["UID"]  # noqa: E731
        self.assertEqual(uid(a), uid(a))
        self.assertNotEqual(uid(a), uid(b))
        self.clock.t += 86400   # a later download is the same calendar entry (DTSTAMP changes, UID does not)
        self.assertEqual(uid(a), uid(a))
        self.assertNotIn(a["id"], uid(a))
        self.assertTrue(uid(a).endswith("@test.local"))

    def test_hostile_and_long_titles_are_escaped_and_folded_without_breaking_utf8(self):
        title = 'Seară de jazz, stand-up; "Ștefan\\Ț"\nA doua linie ' + "ăîșțâ" * 25
        o = self.paid(self.event(title=title))
        r = self.req("GET", self.ics_url(o))
        ev = ics_event(r.body)
        self.assertEqual(ics_unescape(ev["SUMMARY"]), " ".join(title.split()))   # one line, nothing lost
        self.assertGreater(max(len(ln.encode()) for ln in r.text.split("\r\n")), 60)
        self.assertGreater(len(r.text.split("\r\n")), len(ics_event(self.req("GET", self.ics_url(self.paid())).body)) + 2)
        # a title cannot add a property or end the event early
        sneaky = self.paid(self.event(title="x\r\nEND:VEVENT\r\nBEGIN:VEVENT"))
        raw = self.req("GET", self.ics_url(sneaky)).body
        lines = unfold(raw)
        self.assertEqual(lines.count("BEGIN:VEVENT"), 1)   # the title's line breaks became the two characters \n
        self.assertEqual(lines.count("END:VEVENT"), 1)
        ics_event(raw)

    def test_geo_only_with_coordinates(self):
        o = self.paid()
        self.assertNotIn("GEO", ics_event(self.req("GET", self.ics_url(o)).body))
        self.engine._conn().execute("UPDATE venues SET lat = 45.6427, lng = 25.5887")
        self.assertEqual(ics_event(self.req("GET", self.ics_url(o)).body)["GEO"], "45.642700;25.588700")

    def test_unpaid_refunded_unknown_and_all_void_orders_have_no_calendar(self):
        ev = self.event()
        vid = ev["venue_id"]
        refunded = self.paid(ev)
        self.engine.void_order(vid, refunded["id"])
        voided = self.paid(ev)
        self.engine._conn().execute("UPDATE tickets SET void = 1 WHERE order_id = ?", (voided["id"],))
        for oid in (self.pending(ev)["id"], refunded["id"], voided["id"], str(uuid.uuid4()), "nope"):
            r = self.req("GET", f"/t/{oid}/calendar.ics")
            self.assertEqual(r.status, 404, oid)
            self.assertIn("text/html", r.headers["content-type"])

    def test_private_event_order_still_gets_its_calendar(self):
        vid = self.venue()
        ev = self.engine.create_event(vid, "Degustare", STARTS, 20, 0, "private")
        self.engine.publish_event(ev["id"])
        order = self.engine.reserve(ev["id"], "vip@example.ro", 1, "private-idem-1", invite_token=ev["invite_token"])
        self.assertEqual(ics_event(self.req("GET", self.ics_url(self.engine.get_order(order["id"]))).body)["SUMMARY"], "Degustare")


# =========================================================================== signing (needs openssl)

def smime_verify(manifest: bytes, signature: bytes) -> subprocess.CompletedProcess:
    """The command from the task: openssl smime -verify -noverify -inform DER -content manifest.json -in signature."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        Path(d, "manifest.json").write_bytes(manifest)
        Path(d, "signature").write_bytes(signature)
        return subprocess.run([OPENSSL, "smime", "-verify", "-noverify", "-inform", "DER", "-content",
                               str(Path(d, "manifest.json")), "-in", str(Path(d, "signature"))],
                              capture_output=True, timeout=60, stdin=subprocess.DEVNULL)


def rs256_verify(signing_input: bytes, signature: bytes, pub: str) -> bool:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        Path(d, "in").write_bytes(signing_input)
        Path(d, "sig").write_bytes(signature)
        r = ossl("dgst", "-sha256", "-verify", pub, "-signature", str(Path(d, "sig")), str(Path(d, "in")))
        return r.returncode == 0 and b"Verified OK" in r.stdout


@needs_openssl
class ApplePass(LogCase):
    @classmethod
    def setUpClass(cls):
        cls.m = plain()

    def setUp(self):
        self.wallet_env = self.m.apple_env()
        super().setUp()

    def test_download_is_a_valid_pkpass(self):
        o = self.paid(qty=2)
        for n, t in enumerate(o["tickets"]):
            r = self.req("GET", self.apple_url(o, n))
            self.assertEqual(r.status, 200, r.body[:300])
            self.assertEqual(r.headers["content-type"], "application/vnd.apple.pkpass")
            self.assertEqual(r.headers["cache-control"], "no-store")
            self.assertIn(f"kronvenue-ticket-{n + 1}.pkpass", r.headers["content-disposition"])
            files = read_zip(r.body)
            self.assertEqual(set(files), {"pass.json", "manifest.json", "signature", "icon.png", "icon@2x.png",
                                          "logo.png", "logo@2x.png"})
            for name in ("icon.png", "icon@2x.png", "logo.png", "logo@2x.png"):
                self.assertEqual(files[name][:8], b"\x89PNG\r\n\x1a\n", name)
            manifest = json.loads(files["manifest.json"])
            self.assertEqual(set(manifest), set(files) - {"manifest.json", "signature"})
            for name, digest in manifest.items():
                self.assertEqual(digest, hashlib.sha1(files[name]).hexdigest(), name)
            p = json.loads(files["pass.json"])
            self.assertEqual((p["passTypeIdentifier"], p["teamIdentifier"], p["serialNumber"]), (TYPE_ID, TEAM_ID, t["id"]))
            self.assertEqual(p["barcodes"][0]["format"], "PKBarcodeFormatQR")
            self.assertEqual(p["barcodes"][0]["message"], self.engine.ticket_token(t["id"]))   # the engine's signed token
            self.assertEqual(p["barcode"]["message"], t["token"])
            self.assertEqual(p["eventTicket"]["primaryFields"][0]["value"], "Concert")
            self.assertNotIn(o["id"], files["pass.json"].decode())   # the order id is the secret of the whole order
            self.assertEqual(p["relevantDate"], "2030-06-01T20:00:00Z")
            self.assertNotIn("locations", p)    # this venue has no coordinates
            self.assertNotIn("DEMO", json.dumps(p))

    def test_signature_verifies_and_includes_the_chain(self):
        o = self.paid()
        files = read_zip(self.req("GET", self.apple_url(o)).body)
        res = smime_verify(files["manifest.json"], files["signature"])
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn(b"Verification successful", res.stderr)
        self.assertEqual(files["signature"][:1], b"\x30")   # DER
        certs = ossl("pkcs7", "-inform", "DER", "-print_certs", input=files["signature"]).stdout
        self.assertIn(b"CN=KronVenue Test Pass", certs)     # the signer
        self.assertIn(b"CN=KronVenue Test WWDR", certs)     # the intermediate that -certfile adds
        # a manifest that changed after signing must fail
        tampered = files["manifest.json"].replace(b"pass.json", b"pass.jsoN")
        self.assertNotEqual(smime_verify(tampered, files["signature"]).returncode, 0)

    def test_pass_follows_the_language_and_the_venue_coordinates(self):
        o = self.paid()
        self.engine._conn().execute("UPDATE venues SET lat = 45.6427, lng = 25.5887")
        ro = json.loads(read_zip(self.req("GET", self.apple_url(o) + "?lang=ro").body)["pass.json"])
        en = json.loads(read_zip(self.req("GET", self.apple_url(o) + "?lang=en").body)["pass.json"])
        self.assertEqual(ro["eventTicket"]["secondaryFields"][0]["label"], i18n.tr("ro", "wallet.f_date"))
        self.assertEqual(en["eventTicket"]["secondaryFields"][0]["label"], i18n.tr("en", "wallet.f_date"))
        self.assertEqual(en["locations"][0]["latitude"], 45.6427)

    def test_seated_ticket_gets_a_seat_field(self):
        from kronvenue import ext_seating
        vid = self.venue()
        ev = self.engine.create_event(vid, "Film", STARTS, 10, 3000)
        self.engine.set_seat_layout(ev["id"], ext_seating.generate_layout("screening_room", {}), vip_surcharge_bani=1500)
        self.engine.publish_event(ev["id"])
        order = self.engine.reserve(ev["id"], "a@example.ro", 1, "seat-idem-1", seats=["B2"])
        self.engine.confirm_paid("psp-seat-1", order["id"], "ref-seat-1")
        o = self.engine.get_order(order["id"])
        p = json.loads(read_zip(self.req("GET", self.apple_url(o) + "?lang=en").body)["pass.json"])
        seat = {f["key"]: f["value"] for f in p["eventTicket"]["auxiliaryFields"]}["seat"]
        self.assertEqual(seat, "Row B, seat 2")

    def test_ticket_page_shows_one_set_of_buttons_per_valid_ticket(self):
        o = self.paid(qty=3)
        self.engine._conn().execute("UPDATE tickets SET void = 1 WHERE id = ?", (o["tickets"][1]["id"],))
        self.engine._conn().execute("UPDATE tickets SET used_at = ? WHERE id = ?", ("2030-06-01T19:00:00Z", o["tickets"][2]["id"]))
        o = self.engine.get_order(o["id"])
        for lang in ("ro", "en"):
            page = self.req("GET", f"/t/{o['id']}?lang={lang}").text
            self.assertIn(f'href="{self.apple_url(o, 0)}"', page)
            self.assertNotIn(o["tickets"][1]["id"] + ".pkpass", page)   # void
            self.assertNotIn(o["tickets"][2]["id"] + ".pkpass", page)   # used
            self.assertEqual(page.count(i18n.tr(lang, "wallet.apple") + "</a>"), 1)
            self.assertIn(i18n.tr(lang, "wallet.apple_n", n=1), page)    # the accessible name says which ticket
            self.assertNotIn("/wallet/google/", page)                    # only Apple is configured
            self.assertNotIn("DEMO", page)
        # plain links with text only: no wallet logos or trademarked artwork, no inline style
        block = re.search(r'<div class="wallet-actions".*?</div>', page, re.S).group(0)
        for banned in ("<img", "<svg", "style=", "apple.com", "google.com", "background-image"):
            self.assertNotIn(banned, block)
        self.assertRegex(block, r'<a class="btn" href="[^"]+" aria-label="[^"]+">[^<]+</a>')

    def test_not_found_cases_give_404_before_any_signing(self):
        ev = self.event()
        mine, other = self.paid(ev), self.paid(ev)
        refunded = self.paid(ev)
        self.engine.void_order(ev["venue_id"], refunded["id"])
        void_one = self.paid(ev, qty=2)
        self.engine._conn().execute("UPDATE tickets SET void = 1 WHERE id = ?", (void_one["tickets"][0]["id"],))
        pending = self.pending(ev)
        urls = [
            f"/t/{mine['id']}/wallet/apple/{other['tickets'][0]['id']}.pkpass",    # a ticket of another order
            f"/t/{other['id']}/wallet/apple/{mine['tickets'][0]['id']}.pkpass",
            self.apple_url(refunded),                                              # refunded order, void tickets
            f"/t/{void_one['id']}/wallet/apple/{void_one['tickets'][0]['id']}.pkpass",   # one voided ticket
            f"/t/{pending['id']}/wallet/apple/{uuid.uuid4()}.pkpass",              # unpaid order
            f"/t/{uuid.uuid4()}/wallet/apple/{uuid.uuid4()}.pkpass",               # unknown order
            f"/t/{mine['id']}/wallet/apple/{uuid.uuid4()}.pkpass",                 # unknown ticket
            f"/t/{mine['id']}/wallet/apple/{mine['tickets'][0]['id'].upper()}.pkpass",
        ]
        with mock.patch.object(ext_wallet.subprocess, "run", side_effect=AssertionError("openssl must not run")):
            for url in urls:
                r = self.req("GET", url)
                self.assertEqual(r.status, 404, url)
                self.assertIn("text/html", r.headers["content-type"])
        self.assertEqual(self.req("GET", self.apple_url(void_one, 1)).status, 200)   # its other ticket is fine

    def test_unrelated_paths_stay_not_found_or_not_allowed(self):
        o = self.paid()
        self.assertEqual(self.req("POST", self.apple_url(o)).status, 405)
        self.assertEqual(self.req("GET", f"/t/{o['id']}/wallet/apple/{o['tickets'][0]['id']}").status, 404)   # no .pkpass
        self.assertEqual(self.req("GET", f"/t/{o['id']}/wallet/samsung/{o['tickets'][0]['id']}").status, 404)

    def test_openssl_is_run_safely(self):
        o = self.paid()
        real = ext_wallet.subprocess.run
        calls = []

        def spy(args, **kw):
            calls.append((args, kw))
            return real(args, **kw)

        with mock.patch.dict(os.environ, {"TICKET_MASTER_SECRET": "master-secret-xyz", "KRONVENUE_FAKE_WEBHOOK_SECRET": "hook-xyz"}), \
                mock.patch.object(ext_wallet.subprocess, "run", side_effect=spy):
            self.assertEqual(self.req("GET", self.apple_url(o)).status, 200)
        self.assertEqual(len(calls), 1)
        args, kw = calls[0]
        self.assertIsInstance(args, list)                       # an argument list, no shell
        self.assertFalse(kw.get("shell"))
        self.assertGreater(kw["timeout"], 0)
        self.assertEqual(args[1:3], ["smime", "-binary"])
        self.assertIn("-sign", args)
        self.assertEqual(args[args.index("-outform") + 1], "DER")
        self.assertEqual(args[args.index("-certfile") + 1], self.m.wwdr)
        self.assertEqual(args[args.index("-signer") + 1], self.m.cert)
        self.assertEqual(args[args.index("-inkey") + 1], self.m.key)
        env = kw["env"]
        self.assertNotIn("master-secret-xyz", env.values())     # the application's secrets are not handed on
        self.assertFalse([k for k in env if k.startswith("KRONVENUE_") or k == "TICKET_MASTER_SECRET"])

    def test_temporary_files_are_removed(self):
        o = self.paid()
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as scratch, mock.patch.object(tempfile, "tempdir", scratch):
            self.assertEqual(self.req("GET", self.apple_url(o)).status, 200)
            self.assertEqual(os.listdir(scratch), [])
            with mock.patch.object(ext_wallet.subprocess, "run", side_effect=subprocess.TimeoutExpired("openssl", 1)):
                self.assertEqual(self.req("GET", self.apple_url(o)).status, 500)   # even a failed run cleans up
            self.assertEqual(os.listdir(scratch), [])

    def test_download_rate_limit(self):
        o = self.paid()
        with mock.patch.object(ext_wallet, "DOWNLOADS_PER_MINUTE", 3):
            app = self.make_app({"KRONVENUE_ENV": "test", **self.m.apple_env()})
        codes = [self.req("GET", self.apple_url(o), app=app).status for _ in range(5)]
        self.assertEqual(codes, [200, 200, 200, 429, 429])

    def test_a_failing_openssl_gives_a_plain_500(self):
        o = self.paid()
        broken = self.make_app({"KRONVENUE_ENV": "test", **self.m.apple_env(KRONVENUE_APPLE_PASS_KEY=self.m.cert)})
        r = self.req("GET", self.apple_url(o), app=broken)
        self.assertEqual(r.status, 500)
        self.assertNotIn(self.m.cert, r.text)
        self.assertNotIn("openssl", r.text.lower())


@needs_openssl
class LockedKey(LogCase):
    """A password-protected key: the password goes to openssl in an environment variable and nowhere else."""

    @classmethod
    def setUpClass(cls):
        cls.m = locked()

    def setUp(self):
        self.wallet_env = self.m.apple_env()
        super().setUp()

    def test_signs_with_the_password_and_never_shows_it(self):
        o = self.paid()
        real = ext_wallet.subprocess.run
        calls = []

        def spy(args, **kw):
            calls.append((list(args), kw))
            return real(args, **kw)

        with mock.patch.object(ext_wallet.subprocess, "run", side_effect=spy):
            r = self.req("GET", self.apple_url(o))
        self.assertEqual(r.status, 200, r.body[:300])
        files = read_zip(r.body)
        self.assertEqual(smime_verify(files["manifest.json"], files["signature"]).returncode, 0)
        args, kw = calls[0]
        self.assertFalse([a for a in args if PASSWORD in a], "the password must not be on the command line")
        self.assertEqual(args[args.index("-passin") + 1], f"env:{ext_wallet.PASSWORD_VAR}")
        self.assertEqual(kw["env"][ext_wallet.PASSWORD_VAR], PASSWORD)
        self.assertNotIn(PASSWORD, repr(self.app.wallet.apple()))   # not even when the credentials object is printed
        self.assertNotIn(PASSWORD.encode(), r.body + b"".join(files.values()))
        self.assertNotIn(PASSWORD, str(r.headers))
        self.assertNotIn(PASSWORD, self.log.text)

    def test_wrong_or_missing_password_fails_quietly(self):
        o = self.paid()
        for env in (self.m.apple_env(KRONVENUE_APPLE_PASS_KEY_PASSWORD="not-" + PASSWORD),
                    {k: v for k, v in self.m.apple_env().items() if k != "KRONVENUE_APPLE_PASS_KEY_PASSWORD"}):
            app = self.make_app({"KRONVENUE_ENV": "test", **env})
            r = self.req("GET", self.apple_url(o), app=app)
            self.assertEqual(r.status, 500)
            for secret in (PASSWORD, "not-" + PASSWORD, self.m.key, "PRIVATE KEY"):
                self.assertNotIn(secret, r.text)
                self.assertNotIn(secret, str(r.headers))
                self.assertNotIn(secret, self.log.text)
        self.assertIn("openssl smime failed", self.log.text)   # the failure itself is logged, without the detail


@needs_openssl
class GoogleSave(LogCase):
    @classmethod
    def setUpClass(cls):
        cls.m = plain()

    def setUp(self):
        self.wallet_env = self.m.google_env()
        super().setUp()

    def jwt(self, url):
        r = self.req("GET", url)
        self.assertEqual(r.status, 302, r.body[:300])
        self.assertEqual(r.headers["cache-control"], "no-store")
        loc = r.headers["location"]
        self.assertTrue(loc.startswith("https://pay.google.com/gp/v/save/"))
        token = loc[len("https://pay.google.com/gp/v/save/"):]
        self.assertRegex(token, r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$")   # base64url, no padding
        return token

    def test_redirects_to_a_signed_save_link(self):
        o = self.paid(qty=2)
        t = o["tickets"][1]
        token = self.jwt(self.google_url(o, 1))
        head_b64, claims_b64, sig_b64 = token.split(".")
        header, claims = json.loads(b64url_decode(head_b64)), json.loads(b64url_decode(claims_b64))
        self.assertEqual(header, {"alg": "RS256", "typ": "JWT"})
        self.assertEqual((claims["iss"], claims["aud"], claims["typ"]), (SA_EMAIL, "google", "savetowallet"))
        self.assertEqual(claims["origins"], [BASE])
        self.assertEqual(claims["iat"], int(self.clock.t))
        cls, obj = claims["payload"]["eventTicketClasses"][0], claims["payload"]["eventTicketObjects"][0]
        self.assertEqual(cls["id"], f"{ISSUER}.kronvenue-event-{o['event_id']}")
        self.assertEqual(obj["id"], f"{ISSUER}.{t['id']}")
        self.assertEqual(obj["classId"], cls["id"])
        self.assertEqual(obj["barcode"], {"type": "QR_CODE", "value": self.engine.ticket_token(t["id"])})
        self.assertEqual(cls["eventName"]["defaultValue"]["value"], "Concert")
        self.assertEqual(cls["dateTime"]["start"], "2030-06-01T23:00:00+03:00")
        self.assertNotIn("logo", cls)
        self.assertNotIn("ticketHolderName", obj)
        self.assertNotIn("seatInfo", obj)
        self.assertNotIn("locations", cls)
        self.assertLess(len(self.req("GET", self.google_url(o, 1)).headers["location"]), 1800)   # Google's documented limit
        self.assertNotIn(o["id"], json.dumps(claims))   # the order id stays out of anything Google stores

    def test_signature_is_rs256_over_the_first_two_parts(self):
        token = self.jwt(self.google_url(self.paid()))
        head_b64, claims_b64, sig_b64 = token.split(".")
        sig = b64url_decode(sig_b64)
        self.assertEqual(len(sig), 256)   # RSA 2048
        self.assertTrue(rs256_verify(f"{head_b64}.{claims_b64}".encode(), sig, self.m.pub))
        self.assertFalse(rs256_verify(f"{head_b64}.{claims_b64}x".encode(), sig, self.m.pub))   # tampered claims
        flipped = bytes([sig[0] ^ 1]) + sig[1:]
        self.assertFalse(rs256_verify(f"{head_b64}.{claims_b64}".encode(), flipped, self.m.pub))

    def test_the_downloaded_service_account_json_works_as_the_key_file(self):
        o = self.paid()
        app = self.make_app({"KRONVENUE_ENV": "test", **self.m.google_env(key_file=self.m.json_key)})
        r = self.req("GET", self.google_url(o), app=app)
        self.assertEqual(r.status, 302)
        head_b64, claims_b64, sig_b64 = r.headers["location"].rsplit("/", 1)[1].split(".")
        self.assertTrue(rs256_verify(f"{head_b64}.{claims_b64}".encode(), b64url_decode(sig_b64), self.m.pub))
        bad = Path(self.m.dir.name) / "bad.json"
        bad.write_text('{"private_key": "nope"}')
        broken = self.make_app({"KRONVENUE_ENV": "test", **self.m.google_env(key_file=str(bad))})
        self.assertEqual(self.req("GET", self.google_url(o), app=broken).status, 500)

    def test_logo_url_is_used_only_when_it_is_public_https(self):
        o = self.paid()
        for url, expected in (("https://cdn.example.com/kv.png", True), ("http://cdn.example.com/kv.png", False)):
            app = self.make_app({"KRONVENUE_ENV": "test",
                                 **self.m.google_env(KRONVENUE_GOOGLE_WALLET_LOGO_URL=url)})
            claims = json.loads(b64url_decode(self.req("GET", self.google_url(o), app=app)
                                              .headers["location"].rsplit("/", 1)[1].split(".")[1]))
            self.assertEqual("logo" in claims["payload"]["eventTicketClasses"][0], expected, url)

    def test_ticket_page_shows_only_the_google_button(self):
        o = self.paid(qty=2)
        for lang in ("ro", "en"):
            page = self.req("GET", f"/t/{o['id']}?lang={lang}").text
            self.assertEqual(page.count(i18n.tr(lang, "wallet.google") + "</a>"), 2)   # one per ticket
            self.assertIn(f'href="{self.google_url(o, 0)}"', page)
            self.assertIn(f'href="{self.google_url(o, 1)}"', page)
            self.assertNotIn(".pkpass", page)

    def test_not_found_cases_give_404(self):
        ev = self.event()
        mine, other, refunded = self.paid(ev), self.paid(ev), self.paid(ev)
        self.engine.void_order(ev["venue_id"], refunded["id"])
        for url in (f"/t/{mine['id']}/wallet/google/{other['tickets'][0]['id']}", self.google_url(refunded),
                    f"/t/{self.pending(ev)['id']}/wallet/google/{uuid.uuid4()}",
                    f"/t/{uuid.uuid4()}/wallet/google/{uuid.uuid4()}"):
            self.assertEqual(self.req("GET", url).status, 404, url)

    def test_signing_failure_never_leaks_the_key(self):
        o = self.paid()
        pem_line = Path(self.m.key).read_text().splitlines()[1]
        garbage = Path(self.m.dir.name) / "garbage.pem"
        garbage.write_text("-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n")
        app = self.make_app({"KRONVENUE_ENV": "test", **self.m.google_env(key_file=str(garbage))})
        r = self.req("GET", self.google_url(o), app=app)
        self.assertEqual(r.status, 500)
        self.assertNotIn(pem_line, r.text + str(r.headers) + self.log.text)
        self.assertNotIn(str(garbage), r.text)


@needs_openssl
class NoSecretsAnywhere(LogCase):
    """Run the whole flow with a protected key and look for the secrets in every response and every log line."""

    @classmethod
    def setUpClass(cls):
        cls.m, cls.g = locked(), plain()   # Apple key with a password; the Google service account key has none

    def setUp(self):
        self.wallet_env = {**self.m.apple_env(), **self.g.google_env()}
        super().setUp()

    def test_no_response_and_no_log_line_holds_a_secret(self):
        o = self.paid(qty=2)
        key_lines = [ln for mat in (self.m, self.g) for ln in Path(mat.key).read_text().splitlines()[1:-1] if len(ln) > 20]
        secrets = [PASSWORD, *key_lines, "BEGIN ENCRYPTED PRIVATE KEY", "BEGIN PRIVATE KEY", "master-secret"]
        seen = []
        for url in (f"/t/{o['id']}", f"/t/{o['id']}?lang=en", self.apple_url(o, 0), self.apple_url(o, 1),
                    self.google_url(o, 0), self.ics_url(o), f"/t/{uuid.uuid4()}/wallet/apple/{uuid.uuid4()}.pkpass"):
            r = self.req("GET", url)
            seen.append(r.body + str(r.headers).encode())
            if r.headers["content-type"] == "application/vnd.apple.pkpass":
                seen.extend(read_zip(r.body).values())
        # the Google save link holds a Base64 JWT: decode it as well
        loc = self.req("GET", self.google_url(o))
        for part in loc.headers["location"].rsplit("/", 1)[1].split("."):
            seen.append(b64url_decode(part))
        blob = b"\n".join(seen)
        for secret in secrets:
            self.assertNotIn(secret.encode(), blob, secret)
            self.assertNotIn(secret, self.log.text, secret)
        for path in (self.m.key, self.m.cert, self.m.wwdr, self.g.key):
            self.assertNotIn(path.encode(), blob)
            self.assertNotIn(path, self.log.text)
        self.assertNotIn(SA_EMAIL.encode(), b"\n".join(read_zip(self.req("GET", self.apple_url(o)).body).values()))


@needs_openssl
class BuyerName(WalletCase):
    """The orders table may have a buyer name: Google gets it as ticketHolderName, the Apple pass and the calendar never."""

    @classmethod
    def setUpClass(cls):
        cls.m = plain()

    def setUp(self):
        self.wallet_env = {**self.m.apple_env(), **self.m.google_env()}
        super().setUp()

    def test_name_goes_to_google_only_and_only_when_there_is_one(self):
        columns = {r["name"] for r in self.engine._conn().execute("PRAGMA table_info(orders)")}
        if "buyer_name" not in columns:
            self.skipTest("the orders table has no buyer_name column")
        ev = self.event()
        named = self.engine.reserve(ev["id"], "b@example.ro", 1, "named-idem-1", buyer_name="Ioana Pop")
        self.engine.confirm_paid("psp-named", named["id"], "ref-named")
        named = self.engine.get_order(named["id"])
        anonymous = self.paid(ev)

        def claims(o):
            r = self.req("GET", self.google_url(o))
            self.assertEqual(r.status, 302)
            return json.loads(b64url_decode(r.headers["location"].rsplit("/", 1)[1].split(".")[1]))

        self.assertEqual(claims(named)["payload"]["eventTicketObjects"][0]["ticketHolderName"], "Ioana Pop")
        self.assertNotIn("ticketHolderName", claims(anonymous)["payload"]["eventTicketObjects"][0])
        pass_files = read_zip(self.req("GET", self.apple_url(named)).body)
        self.assertNotIn(b"Ioana", b"".join(pass_files.values()))
        self.assertNotIn(b"Ioana", self.req("GET", self.ics_url(named)).body)


# =========================================================================== demo mode

@needs_openssl
class DemoMode(LogCase):
    wallet_env = {"KRONVENUE_WALLET_DEMO": "1"}

    def test_demo_turns_the_buttons_on_and_marks_them(self):
        o = self.paid(qty=2)
        self.assertTrue(self.app.wallet.demo)
        for lang in ("ro", "en"):
            page = self.req("GET", f"/t/{o['id']}?lang={lang}").text
            for key in ("wallet.apple", "wallet.google"):
                self.assertEqual(page.count(i18n.tr(lang, key) + "</a>"), 2, key)
            self.assertEqual(page.count(i18n.tr(lang, "wallet.demo_note")), 2)   # under each ticket
            self.assertIn(self.apple_url(o, 1), page)
            self.assertIn(self.google_url(o, 1), page)
            self.assertIn(i18n.tr(lang, "wallet.calendar"), page)

    def test_demo_pass_is_signed_valid_for_openssl_and_marked_demo(self):
        o = self.paid()
        r = self.req("GET", self.apple_url(o) + "?lang=en")
        self.assertEqual(r.status, 200, r.body[:300])
        files = read_zip(r.body)
        self.assertEqual(smime_verify(files["manifest.json"], files["signature"]).returncode, 0)
        p = json.loads(files["pass.json"])
        self.assertIn("DEMO", p["description"])
        self.assertIn("not valid in a real wallet", json.dumps(p["eventTicket"]["backFields"]))
        self.assertEqual(p["passTypeIdentifier"], "pass.invalid.kronvenue.demo")
        for name, digest in json.loads(files["manifest.json"]).items():
            self.assertEqual(digest, hashlib.sha1(files[name]).hexdigest(), name)

    def test_demo_google_link_is_signed_with_the_throwaway_key(self):
        o = self.paid()
        r = self.req("GET", self.google_url(o))
        self.assertEqual(r.status, 302)
        head_b64, claims_b64, sig_b64 = r.headers["location"].rsplit("/", 1)[1].split(".")
        claims = json.loads(b64url_decode(claims_b64))
        self.assertIn("DEMO", claims["payload"]["eventTicketClasses"][0]["eventName"]["defaultValue"]["value"])
        key = self.app.wallet._demo_google.key_file
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            pub = str(Path(d, "pub.pem"))
            self.assertEqual(ossl("pkey", "-in", key, "-pubout", "-out", pub).returncode, 0)
            self.assertTrue(rs256_verify(f"{head_b64}.{claims_b64}".encode(), b64url_decode(sig_b64), pub))

    def test_demo_is_refused_outside_test_environments(self):
        o = self.paid()
        for env in ({"KRONVENUE_WALLET_DEMO": "1"}, {"KRONVENUE_WALLET_DEMO": "1", "KRONVENUE_ENV": "production"},
                    {"KRONVENUE_WALLET_DEMO": "1", "KRONVENUE_ENV": "Test"}):
            self.log.records.clear()
            app = self.make_app(env)
            self.assertFalse(app.wallet.demo, env)
            self.assertEqual(self.req("GET", f"/t/{o['id']}", app=app).text.count("/wallet/"), 0, env)
            self.assertEqual(self.req("GET", self.apple_url(o), app=app).status, 501)
            self.assertEqual(self.req("GET", self.google_url(o), app=app).status, 501)
            self.assertIn("refused", self.log.text)
            self.assertIn("calendar.ics", self.req("GET", f"/t/{o['id']}", app=app).text)   # the calendar is still there

    def test_only_the_value_1_turns_demo_on(self):
        for value in ("0", "", "true", "yes", "2"):
            self.assertFalse(self.make_app({"KRONVENUE_ENV": "test", "KRONVENUE_WALLET_DEMO": value}).wallet.demo, value)

    def test_real_credentials_win_over_demo(self):
        m = plain()
        app = self.make_app({"KRONVENUE_ENV": "test", "KRONVENUE_WALLET_DEMO": "1", **m.apple_env()})
        o = self.paid()
        p = json.loads(read_zip(self.req("GET", self.apple_url(o), app=app).body)["pass.json"])
        self.assertEqual(p["passTypeIdentifier"], TYPE_ID)
        self.assertNotIn("DEMO", p["description"])


if __name__ == "__main__":
    unittest.main()
