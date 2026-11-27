"""Marketing consent (kronvenue/ext_consent.py): two separate, unticked opt-ins at checkout (email, SMS) for news and offers
FROM THE VENUE, double opt-in for email, one-click unsubscribe, the ticket page's preferences, the venue's audience and CSV.

What is checked here: the form is unticked by default and buying works the same without it; one record per ticked channel;
SMS needs a phone; the version and the exact wording are stored; unsubscribe tokens (valid, forged, repeated, never expiring);
nothing crosses venues; the audience has only confirmed, not withdrawn contacts; CSV formula injection is neutralised; IDOR;
rate limits; Romanian / English parity; no raw IP or user agent is stored; logs carry no contact values.
"""
import csv
import email
import email.policy
import hashlib
import html
import io
import os
import re
import sqlite3
import sys
import unittest
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_support import ApiCase  # noqa: E402

from kronvenue import db, ext_consent, i18n  # noqa: E402

PHONE = "0722 123 456"
E164 = "+40722123456"
BASE = "http://test.local"


class ConsentCase(ApiCase):
    limits = {"venue_create": (1000, 3600), "checkout": (1000, 600), "consent_audience": (1000, 600),
              "consent_export": (1000, 600), "consent_token_fail": (1000, 600), "consent_manage": (1000, 600),
              "consent_read": (1000, 600), "consent_write": (1000, 600)}

    def setUp(self):
        super().setUp()
        self.key = self.venue()
        self.ev = self.event(self.key, title="Concert", price=3000)
        self.vid = self.req("GET", "/api/venues/me", headers={"X-Venue-Key": self.key}).json()["venue_id"]

    # ------------------------------------------------------------------ helpers
    def h(self, key=None):
        return {"X-Venue-Key": key or self.key}

    def buy(self, ev=None, email_addr="ana@example.ro", *, mk_email=None, mk_sms=None, version="v1", lang="ro",
            phone=PHONE, ip="10.0.0.1", headers=None, extra=None):
        body = {"event_id": (ev or self.ev)["id"], "name": "Ana Pop", "email": email_addr, "qty": 1,
                "idempotency_key": f"k-{uuid.uuid4()}"}
        if phone is not None:
            body["phone"] = phone
        if mk_email is not None:
            body["marketing_email"] = mk_email
        if mk_sms is not None:
            body["marketing_sms"] = mk_sms
        if version is not None and (mk_email is not None or mk_sms is not None):
            body["consent_version"] = version
        if lang is not None and (mk_email is not None or mk_sms is not None):
            body["consent_lang"] = lang
        body.update(extra or {})
        return self.req("POST", "/api/checkout", body=body, ip=ip, headers=headers)

    def rows(self, sql_where="1=1", args=()):
        c = db.connect(self.engine.db_path)
        try:
            return [dict(r) for r in c.execute(f"SELECT * FROM marketing_consents WHERE {sql_where} "
                                               "ORDER BY given_at, rowid", args)]
        finally:
            c.close()

    def doi(self, on: bool, key=None):
        r = self.req("PUT", "/api/venues/me/marketing", headers=self.h(key), body={"email_double_opt_in": on})
        self.assertEqual(r.status, 200, r.text)

    def rename(self, key, name, n):
        r = self.req("PUT", "/api/venues/me/profile", headers=self.h(key), body={
            "name": name, "address": "Str. Doi 2", "city": "Brașov", "capacity": 500, "company_tax_id": f"RO{3000 + n}"})
        self.assertEqual(r.status, 200, r.text)

    def token(self, purpose, consent_id):
        return self.app.consents.sign(purpose, consent_id)

    def audience(self, key=None, query=""):
        return self.req("GET", f"/api/venues/me/audience{query}", headers=self.h(key))

    @staticmethod
    def label(page, input_id):
        m = re.search(rf'<label for="{input_id}">(.*?)</label>', page, re.S)
        return html.unescape(m.group(1)) if m else None

    @staticmethod
    def input_tag(page, input_id):
        m = re.search(rf'<input id="{input_id}"[^>]*>', page)
        return m.group(0) if m else None


# ============================================================================ the checkout form
class Form(ConsentCase):
    def test_two_separate_boxes_unticked_by_default_under_the_buyer_fields(self):
        for lang in ("ro", "en"):
            page = self.req("GET", f"/e/{self.ev['id']}?lang={lang}").text
            email_box, sms_box = self.input_tag(page, "mk-email"), self.input_tag(page, "mk-sms")
            self.assertIsNotNone(email_box)
            self.assertIsNotNone(sms_box)
            for tag in (email_box, sms_box):
                self.assertIn('type="checkbox"', tag)
                self.assertNotIn("checked", tag, "never pre-ticked")
                self.assertNotIn("required", tag, "never a condition of buying")
            self.assertIn("disabled", sms_box, "SMS needs a valid phone first (event.js enables it)")
            self.assertNotIn("disabled", email_box)
            self.assertLess(page.index('id="phone"'), page.index('id="consent"'), "under the buyer fields")
            self.assertLess(page.index('id="consent"'), page.index('id="buy-btn"'))
            self.assertIn('data-version="v1"', page)
            self.assertIn(f'data-lang="{lang}"', page)
            t = i18n.STRINGS[lang]
            self.assertEqual(self.label(page, "mk-email"), t["consent.v1_email"].format(venue="Club QA"))
            self.assertEqual(self.label(page, "mk-sms"), t["consent.v1_sms"].format(venue="Club QA"))
            self.assertIn(f'href="/privacy/{self.vid}"', page)
        self.assertIn("Vreau să primesc pe email noutăți și oferte de la Club QA.", self.req("GET", f"/e/{self.ev['id']}").text)

    def test_the_page_keeps_its_scripts_styles_and_csp_rules(self):
        page = self.req("GET", f"/e/{self.ev['id']}").text
        self.assertEqual(page.count("<script"), 4, "no extra script: the boxes are handled by event.js")
        self.assertEqual(page.count('rel="stylesheet"'), 1)
        self.assertNotIn(' style="', page)
        self.assertNotRegex(page, r"<script>[^<]")

    def test_a_hostile_venue_name_is_escaped(self):
        self.rename(self.key, '<img src=x onerror=alert(1)> "Club"', 1)
        page = self.req("GET", f"/e/{self.ev['id']}").text
        self.assertNotIn("<img src=x", page)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt; &quot;Club&quot;", page)

    def test_no_boxes_when_nothing_can_be_bought(self):
        ev = self.event(self.key, title="Mic", capacity=1, price=0)
        self.assertEqual(self.buy(ev).status, 200)
        page = self.req("GET", f"/e/{ev['id']}").text
        self.assertNotIn('id="consent"', page)

    def test_event_js_sends_only_ticked_boxes_and_needs_a_valid_phone_for_sms(self):
        with open(os.path.join(os.path.dirname(ext_consent.__file__), "web", "static", "event.js"), encoding="utf-8") as f:
            js = f.read()
        self.assertIn("mkSms.disabled = !ok", js)
        self.assertIn("V.phone(raw).ok", js)
        self.assertIn("body.marketing_email = mkEmail.checked", js)
        self.assertIn("consent_version", js)


# ============================================================================ buying with and without consent
class Checkout(ConsentCase):
    def test_purchase_without_consent_is_unchanged(self):
        plain = self.buy()
        unticked = self.buy(email_addr="bob@example.ro", mk_email=False, mk_sms=False)
        for r in (plain, unticked):
            self.assertEqual(r.status, 200, r.text)
            self.assertEqual(r.json()["status"], "pending")
            self.assertNotIn("marketing", r.json())
        self.assertEqual(sorted(plain.json()), sorted(unticked.json()))
        self.assertEqual(self.rows(), [])
        self.assertFalse(os.path.isdir(self.outbox) and any(n.startswith("consent-") for n in os.listdir(self.outbox)))

    def test_only_json_true_counts(self):
        for i, odd in enumerate(("yes", "true", 1, {}, [], None)):
            r = self.buy(email_addr=f"odd{i}@example.ro", extra={"marketing_email": odd, "marketing_sms": odd,
                                                                   "consent_version": "v1"})
            self.assertEqual(r.status, 200, r.text)
            self.assertNotIn("marketing", r.json())
        self.assertEqual(self.rows(), [])

    def test_one_record_per_ticked_channel(self):
        r = self.buy(email_addr="e@example.ro", mk_email=True)
        self.assertEqual(r.json()["marketing"], {"email": "pending_confirmation"})
        r = self.buy(email_addr="s@example.ro", phone="0733 123 457", mk_sms=True)
        self.assertEqual(r.json()["marketing"], {"sms": "subscribed"})
        r = self.buy(email_addr="both@example.ro", phone="0744 123 458", mk_email=True, mk_sms=True)
        self.assertEqual(r.json()["marketing"], {"email": "pending_confirmation", "sms": "subscribed"})
        rows = self.rows()
        self.assertEqual([(x["channel"], x["contact"]) for x in rows],
                         [("email", "e@example.ro"), ("sms", "+40733123457"), ("email", "both@example.ro"),
                          ("sms", "+40744123458")])
        for x in rows:
            self.assertEqual((x["venue_id"], x["source"], x["text_version"]), (self.vid, "checkout", "v1"))
            self.assertIsNotNone(x["order_id"])
            self.assertIsNone(x["withdrawn_at"])
        self.assertEqual({x["channel"]: x["double_opt_in"] for x in rows}, {"email": 1, "sms": 0})

    def test_sms_needs_a_phone(self):
        r = self.req("POST", "/api/events", headers=self.h(), body={
            "title": "Fără telefon", "starts_at": "2030-06-01T20:00:00+00:00", "capacity": 20, "price_bani": 3000,
            "visibility": "public", "require_phone": False})
        ev = r.json()
        self.req("POST", f"/api/events/{ev['id']}/publish", headers=self.h())
        page = self.req("GET", f"/e/{ev['id']}").text
        self.assertIn("disabled", self.input_tag(page, "mk-sms"))
        r = self.buy(ev, phone=None, mk_sms=True, mk_email=True)
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual(r.json()["marketing"], {"email": "pending_confirmation", "sms": "needs_phone"})
        self.assertEqual([x["channel"] for x in self.rows()], ["email"])

    def test_a_refused_checkout_stores_nothing(self):
        r = self.buy(email_addr="not-an-email", mk_email=True, mk_sms=True)
        self.assertEqual(r.status, 400)
        self.assertEqual(self.rows(), [])

    def test_a_broken_consent_store_never_breaks_the_sale(self):
        def boom(*a, **k):
            raise sqlite3.OperationalError("disk I/O error")
        self.app.consents.record = boom
        with self.assertLogs("kronvenue", "ERROR"):
            r = self.buy(mk_email=True)
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual(r.json()["status"], "pending")
        self.assertNotIn("marketing", r.json())

    def test_free_event_sale_with_consent(self):
        free = self.event(self.key, title="Gratis", price=0)
        r = self.buy(free, mk_sms=True)
        self.assertEqual(r.json()["status"], "paid")
        self.assertEqual(r.json()["marketing"], {"sms": "subscribed"})


# ============================================================================ the stored wording
class Wording(ConsentCase):
    def test_the_v1_texts_never_change(self):
        """The owner reviewed these; a change needs consent.v2_* keys and CURRENT_VERSION = 'v2' (the stored wording of
        older consents is rebuilt from the v1 keys, so editing them would falsify the proof)."""
        self.assertEqual(i18n.RO["consent.v1_email"], "Vreau să primesc pe email noutăți și oferte de la {venue}.")
        self.assertEqual(i18n.RO["consent.v1_sms"], "Vreau să primesc prin SMS noutăți și oferte de la {venue}.")
        self.assertEqual(i18n.EN["consent.v1_email"], "Email me news and offers from {venue}.")
        self.assertEqual(i18n.EN["consent.v1_sms"], "Text me (SMS) news and offers from {venue}.")
        blob = "\n".join(f"{k}={t[k]}" for t in (i18n.RO, i18n.EN) for k in sorted(t) if k.startswith("consent.v1_"))
        self.assertEqual(hashlib.sha256(blob.encode()).hexdigest()[:16], V1_DIGEST)
        self.assertEqual(ext_consent.CURRENT_VERSION, "v1")
        self.assertIn(ext_consent.CURRENT_VERSION, ext_consent.VERSIONS)

    def test_the_exact_wording_shown_is_stored_in_the_buyers_language(self):
        for lang, addr in (("en", "en@example.ro"), ("ro", "ro@example.ro")):
            page = self.req("GET", f"/e/{self.ev['id']}?lang={lang}").text
            heading = html.unescape(re.search(r'<h3 id="consent-h">(.*?)</h3>', page).group(1))
            label = self.label(page, "mk-email")
            doi = html.unescape(re.search(r'<p class="hint" id="mk-email-hint">(.*?)</p>', page).group(1))
            explain = re.sub(r"<[^>]+>", "", re.search(r'<p class="hint" id="consent-explain">(.*?)</p>', page).group(1))
            explain = html.unescape(explain)
            self.assertEqual(self.buy(email_addr=addr, mk_email=True, lang=lang).status, 200)
            row = self.rows("contact = ?", (addr,))[0]
            self.assertEqual((row["lang"], row["text_version"]), (lang, "v1"))
            lines = row["wording"].split("\n")
            self.assertEqual(lines[:3], [heading, label, doi])
            link_text = i18n.STRINGS[lang]["consent.v1_privacy"]
            self.assertEqual(lines[3].replace(f" <{BASE}/privacy/{self.vid}>", ""), explain)
            self.assertIn(link_text, lines[3])
            self.assertIn("Club QA", row["wording"], "the consent names the venue it is given to")

    def test_sms_wording_has_no_email_confirmation_line(self):
        self.buy(mk_sms=True, lang="en")
        w = self.rows()[0]["wording"]
        self.assertIn("Text me (SMS) news and offers from Club QA.", w)
        self.assertNotIn(i18n.EN["consent.v1_doi"], w)

    def test_an_unknown_text_version_is_not_recorded(self):
        for version in ("v0", None, "", 1):
            r = self.buy(email_addr=f"x{uuid.uuid4().hex[:6]}@example.ro", mk_email=True,
                         version=None, extra={} if version is None else {"consent_version": version})
            self.assertEqual(r.status, 200, r.text)
            self.assertEqual(r.json()["marketing"], {"email": "unknown_text_version"})
        self.assertEqual(self.rows(), [])

    def test_an_unknown_language_falls_back_to_the_request_language(self):
        self.buy(mk_sms=True, lang="fr")
        self.assertEqual(self.rows()[0]["lang"], "ro")


V1_DIGEST = "f5987496b3deec91"   # sha256 of every consent.v1_* text (RO then EN); see test_the_v1_texts_never_change


# ============================================================================ double opt-in for email
class DoubleOptIn(ConsentCase):
    def confirmation(self, consent_id):
        path = os.path.join(self.outbox, f"consent-{consent_id}.eml")
        with open(path, "rb") as f:
            return email.message_from_bytes(f.read(), policy=email.policy.default)

    def test_pending_until_the_link_is_confirmed(self):
        self.buy(mk_email=True)
        row = self.rows()[0]
        self.assertIsNone(row["confirmed_at"])
        msg = self.confirmation(row["id"])
        self.assertEqual(msg["To"], "ana@example.ro")
        self.assertIn("Club QA", msg["Subject"])
        self.assertEqual(msg["X-KronVenue-Outbox"], "saved-not-sent")
        body = msg.get_content()
        url = re.search(r"http://test\.local/consent/confirm/([A-Za-z0-9_-]{43})", body)
        self.assertIsNotNone(url, body)
        self.assertEqual(self.audience().json()["contacts"], [], "not confirmed: not in the audience")
        path = f"/consent/confirm/{url.group(1)}"
        page = self.req("GET", path)
        self.assertEqual(page.status, 200)
        self.assertIn(i18n.RO["consent.confirm_btn"], page.text)
        self.assertIn('method="post"', page.text)
        self.assertIsNone(self.rows()[0]["confirmed_at"], "a GET (a link scanner) confirms nothing")
        done = self.req("POST", path)
        self.assertEqual(done.status, 200)
        self.assertIn(i18n.RO["consent.confirmed"].format(venue="Club QA"), html.unescape(done.text))
        self.assertIsNotNone(self.rows()[0]["confirmed_at"])
        self.assertEqual([c["contact"] for c in self.audience().json()["contacts"]], ["ana@example.ro"])
        self.assertEqual(self.req("POST", path).status, 200, "repeating is harmless")

    def test_an_unsubscribe_link_never_confirms_and_the_other_way_round(self):
        self.buy(mk_email=True)
        cid = self.rows()[0]["id"]
        self.assertEqual(self.req("POST", f"/consent/confirm/{self.token('unsubscribe', cid)}").status, 404)
        self.assertEqual(self.req("POST", f"/unsubscribe/{self.token('confirm', cid)}").status, 404)
        row = self.rows()[0]
        self.assertIsNone(row["confirmed_at"])
        self.assertIsNone(row["withdrawn_at"])

    def test_the_link_expires_and_a_withdrawn_consent_cannot_be_confirmed(self):
        self.buy(mk_email=True)
        cid = self.rows()[0]["id"]
        self.clock.t += (ext_consent.CONFIRM_DAYS + 1) * 86400
        r = self.req("POST", f"/consent/confirm/{self.token('confirm', cid)}")
        self.assertIn(i18n.RO["consent.confirm_expired"].format(days=ext_consent.CONFIRM_DAYS), html.unescape(r.text))
        self.assertIsNone(self.rows()[0]["confirmed_at"])
        self.buy(email_addr="w@example.ro", mk_email=True)
        cid = self.rows("contact = ?", ("w@example.ro",))[0]["id"]
        self.req("POST", f"/unsubscribe/{self.token('unsubscribe', cid)}")
        r = self.req("POST", f"/consent/confirm/{self.token('confirm', cid)}")
        self.assertIn(i18n.RO["consent.confirm_gone"], html.unescape(r.text))
        self.assertIsNone(self.rows("id = ?", (cid,))[0]["confirmed_at"])

    def test_one_confirmation_email_per_day_however_often_the_box_is_ticked(self):
        self.buy(mk_email=True)
        first = self.rows()[0]["confirm_sent_at"]
        self.clock.t += 3600
        self.buy(mk_email=True)
        self.assertEqual(self.rows()[0]["confirm_sent_at"], first)
        self.clock.t += 24 * 3600
        self.buy(mk_email=True)
        self.assertNotEqual(self.rows()[0]["confirm_sent_at"], first)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(len([n for n in os.listdir(self.outbox) if n.startswith("consent-")]), 1)

    def test_the_venue_can_turn_it_off(self):
        self.doi(False)
        page = self.req("GET", f"/e/{self.ev['id']}").text
        self.assertNotIn('id="mk-email-hint"', page)
        r = self.buy(mk_email=True)
        self.assertEqual(r.json()["marketing"], {"email": "subscribed"})
        row = self.rows()[0]
        self.assertIsNotNone(row["confirmed_at"])
        self.assertEqual(row["double_opt_in"], 0)
        self.assertNotIn(i18n.RO["consent.v1_doi"], row["wording"])
        self.assertFalse(os.path.exists(os.path.join(self.outbox, f"consent-{row['id']}.eml")))
        self.assertEqual(len(self.audience().json()["contacts"]), 1)

    def test_settings_default_and_validation(self):
        j = self.req("GET", "/api/venues/me/marketing", headers=self.h()).json()
        self.assertEqual(j["settings"], {"email_double_opt_in": True, "privacy_url": None})
        self.assertFalse(j["sending_available"])
        r = self.req("PUT", "/api/venues/me/marketing", headers=self.h(), body={"email_double_opt_in": "no"})
        self.assertEqual((r.status, r.json()["field"]), (400, "email_double_opt_in"))


# ============================================================================ unsubscribe links
class Unsubscribe(ConsentCase):
    def setUp(self):
        super().setUp()
        self.buy(mk_sms=True)
        self.cid = self.rows()[0]["id"]
        self.tok = self.token("unsubscribe", self.cid)

    def test_get_asks_post_does_it_and_repeats_are_harmless(self):
        page = self.req("GET", f"/unsubscribe/{self.tok}")
        self.assertEqual(page.status, 200)
        text = html.unescape(page.text)
        self.assertIn(i18n.RO["consent.unsub_q"].format(venue="Club QA", by="prin SMS"), text)
        self.assertIn("+40******456", text)
        self.assertNotIn(E164, text)
        self.assertIn('method="post"', page.text)
        self.assertIn("noindex", page.text)
        self.assertIsNone(self.rows()[0]["withdrawn_at"], "the page itself changes nothing")
        self.assertEqual(self.req("HEAD", f"/unsubscribe/{self.tok}").status, 200)
        self.assertIsNone(self.rows()[0]["withdrawn_at"])
        done = self.req("POST", f"/unsubscribe/{self.tok}")
        self.assertEqual(done.status, 200)
        self.assertIn(i18n.RO["consent.done"].format(venue="Club QA", by="prin SMS"), html.unescape(done.text))
        row = self.rows()[0]
        self.assertEqual(row["withdraw_source"], "unsubscribe_link")
        at = row["withdrawn_at"]
        self.clock.t += 60
        again = self.req("POST", f"/unsubscribe/{self.tok}")
        self.assertEqual(again.status, 200)
        self.assertIn("deja dezabonat", html.unescape(again.text))
        self.assertEqual(self.rows()[0]["withdrawn_at"], at, "idempotent: the first withdrawal stays")
        en = self.req("GET", f"/unsubscribe/{self.tok}?lang=en")
        self.assertIn("already unsubscribed", en.text)
        self.assertIn("by SMS", en.text)

    def test_a_mail_clients_one_click_post_works(self):
        r = self.req("POST", f"/unsubscribe/{self.tok}", raw=b"List-Unsubscribe=One-Click",
                     ctype="application/x-www-form-urlencoded")
        self.assertEqual(r.status, 200)
        self.assertIsNotNone(self.rows()[0]["withdrawn_at"])

    def test_forged_tokens_change_nothing(self):
        raw = bytearray(self.tok.encode())
        raw[-2] = ord("A") if raw[-2] != ord("A") else ord("B")
        other = str(uuid.uuid4())
        mac = self.tok[22:]
        signed_unknown = self.token("unsubscribe", other)
        forged = [bytes(raw).decode(), "A" * 43, "abc", self.tok[:-1], self.tok + "A",
                  ext_consent.base64.urlsafe_b64encode(uuid.UUID(other).bytes).decode().rstrip("=")[:22] + mac[1:] + "A",
                  signed_unknown]
        for bad in forged:
            r = self.req("POST", f"/unsubscribe/{bad}")
            self.assertEqual(r.status, 404, bad)
            self.assertIn(html.escape(i18n.RO["consent.bad_link_h"]), r.text)
        self.assertIsNone(self.rows()[0]["withdrawn_at"])
        self.assertIsNone(self.app.consents.verify("unsubscribe", self.tok.replace(self.tok[-1], "_" if self.tok[-1] != "_" else "-")))

    def test_tokens_never_expire(self):
        self.clock.t += 5 * 365 * 86400
        self.assertEqual(self.req("POST", f"/unsubscribe/{self.tok}").status, 200)
        self.assertIsNotNone(self.rows()[0]["withdrawn_at"])

    def test_withdrawal_is_final_until_a_new_opt_in(self):
        self.req("POST", f"/unsubscribe/{self.tok}")
        self.assertEqual(self.audience().json()["contacts"], [])
        self.clock.t += 3600
        self.buy(email_addr="ana2@example.ro", mk_sms=True)       # same phone ticks again at a later checkout
        rows = self.rows()
        self.assertEqual(len(rows), 2)
        self.assertIsNotNone(rows[0]["withdrawn_at"])
        self.assertIsNone(rows[1]["withdrawn_at"])
        self.assertNotEqual(rows[0]["id"], rows[1]["id"])
        self.assertIn("deja dezabonat", html.unescape(self.req("GET", f"/unsubscribe/{self.tok}").text),
                      "the old link stays on the old consent")
        self.assertEqual(len(self.audience().json()["contacts"]), 1)

    def test_ticking_again_refreshes_the_one_active_consent(self):
        first = self.rows()[0]
        self.clock.t += 3600
        r = self.buy(email_addr="ana@example.ro", mk_sms=True)
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], first["id"])
        self.assertEqual(rows[0]["first_given_at"], first["given_at"])
        self.assertGreater(rows[0]["given_at"], first["given_at"])
        self.assertEqual(rows[0]["order_id"], r.json()["order_id"])

    def test_the_public_helpers_for_a_future_sender(self):
        url = ext_consent.unsubscribe_url(self.app, self.cid)
        self.assertEqual(url, f"{BASE}/unsubscribe/{self.tok}")
        self.assertEqual(ext_consent.list_unsubscribe_headers(self.app, self.cid),
                         [("List-Unsubscribe", f"<{url}>"), ("List-Unsubscribe-Post", "List-Unsubscribe=One-Click")])


# ============================================================================ the ticket page and 'manage preferences'
class Manage(ConsentCase):
    def setUp(self):
        super().setUp()
        self.free = self.event(self.key, title="Gratis", price=0)
        r = self.buy(self.free, mk_email=True, mk_sms=True)
        self.order = r.json()["order_id"]

    def test_the_ticket_page_links_to_the_preferences(self):
        page = self.req("GET", f"/t/{self.order}").text
        self.assertIn(f'href="/t/{self.order}/marketing"', page)
        self.assertIn(i18n.RO["consent.manage_link"], html.unescape(page))

    def test_lists_and_withdraws_without_showing_the_full_contacts(self):
        page = self.req("GET", f"/t/{self.order}/marketing")
        self.assertEqual(page.status, 200)
        text = html.unescape(page.text)
        self.assertIn("a***@example.ro", text)
        self.assertIn("+40******456", text)
        self.assertNotIn("ana@example.ro", text)
        self.assertNotIn(E164, text)
        self.assertIn(i18n.RO["consent.st_pending"], text)
        self.assertEqual(text.count('name="withdraw"'), 2)
        sms = self.rows("channel = 'sms'")[0]
        r = self.req("POST", f"/t/{self.order}/marketing", raw=f"withdraw={sms['id']}".encode(),
                     ctype="application/x-www-form-urlencoded")
        self.assertEqual(r.status, 303)
        self.assertEqual(r.headers["location"], f"/t/{self.order}/marketing?done=sms")
        self.assertEqual(self.rows("channel = 'sms'")[0]["withdraw_source"], "ticket_page")
        after = html.unescape(self.req("GET", f"/t/{self.order}/marketing?done=sms").text)
        self.assertIn(i18n.RO["consent.done"].format(venue="Club QA", by="prin SMS"), after)
        self.assertIn("Dezabonat pe", after)
        self.assertEqual(after.count('name="withdraw"'), 1)

    def test_an_unknown_order_is_not_found(self):
        self.assertEqual(self.req("GET", f"/t/{uuid.uuid4()}/marketing").status, 404)


# ============================================================================ venues never share consents
class Isolation(ConsentCase):
    def setUp(self):
        super().setUp()
        self.key_b = self.venue()
        self.rename(self.key_b, "Teatrul Mic", 99)
        self.ev_b = self.event(self.key_b, title="Piesă", price=3000)
        self.vid_b = self.req("GET", "/api/venues/me", headers=self.h(self.key_b)).json()["venue_id"]
        self.doi(False)
        self.doi(False, self.key_b)

    def test_the_same_buyer_at_two_venues_has_two_independent_consents(self):
        free_a = self.event(self.key, title="Gratis A", price=0)
        order_a = self.buy(free_a, mk_email=True, mk_sms=True).json()["order_id"]
        self.buy(self.ev_b, mk_email=True, mk_sms=True)
        self.buy(email_addr="only-a@example.ro", phone="0733 123 457", mk_email=True)
        a = {(c["channel"], c["contact"]) for c in self.audience().json()["contacts"]}
        b = {(c["channel"], c["contact"]) for c in self.audience(self.key_b).json()["contacts"]}
        self.assertEqual(a, {("email", "ana@example.ro"), ("sms", E164), ("email", "only-a@example.ro")})
        self.assertEqual(b, {("email", "ana@example.ro"), ("sms", E164)})
        row_b = self.rows("venue_id = ? AND channel = 'email'", (self.vid_b,))[0]
        self.assertIn("Teatrul Mic", row_b["wording"])
        self.assertNotIn("Club QA", row_b["wording"])
        # withdrawing at A leaves B alone
        row_a = self.rows("venue_id = ? AND channel = 'email' AND contact = 'ana@example.ro'", (self.vid,))[0]
        self.req("POST", f"/unsubscribe/{self.token('unsubscribe', row_a['id'])}")
        self.assertIsNone(self.rows("id = ?", (row_b["id"],))[0]["withdrawn_at"])
        self.assertEqual(self.audience(self.key_b).json()["counts"]["email"], 1)
        # the preferences page of an A order shows A only
        page = html.unescape(self.req("GET", f"/t/{order_a}/marketing").text)
        self.assertIn("Club QA", page)
        self.assertNotIn("Teatrul Mic", page)
        self.assertNotIn(row_b["id"], page)

    def test_idor_a_consent_of_another_venue_or_contact_cannot_be_withdrawn_from_an_order(self):
        free_a = self.event(self.key, title="Gratis A", price=0)
        order_a = self.buy(free_a, mk_sms=True).json()["order_id"]
        self.buy(self.ev_b, mk_sms=True)                               # same phone, venue B
        self.buy(email_addr="z@example.ro", phone="0733 123 457", mk_sms=True)   # venue A, another phone
        row_b = self.rows("venue_id = ?", (self.vid_b,))[0]
        other = self.rows("contact = '+40733123457'")[0]
        for target in (row_b["id"], other["id"], "x" * 36, str(uuid.uuid4()), ""):
            r = self.req("POST", f"/t/{order_a}/marketing", raw=f"withdraw={target}".encode(),
                         ctype="application/x-www-form-urlencoded")
            self.assertEqual(r.status, 404, target)
        self.assertIsNone(self.rows("id = ?", (row_b["id"],))[0]["withdrawn_at"])
        self.assertIsNone(self.rows("id = ?", (other["id"],))[0]["withdrawn_at"])

    def test_idor_venue_endpoints_need_the_right_key(self):
        self.buy(mk_sms=True)
        for path in ("/api/venues/me/audience", "/api/venues/me/audience.csv?channel=sms", "/api/venues/me/marketing"):
            self.assertEqual(self.req("GET", path).status, 401, path)
            self.assertEqual(self.req("GET", path, headers={"X-Venue-Key": "kv_wrong"}).status, 401, path)
        self.assertEqual(self.req("PUT", "/api/venues/me/marketing", body={"email_double_opt_in": False}).status, 401)
        self.assertEqual(self.audience(self.key_b).json()["contacts"], [])
        csv_b = self.req("GET", "/api/venues/me/audience.csv?channel=sms", headers=self.h(self.key_b)).text
        self.assertNotIn(E164[1:], csv_b)
        self.assertEqual(self.req("GET", "/api/venues/me/marketing", headers=self.h(self.key_b)).json()["counts"],
                         {"email": 0, "sms": 0, "email_pending": 0})


# ============================================================================ the audience and the CSV
class Audience(ConsentCase):
    def setUp(self):
        super().setUp()
        self.buy(email_addr="confirmed@example.ro", phone="0733 123 457", mk_email=True, mk_sms=True)
        self.buy(email_addr="pending@example.ro", mk_email=True)
        self.buy(email_addr="gone@example.ro", phone="0744 123 458", mk_sms=True)
        conf = self.rows("contact = 'confirmed@example.ro'")[0]
        self.req("POST", f"/consent/confirm/{self.token('confirm', conf['id'])}")
        gone = self.rows("contact = '+40744123458'")[0]
        self.req("POST", f"/unsubscribe/{self.token('unsubscribe', gone['id'])}")

    def test_only_confirmed_and_not_withdrawn(self):
        j = self.audience().json()
        self.assertEqual([(c["channel"], c["contact"]) for c in j["contacts"]],
                         [("email", "confirmed@example.ro"), ("sms", "+40733123457")])
        self.assertEqual(j["counts"], {"email": 1, "sms": 1, "email_pending": 1})
        for c in j["contacts"]:
            self.assertEqual(c["source"], "checkout")
            self.assertTrue(c["given_at"])
            self.assertTrue(c["unsubscribe_url"].startswith(f"{BASE}/unsubscribe/"))
            self.assertNotIn("order_id", c, "an order id opens the tickets: never in the list")
        self.assertEqual([c["contact"] for c in self.audience(query="?channel=sms").json()["contacts"]], ["+40733123457"])
        r = self.audience()
        self.assertEqual(r.headers["cache-control"], "no-store")
        dash = self.req("GET", "/api/venues/me/marketing", headers=self.h()).json()
        self.assertEqual(dash["counts"], {"email": 1, "sms": 1, "email_pending": 1})

    def test_pagination_and_bad_parameters(self):
        p1 = self.audience(query="?limit=1").json()
        self.assertEqual((len(p1["contacts"]), p1["more"]), (1, True))
        p2 = self.audience(query="?limit=1&offset=1").json()
        self.assertEqual((len(p2["contacts"]), p2["more"]), (1, False))
        self.assertNotEqual(p1["contacts"][0]["contact"], p2["contacts"][0]["contact"])
        for q in ("?limit=0", "?limit=1001", "?limit=x", "?offset=-1"):
            self.assertEqual(self.audience(query=q).status, 400, q)
        r = self.audience(query="?channel=fax")
        self.assertEqual((r.status, r.json()["field"]), (400, "channel"))
        self.assertEqual(self.req("GET", "/api/venues/me/audience.csv", headers=self.h()).status, 400,
                         "the export is per channel")

    def test_csv_export(self):
        r = self.req("GET", "/api/venues/me/audience.csv?channel=sms", headers=self.h())
        self.assertEqual(r.status, 200)
        self.assertTrue(r.headers["content-type"].startswith("text/csv"))
        self.assertIn("attachment;", r.headers["content-disposition"])
        self.assertEqual(r.headers["cache-control"], "no-store")
        table = list(csv.reader(io.StringIO(r.text)))
        self.assertEqual(table[0], ["channel", "contact", "given_at", "confirmed_at", "source", "language", "unsubscribe_url"])
        self.assertEqual(len(table), 2)
        self.assertEqual(table[1][1], "+40733123457", "a plain E.164 phone stays usable")


class CsvInjection(ConsentCase):
    def test_cells_a_spreadsheet_would_run_are_neutralised(self):
        n = ext_consent.neutralise_cell
        for raw in ("=1+2", "+40722", "-5", "@SUM(A1)", "\tx", "\rx", "=HYPERLINK(\"http://x\")"):
            self.assertEqual(n(raw), "'" + raw)
        for raw in ("safe", "a=b", "2030-06-01", "", "'quoted", "+40722123456", "+12025550123"):
            self.assertEqual(n(raw), raw)
        for raw in ("+40722123456=1", "+4072a", "+0123456789", "+40 722 123 456"):
            self.assertEqual(n(raw), "'" + raw, raw)  # anything but a clean E.164 number keeps the guard
        self.assertEqual(n(None), "")

    def test_hostile_email_addresses_in_the_export(self):
        self.doi(False)
        hostile = ["=1+2@example.ro", "-cmd@example.ro", "+sum@example.ro", "x,\"y\"@example.ro"]
        stored = []
        for addr in hostile:
            r = self.buy(email_addr=addr, mk_email=True)
            if r.status == 200:
                stored.append(addr.lower())
        self.assertIn("=1+2@example.ro", stored)
        text = self.req("GET", "/api/venues/me/audience.csv?channel=email", headers=self.h()).text
        rows = list(csv.reader(io.StringIO(text)))[1:]
        contacts = [r[1] for r in rows]
        for addr in stored:
            self.assertIn(("'" + addr) if addr[0] in "=+-@" else addr, contacts)
        for r in rows:
            for cell in r:
                self.assertFalse(cell.startswith(("=", "+", "-", "@", "\t", "\r")), cell)


# ============================================================================ rate limits
class RateLimits(ConsentCase):
    limits = dict(ConsentCase.limits, consent_audience=(2, 600), consent_export=(1, 3600), consent_token_fail=(3, 600),
                  consent_manage=(2, 600))

    def test_audience_and_export_are_limited_per_venue(self):
        self.assertEqual(self.audience().status, 200)
        self.assertEqual(self.audience().status, 200)
        r = self.audience()
        self.assertEqual(r.status, 429)
        self.assertIn("retry-after", r.headers)
        other = self.venue()
        self.assertEqual(self.audience(other).status, 200, "per venue")
        self.assertEqual(self.req("GET", "/api/venues/me/audience.csv?channel=email", headers=self.h()).status, 200)
        self.assertEqual(self.req("GET", "/api/venues/me/audience.csv?channel=email", headers=self.h()).status, 429)

    def test_wrong_links_are_limited_per_ip(self):
        self.buy(mk_sms=True)
        good = self.token("unsubscribe", self.rows()[0]["id"])
        for _ in range(3):
            self.assertEqual(self.req("GET", "/unsubscribe/" + "B" * 43, ip="10.9.9.9").status, 404)
        self.assertEqual(self.req("GET", f"/unsubscribe/{good}", ip="10.9.9.9").status, 429)
        self.assertEqual(self.req("GET", f"/unsubscribe/{good}", ip="10.9.9.8").status, 200)

    def test_withdrawals_from_the_ticket_page_are_limited(self):
        free = self.event(self.key, title="Gratis", price=0)
        order = self.buy(free, mk_sms=True).json()["order_id"]
        for _ in range(2):
            self.req("POST", f"/t/{order}/marketing", raw=b"withdraw=x", ctype="application/x-www-form-urlencoded")
        r = self.req("POST", f"/t/{order}/marketing", raw=b"withdraw=x", ctype="application/x-www-form-urlencoded")
        self.assertEqual(r.status, 429)


# ============================================================================ privacy: evidence, logs, the privacy page
class Privacy(ConsentCase):
    def test_no_raw_ip_or_user_agent_is_stored(self):
        ip, ua = "203.0.113.77", "Mozilla/5.0 (KronTest) Secret-UA-123"
        self.buy(mk_email=True, mk_sms=True, ip=ip, headers={"User-Agent": ua})
        rows = self.rows()
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertRegex(row["ip_hash"], r"^[0-9a-f]{64}$")
            self.assertRegex(row["user_agent_hash"], r"^[0-9a-f]{64}$")
            self.assertNotEqual(row["ip_hash"], hashlib.sha256(ip.encode()).hexdigest(), "keyed, not a bare hash")
        self.assertEqual(rows[0]["ip_hash"], self.app.consents.keyed_hash("ip", ip), "re-checkable with the key")
        c = db.connect(self.engine.db_path)
        try:
            tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
            for t in tables:
                for r in c.execute(f'SELECT * FROM "{t}"'):
                    for v in tuple(r):
                        self.assertNotIn(ip, str(v), t)
                        self.assertNotIn("Secret-UA", str(v), t)
        finally:
            c.close()

    def test_logs_never_carry_contact_values(self):
        with self.assertLogs("kronvenue", "INFO") as cm:
            self.buy(mk_email=True, mk_sms=True)
            self.audience()
            self.req("GET", "/api/venues/me/audience.csv?channel=sms", headers=self.h())
            sms = self.rows("channel = 'sms'")[0]
            self.req("POST", f"/unsubscribe/{self.token('unsubscribe', sms['id'])}")
        out = "\n".join(cm.output)
        self.assertIn("marketing consent given", out)
        self.assertIn("marketing audience read", out)
        for secret in ("ana@example.ro", E164, "722123456", "Ana Pop"):
            self.assertNotIn(secret, out)

    def test_the_privacy_page_is_a_marked_template_until_the_venue_gives_its_own(self):
        r = self.req("GET", f"/privacy/{self.vid}")
        self.assertEqual(r.status, 200)
        text = html.unescape(r.text)
        self.assertIn(i18n.RO["consent.pp_template"].format(venue="Club QA"), text)
        self.assertIn("[de completat", text)
        self.assertIn("Club QA", text)
        self.assertIn("noindex", r.text)
        en = html.unescape(self.req("GET", f"/privacy/{self.vid}?lang=en").text)
        self.assertIn("Template, not legal advice.", en)
        self.assertEqual(self.req("GET", f"/privacy/{uuid.uuid4()}").status, 404)
        self.assertEqual(self.req("GET", "/privacy/no-such-site").status, 404)

    def test_a_white_label_site_gives_the_slug_and_the_contact(self):
        r = self.req("PUT", "/api/venues/me/site", headers=self.h(), body={
            "slug": "club-qa", "display_name": "Club QA", "contact": {"email": "date@club-qa.ro"}})
        self.assertIn(r.status, (200, 201), r.text)
        page = self.req("GET", f"/e/{self.ev['id']}").text
        self.assertIn('href="/privacy/club-qa"', page)
        pp = self.req("GET", "/privacy/club-qa")
        self.assertEqual(pp.status, 200)
        self.assertIn("mailto:date@club-qa.ro", pp.text)
        self.assertIn('href="/v/club-qa"', pp.text)

    def test_the_venue_can_link_its_own_privacy_notice(self):
        own = "https://club-qa.ro/confidentialitate"
        r = self.req("PUT", "/api/venues/me/marketing", headers=self.h(), body={"privacy_url": own})
        self.assertEqual(r.status, 200, r.text)
        page = self.req("GET", f"/e/{self.ev['id']}").text
        self.assertIn(f'href="{own}" target="_blank" rel="noopener noreferrer"', page)
        self.buy(mk_sms=True)
        self.assertIn(f"<{own}>", self.rows()[0]["wording"])
        pp = self.req("GET", f"/privacy/{self.vid}").text
        self.assertIn(own, pp)
        self.assertNotIn(html.escape(i18n.RO["consent.pp_template"].format(venue="Club QA")), pp)
        for bad in ("http://club-qa.ro/p", "javascript:alert(1)", "https://", "https://user:pw@club-qa.ro/",
                    "https://club-qa.ro/a b", 'https://x.ro/"><script>', "https://localhost/", 5, "https://" + "a" * 300 + ".ro"):
            r = self.req("PUT", "/api/venues/me/marketing", headers=self.h(), body={"privacy_url": bad})
            self.assertEqual((r.status, r.json().get("field")), (400, "privacy_url"), bad)
        r = self.req("PUT", "/api/venues/me/marketing", headers=self.h(), body={"privacy_url": "  "})
        self.assertEqual(r.json()["settings"]["privacy_url"], None, "blank clears it")


# ============================================================================ texts
class Texts(unittest.TestCase):
    def test_romanian_and_english_have_the_same_keys_and_placeholders(self):
        ro = {k for k in i18n.RO if k.startswith("consent.")}
        en = {k for k in i18n.EN if k.startswith("consent.")}
        self.assertEqual(ro, en)
        self.assertGreater(len(ro), 40)
        ph = re.compile(r"\{(\w+)\}")
        for k in ro:
            self.assertTrue(i18n.RO[k].strip() and i18n.EN[k].strip(), k)
            self.assertEqual(sorted(ph.findall(i18n.RO[k])), sorted(ph.findall(i18n.EN[k])), k)
        self.assertEqual(i18n.missing_keys(), {"ro_only": [], "en_only": []})

    @staticmethod
    def read(*parts):
        with open(os.path.join(os.path.dirname(ext_consent.__file__), *parts), encoding="utf-8") as f:
            return f.read()

    def test_every_key_the_code_uses_exists(self):
        src = self.read("ext_consent.py") + self.read("web", "static", "consentdash.js")
        used = set(re.findall(r"['\"](consent\.[a-z0-9_]+)['\"]", src))
        self.assertIn("consent.dash_counts", used)
        for k in used:
            if not k.endswith("_"):
                self.assertIn(k, i18n.RO, k)
        for v in ext_consent.VERSIONS:
            for part in ("h", "email", "sms", "doi", "explain", "privacy"):
                self.assertIn(f"consent.{v}_{part}", i18n.RO)

    def test_the_dashboard_script_builds_no_markup_from_text(self):
        js = self.read("web", "static", "consentdash.js")
        for bad in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
            self.assertNotIn(bad, js)


if __name__ == "__main__":
    unittest.main()
