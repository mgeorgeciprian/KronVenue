"""The header's venue menu (kronvenue/pages.py `venue_menu`, behaviour in web/static/common.js, styles in app.css).

Without a venue key a page looks as before: the four public links, the theme button and the language pill; the menu is in
the markup but `hidden`, and common.js shows it only while the tab holds a key (and then hides the three direct venue links).
The browser behaviour (Escape, a click outside, 320 px) was checked by hand in the built-in browser; here: markup, links,
texts and the static parts of the script and the stylesheet.
"""
import os
import re
import sys
import unittest
from html.parser import HTMLParser

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import qa_support  # noqa: E402
from kronvenue import i18n, pages  # noqa: E402

WEB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "kronvenue", "web", "static")

MENU_LINKS = ["/dashboard", "/settings", "/site", "/prices", "/members", "/scan/", "/door", "/station/", "/brasov/evenimente"]


class _Nav(HTMLParser):
    """The <nav> of the header: its elements as (tag, attrs, depth) and the text of each link."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.in_header = self.in_nav = False
        self.items, self.texts, self._a = [], {}, None
        self.ids = set()

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if a.get("id"):
            self.ids.add(a["id"])
        if tag == "header":
            self.in_header = True
        if self.in_header and tag == "nav":
            self.in_nav = True
        if self.in_nav:
            self.items.append((tag, a))
            if tag == "a":
                self._a = a.get("href")
                self.texts[self._a] = ""

    def handle_endtag(self, tag):
        if tag == "nav":
            self.in_nav = False
        if tag == "header":
            self.in_header = False
        if tag == "a":
            self._a = None

    def handle_data(self, data):
        if self._a is not None:
            self.texts[self._a] += data


def parse(markup):
    p = _Nav()
    p.feed(markup)
    return p


class VenueMenu(qa_support.ApiCase):
    def page(self, path, lang):
        r = self.req("GET", f"{path}?lang={lang}")
        self.assertEqual(r.status, 200, path)
        return r.text

    def test_public_header_is_unchanged_and_the_menu_starts_hidden(self):
        for lang in ("ro", "en"):
            for path in ("/", "/dashboard", "/start", "/developers"):
                markup = self.page(path, lang)
                nav = parse(markup)
                top = []
                for t, a in nav.items:
                    if a.get("id") == "venue-menu":
                        break
                    if t != "nav":
                        top.append((t, a))
                self.assertEqual([a["href"] for t, a in top], ["/start", "/dashboard", "/settings", "/scan/"], path)
                self.assertTrue(all(set(a) == {"href"} for t, a in top), "the public links keep their old markup")
                for href, key in (("/start", "nav.start"), ("/dashboard", "nav.dash"), ("/settings", "ui.nav_settings"),
                                  ("/scan/", "nav.scan")):
                    self.assertIn(f'<a href="{href}">{pages.L(lang, key)}</a>', markup)
                menu = [a for t, a in nav.items if a.get("id") == "venue-menu"]
                self.assertEqual(len(menu), 1, path)
                self.assertIn("hidden", menu[0], "the menu is shown by common.js only when the tab holds a venue key")
                panel = [a for t, a in nav.items if a.get("id") == "venue-menu-panel"]
                self.assertIn("hidden", panel[0])
                btn = [a for t, a in nav.items if a.get("id") == "venue-menu-btn"][0]
                self.assertEqual((btn["type"], btn["aria-expanded"], btn["aria-controls"]),
                                 ("button", "false", "venue-menu-panel"))
                self.assertIn(btn["aria-controls"], nav.ids)

    def test_menu_links_and_texts_in_both_languages(self):
        for lang in ("ro", "en"):
            nav = parse(self.page("/", lang))
            in_panel, seen = False, []
            for t, a in nav.items:
                if a.get("id") == "venue-menu-panel":
                    in_panel = True
                if a.get("id") == "theme-toggle":    # the first element after the menu
                    in_panel = False
                if in_panel and t == "a":
                    seen.append(a["href"])
            self.assertEqual(seen, MENU_LINKS)
            table = i18n.RO if lang == "ro" else i18n.EN
            for href, label, sub in (x for _h, items in pages.VENUE_MENU for x in items):
                if href:
                    self.assertIn(table[label], nav.texts[href])
                    self.assertIn(table[sub], nav.texts[href])
            markup = self.page("/", lang)
            self.assertIn(pages.esc(table["nav.vm_hall"]), markup)
            self.assertIn(pages.esc(table["nav.vm_hall_hint"]), markup)
            self.assertNotIn("/hall/", markup, "the hall designer is opened from an event row, never from the menu")
            self.assertNotRegex(markup, r"nav\.vm_\w+", "no raw key reaches the page")

    def test_every_menu_link_is_a_real_page(self):
        for href in MENU_LINKS:
            r = self.req("GET", href)
            self.assertIn(r.status, (200, 301), href)
            self.assertIn("text/html", r.headers["content-type"], href)

    def test_texts_are_registered_under_nav_and_translated(self):
        keys = [k for k in i18n.RO if k.startswith("nav.vm_")]
        self.assertGreater(len(keys), 20)
        self.assertEqual(set(keys), {k for k in i18n.EN if k.startswith("nav.vm_")})
        used = {k for h, items in pages.VENUE_MENU for x in items for k in x[1:]} | {h for h, _i in pages.VENUE_MENU}
        self.assertEqual(used | {"nav.vm_button"}, set(keys), "every key is used and every used key exists")
        same = [k for k in keys if i18n.RO[k] == i18n.EN[k] and k not in ("nav.vm_public", "nav.vm_scan")]
        self.assertEqual(same, [], "really translated")

    def test_markup_is_csp_safe(self):
        markup = self.page("/", "en")
        header = markup[markup.index("<header"):markup.index("</header>")]
        self.assertNotRegex(header, r"\sstyle=|\son[a-z]+=|<script|<style")

    def test_script_wires_the_disclosure(self):
        with open(os.path.join(WEB, "common.js"), encoding="utf-8") as f:
            js = f.read()
        for needle in ("'venue-menu'", "'venue-menu-btn'", "'venue-menu-panel'", "aria-expanded", "'Escape'", "focusout",
                       'nav > a[href="/dashboard"]', 'nav > a[href="/settings"]', 'nav > a[href="/scan/"]',
                       "aria-current", "vbtn.focus()"):
            self.assertIn(needle, js)
        # the menu follows the key: every store.set / store.del of the venue key re-syncs it
        self.assertRegex(js, r"set: function \(k, v\) \{.*if \(k === KEY\) syncVenueNav\(\);")
        self.assertRegex(js, r"del: function \(k\) \{.*if \(k === KEY\) syncVenueNav\(\);")
        self.assertNotIn("innerHTML", js)

    def test_stylesheet_uses_tokens_and_has_a_phone_layout(self):
        with open(os.path.join(WEB, "app.css"), encoding="utf-8") as f:
            css = f.read()
        start, end = css.index("/* venue menu"), css.index("footer.site {")
        block = css[start:end]
        rules = re.sub(r"/\*.*?\*/", "", block, flags=re.S)
        self.assertNotRegex(rules, r"#[0-9a-fA-F]{3,8}\b", "tokens only")
        self.assertIn(".vmenu-panel", rules)
        self.assertRegex(rules, r"@media \(max-width: 599px\)[^@]*\.vmenu-panel")
        self.assertIn("min-height: 48px", rules)          # touch targets in the panel
        self.assertIn("min-height: 44px", rules)          # the button, like the other header links
        self.assertIn("forced-colors", rules)


if __name__ == "__main__":
    unittest.main()
