"""Price cards and ticket categories (kronvenue/price_rules.py, ext_prices.py): the resolution order, time bands and their edges
(16:59 / 17:00, midnight, the two days a year the clocks change), day rules and holidays, category percent and absolute,
rounding, never below zero, the snapshot on the order, seats with a VIP surcharge, bundles winning over categories, commission
on the real prices, the POS, the door (online and offline list), IDOR on every venue route, RO/EN parity, and old checkout calls
staying exactly as they were."""
import copy
import json
import os
import re
import sys
import unittest
import uuid
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_support import BUYER, ApiCase, EngineCase  # noqa: E402
from kronvenue import i18n, price_rules, pricing  # noqa: E402
from kronvenue.price_rules import PriceError, apply_adjust, apply_off, pct_of  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB = os.path.join(ROOT, "kronvenue", "web")

CARD = {"name": "Test card", "default_base_bani": 3000, "formats": {"2D": 3000, "3D": 4000},
        "bands": [{"key": "matinee", "label_ro": "Matineu", "label_en": "Matinee", "from": "00:00", "to": "17:00",
                   "mode": "amount", "value": -500},
                  {"key": "evening", "label_ro": "Seara", "label_en": "Evening", "from": "17:00", "to": "22:00",
                   "mode": "percent", "value": 1000},
                  {"key": "late", "label_ro": "Târziu", "label_en": "Late", "from": "22:00", "to": "24:00",
                   "mode": "price", "value": 2500}],
        "day_rules": [{"key": "holiday", "days": ["holiday"], "mode": "amount", "value": 700},
                      {"key": "tue", "label_en": "Tuesday deals", "days": ["tue"], "mode": "percent", "value": -5000},
                      {"key": "weekend", "days": ["weekend"], "mode": "amount", "value": 300}],
        "categories": [{"key": "adult", "mode": "percent", "value": 0},
                       {"key": "student", "mode": "percent", "value": 2500},
                       {"key": "child", "mode": "price", "value": 1500, "age_min": 3, "age_max": 12},
                       {"key": "pupil", "mode": "percent", "value": 3333},
                       {"key": "pensioner", "mode": "percent", "value": 3000}]}
# 2030-06-01 is a Saturday, 06-04 a Tuesday, 06-05 a Wednesday. No offset = Bucharest wall time (UTC+3 in June).
WED_20 = "2030-06-05T20:00:00"     # 3D: 4000 +10% = 4400
WED_14 = "2030-06-05T14:00:00"     # 2D: 3000 -500 = 2500


def card(**over):
    c = copy.deepcopy(CARD)
    c.update(over)
    return c


def local(s):
    return datetime.fromisoformat(s)


# =========================================================================== the pure rules
class Rules(unittest.TestCase):
    def setUp(self):
        self.c = price_rules.clean_card(CARD)

    def table(self, fmt, when, holidays=()):
        return {x["key"]: x["price_bani"] for x in price_rules.resolve_table(self.c, fmt, local(when), set(holidays))["categories"]}

    def test_resolution_order_format_band_day_category(self):
        t = price_rules.resolve_table(self.c, "3D", local(WED_20), set())
        self.assertEqual((t["base_bani"], t["band"], t["after_band_bani"], t["day_rule"], t["after_day_bani"]),
                         (4000, "evening", 4400, "", 4400))
        self.assertEqual(self.table("3D", WED_20), {"adult": 4400, "student": 3300, "child": 1500, "pupil": 2933,
                                                    "pensioner": 3080})
        # Tuesday deals: -50% AFTER the evening +10% (order matters: 4000 -> 4400 -> 2200)
        self.assertEqual(self.table("3D", "2030-06-04T20:00")["adult"], 2200)
        # an absolute band replaces the base; the weekend amount comes after it: 2500 + 300
        self.assertEqual(self.table("3D", "2030-06-01T23:00")["adult"], 2800)
        # no format, or a format the card does not list: the default base
        self.assertEqual(self.table(None, WED_14)["adult"], 2500)
        self.assertEqual(self.table("IMAX", WED_14)["adult"], 2500)
        self.assertEqual(self.table("2D", WED_14)["student"], 1875)

    def test_first_matching_day_rule_wins_and_holidays_are_a_list(self):
        self.assertEqual(self.table("2D", "2030-06-01T14:00")["adult"], 2800)                       # weekend +300
        self.assertEqual(self.table("2D", "2030-06-01T14:00", {"2030-06-01"})["adult"], 3200)       # holiday is first: +700
        moved = price_rules.clean_card(card(day_rules=[CARD["day_rules"][2], CARD["day_rules"][0]]))
        t = price_rules.resolve_table(moved, "2D", local("2030-06-01T14:00"), {"2030-06-01"})
        self.assertEqual((t["day_rule"], t["categories"][0]["price_bani"]), ("weekend", 2800))
        self.assertEqual(self.table("2D", "2030-06-05T14:00", {"2030-06-05"})["adult"], 3200)       # a weekday holiday

    def test_time_band_edges(self):
        b = lambda when: price_rules.band_for(self.c, local(when))["key"]   # noqa: E731
        self.assertEqual(b("2030-06-05T16:59"), "matinee")
        self.assertEqual(b("2030-06-05T17:00"), "evening")
        self.assertEqual(b("2030-06-05T21:59"), "evening")
        self.assertEqual(b("2030-06-05T22:00"), "late")
        self.assertEqual(b("2030-06-05T23:59"), "late")
        self.assertEqual(b("2030-06-06T00:00"), "matinee")                  # midnight starts the next day's first band
        wrap = price_rules.clean_card(card(bands=[{"key": "night", "from": "22:00", "to": "06:00", "mode": "amount",
                                                   "value": -1000}]))
        self.assertTrue(all(price_rules.band_for(wrap, local(f"2030-06-05T{h}")) for h in ("22:00", "23:59")))
        self.assertTrue(all(price_rules.band_for(wrap, local(f"2030-06-06T{h}")) for h in ("00:00", "05:59")))
        self.assertIsNone(price_rules.band_for(wrap, local("2030-06-06T06:00")))
        self.assertIsNone(price_rules.band_for(wrap, local("2030-06-05T21:59")))
        # a day rule looks at the calendar date of the start: 00:30 on Wednesday is not a Tuesday screening
        t = price_rules.resolve_table(self.c, "3D", local("2030-06-05T00:30"), set())
        self.assertEqual(t["day_rule"], "")

    def test_clock_change_days_use_the_romanian_wall_clock(self):
        # 2030-03-31: clocks go 03:00 -> 04:00. 14:00Z is 17:00 EEST (evening); the day before, 14:00Z was 16:00 EET (matinee).
        self.assertEqual(price_rules.local_start("2030-03-31T14:00:00.000000Z"), datetime(2030, 3, 31, 17, 0))
        self.assertEqual(price_rules.band_for(self.c, price_rules.local_start("2030-03-31T13:59:00Z"))["key"], "matinee")
        self.assertEqual(price_rules.band_for(self.c, price_rules.local_start("2030-03-31T14:00:00Z"))["key"], "evening")
        self.assertEqual(price_rules.band_for(self.c, price_rules.local_start("2030-03-30T14:00:00Z"))["key"], "matinee")
        # 2030-10-27: clocks go back 04:00 -> 03:00. 15:00Z is 17:00 EET; the day before, 14:00Z was 17:00 EEST.
        self.assertEqual(price_rules.band_for(self.c, price_rules.local_start("2030-10-27T14:59:00Z"))["key"], "matinee")
        self.assertEqual(price_rules.band_for(self.c, price_rules.local_start("2030-10-27T15:00:00Z"))["key"], "evening")
        self.assertEqual(price_rules.band_for(self.c, price_rules.local_start("2030-10-26T14:00:00Z"))["key"], "evening")
        # the same with zoneinfo switched off (Windows without tzdata): the fixed EU rule gives the same answers
        from kronvenue import validation
        for z in ("2030-03-31T14:00:00+00:00", "2030-10-27T15:00:00+00:00", "2030-10-26T14:00:00+00:00"):
            utc = datetime.fromisoformat(z)
            self.assertEqual(validation._utc_to_local(utc, use_zoneinfo=False), validation._utc_to_local(utc))

    def test_rounding_is_whole_bani_half_away_from_zero(self):
        self.assertEqual((pct_of(1, 5000), pct_of(3, 5000), pct_of(5, -1000), pct_of(4400, 3333)), (1, 2, -1, 1467))
        self.assertEqual(apply_off(1000, "percent", 3333), 667)
        self.assertEqual(apply_adjust(999, "percent", 1000), 1099)          # 99.9 -> 100
        self.assertEqual(apply_adjust(995, "percent", -1000), 895)          # -99.5 -> -100

    def test_never_below_zero(self):
        self.assertEqual(apply_adjust(1000, "amount", -5000), 0)
        self.assertEqual(apply_adjust(1000, "percent", -10000), 0)
        self.assertEqual(apply_off(1000, "percent", 10000), 0)
        cheap = price_rules.clean_card(card(bands=[{"key": "x", "from": "00:00", "to": "24:00", "mode": "amount",
                                                    "value": -100_000_000}]))
        t = price_rules.resolve_table(cheap, "3D", local(WED_20), set())
        self.assertEqual({c["price_bani"] for c in t["categories"] if c["mode"] == "percent"}, {0})
        self.assertEqual([c["price_bani"] for c in t["categories"] if c["mode"] == "price"], [1500], "an absolute price stays")

    def test_a_card_is_checked_field_by_field(self):
        cases = [(card(bands=[{"key": "a", "from": "10:00", "to": "18:00", "mode": "amount", "value": 0},
                              {"key": "b", "from": "17:59", "to": "20:00", "mode": "amount", "value": 0}]), "bands[1].from",
                  "price.v_overlap"),
                 (card(bands=[{"key": "a", "from": "25:00", "to": "18:00", "mode": "amount", "value": 0}]), "bands[0].from",
                  "price.v_time"),
                 (card(bands=[{"key": "a", "from": "10:00", "to": "10:00", "mode": "amount", "value": 0}]), "bands[0].to",
                  "price.v_time"),
                 (card(categories=[{"key": "adult"}, {"key": "adult"}]), "categories[1].key", "price.v_key_dup"),
                 (card(categories=[{"key": "Adult!"}]), "categories[0].key", "price.v_key"),
                 (card(categories=[{"key": "a", "mode": "percent", "value": 10001}]), "categories[0].value", "price.v_range"),
                 (card(categories=[{"key": "a", "age_min": 12, "age_max": 3}]), "categories[0].age_max", "price.v_ages"),
                 (card(categories=[]), "categories", "price.v_no_category"),
                 (card(formats={"8K": 100}), "formats", "price.v_format"),
                 (card(day_rules=[{"key": "x", "days": ["someday"], "mode": "amount", "value": 1}]), "day_rules[0].days",
                  "price.v_days"),
                 (card(evil=1), "evil", "price.v_unknown"),
                 (card(default_base_bani=-1), "default_base_bani", "price.v_range"),
                 (card(default_base_bani=True), "default_base_bani", "price.v_range")]
        for raw, field, key in cases:
            with self.subTest(field=field):
                with self.assertRaises(PriceError) as cm:
                    price_rules.clean_card(raw)
                self.assertEqual((cm.exception.field, cm.exception.key), (field, key))

    def test_defaults_child_ages_and_id_checks(self):
        c = price_rules.clean_card({"name": "x", "default_base_bani": 1000})
        self.assertEqual([x["key"] for x in c["categories"]], ["adult", "child", "pupil", "student", "pensioner"])
        self.assertEqual({x["key"] for x in c["categories"] if x["requires_id_check"]}, {"pupil", "student", "pensioner"})
        child = c["categories"][1]
        self.assertEqual((child["age_min"], child["age_max"]), (3, 12))
        self.assertEqual(price_rules.category_label(child, "ro"), "Copil (3-12 ani)")
        self.assertEqual(price_rules.category_label(child, "en"), "Child (3-12 years)")
        self.assertEqual(c["categories"][2]["label_ro"], "Elev")
        self.assertEqual(c["categories"][4]["label_ro"], "Pensionar")

    def test_preview_grid_formats_by_bands_by_categories(self):
        g = price_rules.preview_grid(self.c)
        self.assertEqual([r["format"] for r in g["rows"]], ["2D", "3D", "other"])
        self.assertEqual([c["key"] for c in g["columns"]], ["matinee", "evening", "late"])     # 24 h covered: no gap column
        row3d = g["rows"][1]["cells"]
        self.assertEqual((row3d["matinee"]["adult"], row3d["evening"]["adult"], row3d["late"]["adult"]), (3500, 4400, 2500))
        self.assertEqual(price_rules.preview_grid(self.c, "tue")["rows"][1]["cells"]["evening"]["adult"], 2200)
        gap = price_rules.preview_grid(price_rules.clean_card(card(bands=[CARD["bands"][1]])))
        self.assertEqual([c["key"] for c in gap["columns"]], ["evening", ""])
        with self.assertRaises(PriceError):
            price_rules.preview_grid(self.c, "nope")

    def test_romanian_holidays(self):
        self.assertEqual(price_rules.orthodox_easter(2025).isoformat(), "2025-04-20")
        self.assertEqual(price_rules.orthodox_easter(2026).isoformat(), "2026-04-12")
        self.assertEqual(price_rules.orthodox_easter(2027).isoformat(), "2027-05-02")
        days = dict(price_rules.romanian_holidays(2026))
        for d in ("2026-01-01", "2026-01-24", "2026-04-10", "2026-04-12", "2026-04-13", "2026-05-31", "2026-06-01",
                  "2026-08-15", "2026-12-01", "2026-12-25", "2026-12-26"):
            self.assertIn(d, days)


# =========================================================================== over HTTP
class PriceCase(ApiCase):
    limits = {"venue_create": (1000, 3600), "checkout": (1000, 600), "auth_fail": (1000, 600)}

    def setUp(self):
        super().setUp()
        self.key = self.venue()
        self.h = {"X-Venue-Key": self.key}

    def new_event(self, key=None, starts=WED_20, price=3000, capacity=50, publish=True, paid=False, title="Film"):
        h = {"X-Venue-Key": key or self.key}
        r = self.req("POST", "/api/events", headers=h, body={"title": title, "starts_at": starts, "capacity": capacity,
                                                             "price_bani": price})
        self.assertEqual(r.status, 201, r.text)
        ev = r.json()
        if publish:
            p = self.req("POST", f"/api/events/{ev['id']}/publish", headers=h, body={"paid": True} if paid else None)
            self.assertEqual(p.status, 200, p.text)
        return ev

    def new_card(self, key=None, **over):
        r = self.req("POST", "/api/price-cards", headers={"X-Venue-Key": key or self.key}, body=card(**over))
        self.assertEqual(r.status, 201, r.text)
        return r.json()

    def assign(self, ev, c, fmt="3D", key=None):
        r = self.req("PUT", f"/api/events/{ev['id']}/pricing", headers={"X-Venue-Key": key or self.key},
                     body={"format": fmt, "card_id": c["id"] if c else None})
        self.assertEqual(r.status, 200, r.text)
        return r.json()

    def carded(self, starts=WED_20, fmt="3D", **kw):
        ev = self.new_event(starts=starts, **kw)
        c = self.new_card()
        self.assign(ev, c, fmt)
        return ev, c

    def buy(self, ev, cats=None, *, seats=None, qty=None, email="buyer@example.ro", idem=None, **extra):
        body = {"event_id": ev["id"], "email": email, "qty": qty or len(seats or cats or [1]),
                "idempotency_key": idem or f"k-{uuid.uuid4()}", **BUYER, **extra}
        if cats is not None:
            body["categories"] = cats
        if seats is not None:
            body["seats"] = seats
        return self.req("POST", "/api/checkout", body=body)

    def pay(self, r):
        self.assertEqual(r.status, 200, r.text)
        o = r.json()
        if o["status"] == "paid":
            return self.engine.get_order(o["order_id"])
        p = self.req("POST", o["payment"]["test_complete_path"])
        self.assertEqual(p.status, 200, p.text)
        return self.engine.get_order(o["order_id"])


class Checkout(PriceCase):
    def test_categories_are_priced_and_snapshotted_per_ticket(self):
        ev, _ = self.carded()
        q = self.req("POST", f"/api/public/events/{ev['id']}/price-quote", body={"categories": ["adult", "student", "child"]})
        self.assertEqual(q.status, 200, q.text)
        self.assertEqual([t["price_bani"] for t in q.json()["tickets"]], [4400, 3300, 1500])
        self.assertEqual(q.json()["total_bani"], pricing.quote_subtotal(9200).total)
        r = self.buy(ev, ["adult", "student", "child"])
        o = r.json()
        self.assertEqual((o["subtotal_bani"], o["total_bani"]), (9200, pricing.quote_subtotal(9200).total))
        self.assertEqual([t["category"] for t in o["ticket_prices"]], ["adult", "student", "child"])
        order = self.pay(r)
        cats = sorted(t["category"]["key"] for t in order["tickets"])
        self.assertEqual(cats, ["adult", "child", "student"])
        self.assertEqual({t["category"]["key"]: t["category"]["id_check"] for t in order["tickets"]},
                         {"adult": False, "student": True, "child": False})
        self.assertEqual([i["unit_price_bani"] for i in order["ticket_prices"]], [4400, 3300, 1500])
        page = self.req("GET", f"/t/{order['id']}?lang=en").text
        self.assertIn("Student", page)
        self.assertIn(i18n.EN["price.id_badge"], page)
        self.assertIn("Child (3-12 years)", page)

    def test_the_event_price_follows_the_default_category(self):
        ev, c = self.carded()
        self.assertEqual(self.engine.get_event(ev["id"])["price_bani"], 4400)
        c2 = card(categories=[{"key": "adult", "mode": "price", "value": 5000}] + CARD["categories"][1:])
        r = self.req("PUT", f"/api/price-cards/{c['id']}", headers=self.h, body=c2)
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual(self.engine.get_event(ev["id"])["price_bani"], 5000)
        # an old client (no categories) on a carded event: every ticket is the default category, stored with the order
        r = self.req("POST", "/api/checkout", body={"event_id": ev["id"], "email": "old@example.ro", "qty": 2,
                                                    "idempotency_key": "k-old-client-1", **BUYER})
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual(r.json()["subtotal_bani"], 10000)
        order = self.pay(r)
        self.assertEqual([t["category"]["key"] for t in order["tickets"]], ["adult", "adult"])

    def test_snapshot_survives_card_changes(self):
        ev, c = self.carded()
        paid = self.pay(self.buy(ev, ["student"]))
        pending = self.buy(ev, ["adult"], email="later@example.ro").json()
        self.req("PUT", f"/api/price-cards/{c['id']}", headers=self.h,
                 body=card(categories=[{"key": "adult", "mode": "price", "value": 9900},
                                       {"key": "student", "mode": "price", "value": 9900}]))
        again = self.engine.get_order(paid["id"])
        self.assertEqual((again["subtotal_bani"], again["ticket_prices"][0]["unit_price_bani"],
                          again["tickets"][0]["category"]["price_bani"]), (3300, 3300, 3300))
        self.assertEqual(self.req("POST", pending["payment"]["test_complete_path"]).status, 200)   # paid after the change
        later = self.engine.get_order(pending["order_id"])
        self.assertEqual((later["status"], later["subtotal_bani"], later["ticket_prices"][0]["unit_price_bani"]),
                         ("paid", 4400, 4400))
        new = self.buy(ev, ["student"], email="new@example.ro").json()
        self.assertEqual(new["subtotal_bani"], 9900)
        # deleting a card in use is refused; the orders would keep their snapshot anyway
        self.assertEqual(self.req("DELETE", f"/api/price-cards/{c['id']}", headers=self.h).status, 409)

    def test_bad_categories_are_refused_before_anything_is_held(self):
        ev, _ = self.carded()
        r = self.buy(ev, ["adult", "vip-guest"])
        self.assertEqual((r.status, r.json()["error"], r.json()["field"]), (400, "bad_input", "categories"))
        self.assertIn("vip-guest", r.json()["message"])
        r = self.buy(ev, ["adult"], qty=2)
        self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"))
        plain = self.new_event(title="No card")
        r = self.buy(plain, ["adult"])
        self.assertEqual((r.status, r.json()["message"]), (400, i18n.RO["price.err_no_card"]))
        self.assertEqual(self.engine.get_event(ev["id"])["sold"], 0)

    def test_replay_must_repeat_the_categories(self):
        ev, _ = self.carded()
        a = self.buy(ev, ["adult", "student"], idem="k-replay-0001")
        b = self.buy(ev, ["student", "adult"], idem="k-replay-0001")           # same multiset: the same order
        self.assertEqual(a.json()["order_id"], b.json()["order_id"])
        c = self.buy(ev, ["adult", "adult"], idem="k-replay-0001")
        self.assertEqual((c.status, c.json()["error"]), (400, "bad_input"))

    def test_all_free_categories_are_confirmed_at_once(self):
        ev = self.new_event()
        c = self.new_card(categories=[{"key": "adult", "mode": "percent", "value": 0},
                                      {"key": "child", "mode": "price", "value": 0}])
        self.assign(ev, c)
        r = self.buy(ev, ["child", "child"])
        self.assertEqual((r.json()["status"], r.json()["total_bani"]), ("paid", 0))

    def test_old_checkout_calls_on_events_without_a_card_are_unchanged(self):
        ev = self.new_event(price=3000)
        r = self.checkout(ev, 2)
        o = r.json()
        self.assertEqual((o["subtotal_bani"], o["total_bani"]), (6000, pricing.quote_order(3000, 2).total))
        self.assertNotIn("ticket_prices", o)
        order = self.pay(r)
        self.assertNotIn("ticket_prices", order)
        self.assertTrue(all("category" not in t for t in order["tickets"]))
        self.assertEqual(self.req("GET", f"/api/public/events/{ev['id']}/prices").json()["categories"], [])
        self.assertNotIn('id="prices"', self.req("GET", f"/e/{ev['id']}").text)
        code = self.engine.set_door_code(ev["id"])
        sess = self.engine.scanner_login(ev["id"], code)["session"]
        auth = {"Authorization": "Bearer " + sess}
        man = self.req("GET", "/api/scanner/manifest", headers=auth).json()
        self.assertNotIn("categories", man)
        self.assertNotIn("ticket_categories", man)
        s = self.req("POST", "/api/scanner/scan", headers=auth, body={"token": order["tickets"][0]["token"],
                                                                     "device_id": "d1", "scanned_at": "2030-03-10T12:00:00Z"})
        self.assertEqual(set(s.json()), {"result", "ticket_id", "first_scanned_at"})

    def test_event_page_has_the_picker_only_with_a_card(self):
        ev, _ = self.carded()
        for lang in ("ro", "en"):
            page = self.req("GET", f"/e/{ev['id']}?lang={lang}").text
            self.assertIn('id="prices"', page)
            self.assertIn("/static/prices.js", page)
            self.assertIn("/static/prices.css", page)
            self.assertIn(i18n.tr(lang, "price.pick_h"), page)
        pub = self.req("GET", f"/api/public/events/{ev['id']}/prices?lang=en").json()
        self.assertEqual((pub["format"], pub["band"], pub["categories"][2]["label"]), ("3D", "Evening", "Child (3-12 years)"))


class Seats(PriceCase):
    def seated(self, surcharge=1000):
        ev = self.new_event(publish=False)
        r = self.req("POST", f"/api/events/{ev['id']}/layout", headers=self.h, body={
            "kind": "screening_room", "rows": 2, "seats_first_row": 4, "vip_rows": 1, "wheelchair": 0,
            "vip_surcharge_bani": surcharge})
        self.assertEqual(r.status, 200, r.text)
        c = self.new_card()
        self.assign(ev, c)
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/publish", headers=self.h).status, 200)
        return ev

    def test_category_per_seat_plus_the_vip_surcharge(self):
        ev = self.seated()
        q = self.req("POST", f"/api/public/events/{ev['id']}/price-quote",
                     body={"seats": ["B1", "A1"], "categories": ["student", "adult"]}).json()
        self.assertEqual([(t["seat"], t["category"], t["price_bani"], t["surcharge_bani"]) for t in q["tickets"]],
                         [("B1", "student", 4300, 1000), ("A1", "adult", 4400, 0)])
        r = self.buy(ev, ["student", "adult"], seats=["B1", "A1"])     # categories follow the seats AS GIVEN
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual(r.json()["subtotal_bani"], 8700)
        self.assertEqual(sorted(s["id"] for s in r.json()["seats"]), ["A1", "B1"])
        order = self.pay(r)
        by_seat = {t["seat"]["id"]: (t["category"]["key"], t["category"]["price_bani"]) for t in order["tickets"]}
        self.assertEqual(by_seat, {"B1": ("student", 4300), "A1": ("adult", 4400)})
        self.assertEqual({s["id"]: s["price_bani"] for s in order["seats"]}, {"A1": 4400, "B1": 4300})

    def test_taken_seat_answer_is_the_seat_one(self):
        ev = self.seated()
        self.pay(self.buy(ev, ["adult"], seats=["A2"]))
        r = self.buy(ev, ["adult"], seats=["A2"], email="x@example.ro")
        self.assertEqual((r.status, r.json()["error"], r.json()["seats"]), (409, "seat_taken", ["A2"]))


class Bundles(PriceCase):
    def test_a_bundle_price_wins_and_categories_do_not_mix_with_bundles(self):
        ev, _ = self.carded()
        r = self.buy(ev, ["adult"], lines=[{"kind": "bundle", "bundle_id": "x", "qty": 1}])
        self.assertEqual((r.status, r.json()["message"]), (400, i18n.RO["price.err_bundle_mix"]))
        from kronvenue.engine import EngineError
        with self.assertRaises(EngineError):
            self.engine.reserve(ev["id"], "b@example.ro", 1, "k-engine-mix-1", lines=[], categories=["adult"])
        item = self.req("POST", "/api/merch/items", headers=self.h, body={
            "name_ro": "Popcorn", "category": "concession", "price_bani": 1000,
            "variants": [{"label": "M", "stock": 10}]})
        self.assertEqual(item.status, 201, item.text)
        b = self.req("POST", "/api/bundles", headers=self.h, body={
            "name_ro": "Bilet + popcorn", "ticket_qty": 1, "price_bani": 4000, "event_id": ev["id"],
            "items": [{"item_id": item.json()["id"], "qty": 1, "variant_id": item.json()["variants"][0]["id"]}]})
        self.assertEqual(b.status, 201, b.text)
        r = self.req("POST", "/api/checkout", body={"event_id": ev["id"], "email": "b@example.ro", "qty": 1,
                                                    "idempotency_key": "k-bundle-0001", **BUYER,
                                                    "lines": [{"kind": "bundle", "bundle_id": b.json()["id"], "qty": 1}]})
        self.assertEqual(r.status, 200, r.text)
        # the bundle at its own price, the plain ticket at the event's price (= the card's default category, 4400)
        self.assertEqual(r.json()["subtotal_bani"], 4000 + 4400)
        self.assertNotIn("ticket_prices", self.engine.get_order(r.json()["order_id"]))


class Commission(PriceCase):
    def test_commission_is_on_the_real_prices_and_free_trial_stays_free(self):
        trial, _ = self.carded()
        o = self.pay(self.buy(trial, ["adult", "student"]))
        self.assertEqual(o["commission_bani"], 0)                       # a free-trial event never pays commission
        ev = self.new_event(paid=True, title="Paid")
        c = self.new_card()
        self.assign(ev, c)
        o = self.pay(self.buy(ev, ["adult", "student", "child", "pupil"], email="c@example.ro"))
        prices = [4400, 3300, 1500, 2933]
        self.assertEqual(o["subtotal_bani"], sum(prices))
        self.assertEqual(o["commission_bani"], pricing.commission_for_prices(0, prices))
        self.assertNotEqual(o["commission_bani"], pricing.commission(0, 4, 4400))

    def test_door_sale_has_no_buyer_fee(self):
        ev, _ = self.carded()
        o = self.engine.reserve(ev["id"], "pos-x@pos.kronvenue.invalid", 2, "k-door-0001", door_sale=True,
                                categories=["student", "pensioner"])
        self.assertEqual((o["subtotal_bani"], o["buyer_fee_bani"], o["total_bani"]), (3300 + 3080, 0, 6380))


class Door(PriceCase):
    def test_scanner_shows_the_category_and_the_id_check_online_and_offline(self):
        ev, _ = self.carded()
        order = self.pay(self.buy(ev, ["adult", "student"]))
        code = self.engine.set_door_code(ev["id"])
        auth = {"Authorization": "Bearer " + self.engine.scanner_login(ev["id"], code)["session"]}
        man = self.req("GET", "/api/scanner/manifest", headers=auth).json()
        defs = {d[0]: d for d in man["categories"]}
        self.assertEqual(defs["student"], ["student", "Student", "Student", 1])
        self.assertEqual(defs["adult"][3], 0)
        by_ticket = {t["id"]: t["category"]["key"] for t in order["tickets"]}
        for tid, idx in man["ticket_categories"].items():
            self.assertEqual(man["categories"][idx][0], by_ticket[tid])
        self.assertLess(len(json.dumps(man["ticket_categories"])), 60 * len(order["tickets"]), "compact: an index per ticket")
        student = next(t for t in order["tickets"] if t["category"]["key"] == "student")
        s = self.req("POST", "/api/scanner/scan", headers=auth, body={"token": student["token"], "device_id": "d1",
                                                                     "scanned_at": "2030-03-10T12:00:00Z"}).json()
        self.assertEqual((s["result"], s["category"]["key"], s["category"]["id_check"]), ("accepted", "student", True))
        sync = self.req("POST", "/api/scanner/sync", headers=auth, body={"device_id": "d2", "scans": [
            {"token": student["token"], "scanned_at": "2030-03-10T12:01:00Z"}]}).json()["results"][0]
        self.assertEqual((sync["result"], sync["category"]["key"]), ("duplicate", "student"))

    def test_scanner_words_match_the_server(self):
        js = open(os.path.join(WEB, "scan", "scan.js"), encoding="utf-8").read()
        self.assertEqual(re.findall(r"id_check: '([^']*)'", js), [i18n.RO["price.id_check"], i18n.EN["price.id_check"]])
        self.assertEqual(i18n.RO["price.id_check"].format(category="Student"), "Verifică legitimația: Student")
        self.assertEqual(i18n.EN["price.id_check"].format(category="Student"), "Check ID: Student")
        html = open(os.path.join(WEB, "scan", "index.html"), encoding="utf-8").read()
        self.assertIn('<p class="result-age result-idcheck" id="result-idcheck" hidden></p>', html, "the age banner's style")
        self.assertIn('id="result-cat"', html)
        self.assertIn("banner.textContent = cat && cat.id ? t('id_check', { category: label }) : ''", js, "text only")
        self.assertIn("metaSet('cats', state.cats)", js, "kept for offline use")
        self.assertIn("catFrom(state.cats[id])", js, "offline scans show it too")


class Pos(PriceCase):
    def test_the_till_sells_categories(self):
        ev = self.new_event(starts="2030-03-10T19:00:00", title="Azi")       # today, 19:00 Bucharest
        c = self.new_card()
        self.assign(ev, c, "2D")
        dev = self.req("POST", "/api/pos/devices", headers=self.h, body={"name": "Casa"}).json()
        s = self.req("POST", "/api/pos/login", body={"venue_id": dev["venue_id"], "device_code": dev["code"]}).json()
        sh = {"Authorization": "Bearer " + s["session"]}
        cat = self.req("GET", "/api/pos/catalog", headers=sh).json()
        cats = {x["key"]: x for x in cat["events"][0]["categories"]}
        # Sunday 2030-03-10, 19:00: 2D 3000, evening +10% = 3300, weekend +300 = 3600; student 25% off = 2700
        self.assertEqual((cats["adult"]["price_bani"], cats["student"]["price_bani"], cats["student"]["id_check"]),
                         (3600, 2700, True))
        r = self.req("POST", "/api/pos/sales", headers=sh, body={"idempotency_key": "pos-sale-cat-1", "method": "card",
                                                                 "tickets": [{"event_id": ev["id"], "qty": 2, "category": "student"},
                                                                             {"event_id": ev["id"], "qty": 1}]})
        self.assertEqual(r.status, 201, r.text)
        rc = r.json()["receipt"]
        self.assertEqual(rc["total_bani"], 2 * 2700 + 3600)
        self.assertEqual(sorted(t.get("category", {}).get("key", "-") for t in rc["tickets"]), ["adult", "student", "student"])
        line = next(ln for ln in rc["lines"] if ln.get("ticket_category"))
        self.assertEqual((line["category_ro"], line["id_check"], line["total_bani"]), ("Student", True, 5400))
        bad = self.req("POST", "/api/pos/sales", headers=sh, body={"idempotency_key": "pos-sale-cat-2", "method": "card",
                                                                   "tickets": [{"event_id": ev["id"], "qty": 1, "category": "vip"}]})
        self.assertEqual(bad.status, 400)
        js = open(os.path.join(WEB, "pos", "pos.js"), encoding="utf-8").read()
        self.assertIn("t('price.id_check', { category:", js)


class Venue(PriceCase):
    def test_preview_endpoints(self):
        r = self.req("POST", "/api/price-cards/preview", headers=self.h, body={"card": CARD, "day": "tue"})
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual(r.json()["rows"][1]["cells"]["evening"]["adult"], 2200)
        bad = self.req("POST", "/api/price-cards/preview", headers=self.h, body={"card": card(bands=[{"key": "a"}])})
        self.assertEqual((bad.status, bad.json()["field"]), (400, "bands[0].from"))
        ev, _ = self.carded(starts="2030-06-01T23:00:00")
        p = self.req("GET", f"/api/events/{ev['id']}/price-preview", headers=self.h).json()
        self.assertEqual((p["format"], p["table"]["band"], p["table"]["day_rule"], p["table"]["local_start"]),
                         ("3D", "late", "weekend", "2030-06-01T23:00"))
        self.assertEqual(p["table"]["categories"][0]["price_bani"], 2800)

    def test_holidays_are_editable_and_reprice_upcoming_events(self):
        ev, _ = self.carded(starts="2030-06-05T14:00:00", fmt="2D")
        self.assertEqual(self.engine.get_event(ev["id"])["price_bani"], 2500)
        r = self.req("PUT", "/api/prices/holidays", headers=self.h, body={"holidays": [{"date": "2030-06-05", "name": "Test"}]})
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual(self.engine.get_event(ev["id"])["price_bani"], 3200)
        self.assertEqual(self.req("GET", "/api/prices/holidays", headers=self.h).json()["holidays"],
                         [{"date": "2030-06-05", "name": "Test"}])
        for bad in ([{"date": "2030-02-30"}], [{"date": "x"}], "no", [{"date": "2030-01-01", "name": "x" * 61}]):
            self.assertEqual(self.req("PUT", "/api/prices/holidays", headers=self.h, body={"holidays": bad}).status, 400)
        ro = self.req("GET", "/api/prices/holidays/romania?year=2027", headers=self.h).json()
        self.assertIn({"date": "2027-05-02", "name": "Paștele"}, ro["holidays"])
        self.assertEqual(self.req("GET", "/api/prices/holidays", headers=self.h).json()["holidays"][0]["date"], "2030-06-05",
                         "a suggestion is never saved by itself")

    def test_card_crud_and_limits(self):
        c = self.new_card()
        self.assertEqual(self.req("GET", f"/api/price-cards/{c['id']}", headers=self.h).json()["name"], "Test card")
        self.assertEqual(len(self.req("GET", "/api/price-cards", headers=self.h).json()["cards"]), 1)
        self.assertEqual(self.req("DELETE", f"/api/price-cards/{c['id']}", headers=self.h).status, 200)
        self.assertEqual(self.req("GET", f"/api/price-cards/{c['id']}", headers=self.h).status, 404)
        tpl = self.req("GET", "/api/price-cards/template", headers=self.h).json()
        self.assertEqual(tpl["formats"], list(price_rules.FORMATS))
        self.assertEqual(self.req("POST", "/api/price-cards", headers=self.h, body=tpl["card"]).status, 201)
        ev = self.new_event()
        r = self.req("PUT", f"/api/events/{ev['id']}/pricing", headers=self.h, body={"format": "8K"})
        self.assertEqual((r.status, r.json()["field"]), (400, "format"))
        r = self.req("PUT", f"/api/events/{ev['id']}/pricing", headers=self.h, body={"format": "IMAX"})
        self.assertEqual((r.status, r.json()["format"], r.json()["card_id"]), (200, "IMAX", None))
        evs = self.req("GET", "/api/prices/events", headers=self.h).json()["events"]
        self.assertEqual([(e["event_id"], e["format"]) for e in evs], [(ev["id"], "IMAX")])

    def test_idor_every_venue_route(self):
        ev, c = self.carded()
        other = self.venue()
        oh = {"X-Venue-Key": other}
        mine = self.new_event(key=other, title="Other")
        their_card = self.new_card(key=other)
        for method, path, body in (("GET", f"/api/price-cards/{c['id']}", None),
                                   ("PUT", f"/api/price-cards/{c['id']}", CARD),
                                   ("PATCH", f"/api/price-cards/{c['id']}", CARD),
                                   ("DELETE", f"/api/price-cards/{c['id']}", None),
                                   ("PUT", f"/api/events/{ev['id']}/pricing", {"format": "2D"}),
                                   ("GET", f"/api/events/{ev['id']}/price-preview", None),
                                   ("PUT", f"/api/events/{mine['id']}/pricing", {"card_id": c["id"]})):
            with self.subTest(method=method, path=path):
                r = self.req(method, path, headers=oh, body=body)
                self.assertEqual(r.status, 404, r.text)
        self.assertEqual([x["id"] for x in self.req("GET", "/api/price-cards", headers=oh).json()["cards"]], [their_card["id"]])
        self.assertEqual([x["event_id"] for x in self.req("GET", "/api/prices/events", headers=oh).json()["events"]],
                         [mine["id"]])
        self.assertEqual(self.req("GET", f"/api/price-cards/{c['id']}", headers=self.h).json()["name"], "Test card")
        for method, path in (("GET", "/api/price-cards"), ("POST", "/api/price-cards"), ("GET", "/api/price-cards/template"),
                             ("POST", "/api/price-cards/preview"), ("GET", "/api/prices/holidays"),
                             ("PUT", "/api/prices/holidays"), ("GET", "/api/prices/holidays/romania"),
                             ("GET", "/api/prices/events"), ("GET", f"/api/price-cards/{c['id']}"),
                             ("PUT", f"/api/events/{ev['id']}/pricing"), ("GET", f"/api/events/{ev['id']}/price-preview")):
            with self.subTest(anonymous=path):
                self.assertEqual(self.req(method, path, body={} if method in ("POST", "PUT") else None).status, 401)
        # a private event's categories and quote need the invite, like the event itself
        priv = self.req("POST", "/api/events", headers=self.h, body={"title": "P", "starts_at": WED_20, "capacity": 10,
                                                                     "price_bani": 100, "visibility": "private"}).json()
        self.req("POST", f"/api/events/{priv['id']}/publish", headers=self.h)
        self.assign(priv, c)
        self.assertEqual(self.req("GET", f"/api/public/events/{priv['id']}/prices").status, 404)
        self.assertEqual(self.req("GET", f"/api/public/events/{priv['id']}/prices?invite={priv['invite_token']}").status, 200)

    def test_pages_render_in_both_languages_without_raw_keys(self):
        ev, _ = self.carded()
        for path in ("/prices", "/members", "/dashboard", f"/e/{ev['id']}"):
            for lang in ("ro", "en"):
                with self.subTest(path=path, lang=lang):
                    r = self.req("GET", f"{path}?lang={lang}")
                    self.assertEqual(r.status, 200)
                    shown = re.sub(r"<script\b[^>]*>.*?</script>", "", r.text, flags=re.S)
                    self.assertIsNone(re.search(r">[^<]*\bprice\.[a-z_]+", shown), "no raw price.* key")
        dash = self.req("GET", "/dashboard").text
        self.assertIn("/static/pricesdash.js", dash)
        self.assertIn('href="/prices"', dash)


class Texts(unittest.TestCase):
    def test_romanian_and_english_parity(self):
        from kronvenue import ext_members, ext_prices  # noqa: F401  (register their texts)
        ro = {k: v for k, v in i18n.RO.items() if k.startswith("price.")}
        en = {k: v for k, v in i18n.EN.items() if k.startswith("price.")}
        self.assertEqual(set(ro), set(en))
        self.assertGreater(len(ro), 150)
        for k in ro:
            with self.subTest(key=k):
                self.assertEqual(sorted(re.findall(r"\{(\w+)\}", ro[k])), sorted(re.findall(r"\{(\w+)\}", en[k])))
                self.assertTrue(ro[k].strip() and en[k].strip())
                self.assertNotRegex(ro[k], "[şţŞŢ]", "comma-below, never cedilla")
        for js in ("prices.js", "pricecards.js", "pricesdash.js", "members.js"):
            text = open(os.path.join(WEB, "static", js), encoding="utf-8").read()
            for key in set(re.findall(r"t\('(price\.[a-z_]+)'\s*[,)]", text)):
                with self.subTest(js=js, key=key):
                    self.assertIn(key, ro, f"{js} uses {key}, which is not registered")
            self.assertNotIn("innerHTML", text, "text only")

    def test_migration_mirrors_the_tables(self):
        from kronvenue import members
        sql = "".join(open(os.path.join(ROOT, "migrations", name), encoding="utf-8").read()
                      for name in ("009_prices.sql", "020_member_point_spends.sql"))   # 020: points paying for tickets
        for schema in (price_rules.SCHEMA, members.SCHEMA):
            for table in re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", schema):
                self.assertIn(f"CREATE TABLE IF NOT EXISTS {table} (", sql)


class EngineHook(EngineCase):
    def test_without_the_hook_categories_are_refused_and_nothing_else_changes(self):
        from kronvenue.engine import EngineError
        vid = self.venue()
        ev = self.event(vid)
        self.assertIsNone(self.eng.prices)
        with self.assertRaises(EngineError) as cm:
            self.eng.reserve(ev["id"], "a@example.ro", 1, "k-hook-0001", categories=["adult"])
        self.assertEqual(cm.exception.message, "ticket categories are not available")
        o = self.eng.reserve(ev["id"], "a@example.ro", 2, "k-hook-0002")
        self.assertEqual((o["subtotal_bani"], o["qty"]), (10000, 2))
        self.assertNotIn("ticket_prices", o)


if __name__ == "__main__":
    unittest.main()
