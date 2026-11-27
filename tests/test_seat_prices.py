"""Seat map prices with a price card (engine.seat_map / seat_quote / seat_layout, PriceCore.seat_pricing, ext_seating).

The hall's own seat prices (event_seats.price_bani) are fixed when the layout is attached, from the event price of that
moment. With a price card the checkout prices every ticket from the card (category + the seat's difference to a standard
seat), so the data the seat map receives must carry the card's numbers: every seat's price with the default category, and
`pricing` with each category's price per seat type, the cheapest ('from X') and the surcharge apart. These tests check that
those numbers are the ones the category quote and the checkout really charge, and that an event without a card is unchanged.
"""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_prices import CARD, PriceCase, card  # noqa: E402
from test_apidocs import Schema, response_schema  # noqa: E402
from kronvenue import i18n, pages, pricing  # noqa: E402

STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "kronvenue", "web", "static")


class SeatMapPrices(PriceCase):
    def seated(self, *, with_card=True, surcharge=1000, wheelchair=1, wheelchair_bani=2000):
        ev = self.new_event(publish=False)            # 30.00 RON when the hall is attached: the layout's own prices
        body = {"kind": "screening_room", "rows": 2, "seats_first_row": 4, "vip_rows": 1, "wheelchair": wheelchair,
                "vip_surcharge_bani": surcharge}
        if wheelchair_bani is not None:
            body["wheelchair_bani"] = wheelchair_bani
        r = self.req("POST", f"/api/events/{ev['id']}/layout", headers=self.h, body=body)
        self.assertEqual(r.status, 200, r.text)
        c = None
        if with_card:
            c = self.new_card()
            self.assign(ev, c)                        # 3D, Wednesday 20:00: adult 44.00, student 33.00, child 15.00 ...
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/publish", headers=self.h).status, 200)
        return ev, c

    def seat_map(self, ev):
        r = self.req("GET", f"/api/public/events/{ev['id']}/seats")
        self.assertEqual(r.status, 200, r.text)
        return r.json()

    def one_of(self, m, kind):
        return next(s for s in m["seats"] if s["type"] == kind)

    def quote(self, ev, seats, cats):
        r = self.req("POST", f"/api/public/events/{ev['id']}/price-quote", body={"seats": seats, "categories": cats})
        self.assertEqual(r.status, 200, r.text)
        return r.json()

    # ------------------------------------------------------------------ the data
    def test_the_map_carries_the_card_prices_not_the_layout_ones(self):
        ev, c = self.seated()
        m = self.seat_map(ev)
        p = m["pricing"]
        self.assertEqual(p["default_category"], "adult")
        self.assertEqual([x["key"] for x in p["categories"]], [x["key"] for x in CARD["categories"]])
        self.assertEqual(p["categories"][2]["label_en"], "Child (3-12 years)")
        self.assertEqual(set(p["seat_types"]), {"standard", "vip", "wheelchair"})
        st, vip, wc = (p["seat_types"][k] for k in ("standard", "vip", "wheelchair"))
        self.assertEqual((st["surcharge_bani"], vip["surcharge_bani"], wc["surcharge_bani"]), (0, 1000, -1000))
        self.assertEqual((st["price_bani"], vip["price_bani"], wc["price_bani"]), (4400, 5400, 3400))   # not 3000 / 4000 / 2000
        self.assertEqual(st["prices"]["child"], 1500)
        self.assertEqual(vip["prices"]["child"], 2500)
        for t in p["seat_types"].values():
            self.assertEqual(t["from_bani"], min(t["prices"].values()))
            self.assertEqual(t["price_bani"], t["prices"]["adult"])
        for s in m["seats"]:
            self.assertEqual(s["price_bani"], p["seat_types"][s["type"]]["price_bani"], s["id"])
        self.assertEqual(m["prices"], {k: v["price_bani"] for k, v in p["seat_types"].items()})
        # a later change of the card shows on the map at once (new orders only: paid ones keep their snapshot)
        self.req("PUT", f"/api/price-cards/{c['id']}", headers=self.h,
                 body=card(categories=[{"key": "adult", "mode": "price", "value": 5000}] + CARD["categories"][1:]))
        again = self.seat_map(ev)["pricing"]["seat_types"]
        self.assertEqual((again["standard"]["price_bani"], again["vip"]["price_bani"]), (5000, 6000))

    def test_every_category_price_is_what_the_category_quote_and_the_checkout_charge(self):
        ev, _ = self.seated()
        m = self.seat_map(ev)
        p = m["pricing"]
        for kind in ("standard", "vip", "wheelchair"):
            seat = self.one_of(m, kind)["id"]
            st = p["seat_types"][kind]
            for cat in p["categories"]:
                tk = self.quote(ev, [seat], [cat["key"]])["tickets"][0]
                self.assertEqual(tk["price_bani"], st["prices"][cat["key"]], (kind, cat["key"]))
                self.assertEqual(tk["surcharge_bani"], st["surcharge_bani"], (kind, cat["key"]))
        std, vip = self.one_of(m, "standard")["id"], self.one_of(m, "vip")["id"]
        r = self.buy(ev, ["child", "student"], seats=[vip, std])
        self.assertEqual(r.status, 200, r.text)
        want = p["seat_types"]["vip"]["prices"]["child"] + p["seat_types"]["standard"]["prices"]["student"]
        self.assertEqual((r.json()["subtotal_bani"], r.json()["total_bani"]), (want, pricing.quote_subtotal(want).total))

    def test_the_maps_own_quote_is_what_a_checkout_without_categories_charges(self):
        ev, _ = self.seated()
        m = self.seat_map(ev)
        ids = [self.one_of(m, "standard")["id"], self.one_of(m, "vip")["id"], self.one_of(m, "wheelchair")["id"]]
        q = self.req("GET", f"/api/public/events/{ev['id']}/quote?seats={','.join(ids)}").json()
        by_id = {s["id"]: s["price_bani"] for s in m["seats"]}
        self.assertEqual({s["id"]: s["price_bani"] for s in q["seats"]}, {i: by_id[i] for i in ids})
        self.assertEqual(q["subtotal_bani"], 4400 + 5400 + 3400)
        r = self.req("POST", "/api/checkout", body={"event_id": ev["id"], "email": "old@example.ro", "qty": 3, "seats": ids,
                                                    "idempotency_key": "k-old-seat-client", "name": "Ion Popescu",
                                                    "phone": "0722 123 456"})
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual((r.json()["subtotal_bani"], r.json()["total_bani"]), (q["subtotal_bani"], q["total_bani"]))
        self.assertEqual(q["total_bani"], self.quote(ev, ids, ["adult"] * 3)["total_bani"])

    def test_the_event_json_and_the_page_headline_use_the_card(self):
        ev, _ = self.seated()
        m = self.seat_map(ev)
        view = self.req("GET", f"/api/public/events/{ev['id']}").json()
        self.assertEqual(view["seating"]["pricing"], m["pricing"])
        self.assertEqual(view["seating"]["prices"], m["prices"])
        low = min(t["from_bani"] for t in m["pricing"]["seat_types"].values())
        self.assertEqual(low, 500)                    # a child on the cheaper wheelchair space: 15.00 - 10.00
        for lang in ("ro", "en"):
            page = self.req("GET", f"/e/{ev['id']}?lang={lang}").text
            self.assertIn(pages.L(lang, "seat.price_from", price=pages.money(low, lang)), page)

    def test_without_a_card_the_map_is_exactly_as_before(self):
        ev, _ = self.seated(with_card=False)
        m = self.seat_map(ev)
        self.assertNotIn("pricing", m)
        self.assertEqual(m["prices"], {"standard": 3000, "vip": 4000, "wheelchair": 2000})
        self.assertEqual({s["type"]: s["price_bani"] for s in m["seats"]}, m["prices"])
        view = self.req("GET", f"/api/public/events/{ev['id']}").json()
        self.assertNotIn("pricing", view["seating"])
        q = self.req("GET", f"/api/public/events/{ev['id']}/quote?seats={self.one_of(m, 'vip')['id']}").json()
        self.assertEqual(q["subtotal_bani"], 4000)

    def test_the_answers_match_the_published_schema(self):
        ev, _ = self.seated()
        spec = self.req("GET", "/api/openapi.json").json()
        sch = Schema(spec)
        m = self.seat_map(ev)
        self.assertEqual(sch.errors(response_schema(spec, "getSeatMap", 200), m, strict=True), [])
        view = self.req("GET", f"/api/public/events/{ev['id']}").json()
        self.assertEqual(sch.errors(response_schema(spec, "getPublicEvent", 200), view, strict=True), [])
        ids = [s["id"] for s in m["seats"][:2]]
        q = self.req("GET", f"/api/public/events/{ev['id']}/quote?seats={','.join(ids)}").json()
        self.assertEqual(sch.errors(response_schema(spec, "quoteSeats", 200), q, strict=True), [])
        self.assertIn("pricing", spec["components"]["schemas"]["SeatMap"]["properties"])
        self.assertNotIn("pricing", spec["components"]["schemas"]["SeatMap"]["required"])

    # ------------------------------------------------------------------ the browser side
    def test_the_seat_map_script_shows_the_server_numbers(self):
        with open(os.path.join(STATIC, "seatmap.js"), encoding="utf-8") as f:
            js = f.read()
        self.assertIn("data.pricing", js)
        self.assertIn("'seat.js_diff_' + type", js)
        for kind in ("standard", "vip", "wheelchair"):
            for table in (i18n.RO, i18n.EN):
                self.assertIn("{sign}{amount}", table[f"seat.js_diff_{kind}"])
        self.assertIn("'seat.js_cat_price'", js)
        self.assertIn("'seat.price_from'", js)
        # the list of chosen seats and the tooltip (aria-label + an SVG title) both use the card's prices
        self.assertRegex(js, r"name\.textContent = .*categoryPrices\(s\)")
        self.assertRegex(js, r"parts\.push\(priceText\(s\)\)")
        self.assertIn("el('title'", js)
        self.assertNotIn("innerHTML", js)
        with open(os.path.join(STATIC, "prices.js"), encoding="utf-8") as f:
            pj = f.read()
        self.assertIn("KV_SEATS.pricing(id)", pj, "the category select of a seat shows that seat's price")
        self.assertFalse(re.search(r"price_bani\s*[+\-*]", js), "no price arithmetic in the browser")


if __name__ == "__main__":
    unittest.main()
