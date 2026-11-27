"""The age check (kronvenue/age.py): the pure rules and their RO/EN texts, the "contains alcohol (18+)" flag of items and perks, the
event's age limit, the buyer's tick at checkout (refused without it, stored with it), the flag on vouchers, and what the station
page, the POS and the door scanner get so they can show "Check age: 18+"."""
import os
import re
import sqlite3
import sys
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from bundle_support import BundleApiBase, uid  # noqa: E402

from kronvenue import age, bundles_core, db, i18n  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "kronvenue" / "web"
BEER = {"label_ro": "Bere gratuită", "label_en": "Free beer", "qty": 1, "station_kind": "bar", "age_restricted": True}
SODA = {"label_ro": "Suc gratuit", "label_en": "Free soda", "qty": 1, "station_kind": "bar"}


# --------------------------------------------------------------------------- the pure rules
class Rules(unittest.TestCase):
    def test_a_limit_is_none_16_or_18(self):
        for value, want in ((None, None), ("", None), (0, None), (16, 16), (18, 18), ("16", 16), ("18", 18), (" 18 ", 18)):
            with self.subTest(value=value):
                self.assertEqual(age.clean_min_age(value), want)

    def test_anything_else_is_refused(self):
        for value in (17, 21, -1, True, False, "abc", "18+", "17", 18.0, 16.5, [], {}, "١٨", "1_8"):
            with self.subTest(value=value):
                with self.assertRaises(age.AgeError) as cm:
                    age.clean_min_age(value)
                self.assertEqual((cm.exception.code, cm.exception.key), ("bad_input", "age.err_limit"))

    def test_the_age_to_confirm_is_the_higher_of_the_event_limit_and_the_item_rule(self):
        cases = [(None, False, None), (None, True, 18), (16, False, 16), (16, True, 18), (18, False, 18), (18, True, 18), (0, False, None)]
        for limit, flagged, want in cases:
            with self.subTest(limit=limit, flagged=flagged):
                self.assertEqual(age.required_age(limit, flagged), want)

    def test_only_json_true_confirms(self):
        age.check_confirmation(None, None)           # nothing to confirm: anything passes
        age.check_confirmation(None, "no")
        age.check_confirmation(18, True)
        for given in (None, False, "true", "on", 1, 0, "", [], {}):
            with self.subTest(given=given):
                with self.assertRaises(age.AgeError) as cm:
                    age.check_confirmation(18, given)
                self.assertEqual((cm.exception.code, cm.exception.key, cm.exception.params), ("age_required", "age.err_required", {"n": 18}))

    def test_a_voucher_shows_the_item_age_only_when_flagged(self):
        self.assertEqual((age.voucher_age(1), age.voucher_age(True), age.voucher_age(0), age.voucher_age(None)), (18, 18, None, None))

    def test_the_sentence_the_buyer_ticks_names_the_age_in_both_languages(self):
        self.assertEqual(age.confirm_text("ro", 18), "Confirm că am cel puțin 18 de ani.")
        self.assertEqual(age.confirm_text("en", 16), "I confirm that I am 16 or older.")
        self.assertEqual(age.WORDING_VERSION, "age-1")

    def test_both_languages_have_the_same_keys_and_placeholders(self):
        ro = {k: v for k, v in i18n.RO.items() if k.startswith("age.")}
        en = {k: v for k, v in i18n.EN.items() if k.startswith("age.")}
        self.assertEqual(set(ro), set(en))
        self.assertGreater(len(ro), 10)
        for key in ro:
            with self.subTest(key=key):
                self.assertEqual(sorted(re.findall(r"\{(\w+)\}", ro[key])), sorted(re.findall(r"\{(\w+)\}", en[key])))
                self.assertTrue(ro[key].strip() and en[key].strip())

    def test_the_static_pages_say_the_same_words_as_age_py(self):
        """The station page and the door scanner have their own small word lists (they run without i18n.js); the banner is
        the one text all five places share, so a change in age.py that is not copied there fails here."""
        for rel in ("station/station.js", "scan/scan.js"):
            text = (WEB / rel).read_text(encoding="utf-8")
            found = re.findall(r"age_check: '([^']*)'", text)
            with self.subTest(file=rel):
                self.assertEqual(found, [i18n.RO["age.banner"], i18n.EN["age.banner"]])
        self.assertIn("t('age.banner'", (WEB / "pos" / "pos.js").read_text(encoding="utf-8"), "the till uses the server's word list")


# --------------------------------------------------------------------------- over HTTP
class AgeCase(BundleApiBase):
    def setUp(self):
        super().setUp()
        self.n_orders = 0

    # ------------------------------------------------------------------ helpers
    def beer(self, **kw):
        kw.setdefault("age_restricted", True)
        return self.make_item("Bere", name_en="Beer", category="concession", sizes=(("", None),), price_bani=1200,
                              option_name_ro="", option_name_en="", **kw)

    def popcorn(self):
        return self.make_item("Popcorn", category="concession", sizes=(("", None),), price_bani=1000, option_name_ro="", option_name_en="")

    def bundle_with(self, item, **kw):
        return self.make_bundle(item, items=[{"item_id": item["id"], "qty": 1}], **kw)

    def line(self, bundle, qty=1):
        return [{"kind": "bundle", "bundle_id": bundle["id"], "qty": qty, "choices": {}}]

    def limit(self, ev, value, h=None):
        return self.req("PUT", f"/api/age/events/{ev['id']}", headers=h or self.h, body={"min_age": value})

    def db(self):
        return self.engine._conn()

    def n_orders_in_db(self):
        return self.db().execute("SELECT COUNT(*) FROM orders").fetchone()[0]

    def confirmation(self, order_id):
        row = self.db().execute("SELECT * FROM age_confirmations WHERE order_id = ?", (order_id,)).fetchone()
        return None if row is None else dict(row)

    def buy_with(self, ev, lines, tick=None, **kw):
        body = {"age_confirmed": tick} if tick is not None else {}
        return self.buy(ev, lines, **body, **kw)

    def station(self, kind="bar"):
        r = self.req("POST", "/api/stations", headers=self.h, body={"name": f"Post {kind}", "kind": kind})
        self.assertEqual(r.status, 201, r.text)
        login = self.req("POST", "/api/station/login", body={"venue_id": self.vid, "code": r.json()["code"]})
        self.assertEqual(login.status, 200, login.text)
        return {"Authorization": f"Bearer {login.json()['session']}"}

    def redeem(self, auth, token):
        r = self.req("POST", "/api/station/redeem", headers=auth, body={"token": token})
        self.assertEqual(r.status, 200, r.text)
        return r.json()

    def vouchers(self, order_id):
        return self.req("GET", f"/api/orders/{order_id}/vouchers").json()["vouchers"]


class Flag(AgeCase):
    def test_the_flag_is_an_explicit_checkbox_and_never_guessed_from_a_name(self):
        beer = self.beer(age_restricted=False)                         # called "Beer" but not ticked: not restricted
        self.assertIs(beer["age_restricted"], False)
        wine = self.make_item("Vin", category="concession", sizes=(("", None),))   # not even mentioned: false
        self.assertIs(wine["age_restricted"], False)
        ticked = self.beer()
        self.assertIs(ticked["age_restricted"], True)
        self.assertIs(self.req("GET", f"/api/merch/items/{ticked['id']}", headers=self.h).json()["age_restricted"], True)
        listed = {i["id"]: i["age_restricted"] for i in self.req("GET", "/api/merch/items", headers=self.h).json()["items"]}
        self.assertEqual(listed, {beer["id"]: False, wine["id"]: False, ticked["id"]: True})

    def test_the_flag_round_trips_through_an_update(self):
        item = self.beer()
        for value in (False, True, False):
            r = self.req("PATCH", f"/api/merch/items/{item['id']}", headers=self.h, body={"age_restricted": value})
            self.assertEqual((r.status, r.json()["age_restricted"]), (200, value), r.text)
        r = self.req("PATCH", f"/api/merch/items/{item['id']}", headers=self.h, body={"price_bani": 1500})
        self.assertIs(r.json()["age_restricted"], False, "another edit leaves the flag alone")

    def test_only_true_or_false_is_taken(self):
        item = self.beer()
        for bad in ("yes", 1, "true", None, [], {}):
            with self.subTest(bad=bad):
                r = self.req("PATCH", f"/api/merch/items/{item['id']}", headers=self.h, body={"age_restricted": bad})
                self.assertEqual((r.status, r.json()["error"], r.json()["field"]), (400, "bad_input", "age_restricted"), r.text)
        r = self.post("/api/merch/items", {"name_ro": "Bere", "category": "concession", "price_bani": 900, "age_restricted": "da"})
        self.assertEqual((r.status, r.json()["field"]), (400, "age_restricted"))
        self.assertIs(self.req("GET", f"/api/merch/items/{item['id']}", headers=self.h).json()["age_restricted"], True)

    def test_another_venue_cannot_change_the_flag(self):
        item = self.beer()
        r = self.req("PATCH", f"/api/merch/items/{item['id']}", headers=self.oh, body={"age_restricted": False})
        self.assertEqual(r.status, 404)
        self.assertIs(self.req("GET", f"/api/merch/items/{item['id']}", headers=self.h).json()["age_restricted"], True)

    def test_templates_never_ship_a_flag(self):
        for tpl in self.req("GET", "/api/bundles/templates", headers=self.h).json()["templates"]:
            r = self.req("POST", f"/api/bundles/templates/{tpl['key']}", headers=self.h)
            self.assertEqual(r.status, 201, r.text)
            self.assertEqual([i["age_restricted"] for i in r.json()["items"]], [False] * len(r.json()["items"]), tpl["key"])
            self.assertEqual([p["age_restricted"] for p in r.json()["bundle"]["perks"]], [False] * len(r.json()["bundle"]["perks"]), tpl["key"])

    def test_a_perk_such_as_a_free_beer_carries_its_own_flag(self):
        b = self.make_bundle(self.popcorn(), perks=[BEER, SODA])
        self.assertEqual([(p["label_en"], p["age_restricted"]) for p in b["perks"]], [("Free beer", True), ("Free soda", False)])
        again = self.req("GET", f"/api/bundles/{b['id']}", headers=self.h).json()
        self.assertEqual([p["age_restricted"] for p in again["perks"]], [True, False])
        r = self.req("PATCH", f"/api/bundles/{b['id']}", headers=self.h, body={"perks": [{**BEER, "age_restricted": False}]})
        self.assertEqual([p["age_restricted"] for p in r.json()["perks"]], [False])
        bad = self.req("PATCH", f"/api/bundles/{b['id']}", headers=self.h, body={"perks": [{**BEER, "age_restricted": "x"}]})
        self.assertEqual((bad.status, bad.json()["field"]), (400, "perks"))


class Quote(AgeCase):
    def public(self, ev=None):
        return self.req("GET", f"/api/public/events/{(ev or self.std)['id']}/bundles").json()

    def test_the_buyer_data_marks_what_needs_the_age_and_gives_the_event_limit(self):
        beer, corn = self.beer(), self.popcorn()
        with_beer = self.bundle_with(beer, name_ro="Cu bere", price_bani=9000)
        plain = self.bundle_with(corn, name_ro="Fără alcool", price_bani=9000)
        perked = self.make_bundle(corn, name_ro="Cu perk", perks=[BEER], price_bani=9500)
        addon = self.beer(addon=True)
        j = self.public()
        by = {b["name"]: b for b in j["bundles"]}
        self.assertEqual({n: b["age_restricted"] for n, b in by.items()}, {"Cu bere": True, "Fără alcool": False, "Cu perk": True})
        self.assertEqual([(i["name"], i["age_restricted"]) for i in by["Cu bere"]["items"]], [("Bere", True)])
        self.assertEqual([(p["label"], p["age_restricted"]) for p in by["Cu perk"]["perks"]], [("Bere gratuită", True)])
        self.assertEqual([(a["id"], a["age_restricted"]) for a in j["addons"]], [(addon["id"], True)])
        self.assertIsNone(j["min_age"])
        self.assertEqual(self.limit(self.std, 16).status, 200)
        self.assertEqual(self.public()["min_age"], 16)
        self.assertIsNotNone(plain)

    def quote(self, lines, qty=0):
        r = self.req("POST", f"/api/public/events/{self.std['id']}/bundle-quote", body={"qty": qty, "lines": lines})
        self.assertEqual(r.status, 200, r.text)
        return r.json()

    def test_the_quote_says_which_age_to_confirm(self):
        pack = self.bundle_with(self.beer(), price_bani=9000)
        soft = self.bundle_with(self.popcorn(), price_bani=9000)
        self.assertEqual(self.quote(self.line(pack))["age"], 18)
        self.assertIsNone(self.quote(self.line(soft))["age"])
        self.assertIsNone(self.quote([], qty=2)["age"])
        self.limit(self.std, 16)
        self.assertEqual(self.quote([], qty=2)["age"], 16)
        self.assertEqual(self.quote(self.line(soft))["age"], 16)
        self.assertEqual(self.quote(self.line(pack))["age"], 18, "the item's 18 beats the event's 16")


class Checkout(AgeCase):
    def test_a_flagged_item_needs_the_tick_and_nothing_is_sold_without_it(self):
        beer = self.beer()
        pack = self.bundle_with(beer, price_bani=9000, stock=3)
        for tick in (None, False, "true", 1, "on"):
            with self.subTest(tick=tick):
                r = self.buy_with(self.std, self.line(pack), tick=tick, idem=f"idem-a-{uid().replace('-', '')}")
                self.assertEqual((r.status, r.json()["error"], r.json()["field"], r.json()["age"]), (400, "age_required", "age_confirmed", 18), r.text)
                self.assertEqual(r.json()["message"], i18n.RO["age.err_required"].format(n=18))
        self.assertEqual(self.n_orders_in_db(), 0)
        self.assertEqual(self.req("GET", f"/api/bundles/{pack['id']}", headers=self.h).json()["stock"], 3, "no stock was taken")
        r = self.buy_with(self.std, self.line(pack), tick=True, qs="?lang=en")
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual(self.n_orders_in_db(), 1)
        self.assertEqual(self.req("GET", f"/api/bundles/{pack['id']}", headers=self.h).json()["stock"], 2)

    def test_the_refusal_comes_in_the_buyers_language(self):
        pack = self.bundle_with(self.beer(), price_bani=9000)
        r = self.buy_with(self.std, self.line(pack), qs="?lang=en")
        self.assertEqual(r.json()["message"], i18n.EN["age.err_required"].format(n=18))

    def test_the_tick_is_stored_with_the_order(self):
        pack = self.bundle_with(self.beer(), price_bani=9000)
        r = self.buy_with(self.std, self.line(pack), tick=True, qs="?lang=en", idem="idem-store-1")
        order_id = r.json()["order_id"]
        row = self.confirmation(order_id)
        self.assertEqual((row["age"], row["reason"], row["wording_version"], row["lang"]), (18, "item", age.WORDING_VERSION, "en"))
        self.assertEqual(row["wording"], "I confirm that I am 18 or older.", "the exact sentence, in the buyer's language")
        datetime.fromisoformat(row["confirmed_at"].replace("Z", "+00:00"))
        again = self.buy_with(self.std, self.line(pack), tick=True, qs="?lang=en", idem="idem-store-1")
        self.assertEqual((again.status, again.json()["order_id"]), (200, order_id), "a replay is the same order")
        self.assertEqual(self.db().execute("SELECT COUNT(*) FROM age_confirmations").fetchone()[0], 1, "and one record")
        ro = self.buy_with(self.std, self.line(pack), tick=True, qs="?lang=ro", email="ro@example.ro")
        self.assertEqual(self.confirmation(ro.json()["order_id"])["wording"], "Confirm că am cel puțin 18 de ani.")

    def test_the_stored_sentence_is_the_one_the_form_showed(self):
        """The browser posts to /api/checkout without a language of its own; the box says which language it showed."""
        pack = self.bundle_with(self.beer(), price_bani=9000)
        r = self.buy_with(self.std, self.line(pack), tick=True, age_lang="en", idem="idem-lang-en-000001")   # request language: ro
        row = self.confirmation(r.json()["order_id"])
        self.assertEqual((row["lang"], row["wording"]), ("en", "I confirm that I am 18 or older."))
        bad = self.buy_with(self.std, self.line(pack), tick=True, age_lang="xx", idem="idem-lang-xx-000001", email="x@example.ro")
        self.assertEqual(self.confirmation(bad.json()["order_id"])["lang"], "ro", "an unknown language falls back to the request's")
        odd = self.buy_with(self.std, self.line(pack), tick=True, age_lang=["en"], idem="idem-lang-ls-000001", email="y@example.ro")
        self.assertEqual((odd.status, self.confirmation(odd.json()["order_id"])["lang"]), (200, "ro"))

    def test_a_free_beer_perk_asks_for_the_tick_too(self):
        corn = self.popcorn()
        pack = self.make_bundle(corn, items=[{"item_id": corn["id"], "qty": 1}], perks=[BEER], price_bani=9000)
        r = self.buy_with(self.std, self.line(pack))
        self.assertEqual((r.status, r.json()["error"]), (400, "age_required"))
        self.assertEqual(self.buy_with(self.std, self.line(pack), tick=True).status, 200)

    def test_an_add_on_that_contains_alcohol_asks_for_the_tick(self):
        beer = self.beer(addon=True)
        line = [{"kind": "addon", "item_id": beer["id"], "variant_id": beer["variants"][0]["id"], "qty": 1}]
        r = self.buy_with(self.std, line, qty=1)
        self.assertEqual((r.status, r.json()["error"]), (400, "age_required"))
        self.assertEqual(self.buy_with(self.std, line, qty=1, tick=True).status, 200)

    def test_a_food_only_order_with_a_beer_asks_for_the_tick(self):
        pack = self.create_food(self.beer())
        r = self.buy_with(self.std, self.line(pack), qty=0)
        self.assertEqual((r.status, r.json()["error"]), (400, "age_required"))
        ok = self.buy_with(self.std, self.line(pack), qty=0, tick=True)
        self.assertEqual((ok.status, ok.json()["qty"]), (200, 0))
        self.assertEqual(self.confirmation(ok.json()["order_id"])["reason"], "item")

    def create_food(self, item):
        r = self.post("/api/bundles", {"kind": "food", "name_ro": "Bar", "name_en": "Bar", "price_bani": 1500,
                                       "items": [{"item_id": item["id"], "qty": 1}]})
        self.assertEqual(r.status, 201, r.text)
        return r.json()

    def test_nothing_is_asked_when_nothing_needs_it(self):
        pack = self.bundle_with(self.popcorn(), price_bani=9000)
        r = self.buy_with(self.std, self.line(pack))
        self.assertEqual(r.status, 200, r.text)
        self.assertIsNone(self.confirmation(r.json()["order_id"]))
        plain = self.checkout(self.std, 1)
        self.assertEqual(plain.status, 200, plain.text)
        self.assertIsNone(self.confirmation(plain.json()["order_id"]))
        self.assertEqual(self.db().execute("SELECT COUNT(*) FROM age_confirmations").fetchone()[0], 0)

    def test_an_unneeded_tick_is_ignored_and_not_stored(self):
        pack = self.bundle_with(self.popcorn(), price_bani=9000)
        r = self.buy_with(self.std, self.line(pack), tick=True)
        self.assertEqual(r.status, 200)
        self.assertIsNone(self.confirmation(r.json()["order_id"]))

    def test_an_event_limit_asks_plain_ticket_buyers_too(self):
        self.assertEqual(self.limit(self.std, 16).status, 200)
        no = self.checkout(self.std, 1)
        self.assertEqual((no.status, no.json()["error"], no.json()["age"]), (400, "age_required", 16))
        self.assertEqual(self.n_orders_in_db(), 0)
        body = {"event_id": self.std["id"], "email": "buyer@example.ro", "qty": 2, "idempotency_key": "idem-limit-1",
                "age_confirmed": True, "name": "Ion Popescu", "phone": "0722 123 456"}
        r = self.req("POST", "/api/checkout?lang=en", body=body)
        self.assertEqual(r.status, 200, r.text)
        row = self.confirmation(r.json()["order_id"])
        self.assertEqual((row["age"], row["reason"], row["wording"]), (16, "event", "I confirm that I am 16 or older."))

    def test_the_limit_and_a_flagged_item_together_give_18_and_the_reason_both(self):
        self.limit(self.std, 16)
        pack = self.bundle_with(self.beer(), price_bani=9000)
        r = self.buy_with(self.std, self.line(pack), tick=True)
        self.assertEqual(r.status, 200, r.text)
        row = self.confirmation(r.json()["order_id"])
        self.assertEqual((row["age"], row["reason"]), (18, "both"))

    def test_taking_the_limit_off_stops_the_question(self):
        self.limit(self.std, 18)
        self.assertEqual(self.checkout(self.std, 1).status, 400)
        self.assertEqual(self.limit(self.std, None).json(), {"event_id": self.std["id"], "min_age": None})
        self.assertEqual(self.checkout(self.std, 1, idem="k-after-the-limit-00").status, 200)

    def test_a_free_event_asks_as_well(self):
        free = self.event(self.key, price=0)
        self.limit(free, 18)
        self.assertEqual(self.checkout(free, 1).status, 400)

    def test_a_body_that_is_not_a_checkout_is_left_to_the_normal_refusals(self):
        self.limit(self.std, 18)
        for body in ({}, {"event_id": "nope"}, {"event_id": 5}, {"event_id": uid(), "qty": 1}):
            with self.subTest(body=str(body)):
                r = self.req("POST", "/api/checkout", body=body)
                self.assertIn(r.status, (400, 404), r.text)
                self.assertNotEqual(r.json().get("error"), "age_required")

    def test_malformed_lines_get_the_normal_error_not_the_age_one(self):
        self.limit(self.std, 18)
        r = self.buy_with(self.std, "not a list", qty=1)
        self.assertEqual(r.status, 400)
        self.assertNotEqual(r.json()["error"], "age_required")


class Limit(AgeCase):
    def test_the_venue_sets_and_reads_the_limit(self):
        listed = self.req("GET", "/api/age/events", headers=self.h).json()["events"]
        self.assertEqual({e["event_id"]: e["min_age"] for e in listed}[self.std["id"]], None)
        r = self.limit(self.std, 18)
        self.assertEqual((r.status, r.json()), (200, {"event_id": self.std["id"], "min_age": 18}))
        listed = self.req("GET", "/api/age/events", headers=self.h).json()["events"]
        self.assertEqual({e["event_id"]: e["min_age"] for e in listed}[self.std["id"]], 18)
        self.assertEqual(set(listed[0]), {"event_id", "title", "starts_at", "status", "min_age"})
        self.assertEqual(self.engine.get_event(self.std["id"])["min_age"], 18)

    def test_only_16_18_or_none_are_taken(self):
        for bad in (17, 21, True, "x", 18.5, [], {}):
            with self.subTest(bad=bad):
                r = self.limit(self.std, bad)
                self.assertEqual((r.status, r.json()["error"], r.json()["field"]), (400, "bad_input", "min_age"), r.text)
        r = self.req("PUT", f"/api/age/events/{self.std['id']}", headers=self.h, body={})
        self.assertEqual((r.status, r.json()["field"]), (400, "min_age"), "the key must be there (null removes the limit)")
        self.assertIsNone(self.engine.get_event(self.std["id"])["min_age"])

    def test_the_numbers_as_text_are_taken_too(self):
        self.assertEqual(self.limit(self.std, "16").json()["min_age"], 16)

    def test_idor_another_venue_cannot_read_or_set_the_limit(self):
        mine = self.limit(self.std, 18)
        self.assertEqual(mine.status, 200)
        r = self.limit(self.std, None, h=self.oh)
        self.assertEqual((r.status, r.json()["error"]), (404, "not_found"))
        self.assertEqual(self.engine.get_event(self.std["id"])["min_age"], 18)
        other = self.req("GET", "/api/age/events", headers=self.oh).json()["events"]
        self.assertNotIn(self.std["id"], [e["event_id"] for e in other])
        self.assertEqual(self.limit(self.std, 16, h={"X-Venue-Key": "kv_" + "x" * 40}).status, 401)
        self.assertEqual(self.req("PUT", f"/api/age/events/{self.std['id']}", body={"min_age": 16}).status, 401)
        self.assertEqual(self.req("GET", "/api/age/events").status, 401)
        self.assertEqual(self.limit({"id": "nope"}, 18).status, 404)

    def test_the_engine_refuses_other_limits_too(self):
        from kronvenue.engine import EngineError
        for bad in (17, True, "18"):
            with self.subTest(bad=bad):
                with self.assertRaises(EngineError):
                    self.engine.set_min_age(self.std["id"], bad)
        with self.assertRaises(EngineError):
            self.engine.set_min_age(uid(), 18)

    def test_the_database_itself_refuses_a_wrong_limit(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.db().execute("UPDATE events SET min_age = 17 WHERE id = ?", (self.std["id"],))


class Pages(AgeCase):
    def page(self, ev=None, lang="en"):
        return self.req("GET", f"/e/{(ev or self.std)['id']}?lang={lang}").text

    def test_an_event_with_a_limit_shows_the_unticked_box_and_loads_age_js(self):
        self.limit(self.std, 18)
        text = self.page()
        self.assertIn('id="age-box"', text)
        self.assertIn('data-min-age="18"', text)
        self.assertIn('data-lang="en"', text, "the language of the sentence, sent back as age_lang")
        self.assertIn("body.age_lang = box.dataset.lang", (WEB / "static" / "age.js").read_text(encoding="utf-8"))
        self.assertNotRegex(text, r'id="age-box"[^>]*\bhidden\b')
        self.assertRegex(text, r'<input id="age-confirm" name="age_confirmed" type="checkbox" value="1"(?![^>]*checked)')
        self.assertIn(i18n.EN["age.confirm"].format(n=18), text)
        self.assertIn(i18n.EN["age.confirm_hint"], text)
        self.assertIn("/static/age.js", self.script_srcs(text))
        text16 = self.page_with_limit(16)
        self.assertIn(i18n.EN["age.confirm"].format(n=16), text16)
        self.assertIn('data-min-age="16"', text16)

    def page_with_limit(self, value):
        self.limit(self.std, value)
        return self.page()

    def test_an_event_without_a_limit_and_without_bundles_has_no_box(self):
        text = self.page()
        self.assertNotIn("age-box", text)
        self.assertNotIn("/static/age.js", self.script_srcs(text))

    def test_an_event_with_bundles_has_the_box_hidden_until_the_cart_needs_it(self):
        self.bundle_with(self.beer(), price_bani=9000)
        text = self.page()
        self.assertRegex(text, r'id="age-box"[^>]*data-min-age="0"[^>]*\bhidden\b')
        self.assertIn(f'data-item-age="{age.ITEM_AGE}"', text)
        self.assertIn("/static/age.js", self.script_srcs(text))
        self.assertIn("/static/bundles.js", self.script_srcs(text))

    def test_the_box_comes_in_romanian_too(self):
        self.limit(self.std, 18)
        self.assertIn(i18n.RO["age.confirm"].format(n=18), self.page(lang="ro"))

    def test_the_ticket_page_tells_the_buyer_to_bring_an_id_for_a_flagged_voucher(self):
        corn = self.popcorn()
        pack = self.make_bundle(corn, items=[{"item_id": corn["id"], "qty": 1}], perks=[BEER, SODA], price_bani=9000)
        o = self.pay(self.buy_with(self.std, self.line(pack), tick=True))
        page = self.req("GET", f"/t/{o['order_id']}?lang=en").text
        self.assertEqual(page.count('class="badge age-badge"'), 1, "one flagged voucher: the beer")
        self.assertIn(i18n.EN["age.voucher_note"].format(n=18), page)
        self.assertEqual(page.count(i18n.EN["age.voucher_note"].format(n=18)), 1)

    def test_the_settings_page_loads_what_it_needs(self):
        text = self.req("GET", "/settings?lang=en").text
        self.assertIn("/static/settings.js", self.script_srcs(text))
        js = (WEB / "static" / "settings.js").read_text(encoding="utf-8")
        self.assertIn("t('age.item_flag')", js)
        self.assertIn("age_restricted: alcohol.el.checked", js)
        self.assertIn("t('age.badge')", js)
        cfg = (WEB / "static" / "configurator.js").read_text(encoding="utf-8")
        self.assertIn("age_restricted: !!p.age", cfg)
        self.assertIn("t('age.item_flag')", cfg)
        dash = (WEB / "static" / "bundlesdash.js").read_text(encoding="utf-8")
        self.assertIn("/api/age/events", dash)


class Vouchers(AgeCase):
    def setUp(self):
        super().setUp()
        self.corn = self.popcorn()
        self.beer_item = self.beer()
        self.pack = self.make_bundle(self.corn, items=[{"item_id": self.corn["id"], "qty": 1}, {"item_id": self.beer_item["id"], "qty": 2}],
                                     perks=[BEER, SODA], price_bani=9000)
        self.order = self.pay(self.buy_with(self.std, self.line(self.pack), tick=True))
        self.v = self.vouchers(self.order["order_id"])

    def test_every_voucher_of_a_flagged_item_or_perk_carries_the_flag(self):
        got = sorted((x["label"], x["age_restricted"]) for x in self.v)
        self.assertEqual(got, [("Bere", True)] * 2 + [("Bere gratuită", True), ("Popcorn", False), ("Suc gratuit", False)])

    def test_the_flag_is_a_snapshot_of_the_purchase(self):
        self.req("PATCH", f"/api/merch/items/{self.beer_item['id']}", headers=self.h, body={"age_restricted": False})
        self.assertEqual(sum(x["age_restricted"] for x in self.vouchers(self.order["order_id"])), 3, "old vouchers keep the flag")
        later = self.pay(self.buy_with(self.std, self.line(self.pack), tick=True, email="later@example.ro"))
        flags = sorted(x["age_restricted"] for x in self.vouchers(later["order_id"]))
        self.assertEqual(flags.count(True), 1, "only the beer perk is still flagged for a new order")

    def test_the_station_result_carries_the_age_on_accepted_and_already_redeemed(self):
        bar = self.station("bar")
        beer = next(x for x in self.v if x["label"] == "Bere")
        soda = next(x for x in self.v if x["label"] == "Suc gratuit")
        first = self.redeem(bar, beer["token"])
        self.assertEqual((first["result"], first["voucher"]["age_check"]), ("accepted", 18))
        again = self.redeem(bar, beer["token"])           # the same phone, a moment later: the camera read it twice
        self.assertEqual((again["result"], again["repeat"], again["voucher"]["age_check"]), ("accepted", True, 18))
        clean = self.redeem(bar, soda["token"])
        self.assertEqual((clean["result"], clean["voucher"]["age_check"]), ("accepted", None))

    def test_an_already_redeemed_flagged_voucher_still_shows_the_age(self):
        bar = self.station("bar")
        other = self.station("bar")                      # another phone: not the same-station repeat window
        beer = next(x for x in self.v if x["label"] == "Bere")
        self.assertEqual(self.redeem(bar, beer["token"])["result"], "accepted")
        r = self.redeem(other, beer["token"])
        self.assertEqual((r["result"], r["voucher"]["age_check"]), ("already_redeemed", 18))

    def test_the_voucher_list_of_an_order_has_the_flag(self):
        self.assertEqual(sum(1 for x in self.v if x["age_restricted"]), 3)

    def test_station_page_has_the_banner_element_and_styles(self):
        html = (WEB / "station" / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r'<p id="result-age" class="result-age" hidden></p>')
        js = (WEB / "station" / "station.js").read_text(encoding="utf-8")
        self.assertIn("(kind === 'accepted' || kind === 'already_redeemed') && v && v.age_check", js)
        self.assertIn("textContent = age ? t('age_check'", js, "text only, never markup")
        css = (WEB / "station" / "station.css").read_text(encoding="utf-8")
        self.assertIn(".result .result-age", css)
        self.assertEqual(self.req("GET", "/station/").status, 200)


class Pos(AgeCase):
    def setUp(self):
        super().setUp()
        r = self.req("POST", "/api/pos/devices", headers=self.h, body={"name": "Casa 1"})
        login = self.req("POST", "/api/pos/login", body={"venue_id": self.vid, "device_code": r.json()["code"]})
        self.pos = {"Authorization": f"Bearer {login.json()['session']}"}

    def test_the_catalog_says_which_items_need_a_check(self):
        self.beer()
        self.popcorn()
        self.make_item("Tricou", sizes=(("M", 5),))
        cat = {i["name"]: i for i in self.req("GET", "/api/pos/catalog", headers=self.pos).json()["items"]}
        self.assertEqual({n: cat[n]["age_check"] for n in ("Bere", "Popcorn", "Tricou (M)")}, {"Bere": 18, "Popcorn": None, "Tricou (M)": None})

    def test_the_till_shows_the_banner_when_the_cart_has_such_an_item(self):
        html = (WEB / "pos" / "index.html").read_text(encoding="utf-8")
        self.assertIn('<p id="cart-age" class="age-banner" role="status" hidden></p>', html)
        js = (WEB / "pos" / "pos.js").read_text(encoding="utf-8")
        self.assertIn("age: i.age_check || 0", js)
        self.assertIn("age.textContent = need ? t('age.banner', { n: need }) : ''", js, "text only")
        self.assertIn(".age-banner", (WEB / "pos" / "pos.css").read_text(encoding="utf-8"))

    def test_a_pos_sale_of_a_flagged_item_still_works(self):
        item = self.beer()
        r = self.req("POST", "/api/pos/sales", headers=self.pos, ip="10.9.0.1", body={
            "idempotency_key": "pos-age-1", "method": "card", "tickets": [], "items": [{"item_id": item["variants"][0]["id"], "qty": 1}]})
        self.assertEqual((r.status, r.json()["sale"]["status"]), (201, "paid"), r.text)


class Scanner(AgeCase):
    def login(self, ev):
        code = self.req("POST", f"/api/events/{ev['id']}/door-code", headers=self.h).json()["door_code"]
        r = self.req("POST", "/api/scanner/login", body={"event_id": ev["id"], "door_code": code})
        self.assertEqual(r.status, 200, r.text)
        return r.json()

    def test_the_login_and_the_downloaded_list_carry_the_event_limit(self):
        self.assertIsNone(self.login(self.std)["event"]["min_age"])
        self.limit(self.std, 18)
        sess = self.login(self.std)
        self.assertEqual(sess["event"]["min_age"], 18)
        man = self.req("GET", "/api/scanner/manifest", headers={"Authorization": "Bearer " + sess["session"]}).json()
        self.assertEqual(man["event"]["min_age"], 18)
        self.limit(self.std, 16)
        man = self.req("GET", "/api/scanner/manifest", headers={"Authorization": "Bearer " + sess["session"]}).json()
        self.assertEqual(man["event"]["min_age"], 16, "a change shows at the next download")

    def test_the_scanner_page_and_script_show_the_banner(self):
        html = (WEB / "scan" / "index.html").read_text(encoding="utf-8")
        self.assertIn('<p class="result-age" id="result-age" hidden></p>', html)
        js = (WEB / "scan" / "scan.js").read_text(encoding="utf-8")
        self.assertIn("state.minAge = ageOf(res.data.event && res.data.event.min_age)", js, "from the downloaded list")
        self.assertIn("state.minAge = ageOf(ev2.min_age)", js, "from the login")
        self.assertIn("metaSet('min_age', state.minAge)", js, "kept for offline use")
        self.assertIn("metaGet('min_age')", js)
        self.assertIn("r === 'accepted' || r === 'duplicate' ? state.minAge : 0", js, "on an admission and on a ticket already scanned")
        self.assertIn("box.textContent = age ? t('age_check', { n: age }) : ''", js, "text only")
        self.assertIn(".result .result-age", (WEB / "scan" / "scan.css").read_text(encoding="utf-8"))
        self.assertEqual(self.req("GET", "/scan/").status, 200)


class OlderDatabase(unittest.TestCase):
    def test_an_older_file_gets_the_columns_and_the_table_by_itself(self):
        import tempfile
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = os.path.join(tmp, "old.db")
            c = db.connect(path)
            db.create_schema(c)
            bundles_core.ensure_schema(c)
            for table, column in (("events", "min_age"), ("merch_items", "age_restricted"), ("bundle_perks", "age_restricted"),
                                  ("order_line_items", "age_restricted"), ("vouchers", "age_restricted")):
                c.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
            c.execute("DROP TABLE age_confirmations")
            c.commit()
            c.close()
            c = db.connect(path)
            db.upgrade(c)
            bundles_core.ensure_schema(c)
            bundles_core.ensure_schema(c)                  # twice: nothing breaks
            for table, column in (("events", "min_age"), ("merch_items", "age_restricted"), ("bundle_perks", "age_restricted"),
                                  ("order_line_items", "age_restricted"), ("vouchers", "age_restricted")):
                with self.subTest(table=table):
                    self.assertIn(column, {r[1] for r in c.execute(f"PRAGMA table_info({table})")})
            self.assertEqual(c.execute("SELECT COUNT(*) FROM age_confirmations").fetchone()[0], 0)
            self.assertTrue((ROOT / "migrations" / "007_age_check.sql").exists())
            sql = (ROOT / "migrations" / "007_age_check.sql").read_text(encoding="utf-8")
            for needle in ("events ADD COLUMN IF NOT EXISTS min_age", "merch_items ADD COLUMN IF NOT EXISTS age_restricted",
                           "bundle_perks ADD COLUMN IF NOT EXISTS age_restricted", "vouchers ADD COLUMN IF NOT EXISTS age_restricted",
                           "order_line_items ADD COLUMN IF NOT EXISTS age_restricted", "CREATE TABLE IF NOT EXISTS age_confirmations"):
                self.assertIn(needle, sql)
            c.close()


if __name__ == "__main__":
    unittest.main()
