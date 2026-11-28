"""White-label venue sites (kronvenue/ext_sites.py): API, public pages, SEO, host routing, security.

In-process WSGI only: no server, no network. The DNS check is stubbed through `app.ext_sites.dns_lookup`.
"""
import json
import os
import random
import re
import socket
import sqlite3
import sys
import unittest
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_support import ApiCase, call  # noqa: E402
from kronvenue import api, ext_sites, i18n, whitelabel  # noqa: E402
from kronvenue.engine import Engine  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAYLOADS = ('"><script>alert(1)</script>', "<img src=x onerror=alert(1)>", "'\"&<>", "</script><script>alert(1)</script>",
            "javascript:alert(1)", "<svg/onload=alert(1)>", '" onmouseover="alert(1)', "{{7*7}} ${7*7} %3Cscript%3E")
ALLOWED_TAGS = {"html", "head", "meta", "title", "link", "script", "body", "a", "header", "div", "nav", "main",
                "section", "h1", "h2", "h3", "ul", "li", "p", "time", "strong", "span", "dl", "dt", "dd", "footer", "br"}
ALLOWED_ATTRS = {"lang", "charset", "name", "content", "property", "rel", "href", "hreflang", "type", "class", "id",
                 "tabindex", "aria-label", "aria-labelledby", "data-page", "datetime"}


class Audit(HTMLParser):
    """Everything an attacker could change in a page: tags, attributes, script blocks."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tags, self.attrs, self.scripts, self.links, self._in_script = [], [], [], [], None

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        for k, v in attrs:
            self.attrs.append((tag, k, v))
            if tag == "a" and k == "href":
                self.links.append(v)
        if tag == "script":
            self._in_script = [dict(attrs), ""]

    def handle_endtag(self, tag):
        if tag == "script" and self._in_script is not None:
            self.scripts.append(tuple(self._in_script))
            self._in_script = None

    def handle_data(self, data):
        if self._in_script is not None:
            self._in_script[1] += data


def audit(markup):
    a = Audit()
    a.feed(markup)
    a.close()
    return a


def ld_blocks(markup):
    return [json.loads(m) for m in re.findall(r'<script type="application/ld\+json">(.*?)</script>', markup, re.S)]


def theme_vars(css):
    block = css.rsplit(":root{", 1)[1].split("}", 1)[0]
    return {m.group(1): m.group(2) for m in re.finditer(r"--kv-([a-z-]+):(#[0-9a-f]{6});", block)}


def dns_stub(table, calls=None):
    def lookup(name, rtype):
        if calls is not None:
            calls.append((name, rtype))
        return list(table.get((name, rtype), []))
    return lookup


class SiteCase(ApiCase):
    def setUp(self):
        super().setUp()
        self.sites = self.app.ext_sites
        self.sites.rl["write"] = api.RateLimiter(10 ** 6, 3600)    # tests write a lot; the limit has its own test
        self.sites.rl["domain"] = api.RateLimiter(10 ** 6, 3600)
        self.dns = {}
        self.sites.dns_lookup = lambda name, rtype: list(self.dns.get((name, rtype), []))

    # --- helpers
    def put(self, key, body=None, **kw):
        return self.req("PUT", "/api/venues/me/site", headers={"X-Venue-Key": key}, body=body or {}, **kw)

    def grant_brand(self, key, months=12):
        """Colours, custom domain and hiding the KronVenue mention need the Brand plan (tests/test_whitelabel.py tests
        the plan itself); the sites made here have it, like a venue that bought it."""
        whitelabel.grant(self.engine.db_path, self.engine.authenticate_venue(key), months,
                         on=whitelabel.today(self.clock()))

    def make_site(self, key, slug="club-one", **fields):
        self.grant_brand(key)
        r = self.put(key, dict({"slug": slug, "display_name": "Club One"}, **fields))
        self.assertEqual(r.status, 201, r.text)
        return r.json()

    def get_site(self, key):
        return self.req("GET", "/api/venues/me/site", headers={"X-Venue-Key": key})

    def page(self, slug="club-one", lang=None, **kw):
        return self.req("GET", f"/v/{slug}" + (f"?lang={lang}" if lang else ""), **kw)

    def own_domain(self, key, domain, verified=True):
        h = {"X-Venue-Key": key}
        r = self.req("POST", "/api/venues/me/site/domain", headers=h, body={"domain": domain})
        self.assertIn(r.status, (200, 201), r.text)
        recs = {x["type"]: x for x in r.json().get("records", [])}
        if verified:
            self.dns[(recs["TXT"]["name"], "TXT")] = [recs["TXT"]["value"]]
            v = self.req("POST", "/api/venues/me/site/domain/verify", headers=h)
            self.assertTrue(v.json()["verified"], v.text)
        return r.json()

    def past_event(self, key, title):
        r = self.req("POST", "/api/events", headers={"X-Venue-Key": key}, body={
            "title": title, "starts_at": "2030-03-11T10:00:00+00:00", "capacity": 10, "price_bani": 1000})
        self.assertEqual(r.status, 201, r.text)
        ev = r.json()
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/publish", headers={"X-Venue-Key": key}).status, 200)
        return ev

    def assert_safe(self, markup):
        a = audit(markup)
        self.assertLessEqual(set(a.tags), ALLOWED_TAGS)
        for tag, name, value in a.attrs:
            self.assertIn(name, ALLOWED_ATTRS, f"{tag} has attribute {name}")
        for attrs, data in a.scripts:
            self.assertEqual(attrs, {"type": "application/ld+json"}, "only JSON-LD data blocks, no executable script")
            json.loads(data)
        for href in a.links:
            self.assertRegex(href, r"^(/|\?|#|https://|http://test\.local|mailto:|tel:)", href)
            self.assertNotRegex(href.lower(), r"^\s*(javascript|data|vbscript):")


# =========================================================================== slugs, colours, validation

class Slugs(SiteCase):
    def test_valid_slugs_are_accepted_and_the_page_is_served(self):
        key = self.venue()
        for i, slug in enumerate(("abc", "a1b", "club-one", "a" * 40, "123", "a--b", "x9-9x")):
            r = self.put(key, {"slug": slug, "display_name": "Club"})
            self.assertEqual(r.status, 201 if i == 0 else 200, (slug, r.text))
            self.assertEqual(self.page(slug).status, 200, slug)

    def test_invalid_slugs_are_rejected(self):
        key = self.venue()
        for slug in ("ab", "a" * 41, "Club", "CLUB-ONE", "club_one", "club one", "club.one", "-club", "club-", "clubă",
                     "", None, 5, ["club"], "a/b", "../x", "a%2Fb", "club\n", " club", "club;drop", "аbc"):
            r = self.put(key, {"slug": slug, "display_name": "Club"})
            self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"), repr(slug))
        self.assertEqual(self.get_site(key).status, 404, "nothing was created")

    def test_reserved_words_are_blocked(self):
        key = self.venue()
        for slug in ("admin", "api", "www", "static", "dashboard", "scan", "start", "theme", "sitemap", "docs", "null",
                     "kronvenue", "my-kronvenue", "kronvenue-club", "support", "login", "pos", "tickets"):
            r = self.put(key, {"slug": slug, "display_name": "Club"})
            self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"), slug)

    def test_slug_is_required_to_create_and_can_be_kept_or_changed_afterwards(self):
        key = self.venue()
        self.assertEqual(self.put(key, {"display_name": "Club"}).status, 400)
        self.make_site(key, "first-slug")
        self.assertEqual(self.put(key, {"accent": "#112233"}).status, 200)              # slug kept
        self.assertEqual(self.put(key, {"slug": "first-slug"}).status, 200)             # own slug again
        self.assertEqual(self.put(key, {"slug": "second-slug"}).json()["slug"], "second-slug")
        self.assertEqual(self.page("first-slug").status, 404)
        self.assertEqual(self.page("second-slug").status, 200)

    def test_two_venues_cannot_share_a_slug(self):
        a, b = self.venue(), self.venue()
        self.make_site(a, "taken-name")
        r = self.put(b, {"slug": "taken-name", "display_name": "Other"})
        self.assertEqual((r.status, r.json()["error"]), (409, "slug_taken"))
        self.assertEqual(self.get_site(b).status, 404, "the failed create left nothing behind")

    def test_only_valid_slugs_route(self):
        key = self.venue()
        self.make_site(key, "club-one")
        self.assertEqual(self.page("club-one").status, 200)
        self.assertEqual(self.req("GET", "/v/club-one/").status, 200)
        for path in ("/v/CLUB-ONE", "/v/ab", "/v/club-one/extra", "/v/", "/v", "/v/club_one", "/v/../etc"):
            self.assertEqual(self.req("GET", path).status, 404, path)
        self.assertEqual(self.page("nobody-here").status, 404)


class Validation(SiteCase):
    def setUp(self):
        super().setUp()
        self.key = self.venue()
        self.make_site(self.key)

    def bad(self, **fields):
        r = self.put(self.key, fields)
        self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"), (fields, r.text))
        return r

    def test_colours_are_strict_and_stored_lowercase(self):
        r = self.put(self.key, {"accent": "#AaBbCc", "background": "#FFEEDD"})
        self.assertEqual((r.status, r.json()["accent"], r.json()["background"]), (200, "#aabbcc", "#ffeedd"))
        for bad in ("red", "#abc", "#12345g", "#1234567", "1e252b", "rgb(0,0,0)", "#fff;}body{display:none",
                    "url(javascript:1)", "#00f5ad ", "#00f5ad\n", " #00f5ad", None, 123, ["#000000"], "#ＡＡＡＡＡＡ"):
            self.bad(accent=bad)
            self.bad(background=bad)
        self.assertEqual(self.get_site(self.key).json()["accent"], "#aabbcc")

    def test_defaults_are_the_kronvenue_colours_and_the_venue_name(self):
        key = self.venue()
        r = self.put(key, {"slug": "defaults-1"})
        self.assertEqual(r.status, 201)
        s = r.json()
        self.assertEqual((s["accent"], s["background"], s["display_name"]), ("#ffb23e", "#211a14", "Club QA"))
        self.assertIs(s["hide_kronvenue_branding"], False)

    def test_social_urls_are_https_and_on_the_right_site(self):
        for field, good in (("instagram_url", "https://www.instagram.com/club_x/"), ("facebook_url", "https://fb.me/club")):
            bad_urls = ("http://instagram.com/x", "javascript:alert(1)", "//instagram.com/x", "data:text/html,x",
                        "ftp://instagram.com/x", "https://evil.com/instagram.com", "https://instagram.com.evil.com/x",
                        "https://user:pw@instagram.com/x", "https://instagram.com@evil.com/", "https://instagram.com\\@evil.com",
                        "https://instagram.com/x y", 'https://instagram.com/"onmouseover="x', "https://instagram.com/<x>",
                        "https://instagram.com:8443/x", "https://instagram.com/" + "a" * 300, "https://instagram.com./x",
                        "https://facebook.com/x" if field == "instagram_url" else "https://instagram.com/x", 5, ["https://x"])
            for bad in bad_urls:
                self.bad(**{field: bad})
            r = self.put(self.key, {"contact": {field: good}})
            self.assertEqual(r.json()["contact"][field], good)
        r = self.put(self.key, {"contact": {"instagram_url": "HTTPS://WWW.INSTAGRAM.COM/Club?x=1#top"}})
        self.assertEqual(r.json()["contact"]["instagram_url"], "https://www.instagram.com/Club?x=1#top")
        r = self.put(self.key, {"instagram_url": "", "facebook_url": None})
        self.assertEqual((r.json()["contact"]["instagram_url"], r.json()["contact"]["facebook_url"]), (None, None))

    def test_email_and_phone(self):
        for bad in ("a@b", "a b@c.ro", "a@b.ro?cc=x@y.ro", "x?cc=y@z.ro", "<a>@b.ro", "a@b.ro\nBcc: x@y.ro", "a,b@c.ro",
                    "@b.ro", "a@@b.ro", "a" * 70 + "@b.ro", 5, "mailto:a@b.ro"):
            self.bad(contact_email=bad)
        for bad in ("abc", "12", "+40 (722) <b>", "javascript:1", "1" * 30, "+", "12-34", 5, "0722 123 456; rm"):
            self.bad(contact_phone=bad)
        r = self.put(self.key, {"contact": {"email": "a.b+c@sub.club.ro", "phone": "(0268) 123 456"}}).json()
        self.assertEqual((r["contact"]["email"], r["contact"]["phone"]), ("a.b+c@sub.club.ro", "(0268) 123 456"))
        self.assertEqual(self.put(self.key, {"contact_phone": "+40 722 123 456"}).status, 200)

    def test_text_lengths_are_bounded(self):
        limits = {"display_name": 80, "logo_text": 40, "tagline_ro": 140, "tagline_en": 140, "about_ro": 2000,
                  "about_en": 2000}
        for field, n in limits.items():
            self.assertEqual(self.put(self.key, {field: "x" * n}).status, 200, field)
            self.bad(**{field: "x" * (n + 1)})
            self.bad(**{field: 12345})
            self.bad(**{field: ["x"]})

    def test_control_and_invisible_characters_are_rejected(self):
        for bad in ("a\x00b", "a\x07b", "a‮b", "a⁦b", "a​b", "a﻿b", "a\ud800b", "a\x7fb", "a\x85\x9fb"[1:]):
            for field in ("display_name", "logo_text", "tagline_en", "about_ro"):
                self.bad(**{field: bad})

    def test_whitespace_is_tidied(self):
        s = self.put(self.key, {"display_name": "  Club \t  One\n ", "about_ro": "Line1\r\nLine2\n\n\n\nPara2  \n"}).json()
        self.assertEqual(s["display_name"], "Club One")
        self.assertEqual(s["about"]["ro"], "Line1\nLine2\n\nPara2")
        self.bad(display_name="   ")
        self.bad(display_name="")
        self.bad(display_name=None)

    def test_unknown_and_protected_fields_are_rejected(self):
        for body in ({"custom_domain": "evil.ro"}, {"domain_verified": True}, {"domain_token": "x"}, {"venue_id": "x"},
                     {"created_at": "2000-01-01"}, {"foo": 1}, {"contact": {"fax": "1"}}, {"tagline": {"fr": "x"}},
                     {"tagline": "text"}, {"contact": [1]}, {"hide_kronvenue_branding": "yes"},
                     {"hide_kronvenue_branding": 1}, {"theme": {}}):
            r = self.put(self.key, body)
            self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"), body)
        s = self.get_site(self.key).json()
        self.assertEqual((s["custom_domain"], s["domain_verified"]), (None, False))

    def test_partial_update_keeps_other_fields_and_null_clears_optional_ones(self):
        self.put(self.key, {"tagline": {"ro": "Salut", "en": "Hi"}, "logo_text": "LOGO"})
        s = self.put(self.key, {"accent": "#123456"}).json()
        self.assertEqual((s["tagline"], s["logo_text"], s["display_name"]), ({"ro": "Salut", "en": "Hi"}, "LOGO", "Club One"))
        s = self.put(self.key, {"tagline": {"en": None}, "logo_text": ""}).json()
        self.assertEqual((s["tagline"], s["logo_text"]), ({"ro": "Salut", "en": None}, None))
        s = self.put(self.key, {"tagline_en": "Hello", "hide_kronvenue_branding": True}).json()   # flat names work too
        self.assertEqual((s["tagline"]["en"], s["hide_kronvenue_branding"]), ("Hello", True))

    def test_request_shape_and_authentication(self):
        h = {"X-Venue-Key": self.key}
        r = self.req("PUT", "/api/venues/me/site", headers=h, raw=b"not json", ctype="application/json")
        self.assertEqual((r.status, r.json()["error"]), (400, "bad_json"))
        r = self.req("PUT", "/api/venues/me/site", headers=h, raw=b"[1]", ctype="application/json")
        self.assertEqual(r.status, 400)
        r = self.req("PUT", "/api/venues/me/site", headers=h, raw=b"{}", ctype="text/plain")
        self.assertEqual(r.status, 415)
        self.assertEqual(self.req("PUT", "/api/venues/me/site", body={}).status, 401)
        self.assertEqual(self.req("PUT", "/api/venues/me/site", headers={"X-Venue-Key": "kv_wrong"}, body={}).status, 401)

    def test_writes_are_rate_limited_per_venue(self):
        self.sites.rl["write"] = api.RateLimiter(3, 3600)
        for _ in range(3):
            self.assertEqual(self.put(self.key, {"accent": "#112233"}).status, 200)
        r = self.put(self.key, {"accent": "#112233"})
        self.assertEqual((r.status, r.json()["error"]), (429, "rate_limited"))
        self.assertEqual(self.put(self.venue(), {"slug": "other-one", "display_name": "O"}).status, 201)


# =========================================================================== colour maths and the generated theme

class ContrastMaths(unittest.TestCase):
    def test_known_ratios(self):
        self.assertAlmostEqual(ext_sites.contrast_ratio("#000000", "#ffffff"), 21.0, places=2)
        self.assertAlmostEqual(ext_sites.contrast_ratio("#336699", "#336699"), 1.0, places=3)
        self.assertLess(ext_sites.contrast_ratio("#777777", "#ffffff"), 4.5)      # the classic AA boundary
        self.assertGreaterEqual(ext_sites.contrast_ratio("#767676", "#ffffff"), 4.5)
        self.assertAlmostEqual(ext_sites.contrast_ratio("#ff0000", "#ffffff"), 3.998, places=2)

    def colours(self):
        rnd = random.Random(20260101)
        fixed = ["#000000", "#ffffff", "#767676", "#777777", "#808080", "#1e252b", "#00f5ad", "#ff0000", "#00ff00",
                 "#0000ff", "#ffff00", "#ff00ff", "#00ffff", "#757575", "#949494", "#595959", "#fdf6e3", "#002b36"]
        return fixed + ["#%06x" % rnd.randrange(1 << 24) for _ in range(250)]

    def test_readable_text_always_reaches_aa(self):
        for bg in self.colours():
            fg = ext_sites.readable_text(bg)
            self.assertGreaterEqual(ext_sites.contrast_ratio(fg, bg), 4.5, (bg, fg))

    def test_every_pair_of_the_generated_palette_reaches_aa(self):
        cs = self.colours()
        rnd = random.Random(7)
        pairs = [(rnd.choice(cs), rnd.choice(cs)) for _ in range(500)] + [(c, c) for c in cs[:30]]
        for bg, accent in pairs:
            t = ext_sites.compute_theme(bg, accent)
            r = ext_sites.contrast_ratio
            for name in ("fg", "muted", "link", "focus"):
                self.assertGreaterEqual(r(t[name], t["bg"]), 4.5, (bg, accent, name))
                self.assertGreaterEqual(r(t[name], t["surface"]), 4.5, (bg, accent, name, "on cards"))
            self.assertGreaterEqual(r(t["on_accent"], t["accent"]), 4.5, (bg, accent, "button text"))
            self.assertGreaterEqual(r(t["edge"], t["bg"]), 3.0, (bg, accent, "button edge"))
            self.assertGreaterEqual(r(t["edge"], t["surface"]), 3.0, (bg, accent, "button edge on cards"))
            for v in t.values():
                if isinstance(v, str) and v.startswith("#"):
                    self.assertRegex(v, r"^#[0-9a-f]{6}$")

    def test_a_readable_accent_is_kept_and_an_unreadable_one_is_adjusted(self):
        t = ext_sites.compute_theme("#1e252b", "#00f5ad")
        self.assertEqual((t["link"], t["link_adjusted"], t["edge"]), ("#00f5ad", False, "#00f5ad"))
        t = ext_sites.compute_theme("#1e252b", "#1e252b")        # accent invisible on the background
        self.assertTrue(t["link_adjusted"])
        self.assertNotEqual(t["link"], "#1e252b")
        self.assertEqual(t["edge"], t["fg"])
        t = ext_sites.compute_theme("#ffffff", "#ffff00")        # yellow on white: unreadable as a link
        self.assertTrue(t["link_adjusted"])
        self.assertGreaterEqual(ext_sites.contrast_ratio(t["link"], "#ffffff"), 4.5)
        self.assertGreaterEqual(ext_sites.contrast_ratio(t["on_accent"], "#ffff00"), 4.5)

    def test_host_and_domain_helpers(self):
        norm = ext_sites.normalise_host_header
        self.assertEqual(norm("Tickets.Club-A.RO"), "tickets.club-a.ro")
        self.assertEqual(norm("tickets.club-a.ro:8443"), "tickets.club-a.ro")
        self.assertEqual(norm("tickets.club-a.ro."), "tickets.club-a.ro")
        self.assertEqual(norm(" tickets.club-a.ro "), "tickets.club-a.ro")
        self.assertEqual(norm("tickets.club-a.ro:"), "tickets.club-a.ro")
        for bad in (None, "", "localhost", "127.0.0.1", "127.0.0.1:8000", "[::1]", "[::1]:80", "a.ro:80:90", "a.ro:99999",
                    "a.ro:x", "a.ro@evil.com", "evil.com@a.ro", "a.ro, evil.com", "a.ro/x", "a b.ro", "a..ro", "-a.ro",
                    "a_b.ro", "a.ro\r\nX: y", "x" * 400 + ".ro", "bă.ro", "a.123"):
            self.assertIsNone(norm(bad), repr(bad))


class ThemeCss(SiteCase):
    def css_of(self, slug="club-one"):
        r = self.req("GET", f"/v/{slug}/theme.css")
        self.assertEqual(r.status, 200)
        self.assertTrue(r.headers["content-type"].startswith("text/css"))
        return r.text

    def test_the_served_theme_is_readable_for_awkward_venue_colours(self):
        for i, (bg, accent) in enumerate((("#ffffff", "#ffff00"), ("#767676", "#777777"), ("#1e252b", "#1e252b"),
                                          ("#000000", "#000000"), ("#ff0000", "#00ff00"), ("#fdf6e3", "#b58900"))):
            key = self.venue()
            self.make_site(key, f"colours-{i}", background=bg, accent=accent)
            v = theme_vars(self.css_of(f"colours-{i}"))
            r = ext_sites.contrast_ratio
            self.assertEqual((v["bg"], v["accent"]), (bg, accent))
            for name in ("fg", "muted", "link", "focus"):
                self.assertGreaterEqual(r(v[name], v["bg"]), 4.5, (bg, accent, name))
                self.assertGreaterEqual(r(v[name], v["surface"]), 4.5, (bg, accent, name))
            self.assertGreaterEqual(r(v["on-accent"], v["accent"]), 4.5)

    def test_api_reports_the_adjusted_colours(self):
        key = self.venue()
        s = self.make_site(key, "same-colour", background="#1e252b", accent="#1e252b")
        self.assertIs(s["theme"]["link_adjusted"], True)
        self.assertGreaterEqual(s["theme"]["contrast"]["link"], 4.5)
        self.assertGreaterEqual(s["theme"]["contrast"]["text"], 4.5)
        self.assertGreaterEqual(s["theme"]["contrast"]["button_text"], 4.5)
        self.assertEqual(theme_vars(self.css_of("same-colour"))["link"], s["theme"]["link"])

    def test_css_holds_only_validated_values_and_no_user_text(self):
        key = self.venue()
        self.make_site(key, display_name=PAYLOADS[0], tagline={"ro": PAYLOADS[1], "en": PAYLOADS[2]})
        css = self.css_of()
        for p in PAYLOADS:
            self.assertNotIn(p, css)
        self.assertNotRegex(css, r"@import|url\(|expression\(|javascript:")
        self.assertEqual(len(theme_vars(css)), 10)

    def test_a_damaged_row_never_puts_text_into_the_css(self):
        key = self.venue()
        self.make_site(key)
        with sqlite3.connect(self.engine.db_path) as c:
            c.execute("UPDATE venue_sites SET accent = ?, background = ?", ("red;}body{display:none", "url(x)"))
        v = theme_vars(self.css_of())
        self.assertEqual((v["accent"], v["bg"]), ("#ffb23e", "#211a14"))
        self.assertEqual(self.page().status, 200)


# =========================================================================== what is shown: public events only

class Visibility(SiteCase):
    def setUp(self):
        super().setUp()
        self.a, self.b = self.venue(), self.venue()
        self.make_site(self.a, "club-a", display_name="Club A")
        self.make_site(self.b, "club-b", display_name="Club B")
        self.pub = self.event(self.a, "ZZPUBLIC Alpha", price=3000)
        self.priv = self.event(self.a, "ZZPRIVATE Bravo", vis="private")
        self.priv_draft = self.event(self.a, "ZZPRIVDRAFT Charlie", vis="private", publish=False)
        self.draft = self.event(self.a, "ZZDRAFT Delta", publish=False)
        self.past = self.past_event(self.a, "ZZPAST Echo")
        self.other = self.event(self.b, "ZZOTHERVENUE Foxtrot")
        self.clock.t += 3 * 86400    # the past event has now started; the others are in June
        self.hidden = [self.priv, self.priv_draft, self.draft, self.past, self.other]

    def surfaces(self, slug="club-a"):
        out = {}
        for lang in ("ro", "en"):
            out[f"page-{lang}"] = self.req("GET", f"/v/{slug}?lang={lang}").text
        out["sitemap"] = self.req("GET", f"/v/{slug}/sitemap.xml").text
        out["theme"] = self.req("GET", f"/v/{slug}/theme.css").text
        out["api"] = self.get_site(self.a if slug == "club-a" else self.b).text
        return out

    def test_only_public_published_future_events_of_this_venue_appear_anywhere(self):
        for name, text in self.surfaces().items():
            for ev in self.hidden:
                self.assertNotIn(ev["title"], text, f"{ev['title']} leaked into {name}")
                self.assertNotIn(ev["id"], text, f"{ev['title']} id leaked into {name}")
            self.assertNotIn(self.priv["invite_token"], text, name)
        page = self.page("club-a").text
        self.assertIn("ZZPUBLIC Alpha", page)
        self.assertIn(f"/e/{self.pub['id']}", page)

    def test_json_ld_and_sitemap_list_exactly_the_public_events(self):
        page = self.page("club-a").text
        blocks = ld_blocks(page)
        self.assertEqual([b["name"] for b in blocks], ["ZZPUBLIC Alpha"])
        urls = [u.find("{http://www.sitemaps.org/schemas/sitemap/0.9}loc").text
                for u in ET.fromstring(self.req("GET", "/v/club-a/sitemap.xml").body)]
        self.assertEqual(urls, ["http://test.local/v/club-a", f"http://test.local/e/{self.pub['id']}"])

    def test_other_venues_site_shows_only_its_own_events(self):
        page = self.page("club-b").text
        self.assertIn("ZZOTHERVENUE Foxtrot", page)
        self.assertNotIn("ZZPUBLIC", page)
        self.assertNotIn(self.pub["id"], self.req("GET", "/v/club-b/sitemap.xml").text)

    def test_custom_domain_page_has_the_same_filter(self):
        self.own_domain(self.a, "tickets.club-a.ro")
        for path in ("/", "/sitemap.xml"):
            text = self.req("GET", path, headers={"Host": "tickets.club-a.ro"}).text
            for ev in self.hidden:
                self.assertNotIn(ev["title"], text)
                self.assertNotIn(ev["id"], text)
        self.assertIn("ZZPUBLIC Alpha", self.req("GET", "/", headers={"Host": "tickets.club-a.ro"}).text)

    def test_a_published_event_that_becomes_private_data_never_leaks_through_errors(self):
        r = self.req("GET", f"/v/club-a?x={self.priv['id']}")
        self.assertNotIn(self.priv["title"], r.text)
        self.assertEqual(self.req("GET", f"/v/{self.priv['id']}").status, 404)

    def test_events_started_by_now_disappear_and_sold_out_ones_are_marked(self):
        free = self.event(self.a, "ZZFREE Golf", capacity=1, price=0)
        self.assertEqual(self.checkout(free).status, 200)
        page = self.page("club-a", "en").text
        self.assertIn("ZZFREE Golf", page)
        self.assertIn("Sold out", page)
        self.assertNotIn(f'href="/e/{free["id"]}">Buy tickets', page)
        offers = {b["name"]: b["offers"]["availability"] for b in ld_blocks(page)}
        self.assertEqual(offers["ZZFREE Golf"], "https://schema.org/SoldOut")
        self.assertEqual(offers["ZZPUBLIC Alpha"], "https://schema.org/InStock")
        self.clock.t += 120 * 86400    # June 2030 has passed
        self.assertNotIn("ZZPUBLIC", self.page("club-a").text)
        self.assertIn("<urlset", self.req("GET", "/v/club-a/sitemap.xml").text)
        self.assertNotIn("/e/", self.req("GET", "/v/club-a/sitemap.xml").text)

    def test_empty_list_has_a_message(self):
        key = self.venue()
        self.make_site(key, "empty-one")
        self.assertIn(i18n.RO["site.events_none"], self.page("empty-one", "ro").text)
        self.assertIn(i18n.EN["site.events_none"], self.page("empty-one", "en").text)


# =========================================================================== host based routing

class HostRouting(SiteCase):
    def setUp(self):
        super().setUp()
        self.a, self.b = self.venue(), self.venue()
        self.make_site(self.a, "club-a", display_name="Club A", logo_text="LOGO-A")
        self.make_site(self.b, "club-b", display_name="Club B")
        self.event(self.a, "ZZALPHA", price=3000)
        self.own_domain(self.a, "tickets.club-a.ro")

    def home(self, host=None, path="/", extra=None):
        headers = dict(extra or {})
        if host is not None:
            headers["Host"] = host
        return self.req("GET", path, headers=headers or None)

    def is_site(self, r):
        return 'data-page="site"' in r.text

    def is_landing(self, r):
        return r.status == 200 and 'data-page="landing"' in r.text

    def test_verified_domain_serves_the_site_at_the_root(self):
        r = self.home("tickets.club-a.ro")
        self.assertEqual(r.status, 200)
        self.assertTrue(self.is_site(r))
        self.assertIn("ZZALPHA", r.text)
        self.assertIn("LOGO-A", r.text)
        self.assertEqual(r.text, self.page("club-a").text.replace('href="/e/', 'href="http://test.local/e/')
                         .replace("http://test.local/v/club-a", "http://tickets.club-a.ro/")
                         .replace('class="brand" href="/v/club-a"', 'class="brand" href="/"'))

    def test_host_matching_is_exact_after_case_port_and_dot_normalisation(self):
        for host in ("tickets.club-a.ro", "TICKETS.Club-A.RO", "tickets.club-a.ro:8443", "tickets.club-a.ro:80",
                     "tickets.club-a.ro.", "Tickets.Club-A.Ro.:8080", " tickets.club-a.ro "):
            self.assertTrue(self.is_site(self.home(host)), host)
        for host in ("club-a.ro", "www.tickets.club-a.ro", "x.tickets.club-a.ro", "tickets.club-a.ro.evil.com",
                     "evil-tickets.club-a.ro", "tickets.club-a.com", "tickets.club-b.ro", "ickets.club-a.ro",
                     "tickets.club-a.ro:80:90", "tickets.club-a.ro@evil.com", "evil.com@tickets.club-a.ro",
                     "tickets.club-a.ro, evil.com", "tickets.club-a.ro/x", "tickets.club-a.ro\t.evil", "tickets.club-a.ro..",
                     "[::1]", "127.0.0.1", "localhost", "", "test.local", "TEST.LOCAL:8000", "sub.test.local"):
            self.assertTrue(self.is_landing(self.home(host)), f"{host!r} must keep the normal landing page")
        self.assertTrue(self.is_landing(self.home(None)), "no Host header")

    def test_an_unverified_domain_is_ignored(self):
        h = {"X-Venue-Key": self.b}
        self.req("POST", "/api/venues/me/site/domain", headers=h, body={"domain": "tickets.club-b.ro"})
        self.assertTrue(self.is_landing(self.home("tickets.club-b.ro")))
        self.assertTrue(self.is_landing(self.home("tickets.club-b.ro", "/")))
        self.assertEqual(self.home("tickets.club-b.ro", "/sitemap.xml").status, 404)
        # and a verified one stops working the moment it is released
        self.assertEqual(self.req("DELETE", "/api/venues/me/site/domain", headers={"X-Venue-Key": self.a}).status, 200)
        self.assertTrue(self.is_landing(self.home("tickets.club-a.ro")))
        # direct database edit to unverified: same result
        self.own_domain(self.a, "tickets.club-a.ro")
        self.assertTrue(self.is_site(self.home("tickets.club-a.ro")))
        with sqlite3.connect(self.engine.db_path) as c:
            c.execute("UPDATE venue_sites SET domain_verified = 0 WHERE custom_domain = 'tickets.club-a.ro'")
        self.assertTrue(self.is_landing(self.home("tickets.club-a.ro")))

    def test_canonical_and_links_point_at_the_right_hosts(self):
        r = self.home("tickets.club-a.ro")
        self.assertIn('<link rel="canonical" href="http://tickets.club-a.ro/">', r.text)
        self.assertIn('href="http://test.local/e/', r.text, "checkout stays on the main app")
        self.assertNotIn('href="/e/', r.text)
        en = self.home("tickets.club-a.ro", "/?lang=en")
        self.assertIn('<link rel="canonical" href="http://tickets.club-a.ro/?lang=en">', en.text)
        self.assertIn('href="/v/club-a/theme.css?v=', r.text)
        self.assertEqual(self.home("tickets.club-a.ro", "/v/club-a/theme.css").status, 200)
        # the main-host page of a venue with a verified domain names the domain as canonical
        self.assertIn('<link rel="canonical" href="http://tickets.club-a.ro/">', self.page("club-a").text)
        # an unverified domain never becomes canonical
        self.assertIn('<link rel="canonical" href="http://test.local/v/club-b">', self.page("club-b").text)

    def test_language_works_on_the_custom_domain(self):
        self.assertIn('<html lang="en">', self.home("tickets.club-a.ro", "/?lang=en").text)
        self.assertIn('<html lang="ro">', self.home("tickets.club-a.ro").text)
        en = self.home("tickets.club-a.ro", extra={"Accept-Language": "en"})
        self.assertIn("Tickets by KronVenue", en.text)
        self.assertIn("Host", en.headers["vary"])

    def test_robots_and_sitemap_follow_the_host(self):
        robots = self.home("tickets.club-a.ro", "/robots.txt")
        self.assertIn("Sitemap: http://tickets.club-a.ro/sitemap.xml", robots.text)
        self.assertIn("Disallow: /api/", robots.text)
        main = self.home("test.local", "/robots.txt")
        self.assertIn("Disallow: /api/", main.text)
        self.assertNotIn("Sitemap", main.text)
        sm = self.home("tickets.club-a.ro", "/sitemap.xml")
        self.assertEqual(sm.status, 200)
        locs = [e.text for e in ET.fromstring(sm.body).iter("{http://www.sitemaps.org/schemas/sitemap/0.9}loc")]
        self.assertEqual(locs, ["http://tickets.club-a.ro/"], "a sitemap lists only addresses of its own host")
        self.assertEqual(self.home("other.example.ro", "/sitemap.xml").status, 404)
        self.assertEqual(self.req("GET", "/sitemap.xml").status, 404)

    def test_ordinary_routes_are_untouched_on_a_custom_domain(self):
        self.assertEqual(self.home("tickets.club-a.ro", "/healthz").status, 200)
        self.assertEqual(self.home("tickets.club-a.ro", "/start").status, 200)
        self.assertEqual(self.home("tickets.club-a.ro", "/nope").status, 404)
        self.assertEqual(self.home("tickets.club-a.ro", "/api/public/events").status, 200)
        self.assertEqual(self.req("HEAD", "/", headers={"Host": "tickets.club-a.ro"}).body, b"")

    def test_idn_domains_are_stored_as_punycode(self):
        key = self.venue()
        self.make_site(key, "idn-club")
        d = self.own_domain(key, "Bilete.BĂCĂNIE.ro")
        puny = "bilete.băcănie.ro".encode("idna").decode()
        self.assertEqual(d["domain"], puny)
        self.assertTrue(self.is_site(self.home(puny)))
        self.assertTrue(self.is_landing(self.home("bilete.băcănie.ro")), "non-ASCII Host headers never match")

    def test_hostile_host_header_is_never_echoed(self):
        r = self.home('"><script>alert(1)</script>.ro')
        self.assertTrue(self.is_landing(r))
        self.assertNotIn("alert(1)", r.text)


# =========================================================================== custom domain requests and verification

class Domains(SiteCase):
    def setUp(self):
        super().setUp()
        self.key = self.venue()
        self.make_site(self.key, "dom-club")
        self.h = {"X-Venue-Key": self.key}

    def request(self, domain, key=None):
        return self.req("POST", "/api/venues/me/site/domain", headers={"X-Venue-Key": key or self.key},
                        body={"domain": domain})

    def verify(self, key=None):
        return self.req("POST", "/api/venues/me/site/domain/verify", headers={"X-Venue-Key": key or self.key})

    def test_request_returns_the_cname_and_txt_records(self):
        r = self.request("Tickets.Club-One.ro")
        self.assertEqual(r.status, 201)
        d = r.json()
        self.assertEqual((d["domain"], d["verified"]), ("tickets.club-one.ro", False))
        cname, txt = d["records"]
        self.assertEqual((cname["type"], cname["name"], cname["value"]), ("CNAME", "tickets.club-one.ro", "test.local"))
        self.assertEqual((txt["type"], txt["name"]), ("TXT", "_kronvenue-challenge.tickets.club-one.ro"))
        self.assertRegex(txt["value"], r"^kronvenue-site-verification=[0-9a-f]{32}$")
        again = self.request("tickets.club-one.ro")
        self.assertEqual((again.status, again.json()["records"][1]["value"]), (200, txt["value"]), "same request, same token")
        site = self.get_site(self.key).json()
        self.assertEqual((site["custom_domain"], site["domain_verified"]), ("tickets.club-one.ro", False))
        self.assertEqual(site["dns_records"][1]["value"], txt["value"])

    def test_invalid_or_reserved_domains_are_rejected(self):
        for bad in ("http://x.ro", "x.ro/path", "x.ro:8080", "localhost", "127.0.0.1", "a_b.ro", "-x.ro", "x..ro", "x",
                    "test.local", "sub.test.local", "foo.localhost", "evil.local", "box.internal", " ", "", 123, None,
                    "ex ample.ro", "a@b.ro", ["x.ro"], "x.ro?a=1", "x" * 70 + ".ro", "a.b.c.d." + "e" * 250 + ".ro"):
            r = self.request(bad)
            self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"), repr(bad))
        r = self.req("POST", "/api/venues/me/site/domain", headers=self.h, body={"domain": "x.ro", "venue_id": "1"})
        self.assertEqual(r.status, 400)
        self.assertEqual(self.get_site(self.key).json()["custom_domain"], None)

    def test_a_site_is_needed_first(self):
        other = self.venue()
        r = self.request("x.club.ro", key=other)
        self.assertEqual((r.status, r.json()["error"]), (404, "not_found"))
        self.assertEqual(self.verify(key=other).status, 404)
        self.assertEqual(self.req("DELETE", "/api/venues/me/site/domain", headers={"X-Venue-Key": other}).status, 404)

    def test_verify_before_any_request_is_a_conflict(self):
        r = self.verify()
        self.assertEqual((r.status, r.json()["error"]), (409, "no_domain"))

    def test_default_check_makes_no_network_lookup_and_verifies_nothing(self):
        fresh = Engine(os.path.join(self._tmp.name, "other.db"), b"another-secret", clock=self.clock)
        self.addCleanup(fresh.close)
        app = api.create_app(fresh, env={"KRONVENUE_ENV": "test"}, base_url="http://test.local")
        self.assertIs(app.ext_sites.dns_lookup, ext_sites.no_network_dns_lookup)
        self.assertEqual(ext_sites.no_network_dns_lookup("_kronvenue-challenge.x.ro", "TXT"), [])
        # the whole flow with the default lookup, with every network entry point booby-trapped
        made = call(app, "POST", "/api/venues", body={"owner_email": "x@example.ro"}).json()
        key = made["api_key"]
        h = {"X-Venue-Key": key}
        whitelabel.grant(fresh.db_path, made["venue_id"], 1, on=whitelabel.today(self.clock()))   # domains: Brand plan
        with mock.patch.object(socket, "socket", side_effect=AssertionError("network used")), \
                mock.patch.object(socket, "getaddrinfo", side_effect=AssertionError("network used")), \
                mock.patch.object(socket, "gethostbyname", side_effect=AssertionError("network used")):
            self.assertEqual(call(app, "PUT", "/api/venues/me/site", headers=h,
                                  body={"slug": "no-net", "display_name": "N"}).status, 201)
            self.assertEqual(call(app, "POST", "/api/venues/me/site/domain", headers=h, body={"domain": "n.club.ro"}).status, 201)
            r = call(app, "POST", "/api/venues/me/site/domain/verify", headers=h)
        self.assertEqual((r.status, r.json()["verified"], r.json()["reason"]), (200, False, "txt_not_found"))
        self.assertEqual(call(app, "GET", "/", headers={"Host": "n.club.ro"}).text.count('data-page="site"'), 0)

    def test_verification_needs_the_exact_token_in_the_txt_record(self):
        d = self.request("tickets.dom-club.ro").json()
        txt_name, token = d["records"][1]["name"], d["records"][1]["value"]
        calls = []
        self.sites.dns_lookup = dns_stub({}, calls)
        r = self.verify()
        self.assertEqual((r.json()["verified"], r.json()["reason"]), (False, "txt_not_found"))
        self.assertEqual(sorted(calls), sorted([(txt_name, "TXT"), ("tickets.dom-club.ro", "CNAME")]))
        for wrong in (token[:-1], token + "0", token.upper(), "kronvenue-site-verification=", "", "x" + token, " ",
                      token.replace("=", ": "), "other-prefix=" + token.split("=")[1]):
            self.sites.dns_lookup = dns_stub({(txt_name, "TXT"): [wrong]})
            self.assertFalse(self.verify().json()["verified"], wrong)
        self.sites.dns_lookup = dns_stub({("tickets.dom-club.ro", "TXT"): [token]})   # right value, wrong name
        self.assertFalse(self.verify().json()["verified"])
        self.assertFalse(self.get_site(self.key).json()["domain_verified"])

    def test_txt_formats_quotes_and_split_chunks_are_understood(self):
        d = self.request("tickets.dom-club.ro").json()
        name, token = d["records"][1]["name"], d["records"][1]["value"]
        prefix, rest = token.split("=")
        for variant in (f'"{token}"', f'"{prefix}=" "{rest}"', f"  {token}  ", [f"junk", token]):
            self.sites.dns_lookup = dns_stub({(name, "TXT"): variant if isinstance(variant, list) else [variant]})
            r = self.verify()
            self.assertTrue(r.json()["verified"], variant)
            with sqlite3.connect(self.engine.db_path) as c:
                c.execute("UPDATE venue_sites SET domain_verified = 0")

    def test_success_marks_the_domain_verified_and_routes_the_host(self):
        d = self.request("tickets.dom-club.ro").json()
        self.dns[(d["records"][1]["name"], "TXT")] = [d["records"][1]["value"]]
        self.dns[("tickets.dom-club.ro", "CNAME")] = ["TEST.local."]
        r = self.verify()
        self.assertEqual((r.status, r.json()["verified"], r.json()["cname_ok"]), (200, True, True))
        site = self.get_site(self.key).json()
        self.assertEqual((site["domain_verified"], site["domain_url"]), (True, "http://tickets.dom-club.ro/"))
        self.assertNotIn("dns_records", site)
        self.assertIn('data-page="site"', self.req("GET", "/", headers={"Host": "tickets.dom-club.ro"}).text)
        self.assertTrue(self.verify().json()["verified"], "verifying twice is harmless")

    def test_resolver_failures_and_garbage_are_not_server_errors(self):
        self.request("tickets.dom-club.ro")

        def boom(name, rtype):
            raise OSError("resolver down")
        self.sites.dns_lookup = boom
        with self.assertLogs("kronvenue.sites", level="WARNING") as logs:
            r = self.verify()
        self.assertEqual((r.status, r.json()["verified"], r.json()["reason"]), (200, False, "lookup_failed"))
        self.assertEqual(logs.output, ["WARNING:kronvenue.sites:dns lookup failed: OSError"], "type only, no details")
        for garbage in (None, 5, {"a": 1}, [1, None, {}], "no-token", ["x" * 5000]):
            self.sites.dns_lookup = lambda name, rtype, g=garbage: g
            r = self.verify()
            self.assertEqual((r.status, r.json()["verified"]), (200, False), repr(garbage))

    def test_a_claim_nobody_verified_can_be_displaced_but_a_verified_one_cannot(self):
        other = self.venue()
        self.make_site(other, "other-club")
        mine = self.request("shared.club.ro").json()
        theirs = self.request("shared.club.ro", key=other).json()          # displaces the unverified claim
        self.assertNotEqual(mine["records"][1]["value"], theirs["records"][1]["value"])
        self.assertEqual(self.get_site(self.key).json()["custom_domain"], None)
        r = self.verify()
        self.assertEqual((r.status, r.json()["error"]), (409, "no_domain"))
        # my token in DNS proves nothing for the other venue; theirs does
        self.dns[(mine["records"][1]["name"], "TXT")] = [mine["records"][1]["value"]]
        self.assertFalse(self.verify(key=other).json()["verified"])
        self.dns[(mine["records"][1]["name"], "TXT")].append(theirs["records"][1]["value"])
        self.assertTrue(self.verify(key=other).json()["verified"])
        r = self.request("shared.club.ro")
        self.assertEqual((r.status, r.json()["error"]), (409, "domain_taken"))
        self.assertEqual(self.get_site(other).json()["domain_verified"], True)
        self.assertEqual(self.get_site(self.key).json()["custom_domain"], None)

    def test_changing_domain_needs_a_release_when_the_current_one_is_verified(self):
        self.own_domain(self.key, "tickets.dom-club.ro")
        r = self.request("other.dom-club.ro")
        self.assertEqual((r.status, r.json()["error"]), (409, "domain_exists"))
        self.assertEqual(self.get_site(self.key).json()["custom_domain"], "tickets.dom-club.ro")
        r = self.req("DELETE", "/api/venues/me/site/domain", headers=self.h)
        self.assertEqual((r.status, r.json()), (200, {"custom_domain": None, "domain_verified": False}))
        self.assertEqual(self.request("other.dom-club.ro").status, 201)
        # an unverified request can be replaced freely
        d = self.request("third.dom-club.ro")
        self.assertEqual((d.status, d.json()["domain"]), (201, "third.dom-club.ro"))
        # a released domain can be taken by someone else
        other = self.venue()
        self.make_site(other, "other-club")
        self.own_domain(other, "tickets.dom-club.ro")

    def test_the_domain_cannot_be_set_through_the_site_form(self):
        for body in ({"custom_domain": "evil.ro", "domain_verified": True}, {"domain_verified": True}):
            self.assertEqual(self.put(self.key, body).status, 400)
        self.request("tickets.dom-club.ro")
        s = self.put(self.key, {"accent": "#223344"}).json()
        self.assertEqual((s["custom_domain"], s["domain_verified"]), ("tickets.dom-club.ro", False), "edits keep the claim")

    def test_domain_calls_are_rate_limited(self):
        self.sites.rl["domain"] = api.RateLimiter(2, 3600)
        self.assertEqual(self.request("a.club.ro").status, 201)
        self.assertEqual(self.verify().status, 200)
        r = self.verify()
        self.assertEqual((r.status, r.json()["error"]), (429, "rate_limited"))
        self.assertIn("retry-after", r.headers)


# =========================================================================== ownership

class Ownership(SiteCase):
    def setUp(self):
        super().setUp()
        self.a, self.b = self.venue(), self.venue()
        self.sa = self.make_site(self.a, "club-a", display_name="Alpha Club", tagline={"en": "A tagline"})
        self.sb = self.make_site(self.b, "club-b", display_name="Beta Club")

    def test_each_key_reads_and_edits_only_its_own_site(self):
        self.assertEqual(self.get_site(self.a).json()["slug"], "club-a")
        self.assertEqual(self.get_site(self.b).json()["slug"], "club-b")
        self.assertEqual(self.put(self.b, {"display_name": "Beta Two", "accent": "#abcdef"}).status, 200)
        a = self.get_site(self.a).json()
        self.assertEqual((a["display_name"], a["accent"]), ("Alpha Club", self.sa["accent"]))
        self.assertEqual(self.get_site(self.b).json()["display_name"], "Beta Two")

    def test_taking_over_a_slug_or_a_domain_of_another_venue_fails_and_changes_nothing(self):
        r = self.put(self.b, {"slug": "club-a", "display_name": "Hijack"})
        self.assertEqual((r.status, r.json()["error"]), (409, "slug_taken"))
        self.assertEqual(self.get_site(self.b).json()["slug"], "club-b")
        self.assertIn("Alpha Club", self.page("club-a").text)
        self.own_domain(self.a, "tickets.club-a.ro")
        r = self.req("POST", "/api/venues/me/site/domain", headers={"X-Venue-Key": self.b}, body={"domain": "tickets.club-a.ro"})
        self.assertEqual((r.status, r.json()["error"]), (409, "domain_taken"))
        self.assertTrue(self.get_site(self.a).json()["domain_verified"])

    def test_releasing_or_verifying_never_touches_another_venue(self):
        d = self.own_domain(self.a, "tickets.club-a.ro", verified=False)
        # b has no domain: its verify and release cannot act on a's pending claim
        r = self.req("POST", "/api/venues/me/site/domain/verify", headers={"X-Venue-Key": self.b})
        self.assertEqual((r.status, r.json()["error"]), (409, "no_domain"))
        self.dns[(d["records"][1]["name"], "TXT")] = [d["records"][1]["value"]]
        self.assertEqual(self.req("DELETE", "/api/venues/me/site/domain", headers={"X-Venue-Key": self.b}).status, 200)
        self.assertEqual(self.get_site(self.a).json()["custom_domain"], "tickets.club-a.ro")
        self.assertTrue(self.req("POST", "/api/venues/me/site/domain/verify", headers={"X-Venue-Key": self.a}).json()["verified"])

    def test_another_venues_token_never_appears_in_my_responses(self):
        d = self.own_domain(self.a, "tickets.club-a.ro", verified=False)
        token = d["records"][1]["value"].split("=")[1]
        seen = [self.get_site(self.b).text, self.put(self.b, {"accent": "#111111"}).text, self.page("club-b").text,
                self.page("club-a").text, self.req("GET", "/v/club-a/theme.css").text,
                self.req("GET", "/v/club-a/sitemap.xml").text, self.req("GET", "/").text]
        for text in seen:
            self.assertNotIn(token, text)

    def test_the_api_needs_a_valid_key_everywhere(self):
        for method, path, body in (("GET", "/api/venues/me/site", None), ("PUT", "/api/venues/me/site", {}),
                                   ("POST", "/api/venues/me/site/domain", {"domain": "x.club.ro"}),
                                   ("POST", "/api/venues/me/site/domain/verify", None),
                                   ("DELETE", "/api/venues/me/site/domain", None)):
            for headers in (None, {"X-Venue-Key": "kv_nonsense"}, {"X-Venue-Key": ""}):
                r = self.req(method, path, headers=headers, body=body)
                self.assertEqual((r.status, r.json()["error"]), (401, "unauthorized"), (method, path))

    def test_a_venue_id_in_the_request_is_not_a_way_in(self):
        vid = self.engine.authenticate_venue(self.a)
        r = self.put(self.b, {"venue_id": vid, "display_name": "x"})
        self.assertEqual(r.status, 400)
        r = self.req("GET", f"/api/venues/me/site?venue_id={vid}", headers={"X-Venue-Key": self.b})
        self.assertEqual(r.json()["slug"], "club-b")


# =========================================================================== injection

class Injection(SiteCase):
    def test_every_text_field_is_escaped_in_both_languages(self):
        key = self.venue()
        self.make_site(key)
        fields = ("display_name", "logo_text", "tagline_ro", "tagline_en", "about_ro", "about_en")
        for payload in PAYLOADS:
            r = self.put(key, {f: payload for f in fields})
            self.assertEqual(r.status, 200, r.text)
            for lang in ("ro", "en"):
                text = self.page("club-one", lang).text
                self.assert_safe(text)
                if re.search(r"[<>\"']", payload):
                    self.assertNotIn(payload, text, "markup characters must arrive escaped")
                for forbidden in ("<script>alert", "<img src=x", "<svg/onload", "</script><script>"):
                    self.assertNotIn(forbidden, text)
            for surface in ("/v/club-one/theme.css", "/v/club-one/sitemap.xml"):
                self.assertNotIn(payload, self.req("GET", surface).text)
        # the stored text round-trips unchanged through the API (JSON, not HTML)
        self.assertEqual(self.get_site(key).json()["display_name"], PAYLOADS[-1])

    def test_event_and_venue_profile_text_is_escaped_in_page_and_json_ld(self):
        key = self.venue()
        h = {"X-Venue-Key": key}
        self.make_site(key)
        for payload in PAYLOADS:
            self.req("PUT", "/api/venues/me/profile", headers=h, body={
                "name": payload, "address": payload, "city": payload, "capacity": 500, "company_tax_id": "RO7777001"})
            self.event(key, title=payload)
        for lang in ("ro", "en"):
            text = self.page("club-one", lang).text
            self.assert_safe(text)
            for forbidden in ("<script>alert", "<img src=x", "<svg/onload", "</script><script>"):
                self.assertNotIn(forbidden, text)
            blocks = ld_blocks(text)
            self.assertEqual(sorted(b["name"] for b in blocks), sorted(PAYLOADS))
            for b in blocks:
                self.assertEqual(b["location"]["name"], PAYLOADS[-1])       # data survives intact inside JSON
                self.assertEqual(b["location"]["address"]["streetAddress"], PAYLOADS[-1])
        self.assertEqual(len(re.findall(r"<script", self.page("club-one").text)), len(PAYLOADS))
        xml = self.req("GET", "/v/club-one/sitemap.xml").text
        self.assertNotIn("alert", xml)
        ET.fromstring(xml)

    def test_url_attributes_cannot_be_broken_out_of(self):
        key = self.venue()
        self.make_site(key)
        for p in PAYLOADS:
            bodies = [{"contact_email": p + "@x.ro"}, {"contact_phone": p}]
            if re.search(r"[\s\"'<>]", p):   # characters that could leave an attribute value
                bodies += [{"instagram_url": "https://www.instagram.com/" + p}, {"facebook_url": "https://fb.me/" + p}]
            for body in bodies:
                self.assertEqual(self.put(key, body).status, 400, body)
        r = self.req("GET", '/v/club-one?lang="><script>alert(1)</script>')
        self.assertIn('<html lang="ro">', r.text)
        self.assertNotIn("alert(1)", r.text)
        r = self.req("GET", '/v/"><script>alert(1)</script>')
        self.assertEqual(r.status, 404)
        self.assertNotIn("alert(1)", r.text)

    def test_json_ld_is_written_so_it_cannot_close_its_script(self):
        raw = ext_sites._json_ld({"name": "</script><script>alert(1)</script> & <!--   é"})
        self.assertEqual(raw.count("<script"), 1)
        self.assertEqual(raw.count("</script"), 1)
        self.assertNotIn("<!--", raw)
        self.assertTrue(raw.isascii())
        self.assertEqual(json.loads(raw[len('<script type="application/ld+json">'):-len("</script>")])["name"],
                         "</script><script>alert(1)</script> & <!--   é")

    def test_errors_do_not_echo_input(self):
        key = self.venue()
        r = self.put(key, {"<script>alert(1)</script>": 1})
        self.assertEqual(r.status, 400)
        self.assertNotIn("<script", r.text)


# =========================================================================== language

class Languages(SiteCase):
    def setUp(self):
        super().setUp()
        self.key = self.venue()
        self.make_site(self.key, about={"ro": "Text românesc", "en": None}, tagline={"ro": "Slogan RO", "en": "Slogan EN"})
        self.event(self.key, "Concert")

    def test_string_tables_match_in_both_languages(self):
        self.assertEqual(set(ext_sites.STR_RO), set(ext_sites.STR_EN))
        ph = re.compile(r"\{(\w+)\}")
        for key, ro in ext_sites.STR_RO.items():
            en = ext_sites.STR_EN[key]
            self.assertTrue(key.startswith("site."), key)
            self.assertTrue(ro.strip() and en.strip(), key)
            self.assertEqual(sorted(ph.findall(ro)), sorted(ph.findall(en)), f"placeholders differ in {key}")
            self.assertEqual((i18n.RO[key], i18n.EN[key]), (ro, en))
            if key not in ("site.email", "site.instagram", "site.facebook"):    # the same word in both languages
                self.assertNotEqual(ro, en, f"{key} is not translated")
        self.assertEqual(i18n.missing_keys(), {"ro_only": [], "en_only": []})

    def test_every_key_used_by_the_module_exists(self):
        with open(os.path.join(ROOT, "kronvenue", "ext_sites.py"), encoding="utf-8") as f:
            src = f.read()
        used = set(re.findall(r"""["'](site\.[a-z0-9_]+)["']""", src)) - {"site.css"}   # the stylesheet file name
        used |= {f"site.f_{x}" for x in ext_sites.FLAT_FIELDS + ("tagline", "about", "contact", "domain")}
        for k in used:
            self.assertTrue(k in i18n.RO and k in i18n.EN, f"missing string {k}")

    def test_language_selection_matches_the_rest_of_the_app(self):
        ro, en = "Evenimente în curând", "Upcoming events"
        self.assertIn(ro, self.page().text)                                                 # default
        self.assertIn(en, self.page(lang="en").text)
        self.assertIn(ro, self.page(lang="ro").text)
        self.assertIn(en, self.req("GET", "/v/club-one", headers={"Accept-Language": "en-GB,en;q=0.8"}).text)
        self.assertIn(en, self.req("GET", "/v/club-one", headers={"Cookie": "kv_lang=en"}).text)
        self.assertIn(ro, self.req("GET", "/v/club-one?lang=ro", headers={"Cookie": "kv_lang=en"}).text)
        self.assertIn(ro, self.req("GET", "/v/club-one?lang=xx", headers={"Accept-Language": "fr"}).text)
        r = self.page(lang="en")
        self.assertTrue(any(c.startswith("kv_lang=en") for c in r.cookies))
        self.assertIn('<html lang="en">', r.text)
        self.assertIn('hreflang="ro"', r.text)

    def test_no_raw_keys_or_placeholders_are_visible(self):
        for lang in ("ro", "en"):
            text = self.page(lang=lang).text
            text = re.sub(r"<script\b[^>]*>.*?</script>", "", text, flags=re.S)
            for k in ext_sites.STR_RO:
                self.assertNotIn(k, text)
            self.assertIsNone(re.search(r"\{[a-z_]+\}", text))

    def test_text_falls_back_to_the_other_language_when_missing(self):
        self.assertIn("Text românesc", self.page(lang="en").text)
        self.assertIn("Slogan EN", self.page(lang="en").text)
        self.assertNotIn("Slogan EN", self.page(lang="ro").text)
        self.put(self.key, {"about": {"en": "English text"}})
        self.assertIn("English text", self.page(lang="en").text)
        self.assertNotIn("English text", self.page(lang="ro").text)

    def test_footer_brand_is_shown_unless_hidden(self):
        self.assertIn("Tickets by KronVenue", self.page(lang="en").text)
        self.assertIn("Bilete prin KronVenue", self.page(lang="ro").text)
        self.put(self.key, {"hide_kronvenue_branding": True})
        for lang, label in (("en", "Tickets by KronVenue"), ("ro", "Bilete prin KronVenue")):
            text = self.page(lang=lang).text
            self.assertNotIn(label, text)
            self.assertNotIn("KronVenue", re.sub(r"<script.*?</script>", "", text, flags=re.S))
        self.put(self.key, {"hide_kronvenue_branding": False})
        self.assertIn("Tickets by KronVenue", self.page(lang="en").text)

    def test_api_errors_are_translated(self):
        msgs = {}
        for lang in ("ro", "en"):
            for body in ({"accent": "red"}, {"slug": "Bad Slug"}, {"contact_email": "x"}, {"nope": 1}, {"display_name": "x" * 99}):
                r = self.req("PUT", f"/api/venues/me/site?lang={lang}", headers={"X-Venue-Key": self.key}, body=body)
                self.assertEqual(r.status, 400)
                msg = r.json()["message"]
                self.assertNotIn("site.", msg)
                self.assertNotRegex(msg, r"\{\w+\}")
                msgs.setdefault(str(body), {})[lang] = msg
        for body, by_lang in msgs.items():
            self.assertNotEqual(by_lang["ro"], by_lang["en"], body)
        self.assertEqual(self.req("GET", "/api/venues/me/site?lang=en", headers={"X-Venue-Key": self.venue()}).json()["message"],
                         i18n.EN["site.err_none"])


# =========================================================================== SEO

class Seo(SiteCase):
    def setUp(self):
        super().setUp()
        self.key = self.venue()
        self.make_site(self.key, "club-seo", display_name="Club Seo", tagline={"ro": "Muzică live în Cluj", "en": "Live music in Cluj"},
                       about={"ro": "Despre noi. " * 40, "en": "About us. " * 40}, contact={"email": "hi@club.ro"})
        self.ev = self.event(self.key, "Concert Indie", price=3000)
        self.free = self.event(self.key, "Jazz liber", price=0)

    def head(self, lang="en"):
        return self.page("club-seo", lang).text

    def test_title_description_canonical_and_open_graph(self):
        for lang, title in (("ro", "Club Seo - evenimente și bilete"), ("en", "Club Seo - events and tickets")):
            text = self.head(lang)
            canon = "http://test.local/v/club-seo" + ("" if lang == "ro" else "?lang=en")
            self.assertIn(f"<title>{title}</title>", text)
            self.assertIn(f'<link rel="canonical" href="{canon}">', text)
            self.assertIn(f'<meta property="og:url" content="{canon}">', text)
            self.assertIn(f'<meta property="og:title" content="{title}">', text)
            self.assertIn('<meta property="og:type" content="website">', text)
            self.assertIn('<meta property="og:site_name" content="Club Seo">', text)
            self.assertIn(f'<meta property="og:locale" content="{"ro_RO" if lang == "ro" else "en_US"}">', text)
            self.assertIn('<meta name="twitter:card" content="summary">', text)
            self.assertIn('<link rel="alternate" hreflang="x-default" href="http://test.local/v/club-seo">', text)
            self.assertIn('<link rel="alternate" hreflang="en" href="http://test.local/v/club-seo?lang=en">', text)
            desc = re.search(r'<meta name="description" content="([^"]*)"', text).group(1)
            self.assertTrue(0 < len(desc) <= 160, len(desc))
            self.assertTrue(desc.startswith("Muzică live în Cluj." if lang == "ro" else "Live music in Cluj."), desc)
            self.assertIn(f'<meta property="og:description" content="{desc}">', text)

    def test_default_description_when_the_venue_wrote_nothing(self):
        key = self.venue()
        self.make_site(key, "bare-site", display_name="Bare Club")
        text = self.page("bare-site", "en").text
        self.assertIn(i18n.EN["site.meta_default"].format(name="Bare Club"), text)

    def test_json_ld_event_uses_real_fields(self):
        blocks = {b["name"]: b for b in ld_blocks(self.head())}
        self.assertEqual(set(blocks), {"Concert Indie", "Jazz liber"})
        b = blocks["Concert Indie"]
        self.assertEqual((b["@context"], b["@type"]), ("https://schema.org", "Event"))
        self.assertEqual(b["startDate"], self.ev["starts_at"])
        self.assertTrue(b["startDate"].endswith("Z"))
        self.assertEqual(b["url"], f"http://test.local/e/{self.ev['id']}")
        self.assertEqual(b["eventStatus"], "https://schema.org/EventScheduled")
        self.assertEqual(b["eventAttendanceMode"], "https://schema.org/OfflineEventAttendanceMode")
        self.assertEqual(b["location"], {"@type": "Place", "name": "Club QA", "address": {
            "@type": "PostalAddress", "addressCountry": "RO", "streetAddress": "Str. Unu 1", "addressLocality": "Cluj-Napoca"}})
        self.assertEqual(b["organizer"], {"@type": "Organization", "name": "Club Seo", "url": "http://test.local/v/club-seo"})
        o = b["offers"]
        self.assertEqual((o["@type"], o["price"], o["priceCurrency"], o["availability"], o["url"]),
                         ("Offer", "30.00", "RON", "https://schema.org/InStock", b["url"]))
        self.assertEqual(blocks["Jazz liber"]["offers"]["price"], "0.00")

    def test_sitemap_is_valid_xml_with_absolute_urls(self):
        r = self.req("GET", "/v/club-seo/sitemap.xml")
        self.assertEqual(r.status, 200)
        self.assertTrue(r.headers["content-type"].startswith("application/xml"))
        root = ET.fromstring(r.body)
        ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
        locs = [u.find(ns + "loc").text for u in root]
        self.assertEqual(locs[0], "http://test.local/v/club-seo")
        self.assertEqual(sorted(locs[1:]), sorted([f"http://test.local/e/{self.ev['id']}",
                                                   f"http://test.local/e/{self.free['id']}"]))
        self.assertEqual(self.req("GET", "/v/nobody-here/sitemap.xml").status, 404)

    def test_no_script_or_style_that_the_csp_would_block(self):
        text = self.head()
        self.assertIsNone(re.search(r"<script(?![^>]*\btype=\"application/ld\+json\")", text), "inline script")
        self.assertNotIn(" style=", text)
        self.assertNotIn("<style", text)
        self.assertIsNone(re.search(r"\son[a-z]+=", text))
        self.assertIn("style-src 'self'", self.page("club-seo").headers["content-security-policy"])
        self.assert_safe(text)

    def test_page_is_accessible_markup(self):
        text = self.head("en")
        self.assertIn('<meta name="viewport" content="width=device-width, initial-scale=1">', text)
        self.assertEqual(len(re.findall(r"<h1[ >]", text)), 1)
        self.assertIn('<a class="skip" href="#main">', text)
        self.assertIn('<main id="main"', text)
        self.assertIn('<nav aria-label="Page language">', text)
        self.assertRegex(text, r'<time datetime="[^"]+">')
        self.assertIn('class="vh">: Concert Indie', text, "buy links name their event")
        self.assertIn('aria-label="Comută în română"', text)

    def test_venue_not_yet_active_is_not_indexed(self):
        r = self.req("POST", "/api/venues", body={"owner_email": "new-venue@example.ro"})
        key = r.json()["api_key"]
        self.assertEqual(self.put(key, {"slug": "half-done", "display_name": "Half"}).status, 201)
        self.assertIn('<meta name="robots" content="noindex, nofollow">', self.page("half-done").text)
        self.assertEqual(self.req("GET", "/v/half-done/sitemap.xml").status, 404)
        self.assertNotIn("noindex", self.head())

    def test_contact_section(self):
        key = self.venue()
        self.make_site(key, "contact-1", contact={"email": "hi@club.ro", "phone": "+40 722 123 456",
                                                   "instagram_url": "https://www.instagram.com/club",
                                                   "facebook_url": "https://www.facebook.com/club"})
        text = self.page("contact-1", "en").text
        a = audit(text)
        self.assertIn("mailto:hi@club.ro", a.links)
        self.assertIn("tel:+40722123456", a.links)
        self.assertIn("https://www.instagram.com/club", a.links)
        self.assertIn("https://www.facebook.com/club", a.links)
        maps = [h for h in a.links if "google.com/maps" in h]
        self.assertEqual(len(maps), 1)
        self.assertIn("Str.+Unu+1", maps[0])
        for _, name, value in a.attrs:
            if name == "href" and value.startswith("https://") and "test.local" not in value:
                self.assertTrue(any(a_[0] == "a" and a_[1] == "rel" and "noopener" in a_[2] for a_ in a.attrs))


# =========================================================================== caching and headers

class Caching(SiteCase):
    def setUp(self):
        super().setUp()
        self.key = self.venue()
        self.make_site(self.key, "club-cache")
        self.event(self.key, "Concert")

    def test_page_is_publicly_cacheable_and_varies_on_language_and_host(self):
        r = self.page("club-cache")
        self.assertEqual(r.headers["cache-control"], "public, max-age=60")
        vary = [v.strip().lower() for v in r.headers["vary"].split(",")]
        for needed in ("accept-language", "cookie", "host"):
            self.assertIn(needed, vary)
        self.assertRegex(r.headers["etag"], r'^"[0-9a-f]{24}"$')
        self.assertTrue(r.headers["content-type"].startswith("text/html"))
        for header in ("content-security-policy", "x-content-type-options", "referrer-policy", "x-frame-options"):
            self.assertIn(header, r.headers)

    def test_conditional_requests_get_304_and_edits_change_the_validator(self):
        r = self.page("club-cache")
        etag = r.headers["etag"]
        again = self.req("GET", "/v/club-cache", headers={"If-None-Match": etag})
        self.assertEqual((again.status, again.body), (304, b""))
        self.assertEqual(again.headers["etag"], etag)
        self.assertEqual(again.headers["cache-control"], "public, max-age=60")
        self.assertEqual(self.req("GET", "/v/club-cache", headers={"If-None-Match": f'W/{etag}, "other"'}).status, 304)
        self.assertEqual(self.req("GET", "/v/club-cache", headers={"If-None-Match": '"other"'}).status, 200)
        self.assertNotEqual(self.page("club-cache", "en").headers["etag"], etag, "another language is another representation")
        self.put(self.key, {"display_name": "Renamed"})
        changed = self.req("GET", "/v/club-cache", headers={"If-None-Match": etag})
        self.assertEqual(changed.status, 200)
        self.assertNotEqual(changed.headers["etag"], etag)

    def test_theme_css_is_immutable_only_under_its_own_version(self):
        text = self.page("club-cache").text
        href = re.search(r'href="(/v/club-cache/theme\.css\?v=([0-9a-f]{10}))"', text)
        self.assertIsNotNone(href)
        css = self.req("GET", href.group(1))
        self.assertEqual(css.status, 200)
        self.assertEqual(css.headers["cache-control"], "public, max-age=31536000, immutable")
        self.assertEqual(ext_sites.theme_hash(css.text), href.group(2), "the page names the hash of what it serves")
        self.assertNotIn("immutable", self.req("GET", "/v/club-cache/theme.css").headers["cache-control"])
        self.assertNotIn("immutable", self.req("GET", "/v/club-cache/theme.css?v=0000000000").headers["cache-control"])
        self.assertEqual(self.req("GET", "/v/club-cache/theme.css", headers={"If-None-Match": css.headers["etag"]}).status, 304)
        self.assertNotIn("set-cookie", css.headers)
        self.assertNotIn("cookie", css.headers["vary"].lower())
        self.put(self.key, {"accent": "#ff00ff"})
        new = re.search(r"theme\.css\?v=([0-9a-f]{10})", self.page("club-cache").text).group(1)
        self.assertNotEqual(new, href.group(2), "a colour change gives the stylesheet a new address")

    def test_sitemap_cache_and_private_surfaces(self):
        sm = self.req("GET", "/v/club-cache/sitemap.xml")
        self.assertEqual(sm.headers["cache-control"], "public, max-age=300")
        self.assertEqual(self.req("GET", "/v/club-cache/sitemap.xml", headers={"If-None-Match": sm.headers["etag"]}).status, 304)
        self.assertEqual(self.get_site(self.key).headers["cache-control"], "no-store")
        self.assertEqual(self.put(self.key, {}).headers["cache-control"], "no-store")
        miss = self.page("nobody-here")
        self.assertEqual(miss.status, 404)
        self.assertNotIn("public", miss.headers["cache-control"])

    def test_methods_and_head(self):
        self.assertEqual(self.req("POST", "/v/club-cache").status, 405)
        self.assertEqual(self.req("DELETE", "/v/club-cache/theme.css").status, 405)
        h = self.req("HEAD", "/v/club-cache")
        self.assertEqual((h.status, h.body), (200, b""))
        self.assertIn("etag", h.headers)
        self.assertEqual(self.req("PUT", "/api/venues/me/site/domain/verify", headers={"X-Venue-Key": self.key}).status, 405)


# =========================================================================== storage

class Storage(unittest.TestCase):
    def test_table_is_created_lazily_with_the_documented_columns(self):
        import tempfile
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = os.path.join(tmp, "kv.db")
            engine = Engine(path, b"test-master-secret")
            try:
                def tables():
                    with sqlite3.connect(path) as c:
                        return {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
                app = api.create_app(engine, env={"KRONVENUE_ENV": "test"}, base_url="http://test.local")
                self.assertNotIn("venue_sites", tables(), "nothing is created before the first use")
                self.assertEqual(call(app, "GET", "/").status, 200)
                self.assertNotIn("venue_sites", tables(), "a normal page does not need it")
                call(app, "GET", "/", headers={"Host": "some.club.ro"})
                self.assertIn("venue_sites", tables())
                ext_sites.ensure_schema(path)    # idempotent
                ext_sites.ensure_schema(path)
                with sqlite3.connect(path) as c:
                    cols = {r[1]: r for r in c.execute("PRAGMA table_info(venue_sites)")}
                self.assertEqual(set(cols), {
                    "venue_id", "slug", "display_name", "accent", "background", "logo_text", "tagline_ro", "tagline_en",
                    "about_ro", "about_en", "contact_email", "contact_phone", "instagram_url", "facebook_url",
                    "custom_domain", "domain_token", "domain_verified", "hide_kronvenue_branding", "created_at"})
                for name in ("slug", "display_name", "accent", "background", "created_at"):
                    self.assertEqual(cols[name][3], 1, f"{name} is required")
                for name in ("custom_domain", "logo_text", "tagline_ro", "about_en", "contact_email"):
                    self.assertEqual(cols[name][3], 0, f"{name} is nullable")
            finally:
                engine.close()

    def test_database_enforces_uniqueness_and_domain_rules(self):
        import tempfile
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = os.path.join(tmp, "kv.db")
            engine = Engine(path, b"test-master-secret")
            try:
                v1 = engine.create_venue("one@example.ro")["venue_id"]
                v2 = engine.create_venue("two@example.ro")["venue_id"]
                ext_sites.ensure_schema(path)
                from kronvenue import db
                c = db.connect(path)
                ins = ("INSERT INTO venue_sites (venue_id, slug, display_name, accent, background, custom_domain, "
                       "domain_verified, created_at) VALUES (?, ?, 'x', '#000000', '#ffffff', ?, ?, 'now')")
                c.execute(ins, (v1, "slug-one", "a.club.ro", 0))
                for args in ((v2, "slug-one", None, 0), (v2, "slug-two", "a.club.ro", 0), (v2, "slug-two", "UPPER.club.ro", 0),
                             (v2, "slug-two", None, 1), ("no-such-venue", "slug-two", None, 0), (v1, "slug-two", None, 0)):
                    with self.assertRaises(sqlite3.IntegrityError, msg=str(args)):
                        c.execute(ins, args)
                c.execute(ins, (v2, "slug-two", None, 0))    # nullable domain: many rows may have none
                c.close()
            finally:
                engine.close()


if __name__ == "__main__":
    unittest.main()
