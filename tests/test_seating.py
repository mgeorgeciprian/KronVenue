"""Reserved seating: layout generator, pricing additions, engine rules, concurrency, expiry, HTTP API, pages, texts."""
import email
import email.policy
import itertools
import json
import math
import os
import re
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from pricing_support import legacy_prices  # noqa: E402
from qa_support import ApiCase, BUYER, EngineCase, MASTER, STARTS, Clock  # noqa: E402
from kronvenue import ext_seating as es  # noqa: E402
from kronvenue import i18n, pages, pricing  # noqa: E402
from kronvenue.engine import Engine, EngineError  # noqa: E402

STATIC = Path(__file__).resolve().parent.parent / "kronvenue" / "web" / "static"
PRICE, SURCHARGE = 3000, 1500   # standard seat 30 RON, VIP seat 45 RON


def room(kind="screening_room", **params):
    return es.generate_layout(kind, params)


class Generator(unittest.TestCase):
    def test_every_kind_gives_sound_seats(self):
        for kind in es.KINDS:
            with self.subTest(kind=kind):
                lay = room(kind)
                seats = lay["seats"]
                ids = [s["id"] for s in seats]
                self.assertEqual(len(ids), len(set(ids)), "seat ids are unique")
                p = lay["params"]
                self.assertEqual(len(seats), sum(p["seats_first_row"] + r * p["extra_per_row"] for r in range(p["rows"])))
                for s in seats:
                    self.assertEqual(s["id"], f"{s['row']}{s['number']}")
                    self.assertIn(s["type"], ("standard", "vip", "wheelchair"))
                    self.assertTrue(math.isfinite(s["x"]) and math.isfinite(s["y"]))
                    self.assertEqual(set(s), {"id", "row", "number", "section", "type", "x", "y", "rot"})
                by_row = {}
                for s in seats:
                    by_row.setdefault(s["row"], []).append(s["number"])
                for numbers in by_row.values():
                    self.assertEqual(numbers, list(range(1, len(numbers) + 1)))
                # nobody sits on top of anybody: neighbours are at least a seat width (a little less on a curve)
                for a, b in itertools.combinations(seats, 2):
                    self.assertGreater(math.hypot(a["x"] - b["x"], a["y"] - b["y"]), 0.94, (a["id"], b["id"]))
                b = lay["bounds"]
                self.assertEqual((b["min_x"], b["max_x"]), (min(s["x"] for s in seats), max(s["x"] for s in seats)))

    def test_straight_rows_exact(self):
        lay = room("straight", rows=3, seats_first_row=4, extra_per_row=2, aisles=0)
        self.assertEqual([len([s for s in lay["seats"] if s["row"] == r]) for r in "ABC"], [4, 6, 8])
        a = [s for s in lay["seats"] if s["row"] == "A"]
        self.assertEqual([s["x"] for s in a], [-1.5, -0.5, 0.5, 1.5])
        self.assertEqual({s["y"] for s in a}, {es.FIRST_ROW_Y})
        self.assertEqual({s["y"] for s in lay["seats"] if s["row"] == "B"}, {es.FIRST_ROW_Y + es.ROW_PITCH})

    def test_aisles_split_rows_into_sections(self):
        lay = room("straight", rows=1, seats_first_row=10, aisles=1)
        row = lay["seats"]
        self.assertEqual([s["section"] for s in row], [1] * 5 + [2] * 5)
        self.assertAlmostEqual(row[5]["x"] - row[4]["x"], 1.0 + es.AISLE_WIDTH)
        self.assertAlmostEqual(row[1]["x"] - row[0]["x"], 1.0)
        three = room("straight", rows=1, seats_first_row=11, aisles=2)["seats"]
        sizes = [sum(1 for s in three if s["section"] == k) for k in (1, 2, 3)]
        self.assertEqual(sum(sizes), 11)
        self.assertEqual(sorted(sizes), [3, 4, 4], "seats are shared out as evenly as possible")
        self.assertEqual(lay["sections"], 2)

    def test_vip_rows_back_and_front(self):
        back = room("straight", rows=5, seats_first_row=6, vip_rows=2)
        self.assertEqual({s["row"] for s in back["seats"] if s["type"] == "vip"}, {"D", "E"})
        front = room("straight", rows=5, seats_first_row=6, vip_rows=2, vip_from="front")
        self.assertEqual({s["row"] for s in front["seats"] if s["type"] == "vip"}, {"A", "B"})

    def test_wheelchair_spaces_take_the_ends_of_the_first_row(self):
        lay = room("straight", rows=3, seats_first_row=8, wheelchair=3, vip_rows=1)
        wc = [s["id"] for s in lay["seats"] if s["type"] == "wheelchair"]
        self.assertEqual(sorted(wc), ["A1", "A2", "A8"])
        self.assertEqual(len(lay["seats"]), 24, "a wheelchair space replaces a seat, it does not add one")
        both = room("straight", rows=3, seats_first_row=8, wheelchair=1, vip_rows=3, vip_from="front")
        self.assertEqual(next(s for s in both["seats"] if s["id"] == "A1")["type"], "wheelchair")
        self.assertEqual(next(s for s in both["seats"] if s["id"] == "A2")["type"], "vip")

    def test_curved_kinds_are_arcs_around_the_stage(self):
        for kind in ("curved", "fan", "amphitheatre"):
            with self.subTest(kind=kind):
                lay = room(kind)
                radii = {}
                for s in lay["seats"]:
                    radii.setdefault(s["row"], []).append(math.hypot(s["x"], s["y"]))
                means = []
                for row, rs in radii.items():
                    self.assertLess(max(rs) - min(rs), 0.03, f"row {row} is one arc")
                    means.append(sum(rs) / len(rs))
                self.assertEqual(means, sorted(means))
                for a, b in zip(means, means[1:]):
                    self.assertAlmostEqual(b - a, es.ROW_PITCH, delta=0.03)
                for r in lay["rows"]:
                    xs = [s["x"] for s in lay["seats"] if s["row"] == r]
                    self.assertEqual(xs, sorted(xs), "numbers run left to right")
                    first = next(s for s in lay["seats"] if s["row"] == r)
                    last = [s for s in lay["seats"] if s["row"] == r][-1]
                    self.assertGreater(first["rot"], 0)   # seats face the stage: left of centre turn right
                    self.assertLess(last["rot"], 0)

    def test_fan_rows_all_span_the_arc_and_curved_rows_keep_their_spacing(self):
        fan = room("fan", rows=4, seats_first_row=8, extra_per_row=3, aisles=0)
        spans = []
        for r in fan["rows"]:
            ts = [math.degrees(math.atan2(s["x"], s["y"])) for s in fan["seats"] if s["row"] == r]
            spans.append(max(ts) - min(ts))
        for sp in spans:
            self.assertAlmostEqual(sp, fan["params"]["arc_deg"], delta=0.5)
        curved = room("curved", rows=4, seats_first_row=8, extra_per_row=0, aisles=0)
        for r in curved["rows"]:
            row = [s for s in curved["seats"] if s["row"] == r]
            gaps = [math.dist((a["x"], a["y"]), (b["x"], b["y"])) for a, b in zip(row, row[1:])]
            self.assertAlmostEqual(min(gaps), max(gaps), delta=0.04)

    def test_deterministic_and_json_safe(self):
        a, b = room("amphitheatre"), room("amphitheatre")
        self.assertEqual(a, b)
        self.assertEqual(json.loads(json.dumps(a)), a)

    def test_row_labels(self):
        labels = [es.row_label(i) for i in range(es.MAX_ROWS)]
        self.assertEqual(len(set(labels)), es.MAX_ROWS)
        self.assertTrue(labels[:24] == list("ABCDEFGHJKLMNPQRSTUVWXYZ"))
        self.assertNotIn("I", "".join(labels))
        self.assertNotIn("O", "".join(labels))
        self.assertEqual(labels[24], "AA")
        big = room("straight", rows=es.MAX_ROWS, seats_first_row=10, aisles=0)
        self.assertIn("AA3", {s["id"] for s in big["seats"]})

    def test_bad_parameters_are_refused_with_texts_in_both_languages(self):
        cases = [
            ("nope", {}, "seat.v_kind"), (None, {}, "seat.v_kind"), (["straight"], {}, "seat.v_kind"),
            ("straight", {"colour": 1}, "seat.v_unknown"),
            ("straight", {"rows": 0}, "seat.v_range"), ("straight", {"rows": True}, "seat.v_range"),
            ("straight", {"rows": "8"}, "seat.v_range"), ("straight", {"rows": 8.5}, "seat.v_range"),
            ("straight", {"rows": es.MAX_ROWS + 1}, "seat.v_range"),
            ("straight", {"seats_first_row": 0}, "seat.v_range"),
            ("curved", {"arc_deg": 5}, "seat.v_range"), ("curved", {"arc_deg": 270}, "seat.v_range"),
            ("straight", {"vip_from": "middle"}, "seat.v_vip_from"),
            ("straight", {"rows": 3, "vip_rows": 4}, "seat.v_vip_rows"),
            ("straight", {"seats_first_row": 3, "wheelchair": 4}, "seat.v_wheelchair"),
            ("straight", {"seats_first_row": 3, "aisles": 3}, "seat.v_aisles"),
            ("straight", {"rows": 3, "seats_first_row": 2, "extra_per_row": -1}, "seat.v_row_size"),
            ("straight", {"rows": 40, "seats_first_row": 60, "extra_per_row": 0}, "seat.v_total"),
        ]
        for kind, params, key in cases:
            with self.subTest(kind=kind, params=params):
                with self.assertRaises(es.LayoutError) as cm:
                    es.generate_layout(kind, params)
                self.assertEqual(cm.exception.key, key)
                for lang in ("ro", "en"):
                    text = i18n.tr(lang, key, **{**cm.exception.params, "field": "x"})
                    self.assertNotEqual(text, key)
                    self.assertNotIn("{", text)

    def test_straight_ignores_an_arc(self):
        self.assertEqual(room("straight", arc_deg=90)["params"]["arc_deg"], 0)


class PricingAdditions(unittest.TestCase):
    PRICES = (0, 1, 30, 35, 40, 100, 500, 999, 3000, 3333, 5000, 12345, 100000, 99_999_999)

    def test_quote_subtotal_equals_quote_order_for_a_uniform_price(self):
        for price, qty in itertools.product(self.PRICES, range(1, 11)):
            self.assertEqual(pricing.quote_subtotal(price * qty), pricing.quote_order(price, qty), (price, qty))

    def test_commission_for_prices_equals_commission_for_a_uniform_price(self):
        sold = (0, 1, 150, 298, 299, 300, 301, 999, 1000, 1001, 2998, 2999, 3000, 3001, 9999)
        for s, price, qty in itertools.product(sold, self.PRICES[:-1], range(1, 11)):
            self.assertEqual(pricing.commission_for_prices(s, [price] * qty), pricing.commission(s, qty, price),
                             (s, price, qty))
        self.assertEqual(pricing.commission_for_prices(5, []), 0)

    @legacy_prices()
    def test_mixed_prices_worked_example(self):
        # with the legacy bands: ticket 300 is the last one in the 3% band, ticket 301 the first in the 2.5% band
        self.assertEqual(pricing.commission_for_prices(299, [3000, 4500]), 90 + 113)   # 112.5 rounds half up
        # a 30 bani seat pays at most its price; a free seat pays nothing but still takes its place in the count
        self.assertEqual(pricing.commission_for_prices(0, [30, 0, 3000]), 30 + 0 + 90)
        self.assertEqual(pricing.commission_for_prices(298, [0, 3000, 3000]), 0 + 90 + 75)
        self.assertEqual(pricing.quote_subtotal(3000 + 4500).buyer_fee, 150 + 120)

    def test_no_negative_and_cap(self):
        for s, prices in itertools.product((0, 299, 3000), ([1], [1, 2, 3], [5000, 1, 0, 40])):
            c = pricing.commission_for_prices(s, prices)
            self.assertGreaterEqual(c, 0)
            self.assertLessEqual(c, sum(prices))


class SeatedEngine(EngineCase):
    """Engine rules with one seated event: screening room A..F x 8 seats, row F VIP, A1 and A8 wheelchair."""

    def setUp(self):
        super().setUp()
        self.vid = self.venue()

    def seated(self, price=PRICE, vid=None, publish=True, **params):
        ev = self.eng.create_event(vid or self.vid, "Film", STARTS, 10, price)
        self.eng.set_seat_layout(ev["id"], room(**params) if params else room(), vip_surcharge_bani=SURCHARGE)
        return self.eng.publish_event(ev["id"]) if publish else self.eng.get_event(ev["id"])

    def book(self, ev, seats, email="a@example.ro", key=None):
        return self.eng.reserve(ev["id"], email, len(seats), key or f"k-{email}-{'-'.join(seats)}", seats=seats)

    def consistent(self, event_id):
        c = self.eng._conn()
        sold = c.execute("SELECT sold FROM events WHERE id = ?", (event_id,)).fetchone()[0]
        qty = c.execute("SELECT COALESCE(SUM(qty), 0) FROM orders WHERE event_id = ? AND status IN ('pending', 'paid')",
                        (event_id,)).fetchone()[0]
        active = c.execute("SELECT COUNT(*) FROM seat_claims WHERE event_id = ? AND status IN ('held', 'sold')",
                           (event_id,)).fetchone()[0]
        twice = c.execute("SELECT COUNT(*) FROM (SELECT seat_id FROM seat_claims WHERE event_id = ? AND "
                          "status IN ('held', 'sold') GROUP BY seat_id HAVING COUNT(*) > 1)", (event_id,)).fetchone()[0]
        partial = c.execute("SELECT COUNT(*) FROM orders o WHERE o.event_id = ? AND o.status IN ('pending', 'paid') "
                            "AND (SELECT COUNT(*) FROM seat_claims k WHERE k.order_id = o.id AND k.status <> 'released') "
                            "<> o.qty", (event_id,)).fetchone()[0]
        self.assertEqual((sold, qty, active, twice, partial), (sold, sold, sold, 0, 0))

    # ------------------------------------------------------------------ layout
    def test_attaching_a_layout_sets_capacity_prices_and_status(self):
        ev = self.seated(publish=False)
        self.assertEqual(ev["capacity"], 48)
        info = self.eng.seat_layout(ev["id"])
        self.assertEqual(info["seat_count"], 48)
        self.assertEqual(info["prices"], {"standard": 3000, "vip": 4500, "wheelchair": 3000})
        m = self.eng.seat_map(ev["id"])
        self.assertEqual(m["counts"], {"available": 48, "held": 0, "sold": 0})
        self.assertEqual({s["status"] for s in m["seats"]}, {"available"})
        self.assertEqual(m["seats"][0]["id"], "A1")

    def test_wheelchair_price_can_differ(self):
        ev = self.eng.create_event(self.vid, "Film", STARTS, 10, PRICE)
        self.eng.set_seat_layout(ev["id"], room(), vip_surcharge_bani=0, wheelchair_bani=1000)
        self.assertEqual(self.eng.seat_layout(ev["id"])["prices"], {"standard": 3000, "vip": 3000, "wheelchair": 1000})

    def test_only_draft_events_take_a_layout(self):
        ev = self.seated()
        self.assertEqual(self.code(lambda: self.eng.set_seat_layout(ev["id"], room())), "not_active")
        self.assertEqual(self.code(lambda: self.eng.remove_seat_layout(ev["id"])), "not_active")

    def test_layout_can_be_replaced_and_removed_while_draft(self):
        ev = self.seated(publish=False)
        self.eng.set_seat_layout(ev["id"], room("straight", rows=2, seats_first_row=5))
        self.assertEqual(self.eng.get_event(ev["id"])["capacity"], 10)
        self.assertEqual(self.eng.seat_map(ev["id"])["counts"]["available"], 10)
        self.eng.remove_seat_layout(ev["id"])
        self.assertIsNone(self.eng.seat_layout(ev["id"]))
        self.assertEqual(self.code(lambda: self.eng.seat_map(ev["id"])), "not_found")
        pub = self.eng.publish_event(ev["id"])   # general admission again
        self.assertEqual(self.eng.reserve(pub["id"], "a@example.ro", 2, "ga-key-1")["qty"], 2)

    def test_layout_larger_than_the_venue_is_refused(self):
        small = self.venue(capacity=20)
        ev = self.eng.create_event(small, "Film", STARTS, 10, PRICE)
        self.assertEqual(self.code(lambda: self.eng.set_seat_layout(ev["id"], room())), "bad_input")
        self.assertEqual(self.eng.get_event(ev["id"])["capacity"], 10)

    def test_malformed_layouts_are_refused(self):
        ev = self.eng.create_event(self.vid, "Film", STARTS, 10, PRICE)
        good = room("straight", rows=1, seats_first_row=3)

        def bad(mutate):
            lay = json.loads(json.dumps(good))
            mutate(lay)
            return self.code(lambda: self.eng.set_seat_layout(ev["id"], lay))
        self.assertEqual(bad(lambda l: l["seats"].append(dict(l["seats"][0]))), "bad_input")      # duplicate id
        self.assertEqual(bad(lambda l: l["seats"][0].update(type="royal")), "bad_input")
        self.assertEqual(bad(lambda l: l["seats"][0].update(id="a1")), "bad_input")
        self.assertEqual(bad(lambda l: l["seats"][0].update(x=float("nan"))), "bad_input")
        self.assertEqual(bad(lambda l: l.update(seats=[])), "bad_input")
        self.assertEqual(self.code(lambda: self.eng.set_seat_layout(ev["id"], good, vip_surcharge_bani=-1)), "bad_input")
        self.assertIsNone(self.eng.seat_layout(ev["id"]))

    # ------------------------------------------------------------------ reserving
    def test_seats_are_required_here_and_refused_on_general_admission(self):
        ev = self.seated()
        self.assertEqual(self.code(lambda: self.eng.reserve(ev["id"], "a@example.ro", 1, "no-seats-1")), "bad_input")
        ga = self.event(self.vid, 20)
        self.assertEqual(self.code(lambda: self.eng.reserve(ga["id"], "a@example.ro", 1, "ga-seats-1", seats=["A1"])),
                         "bad_input")
        self.assertEqual(self.eng.get_event(ga["id"])["sold"], 0)
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 0)

    def test_seat_input_is_validated(self):
        ev = self.seated()
        for seats, qty in ((["A1"], 2), (["A1", "A2"], 1), (["A1", "A1"], 2), (["Z99"], 1), (["A1;"], 1), ([1], 1),
                           ("A1", 1), ([], 1), ([f"A{i}" for i in range(1, 9)] + ["B1", "B2", "B3"], 10)):
            with self.subTest(seats=seats, qty=qty):
                self.assertEqual(self.code(lambda: self.eng.reserve(ev["id"], "a@example.ro", qty, "bad-k-0001",
                                                                    seats=seats)), "bad_input")
        self.consistent(ev["id"])
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 0)

    def test_seat_ids_are_case_and_space_insensitive(self):
        ev = self.seated()
        o = self.book(ev, [" b2 ", "B3"])
        self.assertEqual([s["id"] for s in o["seats"]], ["B2", "B3"])

    def test_quote_uses_the_true_price_of_each_seat(self):
        ev = self.seated()
        o = self.book(ev, ["F1", "A3"])           # one VIP (45), one standard (30)
        self.assertEqual((o["subtotal_bani"], o["buyer_fee_bani"], o["total_bani"]), (7500, 270, 7770))
        self.assertEqual(o["subtotal_bani"], 3000 + 4500)
        self.assertNotEqual(o["buyer_fee_bani"], pricing.quote_order(PRICE, 2).buyer_fee,
                            "the fee follows the real prices, not event price x qty")
        self.assertEqual(o["buyer_fee_bani"], pricing.quote_subtotal(7500).buyer_fee)
        self.assertEqual([(s["id"], s["type"], s["price_bani"]) for s in o["seats"]],
                         [("A3", "standard", 3000), ("F1", "vip", 4500)], "seats come back in room order")
        self.assertEqual(o["status"], "pending")
        ev2 = self.eng.get_event(ev["id"])
        self.assertEqual((ev2["sold"], ev2["remaining"]), (2, 46))
        q = self.eng.seat_quote(ev["id"], ["A3", "F1"])
        self.assertEqual((q["subtotal_bani"], q["buyer_fee_bani"], q["total_bani"]), (7500, 270, 7770))
        # every seat type, every size: the order and the quote agree with the pricing module
        for seats in (["A1"], ["F8"], ["A1", "F8", "C4"], ["F1", "F2", "F3", "F4"]):
            q = self.eng.seat_quote(ev["id"], seats)
            prices = [s["price_bani"] for s in q["seats"]]
            self.assertEqual(q["subtotal_bani"], sum(prices))
            self.assertEqual(q["buyer_fee_bani"], pricing.quote_subtotal(sum(prices)).buyer_fee)

    def test_a_seat_cannot_be_sold_twice(self):
        ev = self.seated()
        self.book(ev, ["A3", "A4"], "first@example.ro")
        with self.assertRaises(EngineError) as cm:
            self.book(ev, ["A4", "A5"], "second@example.ro")
        self.assertEqual((cm.exception.code, cm.exception.seats), ("sold_out", ["A4"]))
        m = {s["id"]: s["status"] for s in self.eng.seat_map(ev["id"])["seats"]}
        self.assertEqual((m["A3"], m["A4"], m["A5"]), ("held", "held", "available"), "nothing of the failed order stays")
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 2)
        self.consistent(ev["id"])

    def test_the_database_itself_refuses_a_second_active_claim(self):
        ev = self.seated()
        o1 = self.book(ev, ["C2"], "one@example.ro")
        o2 = self.eng.reserve(ev["id"], "two@example.ro", 1, "other-key-1", seats=["C3"])
        c = self.eng._conn()
        with self.assertRaises(sqlite3.IntegrityError):
            c.execute("INSERT INTO seat_claims (order_id, event_id, seat_id, seq, price_bani, status, created_at) "
                      "VALUES (?, ?, 'C2', 0, 3000, 'held', 'x')", (o2["id"], ev["id"]))
        # a released claim does not block, and the same order can hold the seat again afterwards
        c.execute("UPDATE seat_claims SET status = 'released' WHERE order_id = ?", (o1["id"],))
        c.execute("INSERT INTO seat_claims (order_id, event_id, seat_id, seq, price_bani, status, created_at) "
                  "VALUES (?, ?, 'C2', 1, 3000, 'held', 'x')", (o2["id"], ev["id"]))

    def test_a_replay_gets_the_same_order_and_a_changed_replay_is_refused(self):
        ev = self.seated()
        a = self.eng.reserve(ev["id"], "a@example.ro", 2, "same-key-1", seats=["B1", "B2"])
        b = self.eng.reserve(ev["id"], "a@example.ro", 2, "same-key-1", seats=["B2", "B1"])   # order of ids is irrelevant
        self.assertEqual(a["id"], b["id"])
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 2)
        for seats in (["B1", "B3"], None):
            with self.subTest(seats=seats):
                self.assertEqual(self.code(lambda: self.eng.reserve(ev["id"], "a@example.ro", 2, "same-key-1", seats=seats)),
                                 "bad_input")
        self.consistent(ev["id"])

    # ------------------------------------------------------------------ holds
    def test_a_hold_runs_out_after_ten_minutes_and_frees_the_seats(self):
        ev = self.seated()
        o = self.book(ev, ["D4", "D5"], "slow@example.ro")
        self.clock.t += 599
        self.assertEqual(self.eng.seat_map(ev["id"])["counts"]["held"], 2)
        with self.assertRaises(EngineError) as cm:
            self.book(ev, ["D5"], "fast@example.ro")
        self.assertEqual(cm.exception.seats, ["D5"])
        self.clock.t += 2   # 601 s
        m = self.eng.seat_map(ev["id"])
        self.assertEqual(m["counts"], {"available": 48, "held": 0, "sold": 0},
                         "a hold that ran out is free for everyone even before the sweep")
        self.assertEqual(self.eng.get_order(o["id"])["status"], "pending")   # nobody swept yet
        taken = self.book(ev, ["D5", "D6"], "fast@example.ro")               # reserving sweeps and succeeds
        self.assertEqual(taken["status"], "pending")
        self.assertEqual(self.eng.get_order(o["id"])["status"], "expired")
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 2)
        self.consistent(ev["id"])

    def test_expire_holds_releases_seats_and_stock(self):
        ev = self.seated()
        self.book(ev, ["A2"], "x@example.ro")
        self.book(ev, ["A3", "A4"], "y@example.ro")
        self.clock.t += 601
        self.assertEqual(self.eng.expire_holds(), 2)
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 0)
        self.assertEqual(self.eng.seat_map(ev["id"])["counts"]["available"], 48)
        self.assertEqual(self.eng.expire_holds(), 0)
        self.consistent(ev["id"])

    def test_cancelling_an_order_frees_its_seats_at_once(self):
        ev = self.seated()
        o = self.book(ev, ["E1", "E2"], "x@example.ro")
        self.assertEqual(self.eng.cancel_order(o["id"])["status"], "expired")
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 0)
        self.assertEqual(self.eng.seat_map(ev["id"])["counts"]["available"], 48)
        self.assertEqual(self.eng.cancel_order(o["id"])["status"], "expired", "cancelling twice is harmless")
        self.assertEqual(self.book(ev, ["E1"], "z@example.ro")["status"], "pending")
        paid = self.book(ev, ["E5"], "p@example.ro")
        self.eng.confirm_paid("evt-1", paid["id"], "ref-1")
        self.assertEqual(self.code(lambda: self.eng.cancel_order(paid["id"])), "not_active")
        self.assertEqual(self.code(lambda: self.eng.cancel_order("no-such-order")), "not_found")
        self.consistent(ev["id"])

    # ------------------------------------------------------------------ paying
    def test_payment_issues_one_ticket_per_seat_bound_to_it(self):
        ev = self.seated()
        o = self.book(ev, ["F2", "A5"], "buyer@example.ro")
        tickets = self.eng.confirm_paid("evt-1", o["id"], "ref-1", amount_bani=o["total_bani"])
        self.assertEqual([(t["seat"]["id"], t["seat"]["row"], t["seat"]["number"], t["seat"]["type"]) for t in tickets],
                         [("A5", "A", 5, "standard"), ("F2", "F", 2, "vip")])
        self.assertEqual(len({t["id"] for t in tickets}), 2)
        paid = self.eng.get_order(o["id"])
        self.assertEqual(paid["status"], "paid")
        self.assertEqual([s["id"] for s in paid["seats"]], ["A5", "F2"])
        self.assertEqual(self.eng.seat_map(ev["id"])["counts"], {"available": 46, "held": 0, "sold": 2})
        self.assertEqual(self.code(lambda: self.book(ev, ["A5"], "late@example.ro")), "sold_out")
        # a replay of the same payment event changes nothing
        again = self.eng.confirm_paid("evt-1", o["id"], "ref-1")
        self.assertEqual([t["id"] for t in again], [t["id"] for t in tickets])
        n = self.eng._conn().execute("SELECT COUNT(*) FROM tickets WHERE order_id = ?", (o["id"],)).fetchone()[0]
        self.assertEqual(n, 2)
        self.consistent(ev["id"])
        # paid seats stay sold for ever, whatever time it is
        self.clock.t += 10_000
        self.eng.expire_holds()
        self.assertEqual(self.eng.seat_map(ev["id"])["counts"]["sold"], 2)

    @legacy_prices()   # 3% of each seat's price, worked by hand below
    def test_commission_follows_the_price_of_each_seat(self):
        v = self.venue()
        for i in range(2):                                    # use up the two free-trial events first
            self.event(v, 10)
        ev = self.seated(vid=v)
        self.assertEqual(ev["tier"], "standard")
        o = self.book(ev, ["F1", "A3"], "buyer@example.ro")
        self.eng.confirm_paid("evt-1", o["id"], "ref-1")
        paid = self.eng.get_order(o["id"])
        self.assertEqual(paid["commission_bani"], pricing.commission_for_prices(0, [3000, 4500]))
        self.assertEqual(paid["commission_bani"], 90 + 135)
        o2 = self.book(ev, ["A4"], "second@example.ro")
        self.eng.confirm_paid("evt-2", o2["id"], "ref-2")
        self.assertEqual(self.eng.get_order(o2["id"])["commission_bani"], pricing.commission(2, 1, 3000))
        d = self.eng.venue_dashboard(v)
        row = next(r for r in d["events"] if r["event"]["id"] == ev["id"])
        self.assertEqual((row["sold"], row["gross_bani"], row["buyer_fees_bani"], row["commission_bani"]),
                         (3, 7500 + 3000, 270 + 180, 225 + 90))
        self.assertEqual(d["month_tickets"], 3)

    def test_free_trial_events_owe_no_commission(self):
        ev = self.seated()                                     # the venue's first event: free trial
        self.assertEqual((ev["tier"], ev["flat_fee_bani"]), ("free_trial", 0))
        o = self.book(ev, ["F1", "A3"], "buyer@example.ro")
        self.eng.confirm_paid("evt-1", o["id"], "ref-1")
        self.assertEqual(self.eng.get_order(o["id"])["commission_bani"], 0)
        self.assertEqual(self.eng.venue_dashboard(self.vid)["month_tickets"], 0)

    def test_free_trial_cap_cannot_hide_seats(self):
        ev = self.eng.create_event(self.vid, "Big room", STARTS, 10, PRICE)
        self.eng.set_seat_layout(ev["id"], room("straight", rows=10, seats_first_row=15))   # 150 seats
        with self.assertRaises(EngineError) as cm:
            self.eng.publish_event(ev["id"])
        self.assertEqual((cm.exception.code, cm.exception.message), ("bad_input", "free trial events allow at most 100 seats"))
        self.assertEqual(self.eng.get_venue(self.vid)["free_events_used"], 0, "the free slot was not spent")
        self.assertEqual(self.eng.get_event(ev["id"])["status"], "draft")
        self.eng.set_seat_layout(ev["id"], room("straight", rows=10, seats_first_row=10))   # 100 seats are fine
        self.assertEqual(self.eng.publish_event(ev["id"])["capacity"], 100)
        # a venue past its free events sells all 150
        v2 = self.venue()
        for _ in range(2):
            self.event(v2, 10)
        big = self.eng.create_event(v2, "Big room", STARTS, 10, PRICE)
        self.eng.set_seat_layout(big["id"], room("straight", rows=10, seats_first_row=15))
        pub = self.eng.publish_event(big["id"])
        self.assertEqual((pub["tier"], pub["capacity"], pub["flat_fee_bani"]), ("standard", 150, pricing.flat_fee(150)))

    def test_free_seats_are_confirmed_at_once(self):
        ev = self.seated(price=0)
        # standard seats cost nothing; a VIP seat still has the surcharge
        free = self.book(ev, ["A3", "A4"], "f@example.ro")
        self.assertEqual((free["status"], free["total_bani"]), ("paid", 0))
        self.assertEqual([t["seat"]["id"] for t in free["tickets"]], ["A3", "A4"])
        self.assertEqual(self.eng.seat_map(ev["id"])["counts"]["sold"], 2)
        vip = self.book(ev, ["F4"], "g@example.ro")
        self.assertEqual((vip["status"], vip["subtotal_bani"]), ("pending", 1500))
        self.consistent(ev["id"])

    def test_late_payment_takes_the_seats_back_if_they_are_still_free(self):
        ev = self.seated()
        o = self.book(ev, ["B4", "B5"], "late@example.ro")
        self.clock.t += 601
        self.eng.expire_holds()
        self.assertEqual(self.eng.get_order(o["id"])["status"], "expired")
        tickets = self.eng.confirm_paid("evt-late", o["id"], "ref-late")
        self.assertEqual([t["seat"]["id"] for t in tickets], ["B4", "B5"])
        self.assertEqual(self.eng.seat_map(ev["id"])["counts"], {"available": 46, "held": 0, "sold": 2})
        self.consistent(ev["id"])

    def test_late_payment_for_seats_somebody_else_took_is_a_refund(self):
        ev = self.seated()
        o = self.book(ev, ["B4", "B5"], "late@example.ro")
        self.clock.t += 601
        rival = self.book(ev, ["B5", "B6"], "rival@example.ro")      # sweeps the first hold, takes B5
        self.assertEqual(self.eng.confirm_paid("evt-late", o["id"], "ref-late"), [])
        self.assertEqual(self.eng.get_order(o["id"])["status"], "refund_due")
        self.assertEqual(self.eng.get_order(rival["id"])["status"], "pending")
        m = {s["id"]: s["status"] for s in self.eng.seat_map(ev["id"])["seats"]}
        self.assertEqual((m["B4"], m["B5"], m["B6"]), ("available", "held", "held"))
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 2)
        self.consistent(ev["id"])

    # ------------------------------------------------------------------ door
    def test_the_scanner_result_and_manifest_carry_the_seat(self):
        ev = self.seated()
        o = self.book(ev, ["C6"], "d@example.ro")
        t = self.eng.confirm_paid("evt-1", o["id"], "ref-1")[0]
        code = self.eng.set_door_code(ev["id"])
        self.eng.scanner_login(ev["id"], code)
        tok = self.eng.ticket_token(t["id"])
        r = self.eng.scan(ev["id"], tok, "dev-1", "2030-06-01T19:00:00Z")
        self.assertEqual((r["result"], r["seat"]), ("accepted", "C6"))
        self.assertEqual(self.eng.scan(ev["id"], tok, "dev-1", "2030-06-01T19:00:05Z")["seat"], "C6")
        self.assertEqual(self.eng.scanner_manifest(ev["id"])["seats"], {t["id"]: "C6"})
        # general admission: nothing new appears
        ga = self.event(self.vid, 20)
        go = self.eng.reserve(ga["id"], "e@example.ro", 1, "ga-door-key-1")
        gt = self.eng.confirm_paid("evt-2", go["id"], "ref-2")[0]
        gr = self.eng.scan(ga["id"], self.eng.ticket_token(gt["id"]), "dev-1", "2030-06-01T19:00:00Z")
        self.assertEqual(set(gr), {"result", "ticket_id", "first_scanned_at"})
        self.assertNotIn("seats", self.eng.scanner_manifest(ga["id"]))
        self.assertNotIn("seats", self.eng.get_order(go["id"]))
        self.assertNotIn("seat", gt)


class ConcurrentSeats(unittest.TestCase):
    """Real threads, each with its own engine (its own SQLite connection), released together."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = os.path.join(self._tmp.name, "kv.db")
        self.clock = Clock()
        self.eng = Engine(self.path, MASTER, clock=self.clock)
        self.vid = self.eng.create_venue("owner@example.ro")["venue_id"]
        self.eng.save_profile(self.vid, "Club", "Str 1", "Cluj", 500, "RO1")
        self.eng.link_payout(self.vid, "acct_1")
        ev = self.eng.create_event(self.vid, "Film", STARTS, 10, PRICE)
        self.eng.set_seat_layout(ev["id"], room("straight", rows=2, seats_first_row=10, aisles=0))
        self.ev = self.eng.publish_event(ev["id"])

    def tearDown(self):
        self.eng.close()
        self._tmp.cleanup()

    def run_threads(self, n, fn):
        barrier = threading.Barrier(n)
        results = [None] * n

        def worker(i):
            eng = Engine(self.path, MASTER, clock=self.clock)
            try:
                barrier.wait(timeout=30)
                results[i] = ("ok", fn(i, eng))
            except EngineError as e:
                results[i] = ("err", e.code)
            except BaseException as e:   # shown by the assertions below
                results[i] = ("crash", repr(e))
            finally:
                eng.close()
        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=120)
        self.assertNotIn(None, results, "a thread did not finish")
        self.assertEqual([r for r in results if r[0] == "crash"], [])
        return results

    def check_database(self):
        c = self.eng._conn()
        active = c.execute("SELECT seat_id, COUNT(*) FROM seat_claims WHERE status IN ('held', 'sold') GROUP BY seat_id"
                           ).fetchall()
        self.assertTrue(all(r[1] == 1 for r in active), "a seat is active in two orders")
        sold = c.execute("SELECT sold FROM events WHERE id = ?", (self.ev["id"],)).fetchone()[0]
        self.assertEqual(sold, len(active))
        self.assertEqual(sold, c.execute("SELECT COALESCE(SUM(qty), 0) FROM orders WHERE status = 'pending'").fetchone()[0])
        partial = c.execute("SELECT COUNT(*) FROM orders o WHERE (SELECT COUNT(*) FROM seat_claims k WHERE k.order_id = "
                            "o.id AND k.status = 'held') <> o.qty AND o.status = 'pending'").fetchone()[0]
        self.assertEqual(partial, 0, "an order holds some of its seats but not all")

    def test_thirty_threads_one_seat_exactly_one_wins(self):
        results = self.run_threads(30, lambda i, e: e.reserve(
            self.ev["id"], f"b{i}@example.ro", 1, f"same-seat-{i}", seats=["A5"])["id"])
        self.assertEqual(sum(1 for r in results if r[0] == "ok"), 1)
        self.assertEqual({r[1] for r in results if r[0] == "err"}, {"sold_out"})
        self.assertEqual(sum(1 for r in results if r[0] == "err"), 29)
        self.check_database()
        self.assertEqual(self.eng.get_event(self.ev["id"])["sold"], 1)

    def test_twenty_threads_ten_seats_each_seat_goes_to_one_buyer(self):
        wanted = [f"B{n}" for n in range(1, 11)]
        results = self.run_threads(20, lambda i, e: e.reserve(
            self.ev["id"], f"b{i}@example.ro", 1, f"ten-{i}", seats=[wanted[i % 10]])["seats"][0]["id"])
        ok = [r[1] for r in results if r[0] == "ok"]
        self.assertEqual(len(ok), 10)
        self.assertEqual(sorted(ok), sorted(wanted), "every seat sold exactly once")
        self.assertEqual({r[1] for r in results if r[0] == "err"}, {"sold_out"})
        self.check_database()
        self.assertEqual(self.eng.seat_map(self.ev["id"])["counts"]["held"], 10)

    def test_overlapping_pairs_never_split_an_order(self):
        # 24 buyers each want two neighbouring seats of row A: a won pair is whole, a lost pair leaves nothing behind
        results = self.run_threads(24, lambda i, e: e.reserve(
            self.ev["id"], f"b{i}@example.ro", 2, f"pair-{i}", seats=[f"A{i % 9 + 1}", f"A{i % 9 + 2}"])["id"])
        self.assertEqual({r[1] for r in results if r[0] == "err"}, {"sold_out"})
        won = [r[1] for r in results if r[0] == "ok"]
        self.assertGreaterEqual(len(won), 1)
        self.assertLessEqual(len(won), 5)
        self.check_database()
        self.assertEqual(self.eng.get_event(self.ev["id"])["sold"], 2 * len(won))

    def test_payments_and_new_orders_at_the_same_moment(self):
        orders = [self.eng.reserve(self.ev["id"], f"p{i}@example.ro", 1, f"pay-{i}", seats=[f"A{i + 1}"]) for i in range(5)]

        def work(i, e):
            if i < 5:                      # five buyers pay for A1..A5
                return len(e.confirm_paid(f"evt-{i}", orders[i]["id"], f"ref-{i}"))
            seat = f"A{i - 4}" if i < 10 else f"B{i - 9}"     # five others go for the same A seats, five for B1..B5
            return e.reserve(self.ev["id"], f"n{i}@example.ro", 1, f"new-{i}", seats=[seat])["id"]
        results = self.run_threads(15, work)
        self.assertEqual([r for r in results[:5]], [("ok", 1)] * 5)
        self.assertEqual([r[0] for r in results[5:10]], ["err"] * 5, "the seats being paid for cannot be taken")
        self.assertEqual([r[0] for r in results[10:]], ["ok"] * 5)
        self.assertEqual(self.eng.seat_map(self.ev["id"])["counts"], {"available": 10, "held": 5, "sold": 5})


class SeatedApi(ApiCase):
    def make(self, price=PRICE, vis="public", publish=True, **layout):
        key = self.venue()
        h = {"X-Venue-Key": key}
        ev = self.event(key, capacity=10, price=price, vis=vis, publish=False)
        r = self.req("POST", f"/api/events/{ev['id']}/layout", headers=h,
                     body={"kind": "screening_room", "vip_surcharge_bani": SURCHARGE, **layout})
        self.assertEqual(r.status, 200, r.text)
        if publish:
            p = self.req("POST", f"/api/events/{ev['id']}/publish", headers=h)
            self.assertEqual(p.status, 200, p.text)
        ev["invite_token"] = ev.get("invite_token")
        return key, ev

    def buy(self, ev, seats, email="buyer@example.ro", qty=None, idem=None, lang=None, **extra):
        body = {"event_id": ev["id"], "email": email, "qty": len(seats) if qty is None else qty, "seats": seats,
                "idempotency_key": idem or "k-" + re.sub(r"[^A-Za-z0-9]", "", email) + "-" + "-".join(map(str, seats)) + "-00",
                **BUYER, **extra}
        return self.req("POST", "/api/checkout" + (f"?lang={lang}" if lang else ""), body=body)

    def pay(self, order_id):
        r = self.req("POST", f"/api/test-payments/{order_id}/complete")
        self.assertEqual(r.status, 200, r.text)
        return r.json()

    # ------------------------------------------------------------------ layout routes
    def test_layout_routes_need_the_venue_key_and_its_own_event(self):
        key, ev = self.make(publish=False)
        base = f"/api/events/{ev['id']}/layout"
        self.assertEqual(self.req("GET", base).status, 401)
        self.assertEqual(self.req("POST", base, body={"kind": "straight"}).status, 401)
        self.assertEqual(self.req("DELETE", base).status, 401)
        other = self.venue()
        for method, body in (("GET", None), ("POST", {"kind": "straight"}), ("DELETE", None)):
            self.assertEqual(self.req(method, base, headers={"X-Venue-Key": other}, body=body).status, 404, method)
        r = self.req("GET", base, headers={"X-Venue-Key": key})
        self.assertEqual(r.status, 200)
        self.assertEqual(r.json()["seat_count"], 48)
        self.assertEqual(r.json()["prices"], {"standard": 3000, "vip": 4500, "wheelchair": 3000})
        self.assertEqual(self.req("PUT", base, headers={"X-Venue-Key": key}, body={}).status, 405)

    def test_attach_returns_the_event_with_its_new_capacity(self):
        key, ev = self.make(publish=False, rows=4, seats_first_row=6, vip_rows=0, wheelchair=0)
        r = self.req("POST", f"/api/events/{ev['id']}/layout", headers={"X-Venue-Key": key},
                     body={"kind": "fan", "rows": 3, "seats_first_row": 5, "extra_per_row": 1, "arc_deg": 70, "aisles": 1})
        j = r.json()
        self.assertEqual(j["event"]["capacity"], 18)
        self.assertEqual(j["layout"]["seat_count"], 18)
        self.assertEqual(j["layout"]["kind"], "fan")
        self.assertEqual(j["layout"]["layout"]["params"]["arc_deg"], 70)
        self.assertEqual(j["layout"]["layout"]["front"], "stage")
        s = j["layout"]["seats"][0]
        self.assertEqual(set(s), {"id", "row", "number", "section", "type", "x", "y", "rot", "price_bani", "status"})

    def test_layout_requests_are_validated_in_the_visitors_language(self):
        key, ev = self.make(publish=False)
        url, h = f"/api/events/{ev['id']}/layout", {"X-Venue-Key": key}
        r = self.req("POST", url + "?lang=en", headers=h, body={"kind": "straight", "rows": "8"})
        self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"))
        self.assertEqual(r.json()["message"], i18n.tr("en", "seat.v_range", field=i18n.tr("en", "seat.f_rows"), lo=1, hi=40))
        r = self.req("POST", url + "?lang=ro", headers=h, body={"kind": "straight", "rows": "8"})
        self.assertIn("Numărul de rânduri", r.json()["message"])
        for body, key_ in (({"kind": "ballroom"}, "seat.v_kind"), ({}, "seat.v_kind"), ({"kind": "straight", "stage": 1}, "seat.v_unknown"),
                           ({"kind": "straight", "rows": 2, "vip_rows": 3}, "seat.v_vip_rows")):
            r = self.req("POST", url + "?lang=en", headers=h, body=body)
            self.assertEqual(r.status, 400, body)
            self.assertTrue(r.json()["message"].startswith(i18n.tr("en", key_).split("{")[0]), (body, r.json()))
        r = self.req("POST", url, headers=h, body={"kind": "straight", "vip_surcharge_bani": -5})
        self.assertEqual(r.status, 400)
        r = self.req("POST", url, headers=h, body={"kind": "straight", "vip_surcharge_bani": "x"})
        self.assertEqual(r.status, 400)
        self.assertEqual(self.req("POST", url, headers=h, body=[1]).status, 400)

    def test_layout_is_for_draft_events_only(self):
        key, ev = self.make()
        h = {"X-Venue-Key": key}
        url = f"/api/events/{ev['id']}/layout"
        for method, body in (("POST", {"kind": "straight"}), ("DELETE", None)):
            r = self.req(method, url + "?lang=en", headers=h, body=body)
            self.assertEqual((r.status, r.json()["error"]), (409, "not_active"), method)
            self.assertEqual(r.json()["message"], i18n.tr("en", "seat.e_draft_only"))
        self.assertEqual(self.req("GET", url, headers=h).status, 200, "reading is fine")

    def test_delete_goes_back_to_general_admission(self):
        key, ev = self.make(publish=False)
        h = {"X-Venue-Key": key}
        r = self.req("DELETE", f"/api/events/{ev['id']}/layout", headers=h)
        self.assertEqual(r.status, 200)
        self.assertEqual(self.req("GET", f"/api/events/{ev['id']}/layout", headers=h).status, 404)
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/publish", headers=h).status, 200)
        c = self.checkout(ev, 2)
        self.assertEqual(c.status, 200, c.text)

    def test_publishing_a_big_room_in_the_free_trial_says_why_not(self):
        key = self.venue(capacity=500)
        h = {"X-Venue-Key": key}
        ev = self.event(key, capacity=10, publish=False)
        self.req("POST", f"/api/events/{ev['id']}/layout", headers=h, body={"kind": "straight", "rows": 10, "seats_first_row": 15})
        r = self.req("POST", f"/api/events/{ev['id']}/publish?lang=en", headers=h)
        self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"))
        self.assertEqual(r.json()["message"], i18n.tr("en", "seat.e_trial", n=100))
        self.assertIn("100", r.json()["message"])

    # ------------------------------------------------------------------ public seat map
    def test_the_seat_map_is_public_but_only_for_published_events(self):
        key, ev = self.make(publish=False)
        self.assertEqual(self.req("GET", f"/api/public/events/{ev['id']}/seats").status, 404)
        self.req("POST", f"/api/events/{ev['id']}/publish", headers={"X-Venue-Key": key})
        r = self.req("GET", f"/api/public/events/{ev['id']}/seats")
        self.assertEqual(r.status, 200)
        j = r.json()
        self.assertEqual(j["counts"], {"available": 48, "held": 0, "sold": 0})
        self.assertEqual(j["hold_seconds"], 600)
        self.assertEqual(j["layout"]["front"], "screen", "a screening room faces a screen, not a stage")
        self.assertEqual(len(j["layout"]["rows"]), 6)
        self.assertEqual(j["layout"]["sections"], 2)
        self.assertEqual(set(j["layout"]["bounds"]), {"min_x", "min_y", "max_x", "max_y"})
        self.assertEqual(len(j["seats"]), 48)
        self.assertEqual(r.headers["cache-control"], "no-store")
        self.assertEqual(self.req("GET", "/api/public/events/no-such-event/seats").status, 404)
        ga = self.event(key, capacity=20)
        self.assertEqual(self.req("GET", f"/api/public/events/{ga['id']}/seats").status, 404)

    def test_the_seat_map_shows_status_and_never_buyer_data(self):
        key, ev = self.make()
        buyer = "secret.buyer@example.ro"
        held = self.buy(ev, ["A3", "F1"], buyer).json()
        paid = self.pay(self.buy(ev, ["B2"], "other.buyer@example.ro").json()["order_id"])
        r = self.req("GET", f"/api/public/events/{ev['id']}/seats")
        by = {s["id"]: s["status"] for s in r.json()["seats"]}
        self.assertEqual((by["A3"], by["F1"], by["B2"], by["C1"]), ("held", "held", "sold", "available"))
        self.assertEqual(r.json()["counts"], {"available": 45, "held": 2, "sold": 1})
        text = r.text.lower()
        for secret in (buyer, "other.buyer", "@", held["order_id"], paid["order_id"], paid["tickets"][0]["token"].lower(),
                       "email", "buyer", "order", "ticket", "psp"):
            self.assertNotIn(secret.lower(), text, secret)
        for s in r.json()["seats"]:
            self.assertEqual(set(s), {"id", "row", "number", "section", "type", "x", "y", "rot", "price_bani", "status"})

    def test_private_events_need_their_invite_for_the_map_and_the_quote(self):
        key, ev = self.make(vis="private")
        token = ev["invite_token"]
        self.assertTrue(token)
        for path in (f"/api/public/events/{ev['id']}/seats", f"/api/public/events/{ev['id']}/quote?seats=A1"):
            self.assertEqual(self.req("GET", path).status, 404, path)
            self.assertEqual(self.req("GET", path + ("&" if "?" in path else "?") + "invite=wrong").status, 404, path)
            sep = "&" if "?" in path else "?"
            self.assertEqual(self.req("GET", f"{path}{sep}invite={token}").status, 200, path)
            self.assertEqual(self.req("GET", path, headers={"X-Invite-Token": token}).status, 200, path)
        c = self.buy(ev, ["A1"])
        self.assertEqual(c.status, 404, "checkout without the invite looks like a missing event")
        self.assertEqual(self.buy(ev, ["A1"], invite_token=token).status, 200)

    def test_quote_endpoint(self):
        key, ev = self.make()
        r = self.req("GET", f"/api/public/events/{ev['id']}/quote?seats=F1,A3")
        self.assertEqual(r.status, 200, r.text)
        j = r.json()
        self.assertEqual((j["qty"], j["subtotal_bani"], j["buyer_fee_bani"], j["total_bani"]), (2, 7500, 270, 7770))
        self.assertEqual([s["id"] for s in j["seats"]], ["A3", "F1"])
        for bad in ("", "?seats=", "?seats=A1,A1", "?seats=Z99", "?seats=" + ",".join(f"A{i}" for i in range(1, 12)), "?seats=a;b"):
            self.assertEqual(self.req("GET", f"/api/public/events/{ev['id']}/quote{bad}").status, 400, bad)
        m = self.req("GET", f"/api/public/events/{ev['id']}/quote?lang=en").json()["message"]
        self.assertEqual(m, i18n.tr("en", "seat.v_seats"))

    def test_event_json_describes_the_seating(self):
        key, ev = self.make()
        j = self.req("GET", f"/api/public/events/{ev['id']}").json()
        self.assertNotIn("quotes", j, "a per-quantity quote would be wrong for seats of different prices")
        self.assertEqual(j["seating"]["seat_count"], 48)
        self.assertEqual(j["seating"]["prices"], {"standard": 3000, "vip": 4500, "wheelchair": 3000})
        self.assertEqual(j["seating"]["seats_url"], f"/api/public/events/{ev['id']}/seats")
        ga = self.event(key, capacity=20)
        g = self.req("GET", f"/api/public/events/{ga['id']}").json()
        self.assertIn("quotes", g)
        self.assertNotIn("seating", g)

    # ------------------------------------------------------------------ checkout
    def test_checkout_with_seats_end_to_end(self):
        key, ev = self.make()
        r = self.buy(ev, ["F1", "A3"])
        self.assertEqual(r.status, 200, r.text)
        j = r.json()
        self.assertEqual((j["status"], j["qty"], j["subtotal_bani"], j["buyer_fee_bani"], j["total_bani"]),
                         ("pending", 2, 7500, 270, 7770))
        self.assertEqual([(s["id"], s["type"], s["price_bani"]) for s in j["seats"]],
                         [("A3", "standard", 3000), ("F1", "vip", 4500)])
        self.assertIn("test_complete_path", j["payment"])
        self.pay(j["order_id"])
        got = self.req("GET", f"/api/orders/{j['order_id']}").json()
        self.assertEqual([(t["seat"]["id"], t["seat"]["type"]) for t in got["tickets"]], [("A3", "standard"), ("F1", "vip")])
        self.assertEqual([s["id"] for s in got["seats"]], ["A3", "F1"])
        self.assertEqual([t["seat"]["row"] for t in got["tickets"]], ["A", "F"])
        self.assertEqual(self.req("GET", "/api/orders/no-such").status, 404)

    def test_checkout_input_checks_have_their_own_messages(self):
        key, ev = self.make()
        en = lambda k, **kw: i18n.tr("en", k, **kw)  # noqa: E731
        r = self.buy(ev, ["A1", "A2"], qty=1, lang="en")
        self.assertEqual((r.status, r.json()["message"]), (400, en("seat.e_qty")))
        r = self.buy(ev, ["A1"], qty=2, lang="en")
        self.assertEqual((r.status, r.json()["message"]), (400, en("seat.e_qty")))
        r = self.req("POST", "/api/checkout?lang=en", body={"event_id": ev["id"], "email": "b@example.ro", "qty": 1,
                                                            "idempotency_key": "no-seats-key-1", **BUYER})
        self.assertEqual((r.status, r.json()["message"]), (400, en("seat.e_required")))
        r = self.buy(ev, ["Z99"], lang="en")
        self.assertEqual((r.status, r.json()["message"]), (400, en("seat.e_unknown")))
        r = self.buy(ev, ["A1", "a1"], lang="en", idem="dup-seat-key-1")
        self.assertEqual((r.status, r.json()["message"]), (400, en("seat.e_dup")))
        for bad in ("A1", 7, [1], [], {"a": 1}, ["A1"] * 11, [" " * 20]):
            r = self.req("POST", "/api/checkout?lang=en", body={"event_id": ev["id"], "email": "b@example.ro", "qty": 1,
                                                                "seats": bad, "idempotency_key": "bad-seats-key-1", **BUYER})
            self.assertEqual((r.status, r.json()["message"]), (400, en("seat.e_list")), bad)
        r = self.req("POST", "/api/checkout?lang=en", body={"event_id": ev["id"], "email": "nope", "qty": 1, **BUYER,
                                                            "seats": ["A1"], "idempotency_key": "bad-mail-key-1"})
        self.assertEqual((r.status, r.json()["error"], r.json()["field"], r.json()["message"]),
                         (400, "email_invalid", "email", en("buyer.err_email_invalid")))
        r = self.req("POST", "/api/checkout", body={"event_id": ev["id"], "email": "b@example.ro", "qty": 1, **BUYER,
                                                    "seats": ["A1"], "idempotency_key": "x"})
        self.assertEqual(r.status, 400)
        self.assertEqual(self.req("POST", "/api/checkout", raw=b"{", ctype="application/json").status, 400)
        self.assertEqual(self.req("POST", "/api/checkout", raw=b"x", ctype="text/plain").status, 415)
        self.assertEqual(self.req("GET", f"/api/public/events/{ev['id']}/seats").json()["counts"]["held"], 0)
        ga = self.event(key, capacity=20)
        r = self.buy(ga, ["A1"], lang="en", idem="ga-with-seats-1")
        self.assertEqual((r.status, r.json()["message"]), (400, en("seat.e_no_map")))
        self.assertEqual(self.engine.get_event(ga["id"])["sold"], 0)

    def test_taken_seats_answer_409_and_name_them(self):
        key, ev = self.make()
        self.assertEqual(self.buy(ev, ["C3", "C4"], "one@example.ro").status, 200)
        for lang in ("ro", "en"):
            r = self.buy(ev, ["C4", "C5"], "two@example.ro", lang=lang, idem=f"second-{lang}-00001")
            self.assertEqual(r.status, 409)
            j = r.json()
            self.assertEqual((j["error"], j["seats"]), ("seat_taken", ["C4"]))
            self.assertEqual(j["message"], i18n.tr(lang, "seat.e_taken", seats="C4"))
        self.assertEqual(self.req("GET", f"/api/public/events/{ev['id']}/seats").json()["counts"]["held"], 2)

    def test_checkout_replay_and_changed_replay(self):
        key, ev = self.make()
        a = self.buy(ev, ["D1", "D2"], idem="replay-key-0001").json()
        b = self.buy(ev, ["D2", "D1"], idem="replay-key-0001").json()
        self.assertEqual(a["order_id"], b["order_id"])
        self.assertEqual(self.buy(ev, ["D1", "D3"], idem="replay-key-0001").status, 400)
        self.assertEqual(self.engine.get_event(ev["id"])["sold"], 2)

    def test_free_seats_need_no_payment(self):
        key, ev = self.make(price=0)
        r = self.buy(ev, ["A3", "A4"])
        self.assertEqual(r.status, 200, r.text)
        j = r.json()
        self.assertEqual((j["status"], j["total_bani"], len(j["tickets"])), ("paid", 0, 2))
        self.assertEqual([t["seat"]["id"] for t in j["tickets"]], ["A3", "A4"])
        self.assertTrue(list(Path(self.outbox).glob("order-*.eml")), "the confirmation email was saved")

    def test_no_payment_provider_means_no_hold(self):
        key, ev = self.make()
        self.app.provider = None
        r = self.buy(ev, ["A3"])
        self.assertEqual(r.status, 503)
        self.assertEqual(self.engine.get_event(ev["id"])["sold"], 0)

    def test_general_admission_checkout_is_untouched(self):
        key, ev = self.make()
        ga = self.event(key, capacity=20, price=2000)
        r = self.checkout(ga, 3)
        self.assertEqual(r.status, 200, r.text)
        j = r.json()
        self.assertEqual((j["subtotal_bani"], j["buyer_fee_bani"]), (6000, 240))
        self.assertNotIn("seats", j)
        self.assertNotIn("seats", self.req("GET", f"/api/orders/{j['order_id']}").json())
        self.assertEqual(self.req("POST", "/api/checkout", raw=b"x", ctype="text/plain").status, 415)
        self.assertEqual(self.checkout(ev, 1).status, 400, "a seated event still needs its seats")
        page = self.req("GET", f"/e/{ga['id']}").text
        self.assertNotIn("seatpicker", page)
        self.assertIn('id="qty-minus"', page)
        self.assertNotIn("seatmap", page)
        # the markup of an ordinary event page is the one it always was
        self.assertIn('<span id="sum-qty">1</span> &times; 20,00 RON', page)
        self.assertIn('data-free="0"', page)
        self.assertIn('<input id="qty" name="qty" type="number"', page)
        self.assertIn('src="/static/event.js"', page)
        self.assertIn('src="/static/validate.js"', page)   # the buyer-field rules (kronvenue/validation.py in the browser)
        self.assertEqual(page.count("<script"), 4)
        self.assertEqual(page.count('rel="stylesheet"'), 1)

    # ------------------------------------------------------------------ cancel
    def test_cancel_endpoint_frees_the_seats(self):
        key, ev = self.make()
        o = self.buy(ev, ["E3", "E4"]).json()
        r = self.req("POST", f"/api/orders/{o['order_id']}/cancel")
        self.assertEqual((r.status, r.json()["status"]), (200, "expired"))
        j = self.req("GET", f"/api/public/events/{ev['id']}/seats").json()
        self.assertEqual(j["counts"], {"available": 48, "held": 0, "sold": 0})
        self.assertEqual(self.req("POST", f"/api/orders/{o['order_id']}/cancel").status, 200)
        self.assertEqual(self.buy(ev, ["E3"], "again@example.ro").status, 200)
        paid = self.buy(ev, ["E8"], "paid@example.ro").json()
        self.pay(paid["order_id"])
        r = self.req("POST", f"/api/orders/{paid['order_id']}/cancel?lang=en")
        self.assertEqual((r.status, r.json()["message"]), (409, i18n.tr("en", "seat.e_cancel_paid")))
        self.assertEqual(self.req("POST", "/api/orders/nope/cancel").status, 404)
        self.assertEqual(self.req("GET", f"/api/orders/{o['order_id']}/cancel").status, 405)

    def test_hold_expiry_through_the_web_layer(self):
        key, ev = self.make()
        self.buy(ev, ["A1"], "slow@example.ro")
        self.clock.t += 601
        self.assertEqual(self.req("GET", f"/api/public/events/{ev['id']}/seats").json()["counts"]["available"], 48)
        self.assertEqual(self.buy(ev, ["A1"], "fast@example.ro").status, 200)

    # ------------------------------------------------------------------ pages, email, door
    def test_ticket_page_and_email_show_row_and_seat(self):
        key, ev = self.make()
        o = self.buy(ev, ["F1", "A3"]).json()
        self.pay(o["order_id"])
        ro = self.req("GET", f"/t/{o['order_id']}?lang=ro").text
        self.assertIn("Rândul A, locul 3", ro)
        self.assertIn("Rândul F, locul 1 (VIP)", ro)
        self.assertIn("seatmap.css", ro)
        en = self.req("GET", f"/t/{o['order_id']}?lang=en").text
        self.assertIn("Row A, seat 3", en)
        self.assertIn("Row F, seat 1 (VIP)", en)
        eml = next(Path(self.outbox).glob(f"order-{o['order_id']}.eml"))
        msg = email.message_from_bytes(eml.read_bytes(), policy=email.policy.default)
        plain = msg.get_body(preferencelist=("plain",)).get_content()
        html = msg.get_body(preferencelist=("html",)).get_content()
        label = i18n.tr("ro", "seat.email_seats")
        self.assertIn(f"{label}: Rândul A, locul 3; Rândul F, locul 1 (VIP)", plain)
        self.assertIn("Rândul F, locul 1 (VIP)", html)

    def test_general_admission_ticket_page_and_email_do_not_change(self):
        key, ev = self.make()
        ga = self.event(key, capacity=20)
        o = self.checkout(ga, 1).json()
        self.pay(o["order_id"])
        page = self.req("GET", f"/t/{o['order_id']}").text
        self.assertNotIn("seat-line", page)
        self.assertNotIn("seatmap", page)
        eml = next(Path(self.outbox).glob(f"order-{o['order_id']}.eml"))
        msg = email.message_from_bytes(eml.read_bytes(), policy=email.policy.default)
        self.assertNotIn(i18n.tr("ro", "seat.email_seats"), msg.get_body(preferencelist=("plain",)).get_content())

    def test_seated_event_page_has_the_picker(self):
        key, ev = self.make()
        for lang in ("ro", "en"):
            page = self.req("GET", f"/e/{ev['id']}?lang={lang}").text
            self.assertIn('id="seatpicker"', page)
            self.assertIn(f'data-seats-url="/api/public/events/{ev["id"]}/seats"', page)
            self.assertIn('id="seatmap"', page)
            self.assertIn('src="/static/seatmap.js"', page)
            self.assertLess(page.index("seatmap.js"), page.index("event.js"), "the picker loads first")
            self.assertIn('href="/static/seatmap.css"', page)
            self.assertNotIn('id="qty-minus"', page)
            self.assertIn(i18n.tr(lang, "seat.pick_h"), page)
            self.assertIn(i18n.tr(lang, "seat.noscript"), page)
            self.assertNotIn("style=", page.split("<main")[1], "the CSP forbids inline styles")
        ro = self.req("GET", f"/e/{ev['id']}?lang=ro").text
        self.assertIn(i18n.tr("ro", "seat.price_from", price="30,00 RON"), ro)
        self.assertEqual(self.req("GET", "/e/does-not-exist").status, 404)
        key2 = self.venue()
        draft = self.event(key2, publish=False)
        self.req("POST", f"/api/events/{draft['id']}/layout", headers={"X-Venue-Key": key2}, body={"kind": "straight"})
        self.assertEqual(self.req("GET", f"/e/{draft['id']}").status, 404, "a draft is not public")

    def test_private_seated_event_page_needs_the_invite(self):
        key, ev = self.make(vis="private")
        self.assertEqual(self.req("GET", f"/e/{ev['id']}").status, 404)
        page = self.req("GET", f"/e/{ev['id']}?invite={ev['invite_token']}")
        self.assertEqual(page.status, 200)
        self.assertIn("noindex", page.text)

    def test_static_files_are_served(self):
        js = self.req("GET", "/static/seatmap.js")
        css = self.req("GET", "/static/seatmap.css")
        self.assertEqual((js.status, css.status), (200, 200))
        self.assertTrue(js.headers["content-type"].startswith("text/javascript"))
        self.assertTrue(css.headers["content-type"].startswith("text/css"))

    def test_scanner_shows_the_seat(self):
        key, ev = self.make()
        o = self.buy(ev, ["B7"]).json()
        done = self.pay(o["order_id"])
        code = self.req("POST", f"/api/events/{ev['id']}/door-code", headers={"X-Venue-Key": key}).json()["door_code"]
        sess = self.req("POST", "/api/scanner/login", body={"event_id": ev["id"], "door_code": code}).json()["session"]
        auth = {"Authorization": "Bearer " + sess}
        r = self.req("POST", "/api/scanner/scan", headers=auth, body={
            "token": done["tickets"][0]["token"], "device_id": "dev-1", "scanned_at": "2030-03-10T12:00:00Z"})
        self.assertEqual((r.json()["result"], r.json()["seat"]), ("accepted", "B7"))
        m = self.req("GET", "/api/scanner/manifest", headers=auth).json()
        self.assertEqual(m["seats"], {done["tickets"][0]["id"]: "B7"})

    def test_many_buyers_race_for_one_seat_over_http(self):
        key, ev = self.make()
        out = [None] * 12
        gate = threading.Barrier(12)

        def go(i):
            gate.wait(timeout=30)
            out[i] = self.buy(ev, ["C3"], f"racer{i}@example.ro", idem=f"race-key-{i:04d}", ).status
        threads = [threading.Thread(target=go, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        self.assertEqual(sorted(out), [200] + [409] * 11)
        self.assertEqual(self.engine.get_event(ev["id"])["sold"], 1)


class Texts(unittest.TestCase):
    def seat_keys(self, table):
        return {k for k in table if k.startswith("seat.")}

    def test_romanian_and_english_have_the_same_keys(self):
        self.assertEqual(i18n.missing_keys(), {"ro_only": [], "en_only": []})
        self.assertEqual(self.seat_keys(i18n.RO), self.seat_keys(i18n.EN))
        self.assertGreater(len(self.seat_keys(i18n.RO)), 50)

    def test_same_placeholders_in_both_languages(self):
        for k in self.seat_keys(i18n.RO):
            self.assertEqual(set(re.findall(r"\{(\w+)\}", i18n.RO[k])), set(re.findall(r"\{(\w+)\}", i18n.EN[k])), k)
            self.assertTrue(i18n.RO[k].strip() and i18n.EN[k].strip(), k)

    def test_every_key_the_browser_scripts_use_exists(self):
        used = set()
        for name in ("seatmap.js", "event.js"):
            used |= set(re.findall(r"'(seat\.[a-z_]+)'", (STATIC / name).read_text(encoding="utf-8")))
        used = {k for k in used if not k.endswith("_")}      # 'seat.type_' + type is a family, checked below
        self.assertIn("seat.js_added", used)
        for k in used:
            self.assertIn(k, i18n.RO, k)
            self.assertIn(k, i18n.EN, k)
        # keys the picker builds from a state or a seat type
        for k in [f"seat.st_{s}" for s in ("available", "held", "sold", "selected")] + \
                 [f"seat.type_{s}" for s in ("standard", "vip", "wheelchair")]:
            self.assertIn(k, i18n.RO, k)

    def test_every_key_used_by_the_python_side_exists(self):
        src = Path(es.__file__).read_text(encoding="utf-8") + Path(pages.__file__).read_text(encoding="utf-8")
        for k in {k for k in re.findall(r"['\"](seat\.[a-z_]+)['\"]", src) if not k.endswith("_")}:
            self.assertIn(k, i18n.RO, k)
        for _, _, _, key in es._ENGINE_MESSAGES:
            self.assertIn(key, i18n.RO)
        for field in es.PARAM_RANGES:
            self.assertIn(f"seat.f_{field}", i18n.RO)
        for field in es.PRICE_KEYS:
            self.assertIn(f"seat.f_{field}", i18n.RO)

    def test_the_script_table_the_browser_loads_has_them(self):
        js = i18n.script_js()
        self.assertIn("seat.js_added", js)
        self.assertIn("Locul {seat} ales.", js)

    def test_browser_script_rules(self):
        js = (STATIC / "seatmap.js").read_text(encoding="utf-8")
        self.assertNotIn("innerHTML", js, "seat text goes in as text only")
        self.assertNotIn("setAttribute('style'", js, "the CSP forbids inline styles")
        self.assertNotIn("eval(", js)
        self.assertIn("role", js)
        self.assertIn("aria-checked", js)
        self.assertIn("ArrowLeft", js)
        css = (STATIC / "seatmap.css").read_text(encoding="utf-8")
        self.assertIn("prefers-color-scheme: dark", css)


if __name__ == "__main__":
    unittest.main()
