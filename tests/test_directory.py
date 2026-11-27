"""Brașov events directory: parsers, normalisation, the polite fetcher, dedupe and removal, the lock, the pages, the
editor page and the article drafts. Fully offline: every network call goes to a fake transport serving the fixtures in
tests/fixtures/directory/ (trimmed copies of the 2026-11-25 survey, plus clearly marked synthetic examples). The Claude
client is always mocked."""
import contextlib
import gzip
import importlib.util
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_support import MASTER, call  # noqa: E402
from kronvenue import api, i18n  # noqa: E402
from kronvenue.directory import articles, normalize, parsers, text, tz  # noqa: E402
from kronvenue.directory.catalog import Catalog  # noqa: E402
from kronvenue.directory.claude import API_VERSION, MODEL, ClaudeClient  # noqa: E402
from kronvenue.directory.crawler import Crawler, RunLock  # noqa: E402
from kronvenue.directory.fetcher import (Budget, Fetcher, FetchError, HostLimiter, Robots,  # noqa: E402
                                         UrllibTransport, user_agent)
from kronvenue.directory.seeds import SOURCES  # noqa: E402
from kronvenue.directory.store import Store  # noqa: E402
from kronvenue.engine import Engine  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
FX = os.path.join(HERE, "fixtures", "directory")
ROOT = os.path.dirname(HERE)
NOW = datetime(2026, 11, 25, 7, 0, tzinfo=timezone.utc)      # Wednesday 25 November 2026, 09:00 in Brașov
TODAY = date(2026, 11, 25)
BASE = "http://test.local"
ROBOTS_OK = "User-agent: *\nDisallow: /wp-admin/\nAllow: /wp-admin/admin-ajax.php\n"
ADMIN_TOKEN = "correct-horse-battery-staple-42"


def fx(name: str) -> str:
    with open(os.path.join(FX, name), encoding="utf-8") as f:
        return f.read()


class FakeTime:
    def __init__(self, t=1000.0):
        self.t = t
        self.sleeps = []

    def clock(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


class FakeNet:
    """transport(url, headers, max_bytes): pages[url] is (status, headers, body) or a callable (url, headers) -> that."""

    def __init__(self, pages=None):
        self.pages = dict(pages or {})
        self.calls = []

    def __call__(self, url, headers, max_bytes):
        self.calls.append((url, dict(headers)))
        v = self.pages.get(url)
        if v is None:
            return 404, {}, b""
        if callable(v):
            v = v(url, headers)
        if isinstance(v, Exception):
            raise v
        status, hdrs, body = v
        body = body.encode("utf-8") if isinstance(body, str) else body
        if len(body) > max_bytes:
            raise FetchError("too_large", url)
        return status, {k.lower(): val for k, val in hdrs.items()}, body

    def urls(self):
        return [u for u, _ in self.calls]


def html(body, extra=None):
    return 200, {"Content-Type": "text/html; charset=utf-8", **(extra or {})}, body


def robots(text=ROBOTS_OK):
    return 200, {"Content-Type": "text/plain"}, text


def survey_net():
    """The enabled sources of seeds.SOURCES, served from the fixtures."""
    return FakeNet({
        "https://www.opera-brasov.ro/robots.txt": robots("User-agent: *\nAllow: /\n"),
        "https://www.opera-brasov.ro/spectacole/calendar-evenimente/": html(fx("opera-calendar.html")),
        "https://teatrulsicaalexandrescu.ro/robots.txt": robots(),
        "https://teatrulsicaalexandrescu.ro/program/": html(fx("sica-program.html")),
        "https://teatrularlechino.ro/robots.txt": robots(),
        "https://teatrularlechino.ro/events/?ical=1": (200, {"Content-Type": "text/calendar; charset=utf-8"},
                                                         fx("arlechino-events.ics")),
        "https://www.centrulculturalreduta.ro/robots.txt": robots(""),
        "https://www.centrulculturalreduta.ro/categorie/evenimente": html(fx("reduta-evenimente.html")),
        "https://muzeulmuresenilor.ro/robots.txt": robots(),
        "https://muzeulmuresenilor.ro/evenimente/?ical=1": (200, {"Content-Type": "text/calendar"},
                                                            "BEGIN:VCALENDAR\nVERSION:2.0\nEND:VCALENDAR\n"),
        "https://kruhnenmusikhalle.ro/robots.txt": robots(),
        "https://kruhnenmusikhalle.ro/events/": html(fx("kruhnen-events.html")),
        "https://rockstadt.ro/robots.txt": robots(),
        "https://rockstadt.ro/": html(fx("rockstadt-home.html")),
    })


AGENDA = {"name": "Agenda Exemplu", "kind": "aggregator", "homepage": "https://agenda-exemplu.ro/",
          "events_url": "https://agenda-exemplu.ro/feed/", "method": "rss", "enabled": True, "robots_allowed": True,
          "terms_note": "AGREEMENT: test feed agreement", "crawl_interval_hours": 24}
CLUB = {"name": "Club Exemplu", "kind": "venue", "homepage": "https://club-exemplu.ro/",
        "events_url": "https://club-exemplu.ro/program/", "method": "jsonld", "enabled": True, "robots_allowed": True,
        "default_city": "Brașov", "default_category": "concert", "venue_name": "Club Exemplu", "crawl_interval_hours": 24}


class DirCase(unittest.TestCase):
    """A temp database, a store and a crawler with a fake clock, a fake network and no real sleeping."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = os.path.join(self._tmp.name, "kv.db")
        self.now = NOW.timestamp()
        self.store = Store(self.db, clock=lambda: self.now)
        self.ft = FakeTime()

    def tearDown(self):
        self._tmp.cleanup()

    def crawler(self, net, max_pages=40, dry_run=False):
        return Crawler(self.store, BASE, transport=net, limiter=HostLimiter(10.0, clock=self.ft.clock, sleep=self.ft.sleep),
                       max_pages=max_pages, clock=lambda: self.now, dry_run=dry_run)

    def source(self, name):
        return self.store.source(name)

    def live_events(self):
        with self.store.read() as c:
            return [dict(r) for r in c.execute("SELECT * FROM directory_events WHERE removed_at IS NULL ORDER BY starts_at")]


# =============================================================================== parsers


class ParserTests(unittest.TestCase):
    SRC = {"default_city": "Brașov", "default_category": "teatru", "venue_name": "Club Exemplu",
           "venue_address": "Str. Exemplului 3, Brașov"}

    def norm(self, raws, page="https://club-exemplu.ro/program/", src=None):
        out = []
        for r in raws:
            rec, why = normalize.normalise(r, src or self.SRC, page)
            out.append(rec if rec else why)
        return out

    def test_jsonld_graph_types_offers_and_no_copyrighted_fields(self):
        raws = parsers.parse("jsonld", None, fx("jsonld-events.html"), TODAY)
        self.assertEqual([r["name"] for r in raws], ["Concert de jazz &amp; blues", "Stand-up: seară de open mic",
                                                     "Turneu la Sibiu", "Eveniment anulat"])
        recs = self.norm(raws)
        jazz, mic, sibiu, cancelled = recs
        self.assertEqual(jazz["title"], "Concert de jazz & blues")
        self.assertEqual(jazz["starts_at"], "2026-11-27T18:00:00Z")
        self.assertEqual(jazz["ends_at"], "2026-11-27T21:00:00Z")
        self.assertEqual(jazz["category"], "concert")              # MusicEvent
        self.assertEqual(jazz["price_text"], "50-70,50 RON")
        self.assertEqual(jazz["is_free"], 0)
        self.assertEqual(jazz["url"], "https://club-exemplu.ro/evenimente/jazz-blues")   # relative URL resolved
        self.assertEqual((jazz["venue_name"], jazz["city"]), ("Club Exemplu", "Brașov"))
        self.assertEqual(mic["starts_at"], "2026-11-28T17:30:00Z")   # no offset = Bucharest time (EET, +2)
        self.assertEqual((mic["category"], mic["is_free"]), ("standup", 1))
        self.assertEqual(sibiu, "outside_area")
        self.assertEqual(cancelled, "cancelled")
        stored = json.dumps([r for r in recs if isinstance(r, dict)], ensure_ascii=False)
        for forbidden in ("PROTEJAT", "afis-jazz.jpg", "ion@exemplu.ro", "Ion Exemplu", "description", "image"):
            self.assertNotIn(forbidden, stored)

    def test_microdata_event_with_nested_place_and_free_offer(self):
        raws = parsers.parse("microdata", None, fx("microdata-events.html"), TODAY)
        self.assertEqual(len(raws), 1)
        rec = self.norm(raws, page="https://galerie-exemplu.ro/agenda")[0]
        self.assertEqual(rec["title"], "Expoziție de fotografie: Orașul de sus")
        self.assertEqual((rec["all_day"], rec["local_date"]), (1, "2026-12-05"))
        self.assertEqual(rec["starts_at"], "2026-12-04T22:00:00Z")   # local midnight
        self.assertEqual(rec["category"], "expozitie")
        self.assertEqual(rec["is_free"], 1)
        self.assertEqual(rec["venue_name"], "Galeria Exemplu")
        self.assertEqual(rec["address"], "Bd. Eroilor 99, Brașov")
        self.assertEqual(rec["url"], "https://galerie-exemplu.ro/expozitii/orasul-de-sus")
        self.assertNotIn("foto.jpg", json.dumps(raws))
        self.assertNotIn("Descriere", json.dumps(raws, ensure_ascii=False))

    def test_ical_feed_of_the_survey(self):
        raws = parsers.parse("ical", None, fx("arlechino-events.ics"), TODAY)
        self.assertEqual([r["name"] for r in raws], ["Muzicanții din Bremen", "Muzicanții din Bremen", "Robin Hood", "Robin Hood"])
        src = {"default_city": "Brașov", "default_category": "copii", "venue_name": "Teatrul pentru Copii Arlechino",
               "venue_address": "Str. Apollonia Hirscher 10, Brașov"}
        recs = self.norm(raws, page="https://teatrularlechino.ro/events/?ical=1", src=src)
        self.assertEqual(recs[0]["starts_at"], "2026-11-28T08:30:00Z")   # TZID=Europe/Bucharest 10:30
        self.assertEqual(recs[0]["url"], "https://teatrularlechino.ro/event/muzicantii-din-bremen-4/")
        self.assertEqual(recs[0]["category"], "copii")
        self.assertEqual(recs[0]["venue_name"], "Teatrul pentru Copii Arlechino")
        self.assertNotEqual(recs[0]["ext_key"], recs[1]["ext_key"])   # two shows of one play are two events
        self.assertNotIn("webp", json.dumps(raws, default=str))                      # ATTACH images are ignored

    def test_ical_utc_floating_all_day_folding_escapes_and_cancelled(self):
        ics = ("BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:a1\r\nSUMMARY:Concert\\, live\r\nDTSTART:20260710T170000Z\r\n"
               "LOCATION:Club X\\, Str. Lungă 1\\, Brașov\r\nURL:https://x.ro/a\r\n DDITIONAL\r\nEND:VEVENT\r\n"
               "BEGIN:VEVENT\r\nUID:a2\r\nSUMMARY:Floating\r\nDTSTART:20260710T200000\r\nURL:https://x.ro/b\r\nEND:VEVENT\r\n"
               "BEGIN:VEVENT\r\nUID:a3\r\nSUMMARY:Târg de toată ziua\r\nDTSTART;VALUE=DATE:20261212\r\n"
               "DTEND;VALUE=DATE:20261213\r\nURL:https://x.ro/c\r\nBEGIN:VALARM\r\nSUMMARY:not an event\r\nEND:VALARM\r\nEND:VEVENT\r\n"
               "BEGIN:VEVENT\r\nUID:a4\r\nSUMMARY:Anulat\r\nSTATUS:CANCELLED\r\nDTSTART:20260711T170000Z\r\nURL:https://x.ro/d\r\nEND:VEVENT\r\n"
               "BEGIN:VEVENT\r\nUID:a5\r\nSUMMARY:Alt fus orar necunoscut\r\nDTSTART;TZID=Mars/Olympus:20260711T170000\r\nEND:VEVENT\r\n"
               "END:VCALENDAR\r\n")
        raws = parsers.parse_ical(ics)
        self.assertEqual([r["name"] for r in raws], ["Concert, live", "Floating", "Târg de toată ziua", "Anulat"])
        self.assertEqual(raws[0]["url"], "https://x.ro/aDDITIONAL")   # folded line joined
        self.assertEqual((raws[0]["venue"], raws[0]["address"]), ("Club X", "Str. Lungă 1, Brașov"))
        recs = self.norm(raws, page="https://x.ro/cal.ics")
        self.assertEqual(recs[0]["starts_at"], "2026-07-10T17:00:00Z")
        self.assertEqual(recs[1]["starts_at"], "2026-07-10T17:00:00Z")   # floating 20:00 in July = EEST +3
        self.assertEqual((recs[2]["all_day"], recs[2]["local_date"]), (1, "2026-12-12"))
        self.assertEqual(recs[3], "cancelled")
        self.assertEqual(recs[0]["ext_key"], normalize.ext_key("a1", "", ""))  # the UID is the identity

    def test_rss_event_module_and_atom(self):
        raws = parsers.parse("rss", None, fx("feed-events.rss"), TODAY)
        self.assertEqual([r["name"] for r in raws], ["Coppélia – balet", "Concert în București"])  # no event date: skipped
        recs = self.norm(raws, src={"default_city": None}, page="https://agenda-exemplu.ro/feed/")
        self.assertEqual(recs[0]["starts_at"], "2026-11-28T16:30:00Z")
        self.assertEqual((recs[0]["venue_name"], recs[0]["category"]), ("Opera Brașov", "opera"))
        self.assertEqual(recs[1], "outside_area")
        atom = ('<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom" '
                'xmlns:ev="http://purl.org/rss/1.0/modules/event/"><entry><title>Atom event</title>'
                '<link rel="alternate" href="https://x.ro/atom-1"/><id>urn:1</id>'
                '<ev:startdate>2026-12-01T19:00:00+02:00</ev:startdate><ev:location>Sala X, Brașov</ev:location></entry></feed>')
        a = parsers.parse_feed(atom)
        self.assertEqual((a[0]["name"], a[0]["url"], a[0]["uid"]), ("Atom event", "https://x.ro/atom-1", "urn:1"))

    def test_feed_with_entities_or_doctype_is_refused(self):
        bomb = ('<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;">]>'
                '<rss><channel><item><title>&b;</title></item></channel></rss>')
        self.assertEqual(parsers.parse_feed(bomb), [])
        self.assertEqual(parsers.parse_feed("<rss><channel><item>"), [])   # broken XML: nothing, no exception

    def test_site_adapters_on_the_survey_fixtures(self):
        opera = parsers.parse("adapter", "opera", fx("opera-calendar.html"), TODAY)
        self.assertEqual([r["name"] for r in opera], ["AVENTURI CU DOMNUL GOE", "Recitalurile Operei: Seri muzicale în foaier",
                                                      "COPPÉLIA", "Recitalurile Operei: Seri muzicale în foaier"])
        self.assertEqual(normalize.iso_utc(opera[2]["start"][0]), "2026-11-28T16:30:00Z")
        self.assertEqual(opera[0]["url"], "https://www.opera-brasov.ro/aventuri-cu-domnul-goe-15/")
        sica = parsers.parse("adapter", "sica", fx("sica-program.html"), TODAY)
        self.assertEqual(len(sica), 4)
        self.assertEqual(normalize.iso_utc(sica[3]["start"][0]), "2026-11-29T16:00:00Z")  # "29 NOV" "18:00", year inferred
        self.assertEqual(sica[0]["url"], "https://teatrulsicaalexandrescu.ro/spectacol/singuri-impreuna-savage-in-impas/")
        reduta = parsers.parse("adapter", "reduta", fx("reduta-evenimente.html"), TODAY)
        self.assertEqual(normalize.iso_utc(reduta[1]["start"][0]), "2026-12-23T17:30:00Z")  # "ora 19.30"
        self.assertEqual(reduta[0]["venue"], "Centrul Cultural Reduta")
        kr = parsers.parse("adapter", "kmhe", fx("kruhnen-events.html"), TODAY)
        self.assertEqual(normalize.iso_utc(kr[0]["start"][0]), "2026-11-28T20:00:00Z")    # 10:00 pm
        self.assertEqual((kr[0]["venue"], kr[0]["address"]), ("Kruhnen Musik Halle", "Nicolae Titulescu, 2P, Brasov"))
        rock = parsers.parse("adapter", "kmhe", fx("rockstadt-home.html"), TODAY)
        self.assertEqual(normalize.iso_utc(rock[0]["end"][0]), "2026-11-20T20:15:00Z")    # "6:00 pm – 10:15 pm"
        self.assertEqual(parsers.parse("adapter", "nope", "<html></html>", TODAY), [])

    def test_human_dates_and_times(self):
        self.assertEqual(parsers.parse_human_date("5 IAN", date(2026, 12, 20)), (2027, 1, 5))
        self.assertEqual(parsers.parse_human_date("26 NOV", TODAY), (2026, 11, 26))
        self.assertEqual(parsers.parse_human_date("November 28, 2026 · 10:00 pm", TODAY), (2026, 11, 28))
        self.assertEqual(parsers.parse_human_date("31 februarie 2026", TODAY), None)
        self.assertEqual(parsers.parse_times("20 decembrie 2026, orele 10.00 și 12.00"), [(10, 0), (12, 0)])
        self.assertEqual(parsers.parse_times("9 pm"), [(21, 0)])


# =============================================================================== normalisation


class NormaliseTests(unittest.TestCase):
    def test_brasov_area_filter(self):
        area = normalize.in_brasov_area
        self.assertEqual(area("", "Calea București 107, Brașov", "", None), (True, "Brașov"))
        self.assertEqual(area("", "Strada Brașovului 5, Sibiu", "", None), (False, ""))
        self.assertEqual(area("Sibiu", "", "", "Brașov"), (False, ""))            # an explicit city decides
        self.assertEqual(area("Poiana Brasov", "", "", None), (True, "Poiana Brașov"))
        self.assertEqual(area("", "", "", "Brașov"), (True, "Brașov"))            # a Brașov venue's own page
        self.assertEqual(area("", "", "", None), (False, ""))                     # an aggregator must name the city
        self.assertEqual(area("Kronstadt", "", "", None), (True, "Brașov"))
        self.assertEqual(area("", "", "Club 99, București", "Brașov"), (False, ""))

    def test_timezone_both_ways_and_dst_edges(self):
        self.assertEqual(tz.to_local(datetime(2026, 7, 1, 12, tzinfo=timezone.utc)), datetime(2026, 7, 1, 15))
        self.assertEqual(tz.to_local(datetime(2026, 12, 1, 12, tzinfo=timezone.utc)), datetime(2026, 12, 1, 14))
        self.assertEqual(tz.local_to_utc(datetime(2026, 10, 25, 2, 30)), datetime(2026, 10, 24, 23, 30, tzinfo=timezone.utc))
        self.assertEqual(tz.local_to_utc(datetime(2026, 10, 25, 5, 0)), datetime(2026, 10, 25, 3, 0, tzinfo=timezone.utc))
        self.assertEqual(tz.local_to_utc(datetime(2026, 3, 29, 2, 0)), datetime(2026, 3, 29, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(normalize.parse_iso("2026-11-27T20:00:00+02:00")[0], datetime(2026, 11, 27, 18, tzinfo=timezone.utc))
        self.assertEqual(normalize.parse_iso("2026-06-27T20:00")[0], datetime(2026, 6, 27, 17, tzinfo=timezone.utc))
        self.assertEqual(normalize.parse_iso("2026-06-27T20:00Z")[0], datetime(2026, 6, 27, 20, tzinfo=timezone.utc))
        self.assertIsNone(normalize.parse_iso("27/06/2026"))
        self.assertEqual(tz.local_aware(datetime(2026, 11, 27, 18, tzinfo=timezone.utc)).isoformat(), "2026-11-27T20:00:00+02:00")

    def test_scraped_text_is_cleaned_capped_and_urls_checked(self):
        dirty = "<script>alert(1)</script>Concert‮\u0007​ &lt;b&gt;tare&lt;/b&gt; \x00 " + "x" * 600
        t = normalize.clean_text(dirty, normalize.TITLE_MAX)
        self.assertLessEqual(len(t), normalize.TITLE_MAX)
        for bad in ("<", ">", "‮", "\u0007", "​", "\x00"):
            self.assertNotIn(bad, t)
        self.assertTrue(t.startswith("alert(1) Concert tare"))
        for url in ("javascript:alert(1)", "data:text/html,x", "https://user:pw@x.ro/", "http://x.ro:8080/",
                    "https://x.ro/a b", "//x.ro/<a>"):
            self.assertIsNone(normalize.clean_url(url), url)
        self.assertEqual(normalize.clean_url("/e/1#frag", "https://x.ro/a/"), "https://x.ro/e/1")
        rec, why = normalize.normalise({"name": "Ok", "startDate": "2026-12-01T19:00", "url": "javascript:alert(1)"},
                                       {"default_city": "Brașov"}, "javascript:void(0)")
        self.assertEqual((rec, why), (None, "no_url"))

    def test_categories_and_prices(self):
        self.assertEqual(normalize.category_for(["ComedyEvent"], "Orice", None), "standup")
        self.assertEqual(normalize.category_for([], "Stand-up cu Ion", "concert"), "standup")
        self.assertEqual(normalize.category_for([], "Seară liniștită", "teatru"), "teatru")
        self.assertEqual(normalize.category_for([], "Seară", "inexistent"), "altele")
        self.assertEqual(normalize.category_for([], "Seară", None, hint="SPECTACOL PENTRU COPII"), "copii")
        self.assertEqual(normalize.price_info({"price": "0"}), ("", 1))
        self.assertEqual(normalize.price_info(None), ("", None))
        self.assertEqual(normalize.price_info([{"lowPrice": 30, "priceCurrency": "lei"}]), ("30 RON", 0))


# =============================================================================== the fetcher


class FetcherTests(unittest.TestCase):
    def fetcher(self, net, budget=20, cache=None):
        self.ft = FakeTime()
        return Fetcher(BASE, transport=net, limiter=HostLimiter(10.0, clock=self.ft.clock, sleep=self.ft.sleep),
                       budget=Budget(budget), cache=cache)

    def test_identifies_itself_and_sends_no_cookies_or_credentials(self):
        self.assertEqual(user_agent("https://kronvenue.ro/"), "KronVenueBot/1.0 (+https://kronvenue.ro/bot)")
        net = FakeNet({"https://a.ro/robots.txt": robots(), "https://a.ro/p": html("<p>x</p>")})
        self.fetcher(net).fetch("https://a.ro/p")
        for _url, headers in net.calls:
            self.assertEqual(headers["User-Agent"], f"KronVenueBot/1.0 (+{BASE}/bot)")
            self.assertFalse({"Cookie", "Authorization"} & set(headers))
        self.assertEqual(net.urls(), ["https://a.ro/robots.txt", "https://a.ro/p"])   # robots.txt first

    def test_robots_refusal_means_no_request(self):
        net = FakeNet({"https://a.ro/robots.txt": robots("User-agent: KronVenueBot\nDisallow: /\n\nUser-agent: *\nAllow: /\n"),
                       "https://a.ro/p": html("x")})
        with self.assertRaises(FetchError) as cm:
            self.fetcher(net).fetch("https://a.ro/p")
        self.assertEqual(cm.exception.code, "robots_disallow")
        self.assertNotIn("https://a.ro/p", net.urls())

    def test_robots_wildcards_that_urllib_robotparser_alone_misses(self):
        rob = Robots("User-agent: *\nDisallow: /*?ical=\nDisallow: /*.pdf$\nAllow: /events/public\n")
        self.assertFalse(rob.allowed("https://a.ro/events/?ical=1"))
        self.assertFalse(rob.allowed("https://a.ro/doc/x.pdf"))
        self.assertTrue(rob.allowed("https://a.ro/doc/x.pdf?v=1"))
        self.assertTrue(rob.allowed("https://a.ro/events/"))
        longest = Robots("User-agent: *\nAllow: /events/public\nDisallow: /events\n")
        self.assertTrue(longest.allowed("https://a.ro/events/public/1"))
        self.assertFalse(longest.allowed("https://a.ro/events/private"))
        # urllib.robotparser takes the first matching line, RFC 9309 the longest: when they disagree, "no" wins
        strict = Robots("User-agent: *\nDisallow: /events\nAllow: /events/public\n")
        self.assertFalse(strict.allowed("https://a.ro/events/public/1"))

    def test_robots_status_codes(self):
        for status, allowed in ((403, False), (401, False), (404, True), (410, True), (500, False), (503, False)):
            net = FakeNet({"https://a.ro/robots.txt": (status, {}, b""), "https://a.ro/p": html("x")})
            self.assertEqual(self.fetcher(net).allowed("https://a.ro/p"), allowed, status)
        net = FakeNet({"https://a.ro/robots.txt": FetchError("network", "https://a.ro/robots.txt")})
        self.assertFalse(self.fetcher(net).allowed("https://a.ro/p"))   # unreachable: assume "no"

    def test_one_request_per_ten_seconds_per_host_and_crawl_delay(self):
        net = FakeNet({"https://a.ro/robots.txt": robots(), "https://a.ro/1": html("1"), "https://a.ro/2": html("2"),
                       "https://b.ro/robots.txt": robots("User-agent: *\nCrawl-delay: 25\n"), "https://b.ro/1": html("1"),
                       "https://c.ro/robots.txt": robots("User-agent: *\nCrawl-delay: 500\n")})
        f = self.fetcher(net)
        f.fetch("https://a.ro/1")
        self.assertEqual(self.ft.sleeps, [10.0])          # robots.txt, then 10 s, then the page
        f.fetch("https://a.ro/2")
        self.assertEqual(self.ft.sleeps, [10.0, 10.0])
        f.fetch("https://b.ro/1")                          # another host: its own clock, its own Crawl-delay
        self.assertEqual(self.ft.sleeps[-1], 25.0)
        self.assertFalse(f.allowed("https://c.ro/x"))     # an absurd Crawl-delay: not crawled at all

    def test_page_budget(self):
        net = FakeNet({"https://a.ro/robots.txt": robots(), "https://a.ro/1": html("1"), "https://a.ro/2": html("2"),
                       "https://a.ro/3": html("3")})
        f = self.fetcher(net, budget=2)
        f.fetch("https://a.ro/1")
        f.fetch("https://a.ro/2")
        with self.assertRaises(FetchError) as cm:
            f.fetch("https://a.ro/3")
        self.assertEqual(cm.exception.code, "budget")
        self.assertNotIn("https://a.ro/3", net.urls())

    def test_redirects_are_checked_against_robots_and_login_pages(self):
        net = FakeNet({"https://a.ro/robots.txt": robots("User-agent: *\nDisallow: /private\n"),
                       "https://a.ro/p": (302, {"Location": "/private/x"}, b""),
                       "https://a.ro/q": (302, {"Location": "/wp-login.php?redirect_to=x"}, b"")})
        f = self.fetcher(net)
        with self.assertRaises(FetchError) as cm:
            f.fetch("https://a.ro/p")
        self.assertEqual(cm.exception.code, "robots_disallow")
        with self.assertRaises(FetchError) as cm:
            f.fetch("https://a.ro/q")
        self.assertEqual(cm.exception.code, "needs_login")
        self.assertNotIn("https://a.ro/private/x", net.urls())

    def test_refusals_are_respected(self):
        cases = {"https://a.ro/403": ((403, {}, b"no"), "blocked"), "https://a.ro/429": ((429, {}, b""), "blocked"),
                 "https://a.ro/401": ((401, {}, b""), "needs_login"), "https://a.ro/402": ((402, {}, b""), "paywall"),
                 "https://a.ro/cf": (html("<html><head><title>Just a moment...</title></head></html>"), "antibot"),
                 "https://a.ro/pdf": ((200, {"Content-Type": "application/pdf"}, b"%PDF"), "unsupported_type")}
        net = FakeNet({"https://a.ro/robots.txt": robots(), **{u: v for u, (v, _) in cases.items()}})
        f = self.fetcher(net)
        for url, (_v, code) in cases.items():
            with self.assertRaises(FetchError) as cm:
                f.fetch(url)
            self.assertEqual(cm.exception.code, code, url)
        ok = html('<html><script src="https://www.google.com/recaptcha/api.js"></script><p>agenda</p></html>')
        net.pages["https://a.ro/form"] = ok   # an ordinary page with a reCAPTCHA widget is not a challenge page
        self.assertEqual(f.fetch("https://a.ro/form").status, 200)

    def test_gzip_body_cap_and_gzip_bomb(self):
        body = "<p>" + "ă" * 1000 + "</p>"
        net = FakeNet({"https://a.ro/robots.txt": robots(),
                       "https://a.ro/gz": (200, {"Content-Type": "text/html; charset=utf-8", "Content-Encoding": "gzip"},
                                           gzip.compress(body.encode("utf-8"))),
                       "https://a.ro/bomb": (200, {"Content-Type": "text/html", "Content-Encoding": "gzip"},
                                             gzip.compress(b"0" * (3 * 1024 * 1024))),
                       "https://a.ro/big": html("x" * (2 * 1024 * 1024 + 10))})
        f = self.fetcher(net)
        self.assertEqual(f.fetch("https://a.ro/gz").text(), body)
        for url in ("https://a.ro/bomb", "https://a.ro/big"):
            with self.assertRaises(FetchError) as cm:
                f.fetch(url)
            self.assertEqual(cm.exception.code, "too_large")

    def test_etag_and_last_modified(self):
        class Cache(dict):
            def get(self, url):
                return dict.get(self, url)

            def put(self, url, etag, lm):
                self[url] = (etag, lm)

        def page(url, headers):
            if headers.get("If-None-Match") == '"v1"':
                return 304, {}, b""
            return 200, {"Content-Type": "text/html", "ETag": '"v1"', "Last-Modified": "Wed, 25 Nov 2026 06:00:00 GMT"}, b"x"
        net = FakeNet({"https://a.ro/robots.txt": robots(), "https://a.ro/p": page})
        cache = Cache()
        f = self.fetcher(net, cache=cache)
        self.assertFalse(f.fetch("https://a.ro/p").not_modified)
        second = f.fetch("https://a.ro/p")
        self.assertTrue(second.not_modified)
        self.assertEqual(net.calls[-1][1]["If-Modified-Since"], "Wed, 25 Nov 2026 06:00:00 GMT")

    def test_never_connects_to_private_addresses(self):
        t = UrllibTransport(resolver=lambda host, port: [(2, 1, 6, "", ("127.0.0.1", 0))])
        with self.assertRaises(FetchError) as cm:
            t("https://looks-public.example/", {}, 1000)
        self.assertEqual(cm.exception.code, "private_address")
        t = UrllibTransport(resolver=lambda host, port: [(10, 1, 6, "", ("fd00::1", 0, 0, 0))])
        with self.assertRaises(FetchError):
            t("https://looks-public.example/", {}, 1000)


# =============================================================================== crawler, store, dedupe, removal


class CrawlerTests(DirCase):
    def test_survey_sources_crawl_offline(self):
        self.store.seed(SOURCES)
        net = survey_net()
        results = {r["source"]: r for r in self.crawler(net).run()}
        self.assertEqual(set(results), {s["name"] for s in SOURCES if s["enabled"]})
        for name, r in results.items():
            self.assertEqual(r["status"], "ok", (name, r))
        self.assertEqual(results["Opera Brașov"]["kept"], 4)
        self.assertEqual(results["Rockstadt"]["skipped"], {"past": 2})   # 20 and 21 November are over
        self.assertEqual(results["Muzeul Casa Mureșenilor"]["found"], 0)
        hosts = [u.split("/")[2] for u in net.urls()]
        for h in set(hosts):
            self.assertLessEqual(hosts.count(h), 2, h)   # robots.txt + one events page per source
        self.assertNotIn("zilesinopti.ro", " ".join(net.urls()))     # disabled aggregator: never requested
        ev = {e["title"]: e for e in self.live_events()}
        self.assertEqual(ev["COPPÉLIA"]["venue_slug"], "opera-brasov")
        self.assertEqual(ev["COPPÉLIA"]["category"], "opera")
        self.assertEqual(ev["Robin Hood"]["category"], "copii")
        self.assertEqual(self.source("Opera Brașov")["last_status"][:3], "ok:")
        # a second run inside the interval: nothing is due
        self.assertEqual(self.crawler(net).run(), [])

    def test_dedupe_across_sources_keeps_attribution_and_prefers_the_organiser(self):
        self.store.seed(SOURCES + [AGENDA])
        net = survey_net()
        net.pages["https://agenda-exemplu.ro/robots.txt"] = robots()
        net.pages["https://agenda-exemplu.ro/feed/"] = (200, {"Content-Type": "application/rss+xml"}, fx("feed-events.rss"))
        res = {r["source"]: r for r in self.crawler(net).run()}
        self.assertEqual(res["Agenda Exemplu"]["merged"] + res["Opera Brașov"]["merged"], 1)
        coppelia = [e for e in self.live_events() if e["local_date"] == "2026-11-28" and "coppelia" in e["title_key"]]
        self.assertEqual(len(coppelia), 1)
        rows = self.store.events_between("2026-11-28T00:00:00Z", "2026-11-29T00:00:00Z")
        c = next(r for r in rows if r["id"] == coppelia[0]["id"])
        self.assertEqual(set(c["sources"]), {"Opera Brașov", "Agenda Exemplu"})
        self.assertEqual(c["url"], "https://www.opera-brasov.ro/coppelia-4/")   # the organiser's own link first

    def test_two_shows_of_one_play_on_one_day_stay_two_events(self):
        self.store.seed(SOURCES)
        self.crawler(survey_net()).run(only="Teatrul pentru Copii Arlechino")
        bremen = [e for e in self.live_events() if e["title"] == "Muzicanții din Bremen"]
        self.assertEqual(len(bremen), 2)

    def test_vanished_events_are_removed_and_can_come_back(self):
        self.store.seed(SOURCES)
        net = survey_net()
        self.assertEqual(self.crawler(net).run(only="Kruhnen Musik Halle")[0]["new"], 4)
        full = fx("kruhnen-events.html")
        without = re.sub(r'<article class="kmhe-row">(?:(?!</article>).)*Samsara(?:(?!</article>).)*</article>', "", full, flags=re.S)
        self.assertNotEqual(full, without)
        net.pages["https://kruhnenmusikhalle.ro/events/"] = html(without)
        self.now += 3600
        r = self.crawler(net).run(only="Kruhnen Musik Halle")[0]
        self.assertEqual((r["status"], r["removed"]), ("ok", 1))
        titles = [e["title"] for e in self.live_events()]
        self.assertFalse(any("Samsara" in t for t in titles))
        with self.store.read() as c:
            gone = c.execute("SELECT removed_at FROM directory_events WHERE title LIKE 'Samsara%'").fetchone()
        self.assertIsNotNone(gone["removed_at"])
        net.pages["https://kruhnenmusikhalle.ro/events/"] = html(full)   # it is back
        self.now += 3600
        self.crawler(net).run(only="Kruhnen Musik Halle")
        self.assertTrue(any("Samsara" in e["title"] for e in self.live_events()))

    def test_a_page_that_suddenly_parses_empty_removes_nothing(self):
        self.store.seed(SOURCES)
        net = survey_net()
        self.crawler(net).run(only="Kruhnen Musik Halle")
        net.pages["https://kruhnenmusikhalle.ro/events/"] = html("<html><body>new layout</body></html>")
        r = self.crawler(net).run(only="Kruhnen Musik Halle")[0]
        self.assertEqual((r["status"], r["removed"]), ("empty_parse", 0))
        self.assertEqual(len(self.live_events()), 4)

    def test_not_modified_keeps_everything_alive(self):
        self.store.seed(SOURCES)

        def page(url, headers):
            if headers.get("If-None-Match") == '"k1"':
                return 304, {}, b""
            return 200, {"Content-Type": "text/html", "ETag": '"k1"'}, fx("kruhnen-events.html").encode()
        net = survey_net()
        net.pages["https://kruhnenmusikhalle.ro/events/"] = page
        self.crawler(net).run(only="Kruhnen Musik Halle")
        self.now += 7200
        r = self.crawler(net).run(only="Kruhnen Musik Halle")[0]
        self.assertEqual(r["status"], "not_modified")
        self.assertEqual(len(self.live_events()), 4)
        self.assertTrue(all(e["last_seen"] == self.store.now_iso() for e in self.live_events()))

    def test_budget_robots_and_antibot_outcomes(self):
        self.store.seed(SOURCES)
        net = survey_net()
        res = self.crawler(net, max_pages=2).run()
        statuses = [r["status"] for r in res]
        self.assertEqual(statuses.count("ok"), 2)
        self.assertTrue(all(s in ("ok", "budget") for s in statuses))
        out_of_budget = [r["source"] for r in res if r["status"] == "budget"]
        self.assertTrue(out_of_budget)
        self.assertIsNone(self.source(out_of_budget[0])["last_run"])   # still due next run
        net.pages["https://rockstadt.ro/robots.txt"] = robots("User-agent: *\nDisallow: /\n")
        self.assertEqual(self.crawler(net).run(only="Rockstadt")[0]["status"], "robots_disallow")
        rock = self.source("Rockstadt")
        self.assertEqual((rock["enabled"], rock["robots_allowed"]), (0, 0))
        net.pages["https://kruhnenmusikhalle.ro/events/"] = (429, {}, b"")
        self.assertEqual(self.crawler(net).run(only="Kruhnen Musik Halle")[0]["status"], "blocked")
        self.assertEqual(self.source("Kruhnen Musik Halle")["enabled"], 0)   # never retried until a person looks
        self.assertEqual(self.crawler(net).run(only="Kruhnen Musik Halle")[0]["status"], "disabled")

    def test_dry_run_writes_nothing(self):
        self.store.seed(SOURCES)
        r = self.crawler(survey_net(), dry_run=True).run(only="Opera Brașov")[0]
        self.assertEqual((r["status"], r["kept"]), ("dry_run", 4))
        self.assertEqual(self.live_events(), [])
        self.assertIsNone(self.source("Opera Brașov")["last_run"])

    def test_registry_rules(self):
        self.store.seed(SOURCES)
        self.store.seed(SOURCES)   # idempotent
        self.assertEqual(len(self.store.sources()), len(SOURCES))
        z = self.source("Zile și Nopți (zilesinopti.ro)")
        self.assertEqual((z["kind"], z["enabled"]), ("aggregator", 0))
        self.assertIn("written agreement", z["terms_note"])
        with self.assertRaises(sqlite3.IntegrityError):   # no aggregator without a recorded agreement
            self.store.set_enabled("Zile și Nopți (zilesinopti.ro)", True)
        with self.assertRaises(sqlite3.IntegrityError):   # no source robots.txt refuses
            self.store.set_enabled("Cinema City Brașov AFI", True)
        for s in SOURCES:
            if s["enabled"]:
                self.assertTrue(s["robots_allowed"] and s["events_url"], s["name"])
                self.assertIn(s["method"], ("ical", "adapter", "jsonld", "microdata", "rss"))
                if s["method"] == "adapter":
                    self.assertIn(s["adapter"], parsers.ADAPTERS)

    def test_takedown_deletes_what_only_that_source_reported(self):
        self.store.seed(SOURCES)
        self.crawler(survey_net()).run(only="Kruhnen Musik Halle")
        self.assertEqual(self.store.takedown("Kruhnen Musik Halle"), 4)
        self.assertEqual(self.live_events(), [])
        self.assertEqual(self.source("Kruhnen Musik Halle")["enabled"], 0)


class LockTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = os.path.join(self._tmp.name, "crawl.lock")

    def tearDown(self):
        self._tmp.cleanup()

    def test_runs_never_overlap(self):
        a, b = RunLock(self.path), RunLock(self.path)
        self.assertTrue(a.acquire())
        self.assertFalse(b.acquire())
        a.release()
        self.assertFalse(os.path.exists(self.path))
        with RunLock(self.path) as c:
            self.assertTrue(c.acquire())
            self.assertFalse(RunLock(self.path).acquire())
        self.assertFalse(os.path.exists(self.path))

    def test_stale_lock_is_replaced_and_foreign_lock_is_not_removed(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(f"someone {time.time() - 5 * 3600:.0f} pid=1\n")
        lock = RunLock(self.path, stale_after=3 * 3600)
        self.assertTrue(lock.acquire())
        with open(self.path, "w", encoding="utf-8") as f:   # another process took over the file
            f.write(f"other {time.time():.0f} pid=2\n")
        lock.release()
        self.assertTrue(os.path.exists(self.path))

    def _script(self, name):
        spec = importlib.util.spec_from_file_location(f"kv_script_{name}", os.path.join(ROOT, "scripts", f"{name}.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_crawl_script_exit_codes_without_network(self):
        crawl = self._script("crawl")
        db = os.path.join(self._tmp.name, "kv.db")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(crawl.main(["--db", db, "--list"]), 0)
        self.assertIn("Opera Brașov", out.getvalue())
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(f"busy {time.time():.0f} pid=1\n")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(crawl.main(["--db", db, "--lock", self.path]), 3)
            self.assertEqual(crawl.main(["--db", db, "--max-pages", "0"]), 2)
            self.assertEqual(crawl.main(["--db", db, "--bogus"]), 2)

    def test_admin_script_needs_confirmation_for_takedown(self):
        admin = self._script("directory_admin")
        db = os.path.join(self._tmp.name, "kv.db")
        Store(db).seed(SOURCES)
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(admin.main(["--db", db, "takedown", "Rockstadt"]), 1)
            self.assertEqual(admin.main(["--db", db, "enable", "Zile și Nopți (zilesinopti.ro)"]), 1)
            self.assertEqual(admin.main(["--db", db, "takedown", "Rockstadt", "--yes"]), 0)
        self.assertEqual(Store(db).source("Rockstadt")["enabled"], 0)


# =============================================================================== the pages, the editor, the articles


class FakeClaude:
    """Stands in for the Claude HTTP transport. Records every request; never touches the network."""

    def __init__(self, output=None, stop_reason="end_turn", status=200):
        self.output, self.stop_reason, self.status = output, stop_reason, status
        self.requests = []

    def __call__(self, url, headers, body, timeout):
        self.requests.append((url, headers, json.loads(body)))
        resp = {"type": "message", "role": "assistant", "model": MODEL, "stop_reason": self.stop_reason,
                "content": [{"type": "text", "text": json.dumps(self.output or {})}]}
        return self.status, json.dumps(resp).encode()


class WebCase(DirCase):
    env_extra: dict = {}

    def setUp(self):
        super().setUp()
        self.engine = Engine(self.db, MASTER, clock=lambda: self.now)
        self.store = Store(self.db, clock=lambda: self.now)
        env = {"KRONVENUE_ENV": "test", "KRONVENUE_ADMIN_TOKEN": ADMIN_TOKEN, **self.env_extra}
        self.app = api.create_app(self.engine, env=env, base_url=BASE, outbox_dir=os.path.join(self._tmp.name, "out"))
        self.app.ext_directory.store = self.store
        self.app.ext_directory.catalog = Catalog(self.engine, self.store)
        self.store.seed(SOURCES)
        self.crawler(survey_net()).run()
        self.kv = self.kv_events()

    def tearDown(self):
        self.engine.close()
        super().tearDown()

    def kv_events(self):
        v = self.engine.create_venue("owner@club-kv.ro")["venue_id"]
        self.engine.save_profile(v, "Club KronVenue Test", "Str. Mureșenilor 10", "Brașov", 300, "RO9100001")
        self.engine.link_payout(v, "acct_kv")
        out = {}
        for title, when, price in (("Seară de stand-up KV", "2026-11-27T19:00:00+02:00", 4000),
                                   ("Jazz gratuit KV", "2026-11-28T20:00:00+02:00", 0)):
            ev = self.engine.create_event(v, title, when, 100, price)
            out[title] = self.engine.publish_event(ev["id"])
        other = self.engine.create_venue("owner@cluj.ro")["venue_id"]       # not Brașov: never in the directory
        self.engine.save_profile(other, "Club Cluj", "Str. X 1", "Cluj-Napoca", 300, "RO9100002")
        self.engine.link_payout(other, "acct_cluj")
        self.engine.publish_event(self.engine.create_event(other, "Concert în Cluj", "2026-11-27T19:00:00+02:00", 50, 100)["id"])
        return out

    def get(self, path, **kw):
        return call(self.app, "GET", path, **kw)

    def post_form(self, path, fields: dict, headers=None, ip="10.0.0.9"):
        from urllib.parse import urlencode
        return call(self.app, "POST", path, raw=urlencode(fields).encode(), ctype="application/x-www-form-urlencoded",
                    headers=headers, ip=ip)

    @staticmethod
    def ld_blocks(markup):
        return [json.loads(m) for m in re.findall(r'<script type="application/ld\+json">(.*?)</script>', markup, re.S)]


class DirectoryPageTests(WebCase):
    def test_kronvenue_events_first_then_external_with_label_rel_and_source(self):
        r = self.get("/brasov/evenimente")
        self.assertEqual(r.status, 200, r.text[:300])
        t = r.text
        self.assertLess(t.index("Seară de stand-up KV"), t.index("COPPÉLIA"))
        self.assertIn(f'href="/e/{self.kv["Seară de stand-up KV"]["id"]}"', t)
        self.assertNotIn("Concert în Cluj", t)
        self.assertIn("Bilete pe site-ul organizatorului", t)
        self.assertIn('href="https://www.opera-brasov.ro/coppelia-4/" rel="nofollow noopener"', t)
        self.assertIn("Sursa:", t)
        self.assertIn('rel="nofollow noopener">Opera Brașov</a>', t)
        for m in re.finditer(r'<a [^>]*href="(https?://[^"]+)"[^>]*>', t):   # every outbound link is nofollow
            self.assertIn('rel="nofollow noopener"', m.group(0))
        self.assertNotIn('rel="nofollow', t[:t.index('id="ext-h"')].split('id="kv-h"')[1])   # KronVenue's own: no nofollow
        self.assertIn('<link rel="canonical" href="http://test.local/brasov/evenimente">', t)
        self.assertNotIn('name="robots"', t)

    def test_event_json_ld_only_for_kronvenue_events(self):
        blocks = self.ld_blocks(self.get("/brasov/evenimente").text)
        self.assertEqual(len(blocks), 2)
        for b in blocks:
            self.assertEqual(b["@type"], "Event")
            self.assertTrue(b["url"].startswith(f"{BASE}/e/"))
        self.assertEqual({b["name"] for b in blocks}, {"Seară de stand-up KV", "Jazz gratuit KV"})
        self.assertEqual(blocks[0]["startDate"], "2026-11-27T19:00:00+02:00")

    def test_filters(self):
        def titles(q):
            t = self.get("/brasov/evenimente" + q).text
            return t
        today = titles("?when=today")
        self.assertIn("AVENTURI CU DOMNUL GOE", today)          # Wednesday 25th
        self.assertNotIn("COPPÉLIA", today)
        self.assertIn('content="noindex, follow"', today)        # filtered views are not indexed
        weekend = titles("?when=weekend")
        self.assertIn("COPPÉLIA", weekend)
        self.assertIn("Bădăranii", weekend)                      # Sunday 29th
        self.assertNotIn("Singuri împreună", weekend)            # Thursday 26th
        self.assertNotIn("Bosquito", weekend)                    # 4 December
        week = titles("?when=week")
        self.assertIn("Singuri împreună", week)
        self.assertNotIn("Bosquito", week)
        standup = titles("?cat=standup")
        self.assertIn("Seară de stand-up KV", standup)
        self.assertNotIn("COPPÉLIA", standup)
        free = titles("?price=free")
        self.assertIn("Jazz gratuit KV", free)
        self.assertNotIn("Seară de stand-up KV", free)
        paid = titles("?price=paid")
        self.assertIn("Seară de stand-up KV", paid)
        self.assertNotIn("Jazz gratuit KV", paid)
        venue = titles("?venue=opera-brasov")
        self.assertIn("COPPÉLIA", venue)
        self.assertNotIn("Bădăranii", venue)
        self.assertNotIn("Seară de stand-up KV", venue)
        junk = self.get("/brasov/evenimente?when=<x>&cat=%22&venue=../../etc").text   # unknown values are ignored
        self.assertIn("COPPÉLIA", junk)

    def test_venue_pages(self):
        r = self.get("/brasov/locatii/opera-brasov")
        self.assertEqual(r.status, 200)
        self.assertIn("COPPÉLIA", r.text)
        self.assertIn("Str. Bisericii Române 51, Brașov", r.text)
        self.assertEqual(self.ld_blocks(r.text), [])                   # only external events here: no JSON-LD
        kv = self.get("/brasov/locatii/club-kronvenue-test")
        self.assertEqual(kv.status, 200)
        self.assertEqual(len(self.ld_blocks(kv.text)), 2)
        self.assertEqual(self.get("/brasov/locatii/nu-exista").status, 404)

    def test_scraped_titles_are_escaped_everywhere(self):
        evil = '<img src=x onerror=alert(1)>"\'</p><script>alert(2)</script>'
        with self.store.tx() as c:   # a bad value that reached the database anyway (older code, a manual edit)
            c.execute("INSERT INTO directory_events (id, title, title_key, starts_at, local_date, venue_name, venue_key, "
                      "venue_slug, city, category, origin_source, first_seen, last_seen) VALUES "
                      "('00000000-0000-0000-0000-00000000e111', ?, 'x', '2026-11-27T18:00:00Z', '2026-11-27', ?, 'x', "
                      "'opera-brasov', 'Brașov', 'concert', 1, 'x', 'x')", (evil, evil))
            c.execute("INSERT INTO directory_event_links (event_id, source_id, ext_key, url, first_seen, last_seen) VALUES "
                      "('00000000-0000-0000-0000-00000000e111', 1, 'evil', 'https://x.ro/a\"onmouseover=\"alert(3)', 'x', 'x')")
            c.execute("INSERT INTO directory_events (id, title, title_key, starts_at, local_date, city, category, "
                      "first_seen, last_seen) VALUES ('00000000-0000-0000-0000-00000000e112', 'Link rău', 'y', "
                      "'2026-11-27T18:00:00Z', '2026-11-27', 'Brașov', 'concert', 'x', 'x')")
            c.execute("INSERT INTO directory_event_links (event_id, source_id, ext_key, url, first_seen, last_seen) VALUES "
                      "('00000000-0000-0000-0000-00000000e112', 1, 'evil2', 'javascript:alert(4)', 'x', 'x')")
        for path in ("/brasov/evenimente", "/brasov/evenimente?lang=en", "/brasov/locatii/opera-brasov"):
            t = self.get(path).text
            self.assertIn("&lt;img src=x onerror=alert(1)&gt;", t)
            self.assertNotIn("<img src=x", t)
            self.assertNotIn("<script>alert", t)
            self.assertNotIn('"onmouseover="', t)
            self.assertNotIn("javascript:", t)
            self.assertNotIn("Link rău", t)   # a card with an unsafe link is not shown at all

    def test_ro_en_parity(self):
        self.assertEqual(set(text.RO), set(text.EN))
        for k in text.RO:
            self.assertTrue(k.startswith("dir."))
            self.assertEqual(set(re.findall(r"{(\w+)}", text.RO[k])), set(re.findall(r"{(\w+)}", text.EN[k])), k)
            self.assertEqual(i18n.RO[k], text.RO[k])
        self.assertEqual(i18n.missing_keys(), {"ro_only": [], "en_only": []})
        for path in ("/brasov/evenimente", "/brasov/locatii/opera-brasov", "/bot", "/brasov/ghid"):
            ro, en = self.get(path).text, self.get(path + "?lang=en").text
            self.assertIn('<html lang="ro">', ro)
            self.assertIn('<html lang="en">', en)
            self.assertNotRegex(ro + en, r">dir\.[a-z_]+<")   # no raw keys
        en = self.get("/brasov/evenimente?lang=en").text
        self.assertIn("Tickets on the organiser&#x27;s website", en)
        self.assertIn("Events in Brașov", en)
        self.assertIn('href="http://test.local/brasov/evenimente?lang=en"', en)   # canonical of the English page

    def test_bot_page_and_contact(self):
        t = self.get("/bot").text
        self.assertIn(f"KronVenueBot/1.0 (+{BASE}/bot)", t)
        self.assertIn("User-agent: KronVenueBot\nDisallow: /", t)
        self.assertIn("[adresă de contact pentru opt-out: de completat]", t)
        self.assertIn("Opera Brașov", t)
        self.assertNotIn("Cinema City", t)   # only the sources we actually read


class ContactCase(WebCase):
    env_extra = {"KRONVENUE_BOT_CONTACT": "bot@kronvenue.example"}

    def test_contact_from_the_environment(self):
        t = self.get("/bot?lang=en").text
        self.assertIn('<a href="mailto:bot@kronvenue.example">bot@kronvenue.example</a>', t)


class ArticleAndAdminTests(WebCase):
    def drafts(self, client=None):
        return articles.build_drafts(self.app.ext_directory.catalog, self.store, BASE, NOW, ai_client=client)

    def login(self, ip="10.0.0.9"):
        r = self.post_form("/admin/login", {"token": ADMIN_TOKEN}, ip=ip)
        self.assertEqual(r.status, 303, r.text[:200])
        cookie = next(c for c in r.cookies if c.startswith("kv_admin="))
        for part in ("HttpOnly", "SameSite=Strict", "Path=/admin"):
            self.assertIn(part, cookie)
        self.assertNotIn(ADMIN_TOKEN, cookie)
        return {"Cookie": cookie.split(";")[0]}

    def test_drafts_from_templates_only_when_there_are_enough_events(self):
        reps = {r["template"]: r for r in self.drafts()}
        self.assertEqual(reps["weekend"]["status"], "created")
        self.assertEqual(reps["weekend"]["period"], "weekend:2026-11-27")
        self.assertEqual(reps["concerts"]["status"], "created")       # December: the target month after the 20th
        self.assertEqual(reps["concerts"]["period"], "month:2026-12")
        self.assertEqual(reps["standup"]["status"], "too_few")
        arts = self.store.articles()
        self.assertTrue(arts and all(a["status"] == "draft" for a in arts))
        wk = next(a for a in arts if a["template"] == "weekend")
        self.assertEqual(wk["title_ro"], "Ce faci în Brașov în weekendul 27-29 noiembrie 2026")
        self.assertEqual(wk["title_en"], "What to do in Brașov on the weekend of 27-29 November 2026")
        self.assertEqual(wk["slug"], "ce-faci-in-brasov-weekend-27-29-noiembrie-2026")
        titles = [i["title"] for i in wk["items"]]
        self.assertIn("COPPÉLIA", titles)
        self.assertIn("Seară de stand-up KV", titles)
        self.assertTrue(all(set(i) >= {"title", "starts_at", "venue", "url", "source"} for i in wk["items"]))
        again = {r["template"]: r for r in self.drafts()}
        self.assertEqual(again["weekend"]["status"], "updated")       # refreshed, not duplicated
        self.assertEqual(len(self.store.articles()), len(arts))

    def test_drafts_are_not_public_and_approval_publishes(self):
        self.drafts()
        wk = next(a for a in self.store.articles() if a["template"] == "weekend")
        self.assertEqual(self.get(f"/brasov/ghid/{wk['slug']}").status, 404)
        self.assertNotIn(wk["slug"], self.get("/brasov/ghid").text)
        self.assertNotIn(wk["slug"], self.get("/brasov/sitemap.xml").text)
        h = self.login()
        page = self.get("/admin/articles", headers=h)
        self.assertEqual(page.status, 200)
        self.assertIn("scaled content abuse", page.text)
        self.assertEqual(page.headers["x-robots-tag"], "noindex, nofollow")
        self.assertEqual(page.headers["cache-control"], "no-store")
        csrf = re.search(r'name="csrf" value="([0-9a-f]+)"', page.text).group(1)
        preview = self.get(f"/admin/articles/{wk['id']}", headers=h)
        self.assertEqual(preview.status, 200)
        self.assertIn("nu este publică", preview.text)
        no_csrf = self.post_form(f"/admin/articles/{wk['id']}/approve", {"editor": "Ana"}, headers=h)
        self.assertEqual(no_csrf.status, 403)
        self.assertEqual(self.store.article(id=wk["id"])["status"], "draft")
        ok = self.post_form(f"/admin/articles/{wk['id']}/approve", {"editor": "Ana <b>", "csrf": csrf}, headers=h)
        self.assertEqual((ok.status, ok.headers["location"]), (303, "/admin/articles?done=1"))
        art = self.store.article(id=wk["id"])
        self.assertEqual((art["status"], art["approved_by"]), ("published", "Ana"))
        pub = self.get(f"/brasov/ghid/{wk['slug']}")
        self.assertEqual(pub.status, 200)
        t = pub.text
        self.assertIn(f'<link rel="canonical" href="{BASE}/brasov/ghid/{wk["slug"]}">', t)
        self.assertIn('<meta property="og:type" content="article">', t)
        self.assertIn("Publicat 25 noiembrie 2026", t)
        self.assertIn("Surse:", t)
        self.assertIn('rel="nofollow noopener">Opera Brașov</a>', t)
        self.assertIn("Bilete pe site-ul organizatorului", t)
        ld = self.ld_blocks(t)
        self.assertEqual([b["@type"] for b in ld], ["Article"])     # no Event markup for external events
        self.assertEqual(ld[0]["headline"], wk["title_ro"])
        self.assertIn(wk["slug"], self.get("/brasov/sitemap.xml").text)
        self.assertIn(wk["slug"], self.get("/brasov/ghid").text)
        en = self.get(f"/brasov/ghid/{wk['slug']}?lang=en").text
        self.assertIn(wk["title_en"], en)
        # unpublish: gone from the public site again; the generator never touches a published or rejected article
        self.post_form(f"/admin/articles/{wk['id']}/unpublish", {"csrf": csrf}, headers=h)
        self.assertEqual(self.get(f"/brasov/ghid/{wk['slug']}").status, 404)
        self.post_form(f"/admin/articles/{wk['id']}/reject", {"csrf": csrf}, headers=h)
        self.assertEqual({r["template"]: r for r in self.drafts()}["weekend"]["status"], "kept")

    def test_sitemap_lists_directory_venues_and_own_events_only(self):
        sm = self.get("/brasov/sitemap.xml")
        self.assertEqual(sm.headers["content-type"], "application/xml; charset=utf-8")
        locs = re.findall(r"<loc>(.*?)</loc>", sm.text)
        self.assertIn(f"{BASE}/brasov/evenimente", locs)
        self.assertIn(f"{BASE}/brasov/locatii/opera-brasov", locs)
        self.assertIn(f"{BASE}/e/{self.kv['Seară de stand-up KV']['id']}", locs)
        self.assertTrue(all(loc.startswith(BASE) for loc in locs))   # no external event URLs
        self.assertNotIn(f"{BASE}/brasov/ghid", locs)                # nothing published yet

    def test_admin_token_auth_and_rate_limit(self):
        self.assertEqual(self.get("/admin/articles").status, 401)
        self.assertIn('name="token"', self.get("/admin/articles").text)
        for _ in range(5):
            self.assertEqual(self.post_form("/admin/login", {"token": "wrong-token-wrong-token"}, ip="10.0.0.50").status, 401)
        self.assertEqual(self.post_form("/admin/login", {"token": ADMIN_TOKEN}, ip="10.0.0.50").status, 429)  # locked out
        h = self.login(ip="10.0.0.51")
        self.assertEqual(self.get("/admin/articles", headers=h).status, 200)
        self.assertEqual(self.get("/admin/articles", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"}).status, 200)
        self.assertEqual(self.get("/admin/articles", headers={"Cookie": "kv_admin=9999999999.deadbeef"}).status, 401)
        self.assertEqual(self.post_form("/admin/login", {"token": ADMIN_TOKEN},
                                        headers={"Origin": "https://evil.example"}, ip="10.0.0.52").status, 404)
        self.assertEqual(self.post_form("/admin/login", {"token": ADMIN_TOKEN},
                                        headers={"Sec-Fetch-Site": "cross-site", "Origin": "null"}, ip="10.0.0.52").status, 404)
        # what a real browser sends for this site's own form (Referrer-Policy: no-referrer makes the Origin "null")
        self.assertEqual(self.post_form("/admin/login", {"token": ADMIN_TOKEN},
                                        headers={"Sec-Fetch-Site": "same-origin", "Origin": "null"}, ip="10.0.0.53").status, 303)
        self.now += 9 * 3600   # the session expires
        self.assertEqual(self.get("/admin/articles", headers=h).status, 401)

    def test_a_weak_env_token_is_never_accepted(self):
        # The page now signs in with admin_auth tokens (scope content:write, tests/test_partners.py); the legacy env
        # token still works, but an empty or short one never does.
        for token in ("", "short"):
            app = api.create_app(self.engine, env={"KRONVENUE_ADMIN_TOKEN": token}, base_url=BASE)
            r = call(app, "GET", "/admin/articles")
            self.assertEqual(r.status, 401)
            self.assertIn('name="token"', r.text)
            self.assertIn("content:write", r.text)
            self.assertEqual(call(app, "POST", "/admin/login", raw=b"token=short",
                                  ctype="application/x-www-form-urlencoded").status, 401)
            self.assertEqual(call(app, "GET", "/admin/articles", headers={"Authorization": "Bearer short"}).status, 401)

    def test_ai_intro_is_used_only_when_it_adds_no_facts(self):
        good = {"intro_ro": "Weekend cu teatru, operă și concerte în Brașov.", "intro_en": "A weekend of theatre, opera and concerts in Brașov.",
                "summary_ro": "Lista completă e mai jos.", "summary_en": "The full list is below."}
        fake = FakeClaude(good)
        client = ClaudeClient("sk-test-key", transport=fake)
        reps = {r["template"]: r for r in self.drafts(client)}
        self.assertEqual(reps["weekend"]["intro"], "ai")
        wk = next(a for a in self.store.articles() if a["template"] == "weekend")
        self.assertEqual((wk["intro_source"], wk["intro_ro"]), ("ai", good["intro_ro"]))
        self.assertEqual(wk["status"], "draft")                    # AI or not: a draft until an editor approves
        url, headers, body = fake.requests[0]
        self.assertEqual(url, "https://api.anthropic.com/v1/messages")
        self.assertEqual((headers["anthropic-version"], headers["x-api-key"]), (API_VERSION, "sk-test-key"))
        self.assertEqual(body["model"], "claude-opus-5-5")
        self.assertEqual(body["output_config"]["format"]["type"], "json_schema")
        self.assertFalse(body["output_config"]["format"]["schema"]["additionalProperties"])
        self.assertNotIn("temperature", body)
        self.assertIn("ONLY the facts", body["system"])
        self.assertIn("COPPÉLIA", body["messages"][0]["content"])
        for bad in ({**good, "intro_ro": "Peste 500 de spectatori vin la COPPÉLIA."},      # an invented number
                    {**good, "intro_en": "Book at https://example.com now."},               # a link
                    {**good, "summary_ro": "x" * 900}):                                    # too long
            fake.output = bad
            self.drafts(client)
            wk = next(a for a in self.store.articles() if a["template"] == "weekend")
            self.assertEqual(wk["intro_source"], "template", bad)
        fake.output, fake.stop_reason = good, "refusal"
        self.drafts(client)
        self.assertEqual(next(a for a in self.store.articles() if a["template"] == "weekend")["intro_source"], "template")

    def test_claude_client_is_off_without_a_key(self):
        fake = FakeClaude({"intro_ro": "x"})
        client = ClaudeClient(env={}, transport=fake)
        self.assertFalse(client.enabled)
        self.assertIsNone(client.json_message("s", "u", {"type": "object"}))
        self.drafts(client)
        self.assertEqual(fake.requests, [])
        self.assertTrue(all(a["intro_source"] == "template" for a in self.store.articles()))
        with self.assertLogs("kronvenue.directory.claude", "WARNING"):
            self.assertIsNone(ClaudeClient("k", transport=FakeClaude({}, status=500)).json_message("s", "u", {}))


if __name__ == "__main__":
    unittest.main()
