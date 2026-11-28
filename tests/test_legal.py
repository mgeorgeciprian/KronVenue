"""Legal pages, the company footer, the checkout notice and the venue's contract acceptance (kronvenue/legal.py,
kronvenue/ext_legal.py, kronvenue/legal_texts/)."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_support import ApiCase  # noqa: E402
from kronvenue import legal, pages  # noqa: E402

COMPANY = {"KRONVENUE_COMPANY_NAME": "Exemplu & Co SRL", "KRONVENUE_COMPANY_CUI": "RO123456",
           "KRONVENUE_COMPANY_REGCOM": "J08/1/2020", "KRONVENUE_COMPANY_ADDRESS": "Str. Republicii 1, Brașov",
           "KRONVENUE_COMPANY_EMAIL": "contact@example.ro", "KRONVENUE_COMPANY_PHONE": "+40700000000"}


class Markdown(unittest.TestCase):
    def test_headings_paragraphs_lists_bold_links(self):
        md = ("## Art. 1. Titlu\n\nUn **paragraf** cu [link](/termeni) și [extern](https://anpc.ro/x).\n\n"
              "1. unu\n2. doi\n    - sub a\n    - sub b\n3. trei\n\n- liber\n")
        html = legal.render(md)
        self.assertIn("<h2>Art. 1. Titlu</h2>", html)
        self.assertIn("<strong>paragraf</strong>", html)
        self.assertIn('<a href="/termeni">link</a>', html)
        self.assertIn('<a href="https://anpc.ro/x" rel="noopener">extern</a>', html)
        self.assertEqual(html.count("<ol>"), 1)
        self.assertEqual(html.count("<ul>"), 2)
        self.assertIn("<li>doi<ul><li>sub a</li><li>sub b</li></ul></li><li>trei</li></ol>", html.replace("\n", ""))

    def test_everything_else_is_escaped(self):
        html = legal.render('<script>alert(1)</script>\n\n[x](javascript:alert(1)) [y](//evil.example) [z](/a"b)')
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertNotIn("href=\"javascript", html)
        self.assertNotIn("//evil.example\"", html)
        self.assertNotIn('href="/a"b"', html)

    def test_brackets_that_are_not_links_stay_text(self):
        self.assertIn("[Decizie: da]", legal.render("[Decizie: da]"))


class Documents(unittest.TestCase):
    def test_every_document_exists_in_romanian_with_a_header(self):
        for slug in legal.DOCS:
            meta, body, fallback = legal.load(slug, "ro")
            self.assertFalse(fallback)
            self.assertTrue(meta.get("title") and meta.get("version") and meta.get("status") in ("draft", "approved"),
                            slug)
            self.assertIn("## Art. 1", body, slug)

    def test_english_falls_back_to_romanian_until_translated(self):
        meta, body, fallback = legal.load("termeni", "en")
        if (legal.DIR / "termeni.en.md").exists():
            self.assertFalse(fallback)
        else:
            self.assertTrue(fallback)
        self.assertIsNone(legal.load("unknown", "ro"))

    def test_company_details_fill_the_placeholders(self):
        text = "{{company.name}} / {{company.cui}} / {{site}} / {{other}}"
        self.assertEqual(legal.fill(text, env={}), "[Denumire firmă] / [CUI] / kronvenue.ro / {{other}}")
        env = {**COMPANY, "KRONVENUE_BASE_URL": "https://bilete.example.ro"}
        self.assertEqual(legal.fill(text, env=env), "Exemplu & Co SRL / RO123456 / bilete.example.ro / {{other}}")

    def test_footer_without_and_with_company(self):
        bare = legal.footer_html("ro", env={})
        self.assertNotIn("legal-co", bare)
        for href in ("/termeni", "/confidentialitate", "/contract-local", legal.ANPC_SAL_URL):
            self.assertIn(f'href="{href}"', bare)
        full = legal.footer_html("ro", env=COMPANY)
        self.assertIn("Exemplu &amp; Co SRL", full)
        self.assertIn("CUI RO123456", full)
        self.assertIn("Reg. Com. J08/1/2020", full)
        self.assertIn("Tax ID RO123456", legal.footer_html("en", env=COMPANY))

    def test_white_label_sites_keep_the_legal_footer(self):
        markup = pages.layout("ro", "T", "<p>x</p>", brand={"footer": "<p>Clubul X</p>", "name": "Clubul X"})
        self.assertIn("<p>Clubul X</p>", markup)
        self.assertIn('href="/termeni"', markup)


class Pages(ApiCase):
    def test_legal_pages_render_with_the_draft_banner(self):
        for path, title in (("/termeni", "Termeni și condiții"), ("/confidentialitate", "Politica de confidențialitate"),
                            ("/contract-local", "Contract de prestări servicii")):
            r = self.req("GET", f"{path}?lang=ro")
            self.assertEqual(r.status, 200, path)
            self.assertIn(title, r.text)
            self.assertIn("Ciornă în curs de aprobare juridică", r.text)
            self.assertIn("[Denumire firmă]", r.text)            # no company details on this test server
            self.assertNotIn("{{", r.text)

    def test_english_paths_and_fallback_note(self):
        r = self.req("GET", "/terms?lang=en")
        self.assertEqual(r.status, 200)
        if not (legal.DIR / "termeni.en.md").exists():
            self.assertIn("The English version is being prepared", r.text)
            self.assertIn('<div lang="ro">', r.text)
        self.assertEqual(self.req("GET", "/privacy?lang=en").status, 200)
        self.assertEqual(self.req("GET", "/venue-contract?lang=en").status, 200)

    def test_company_details_on_every_page(self):
        with mock.patch.dict(os.environ, COMPANY):
            home = self.req("GET", "/?lang=ro").text
            terms = self.req("GET", "/termeni?lang=ro").text
        self.assertIn("Exemplu &amp; Co SRL", home)
        self.assertIn("CUI RO123456", home)
        self.assertIn("Exemplu &amp; Co SRL", terms)
        self.assertNotIn("[Denumire firmă]", terms)

    def test_checkout_notice_links_the_terms_and_privacy(self):
        key = self.venue()
        ev = self.event(key)
        page = self.req("GET", f"/e/{ev['id']}?lang=ro").text
        self.assertIn('id="legal-note"', page)
        self.assertIn('<a href="/termeni">Termenii</a>', page)
        self.assertIn('<a href="/confidentialitate">Politica de confidențialitate</a>', page)

    def test_wizard_asks_for_the_contract_with_its_version(self):
        page = self.req("GET", "/start?lang=ro").text
        self.assertIn('id="contract_ack"', page)
        self.assertIn(f'data-contract-version="{legal.version("contract-local")}"', page)
        self.assertIn('href="/contract-local"', page)


class Acceptance(ApiCase):
    def test_the_current_version_is_recorded_once(self):
        key = self.venue()
        h = {"X-Venue-Key": key}
        v = legal.version("contract-local")
        self.assertEqual(self.req("POST", "/api/venues/me/legal/accept",
                                  body={"document": "contract-local", "version": v}).status, 401)
        bad = self.req("POST", "/api/venues/me/legal/accept", headers=h, body={"document": "termeni", "version": v})
        self.assertEqual((bad.status, bad.json()["error"]), (400, "bad_input"))
        old = self.req("POST", "/api/venues/me/legal/accept", headers=h,
                       body={"document": "contract-local", "version": "0.0-old"})
        self.assertEqual((old.status, old.json()["error"]), (409, "version_changed"))
        for _ in range(2):
            r = self.req("POST", "/api/venues/me/legal/accept", headers=h,
                         body={"document": "contract-local", "version": v})
            self.assertEqual(r.status, 200, r.text)
        state = self.req("GET", "/api/venues/me/legal", headers=h).json()["contract-local"]
        self.assertEqual(state["current"], v)
        self.assertEqual([a["version"] for a in state["accepted"]], [v])


if __name__ == "__main__":
    unittest.main()
