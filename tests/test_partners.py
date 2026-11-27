"""Travel partners (kronvenue/partners/, docs/PARTNERS.md). Fully offline: every adapter talks to a fake transport
that answers with fixtures modelled on the providers' documented sample responses (tests/fixtures/partners/)."""
import contextlib
import gzip
import importlib.util
import io
import json
import logging
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kronvenue import admin_auth, api, i18n  # noqa: E402
from kronvenue.directory import articles  # noqa: E402
from kronvenue.directory.crawler import RunLock  # noqa: E402
from kronvenue.engine import Engine  # noqa: E402
from kronvenue.partners import registry, sync, text  # noqa: E402
from kronvenue.partners.base import Product, guess_category, to_minor  # noqa: E402
from kronvenue.partners.http import HttpClient, PartnerError, UrllibTransport, parse_retry_after  # noqa: E402
from kronvenue.partners.links import Civitatis, GetYourGuide  # noqa: E402
from kronvenue.partners.store import PartnerStore  # noqa: E402
from kronvenue.partners.ticketmaster import Ticketmaster, geohash  # noqa: E402
from kronvenue.partners.tiqets import Tiqets  # noqa: E402
from kronvenue.partners.viator import Viator  # noqa: E402
from kronvenue.partners.web import article_items  # noqa: E402

from qa_support import call  # noqa: E402

FIX = ROOT / "tests" / "fixtures" / "partners"
MASTER = b"partners-test-master-secret"
BASE = "http://test.local"
NOW = datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc).timestamp()   # a Wednesday
KEYS = {"VIATOR_API_KEY": "vkey-test-0000", "VIATOR_DESTINATION_ID": "23067", "TIQETS_API_TOKEN": "tkey-test-0000",
        "TICKETMASTER_API_KEY": "tmkey-test-0000", "GETYOURGUIDE_PARTNER_ID": "GYGTEST1", "CIVITATIS_AID": "777"}
DISCLOSE_RO = "Link de afiliere: putem primi un comision, fără cost suplimentar pentru tine."
DISCLOSE_EN = "Affiliate link: we may earn a commission at no extra cost to you."


def setUpModule():
    # the retry warnings are expected here; assertLogs still sees them
    logging.getLogger("kronvenue.partners").addHandler(logging.NullHandler())


def fixture(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def jresp(data, status=200, headers=None):
    body = data if isinstance(data, bytes) else json.dumps(data).encode()
    return status, {"Content-Type": "application/json", **(headers or {})}, body


class FakeTime:
    def __init__(self, t=1000.0):
        self.t, self.slept = t, []

    def clock(self):
        return self.t

    def sleep(self, s):
        self.slept.append(round(s, 3))
        self.t += s


class FakeNet:
    """The transport of HttpClient. `routes`: URL path -> a list of answers, used in order (the last one repeats)."""

    def __init__(self, routes):
        self.routes = {k: list(v) for k, v in routes.items()}
        self.calls = []

    def __call__(self, method, url, headers, body, timeout, max_bytes):
        self.calls.append({"method": method, "url": url, "headers": dict(headers),
                           "body": json.loads(body) if body else None, "max_bytes": max_bytes})
        queue = self.routes[urlsplit(url).path]
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


def partner_net():
    return FakeNet({"/partner/products/search": [jresp(fixture("viator-products-search.json"))],
                    "/partner/products/123456P1": [jresp(fixture("viator-product.json"))],
                    "/v2/products": [jresp(fixture("tiqets-products.json"))],
                    "/discovery/v2/events.json": [jresp(fixture("ticketmaster-events.json"))]})


def client(net, ft, **kw):
    return HttpClient("test", transport=net, clock=ft.clock, wall=lambda: ft.t, sleep=ft.sleep, **kw)


# --------------------------------------------------------------------------- the HTTP client

class HttpClientTests(unittest.TestCase):
    URL = "https://api.example.test/v1/things"

    def test_retry_after_seconds_is_honoured(self):
        ft = FakeTime()
        net = FakeNet({"/v1/things": [jresp({"code": "TOO_MANY_REQUESTS"}, 429, {"Retry-After": "7"}), jresp({"ok": 1})]})
        self.assertEqual(client(net, ft).request("GET", self.URL), {"ok": 1})
        self.assertEqual(ft.slept, [7.0])
        self.assertEqual(len(net.calls), 2)

    def test_retry_after_http_date(self):
        ft = FakeTime(t=1_800_000_000.0)
        when = format_datetime(datetime.fromtimestamp(ft.t + 30, tz=timezone.utc), usegmt=True)
        self.assertAlmostEqual(parse_retry_after(when, ft.t), 30.0, delta=1)
        net = FakeNet({"/v1/things": [jresp({}, 503, {"Retry-After": when}), jresp({"ok": 1})]})
        client(net, ft).request("GET", self.URL)
        self.assertAlmostEqual(ft.slept[0], 30.0, delta=1)

    def test_backoff_on_5xx_without_header_and_no_retry_on_4xx(self):
        ft = FakeTime()
        net = FakeNet({"/v1/things": [jresp({}, 503), jresp({}, 502), jresp({"ok": 1})]})
        client(net, ft).request("GET", self.URL)
        self.assertEqual(ft.slept, [2.0, 4.0])
        bad = FakeNet({"/v1/things": [jresp({"code": "BAD_REQUEST"}, 400)]})
        with self.assertRaises(PartnerError) as cm:
            client(bad, FakeTime()).request("GET", self.URL)
        self.assertEqual((cm.exception.code, len(bad.calls)), ("http_400", 1))

    def test_retries_are_bounded_and_long_waits_are_not_slept(self):
        ft = FakeTime()
        net = FakeNet({"/v1/things": [jresp({}, 429, {"Retry-After": "1"})]})
        with self.assertRaises(PartnerError) as cm:
            client(net, ft).request("GET", self.URL)
        self.assertEqual((cm.exception.code, len(net.calls)), ("rate_limited", 4))   # 1 + 3 retries
        ft2 = FakeTime()
        long_wait = FakeNet({"/v1/things": [jresp({}, 429, {"Retry-After": "3600"})]})
        with self.assertRaises(PartnerError) as cm:
            client(long_wait, ft2).request("GET", self.URL)
        self.assertEqual((cm.exception.code, ft2.slept, len(long_wait.calls)), ("rate_limited", [], 1))

    def test_network_errors_are_retried(self):
        ft = FakeTime()
        net = FakeNet({"/v1/things": [PartnerError("network", "/v1/things"), jresp({"ok": 1})]})
        self.assertEqual(client(net, ft).request("GET", self.URL), {"ok": 1})

    def test_per_provider_rate(self):
        ft = FakeTime()
        net = FakeNet({"/v1/things": [jresp({"ok": 1})]})
        c = client(net, ft, per_second=2.0)
        c.request("GET", self.URL)
        c.request("GET", self.URL)
        c.request("GET", self.URL)
        self.assertEqual(ft.slept, [0.5, 0.5])

    def test_viator_ratelimit_remaining_zero_pauses_until_reset(self):
        ft = FakeTime()
        net = FakeNet({"/partner/products/search": [
            jresp(fixture("viator-products-search.json"), 200, {"RateLimit-Limit": "150", "RateLimit-Remaining": "0",
                                                                "RateLimit-Reset": "6"})]})
        v = Viator(KEYS, transport=net, clock=ft.clock, wall=lambda: ft.t, sleep=ft.sleep)
        v.search()
        v.search()
        self.assertEqual(ft.slept, [6.0])

    def test_ticketmaster_rate_limit_reset_epoch_ms(self):
        ft = FakeTime(t=1_800_000_000.0)
        reset_ms = str(int((ft.t + 12) * 1000))
        net = FakeNet({"/discovery/v2/events.json": [
            jresp({"fault": {"faultstring": "Quota limit exceeded.",
                             "detail": {"errorcode": "policies.ratelimit.QuotaViolation"}}}, 429,
                  {"Rate-Limit-Reset": reset_ms}),
            jresp(fixture("ticketmaster-events.json"))]})
        tm = Ticketmaster(KEYS, transport=net, clock=ft.clock, wall=lambda: ft.t, sleep=ft.sleep)
        self.assertEqual(len(tm.search()), 1)
        self.assertAlmostEqual(ft.slept[0], 12.0, delta=0.01)

    def test_size_cap_plain_gzip_and_stream(self):
        big = jresp({"x": "a" * 5000})
        with self.assertRaises(PartnerError) as cm:
            client(FakeNet({"/v1/things": [big]}), FakeTime(), max_bytes=1000).request("GET", self.URL)
        self.assertEqual(cm.exception.code, "too_large")
        bomb = gzip.compress(json.dumps({"x": "0" * 200_000}).encode())
        self.assertLess(len(bomb), 1000)
        zipped = (200, {"Content-Type": "application/json", "Content-Encoding": "gzip"}, bomb)
        with self.assertRaises(PartnerError) as cm:
            client(FakeNet({"/v1/things": [zipped]}), FakeTime(), max_bytes=1000).request("GET", self.URL)
        self.assertEqual(cm.exception.code, "too_large")
        ok = (200, {"Content-Type": "application/json", "Content-Encoding": "gzip"}, gzip.compress(b'{"a": 1}'))
        self.assertEqual(client(FakeNet({"/v1/things": [ok]}), FakeTime()).request("GET", self.URL), {"a": 1})

        class Stream:            # the real transport stops reading as soon as the cap is passed
            status, headers = 200, {"Content-Type": "application/json"}
            reads = 0

            def read(self, n):
                Stream.reads += 1
                return b"x" * n

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        t = UrllibTransport()
        t.opener.open = lambda req, timeout: Stream()
        with self.assertRaises(PartnerError) as cm:
            t("GET", self.URL, {}, None, 5, 200_000)
        self.assertEqual(cm.exception.code, "too_large")
        self.assertLessEqual(Stream.reads, 5)

    def test_json_is_checked(self):
        for answer in ((200, {"Content-Type": "text/html"}, b"<html>challenge</html>"),
                       (200, {"Content-Type": "application/json"}, b"{not json"),
                       (200, {"Content-Type": "application/json"}, b"42")):
            with self.assertRaises(PartnerError) as cm:
                client(FakeNet({"/v1/things": [answer]}), FakeTime()).request("GET", self.URL)
            self.assertEqual(cm.exception.code, "bad_json")
        with self.assertRaises(PartnerError) as cm:
            client(FakeNet({"/v1/things": [jresp({})]}), FakeTime()).request("GET", "http://api.example.test/v1/things")
        self.assertEqual(cm.exception.code, "bad_url")       # https only
        net = FakeNet({"/v2/products": [jresp({"success": False, "message": "nope"})]})
        with self.assertRaises(PartnerError) as cm:
            Tiqets(KEYS, transport=net, sleep=FakeTime().sleep).search()
        self.assertEqual(cm.exception.code, "bad_response")

    def test_keys_never_reach_logs_or_errors(self):
        ft = FakeTime()
        net = FakeNet({"/discovery/v2/events.json": [jresp({}, 500)]})
        tm = Ticketmaster(KEYS, transport=net, clock=ft.clock, wall=lambda: ft.t, sleep=ft.sleep)
        with self.assertLogs("kronvenue.partners", level="WARNING") as logs:
            with self.assertRaises(PartnerError) as cm:
                tm.search()
        self.assertIn("apikey=tmkey-test-0000", net.calls[0]["url"])          # the key is a query parameter...
        joined = "\n".join(logs.output) + str(cm.exception) + cm.exception.path
        for secret in KEYS.values():
            if "key" in secret:
                self.assertNotIn(secret, joined)                              # ...but never logged or raised
        self.assertNotIn("?", joined)


# --------------------------------------------------------------------------- adapters

class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.ft = FakeTime()
        self.net = partner_net()

    def make(self, cls, env=KEYS):
        return cls(env, transport=self.net, clock=self.ft.clock, wall=lambda: self.ft.t, sleep=self.ft.sleep)

    def test_viator_request_shape(self):
        v = self.make(Viator, {**KEYS, "VIATOR_CAMPAIGN": "brasov-guide"})
        v.search()
        c = self.net.calls[0]
        self.assertEqual(c["method"], "POST")
        u = urlsplit(c["url"])
        self.assertEqual((u.scheme, u.netloc, u.path), ("https", "api.viator.com", "/partner/products/search"))
        self.assertEqual(parse_qs(u.query), {"campaign-value": ["brasov-guide"]})
        h = c["headers"]
        self.assertEqual(h["exp-api-key"], "vkey-test-0000")
        self.assertEqual(h["Accept"], "application/json;version=2.0")
        self.assertEqual(h["Accept-Language"], "en")
        self.assertEqual(h["Content-Type"], "application/json")
        self.assertEqual(c["body"], {"filtering": {"destination": "23067"},
                                     "sorting": {"sort": "TRAVELER_RATING", "order": "DESCENDING"},
                                     "pagination": {"start": 1, "count": 50}, "currency": "EUR"})
        self.assertEqual(urlsplit(self.make(Viator, {**KEYS, "VIATOR_SANDBOX": "1"}).base).netloc,
                         "api.sandbox.viator.com")

    def test_viator_normalised_products(self):
        products = {p.external_id: p for p in self.make(Viator).search()}
        self.assertEqual(set(products), {"123456P1", "123456P2", "123456P3"})   # no pid / wrong host / no code: refused
        day = products["123456P1"]
        self.assertEqual((day.category, day.price_from, day.currency, day.duration_min, day.duration_max),
                         ("daytrip", 6990, "EUR", 600, None))
        self.assertEqual(day.facts, {"free_cancellation": True, "instant_confirmation": True})
        raw = fixture("viator-products-search.json")["products"][0]["productUrl"]
        self.assertEqual(day.affiliate_url, raw)            # productUrl unchanged, as Viator requires
        self.assertEqual(day.product_url, raw)
        self.assertIsNone(day.image_url)                    # no confirmed right to hotlink
        self.assertIsNone(day.rating)                       # no ratings shown
        walk = products["123456P2"]
        self.assertEqual((walk.category, walk.duration_min, walk.duration_max, walk.facts), ("tour", 120, 180, {}))
        self.assertEqual(products["123456P3"].price_from, 2000)            # 19.995 rounded half up
        self.assertNotIn("<", products["123456P3"].title)                  # tags stripped at the door
        self.assertEqual([p.external_id for p in self.make(Viator).search(category="daytrip")], ["123456P1"])

    def test_viator_detail_and_config(self):
        v = self.make(Viator)
        d = v.detail("123456P1")
        self.assertEqual((d.external_id, d.duration_min, d.price_from), ("123456P1", 600, None))
        self.assertEqual(self.net.calls[-1]["method"], "GET")
        net = FakeNet({"/partner/products/GONE1": [jresp({"code": "NOT_FOUND"}, 404)],
                       "/partner/products/OLD1": [jresp({"status": "INACTIVE", "productCode": "OLD1"})]})
        v2 = Viator(KEYS, transport=net, sleep=self.ft.sleep)
        self.assertIsNone(v2.detail("GONE1"))
        self.assertIsNone(v2.detail("OLD1"))
        self.assertIsNone(v2.detail("../etc"))
        with self.assertRaises(PartnerError) as cm:
            Viator({"VIATOR_API_KEY": "k"}, transport=net).search()      # no destination id, no lat/lon search
        self.assertEqual(cm.exception.code, "config")

    def test_tiqets_request_shape_and_products(self):
        t = self.make(Tiqets, {**KEYS, "TIQETS_CAMPAIGN": "brasov-guide"})
        products = {p.external_id: p for p in t.search(lat=45.6427, lon=25.5887)}
        c = self.net.calls[0]
        u = urlsplit(c["url"])
        self.assertEqual((c["method"], u.netloc, u.path), ("GET", "api.tiqets.com", "/v2/products"))
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        self.assertEqual(q, {"lat": "45.6427", "lng": "25.5887", "max_distance": "50", "page": "1",
                             "page_size": "100", "lang": "en", "currency": "EUR"})
        self.assertEqual(c["headers"]["Authorization"], "Token tkey-test-0000")
        self.assertEqual(c["headers"]["Accept"], "application/json")
        self.assertTrue(c["headers"]["User-Agent"].startswith("KronVenue/"))
        self.assertEqual(set(products), {"1006001", "1006002"})    # unavailable and untracked ones are not kept
        bran = products["1006001"]
        self.assertEqual((bran.category, bran.price_from, bran.currency, bran.duration_min, bran.location),
                         ("attraction", 1550, "EUR", 90, "Bran Castle, Bran"))
        q = parse_qs(urlsplit(bran.affiliate_url).query)
        self.assertEqual((q["partner"], q["tq_campaign"]), (["testpartner"], ["brasov-guide"]))
        self.assertEqual(products["1006002"].category, "museum")
        self.assertEqual(products["1006002"].price_from, 800)
        self.assertIsNone(bran.image_url)
        self.make(Tiqets, {**KEYS, "TIQETS_CITY_ID": "200002"}).search()
        self.assertIn("city_id=200002", self.net.calls[-1]["url"])
        self.assertNotIn("lat=", self.net.calls[-1]["url"])

    def test_tiqets_detail_both_shapes_and_404(self):
        one = fixture("tiqets-products.json")["products"][0]
        net = FakeNet({"/v2/products/1006001": [jresp({"success": True, "product": one}), jresp(one)],
                       "/v2/products/9": [jresp({"success": False, "message": "Not found"}, 404)]})
        t = Tiqets(KEYS, transport=net, sleep=self.ft.sleep)
        self.assertEqual(t.detail("1006001").external_id, "1006001")
        self.assertEqual(t.detail("1006001").external_id, "1006001")
        self.assertIsNone(t.detail("9"))

    def test_ticketmaster_request_shape_and_events(self):
        events = self.make(Ticketmaster).search(lat=45.6427, lon=25.5887)
        u = urlsplit(self.net.calls[0]["url"])
        self.assertEqual((u.netloc, u.path), ("app.ticketmaster.com", "/discovery/v2/events.json"))
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        self.assertEqual(q, {"apikey": "tmkey-test-0000", "countryCode": "RO", "size": "50", "page": "0",
                             "sort": "date,asc", "locale": "*", "geoPoint": geohash(45.6427, 25.5887),
                             "radius": "50", "unit": "km"})
        self.assertEqual(len(events), 1)                       # cancelled and time-less events are not kept
        e = events[0]
        self.assertEqual((e.external_id, e.category, e.starts_at, e.price_from, e.currency, e.location),
                         ("Z698xZu0ZaGQ1", "event", "2026-12-10T17:00:00Z", 2550, "EUR", "Sala Patria, Brasov"))
        self.assertEqual(e.affiliate_url, "https://www.ticketmaster.com/event/0E0050681F51BA4C")
        self.assertEqual(e.facts, {"segment": "Music"})
        empty = FakeNet({"/discovery/v2/events.json": [jresp({"page": {"size": 20, "totalElements": 0,
                                                                         "totalPages": 0, "number": 0}})]})
        self.assertEqual(Ticketmaster(KEYS, transport=empty).search(), [])       # no _embedded when nothing matches
        self.assertEqual(self.make(Ticketmaster).search(category="tour"), [])

    def test_geohash_and_helpers(self):
        self.assertEqual(geohash(57.64911, 10.40744, 11), "u4pruydqqvj")       # the reference example
        self.assertEqual(guess_category("Bran Castle Entry Ticket", "attraction"), "attraction")
        self.assertEqual(guess_category("Private tour to Bran Castle", "tour"), "daytrip")
        self.assertEqual(guess_category("Day Trip from Brasov with castle tickets", "tour"), "daytrip")
        self.assertEqual(guess_category("Muzeul de Artă", "attraction"), "museum")
        self.assertEqual(guess_category("Brașov food walk", "tour"), "tour")
        self.assertEqual((to_minor(10), to_minor("12.345"), to_minor(-1), to_minor(True), to_minor("x")),
                         (1000, 1235, None, None, None))

    def test_link_builders_add_only_the_documented_parameter(self):
        gyg = GetYourGuide({"GETYOURGUIDE_PARTNER_ID": "GYGTEST1"})
        p = gyg.build("https://www.getyourguide.com/brasov-l1150/bran-castle-day-trip-t123456/?ranking_uuid=x"
                      "&partner_id=SOMEONE_ELSE#reviews", "Bran day trip", "daytrip")
        self.assertEqual(p.product_url, "https://www.getyourguide.com/brasov-l1150/bran-castle-day-trip-t123456/")
        self.assertEqual(p.affiliate_url, p.product_url + "?partner_id=GYGTEST1")
        self.assertEqual(p.external_id, "t123456")
        civ = Civitatis({"CIVITATIS_AID": "777"})
        c = civ.build("http://www.civitatis.com/ro/brasov/excursie-castelul-bran/?aid=1&cmp=x", "Bran", "daytrip")
        self.assertEqual(c.affiliate_url, "https://www.civitatis.com/ro/brasov/excursie-castelul-bran/?aid=777")
        for bad in ("https://www.getyourguide.com.evil.example/x-t1/", "https://evil.example/?u=getyourguide.com",
                    "javascript:alert(1)", "https://www.getyourguide.com/", "https://user:pw@www.getyourguide.com/a/",
                    "https://www.getyourguide.com:8443/a-t12/"):
            self.assertIsNone(gyg.build(bad, "x", "tour"), bad)
        self.assertIsNone(civ.build("https://www.getyourguide.com/a-t12/", "x", "tour"))
        self.assertIsNone(gyg.build("https://www.getyourguide.com/a-t12/", "", "tour"))    # a title is needed
        self.assertFalse(GetYourGuide({"GETYOURGUIDE_PARTNER_ID": "<x>"}).enabled)
        self.assertEqual(gyg.search(), [])

    def test_missing_key_means_disabled_and_no_request(self):
        provs = registry.build({}, transport=self.net)
        self.assertEqual(list(provs), list(registry.ORDER))
        self.assertTrue(all(not p.enabled for p in provs.values()))
        for name in ("viator", "tiqets", "ticketmaster"):
            with self.assertRaises(PartnerError) as cm:
                provs[name].search(destination="1") if name != "ticketmaster" else provs[name].search()
            self.assertEqual(cm.exception.code, "disabled")
        self.assertEqual(self.net.calls, [])
        with tempfile.TemporaryDirectory() as d:
            store = PartnerStore(os.path.join(d, "p.db"))
            reps = sync.run(store, provs)
            self.assertEqual({r["status"] for r in reps}, {"disabled"})
            self.assertEqual(store.all(), [])
        self.assertEqual(self.net.calls, [])
        env_doc = (ROOT / ".env.example").read_text(encoding="utf-8")
        for var in registry.ENV_VARS:
            self.assertRegex(env_doc, rf"(?m)^# {var}=", var)          # documented, commented out
        self.assertNotRegex(env_doc, r"(?m)^(VIATOR|TIQETS|TICKETMASTER|GETYOURGUIDE|CIVITATIS)_")


# --------------------------------------------------------------------------- the app

class AppCase(unittest.TestCase):
    env_extra: dict = {}

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = os.path.join(self._tmp.name, "kv.db")
        self.now = NOW
        self.engine = Engine(self.db, MASTER, clock=lambda: self.now)
        self.env = {"KRONVENUE_ENV": "test", **KEYS, **self.env_extra}
        self.app = api.create_app(self.engine, env=self.env, base_url=BASE, outbox_dir=os.path.join(self._tmp.name, "o"))
        self.web = self.app.ext_partners
        self.store = self.web.store
        self.ft = FakeTime()

    def tearDown(self):
        self.engine.close()
        self._tmp.cleanup()

    def get(self, path, **kw):
        return call(self.app, "GET", path, **kw)

    def post_form(self, path, fields, headers=None, ip="10.0.0.9"):
        from urllib.parse import urlencode
        return call(self.app, "POST", path, raw=urlencode(fields).encode(), ctype="application/x-www-form-urlencoded",
                    headers=headers, ip=ip)

    def sync(self, net=None, only=None, env=None):
        provs = registry.build(env or self.env, transport=net or partner_net(), clock=self.ft.clock,
                               wall=lambda: self.ft.t, sleep=self.ft.sleep)
        return {r["provider"]: r for r in sync.run(self.store, provs, only=only)}

    def by_ext(self, external_id):
        return next(r for r in self.store.all() if r["external_id"] == external_id)

    def add_link(self, url, title, cookie, csrf, **extra):
        return self.post_form("/admin/partners/add", {"url": url, "title": title, "category": "daytrip",
                                                      "csrf": csrf, **extra}, headers=cookie)


class CacheAndSyncTests(AppCase):
    def test_sync_stores_facts_with_expiry_per_provider(self):
        reps = self.sync()
        self.assertEqual((reps["viator"]["status"], reps["viator"]["new"]), ("ok", 3))
        self.assertEqual((reps["tiqets"]["status"], reps["tiqets"]["new"]), ("ok", 2))
        self.assertEqual((reps["ticketmaster"]["status"], reps["ticketmaster"]["new"]), ("ok", 1))
        self.assertEqual(reps["getyourguide"]["status"], "ok")
        v, t, e = self.by_ext("123456P1"), self.by_ext("1006001"), self.by_ext("Z698xZu0ZaGQ1")
        self.assertEqual(v["fetched_at"], "2026-11-25T10:00:00Z")
        self.assertEqual(v["expires_at"], "2026-11-25T11:00:00Z")      # Viator: 1 hour
        self.assertEqual(t["expires_at"], "2026-12-02T10:00:00Z")      # Tiqets: 7 days
        self.assertEqual(e["expires_at"], "2026-11-26T10:00:00Z")      # Ticketmaster: 24 h (before the start)
        cols = {r[1] for r in sqlite3.connect(self.db).execute("PRAGMA table_info(partner_products)")}
        for absent in ("description", "summary", "review", "reviews"):
            self.assertNotIn(absent, cols)
        self.assertIsNone(v["image_url"])
        self.assertIsNone(v["rating"])
        self.assertNotIn("Long supplier text", json.dumps(self.store.all()))

    def test_expired_products_are_not_shown_or_redirected(self):
        self.sync()
        vid, tid = self.by_ext("123456P1")["id"], self.by_ext("1006001")["id"]
        self.assertEqual(self.get(f"/go/{vid}").status, 302)
        self.now += 3601                                                 # Viator's hour is over
        self.assertEqual(self.get(f"/go/{vid}").status, 404)
        page = self.get("/brasov/experiente").text
        self.assertNotIn("Rasnov Fortress", page)
        self.assertNotIn("Old Town Walking Tour", page)
        self.assertIn("Bran Castle: Entry Ticket", page)                  # Tiqets: still within 7 days
        self.now += 8 * 86400
        self.assertEqual(self.get(f"/go/{tid}").status, 404)
        self.assertIn(text.RO["partner.none"], self.get("/brasov/experiente").text)

    def test_a_product_no_longer_listed_expires_at_the_next_complete_sync(self):
        self.sync(only=["tiqets"])
        data = fixture("tiqets-products.json")
        data["products"] = data["products"][:1]
        self.now += 600
        rep = self.sync(FakeNet({"/v2/products": [jresp(data)]}), only=["tiqets"])["tiqets"]
        self.assertEqual((rep["updated"], rep["expired"]), (1, 1))
        page = self.get("/brasov/experiente").text
        self.assertIn("Bran Castle: Entry Ticket", page)
        self.assertNotIn("First Romanian School", page)

    def test_hidden_survives_a_sync_and_a_failed_provider_does_not_stop_the_others(self):
        self.sync()
        pid = self.by_ext("1006001")["id"]
        self.store.set_hidden(pid, True)
        net = partner_net()
        net.routes["/partner/products/search"] = [jresp({}, 500)]
        reps = self.sync(net)
        self.assertEqual(reps["viator"]["status"], "http_500")
        self.assertEqual(reps["tiqets"]["status"], "ok")
        self.assertEqual(self.store.get(pid)["hidden"], 1)
        self.assertEqual(self.get(f"/go/{pid}").status, 404)

    def test_a_disabled_provider_disappears_from_the_site(self):
        self.sync()
        app = api.create_app(self.engine, env={k: v for k, v in self.env.items() if not k.startswith("VIATOR")},
                             base_url=BASE)
        t = call(app, "GET", "/brasov/experiente").text
        self.assertNotIn("Old Town Walking Tour", t)
        self.assertIn("Bran Castle: Entry Ticket", t)
        self.assertEqual(call(app, "GET", f"/go/{self.by_ext('123456P2')['id']}").status, 404)


class PageTests(AppCase):
    def setUp(self):
        super().setUp()
        self.sync()

    def go_links(self, markup):
        return re.findall(r'<a [^>]*href="/go/[^"]*"[^>]*>', markup)

    def assert_disclosed(self, markup, lang="ro"):
        """Every partner link has rel="sponsored noopener" and the disclosure inside the same card."""
        links = self.go_links(markup)
        self.assertTrue(links)
        for a in links:
            self.assertIn('rel="sponsored noopener"', a)
        cards = re.findall(r'<li class="card xev pp".*?</li>', markup, re.S)
        self.assertEqual(len(cards), len(links))
        for card in cards:
            self.assertIn(DISCLOSE_RO if lang == "ro" else DISCLOSE_EN, card)
        for m in re.finditer(r'<a [^>]*href="(https?://[^"]+)"', markup):      # no direct partner link anywhere
            host = urlsplit(m.group(1)).hostname or ""
            self.assertFalse(any(h in host for h in ("viator", "tiqets", "ticketmaster", "getyourguide", "civitatis")))

    def test_experiences_page_sections_and_facts(self):
        r = self.get("/brasov/experiente")
        self.assertEqual(r.status, 200)
        t = r.text
        for key in ("partner.sec_tour", "partner.sec_daytrip", "partner.sec_museum", "partner.sec_event"):
            self.assertIn(i18n.RO[key].replace(":", ""), t.replace(":", ""))
        self.assertLess(t.index(text.RO["partner.sec_tour"]), t.index("Excursii de o zi"))
        self.assertIn("de la 69,90 EUR", t)
        self.assertIn("Durată: 10 h", t)
        self.assertIn("Durată: 2–3 h", t)
        self.assertIn("Partener: Viator", t)
        self.assertIn("Vezi pe Tiqets", t)
        self.assertIn("Anulare gratuită", t)
        self.assertIn(text.RO["partner.disclosure_page"], t)
        self.assert_disclosed(t)
        self.assertIn('content="noindex, follow"', t)       # Viator products are on it (Viator terms, VPP 3.2)
        self.assertNotIn("<img", t.split("<main")[1])        # no partner images
        en = self.get("/brasov/experiente?lang=en").text
        self.assertIn('<html lang="en">', en)
        self.assertIn("from 69.90 EUR", en)
        self.assertIn("See on Viator", en)
        self.assert_disclosed(en, "en")

    def test_indexable_without_viator(self):
        app = api.create_app(self.engine, env={k: v for k, v in self.env.items() if not k.startswith("VIATOR")},
                             base_url=BASE)
        t = call(app, "GET", "/brasov/experiente").text
        self.assertNotIn('name="robots"', t)
        self.assertIn('<link rel="canonical" href="http://test.local/brasov/experiente">', t)

    def test_events_page_block_has_disclosure_and_no_viator(self):
        t = self.get("/brasov/evenimente").text
        self.assertIn(text.RO["partner.near_h"], t)
        self.assertIn("Bran Castle: Entry Ticket", t)
        self.assertNotIn("Old Town Walking Tour", t)        # non-indexable provider: kept off this page
        self.assertNotIn("Symphonic Night", t.split('id="pp-near-h"')[1])   # events are not "experiences"
        self.assertIn('href="/brasov/experiente"', t)
        self.assert_disclosed(t)
        self.assertNotIn('name="robots"', t)
        en = self.get("/brasov/evenimente?lang=en").text
        self.assertIn(text.EN["partner.near_h"], en)
        self.assert_disclosed(en, "en")

    def test_go_redirects_counts_and_sets_no_cookie(self):
        row = self.by_ext("1006001")
        r = self.get(f"/go/{row['id']}?lang=en&url=https://evil.example/", headers={"User-Agent": "Mozilla/5.0",
                                                                                     "Referer": "https://x.example/"})
        self.assertEqual(r.status, 302)
        self.assertEqual(r.headers["location"], row["affiliate_url"])        # from the database, never the request
        self.assertEqual(r.cookies, [])
        self.assertNotIn("set-cookie", r.headers)
        self.assertEqual(r.headers["cache-control"], "no-store")
        self.assertEqual(r.headers["x-robots-tag"], "noindex, nofollow")
        self.get(f"/go/{row['id']}")
        call(self.app, "HEAD", f"/go/{row['id']}")                             # not a click
        self.get(f"/go/{row['id']}", headers={"Sec-Purpose": "prefetch"})       # not a click
        con = sqlite3.connect(self.db)
        self.assertEqual({c[1] for c in con.execute("PRAGMA table_info(partner_clicks)")},
                         {"product_id", "day", "clicks"})                       # nothing personal can be stored
        self.assertEqual(con.execute("SELECT product_id, day, clicks FROM partner_clicks").fetchall(),
                         [(row["id"], "2026-11-25", 2)])
        self.now += 86400
        self.get(f"/go/{row['id']}")
        self.assertEqual(con.execute("SELECT day, clicks FROM partner_clicks ORDER BY day").fetchall(),
                         [("2026-11-25", 2), ("2026-11-26", 1)])
        con.close()

    def test_go_is_not_an_open_redirect(self):
        row = self.by_ext("1006001")
        with self.store.tx() as c:     # a value that reached the database anyway (a manual edit, older code)
            c.execute("UPDATE partner_products SET affiliate_url = 'https://evil.example/phish' WHERE id = ?", (row["id"],))
        self.assertEqual(self.get(f"/go/{row['id']}").status, 404)
        with self.store.tx() as c:
            c.execute("UPDATE partner_products SET affiliate_url = 'https://www.tiqets.com.evil.example/x' WHERE id = ?",
                      (row["id"],))
        self.assertEqual(self.get(f"/go/{row['id']}").status, 404)
        for path in ("/go/00000000-0000-0000-0000-000000000000", "/go/not-an-id", "/go/..%2F..%2Fetc"):
            self.assertEqual(self.get(path).status, 404, path)
        self.assertEqual(sqlite3.connect(self.db).execute("SELECT COUNT(*) FROM partner_clicks").fetchone()[0], 0)

    def test_titles_are_escaped(self):
        evil = '<img src=x onerror=alert(3)>"\'</li><script>alert(4)</script>'
        pid = self.by_ext("1006001")["id"]
        with self.store.tx() as c:
            c.execute("UPDATE partner_products SET title = ?, location = ? WHERE id = ?", (evil, evil, pid))
        for path in ("/brasov/experiente", "/brasov/experiente?lang=en", "/brasov/evenimente"):
            t = self.get(path).text
            self.assertIn("&lt;img src=x onerror=alert(3)&gt;", t)
            self.assertNotIn("<img src=x", t)
            self.assertNotIn("<script>alert", t)
        self.assertNotIn("<script>alert(1)", self.get("/brasov/experiente").text)   # the fixture's own attempt

    def test_article_with_partner_facts_stays_a_draft_and_shows_disclosure(self):
        items = article_items(self.store, self.web.providers)
        self.assertTrue(items)
        self.assertTrue(all(i["provider"] != "viator" for i in items))           # non-indexable: not in articles
        self.assertTrue(all("price_from" not in i for i in items))               # no price snapshot

        class FakeCatalog:
            def items(self, start, end):
                return [{"kind": "ext", "title": f"Concert {n}", "starts_at": f"2026-11-2{7 + n % 2}T18:00:00Z",
                         "all_day": 0, "local_date": f"2026-11-2{7 + n % 2}", "venue": "Club Unu",
                         "venue_slug": "club-unu", "category": "concert", "is_free": False, "price_text": "50 lei",
                         "price_bani": None, "url": f"https://club.example/{n}", "source": "Club Unu",
                         "source_homepage": "https://club.example/"} for n in range(3)]

        dstore = self.app.ext_directory.store
        reps = {r["template"]: r for r in articles.build_drafts(
            FakeCatalog(), dstore, BASE, datetime.fromtimestamp(NOW, tz=timezone.utc), partner_items=items)}
        self.assertEqual((reps["weekend"]["status"], reps["weekend"]["partners"]), ("created", len(items)))
        self.assertEqual(reps["concerts"]["partners"], 0)
        wk = dstore.article(id=reps["weekend"]["id"])
        self.assertEqual(wk["status"], "draft")
        self.assertEqual(self.get(f"/brasov/ghid/{wk['slug']}").status, 404)    # still a draft
        dstore.set_article_status(wk["id"], "published", "Ana")
        t = self.get(f"/brasov/ghid/{wk['slug']}").text
        self.assertIn(text.RO["partner.guide_h"], t)
        self.assertIn("Bran Castle: Entry Ticket", t)
        self.assert_disclosed(t)
        self.store.set_hidden(self.by_ext("1006001")["id"], True)                 # hidden: gone from the article
        self.assertNotIn("Bran Castle: Entry Ticket", self.get(f"/brasov/ghid/{wk['slug']}").text)


# --------------------------------------------------------------------------- admin

class AdminTests(AppCase):
    env_extra = {"KRONVENUE_ADMIN_TOKEN": "legacy-env-token-0123456789"}

    def setUp(self):
        super().setUp()
        self.conn = admin_auth.open_db(self.db, write=True)
        admin_auth.create_user(self.conn, "owner@example.com", "superuser", self.now)
        self.token, self.row = admin_auth.create_token(self.conn, email="owner@example.com", name="Editor",
                                                       scopes="content:write", expires_days=7, now=self.now)
        self.reader, _ = admin_auth.create_token(self.conn, email="owner@example.com", name="Reader",
                                                 scopes="venues:read", expires_days=7, now=self.now)

    def tearDown(self):
        self.conn.close()
        super().tearDown()

    def login(self, token=None, next_path="/admin/partners", ip="10.0.0.9"):
        r = self.post_form("/admin/login", {"token": token or self.token, "next": next_path}, ip=ip)
        self.assertEqual(r.status, 303, r.text[:300])
        self.assertEqual(r.headers["location"], next_path)
        cookie = next(c for c in r.cookies if c.startswith("kv_admin="))
        self.assertNotIn(self.token, cookie)
        for part in ("HttpOnly", "SameSite=Strict", "Path=/admin"):
            self.assertIn(part, cookie)
        return {"Cookie": cookie.split(";")[0]}

    def csrf(self, page):
        return re.search(r'name="csrf" value="([0-9a-f]+)"', page).group(1)

    def audit(self):
        return [r[0] for r in self.conn.execute("SELECT action FROM admin_audit ORDER BY id")]

    def test_scope_content_write_is_known_and_superuser_only(self):
        self.assertIn("content:write", admin_auth.SCOPES)
        self.assertNotIn("content:write", admin_auth.READ_SCOPES)
        admin_auth.create_user(self.conn, "helper@example.com", "support", self.now)
        with self.assertRaises(admin_auth.AdminError):
            admin_auth.create_token(self.conn, email="helper@example.com", name="X", scopes="content:write",
                                    expires_days=7, now=self.now)
        doc = (ROOT / "docs" / "ADMIN-API.md").read_text(encoding="utf-8")
        self.assertIn("content:write", doc)
        self.assertIn("/admin/partners", doc)

    def test_pages_need_a_token_with_the_scope(self):
        for path in ("/admin/partners", "/admin/articles"):
            r = self.get(path)
            self.assertEqual(r.status, 401)
            self.assertIn('name="token"', r.text)
            self.assertEqual(self.get(path, headers={"Authorization": f"Bearer {self.token}"}).status, 200)
            self.assertEqual(self.get(path, headers={"Authorization": f"Bearer {self.reader}"}).status, 403)
            self.assertEqual(self.get(path, headers={"Authorization": "Bearer legacy-env-token-0123456789"}).status, 200)
        r = self.post_form("/admin/login", {"token": self.reader, "next": "/admin/partners"})
        self.assertEqual(r.status, 403)
        self.assertIn("content:write", r.text)
        self.assertEqual([c for c in r.cookies if c.startswith("kv_admin=") and "Max-Age=0" not in c], [])
        self.assertIn("denied", self.audit())

    def test_session_ends_when_the_token_is_revoked(self):
        h = self.login()
        r = self.get("/admin/partners", headers=h)
        self.assertEqual(r.status, 200)
        self.assertEqual(r.headers["x-robots-tag"], "noindex, nofollow")
        self.assertIn("editor.login", self.audit())
        admin_auth.revoke_token(self.conn, self.row["id"], self.now)
        self.assertEqual(self.get("/admin/partners", headers=h).status, 401)
        self.assertEqual(self.get("/admin/articles", headers=h).status, 401)
        forged = {"Cookie": h["Cookie"][:-4] + "beef"}
        self.assertEqual(self.get("/admin/partners", headers=forged).status, 401)

    def test_env_token_session_ends_when_the_variable_changes(self):
        h = self.login(token="legacy-env-token-0123456789", next_path="/admin/articles")
        self.assertEqual(self.get("/admin/articles", headers=h).status, 200)
        self.app.env["KRONVENUE_ADMIN_TOKEN"] = "another-legacy-token-0123456789"
        self.assertEqual(self.get("/admin/articles", headers=h).status, 401)

    def test_add_a_link_hide_it_and_see_clicks(self):
        h = self.login()
        page = self.get("/admin/partners", headers=h).text
        csrf = self.csrf(page)
        url = "https://www.getyourguide.com/brasov-l1150/bran-castle-day-trip-t123456/?ranking_uuid=x"
        self.assertEqual(self.add_link(url, "Bran <b>day trip</b>", h, "wrong").status, 403)      # CSRF
        r = self.add_link(url, "Bran <b>day trip</b>", h, csrf, price="45,50", currency="EUR", hours="8")
        self.assertEqual((r.status, r.headers["location"]), (303, "/admin/partners?done=added"))
        row = next(x for x in self.store.all() if x["provider"] == "getyourguide")
        self.assertEqual((row["title"], row["price_from"], row["currency"], row["duration_min"], row["expires_at"],
                          row["source"]), ("Bran day trip", 4550, "EUR", 480, None, "manual"))
        self.assertEqual(row["affiliate_url"],
                         "https://www.getyourguide.com/brasov-l1150/bran-castle-day-trip-t123456/?partner_id=GYGTEST1")
        pub = self.get("/brasov/experiente").text
        self.assertIn("Bran day trip", pub)
        self.assertIn(DISCLOSE_RO, pub)
        go = self.get(f"/go/{row['id']}")
        self.assertEqual((go.status, go.headers["location"]), (302, row["affiliate_url"]))
        admin = self.get("/admin/partners", headers=h).text
        self.assertIn("2026-11-25", admin)
        self.assertRegex(admin, r"<td>2026-11-25</td><td>Bran day trip</td><td>GetYourGuide</td><td>1</td>")
        r = self.post_form(f"/admin/partners/{row['id']}/hide", {"csrf": csrf}, headers=h)
        self.assertEqual(r.status, 303)
        self.assertNotIn("Bran day trip", self.get("/brasov/experiente").text)
        self.assertEqual(self.get(f"/go/{row['id']}").status, 404)
        self.post_form(f"/admin/partners/{row['id']}/show", {"csrf": csrf}, headers=h)
        self.assertIn("Bran day trip", self.get("/brasov/experiente").text)
        self.assertEqual([a for a in self.audit() if a.startswith("partner.")],
                         ["partner.add", "partner.hide", "partner.show"])
        details = " ".join(r[0] for r in self.conn.execute("SELECT details FROM admin_audit"))
        self.assertNotIn(self.token, details)

    def test_bad_links_are_refused(self):
        h = self.login()
        csrf = self.csrf(self.get("/admin/partners", headers=h).text)
        for url in ("https://evil.example/brasov-t1/", "javascript:alert(1)", "https://www.getyourguide.com/"):
            r = self.add_link(url, "X", h, csrf)
            self.assertEqual(r.status, 400, url)
        self.assertEqual(self.add_link("https://www.getyourguide.com/a-t12/", "X", h, csrf, price="12abc").status, 400)
        self.assertEqual(self.add_link("https://www.getyourguide.com/a-t12/", "X", h, csrf, hours="999").status, 400)
        app = api.create_app(self.engine, env={k: v for k, v in self.env.items() if k != "CIVITATIS_AID"}, base_url=BASE)
        r = call(app, "POST", "/admin/partners/add", raw=(f"url=https%3A%2F%2Fwww.civitatis.com%2Fro%2Fbrasov%2Fx%2F"
                                                           f"&title=X&csrf={csrf}").encode(),
                 ctype="application/x-www-form-urlencoded", headers=h)
        self.assertEqual(r.status, 400)
        self.assertIn("CIVITATIS_AID", r.text)
        self.assertEqual([x for x in self.store.all() if x["source"] == "manual"], [])

    def test_admin_escapes_titles(self):
        self.sync(only=["tiqets"])
        pid = self.by_ext("1006001")["id"]
        with self.store.tx() as c:
            c.execute("UPDATE partner_products SET title = '<script>alert(9)</script>' WHERE id = ?", (pid,))
        t = self.get("/admin/partners", headers=self.login()).text
        self.assertIn("&lt;script&gt;alert(9)&lt;/script&gt;", t)
        self.assertNotIn("<script>alert(9)", t)

    def test_article_approval_with_a_token_is_audited(self):
        dstore = self.app.ext_directory.store
        art = {"template": "weekend", "period_key": "weekend:2026-11-27", "slug": "test-weekend",
               "title_ro": "T", "title_en": "T", "intro_ro": "I", "intro_en": "I", "items": []}
        _status, aid = dstore.save_draft(art)
        h = self.login(next_path="/admin/articles")
        csrf = self.csrf(self.get("/admin/articles", headers=h).text)
        r = self.post_form(f"/admin/articles/{aid}/approve", {"editor": "Ana", "csrf": csrf}, headers=h)
        self.assertEqual(r.status, 303)
        self.assertEqual(dstore.article(id=aid)["status"], "published")
        self.assertIn("article.approve", self.audit())

    def test_admin_navigation_and_provider_state(self):
        t = self.get("/admin/partners", headers=self.login()).text
        self.assertIn('href="/admin/articles"', t)
        self.assertIn('href="/admin"', t)
        self.assertIn("<td>Viator</td><td>API</td><td>pornit</td>", t)
        app = api.create_app(self.engine, env={"KRONVENUE_ADMIN_TOKEN": "legacy-env-token-0123456789"}, base_url=BASE)
        off = call(app, "GET", "/admin/partners", headers={"Authorization": "Bearer legacy-env-token-0123456789"}).text
        self.assertIn("oprit: lipsește VIATOR_API_KEY", off)
        self.assertIn(text.RO["partner.adm_no_link_provider"], off)
        for secret in KEYS.values():
            self.assertNotIn(secret, t)


# --------------------------------------------------------------------------- texts

class TextTests(unittest.TestCase):
    def test_ro_en_parity(self):
        self.assertEqual(set(text.RO), set(text.EN))
        for k in text.RO:
            self.assertTrue(k.startswith("partner."))
            self.assertEqual(set(re.findall(r"{(\w+)}", text.RO[k])), set(re.findall(r"{(\w+)}", text.EN[k])), k)
            self.assertEqual(i18n.RO[k], text.RO[k])
        self.assertEqual(i18n.missing_keys(), {"ro_only": [], "en_only": []})
        self.assertEqual(text.RO["partner.disclosure"], DISCLOSE_RO)
        self.assertEqual(text.EN["partner.disclosure"], DISCLOSE_EN)

    def test_no_raw_keys_on_the_pages(self):
        case = PageTests("test_experiences_page_sections_and_facts")
        case.setUp()
        try:
            for path in ("/brasov/experiente", "/brasov/evenimente"):
                for q in ("", "?lang=en"):
                    t = case.get(path + q).text
                    self.assertNotRegex(t, r">partner\.[a-z_]+<")
                    self.assertNotIn("partner.", re.sub(r'data-provider="[^"]*"', "", t.split("<main")[1]))
        finally:
            case.tearDown()


# --------------------------------------------------------------------------- the cron script

def load_script():
    spec = importlib.util.spec_from_file_location("partners_sync_script", ROOT / "scripts" / "partners_sync.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ScriptTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = os.path.join(self._tmp.name, "kv.db")
        self.lock = os.path.join(self._tmp.name, "partners.lock")
        self.script = load_script()
        self.ft = FakeTime()

    def tearDown(self):
        self._tmp.cleanup()

    def run_main(self, args, env=KEYS, net=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = self.script.main(["--db", self.db, "--lock", self.lock, *args], env=env,
                                    transport=net or partner_net(), sleep=self.ft.sleep)
        return code, out.getvalue()

    def count(self):
        con = sqlite3.connect(self.db)
        try:
            return con.execute("SELECT COUNT(*) FROM partner_products").fetchone()[0]
        except sqlite3.OperationalError:
            return 0
        finally:
            con.close()

    def test_lock_prevents_overlapping_runs(self):
        held = RunLock(self.lock)
        self.assertTrue(held.acquire())
        try:
            code, out = self.run_main([])
            self.assertEqual(code, 3)
            self.assertIn("another partner sync is running", out)
            self.assertEqual(self.count(), 0)
        finally:
            held.release()
        code, _ = self.run_main([])
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(self.lock))           # released after the run

    def test_dry_run_writes_nothing_and_output_has_no_keys(self):
        code, out = self.run_main(["--dry-run"])
        self.assertEqual(code, 0)
        self.assertIn("viator: dry_run (found 3", out)
        self.assertEqual(self.count(), 0)
        code, out = self.run_main(["--provider", "tiqets", "--provider", "ticketmaster"])
        self.assertEqual(code, 0)
        self.assertIn("tiqets: ok (found 2, new 2", out)
        self.assertNotIn("viator", out)
        self.assertEqual(self.count(), 3)
        code, listing = self.run_main(["--list"])
        self.assertEqual(code, 0)
        for secret in KEYS.values():
            self.assertNotIn(secret, out + listing)

    def test_exit_codes_and_disabled(self):
        code, out = self.run_main([], env={})
        self.assertEqual(code, 0)
        self.assertIn("viator: disabled", out)
        self.assertIn("VIATOR_API_KEY is not set", out)
        failing = FakeNet({"/partner/products/search": [jresp({}, 401)], "/v2/products": [jresp({}, 500)],
                           "/discovery/v2/events.json": [jresp({"page": {}})]})
        code, out = self.run_main([], net=failing)
        self.assertEqual(code, 1)
        self.assertIn("viator: http_401", out)
        self.assertIn("tiqets: http_500", out)
        self.assertEqual(self.run_main(["--provider", "nope"])[0], 2)

    def test_find_destination(self):
        net = FakeNet({"/partner/destinations": [jresp({"destinations": [
            {"destinationId": 23067, "name": "Brasov", "type": "CITY", "parentDestinationId": 22042,
             "lookupId": "6.64.22042.23067"},
            {"destinationId": 732, "name": "Las Vegas", "type": "CITY", "parentDestinationId": 276}],
            "totalCount": 2})]})
        code, out = self.run_main(["--provider", "viator", "--find-destination", "Brașov"], net=net)
        self.assertEqual(code, 0)
        self.assertIn("23067  Brasov  (CITY, parent 22042)", out)
        self.assertNotIn("Las Vegas", out)
        self.assertEqual(net.calls[0]["method"], "GET")
        self.assertGreater(net.calls[0]["max_bytes"], 4 * 1024 * 1024)


if __name__ == "__main__":
    logging.disable(logging.NOTSET)
    unittest.main()
