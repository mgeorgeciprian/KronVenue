"""White-label Brand plan (kronvenue/whitelabel.py, kronvenue/ext_sites.py, scripts/admin.py).

Plan gating (a lapsed plan falls back to the KronVenue look and keeps the saved data), the admin script (grant, revoke,
nothing without --yes), the logo (parsed and cleaned by the poster parser), colours and contrast, the preview endpoint,
the branded buyer journey (event page, checkout, ticket page, email, Wallet pass) for active plans only, ownership,
injection in names, Romanian/English parity, and proof that no HTTP route can change a plan. In-process WSGI only."""
import email
import email.policy
import hashlib
import io
import json
import os
import random
import re
import sqlite3
import struct
import subprocess
import sys
import time
import unittest
import zipfile
import zlib
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_support import BUYER, ApiCase  # noqa: E402
from kronvenue import api, ext_posters, ext_sites, ext_wallet, i18n, pricing, whitelabel, whitelabel_text  # noqa: E402
from kronvenue import admin_cli  # noqa: E402  (the platform-admin commands that scripts/admin.py adds)

ROOT = Path(__file__).resolve().parent.parent
ADMIN = ROOT / "scripts" / "admin.py"
sys.path.insert(0, str(ROOT / "scripts"))
import admin  # noqa: E402  (scripts/admin.py)

PAYLOADS = ('"><script>alert(1)</script>', "<img src=x onerror=alert(1)>", "'\"&<>", "</script><script>alert(1)</script>",
            "<svg/onload=alert(1)>", '" onmouseover="alert(1)', "{{7*7}} ${7*7} %3Cscript%3E")
UTC = timezone.utc


# =============================================================================== images built byte by byte

def chunk(kind: bytes, body: bytes = b"") -> bytes:
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def png(w=600, h=200, *, extra=b"", anim=False) -> bytes:
    raw = b"".join(b"\x00" + b"\x14\x21\x3d\xff" * w for _ in range(h))      # RGBA rows, filter 0
    out = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
    if anim:
        out += chunk(b"acTL", struct.pack(">II", 2, 0))
    return out + extra + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND")


def seg(marker: int, payload: bytes) -> bytes:
    return bytes([0xFF, marker]) + struct.pack(">H", len(payload) + 2) + payload


def jpeg(w=600, h=300, *, app=b"") -> bytes:
    """A baseline grey JPEG: both Huffman tables hold one code, so every 8x8 block is two zero bits."""
    blocks = ((w + 7) // 8) * ((h + 7) // 8)
    out = b"\xff\xd8" + app + seg(0xDB, b"\x00" + b"\x01" * 64)
    out += seg(0xC0, struct.pack(">BHHB", 8, h, w, 1) + bytes([1, 0x11, 0]))
    out += seg(0xC4, b"\x00" + bytes([1] + [0] * 15) + b"\x00") + seg(0xC4, b"\x10" + bytes([1] + [0] * 15) + b"\x00")
    out += seg(0xDA, bytes([1, 1, 0x00, 0x00, 0x3F, 0x00])) + b"\x00" * ((blocks * 2 + 7) // 8)
    return out + b"\xff\xd9"


def webp(w=600, h=200) -> bytes:
    bits = (w - 1) | ((h - 1) << 14)
    body = b"\x2f" + bits.to_bytes(4, "little") + b"\x00" * 8
    riff = b"WEBP" + b"VP8L" + struct.pack("<I", len(body)) + body + (b"\x00" if len(body) & 1 else b"")
    return b"RIFF" + struct.pack("<I", len(riff)) + riff


class Tags(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tags, self.attrs = [], []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))
        self.attrs += [(tag, k, v) for k, v in attrs]


def tags(markup):
    p = Tags()
    p.feed(markup)
    return p


def part(markup, tag):
    m = re.search(rf"<{tag}\b[^>]*>(.*?)</{tag}>", markup, re.S)
    return m.group(1) if m else ""


def theme_vars(css):
    return {m.group(1): m.group(2) for m in re.finditer(r"--(?:kv-)?([a-z0-9-]+):(#[0-9a-f]{6})", css.rsplit(":root{", 1)[1])}


# =============================================================================== shared set-up

class WLCase(ApiCase):
    def setUp(self):
        super().setUp()
        self.media = os.path.join(self._tmp.name, "media")
        self.app = api.create_app(self.engine, env={"KRONVENUE_ENV": "test", "KRONVENUE_MEDIA_DIR": self.media},
                                  provider=self.provider, outbox_dir=self.outbox, base_url="http://test.local",
                                  limits=self.limits)
        self.sites = self.app.ext_sites
        for name in ("write", "domain", "logo", "preview"):
            self.sites.rl[name] = api.RateLimiter(10 ** 6, 3600)
        self.dns = {}
        self.sites.dns_lookup = lambda name, rtype: list(self.dns.get((name, rtype), []))

    # --- helpers
    @staticmethod
    def h(key):
        return {"X-Venue-Key": key}

    def vid(self, key):
        return self.engine.authenticate_venue(key)

    def today(self):
        return whitelabel.today(self.clock())

    def grant(self, key, months=1):
        return whitelabel.grant(self.engine.db_path, self.vid(key), months, on=self.today())

    def revoke(self, key):
        return whitelabel.revoke(self.engine.db_path, self.vid(key), on=self.today())

    def plan(self, key):
        return self.req("GET", "/api/venues/me/site/plan", headers=self.h(key)).json()

    def put(self, key, body, lang=None):
        return self.req("PUT", "/api/venues/me/site" + (f"?lang={lang}" if lang else ""), headers=self.h(key), body=body)

    def site(self, key):
        return self.req("GET", "/api/venues/me/site", headers=self.h(key)).json()

    def make_site(self, key, slug="club-wl", **fields):
        r = self.put(key, dict({"slug": slug, "display_name": "Club WL"}, **fields))
        self.assertEqual(r.status, 201, r.text)
        return r.json()

    def logo(self, key, data, ctype="image/png"):
        return self.req("POST", "/api/venues/me/site/logo", headers=self.h(key), raw=data, ctype=ctype)

    def own_domain(self, key, domain):
        r = self.req("POST", "/api/venues/me/site/domain", headers=self.h(key), body={"domain": domain})
        self.assertIn(r.status, (200, 201), r.text)
        txt = r.json()["records"][1]
        self.dns[(txt["name"], "TXT")] = [txt["value"]]
        self.assertTrue(self.req("POST", "/api/venues/me/site/domain/verify", headers=self.h(key)).json()["verified"])

    def branded(self, key, slug="club-wl", **fields):
        """A venue with an active plan, its own colours and a wide PNG logo."""
        self.grant(key, 1)
        self.make_site(key, slug, accent="#fca311", background="#14213d", **fields)
        r = self.logo(key, png(600, 200))
        self.assertEqual(r.status, 201, r.text)
        return r.json()["logo"]

    def paid_order(self, ev, lang="en"):
        r = self.req("POST", f"/api/checkout?lang={lang}", body={"event_id": ev["id"], "email": "buyer@example.ro", "qty": 1,
                                                              "idempotency_key": f"k-{random.random()}", **BUYER})
        self.assertEqual(r.status, 200, r.text)
        oid = r.json()["order_id"]
        if r.json()["status"] != "paid":
            self.assertEqual(self.req("POST", f"/api/test-payments/{oid}/complete?lang={lang}").status, 200)
        return oid

    def email_html(self, oid):
        raw = Path(self.outbox, f"order-{oid}.eml").read_bytes()
        return email.message_from_bytes(raw, policy=email.policy.default).get_body(("html",)).get_content()


# =============================================================================== plan gating

class PlanGating(WLCase):
    def setUp(self):
        super().setUp()
        self.key = self.venue()
        self.make_site(self.key)                       # Basic plan: identity only

    def test_a_basic_venue_cannot_save_branding_and_nothing_is_half_saved(self):
        h = self.h(self.key)
        for body in ({"accent": "#ff0000"}, {"background": "#ffffff"}, {"hide_kronvenue_branding": True},
                     {"accent": "#FF0000", "display_name": "Renamed"}):
            r = self.put(self.key, body)
            self.assertEqual((r.status, r.json()["error"]), (403, "plan_required"), body)
        s = self.site(self.key)
        self.assertEqual((s["display_name"], s["accent"], s["hide_kronvenue_branding"]), ("Club WL", "#ffb23e", False))
        # identity, unchanged colours (also written in capitals) and showing the mention are free
        r = self.put(self.key, {"display_name": "Club Two", "accent": "#FFB23E", "background": "#211a14",
                                "hide_kronvenue_branding": False, "tagline": {"en": "Hi"}})
        self.assertEqual(r.status, 200, r.text)
        r = self.req("POST", "/api/venues/me/site/domain", headers=h, body={"domain": "tickets.club-wl.ro"})
        self.assertEqual((r.status, r.json()["error"]), (403, "plan_required"))
        self.assertEqual(self.logo(self.key, png()).status, 403)
        self.assertEqual(self.req("DELETE", "/api/venues/me/site/logo", headers=h).status, 200)
        self.assertEqual(self.req("DELETE", "/api/venues/me/site/domain", headers=h).status, 200)
        # a new venue cannot create its site with colours either
        other = self.venue()
        r = self.put(other, {"slug": "other-one", "display_name": "O", "accent": "#123456"})
        self.assertEqual(r.status, 403)
        self.assertEqual(self.req("GET", "/api/venues/me/site", headers=self.h(other)).status, 404)

    def test_the_refusal_names_the_plan_and_its_price_in_both_languages(self):
        msgs = {lang: self.put(self.key, {"accent": "#ff0000"}, lang=lang).json()["message"] for lang in ("ro", "en")}
        self.assertNotEqual(msgs["ro"], msgs["en"])
        for msg in msgs.values():
            self.assertIn("Brand", msg)
            self.assertIn("100 RON", msg)
            self.assertNotRegex(msg, r"\{\w+\}|wl\.")

    def test_plan_endpoint_shows_the_price_and_the_basic_state(self):
        for lang, vat in (("en", "plus VAT if applicable"), ("ro", "plus TVA, dacă se aplică")):
            p = self.req("GET", f"/api/venues/me/site/plan?lang={lang}", headers=self.h(self.key)).json()
            self.assertEqual((p["plan"], p["active"], p["expired"], p["brand_until"]), ("basic", False, False, None))
            self.assertEqual((p["price_bani"], p["currency"], p["period"]), (pricing.BRAND_PLAN_MONTHLY_BANI, "RON", "month"))
            self.assertEqual(pricing.BRAND_PLAN_MONTHLY_BANI, 10000)
            self.assertIn("100 RON", p["price_text"])
            self.assertEqual(p["vat_note"], vat)
            self.assertEqual(p["venue_id"], self.vid(self.key))
            self.assertEqual(p["activation"], "contact_us")

    def test_basic_venue_page_has_the_kronvenue_look(self):
        page = self.req("GET", "/v/club-wl?lang=en").text
        self.assertIn("Tickets by KronVenue", page)
        css = self.req("GET", "/v/club-wl/theme.css").text
        v = theme_vars(css)
        self.assertEqual((v["bg"], v["accent"]), ("#211a14", "#ffb23e"))
        self.assertEqual(self.req("GET", "/v/club-wl/brand.css").status, 404)

    def test_an_active_plan_applies_and_a_lapsed_one_falls_back_keeping_every_setting(self):
        self.grant(self.key, 1)                        # the site exists already (made on the Basic plan)
        self.assertEqual(self.put(self.key, {"accent": "#fca311", "background": "#14213d",
                                             "hide_kronvenue_branding": True}).status, 200)
        logo = self.logo(self.key, png(600, 200)).json()["logo"]
        self.own_domain(self.key, "tickets.club-wl.ro")
        ev = self.event(self.key, "Branded Night")

        def surfaces():
            return {"page": self.req("GET", "/v/club-wl?lang=en").text,
                    "css": theme_vars(self.req("GET", "/v/club-wl/theme.css").text),
                    "host": self.req("GET", "/", headers={"Host": "tickets.club-wl.ro"}).text,
                    "event": self.req("GET", f"/e/{ev['id']}?lang=en").text,
                    "brand_css": self.req("GET", "/v/club-wl/brand.css").status}

        on = surfaces()
        self.assertIn(logo["url"], on["page"])
        self.assertNotIn("Tickets by KronVenue", on["page"])
        self.assertEqual((on["css"]["bg"], on["css"]["accent"]), ("#14213d", "#fca311"))
        self.assertIn('data-page="site"', on["host"])
        self.assertIn('<link rel="canonical" href="http://tickets.club-wl.ro/?lang=en">', on["page"])
        self.assertIn("/v/club-wl/brand.css?v=", on["event"])
        self.assertEqual(on["brand_css"], 200)

        self.clock.t += 40 * 86400                         # the month is over
        off = surfaces()
        self.assertNotIn(logo["url"], off["page"])
        self.assertIn("Tickets by KronVenue", off["page"])
        self.assertEqual((off["css"]["bg"], off["css"]["accent"]), ("#211a14", "#ffb23e"))
        self.assertIn('data-page="landing"', off["host"], "a lapsed plan stops serving the custom domain")
        self.assertIn('<link rel="canonical" href="http://test.local/v/club-wl?lang=en">', off["page"])
        self.assertNotIn("brand.css", off["event"])
        self.assertIn('<span class="dot" aria-hidden="true"></span>KronVenue</a>', off["event"])
        self.assertEqual(off["brand_css"], 404)
        # nothing was lost
        s = self.site(self.key)
        self.assertEqual((s["accent"], s["background"], s["hide_kronvenue_branding"]), ("#fca311", "#14213d", True))
        self.assertEqual((s["custom_domain"], s["domain_verified"], s["domain_live"]), ("tickets.club-wl.ro", True, False))
        self.assertEqual(s["logo"]["id"], logo["id"])
        self.assertEqual((s["branding_active"], s["plan"]["plan"], s["plan"]["expired"]), (False, "brand", True))
        self.assertEqual(self.req("GET", logo["url"]).status, 200, "the settings page still previews the saved logo")
        # editing identity while lapsed keeps the branding values too
        self.assertEqual(self.put(self.key, {"tagline": {"en": "Still here"}, "accent": "#fca311"}).status, 200)
        # renewal brings everything back
        self.grant(self.key, 1)
        back = surfaces()
        self.assertIn(logo["url"], back["page"])
        self.assertNotIn("Tickets by KronVenue", back["page"])
        self.assertIn('data-page="site"', back["host"])
        self.assertEqual(back["css"]["accent"], "#fca311")

    def test_the_last_day_counts_in_romanian_time(self):
        _venue, _before, after = self.grant(self.key, 1)
        self.assertEqual(after.until, date(2030, 4, 9))                      # granted on 10 March 2030
        self.clock.t = datetime(2030, 4, 9, 20, 30, tzinfo=UTC).timestamp()   # 23:30 in Bucharest (summer time)
        self.assertTrue(self.plan(self.key)["active"])
        self.clock.t = datetime(2030, 4, 9, 21, 30, tzinfo=UTC).timestamp()   # 00:30 on 10 April in Bucharest
        p = self.plan(self.key)
        self.assertEqual((p["active"], p["expired"], p["brand_until"]), (False, True, "2030-04-09"))

    def test_grants_extend_an_active_plan_and_restart_after_a_revoke(self):
        self.assertEqual(self.grant(self.key, 1)[2].until, date(2030, 4, 9))
        self.assertEqual(self.grant(self.key, 2)[2].until, date(2030, 6, 9))   # from 10 April, two months
        _v, before, after = self.revoke(self.key)
        self.assertEqual((before.active, after.plan, after.active, after.until), (True, "basic", False, None))
        self.assertEqual(self.grant(self.key, 1)[2].until, date(2030, 4, 9))

    def test_month_arithmetic(self):
        self.assertEqual(whitelabel.add_months(date(2031, 1, 31), 1), date(2031, 2, 28))
        self.assertEqual(whitelabel.add_months(date(2032, 1, 31), 1), date(2032, 2, 29))
        self.assertEqual(whitelabel.add_months(date(2030, 12, 15), 1), date(2031, 1, 15))
        self.assertEqual(whitelabel.add_months(date(2030, 3, 10), 12), date(2031, 3, 10))
        self.assertEqual(whitelabel.today(datetime(2030, 3, 9, 22, 30, tzinfo=UTC).timestamp()), date(2030, 3, 10))

    def test_a_damaged_plan_row_counts_as_basic(self):
        self.grant(self.key, 1)
        with sqlite3.connect(self.engine.db_path) as c:
            c.execute("UPDATE venue_plans SET brand_until = '2099-99-99'")
        self.assertFalse(self.plan(self.key)["active"])
        self.assertEqual(self.put(self.key, {"accent": "#ff0000"}).status, 403)


# =============================================================================== the admin script

class AdminScript(WLCase):
    def setUp(self):
        super().setUp()
        self.clock.t = time.time()                     # the script works with the real date
        self.key = self.venue()
        self.v = self.vid(self.key)
        self.db = self.engine.db_path

    def run_admin(self, *args):
        out = io.StringIO()
        return admin.main(["--db", self.db, *args], out=out), out.getvalue()

    def state(self):
        return whitelabel.current(self.db, self.v, on=whitelabel.today(time.time()))[1]

    def test_grant_writes_nothing_without_confirmation(self):
        code, text = self.run_admin("grant", self.v, "--months", "3")
        self.assertEqual(code, 2)
        self.assertIn("Nothing changed", text)
        self.assertIn("--yes", text)
        self.assertEqual(self.state(), whitelabel.BASIC)
        with sqlite3.connect(self.db) as c:
            has = c.execute("SELECT 1 FROM sqlite_master WHERE name = 'venue_plans'").fetchone()
            rows = c.execute("SELECT COUNT(*) FROM venue_plans").fetchone()[0] if has else 0
        self.assertEqual(rows, 0)

    def test_grant_and_revoke_with_confirmation(self):
        today = whitelabel.today(time.time())
        code, text = self.run_admin("grant", self.v, "--months", "3", "--yes", "--note", "paid by bank transfer")
        self.assertEqual(code, 0, text)
        self.assertIn("Granted", text)
        until = whitelabel.add_months(today, 3) - timedelta(days=1)
        self.assertEqual(self.state().until, until)
        self.assertTrue(self.state().active)
        self.assertTrue(self.plan(self.key)["active"], "the app sees the plan at once")
        # by owner email, any case: extends the active plan from its last day
        code, _ = self.run_admin("grant", "QA-OWNER1@example.ro", "--months", "1", "--yes")
        self.assertEqual(code, 0)
        self.assertEqual(self.state().until, whitelabel.add_months(until + timedelta(days=1), 1) - timedelta(days=1))
        # branding saved while active stays saved after the revoke
        self.make_site(self.key, accent="#fca311")
        code, text = self.run_admin("revoke", self.v)
        self.assertEqual(code, 2)
        self.assertTrue(self.state().active, "not revoked without --yes")
        code, text = self.run_admin("revoke", self.v, "--yes")
        self.assertEqual(code, 0, text)
        self.assertEqual((self.state().plan, self.state().active), ("basic", False))
        self.assertEqual(self.site(self.key)["accent"], "#fca311")
        self.assertFalse(self.plan(self.key)["active"])

    def test_refusals(self):
        for args in (("grant", "no-such-venue", "--months", "1", "--yes"), ("grant", self.v, "--months", "0", "--yes"),
                     ("grant", self.v, "--months", "37", "--yes"), ("revoke", "nobody@example.ro", "--yes"),
                     ("grant", self.v, "--months", "0")):
            code, text = self.run_admin(*args)
            self.assertEqual(code, 1, args)
            self.assertIn("Refused", text)
        missing = os.path.join(self._tmp.name, "typo.sqlite")
        out = io.StringIO()
        self.assertEqual(admin.main(["--db", missing, "grant", self.v, "--months", "1", "--yes"], out=out), 1)
        self.assertFalse(os.path.exists(missing), "a typo never creates a database")
        self.assertEqual(self.state(), whitelabel.BASIC)

    def test_list(self):
        self.run_admin("grant", self.v, "--months", "2", "--yes")
        other = self.venue()
        code, text = self.run_admin("list")
        self.assertEqual(code, 0)
        self.assertIn(self.v, text)
        self.assertIn("brand until", text)
        self.assertIn(self.vid(other), text)
        self.assertIn("100.00 RON / month", text)
        code, text = self.run_admin("list", "--json")
        rows = {r["id"]: r for r in json.loads(text)}
        self.assertTrue(rows[self.v]["active"])
        self.assertEqual(rows[self.vid(other)]["plan"], "basic")

    def test_the_script_runs_on_its_own(self):
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        r = subprocess.run([sys.executable, str(ADMIN), "--db", self.db, "list"], capture_output=True, text=True,
                           timeout=60, cwd=self._tmp.name, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(self.v, r.stdout)
        r = subprocess.run([sys.executable, str(ADMIN), "--db", self.db, "grant", self.v, "--months", "1"],
                           capture_output=True, text=True, timeout=60, cwd=self._tmp.name, env=env)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(self.state(), whitelabel.BASIC)

    def test_other_subcommands_go_to_the_directory_tool(self):
        seen = []

        def fake_directory(argv):
            seen.append(list(argv))
            print("directory says hi")
            return 7
        with mock.patch.object(admin, "_directory_main", return_value=fake_directory):
            for args in (["show", "abc"], ["approve", "abc", "--editor", "Ana"], ["takedown", "site-x", "--yes"],
                         ["sources"], ["set-terms", "site-x", "AGREEMENT: ok"]):
                out = io.StringIO()
                self.assertEqual(admin.main(["--db", self.db, *args], out=out), 7, args)
                self.assertEqual(seen[-1], ["--db", self.db, *args], "the same arguments, --db included")
                self.assertEqual(out.getvalue(), "directory says hi\n")
            for args in (["list"], ["grant", self.v, "--months", "1"], ["revoke", self.v]):
                self.run_admin(*args)                  # the venue commands stay here
        self.assertEqual(len(seen), 5)
        self.assertEqual(admin.subcommand(["--db", "x.sqlite", "--json", "list"]), "list")
        # the venue commands, plus the platform-admin ones of kronvenue/admin_cli.py (tests/test_admin.py); none of them
        # may hide a directory subcommand
        own = {"list", "grant", "revoke", "new-venue-key"}             # new-venue-key: a lost venue key (tests/test_venue_key.py)
        self.assertTrue(own <= set(admin.COMMANDS))
        self.assertEqual(set(admin.COMMANDS) - own, set(admin_cli.COMMANDS))
        self.assertFalse(set(admin.COMMANDS) & {"show", "approve", "unpublish", "reject", "sources", "enable", "disable",
                                                "set-terms", "takedown"})
        # the real tool, end to end, on this database: an unknown article is "not found" (its exit code 1)
        if admin.DIRECTORY_TOOL.is_file():
            code, text = self.run_admin("show", "no-such-article")
            self.assertEqual(code, 1, text)
        self.assertEqual(self.state(), whitelabel.BASIC)


# =============================================================================== the logo

class Logo(WLCase):
    def setUp(self):
        super().setUp()
        self.key = self.venue()
        self.grant(self.key, 12)
        self.make_site(self.key)

    def files(self):
        return sorted(p for p in Path(self.media).rglob("*") if p.is_file()) if os.path.isdir(self.media) else []

    def test_a_png_is_cleaned_stored_and_served_with_the_image_headers(self):
        secret = chunk(b"tEXt", b"Comment\x00SECRET-GPS-45.65N") + chunk(b"tIME", b"\x07\xe6\x01\x01\x00\x00\x00")
        r = self.logo(self.key, png(600, 200, extra=secret))
        self.assertEqual(r.status, 201, r.text)
        logo = r.json()["logo"]
        self.assertEqual((logo["mime"], logo["width"], logo["height"], logo["shape"]), ("image/png", 600, 200, "wide"))
        self.assertRegex(logo["url"], r"^/media/logo/[0-9a-f]{32}$")
        m = self.req("GET", logo["url"])
        self.assertEqual(m.status, 200)
        self.assertEqual(m.headers["content-type"], "image/png")
        self.assertEqual(m.headers["x-content-type-options"], "nosniff")
        self.assertEqual(m.headers["content-security-policy"], ext_posters.MEDIA_CSP)
        self.assertEqual(m.headers["cache-control"], "public, " + ext_posters.IMMUTABLE)
        self.assertNotIn(b"SECRET", m.body)
        self.assertNotIn(b"tIME", m.body)
        self.assertEqual(ext_posters.parse_image(m.body, min_side=64, max_side=2000).data, m.body, "already clean")
        self.assertEqual(self.req("GET", logo["url"], headers={"If-None-Match": m.headers["etag"]}).status, 304)
        stored = self.app.ext_posters.file_path(logo["id"], "image/png")
        self.assertTrue(stored.is_file())
        self.assertTrue(str(stored.resolve()).startswith(str(Path(self.media).resolve())))
        self.assertEqual(self.site(self.key)["logo"]["id"], logo["id"])

    def test_jpeg_and_webp_are_accepted_and_jpeg_metadata_is_dropped(self):
        app = seg(0xFE, b"SECRET-COMMENT") + seg(0xE1, b"http://ns.adobe.com/xap/1.0/\x00SECRET-XMP")
        r = self.logo(self.key, jpeg(600, 300, app=app), "image/jpeg")
        self.assertEqual(r.status, 201, r.text)
        body = self.req("GET", r.json()["logo"]["url"]).body
        self.assertNotIn(b"SECRET", body)
        r = self.logo(self.key, webp(300, 300), "image/webp")
        self.assertEqual((r.status, r.json()["logo"]["shape"]), (201, "square"))

    def test_refusals_use_the_poster_parser_and_leave_nothing_behind(self):
        bad_crc = bytearray(png(200, 200))
        bad_crc[40] ^= 0xFF
        cases = [
            (b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>', "image/png", 400, "poster.v_type"),
            (b"GIF89a" + b"\x00" * 100, "image/png", 400, "poster.v_type"),
            (png(), "image/jpeg", 400, "poster.v_mismatch"),
            (png(60, 60), "image/png", 400, "poster.v_small"),
            (png(2100, 300), "image/png", 400, "poster.v_large"),
            (png(100, 300), "image/png", 400, "wl.v_logo_ratio"),
            (png(900, 100), "image/png", 400, "wl.v_logo_ratio"),
            (bytes(bad_crc), "image/png", 400, "poster.v_corrupt"),
            (png(200, 200, anim=True), "image/png", 400, "poster.v_animated"),
            (png(200, 200)[:-20], "image/png", 400, "poster.v_corrupt"),
            (b"", "image/png", 400, "poster.v_empty"),
        ]
        for data, ctype, status, key in cases:
            r = self.logo(self.key, data, ctype)
            self.assertEqual(r.status, status, (key, r.text))
            self.assertNotIn("Traceback", r.text)
        en = self.req("POST", "/api/venues/me/site/logo?lang=en", headers=self.h(self.key), raw=png(60, 60), ctype="image/png")
        self.assertEqual(en.json()["message"], i18n.EN["poster.v_small"].format(w=60, h=60, min=64))
        en = self.req("POST", "/api/venues/me/site/logo?lang=en", headers=self.h(self.key), raw=png(100, 300), ctype="image/png")
        self.assertEqual(en.json()["message"], i18n.EN["wl.v_logo_ratio"])
        r = self.logo(self.key, png(), "text/plain")
        self.assertEqual(r.status, 415)
        r = self.logo(self.key, b"\x89PNG\r\n\x1a\n" + b"\x00" * (1024 * 1024 + 1))
        self.assertEqual((r.status, r.json()["error"]), (413, "too_large"))
        self.assertIsNone(self.site(self.key)["logo"])
        self.assertEqual(self.files(), [])

    def test_replacing_and_removing(self):
        first = self.logo(self.key, png(600, 200)).json()["logo"]
        second = self.logo(self.key, png(300, 300)).json()["logo"]
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(self.req("GET", first["url"]).status, 404, "the old address is gone")
        self.assertEqual(len(self.files()), 1, "the old file is removed")
        self.revoke(self.key)                          # removing never needs the plan
        r = self.req("DELETE", "/api/venues/me/site/logo", headers=self.h(self.key))
        self.assertEqual((r.status, r.json()), (200, {"logo": None}))
        self.assertEqual(self.req("GET", second["url"]).status, 404)
        self.assertEqual(self.files(), [])
        self.assertEqual(self.req("DELETE", "/api/venues/me/site/logo", headers=self.h(self.key)).status, 200)

    def test_a_logo_needs_a_site_and_the_plan(self):
        other = self.venue()
        self.grant(other, 1)
        r = self.logo(other, png())
        self.assertEqual((r.status, r.json()["error"]), (404, "not_found"))
        self.assertEqual(self.req("GET", "/media/logo/" + "0" * 32).status, 404)
        self.assertEqual(self.req("GET", "/media/logo/nothex").status, 404)


# =============================================================================== colours, contrast, preview

class Colours(WLCase):
    def preview(self, key, body, lang=None):
        return self.req("POST", "/api/venues/me/site/theme-preview" + (f"?lang={lang}" if lang else ""),
                        headers=self.h(key) if key else None, body=body)

    def test_preview_needs_a_key_checks_the_colours_and_writes_nothing(self):
        key = self.venue()
        self.make_site(key)                            # Basic plan: trying colours is free
        self.assertEqual(self.preview(None, {"accent": "#ff0000", "background": "#000000"}).status, 401)
        for bad in ("red", "#abc", "#12345g", "#00f5ad ", None, 5, "#fff;}body{x", "url(x)", ["#000000"]):
            for field in ("accent", "background"):
                body = {"accent": "#00f5ad", "background": "#1e252b", field: bad}
                r = self.preview(key, body)
                self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"), body)
        self.assertEqual(self.preview(key, {"accent": "#00f5ad", "background": "#1e252b", "slug": "x"}).status, 400)
        r = self.preview(key, {"accent": "#FCA311", "background": "#14213D"})
        self.assertEqual(r.status, 200, r.text)
        d = r.json()
        self.assertEqual((d["accent"], d["background"]), ("#fca311", "#14213d"))
        self.assertEqual(set(d["vars"]), {"light", "dark"})
        for mode in ("light", "dark"):
            v = d["vars"][mode]
            for token in ("--bg", "--card", "--fg", "--accent", "--on-accent", "--accent-text", "--link", "--ink-bg", "--ink-fg",
                          "--stub-bg", "--accent-edge", "--wl-ink-link"):
                self.assertRegex(v[token], r"^#[0-9a-f]{6}$", (mode, token))
        self.assertEqual({c["id"] for c in d["checks"]},
                         {"header", "button", "link_light", "link_dark", "ink_link", "edge_light", "edge_dark"})
        self.assertTrue(all(c["ok"] for c in d["checks"]))
        s = self.site(key)
        self.assertEqual((s["accent"], s["background"]), ("#ffb23e", "#211a14"), "a preview saves nothing")

    def test_the_adjustment_is_explained_in_plain_words_in_both_languages(self):
        key = self.venue()
        out = {lang: self.preview(key, {"accent": "#ffff00", "background": "#ffffff"}, lang).json() for lang in ("ro", "en")}
        checks = {lang: {c["id"]: c for c in d["checks"]} for lang, d in out.items()}
        light = checks["en"]["link_light"]
        self.assertTrue(light["adjusted"])
        self.assertNotEqual(light["colour"], "#ffff00")
        self.assertIn("darker shade", light["note"])
        self.assertIn(light["colour"], light["note"])
        self.assertIn("Buttons keep your exact colour", light["note"])
        self.assertIn("nuanță mai închisă", checks["ro"]["link_light"]["note"])
        self.assertFalse(checks["en"]["link_dark"]["adjusted"], "yellow reads well on the dark page")
        self.assertIn("dark text", checks["en"]["button"]["note"])
        self.assertRegex(checks["ro"]["button"]["ratio_text"], r"^\d+(,\d)?:1 \(minim 4,5:1\)$")
        self.assertRegex(checks["en"]["button"]["ratio_text"], r"^\d+(\.\d)?:1 \(at least 4\.5:1\)$")
        for c in out["en"]["checks"]:
            self.assertGreaterEqual(c["ratio"], c["min"], c)
        kv = {c["id"]: c for c in self.preview(key, {"accent": "#00f5ad", "background": "#1e252b"}).json()["checks"]}
        self.assertFalse(kv["link_dark"]["adjusted"])
        self.assertFalse(kv["ink_link"]["adjusted"])

    def palettes_to_check(self):
        rnd = random.Random(20261125)
        fixed = [(bg, ac) for _, bg, ac in whitelabel.PALETTES]
        greys = ["#000000", "#ffffff", "#767676", "#777777", "#808080", "#f4efe8", "#16110c", "#211a13", "#ffff00",
                 "#00ff00", "#ff0000", "#0000ff"]
        pairs = fixed + [(a, b) for a in greys for b in greys]
        pairs += [("#%06x" % rnd.randrange(1 << 24), "#%06x" % rnd.randrange(1 << 24)) for _ in range(300)]
        return pairs

    def test_every_pair_of_the_buyer_page_palette_reaches_aa(self):
        r = ext_sites.contrast_ratio
        for bg, ac in self.palettes_to_check():
            p = ext_sites.app_palette(bg, ac)
            c = p["common"]
            for fill in ("--accent", "--accent-hover", "--accent-press"):
                self.assertGreaterEqual(r(c["--on-accent"], c[fill]), 4.5, (bg, ac, fill))
            self.assertEqual((c["--accent"], c["--ink-bg"]), (ac, bg), "the venue's exact colours are the fills")
            for text in ("--ink-fg", "--ink-muted", "--wl-ink-link", "--ink-bad"):
                for ground in ("--ink-bg", "--ink-wash"):
                    self.assertGreaterEqual(r(c[text], c[ground]), 4.5, (bg, ac, text, ground))
            self.assertGreaterEqual(r(c["--ink-line-strong"], c["--ink-bg"]), 3.0, (bg, ac))
            for mode, base in (("light", ext_sites.APP_LIGHT), ("dark", ext_sites.APP_DARK)):
                m = p[mode]
                for ground in (base["--bg"], base["--card"], base["--card-2"], m["--accent-wash"]):
                    self.assertGreaterEqual(r(m["--accent-text"], ground), 4.5, (bg, ac, mode, ground))
                for text in (base["--fg"], base["--muted"]):
                    self.assertGreaterEqual(r(text, m["--accent-wash"]), 4.5, (bg, ac, mode, "note text"))
                for ground in (base["--bg"], base["--card"]):
                    self.assertGreaterEqual(r(m["--accent-edge"], ground), 3.0, (bg, ac, mode, "button edge"))
            for value in (*c.values(), *p["light"].values(), *p["dark"].values()):
                self.assertRegex(value, r"^#[0-9a-f]{6}$")

    def test_the_reference_tokens_are_the_ones_in_app_css(self):
        css = (ROOT / "kronvenue" / "web" / "static" / "app.css").read_text(encoding="utf-8")
        light = css.split(":root {", 1)[1].split("}", 1)[0]
        dark = css.split(':root[data-theme="dark"] {', 1)[1].split("}", 1)[0]
        for block, ref in ((light, ext_sites.APP_LIGHT), (dark, ext_sites.APP_DARK)):
            found = dict(re.findall(r"(--[a-z0-9-]+):\s*(#[0-9a-f]{6})", block))
            for token, value in ref.items():
                self.assertEqual(found.get(token), value, token)

    def test_curated_palettes(self):
        ids = [p[0] for p in whitelabel.PALETTES]
        self.assertTrue(8 <= len(ids) <= 10)
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(whitelabel.PALETTES[0], ("kronvenue", "#211a14", "#ffb23e"))
        for pid, bg, ac in whitelabel.PALETTES:
            self.assertRegex(bg + ac, r"^#[0-9a-f]{6}#[0-9a-f]{6}$")
            self.assertIn(f"wl.pal_{pid}", i18n.RO)
            th = ext_sites.compute_theme(bg, ac)
            self.assertGreaterEqual(ext_sites.contrast_ratio(th["on_accent"], ac), 4.5)

    def test_brand_css_is_served_only_while_active_and_holds_only_checked_values(self):
        key = self.venue()
        self.branded(key, "brand-css", display_name=PAYLOADS[0])
        page = self.req("GET", f"/e/{self.event(key)['id']}").text
        href = re.search(r'href="(/v/brand-css/brand\.css\?v=([0-9a-f]{10}))"', page)
        self.assertIsNotNone(href)
        r = self.req("GET", href.group(1))
        self.assertEqual(r.status, 200)
        self.assertTrue(r.headers["content-type"].startswith("text/css"))
        self.assertEqual(r.headers["cache-control"], "public, max-age=31536000, immutable")
        self.assertEqual(ext_sites.theme_hash(r.text), href.group(2))
        for p in PAYLOADS:
            self.assertNotIn(p, r.text)
        self.assertNotRegex(r.text, r"@import|url\(|expression\(|javascript:")
        self.assertIn('@media (prefers-color-scheme: dark){:root:not([data-theme="light"]){', r.text)
        self.assertIn(':root[data-theme="dark"]{', r.text)
        self.assertIn("--accent:#fca311;", r.text)
        self.assertIn("--ink-bg:#14213d;", r.text)
        self.assertNotIn("immutable", self.req("GET", "/v/brand-css/brand.css").headers["cache-control"])
        self.revoke(key)
        self.assertEqual(self.req("GET", href.group(1)).status, 404)


# =============================================================================== the buyer journey

APPLE = ext_wallet.AppleCreds("c.pem", "k.pem", "w.pem", "pass.ro.kronvenue.test", "TEAM123456", "pw")
GOOGLE = ext_wallet.GoogleCreds("3388000000012345678", "issuer@example.iam.gserviceaccount.com", "k.pem")


class BuyerJourney(WLCase):
    def setUp(self):
        super().setUp()
        self.key = self.venue()
        self.logo_ = self.branded(self.key, "club-wl")
        self.ev = self.event(self.key, "Branded Night", price=3000)
        self.other = self.venue()
        self.other_ev = self.event(self.other, "Plain Night", price=3000)

    def assert_csp_safe(self, text):
        self.assertNotIn("<style", text)
        self.assertIsNone(re.search(r"\sstyle=", text))
        self.assertIsNone(re.search(r"\son[a-z]+=", text))
        for tag, attrs in tags(text).tags:
            if tag == "script":
                self.assertIn("src", attrs, "no inline script")

    def test_event_page_and_checkout_wear_the_brand_only_with_an_active_plan(self):
        text = self.req("GET", f"/e/{self.ev['id']}?lang=en").text
        self.assertIn('<link rel="stylesheet" href="/v/club-wl/brand.css?v=', text)
        self.assertIn('data-brand="venue"', text)
        self.assertIn("<title>Branded Night - Club WL</title>", text)
        header, footer = part(text, "header"), part(text, "footer")
        self.assertIn('class="brand wl-brand" href="/v/club-wl"', header)
        self.assertIn(f'src="{self.logo_["url"]}"', header)
        self.assertIn('alt="Club WL"', header, "a wide logo carries the name: the image is the link text")
        self.assertNotIn("KronVenue", header)
        self.assertIn("Club WL", footer)
        self.assertIn("Tickets by KronVenue", footer)
        self.assertNotIn(i18n.EN["footer.text"], text)
        self.assertIn('id="buy"', text, "checkout is on the branded page")
        self.assertIn('<meta name="theme-color" content="#14213d">', text)
        self.assert_csp_safe(text)
        # another venue's event (no plan) keeps the KronVenue look
        plain = self.req("GET", f"/e/{self.other_ev['id']}?lang=en").text
        self.assertNotIn("brand.css", plain)
        self.assertNotIn("Club WL", plain)
        self.assertIn(i18n.EN["footer.text"], plain)
        # a lapsed plan: the KronVenue look again
        self.clock.t += 40 * 86400
        lapsed = self.req("GET", f"/e/{self.ev['id']}?lang=en").text
        self.assertNotIn("brand.css", lapsed)
        self.assertNotIn(self.logo_["url"], lapsed)
        self.assertIn("<title>Branded Night - KronVenue</title>", lapsed)

    def test_hiding_the_mention_removes_kronvenue_from_header_footer_and_title(self):
        self.assertEqual(self.put(self.key, {"hide_kronvenue_branding": True}).status, 200)
        for lang in ("ro", "en"):
            text = self.req("GET", f"/e/{self.ev['id']}?lang={lang}").text
            for piece in (part(text, "header"), part(text, "footer"), part(text, "title")):
                self.assertNotIn("KronVenue", piece, lang)
        self.revoke(self.key)
        text = self.req("GET", f"/e/{self.ev['id']}?lang=en").text
        self.assertIn("KronVenue", part(text, "header"), "hiding needs the plan")

    def test_a_square_logo_sits_next_to_the_name_and_private_events_are_branded_too(self):
        self.logo(self.key, png(300, 300))
        priv = self.event(self.key, "Private Night", vis="private")
        text = self.req("GET", f"/e/{priv['id']}?invite={priv['invite_token']}&lang=en").text
        header = part(text, "header")
        self.assertIn('alt=""', header)
        self.assertIn("<span>Club WL</span>", header)
        self.assertIn("brand.css", text)

    def test_ticket_page_and_email_are_branded(self):
        oid = self.paid_order(self.ev)
        text = self.req("GET", f"/t/{oid}?lang=en").text
        self.assertIn("/v/club-wl/brand.css?v=", text)
        self.assertIn("wl-brand", part(text, "header"))
        self.assertIn('class="card ticket"', text)
        self.assertIn("Tickets by KronVenue", part(text, "footer"))
        self.assert_csp_safe(text)
        html = self.email_html(oid)
        self.assertIn(f'src="http://test.local{self.logo_["url"]}"', html)
        self.assertIn('alt="Club WL"', html)
        self.assertIn("background:#fca311", html, "the button wears the accent")
        self.assertIn("background:#14213d", html, "the header wears the venue colour")
        self.assertIn("Tickets by KronVenue", html)
        self.assertNotIn(">KronVenue</td>", html)
        # hidden mention, then a lapsed plan: the next email is plain KronVenue again
        self.put(self.key, {"hide_kronvenue_branding": True})
        self.assertNotIn("KronVenue", self.email_html(self.paid_order(self.ev)))
        self.clock.t += 40 * 86400
        plain = self.email_html(self.paid_order(self.ev))
        self.assertIn(">KronVenue</td>", plain)
        self.assertNotIn("Club WL", plain)
        self.assertNotIn("brand.css", self.req("GET", f"/t/{oid}").text)

    def test_wallet_pass_carries_the_logo_and_colours(self):
        brand = self.app.brand_for(self.ev["id"], "en")
        self.assertIsNotNone(brand)
        ticket = {"id": "11111111-1111-1111-1111-111111111111", "token": "KV1.TOKEN", "void": False, "used_at": None}
        event = {"id": self.ev["id"], "title": "Branded Night", "starts_at": self.ev["starts_at"]}
        args = dict(lang="en", order={"id": "o"}, ticket=ticket, number=1, count=1, event=event, venue={"name": "Club QA"})
        pj = ext_wallet.build_pass_json(APPLE, brand=brand, **args)
        self.assertEqual(pj["logoText"], "Club WL")
        self.assertEqual(pj["backgroundColor"], "rgb(20, 33, 61)")
        fg = brand["colours"]["fg"]
        self.assertEqual(pj["foregroundColor"], "rgb(%d, %d, %d)" % (int(fg[1:3], 16), int(fg[3:5], 16), int(fg[5:7], 16)))
        logo_png = ext_wallet.brand_logo_png(brand)
        self.assertEqual(logo_png, self.req("GET", self.logo_["url"]).body)
        with zipfile.ZipFile(io.BytesIO(ext_wallet.build_pkpass(pj, lambda m: b"sig", logo_png=logo_png))) as z:
            self.assertEqual(z.read("logo.png"), logo_png)
            self.assertEqual(z.read("logo@2x.png"), logo_png)
            manifest = json.loads(z.read("manifest.json"))
            self.assertEqual(manifest["logo.png"], hashlib.sha1(logo_png).hexdigest())
            self.assertEqual(z.read("icon.png"), ext_wallet.pass_images()["icon.png"])
        plain = ext_wallet.build_pass_json(APPLE, **args)
        self.assertEqual((plain["logoText"], plain["backgroundColor"]), ("KronVenue", ext_wallet.BRAND_BG))
        with zipfile.ZipFile(io.BytesIO(ext_wallet.build_pkpass(plain, lambda m: b"sig"))) as z:
            self.assertEqual(z.read("logo.png"), ext_wallet.pass_images()["logo.png"])
        g = ext_wallet.build_google_payload(GOOGLE, brand=brand, **{k: v for k, v in args.items() if k != "count"})
        self.assertEqual(g["eventTicketClasses"][0]["hexBackgroundColor"], "#14213d")
        self.assertNotIn("logo", g["eventTicketClasses"][0], "Google fetches logos over https only")
        https = dict(brand, logo=dict(brand["logo"], url="https://tickets.example.ro/media/logo/" + self.logo_["id"]))
        g = ext_wallet.build_google_payload(GOOGLE, brand=https, **{k: v for k, v in args.items() if k != "count"})
        self.assertEqual(g["eventTicketClasses"][0]["logo"]["sourceUri"]["uri"], https["logo"]["url"])
        # a JPEG logo cannot be a pass image: the KronVenue glyph stays
        self.logo(self.key, jpeg(600, 300), "image/jpeg")
        self.assertIsNone(ext_wallet.brand_logo_png(self.app.brand_for(self.ev["id"], "en")))
        self.clock.t += 40 * 86400
        self.assertIsNone(self.app.brand_for(self.ev["id"], "en"))

    def test_a_broken_brand_hook_never_takes_a_page_down(self):
        def boom(event_id, lang):
            raise RuntimeError("x")
        self.app.brand_hook = boom
        with self.assertLogs("kronvenue", level="ERROR"):
            r = self.req("GET", f"/e/{self.ev['id']}")
        self.assertEqual(r.status, 200)
        self.assertNotIn("brand.css", r.text)


# =============================================================================== ownership

class Ownership(WLCase):
    def test_plan_logo_and_brand_belong_to_their_own_venue(self):
        a, b = self.venue(), self.venue()
        logo = self.branded(a, "club-a")
        self.make_site(b, "club-b", display_name="Club B")
        ev_b = self.event(b, "B Night")
        hb = self.h(b)
        p = self.req("GET", f"/api/venues/me/site/plan?venue_id={self.vid(a)}", headers=hb).json()
        self.assertEqual((p["venue_id"], p["active"]), (self.vid(b), False))
        self.assertEqual(self.put(b, {"accent": "#ff0000"}).status, 403, "A's plan does not help B")
        self.assertEqual(self.req("DELETE", "/api/venues/me/site/logo", headers=hb).status, 200)
        self.assertEqual(self.site(a)["logo"]["id"], logo["id"], "B's delete never touches A's logo")
        self.assertEqual(self.req("GET", logo["url"]).status, 200)
        self.assertNotIn(logo["id"], self.req("GET", "/api/venues/me/site", headers=hb).text)
        b_page = self.req("GET", f"/e/{ev_b['id']}").text
        self.assertNotIn("brand.css", b_page)
        self.assertNotIn(logo["id"], b_page)
        self.assertEqual(self.logo(b, png()).status, 403)
        # B gets its own plan: its events wear B's brand, never A's
        self.grant(b, 1)
        b_page = self.req("GET", f"/e/{ev_b['id']}").text
        self.assertIn("/v/club-b/brand.css", b_page)
        self.assertNotIn("club-a", b_page)

    def test_every_new_endpoint_needs_a_valid_key(self):
        for method, path, kw in (("GET", "/api/venues/me/site/plan", {}),
                                 ("POST", "/api/venues/me/site/theme-preview", {"body": {"accent": "#000000", "background": "#ffffff"}}),
                                 ("POST", "/api/venues/me/site/logo", {"raw": png(), "ctype": "image/png"}),
                                 ("DELETE", "/api/venues/me/site/logo", {})):
            for headers in (None, {"X-Venue-Key": "kv_nonsense"}):
                r = self.req(method, path, headers=headers, **kw)
                self.assertEqual((r.status, r.json()["error"]), (401, "unauthorized"), (method, path))


# =============================================================================== injection

class Injection(WLCase):
    def test_names_are_escaped_on_every_branded_surface(self):
        key = self.venue()
        self.grant(key, 1)
        self.make_site(key, "club-x", accent="#fca311")
        self.logo(key, png(300, 300))                  # square: the name is printed next to the logo
        ev = self.event(key, "Night")
        forbidden = ("<script>alert", "<img src=x", "<svg/onload", "</script><script>", '" onmouseover="')
        for payload in PAYLOADS:
            self.assertEqual(self.put(key, {"display_name": payload}).status, 200)
            for lang in ("ro", "en"):
                text = self.req("GET", f"/e/{ev['id']}?lang={lang}").text
                for bad in forbidden:
                    self.assertNotIn(bad, text)
                for tag, name, _value in tags(text).attrs:
                    self.assertFalse(name.startswith("on"), (tag, name))
            brand = self.app.brand_for(ev["id"], "en")
            for markup in (brand["header"], brand["footer"]):
                if re.search(r"[<>\"']", payload):
                    self.assertNotIn(payload, markup, "markup characters arrive escaped")
                self.assertNotIn("<script", markup)
            html = self.email_html(self.paid_order(ev))
            for bad in forbidden:
                self.assertNotIn(bad, html)
            self.assertNotIn(payload, self.req("GET", "/v/club-x/brand.css").text)


# =============================================================================== texts

class Texts(WLCase):
    SAME = {"wl.plan_basic", "wl.plan_brand", "wl.pal_kronvenue", "wl.pal_jazz", "wl.pal_pub", "wl.pal_comedy",
            "wl.pal_cinema", "wl.pv_price", "wl.logo_h", "wl.logo_dims", "wl.plan_h", "wl.contact_legend"}

    def test_romanian_and_english_tables_match(self):
        ro, en = whitelabel_text.RO, whitelabel_text.EN
        self.assertEqual(set(ro), set(en))
        ph = re.compile(r"\{(\w+)\}")
        for key in ro:
            self.assertTrue(key.startswith("wl."), key)
            self.assertTrue(ro[key].strip() and en[key].strip(), key)
            self.assertEqual(sorted(ph.findall(ro[key])), sorted(ph.findall(en[key])), key)
            self.assertEqual((i18n.RO[key], i18n.EN[key]), (ro[key], en[key]))
            if key not in self.SAME:
                self.assertNotEqual(ro[key], en[key], f"{key} is not translated")
        self.assertEqual(i18n.missing_keys(), {"ro_only": [], "en_only": []})

    def test_every_key_the_code_uses_exists(self):
        used = set()
        for rel in ("kronvenue/ext_sites.py", "kronvenue/pages.py", "kronvenue/whitelabel.py", "kronvenue/web/static/wl-site.js"):
            src = (ROOT / rel).read_text(encoding="utf-8")
            used |= set(re.findall(r"""["'](wl\.[a-z0-9_]+)["']""", src))
        used |= {f"wl.pal_{p[0]}" for p in whitelabel.PALETTES}
        used |= {f"wl.c_{c}" for c in ("header", "button", "link_light", "link_dark", "ink_link", "edge_light", "edge_dark")}
        used |= {f"wl.{x}" for x in ("preview_light", "preview_dark", "logo_prev_light", "logo_prev_dark", "logo_prev_brand",
                                      "f_background", "f_accent", "f_pick_background", "f_pick_accent", "identity_h",
                                      "look_h", "logo_h", "domain_h", "plan_h", "basic_1", "basic_2", "basic_3",
                                      "brand_1", "brand_2", "brand_3", "brand_4", "brand_5")}
        self.assertGreater(len(used), 60)
        for key in used:
            self.assertIn(key, i18n.RO, key)
            self.assertIn(key, i18n.EN, key)

    def test_the_settings_page_in_both_languages(self):
        for lang in ("ro", "en"):
            r = self.req("GET", f"/site?lang={lang}")
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers["cache-control"], "no-store")
            self.assertIn("noindex", r.headers["x-robots-tag"])
            text = r.text
            self.assertIn(f'<html lang="{lang}">', text)
            self.assertIn(i18n.tr(lang, "wl.title"), text)
            for sid in ("wl-identity", "wl-look", "wl-logo", "wl-domain", "wl-plan", "f-login", "wl-checks", "wl-logo-file"):
                self.assertIn(f'id="{sid}"', text)
            self.assertEqual(text.count('name="wl-palette"'), len(whitelabel.PALETTES) + 1)
            self.assertEqual(text.count('type="color"'), 2)
            self.assertEqual(text.count('class="wl-pane"'), 2)
            self.assertIn(i18n.tr(lang, "wl.price_month", price="100 RON"), text)
            self.assertIn(i18n.tr(lang, "wl.vat_note"), text)
            self.assertIn(i18n.tr(lang, "wl.locked"), text)
            self.assertIn(i18n.tr(lang, "wl.one_time"), text)
            self.assertIn('<script src="/static/wl-site.js" defer></script>', text)
            self.assertIn('<link rel="stylesheet" href="/static/wl-site.css">', text)
            visible = re.sub(r"<script\b[^>]*>.*?</script>", "", text, flags=re.S)
            self.assertIsNone(re.search(r"\bwl\.[a-z_]+\b", re.sub(r"<[^>]+>", " ", visible)), "no raw keys")
            self.assertIsNone(re.search(r"\{[a-z_]+\}", visible))
            self.assertNotIn("<style", text)
            self.assertIsNone(re.search(r"\sstyle=", text))
            for tag, attrs in tags(text).tags:
                if tag == "script":
                    self.assertIn("src", attrs)
                if tag in ("input", "textarea") and attrs.get("type") not in ("radio", "hidden", "color", "checkbox"):
                    fid = attrs.get("id")
                    self.assertIn(f'for="{fid}"', text, f"{fid} has a label")
        self.assertIn('href="/site"', self.req("GET", "/dashboard?lang=en").text)
        self.assertIn(i18n.EN["wl.dash_link"], self.req("GET", "/dashboard?lang=en").text)
        for name in ("wl-site.js", "wl-site.css"):
            self.assertEqual(self.req("GET", f"/static/{name}").status, 200)
        js = (ROOT / "kronvenue" / "web" / "static" / "wl-site.js").read_text(encoding="utf-8")
        self.assertNotIn("innerHTML", js)
        self.assertNotIn("setAttribute('style'", js)
        css = (ROOT / "kronvenue" / "web" / "static" / "wl-site.css").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,6}\b", css), "tokens only in the settings stylesheet")
        brand_css = (ROOT / "kronvenue" / "web" / "sites" / "brand.css").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,6}\b", brand_css), "tokens only in the static brand stylesheet")


# =============================================================================== nobody can buy a plan over HTTP

class NoRouteChangesThePlan(WLCase):
    CANDIDATES = ("abc-123", "0" * 32, "1", "x")

    def sample_path(self, pattern):
        def fill(m):
            inner = m.group(1)
            return next((c for c in self.CANDIDATES if re.fullmatch(inner, c)), "abc-123")
        s = re.sub(r"\(((?:[^()\\]|\\.)*)\)", fill, pattern)
        s = re.sub(r"(?<!\\)\?", "", s)
        return re.sub(r"\\(.)", r"\1", s)

    def test_every_route_with_plan_shaped_input_leaves_the_plan_alone(self):
        key = self.venue()
        self.make_site(key)
        vid = self.vid(key)
        evil = {"site_plan": "brand", "brand_until": "2099-12-31", "plan": "brand", "active": True, "months": 36,
                "venue_id": vid, "brand": True}
        query = "?site_plan=brand&brand_until=2099-12-31&plan=brand&months=36"
        tried = 0
        for method, rx, _handler in list(self.app.routes):
            path = self.sample_path(rx.pattern)
            if not rx.fullmatch(path):
                continue
            tried += 1
            kw = {"body": evil} if method in ("POST", "PUT", "PATCH") else {}
            self.req(method, path + query, headers={"X-Venue-Key": key}, **kw)
        self.assertGreater(tried, 60, "the routes were really exercised")
        state = whitelabel.current(self.engine.db_path, vid, on=self.today())[1]
        self.assertEqual(state, whitelabel.BASIC)
        with sqlite3.connect(self.engine.db_path) as c:
            has = c.execute("SELECT 1 FROM sqlite_master WHERE name = 'venue_plans'").fetchone()
            brand_rows = c.execute("SELECT COUNT(*) FROM venue_plans WHERE site_plan = 'brand'").fetchone()[0] if has else 0
        self.assertEqual(brand_rows, 0)

    def test_the_plan_endpoint_is_read_only_and_the_site_form_rejects_plan_fields(self):
        key = self.venue()
        self.make_site(key)
        for method in ("POST", "PUT", "DELETE"):
            r = self.req(method, "/api/venues/me/site/plan", headers=self.h(key), body={"plan": "brand"})
            self.assertEqual(r.status, 405, method)
        for body in ({"site_plan": "brand"}, {"brand_until": "2099-12-31"}, {"plan": {"plan": "brand"}}):
            self.assertEqual(self.put(key, body).status, 400, body)
        self.assertFalse(self.plan(key)["active"])

    # The owner's platform admin API (kronvenue/ext_admin.py) is the one HTTP caller of grant/revoke: a superuser token with
    # the plans:write scope, never a venue key (tests/test_admin.py proves every admin route refuses venue keys and
    # anonymous calls). The SQL that writes venue_plans still lives only in whitelabel.py.
    PLAN_CALLERS = {"whitelabel.py", "ext_admin.py"}

    def test_only_the_operator_module_writes_plans(self):
        writers = []
        for path in (ROOT / "kronvenue").rglob("*.py"):
            src = path.read_text(encoding="utf-8")
            if re.search(r"(INSERT INTO|UPDATE|DELETE FROM)\s+venue_plans", src):
                writers.append(path.name)
            if path.name not in self.PLAN_CALLERS:
                self.assertIsNone(re.search(r"whitelabel\.(grant|revoke)\b|from \.whitelabel import", src), path.name)
        self.assertEqual(writers, ["whitelabel.py"])


if __name__ == "__main__":
    unittest.main()
