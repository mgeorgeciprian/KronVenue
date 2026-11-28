"""Bundle TYPES: food & drinks pre-orders (orders without tickets), family packs of variable size, the price helper and the
configurator API rules (what each type may contain).

Money is worked by hand in the comments. Buyer fee: 2% + 1.20 RON of the whole amount. Commission: 3% of each ticket's part
(minimum 0.40 RON, rounded half up) in the first monthly band; consumption and merch carry none. These are the legacy
bands, pinned with tests/pricing_support.py: the tests check the ticket part, not today's rate."""
import os
import sys
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from bundle_support import BundleApiBase, BundleEngineCase, addon_line, bundle_line  # noqa: E402
from pricing_support import legacy_prices  # noqa: E402
from qa_support import BUYER as API_BUYER  # noqa: E402

from kronvenue import i18n, pricing  # noqa: E402
from kronvenue.bundles_core import BundleError  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


@legacy_prices()
class FoodOnlyOrders(BundleEngineCase):
    """An order with no ticket: popcorn and drinks ordered ahead, picked up at the bar."""

    def setUp(self):
        super().setUp()
        self.ev = self.std_event(price=5000, capacity=100)
        self.popcorn = self.cat.item(self.vid, "Popcorn", "Popcorn", "concession", 1500, sizes=(("", None),), option=("", ""))
        self.drink = self.cat.item(self.vid, "Băutură", "Drink", "concession", 1200, sizes=(("", 10),), option=("", ""))
        self.food = self.cat.bundle(self.vid, "Popcorn + băutură", "Popcorn + drink", kind="food", price=2500,
                                    items=[(self.popcorn, 1, ""), (self.drink, 1, "")])
        self.d = self.drink["variants"][""]

    def stock(self):
        return self.cat.stock(self.d)

    def test_the_numbers_of_a_food_only_order(self):
        """2 packs at 25.00 RON = 5000. Fee: 2% of 5000 = 100 + 120 = 220, total 5220. No ticket: qty 0, no commission,
        the event's sold counter does not move."""
        o = self.buy(self.ev, [bundle_line(self.food, 2)], pay=True)
        self.assertEqual((o["qty"], o["subtotal_bani"], o["buyer_fee_bani"], o["total_bani"]), (0, 5000, 220, 5220))
        self.assertEqual((o["status"], o["commission_bani"], o["tickets"]), ("paid", 0, []))
        self.assertEqual(self.eng.get_event(self.ev["id"])["sold"], 0)
        self.assertEqual(o["buyer_fee_bani"], pricing.quote_subtotal(5000).buyer_fee)
        v = self.cat.vouchers(o["id"])
        self.assertEqual(sorted((x["kind"], x["station_kind"], x["label_en"]) for x in v),
                         [("merch", "bar", "Drink")] * 2 + [("merch", "bar", "Popcorn")] * 2)
        self.assertEqual(self.stock(), 8, "two drinks taken from ten")
        board = self.eng.venue_dashboard(self.vid)
        row = next(r for r in board["events"] if r["event"]["id"] == self.ev["id"])
        self.assertEqual((row["sold"], row["commission_bani"], row["remaining"], board["month_tickets"]), (0, 0, 100, 0))

    def test_confirm_paid_of_a_food_order_returns_no_tickets_and_repeats_safely(self):
        o = self.buy(self.ev, [bundle_line(self.food)])
        self.assertEqual(o["status"], "pending")
        self.assertEqual(self.eng.confirm_paid("p1", o["id"], "r1"), [])
        self.assertEqual(self.eng.confirm_paid("p1", o["id"], "r1"), [], "a repeated webhook changes nothing")
        self.assertEqual(len(self.cat.vouchers(o["id"])), 2, "vouchers are issued once")

    def test_it_does_not_touch_the_capacity_even_when_the_event_is_sold_out(self):
        small = self.event(self.vid, capacity=2, price=5000)
        self.buy(small, [], qty=2, pay=True)
        self.assertEqual(self.code_of(lambda: self.buy(small, [], qty=1)), "sold_out", "the tickets are gone")
        o = self.buy(small, [bundle_line(self.food)], pay=True)
        self.assertEqual((o["status"], o["qty"]), ("paid", 0))
        self.assertEqual(self.eng.get_event(small["id"])["sold"], 2, "still 2 of 2")

    def test_it_needs_an_event_that_is_on_sale(self):
        draft = self.event(self.vid, publish=False)
        self.assertEqual(self.code_of(lambda: self.buy(draft, [bundle_line(self.food)])), "not_active", "a draft is not on sale")
        self.assertEqual(self.stock(), 10, "a refused order keeps nothing")
        self.clock.t = datetime(2030, 6, 1, 21, 0, tzinfo=timezone.utc).timestamp()      # the event (20:00 UTC) has started
        self.assertEqual(self.code_of(lambda: self.buy(self.ev, [bundle_line(self.food)])), "expired")
        self.assertEqual(self.stock(), 10)

    def test_the_ticket_price_of_the_event_does_not_matter(self):
        """A free event with a paid food pre-order is fine (a free concert, paid snacks); the fee is on the food."""
        free = self.event(self.vid, price=0)
        o = self.buy(free, [bundle_line(self.food)], pay=True)
        self.assertEqual((o["status"], o["subtotal_bani"], o["commission_bani"]), ("paid", 2500, 0))
        trial = self.event(self.vid, price=3000)
        o2 = self.buy(trial, [bundle_line(self.food)], pay=True)
        self.assertEqual(o2["commission_bani"], 0)

    def test_what_is_not_a_food_order_still_needs_a_ticket(self):
        shirt = self.cat.item(self.vid, price=4000, addon=1)
        merch_pack = self.cat.bundle(self.vid, ticket_qty=0, price=7000, items=[(shirt, 1, "M")])          # a custom pack, no ticket
        free_food = self.cat.bundle(self.vid, kind="food", price=0, items=[(self.popcorn, 1, "")])
        for name, lines in (("a merch add-on alone", [addon_line(shirt, "M")]), ("a custom pack without tickets", [bundle_line(merch_pack)]),
                            ("a food pack that costs nothing", [bundle_line(free_food)]),
                            ("food plus a merch add-on", [bundle_line(self.food), addon_line(shirt, "M")]),
                            ("no lines", [])):
            with self.subTest(name):
                e = self.error_of(lambda: self.buy(self.ev, lines))
                self.assertEqual((e.code, getattr(e, "key", None)), ("bad_input", "bundle.err_tickets"))
        self.assertEqual(self.eng.get_event(self.ev["id"])["sold"], 0)

    def test_food_with_tickets_commission_only_on_the_tickets(self):
        """1 plain ticket (5000) + 1 food pack (2500): subtotal 7500, fee 150 + 120 = 270. Commission: 3% of 5000 = 150."""
        o = self.buy(self.ev, [bundle_line(self.food)], qty=1, pay=True)
        self.assertEqual((o["qty"], o["subtotal_bani"], o["buyer_fee_bani"], o["total_bani"]), (1, 7500, 270, 7770))
        self.assertEqual(o["commission_bani"], 150)
        self.assertEqual(self.eng.get_event(self.ev["id"])["sold"], 1)

    def test_food_orders_do_not_count_toward_the_monthly_bands(self):
        for _ in range(4):
            self.buy(self.ev, [bundle_line(self.food)], pay=True)
        t = self.buy(self.ev, [], qty=1, pay=True)
        self.assertEqual(t["commission_bani"], pricing.commission(0, 1, 5000), "that is still ticket number 1 of the month")

    def test_the_hold_running_out_or_a_cancel_gives_the_drinks_back(self):
        o = self.buy(self.ev, [bundle_line(self.food, 3)])
        self.assertEqual(self.stock(), 7)
        self.clock.t += 601
        self.assertEqual(self.eng.expire_holds(), 1)
        self.assertEqual((self.stock(), self.eng.get_event(self.ev["id"])["sold"]), (10, 0), "and the event counter is not negative")
        self.assertEqual(self.eng.get_order(o["id"])["status"], "expired")
        p = self.buy(self.ev, [bundle_line(self.food)])
        self.assertEqual(self.eng.cancel_order(p["id"])["status"], "expired")
        self.assertEqual(self.stock(), 10)
        self.eng.cancel_order(p["id"])
        self.assertEqual(self.stock(), 10, "once")

    def test_a_refund_puts_back_only_what_nobody_picked_up(self):
        o = self.buy(self.ev, [bundle_line(self.food, 2)], pay=True)
        self.assertEqual(self.stock(), 8)
        drinks = [v for v in self.cat.vouchers(o["id"]) if v["label_en"] == "Drink"]
        c = self.cat.conn()
        c.execute("UPDATE vouchers SET status = 'redeemed', redeemed_at = 'x' WHERE id = ?", (drinks[0]["id"],))
        c.close()
        self.eng.void_order(self.vid, o["id"])
        self.assertEqual(self.stock(), 9, "one drink was handed over, one goes back")
        self.assertEqual(sorted(v["status"] for v in self.cat.vouchers(o["id"])), ["redeemed"] + ["void"] * 3)
        self.assertEqual(self.eng.get_order(o["id"])["status"], "refunded")
        self.assertEqual(self.eng.get_event(self.ev["id"])["sold"], 0)
        self.eng.void_order(self.vid, o["id"])
        self.assertEqual(self.stock(), 9, "repeating changes nothing")

    def test_a_late_payment_takes_the_drink_again_or_asks_for_a_refund(self):
        c = self.cat.conn()
        c.execute("UPDATE merch_variants SET stock = 1 WHERE id = ?", (self.d,))
        c.close()
        a = self.buy(self.ev, [bundle_line(self.food)])
        self.clock.t += 601
        self.eng.expire_holds()
        self.assertEqual(self.stock(), 1)
        self.eng.confirm_paid("late-a", a["id"], "ref-a")                          # still there: a gets it
        self.assertEqual((self.eng.get_order(a["id"])["status"], self.stock()), ("paid", 0))
        c = self.cat.conn()
        c.execute("UPDATE merch_variants SET stock = 1 WHERE id = ?", (self.d,))
        c.close()
        b = self.buy(self.ev, [bundle_line(self.food)])
        self.clock.t += 601
        self.eng.expire_holds()
        self.buy(self.ev, [bundle_line(self.food)], pay=True)                      # somebody else takes the last drink
        self.assertEqual(self.eng.confirm_paid("late-b", b["id"], "ref-b"), [])
        self.assertEqual((self.eng.get_order(b["id"])["status"], self.stock()), ("refund_due", 0))
        self.assertEqual(self.eng.get_event(self.ev["id"])["sold"], 0)

    def test_two_buyers_for_the_last_drink_one_wins(self):
        c = self.cat.conn()
        c.execute("UPDATE merch_variants SET stock = 1 WHERE id = ?", (self.d,))
        c.close()
        results, barrier = [], threading.Barrier(12)

        def worker(i):
            barrier.wait()
            try:
                o = self.eng.reserve(self.ev["id"], f"f{i}@example.ro", 0, f"food-race-{i:04d}", lines=[bundle_line(self.food)])
                results.append(o["id"])
            except BundleError as e:
                results.append(e.key)
            finally:
                self.eng.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(1 for r in results if not r.startswith("bundle.")), 1, results)
        self.assertEqual(self.stock(), 0)

    def test_a_food_buyer_is_not_an_attendee(self):
        self.buy(self.ev, [bundle_line(self.food)], pay=True, email="snack@example.ro")
        self.buy(self.ev, [], qty=1, pay=True, email="guest@example.ro")
        got = self.eng.list_attendees(self.vid, self.ev["id"])["attendees"]
        self.assertEqual([a["email"] for a in got], ["guest@example.ro"])

    def test_the_replay_of_a_food_order(self):
        a = self.buy(self.ev, [bundle_line(self.food)], key="food-replay-0001", email="same@example.ro")
        b = self.buy(self.ev, [bundle_line(self.food)], key="food-replay-0001", email="same@example.ro")
        self.assertEqual((a["id"], self.stock()), (b["id"], 9))
        e = self.error_of(lambda: self.buy(self.ev, [bundle_line(self.food, 2)], key="food-replay-0001", email="same@example.ro"))
        self.assertEqual(e.code, "bad_input")

    def test_a_plain_order_still_needs_one_to_ten_tickets(self):
        self.assertEqual(self.code_of(lambda: self.eng.reserve(self.ev["id"], "a@example.ro", 0, "plain-zero-0001")), "bad_input")
        self.assertEqual(self.code_of(lambda: self.eng.reserve(self.ev["id"], "a@example.ro", 11, "plain-eleven-1")), "bad_input")

    def test_a_seated_event_is_still_refused(self):
        from kronvenue import ext_seating
        draft = self.eng.create_event(self.vid, "Teatru", "2030-06-01T20:00:00+00:00", 20, 3000)
        self.eng.set_seat_layout(draft["id"], ext_seating.generate_layout("straight", {"rows": 2, "seats_first_row": 10, "aisles": 0}))
        seated = self.eng.publish_event(draft["id"])
        e = self.error_of(lambda: self.buy(seated, [bundle_line(self.food)]))
        self.assertEqual(getattr(e, "key", None), "bundle.err_seated")


@legacy_prices()
class FamilySizes(BundleEngineCase):
    """A family or group pack of VARIABLE size: the venue offers some sizes, each with its own price."""

    SIZES = [(2, 8000), (3, 10500), (4, 13000), (5, 15500)]

    def setUp(self):
        super().setUp()
        self.ev = self.std_event(price=5000, capacity=100)
        self.popcorn = self.cat.item(self.vid, "Popcorn", "Popcorn", "concession", 1500, sizes=(("", 20),), option=("", ""))
        self.poster = self.cat.item(self.vid, "Afiș", "Poster", "stationery", 500, sizes=(("", 100),), option=("", ""))
        self.pack = self.cat.bundle(self.vid, "Familie", "Family", kind="family", sizes=self.SIZES,
                                    items=[(self.popcorn, 1, "", 1), (self.poster, 1, "", 0)],
                                    perks=[("Băutură", "Drink", 1, "bar", 1)])
        self.p, self.q = self.popcorn["variants"][""], self.poster["variants"][""]

    def test_four_people_with_an_item_each_and_the_ticket_part_by_hand(self):
        """Size 4 costs 130.00 RON. Fee: 2% of 13000 = 260 + 120 = 380, total 13380. Items at list price: 4 popcorn
        (6000) + 1 poster (500) = 6500, so the ticket part is 13000 - 6500 = 6500 over 4 tickets = 1625 each; 3% of 1625
        is 48.75, rounded half up 49 (above the 40 minimum): commission 4 x 49 = 196."""
        o = self.buy(self.ev, [bundle_line(self.pack, size=4)], pay=True)
        self.assertEqual((o["qty"], o["subtotal_bani"], o["buyer_fee_bani"], o["total_bani"]), (4, 13000, 380, 13380))
        self.assertEqual(o["commission_bani"], 196)
        self.assertEqual(o["commission_bani"], pricing.commission_for_prices(0, [1625] * 4))
        self.assertEqual(len(o["tickets"]), 4)
        self.assertEqual(self.eng.get_event(self.ev["id"])["sold"], 4)
        line = o["lines"][0]
        self.assertEqual((line["size"], line["ticket_qty"], line["ticket_value_bani"], line["unit_price_bani"]), (4, 4, 6500, 13000))
        v = self.cat.vouchers(o["id"])
        self.assertEqual(sorted((x["kind"], x["label_en"]) for x in v),
                         [("merch", "Popcorn")] * 4 + [("merch", "Poster")] + [("perk", "Drink")] * 4,
                         "one popcorn and one drink per person, one poster per pack")
        self.assertEqual((self.cat.stock(self.p), self.cat.stock(self.q)), (16, 99))

    def test_a_declared_ticket_part_per_size(self):
        pack = self.cat.bundle(self.vid, kind="family", sizes=[(4, 13000, 9000)], items=[(self.popcorn, 1, "", 1)])
        o = self.buy(self.ev, [bundle_line(pack, size=4)], pay=True)
        self.assertEqual(o["lines"][0]["ticket_value_bani"], 9000)
        self.assertEqual(o["commission_bani"], 4 * 68, "9000 / 4 = 2250 each; 3% = 67.5, rounded half up 68")
        over = self.cat.bundle(self.vid, kind="family", sizes=[(4, 13000, 20000)])
        o2 = self.buy(self.ev, [bundle_line(over, size=4)], pay=True)
        self.assertEqual(o2["lines"][0]["ticket_value_bani"], 13000, "never above the price")
        self.assertEqual(o2["commission_bani"], 4 * 98, "3250 each: 97.5, rounded half up 98")

    def test_without_items_the_whole_price_is_ticket(self):
        plain = self.cat.bundle(self.vid, kind="family", sizes=self.SIZES)
        o = self.buy(self.ev, [bundle_line(plain, size=3)], pay=True)
        self.assertEqual((o["qty"], o["subtotal_bani"], o["commission_bani"]), (3, 10500, 3 * 105), "3500 each, 3% = 105")

    def test_every_size_is_priced_from_its_own_row(self):
        for size, price in self.SIZES:
            with self.subTest(size=size):
                o = self.buy(self.ev, [bundle_line(self.pack, size=size)])
                self.assertEqual((o["qty"], o["subtotal_bani"]), (size, price))
                self.eng.cancel_order(o["id"])

    def test_several_sizes_in_one_order(self):
        o = self.buy(self.ev, [bundle_line(self.pack, size=2), bundle_line(self.pack, size=3)], pay=True)
        self.assertEqual((o["qty"], o["subtotal_bani"]), (5, 18500))
        self.assertEqual([ln["size"] for ln in o["lines"]], [2, 3])
        self.assertEqual(sum(1 for v in self.cat.vouchers(o["id"]) if v["label_en"] == "Popcorn"), 5)

    def test_what_a_buyer_may_not_do(self):
        plain = self.cat.bundle(self.vid, ticket_qty=1, price=1000)
        cases = [("a size nobody offers", [bundle_line(self.pack, size=6)], "bundle.err_size_not_offered"),
                 ("no size at all", [bundle_line(self.pack)], "bundle.err_size"),
                 ("a size on a bundle that has none", [bundle_line(plain, size=2)], "bundle.err_size_unexpected"),
                 ("size 0", [bundle_line(self.pack, size=0)], "bundle.err_line"),
                 ("size 11", [bundle_line(self.pack, size=11)], "bundle.err_line"),
                 ("a size that is not a number", [{**bundle_line(self.pack), "size": "4"}], "bundle.err_line"),
                 ("more than 10 tickets with three packs of 5", [bundle_line(self.pack, 3, size=5)], "bundle.err_tickets"),
                 ("10 with a plain one more", [bundle_line(self.pack, 2, size=5)], "bundle.err_tickets")]
        for name, lines, key in cases:
            with self.subTest(name):
                e = self.error_of(lambda: self.buy(self.ev, lines, qty=1 if "plain" in name else 0))
                self.assertEqual((e.code, getattr(e, "key", None)), ("bad_input", key))
        ok = self.buy(self.ev, [bundle_line(self.pack, 2, size=5)])
        self.assertEqual(ok["qty"], 10)

    def test_max_per_order_counts_packs_not_people(self):
        capped = self.cat.bundle(self.vid, kind="family", sizes=self.SIZES, max_per_order=2)
        self.assertEqual(self.buy(self.ev, [bundle_line(capped, 1, size=2), bundle_line(capped, 1, size=3)])["qty"], 5)
        e = self.error_of(lambda: self.buy(self.ev, [bundle_line(capped, 3, size=2)]))
        self.assertEqual(e.key, "bundle.err_max_per_order")

    def test_a_failed_order_keeps_nothing(self):
        tight = self.event(self.vid, capacity=3, price=5000)
        self.assertEqual(self.code_of(lambda: self.buy(tight, [bundle_line(self.pack, size=4)])), "sold_out", "4 people, 3 places")
        self.assertEqual((self.cat.stock(self.p), self.cat.stock(self.q)), (20, 100), "the stock taken for it rolled back")
        self.assertEqual(self.eng.get_event(tight["id"])["sold"], 0)

    def test_the_replay_repeats_the_size(self):
        a = self.buy(self.ev, [bundle_line(self.pack, size=3)], key="fam-replay-0001", email="same@example.ro")
        b = self.buy(self.ev, [bundle_line(self.pack, size=3)], key="fam-replay-0001", email="same@example.ro")
        self.assertEqual(a["id"], b["id"])
        e = self.error_of(lambda: self.buy(self.ev, [bundle_line(self.pack, size=4)], key="fam-replay-0001", email="same@example.ro"))
        self.assertEqual(e.code, "bad_input")
        self.assertEqual(self.cat.stock(self.p), 17, "three popcorn, once")

    def test_hold_expiry_cancel_and_refund_restore_the_per_person_stock(self):
        o = self.buy(self.ev, [bundle_line(self.pack, size=5)])
        self.assertEqual((self.cat.stock(self.p), self.cat.stock(self.q)), (15, 99))
        self.clock.t += 601
        self.eng.expire_holds()
        self.assertEqual((self.cat.stock(self.p), self.cat.stock(self.q)), (20, 100))
        paid = self.buy(self.ev, [bundle_line(self.pack, size=2)], pay=True)
        self.assertEqual(self.cat.stock(self.p), 18)
        self.eng.void_order(self.vid, paid["id"])
        self.assertEqual((self.cat.stock(self.p), self.cat.stock(self.q)), (20, 100))
        self.assertEqual(self.eng.get_order(o["id"])["status"], "expired")

    def test_a_seated_event_refuses_a_family_pack(self):
        from kronvenue import ext_seating
        draft = self.eng.create_event(self.vid, "Teatru", "2030-06-01T20:00:00+00:00", 20, 3000)
        self.eng.set_seat_layout(draft["id"], ext_seating.generate_layout("straight", {"rows": 2, "seats_first_row": 10, "aisles": 0}))
        seated = self.eng.publish_event(draft["id"])
        e = self.error_of(lambda: self.buy(seated, [bundle_line(self.pack, size=4)]))
        self.assertEqual((e.code, e.key), ("bad_input", "bundle.err_seated"))


class FamilyPriceHelper(unittest.TestCase):
    def test_base_price_plus_price_per_extra_person(self):
        self.assertEqual(pricing.family_prices([2, 3, 4, 5], 2, 8000, 2500),
                         [(2, 8000), (3, 10500), (4, 13000), (5, 15500)])

    def test_sizes_below_the_base_cost_less_and_the_order_and_duplicates_do_not_matter(self):
        self.assertEqual(pricing.family_prices([4, 2, 3, 3], 3, 10000, 2000), [(2, 8000), (3, 10000), (4, 12000)])

    def test_a_flat_price_and_a_free_extra(self):
        self.assertEqual(pricing.family_prices([2, 6], 2, 9000, 0), [(2, 9000), (6, 9000)])
        self.assertEqual(pricing.family_prices([1], 1, 0, 0), [(1, 0)])

    def test_it_equals_the_formula_for_every_size(self):
        for base_size in range(1, 11):
            table = pricing.family_prices(range(1, 11), base_size, 20000, 500)
            for n, price in table:
                self.assertEqual(price, 20000 + (n - base_size) * 500)

    def test_refusals(self):
        for args in (([2], 2, -1, 100), ([0], 2, 100, 100), ([11], 2, 100, 100), ([2], 0, 100, 100), ([2], 11, 100, 100), ([], 2, 100, 100),
                     ([2.5], 2, 100, 100), ([True], 2, 100, 100), (["2"], 2, 100, 100), ([2], 2, 100.5, 100), ([2], 2, 100, "5"),
                     ([2], 2, True, 100)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                pricing.family_prices(*args)
        with self.assertRaises(ValueError):                    # size 3 would cost -1000
            pricing.family_prices([2, 3], 2, 1000, -2000)

    def test_money_is_whole_bani(self):
        for _, price in pricing.family_prices([2, 3, 4], 2, 7999, 1234):
            self.assertIsInstance(price, int)


class TypesApi(BundleApiBase):
    """The configurator's rules, through the settings API."""

    def setUp(self):
        super().setUp()
        self.food_item = self.make_item("Popcorn", category="concession", sizes=(("", None),), option_name_ro="", option_name_en="",
                                        price_bani=1500)
        self.drink = self.make_item("Băutură", category="concession", sizes=(("", 30),), option_name_ro="", option_name_en="",
                                    price_bani=1200)
        self.shirt = self.make_item("Tricou", price_bani=4000)

    def body(self, kind, **kw):
        base = {"kind": kind, "name_ro": "Pachet", "name_en": "Pack"}
        if kind == "family":
            base["sizes"] = [{"size": 2, "price_bani": 8000}, {"size": 3, "price_bani": 10500}]
        else:
            base["price_bani"] = 4000
            if kind != "food":
                base["ticket_qty"] = 1
        if kind in ("food", "ticket_food"):
            base["items"] = [{"item_id": self.food_item["id"], "qty": 1}]
        elif kind == "ticket_merch":
            base["items"] = [{"item_id": self.shirt["id"], "qty": 1, "buyer_chooses": True}]
        return {**base, **kw}

    def create(self, kind, h=None, **kw):
        r = self.post("/api/bundles", self.body(kind, **kw), h)
        self.assertEqual(r.status, 201, r.text)
        return r.json()

    # ------------------------------------------------------------------ what each type may hold
    def test_each_type_is_created_and_read_back(self):
        food = self.create("food")
        self.assertEqual((food["kind"], food["ticket_qty"], food["price_bani"]), ("food", 0, 4000))
        tf = self.create("ticket_food", perks=[{"label_ro": "Băutură", "label_en": "Drink", "qty": 1, "station_kind": "bar"}])
        self.assertEqual((tf["kind"], tf["ticket_qty"], len(tf["perks"])), ("ticket_food", 1, 1))
        tm = self.create("ticket_merch")
        self.assertEqual((tm["kind"], tm["items"][0]["buyer_chooses"]), ("ticket_merch", True))
        fam = self.create("family", note_ro="Maximum 2 adulți", note_en="At most 2 adults",
                          items=[{"item_id": self.food_item["id"], "qty": 1, "per_person": True}])
        self.assertEqual((fam["kind"], fam["ticket_qty"], fam["price_bani"], fam["note_en"]), ("family", 0, 8000, "At most 2 adults"))
        self.assertEqual([(s["size"], s["price_bani"]) for s in fam["sizes"]], [(2, 8000), (3, 10500)])
        self.assertTrue(fam["items"][0]["per_person"])
        # items at list price per size: 2 people = 3000, 3 people = 4500; the ticket part is the rest
        self.assertEqual([(s["items_total_bani"], s["ticket_value_effective_bani"]) for s in fam["sizes"]], [(3000, 5000), (4500, 6000)])
        self.assertEqual(self.req("GET", f"/api/bundles/{fam['id']}", headers=self.h).json()["sizes"], fam["sizes"])

    def test_the_refusals_by_type(self):
        a_perk = [{"label_ro": "x", "station_kind": "bar"}]
        cases = [
            ("food that costs nothing", "food", {"price_bani": 0}, "price_bani"),
            ("food with a merch item", "food", {"items": [{"item_id": self.shirt["id"], "qty": 1, "buyer_chooses": True}]}, "items"),
            ("food with nothing in it", "food", {"items": []}, "items"),
            ("ticket + food with a merch item", "ticket_food", {"items": [{"item_id": self.shirt["id"], "qty": 1, "buyer_chooses": True}]}, "items"),
            ("ticket + food without tickets", "ticket_food", {"ticket_qty": 0}, "ticket_qty"),
            ("ticket + food with nothing in it", "ticket_food", {"items": []}, "items"),
            ("ticket + merch with a food item", "ticket_merch", {"items": [{"item_id": self.food_item["id"], "qty": 1}]}, "items"),
            ("ticket + merch with nothing in it", "ticket_merch", {"items": []}, "items"),
            ("ticket + merch without tickets", "ticket_merch", {"ticket_qty": 0}, "ticket_qty"),
            ("ticket + merch with 11 tickets", "ticket_merch", {"ticket_qty": 11}, "ticket_qty"),
            ("a family pack without sizes", "family", {"sizes": []}, "sizes"),
            ("a family pack with the same size twice", "family", {"sizes": [{"size": 2, "price_bani": 1}, {"size": 2, "price_bani": 2}]}, "sizes"),
            ("a family size of 0", "family", {"sizes": [{"size": 0, "price_bani": 1}]}, "sizes"),
            ("a family size of 11", "family", {"sizes": [{"size": 11, "price_bani": 1}]}, "sizes"),
            ("a family size that is text", "family", {"sizes": [{"size": "3", "price_bani": 1}]}, "sizes"),
            ("a family price below zero", "family", {"sizes": [{"size": 3, "price_bani": -1}]}, "sizes"),
            ("a family price with decimals", "family", {"sizes": [{"size": 3, "price_bani": 10.5}]}, "sizes"),
            ("a family ticket part above its price", "family", {"sizes": [{"size": 3, "price_bani": 100, "ticket_value_bani": 101}]}, "sizes"),
            ("a family size row that is not an object", "family", {"sizes": [3]}, "sizes"),
            ("sizes on a food pack", "food", {"sizes": [{"size": 2, "price_bani": 100}]}, "sizes"),
            ("per person on a food pack", "food", {"items": [{"item_id": self.food_item["id"], "qty": 1, "per_person": True}]}, "items"),
            ("per person on a perk of a ticket pack", "ticket_food", {"perks": [{**a_perk[0], "per_person": True}]}, "perks"),
            ("per person that is text", "family", {"items": [{"item_id": self.food_item["id"], "qty": 1, "per_person": "yes"}]}, "items"),
            ("an unknown type", "party", {}, "kind"),
        ]
        for name, kind, patch, field in cases:
            with self.subTest(name):
                body = self.body(kind if kind != "party" else "food", **patch)
                body["kind"] = kind
                r = self.post("/api/bundles", body)
                self.assertEqual(r.status, 400, r.text)
                self.assertEqual((r.json()["error"], r.json().get("field")), ("bad_input", field), r.text)
                self.assertNotIn("bundle.", r.json()["message"])
        self.assertEqual(self.req("GET", "/api/bundles", headers=self.h).json()["bundles"], [], "a refused bundle is not kept")

    def test_a_pack_made_without_a_type_is_the_old_custom_kind(self):
        r = self.post("/api/bundles", {"name_ro": "x", "ticket_qty": 1, "price_bani": 100})
        self.assertEqual((r.status, r.json()["kind"]), (201, "custom"))

    def test_the_type_cannot_change_and_a_patch_keeps_the_size_table(self):
        fam = self.create("family")
        r = self.req("PATCH", f"/api/bundles/{fam['id']}", headers=self.h, body={"kind": "food"})
        self.assertEqual((r.status, r.json()["field"]), (400, "kind"))
        r = self.req("PATCH", f"/api/bundles/{fam['id']}", headers=self.h, body={"kind": "family", "name_ro": "Nou", "max_per_order": 3})
        self.assertEqual((r.status, r.json()["name_ro"], len(r.json()["sizes"])), (200, "Nou", 2), "the table was not named, so it stays")
        r = self.req("PATCH", f"/api/bundles/{fam['id']}", headers=self.h, body={"sizes": [{"size": 4, "price_bani": 13000}]})
        self.assertEqual([(s["size"], s["price_bani"]) for s in r.json()["sizes"]], [(4, 13000)])
        self.assertEqual(r.json()["price_bani"], 13000, "the stored 'from' price follows the table")
        r = self.req("PATCH", f"/api/bundles/{fam['id']}", headers=self.h, body={"sizes": []})
        self.assertEqual(r.status, 400)
        food = self.create("food")
        r = self.req("PATCH", f"/api/bundles/{food['id']}", headers=self.h, body={"price_bani": 0})
        self.assertEqual((r.status, r.json()["field"]), (400, "price_bani"))
        r = self.req("PATCH", f"/api/bundles/{food['id']}", headers=self.h, body={"ticket_qty": 3})
        self.assertEqual(r.json()["ticket_qty"], 0, "a food pack never has tickets")

    # ------------------------------------------------------------------ the price helper endpoint
    def test_the_family_price_helper(self):
        r = self.post("/api/bundles/family-prices", {"sizes": [2, 3, 4, 5], "base_size": 2, "base_price_bani": 8000, "extra_person_bani": 2500})
        self.assertEqual((r.status, r.json()["prices"]),
                         (200, [{"size": 2, "price_bani": 8000}, {"size": 3, "price_bani": 10500},
                                {"size": 4, "price_bani": 13000}, {"size": 5, "price_bani": 15500}]))
        bad = [({"sizes": [2], "base_size": 2, "base_price_bani": 1000, "extra_person_bani": -2000, "x": 1}, 200),     # one size: fine
               ({"sizes": [2, 3], "base_size": 2, "base_price_bani": 1000, "extra_person_bani": -2000}, 400),
               ({"sizes": [], "base_size": 2, "base_price_bani": 1, "extra_person_bani": 1}, 400),
               ({"sizes": [2], "base_size": 11, "base_price_bani": 1, "extra_person_bani": 1}, 400),
               ({"sizes": [2], "base_size": 2, "base_price_bani": -5, "extra_person_bani": 1}, 400),
               ({"sizes": [2], "base_size": 2, "base_price_bani": 1.5, "extra_person_bani": 1}, 400),
               ({"sizes": "2", "base_size": 2, "base_price_bani": 1, "extra_person_bani": 1}, 400),
               ({"sizes": [2]}, 400)]
        for body, status in bad:
            self.assertEqual(self.post("/api/bundles/family-prices", body).status, status, body)
        r = self.post("/api/bundles/family-prices", bad[1][0])
        self.assertEqual(r.json()["field"], "extra_person_bani")
        self.assertEqual(self.req("POST", "/api/bundles/family-prices", body={"sizes": [2], "base_size": 2, "base_price_bani": 1,
                                                                              "extra_person_bani": 1}).status, 401)

    # ------------------------------------------------------------------ the buyer's data
    def test_public_data_groups_and_what_you_save(self):
        """Event ticket price 50.00 RON. Ticket + popcorn (15) + drink (12) at 40.00 RON: separately 77.00, saving 37.00.
        A food pack at 25.00 against 27.00 of items saves nothing. A family pack of 4 with one popcorn each and a poster:
        separately 4 x 50 + 4 x 15 + 5 = 265.00 against 130.00: saving 135.00."""
        poster = self.make_item("Afiș", category="stationery", sizes=(("", 50),), option_name_ro="", option_name_en="", price_bani=500)
        self.create("ticket_food", price_bani=4000, items=[{"item_id": self.food_item["id"], "qty": 1}, {"item_id": self.drink["id"], "qty": 1}])
        self.create("food", price_bani=2500, items=[{"item_id": self.food_item["id"], "qty": 1}, {"item_id": self.drink["id"], "qty": 1}])
        fam = self.create("family", sizes=[{"size": 2, "price_bani": 8000}, {"size": 4, "price_bani": 13000}],
                          note_en="At most 2 adults", note_ro="Cel mult 2 adulți",
                          items=[{"item_id": self.food_item["id"], "qty": 1, "per_person": True}, {"item_id": poster["id"], "qty": 1}])
        j = self.req("GET", f"/api/public/events/{self.std['id']}/bundles?lang=en").json()
        by = {b["kind"]: b for b in j["bundles"]}
        self.assertEqual(set(by), {"ticket_food", "food", "family"})
        self.assertEqual((by["ticket_food"]["separate_bani"], by["ticket_food"]["save_bani"]), (7700, 3700))
        self.assertEqual((by["food"]["separate_bani"], by["food"]["save_bani"], by["food"]["ticket_qty"]), (2700, 200, 0))
        f = by["family"]
        self.assertEqual((f["note"], f["price_bani"], f["ticket_qty"]), ("At most 2 adults", 8000, 0))
        self.assertEqual([(s["size"], s["price_bani"], s["separate_bani"], s["save_bani"]) for s in f["sizes"]],
                         [(2, 8000, 2 * 5000 + 2 * 1500 + 500, 13500 - 8000), (4, 13000, 4 * 5000 + 4 * 1500 + 500, 26500 - 13000)])
        self.assertEqual([i["per_person"] for i in f["items"]], [True, False])
        self.assertEqual(self.req("GET", f"/api/public/events/{self.std['id']}/bundles?lang=ro").json()["bundles"][0]["note"] in ("", "Cel mult 2 adulți"), True)
        self.assertEqual(fam["note_ro"], "Cel mult 2 adulți")

    def test_a_family_pack_with_no_size_left_is_not_sold(self):
        self.create("family", items=[{"item_id": self.drink["id"], "qty": 1, "per_person": True}])
        for v in self.drink["variants"]:
            self.req("PATCH", f"/api/merch/variants/{v['id']}", headers=self.h, body={"stock": 0})
        j = self.req("GET", f"/api/public/events/{self.std['id']}/bundles").json()
        self.assertTrue(j["bundles"][0]["sold_out"])

    # ------------------------------------------------------------------ a whole food-only purchase over HTTP
    def food_pack(self, **kw):
        return self.create("food", price_bani=2500, items=[{"item_id": self.food_item["id"], "qty": 1}, {"item_id": self.drink["id"], "qty": 1}], **kw)

    def test_a_food_order_over_http_the_page_the_email_and_the_pack_list(self):
        pack = self.food_pack()
        line = [{"kind": "bundle", "bundle_id": pack["id"], "qty": 2, "choices": {}}]
        r = self.buy(self.std, line, qty=0, qs="?lang=en", email="snack@example.ro")
        self.assertEqual(r.status, 200, r.text)
        o = r.json()
        self.assertEqual(self.req("POST", o["payment"]["test_complete_path"] + "?lang=en").status, 200)
        self.assertEqual((o["qty"], o["subtotal_bani"], o["buyer_fee_bani"], o["total_bani"]), (0, 5000, 220, 5220))
        self.assertEqual([(ln["kind"], ln["qty"]) for ln in o["lines"]], [("bundle", 2)])
        paid = self.req("GET", f"/api/orders/{o['order_id']}").json()
        self.assertEqual((paid["status"], paid["tickets"]), ("paid", []))
        v = self.req("GET", f"/api/orders/{o['order_id']}/vouchers?lang=en").json()["vouchers"]
        self.assertEqual(sorted((x["label"], x["station_kind"]) for x in v), [("Băutură", "bar")] * 2 + [("Popcorn", "bar")] * 2)
        page = self.req("GET", f"/t/{o['order_id']}?lang=en").text
        self.assertIn(f"<h1>{i18n.EN['bundle.food_order_h']}</h1>", page)
        self.assertNotIn(i18n.EN["ticket.show"], page, "no 'show the QR at the entrance'")
        self.assertIn(i18n.EN["bundle.where_bar"], page)
        self.assertEqual(page.count('data-token="'), 4, "four voucher QR codes, no ticket")
        self.assertNotIn("ticket-head", page)
        self.assertEqual(self.req("GET", f"/t/{o['order_id']}?lang=ro").status, 200)
        eml = Path(self.outbox) / f"order-{o['order_id']}.eml"
        self.assertTrue(eml.exists(), "the buyer gets an email with the link to the vouchers")
        text = eml.read_text(encoding="utf-8")
        self.assertIn("Your order for Concert", text)
        self.assertNotIn(i18n.EN["email.codes"], text, "no ticket codes in it")
        self.assertNotIn(i18n.EN["email.foot"], text, "and none of the ticket wording")
        self.assertIn(i18n.EN["bundle.email_link"], text)
        self.assertIn(f"/t/{o['order_id']}", text)
        ov = self.req("GET", "/api/bundles/overview", headers=self.h).json()["events"][0]
        self.assertEqual(sorted((p["name_en"], p["qty"]) for p in ov["pack_list"]), [("Băutură", 2), ("Popcorn", 2)])
        self.assertEqual(ov["vouchers"]["merch"]["total"], 4)
        att = self.req("GET", f"/api/events/{self.std['id']}/attendees", headers=self.h).json()["attendees"]
        self.assertEqual(att, [], "a food buyer is not an attendee")
        sold = [r for r in self.req("GET", "/api/venues/me/dashboard", headers=self.h).json()["events"] if r["event"]["id"] == self.std["id"]][0]
        self.assertEqual((sold["sold"], sold["commission_bani"], sold["remaining"]), (0, 0, 50))

    def test_a_food_order_is_redeemed_at_a_bar_and_never_at_a_merch_table(self):
        pack = self.food_pack()
        o = self.pay(self.buy(self.std, [{"kind": "bundle", "bundle_id": pack["id"], "qty": 1, "choices": {}}]))
        v = self.req("GET", f"/api/orders/{o['order_id']}/vouchers").json()["vouchers"]
        bar = self.req("POST", "/api/stations", headers=self.h, body={"name": "Bar", "kind": "bar"}).json()
        merch = self.req("POST", "/api/stations", headers=self.h, body={"name": "Merch", "kind": "merch"}).json()

        def session(st):
            return self.req("POST", "/api/station/login", body={"venue_id": self.vid, "code": st["code"]}).json()["session"]

        def redeem(s, token):
            return self.req("POST", "/api/station/redeem", body={"token": token}, headers={"Authorization": f"Bearer {s}"}).json()["result"]

        sb, sm = session(bar), session(merch)
        self.assertEqual([redeem(sm, x["token"]) for x in v], ["wrong_station"] * 2)
        self.assertEqual([redeem(sb, x["token"]) for x in v], ["accepted"] * 2)

    def test_a_food_order_needs_no_ticket_but_an_ordinary_order_still_does(self):
        r = self.req("POST", "/api/checkout", body={"event_id": self.std["id"], "email": "a@example.ro", "qty": 0, "idempotency_key": "plain-zero-key-01", **API_BUYER})
        self.assertEqual(r.status, 400, "no lines: the old checkout, and 0 tickets is refused as before")
        pack = self.food_pack()
        shirt_line = [{"kind": "addon", "item_id": self.shirt["id"], "variant_id": self.shirt["variants"][0]["id"], "qty": 1}]
        self.assertEqual(self.buy(self.std, shirt_line, qty=0).status, 409, "a merch add-on alone is not an order (not offered as an add-on)")
        self.assertEqual(self.buy(self.std, [{"kind": "bundle", "bundle_id": pack["id"], "qty": 1, "choices": {}}], qty=0).status, 200)

    def test_a_food_pack_on_a_seated_event_is_refused_with_the_clear_message(self):
        draft = self.event(self.key, publish=False, capacity=20)
        self.assertEqual(self.post(f"/api/events/{draft['id']}/layout", {"kind": "straight", "rows": 2, "seats_first_row": 10, "aisles": 0}).status, 200)
        self.req("POST", f"/api/events/{draft['id']}/publish", headers=self.h)
        pack, fam = self.food_pack(), self.create("family")
        for lang, table in (("ro", i18n.RO), ("en", i18n.EN)):
            for lines in ([{"kind": "bundle", "bundle_id": pack["id"], "qty": 1, "choices": {}}],
                          [{"kind": "bundle", "bundle_id": fam["id"], "qty": 1, "choices": {}, "size": 2}]):
                r = self.buy(draft, lines, qs=f"?lang={lang}")
                self.assertEqual((r.status, r.json()["message"]), (400, table["bundle.err_seated"]))

    def test_another_venue_cannot_reach_my_family_pack(self):
        fam = self.create("family")
        r = self.buy(self._standard_event(self.other_key), [{"kind": "bundle", "bundle_id": fam["id"], "qty": 1, "choices": {}, "size": 2}])
        self.assertEqual((r.status, r.json()["error"]), (404, "not_found"))
        self.assertEqual(self.req("GET", f"/api/bundles/{fam['id']}", headers=self.oh).status, 404)
        self.assertEqual(self.req("PATCH", f"/api/bundles/{fam['id']}", headers=self.oh, body={"sizes": [{"size": 2, "price_bani": 1}]}).status, 404)
        theirs = self.make_item("Alt", h=self.oh, category="concession", sizes=(("", None),), option_name_ro="", option_name_en="")
        r = self.post("/api/bundles", self.body("food", items=[{"item_id": self.food_item["id"], "qty": 1}]), self.oh)
        self.assertEqual((r.status, r.json()["field"]), (400, "items"), "not with my catalogue")
        self.assertTrue(theirs)

    def test_the_event_page_offers_a_food_pack_even_with_no_other_bundle(self):
        self.food_pack()
        page = self.req("GET", f"/e/{self.std['id']}").text
        self.assertIn('id="bundles"', page)
        self.assertIn("/static/bundles.js", page)


if __name__ == "__main__":
    unittest.main()
