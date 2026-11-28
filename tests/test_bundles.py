"""Bundles, merch variants and vouchers: engine integration (stock, pricing, commission, expiry, refunds), the HTTP
catalogue and settings endpoints, the buyer page, the ticket page, i18n and escaping.

Money is worked by hand in the comments: the buyer fee is 2% + 1.20 RON of the whole amount (pricing.quote_subtotal),
the platform commission is 3% of each ticket's part (minimum 0.40 RON) in the first band of the month: the Pricing
tests pin those legacy bands (tests/pricing_support.py), because they test the ticket part, not today's rate."""
import os
import re
import sys
import threading
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from bundle_support import BundleApiBase, BundleEngineCase, addon_line, bundle_line  # noqa: E402
from pricing_support import legacy_prices  # noqa: E402
from qa_support import BUYER as API_BUYER  # noqa: E402
from qa_support import STARTS as STARTS_API  # noqa: E402

from kronvenue import bundles_core, db, i18n, pricing, tokens  # noqa: E402
from kronvenue.bundles_core import BundleError  # noqa: E402

BUYER = {"buyer_name": "Ion Popescu", "buyer_phone": "0722 123 456"}
ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "kronvenue" / "web" / "static"


def uuid_hex() -> str:
    return uuid.uuid4().hex


@legacy_prices()
class Pricing(BundleEngineCase):
    def test_a_plain_order_through_lines_equals_the_old_path(self):
        """Same subtotal, fee, total and commission as reserve() without lines (pricing.quote_order / commission)."""
        ev = self.std_event(price=5000)
        old = self.eng.reserve(ev["id"], "old@example.ro", 2, "old-key-0001", **BUYER)
        new = self.buy(ev, [], qty=2)
        for k in ("qty", "subtotal_bani", "buyer_fee_bani", "total_bani"):
            self.assertEqual(old[k], new[k], k)
        q = pricing.quote_order(5000, 2)
        self.assertEqual((new["subtotal_bani"], new["buyer_fee_bani"], new["total_bani"]), (q.subtotal, q.buyer_fee, q.total))
        self.eng.confirm_paid("p-old", old["id"], "r-old")
        # the second order of the month: its tickets are number 3 and 4 in the first band
        self.eng.confirm_paid("p-new", new["id"], "r-new")
        self.assertEqual(self.eng.get_order(new["id"])["commission_bani"], pricing.commission(2, 2, 5000))
        self.assertEqual(self.eng.get_order(old["id"])["commission_bani"], pricing.commission(0, 2, 5000))

    def test_family_two_plus_two_at_120_ron_with_a_ticket_value_of_80(self):
        """4 tickets, 120.00 RON paid. Fee: 2% of 12000 = 240 + 120 = 360, total 12360. Commission on the ticket part
        only: 8000 over 4 tickets = 2000 each; 3% of 2000 = 60 (above the 40 minimum) -> 240. Merch carries none."""
        ev = self.std_event(price=5000)
        fam = self.cat.bundle(self.vid, "Familie 2+2", "Family 2+2", ticket_qty=4, price=12000, ticket_value=8000,
                              perks=[("Băutură gratuită", "Free drink", 1, "bar")])
        o = self.buy(ev, [bundle_line(fam)], pay=True)
        self.assertEqual((o["qty"], o["subtotal_bani"], o["buyer_fee_bani"], o["total_bani"]), (4, 12000, 360, 12360))
        self.assertEqual(o["commission_bani"], 240)
        self.assertEqual(len(o["tickets"]), 4)
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 4)
        self.assertEqual([v["kind"] for v in self.cat.vouchers(o["id"])], ["perk"])

    def test_ticket_plus_tshirt_default_ticket_value_is_price_minus_the_items(self):
        """14000 bundle with a 4000 shirt: ticket part 10000 -> commission 3% = 300 (a plain 10000 ticket pays the same).
        Fee on the WHOLE 14000: 280 + 120 = 400."""
        ev = self.std_event(price=5000)
        shirt = self.cat.item(self.vid, price=4000)
        b = self.cat.bundle(self.vid, ticket_qty=1, price=14000, items=[(shirt, 1, "choose")])
        o = self.buy(ev, [bundle_line(b, 1, {0: shirt["variants"]["M"]})], pay=True)
        self.assertEqual((o["subtotal_bani"], o["buyer_fee_bani"], o["total_bani"]), (14000, 400, 14400))
        self.assertEqual(o["commission_bani"], 300)
        self.assertEqual(o["commission_bani"], pricing.commission(0, 1, 10000))

    def test_ticket_value_is_clamped_between_zero_and_the_price(self):
        ev = self.std_event(price=5000)
        shirt = self.cat.item(self.vid, price=4000)
        cases = [  # (name, bundle price, declared ticket value, commission worked by hand)
            ("above the price: the price counts, 3% of 14000", 14000, 20000, 420),
            ("price below the items (4000): no ticket part, no commission", 3000, None, 0),
            ("a small part: 3% of 500 is 15, the 40 bani minimum applies", 14000, 500, 40),
            ("declared zero: no commission", 14000, 0, 0),
        ]
        for name, price, declared, commission in cases:
            with self.subTest(name):
                b = self.cat.bundle(self.vid, ticket_qty=1, price=price, ticket_value=declared, items=[(shirt, 1, "M")])
                o = self.buy(ev, [bundle_line(b)], pay=True)
                self.assertEqual(o["commission_bani"], commission)

    def test_a_bundle_without_tickets_has_no_ticket_part(self):
        ev = self.std_event(price=5000)
        shirt = self.cat.item(self.vid, price=4000)
        pack = self.cat.bundle(self.vid, "Pachet fan", "Fan pack", ticket_qty=0, price=7000, ticket_value=7000,
                               items=[(shirt, 1, "M")])
        o = self.buy(ev, [bundle_line(pack)], qty=1, pay=True)
        # 1 plain ticket at 5000 (commission 150) + a 7000 pack with NO ticket part even though a value was declared
        self.assertEqual((o["qty"], o["subtotal_bani"]), (1, 12000))
        self.assertEqual(o["commission_bani"], 150)

    def test_commission_counts_every_ticket_toward_the_monthly_bands(self):
        """Ticket number 300 pays the first band, number 301 the second (2.5%, minimum 0.35 RON)."""
        ev = self.std_event(price=5000, capacity=400)
        fam = self.cat.bundle(self.vid, ticket_qty=4, price=12000, ticket_value=8000)
        for _ in range(74):                                               # 74 orders of 4 tickets = 296 tickets
            self.buy(ev, [bundle_line(fam)], pay=True)
        edge = self.buy(ev, [bundle_line(fam)], pay=True)                 # tickets 297, 298, 299, 300: 4 x 60
        over = self.buy(ev, [bundle_line(fam)], pay=True)                 # tickets 301..304: 2.5% of 2000 = 50 each
        self.assertEqual(edge["commission_bani"], 240)
        self.assertEqual(over["commission_bani"], 200)
        self.assertEqual(over["commission_bani"], pricing.commission_for_prices(300, [2000] * 4))

    def test_free_trial_events_pay_no_commission(self):
        ev = self.event(self.vid, price=5000)        # the first event of a venue is a free trial
        self.assertEqual(ev["tier"], "free_trial")
        fam = self.cat.bundle(self.vid, ticket_qty=4, price=12000, ticket_value=8000)
        o = self.buy(ev, [bundle_line(fam)], pay=True)
        self.assertEqual(o["commission_bani"], 0)
        self.assertEqual(o["buyer_fee_bani"], pricing.quote_subtotal(12000).buyer_fee)

    def test_the_buyer_fee_is_computed_on_the_whole_amount(self):
        ev = self.std_event(price=5000)
        shirt = self.cat.item(self.vid, price=4000, addon=1)
        o = self.buy(ev, [addon_line(shirt, "M", 2)], qty=2)           # 2 tickets (10000) + 2 shirts (8000)
        self.assertEqual(o["subtotal_bani"], 18000)
        self.assertEqual(o["buyer_fee_bani"], pricing.quote_subtotal(18000).buyer_fee)
        self.assertEqual(o["buyer_fee_bani"], 360 + 120)
        self.assertEqual(o["total_bani"], o["subtotal_bani"] + o["buyer_fee_bani"])

    def test_addon_without_a_bundle_carries_no_commission(self):
        ev = self.std_event(price=5000)
        shirt = self.cat.item(self.vid, price=4000, addon=1)
        o = self.buy(ev, [addon_line(shirt, "L", 3)], qty=1, pay=True)
        self.assertEqual(o["commission_bani"], pricing.commission(0, 1, 5000))
        self.assertEqual([ln["kind"] for ln in o["lines"]], ["tickets", "addon"])
        self.assertEqual([v["kind"] for v in self.cat.vouchers(o["id"])], ["merch"] * 3)

    def test_a_free_event_with_a_paid_bundle_is_charged_and_the_free_cap_does_not_apply(self):
        ev = self.event(self.vid, price=0)
        b = self.cat.bundle(self.vid, ticket_qty=1, price=3000)
        o = self.buy(ev, [bundle_line(b)])
        self.assertEqual((o["status"], o["total_bani"]), ("pending", 3000 + pricing.quote_subtotal(3000).buyer_fee))


class Stock(BundleEngineCase):
    def setUp(self):
        super().setUp()
        self.ev = self.std_event(price=5000, capacity=200)
        self.shirt = self.cat.item(self.vid, price=4000, sizes=(("S", 5), ("M", 1), ("L", 5)))
        self.pack = self.cat.bundle(self.vid, ticket_qty=1, price=14000, items=[(self.shirt, 1, "choose")])
        self.m = self.shirt["variants"]["M"]

    def test_30_threads_buy_the_last_size_m_shirt_and_the_stock_never_goes_negative(self):
        results, errors = [], []
        barrier = threading.Barrier(30)

        def worker(i):
            barrier.wait()
            try:
                o = self.eng.reserve(self.ev["id"], f"t{i}@example.ro", 0, f"thread-key-{i:04d}",
                                     lines=[bundle_line(self.pack, 1, {0: self.m})], **BUYER)
                results.append(o["id"])
            except BundleError as e:
                errors.append((e.code, e.key))
            finally:
                self.eng.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(30)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 29)
        self.assertEqual(set(errors), {("sold_out", "bundle.err_variant_sold_out")})
        self.assertEqual(self.cat.stock(self.m), 0)
        self.assertEqual(self.eng.get_event(self.ev["id"])["sold"], 1, "the tickets of the failed orders were not kept")

    def test_the_database_itself_refuses_a_negative_stock(self):
        c = self.cat.conn()
        with self.assertRaises(Exception):
            c.execute("UPDATE merch_variants SET stock = -1 WHERE id = ?", (self.m,))
        c.close()

    def test_bundle_stock_cap_cannot_be_oversold(self):
        capped = self.cat.bundle(self.vid, ticket_qty=1, price=9000, stock=3)
        results = []
        barrier = threading.Barrier(10)

        def worker(i):
            barrier.wait()
            try:
                self.eng.reserve(self.ev["id"], f"c{i}@example.ro", 0, f"cap-key-{i:05d}", lines=[bundle_line(capped)],
                                 **BUYER)
                results.append("ok")
            except BundleError as e:
                results.append(e.key)
            finally:
                self.eng.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results.count("ok"), 3)
        self.assertEqual(results.count("bundle.err_bundle_sold_out"), 7)
        self.assertEqual(self.cat.bundle_stock(capped["id"]), 0)

    def test_unlimited_stock_is_not_decremented(self):
        free = self.cat.item(self.vid, "Poster", "Poster", "stationery", 1000, sizes=(("", None),), option=("", ""), addon=1)
        for _ in range(3):
            self.buy(self.ev, [addon_line(free, "")], qty=1)
        self.assertIsNone(self.cat.stock(free["variants"][""]))

    def test_the_hold_running_out_puts_the_size_and_the_cap_back(self):
        capped = self.cat.bundle(self.vid, ticket_qty=1, price=14000, items=[(self.shirt, 1, "choose")], stock=2)
        o = self.buy(self.ev, [bundle_line(capped, 1, {0: self.m})])
        self.assertEqual((self.cat.stock(self.m), self.cat.bundle_stock(capped["id"])), (0, 1))
        self.clock.t += 601
        self.assertEqual(self.eng.expire_holds(), 1)
        self.assertEqual((self.cat.stock(self.m), self.cat.bundle_stock(capped["id"])), (1, 2))
        self.assertEqual(self.eng.get_order(o["id"])["status"], "expired")
        self.assertEqual(self.eng.expire_holds(), 0)
        self.assertEqual(self.cat.stock(self.m), 1, "a second sweep gives nothing back twice")

    def test_a_new_reservation_frees_stale_holds_first(self):
        self.buy(self.ev, [bundle_line(self.pack, 1, {0: self.m})])
        self.assertEqual(self.cat.stock(self.m), 0)
        self.clock.t += 601
        again = self.buy(self.ev, [bundle_line(self.pack, 1, {0: self.m})])        # frees the stale hold, takes the shirt
        self.assertEqual(again["status"], "pending")
        self.assertEqual(self.cat.stock(self.m), 0)

    def test_cancel_order_gives_the_stock_back_once(self):
        o = self.buy(self.ev, [bundle_line(self.pack, 1, {0: self.m})])
        self.assertEqual(self.cat.stock(self.m), 0)
        self.assertEqual(self.eng.cancel_order(o["id"])["status"], "expired")
        self.assertEqual(self.cat.stock(self.m), 1)
        self.eng.cancel_order(o["id"])
        self.assertEqual(self.cat.stock(self.m), 1)

    def test_voiding_an_unpaid_order_gives_the_stock_back(self):
        o = self.buy(self.ev, [bundle_line(self.pack, 1, {0: self.m})])
        self.eng.void_order(self.vid, o["id"])
        self.assertEqual(self.cat.stock(self.m), 1)

    def test_a_refund_restores_only_the_unredeemed_merch(self):
        self.cat.set_stock(self.m, 5)
        o = self.buy(self.ev, [bundle_line(self.pack, 2, {0: self.m})], pay=True)          # 2 tickets, 2 x shirt M
        self.assertEqual(self.cat.stock(self.m), 3)
        merch = [v for v in self.cat.vouchers(o["id"]) if v["kind"] == "merch"]
        self.assertEqual(len(merch), 2)
        c = self.cat.conn()
        c.execute("UPDATE vouchers SET status = 'redeemed', redeemed_at = 'x' WHERE id = ?", (merch[0]["id"],))
        c.close()
        self.eng.void_order(self.vid, o["id"])
        self.assertEqual(self.cat.stock(self.m), 4, "one shirt was handed out, one goes back on the shelf")
        states = sorted(v["status"] for v in self.cat.vouchers(o["id"]))
        self.assertEqual(states, ["redeemed", "void"])
        self.eng.void_order(self.vid, o["id"])
        self.assertEqual(self.cat.stock(self.m), 4, "repeating a refund changes nothing")

    def test_a_refund_returns_the_bundle_cap(self):
        capped = self.cat.bundle(self.vid, ticket_qty=1, price=9000, stock=2)
        o = self.buy(self.ev, [bundle_line(capped)], pay=True)
        self.assertEqual(self.cat.bundle_stock(capped["id"]), 1)
        self.eng.void_order(self.vid, o["id"])
        self.assertEqual(self.cat.bundle_stock(capped["id"]), 2)

    def test_a_late_payment_takes_the_stock_again_or_asks_for_a_refund(self):
        self.cat.set_stock(self.m, 1)
        a = self.buy(self.ev, [bundle_line(self.pack, 1, {0: self.m})])
        self.clock.t += 601
        self.eng.expire_holds()
        self.assertEqual(self.cat.stock(self.m), 1)
        self.eng.confirm_paid("late-1", a["id"], "ref-late-1")                    # still there: A gets it back
        self.assertEqual(self.eng.get_order(a["id"])["status"], "paid")
        self.assertEqual(self.cat.stock(self.m), 0)
        # again, but somebody else took the shirt meanwhile
        self.cat.set_stock(self.m, 1)
        b = self.buy(self.ev, [bundle_line(self.pack, 1, {0: self.m})])
        self.clock.t += 601
        self.eng.expire_holds()
        self.buy(self.ev, [bundle_line(self.pack, 1, {0: self.m})], pay=True)       # C takes the last shirt
        sold = self.eng.get_event(self.ev["id"])["sold"]
        self.assertEqual(self.eng.confirm_paid("late-2", b["id"], "ref-late-2"), [])
        self.assertEqual(self.eng.get_order(b["id"])["status"], "refund_due")
        self.assertEqual(self.cat.stock(self.m), 0)
        self.assertEqual(self.eng.get_event(self.ev["id"])["sold"], sold)


class Validation(BundleEngineCase):
    def setUp(self):
        super().setUp()
        self.ev = self.std_event(price=5000, capacity=200)
        self.shirt = self.cat.item(self.vid, price=4000)
        self.pack = self.cat.bundle(self.vid, ticket_qty=1, price=14000, items=[(self.shirt, 1, "choose")], max_per_order=2)
        self.other_vid = self.venue()
        self.other_shirt = self.cat.item(self.other_vid, price=4000)

    def test_refusals(self):
        other_ev = self.std_event(self.other_vid)
        other_pack = self.cat.bundle(self.other_vid, ticket_qty=1, price=1000)
        second_ev = self.event(self.vid, price=5000)
        attached = self.cat.bundle(self.vid, ticket_qty=1, price=1000, event_id=second_ev["id"])
        cases = [
            ("a variant of another venue's item", [bundle_line(self.pack, 1, {0: self.other_shirt["variants"]["M"]})], "bad_input"),
            ("no choice for a buyer-chooses item", [bundle_line(self.pack)], "bad_input"),
            ("a choice that is not in the bundle", [{**bundle_line(self.pack, 1, {0: self.shirt["variants"]["M"]}),
                                                     "choices": {"nope": self.shirt["variants"]["M"]}}], "bad_input"),
            ("another venue's bundle", [{"kind": "bundle", "bundle_id": other_pack["id"], "qty": 1, "choices": {}}], "not_found"),
            ("a bundle attached to another event", [{"kind": "bundle", "bundle_id": attached["id"], "qty": 1, "choices": {}}], "not_found"),
            ("an unknown bundle", [{"kind": "bundle", "bundle_id": "nope", "qty": 1, "choices": {}}], "not_found"),
            ("more than max_per_order in one line", [bundle_line(self.pack, 3, {0: self.shirt["variants"]["M"]})], "bad_input"),
            ("more than max_per_order over two lines", [bundle_line(self.pack, 2, {0: self.shirt["variants"]["M"]}),
                                                        bundle_line(self.pack, 1, {0: self.shirt["variants"]["L"]})], "bad_input"),
            ("quantity zero", [bundle_line(self.pack, 0, {0: self.shirt["variants"]["M"]})], "bad_input"),
            ("a quantity that is not a number", [{**bundle_line(self.pack, 1, {0: self.shirt["variants"]["M"]}), "qty": "1"}], "bad_input"),
            ("an unknown kind", [{"kind": "gift", "qty": 1}], "bad_input"),
            ("an extra key", [{**bundle_line(self.pack, 1, {0: self.shirt["variants"]["M"]}), "price": 1}], "bad_input"),
            ("lines that are not a list", {"kind": "bundle"}, "bad_input"),
            ("a line that is not an object", ["x"], "bad_input"),
            ("an add-on of an item that is not offered as one", [addon_line(self.shirt, "M")], "not_active"),
            ("an add-on variant of another item", [{"kind": "addon", "item_id": self.shirt["id"],
                                                    "variant_id": self.other_shirt["variants"]["M"], "qty": 1}], "not_found"),
        ]
        for name, lines, code in cases:
            with self.subTest(name):
                err = self.error_of(lambda: self.buy(self.ev, lines, qty=1))
                self.assertEqual(err.code, code, str(err))
        self.assertEqual(self.eng.get_event(self.ev["id"])["sold"], 0, "no refused order kept a ticket")
        self.assertEqual(self.cat.stock(self.shirt["variants"]["M"]), 5, "no refused order kept stock")
        self.assertTrue(other_ev)

    def test_ticket_counts(self):
        fam = self.cat.bundle(self.vid, ticket_qty=4, price=12000)
        self.assertEqual(self.error_of(lambda: self.buy(self.ev, [])).key, "bundle.err_tickets", "an order needs a ticket")
        self.assertEqual(self.error_of(lambda: self.buy(self.ev, [bundle_line(fam, 2)], qty=3)).key, "bundle.err_tickets",
                         "11 tickets are too many")
        ok = self.buy(self.ev, [bundle_line(fam, 2)], qty=2)           # 8 + 2 = 10
        self.assertEqual(ok["qty"], 10)

    def test_the_sale_window_and_the_active_flag(self):
        now = "2030-03-10T12:00:00.000000Z"            # the test clock
        soon = self.cat.bundle(self.vid, ticket_qty=1, price=1000, sale_from="2030-03-11T00:00:00.000000Z")
        over = self.cat.bundle(self.vid, ticket_qty=1, price=1000, sale_until="2030-03-10T12:00:00.000000Z")
        open_ = self.cat.bundle(self.vid, ticket_qty=1, price=1000, sale_from="2030-03-10T00:00:00.000000Z",
                                sale_until="2030-03-10T12:00:01.000000Z")
        off = self.cat.bundle(self.vid, ticket_qty=1, price=1000, active=0)
        for b, key in ((soon, "bundle.err_not_yet"), (over, "bundle.err_window_over"), (off, "bundle.err_off")):
            e = self.error_of(lambda: self.buy(self.ev, [bundle_line(b)]))
            self.assertEqual((e.code, e.key), ("not_active", key))
        self.assertEqual(self.buy(self.ev, [bundle_line(open_)])["status"], "pending")
        self.assertTrue(now)

    def test_an_inactive_item_or_variant_makes_the_bundle_unavailable(self):
        c = self.cat.conn()
        c.execute("UPDATE merch_items SET active = 0 WHERE id = ?", (self.shirt["id"],))
        c.close()
        e = self.error_of(lambda: self.buy(self.ev, [bundle_line(self.pack, 1, {0: self.shirt["variants"]["M"]})]))
        self.assertEqual((e.code, e.key), ("not_active", "bundle.err_item_off"))

    def test_a_seated_event_is_refused_with_a_clear_error(self):
        from kronvenue import ext_seating
        draft = self.eng.create_event(self.vid, "Teatru", "2030-06-01T20:00:00+00:00", 20, 3000)
        layout = ext_seating.generate_layout("straight", {"rows": 2, "seats_first_row": 10, "aisles": 0})
        self.eng.set_seat_layout(draft["id"], layout)
        seated = self.eng.publish_event(draft["id"])
        pack = self.cat.bundle(self.vid, ticket_qty=1, price=1000)
        e = self.error_of(lambda: self.buy(seated, [bundle_line(pack)]))
        self.assertEqual((e.code, getattr(e, "key", None)), ("bad_input", "bundle.err_seated"))

    def test_lines_cannot_be_mixed_with_seats_or_door_sales(self):
        pack = self.cat.bundle(self.vid, ticket_qty=1, price=1000)
        self.assertEqual(self.code_of(lambda: self.buy(self.ev, [bundle_line(pack)], door_sale=True)), "bad_input")
        self.assertEqual(self.code_of(lambda: self.buy(self.ev, [bundle_line(pack)], seats=["A1"])), "bad_input")

    def test_without_the_extension_lines_are_refused(self):
        self.eng.lines = None
        self.assertEqual(self.code_of(lambda: self.buy(self.ev, [], qty=1)), "bad_input")


class Replay(BundleEngineCase):
    def setUp(self):
        super().setUp()
        self.ev = self.std_event(price=5000, capacity=200)
        self.shirt = self.cat.item(self.vid, price=4000)
        self.pack = self.cat.bundle(self.vid, ticket_qty=1, price=14000, items=[(self.shirt, 1, "choose")])

    def test_the_same_key_with_the_same_lines_returns_the_same_order_and_takes_stock_once(self):
        m = self.shirt["variants"]["M"]
        lines = [bundle_line(self.pack, 1, {0: m})]
        a = self.buy(self.ev, lines, key="replay-key-0001", email="same@example.ro")
        b = self.buy(self.ev, list(reversed(lines)), key="replay-key-0001", email="same@example.ro")
        self.assertEqual(a["id"], b["id"])
        self.assertEqual(self.cat.stock(m), 4)
        self.assertEqual(self.eng.get_event(self.ev["id"])["sold"], 1)

    def test_a_replay_with_other_lines_is_refused(self):
        m, l_ = self.shirt["variants"]["M"], self.shirt["variants"]["L"]
        self.buy(self.ev, [bundle_line(self.pack, 1, {0: m})], key="replay-key-0002", email="same@example.ro")
        for name, lines, qty in (("another size", [bundle_line(self.pack, 1, {0: l_})], 0),
                                 ("another quantity", [bundle_line(self.pack, 2, {0: m})], 0),
                                 ("an extra plain ticket", [bundle_line(self.pack, 1, {0: m})], 1),
                                 ("no lines at all", None, 1)):
            with self.subTest(name):
                e = self.error_of(lambda: self.eng.reserve(self.ev["id"], "same@example.ro", qty, "replay-key-0002",
                                                            lines=lines, **BUYER))
                self.assertEqual((e.code, e.message), ("bad_input", "idempotency_key was already used with different details"))

    def test_an_order_made_without_lines_cannot_be_replayed_with_lines(self):
        self.eng.reserve(self.ev["id"], "same@example.ro", 1, "replay-key-0003", **BUYER)
        e = self.error_of(lambda: self.eng.reserve(self.ev["id"], "same@example.ro", 1, "replay-key-0003", lines=[], **BUYER))
        self.assertEqual(e.code, "bad_input")


class Tokens(unittest.TestCase):
    """A ticket token never verifies as a voucher and a voucher token never verifies as a ticket."""

    master = b"test-master-secret"

    def test_domain_separation(self):
        import uuid
        ev, rid = "11111111-1111-1111-1111-111111111111", uuid.uuid4()
        tkey, vkey = tokens.event_key(self.master, ev, 1), tokens.voucher_key(self.master, ev, 1)
        self.assertNotEqual(tkey, vkey)
        ticket, voucher = tokens.sign(tkey, rid), tokens.sign_voucher(vkey, rid)
        self.assertNotEqual(ticket, voucher, "same id, different MAC")
        self.assertEqual(len(ticket), len(voucher))
        self.assertEqual(tokens.verify(tkey, ticket), rid)
        self.assertEqual(tokens.verify_voucher(vkey, voucher), rid)
        self.assertIsNone(tokens.verify(tkey, voucher), "a voucher is not a ticket")
        self.assertIsNone(tokens.verify_voucher(vkey, ticket), "a ticket is not a voucher")
        self.assertIsNone(tokens.verify(vkey, ticket), "not even with the other key")
        self.assertIsNone(tokens.verify_voucher(tkey, voucher))
        # the MAC of a voucher also covers a 'voucher' tag: a plain ticket MAC made with the VOUCHER key is no voucher
        self.assertIsNone(tokens.verify_voucher(vkey, tokens.sign(vkey, rid)))

    def test_other_events_and_versions_do_not_verify(self):
        import uuid
        rid = uuid.uuid4()
        k = tokens.voucher_key(self.master, "e1", 1)
        t = tokens.sign_voucher(k, rid)
        self.assertIsNone(tokens.verify_voucher(tokens.voucher_key(self.master, "e2", 1), t))
        self.assertIsNone(tokens.verify_voucher(tokens.voucher_key(self.master, "e1", 2), t))
        self.assertIsNone(tokens.verify_voucher(tokens.voucher_key(b"another-secret", "e1", 1), t))

    def test_only_the_canonical_spelling_of_a_voucher_code_is_a_voucher(self):
        import base64
        import uuid
        k = tokens.voucher_key(self.master, "e1", 1)
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        for _ in range(40):                       # whatever the last character happens to be
            rid = uuid.uuid4()
            real = tokens.sign_voucher(k, rid)
            twin = real[:-1] + alphabet[alphabet.index(real[-1]) ^ 1]
            self.assertEqual(base64.urlsafe_b64decode(real + "="), base64.urlsafe_b64decode(twin + "="))
            self.assertEqual(tokens.verify_voucher(k, real), rid)
            self.assertIsNone(tokens.verify_voucher(k, twin), "the same bytes spelled another way")
            self.assertIsNone(tokens.split_id(twin))

    def test_garbage_never_raises(self):
        k = tokens.voucher_key(self.master, "e1", 1)
        for bad in ("", "x", "!" * 43, "A" * 43, "A" * 44, None, 5, "é" * 43):
            self.assertIsNone(tokens.verify_voucher(k, bad), repr(bad))
        self.assertIsNone(tokens.split_id("short"))


class SchemaCase(unittest.TestCase):
    def test_split_value_spreads_every_bani(self):
        for value, n in ((8000, 4), (8001, 4), (10, 4), (0, 3), (1, 4)):
            parts = bundles_core.split_value(value, n)
            self.assertEqual((len(parts), sum(parts)), (n, value))
            self.assertLessEqual(max(parts) - min(parts), 1)
        self.assertEqual(bundles_core.split_value(5, 0), [])

    def test_default_ticket_value(self):
        f = bundles_core.default_ticket_value
        self.assertEqual(f(14000, 1, None, 4000), 10000)
        self.assertEqual(f(3000, 1, None, 4000), 0)
        self.assertEqual(f(3000, 1, 9000, 0), 3000)
        self.assertEqual(f(3000, 0, 2000, 0), 0)
        self.assertEqual(f(3000, 2, 0, 0), 0)

    def test_schema_is_idempotent(self):
        import sqlite3
        c = sqlite3.connect(":memory:")
        c.executescript("CREATE TABLE venues (id TEXT PRIMARY KEY); CREATE TABLE events (id TEXT PRIMARY KEY); "
                        "CREATE TABLE orders (id TEXT PRIMARY KEY);")
        bundles_core.ensure_schema(c)
        bundles_core.ensure_schema(c)
        self.assertIn("vouchers", {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")})
        self.assertTrue(db.SCHEMA)


class ApiBundles(BundleApiBase):
    """The HTTP side: settings (venue key), the buyer's data, checkout with lines, the ticket page."""

    # ------------------------------------------------------------------ catalogue
    def test_item_with_variants_create_read_update_and_stock(self):
        item = self.make_item()
        self.assertEqual([(v["label"], v["stock"]) for v in item["variants"]], [("S", 5), ("M", 3), ("L", 0)])
        self.assertEqual((item["active"], item["addon"], item["vat_rate_bps"]), (True, False, 1900))
        m = item["variants"][1]["id"]
        # absolute and relative stock changes; the relative one is one conditional UPDATE and never goes below zero
        self.assertEqual(self.req("PATCH", f"/api/merch/variants/{m}", headers=self.h, body={"stock": 10}).json()["stock"], 10)
        self.assertEqual(self.req("PATCH", f"/api/merch/variants/{m}", headers=self.h, body={"stock_delta": -4}).json()["stock"], 6)
        r = self.req("PATCH", f"/api/merch/variants/{m}", headers=self.h, body={"stock_delta": -7})
        self.assertEqual((r.status, r.json()["error"]), (409, "bad_input"))
        self.assertEqual(self.req("GET", f"/api/merch/items/{item['id']}", headers=self.h).json()["variants"][1]["stock"], 6)
        r = self.req("PATCH", f"/api/merch/variants/{m}", headers=self.h, body={"stock": None})
        self.assertIsNone(r.json()["stock"])
        r = self.req("PATCH", f"/api/merch/variants/{m}", headers=self.h, body={"stock_delta": 1})
        self.assertEqual(r.status, 409, "unlimited stock has nothing to adjust")
        r = self.post(f"/api/merch/items/{item['id']}/variants", {"label": "XL", "stock": 2})
        self.assertEqual((r.status, r.json()["label"]), (201, "XL"))
        self.assertEqual(self.post(f"/api/merch/items/{item['id']}/variants", {"label": "xl"}).status, 409, "labels are unique")
        r = self.req("PATCH", f"/api/merch/items/{item['id']}", headers=self.h, body={"price_bani": 4500, "addon": True})
        self.assertEqual((r.json()["price_bani"], r.json()["addon"]), (4500, True))
        self.assertEqual(self.req("DELETE", f"/api/merch/items/{item['id']}", headers=self.h).json()["active"], False)
        self.assertFalse(self.req("GET", f"/api/merch/items/{item['id']}", headers=self.h).json()["active"])
        listed = self.req("GET", "/api/merch/items", headers=self.h).json()["items"]
        self.assertEqual([i["id"] for i in listed], [item["id"]], "a deactivated item stays in the list")

    def test_an_item_without_options_has_one_unlabelled_variant(self):
        r = self.post("/api/merch/items", {"name_ro": "Poster", "category": "stationery", "price_bani": 1500})
        self.assertEqual(r.status, 201, r.text)
        j = r.json()
        self.assertEqual((j["name_en"], len(j["variants"]), j["variants"][0]["label"], j["variants"][0]["stock"]), ("Poster", 1, "", None))

    def test_validation_refusals(self):
        item = self.make_item()
        m = item["variants"][1]["id"]
        cases = [
            ("POST", "/api/merch/items", {"name_ro": "x", "category": "weapons", "price_bani": 1}, "category"),
            ("POST", "/api/merch/items", {"name_ro": "x", "category": "merch", "price_bani": 12.5}, "price_bani"),
            ("POST", "/api/merch/items", {"name_ro": "x", "category": "merch", "price_bani": -1}, "price_bani"),
            ("POST", "/api/merch/items", {"name_ro": "x", "category": "merch", "price_bani": True}, "price_bani"),
            ("POST", "/api/merch/items", {"name_ro": "x" * 81, "category": "merch", "price_bani": 1}, "name_ro"),
            ("POST", "/api/merch/items", {"category": "merch", "price_bani": 1}, "name_ro"),
            ("POST", "/api/merch/items", {"name_ro": "x", "category": "merch", "price_bani": 1, "vat_rate_bps": 20000}, "vat_rate_bps"),
            ("POST", "/api/merch/items", {"name_ro": "x", "category": "merch", "price_bani": 1, "addon": "yes"}, "addon"),
            ("POST", "/api/merch/items", {"name_ro": "x", "category": "merch", "price_bani": 1,
                                          "variants": [{"label": "M"}, {"label": "m"}]}, "variants"),
            ("POST", "/api/merch/items", {"name_ro": "x", "category": "merch", "price_bani": 1,
                                          "variants": [{"label": "M", "stock": -1}]}, "stock"),
            ("POST", "/api/merch/items", {"name_ro": "x", "category": "merch", "price_bani": 1, "variants": []}, "variants"),
            ("PATCH", f"/api/merch/variants/{m}", {"stock": 1, "stock_delta": 1}, "stock"),
            ("PATCH", f"/api/merch/variants/{m}", {"stock": 1.5}, "stock"),
            ("POST", "/api/bundles", {"name_ro": "x", "ticket_qty": 11, "price_bani": 1}, "ticket_qty"),
            ("POST", "/api/bundles", {"name_ro": "x", "ticket_qty": 1, "price_bani": "9"}, "price_bani"),
            ("POST", "/api/bundles", {"name_ro": "x", "ticket_qty": 1, "price_bani": 100, "ticket_value_bani": 101}, "ticket_value_bani"),
            ("POST", "/api/bundles", {"name_ro": "x", "ticket_qty": 1, "price_bani": 100, "max_per_order": 0}, "max_per_order"),
            ("POST", "/api/bundles", {"name_ro": "x", "ticket_qty": 1, "price_bani": 100, "stock": -3}, "stock"),
            ("POST", "/api/bundles", {"name_ro": "x", "ticket_qty": 1, "price_bani": 100, "sale_from": "not a date"}, "sale_from"),
            ("POST", "/api/bundles", {"name_ro": "x", "ticket_qty": 1, "price_bani": 100, "sale_from": "2030-06-02T10:00",
                                      "sale_until": "2030-06-01T10:00"}, "sale_until"),
            ("POST", "/api/bundles", {"name_ro": "x", "ticket_qty": 0, "price_bani": 100}, "ticket_qty"),
            ("POST", "/api/bundles", {"name_ro": "x", "ticket_qty": 1, "price_bani": 100, "perks": [{"label_ro": "b", "station_kind": "roof"}]}, "perks"),
            ("POST", "/api/bundles", {"name_ro": "x", "ticket_qty": 1, "price_bani": 100, "perks": [{"qty": 1}]}, "label_ro"),
            ("POST", "/api/bundles", {"name_ro": "x", "ticket_qty": 1, "price_bani": 100, "items": [{"item_id": "nope"}]}, "items"),
            ("POST", "/api/bundles", {"name_ro": "x", "ticket_qty": 1, "price_bani": 100, "event_id": "nope"}, "event_id"),
        ]
        for method, path, body, field in cases:
            with self.subTest(f"{method} {path} {field} {str(body)[:60]}"):
                r = self.req(method, path, headers=self.h, body=body)
                self.assertEqual(r.status, 400, r.text)
                j = r.json()
                self.assertEqual((j["error"], j.get("field")), ("bad_input", field), r.text)
                self.assertNotIn("bundle.", j["message"], "a real sentence, not a key")

    def test_a_fixed_variant_must_belong_to_the_item(self):
        a, b = self.make_item("A"), self.make_item("B")
        r = self.post("/api/bundles", {"name_ro": "x", "ticket_qty": 1, "price_bani": 100,
                                       "items": [{"item_id": a["id"], "qty": 1, "variant_id": b["variants"][0]["id"]}]})
        self.assertEqual((r.status, r.json()["field"]), (400, "items"))
        r = self.post("/api/bundles", {"name_ro": "x", "ticket_qty": 1, "price_bani": 100,
                                       "items": [{"item_id": a["id"], "qty": 1}]})
        self.assertEqual(r.status, 400, "three variants and no choice: the venue must say which")
        r = self.post("/api/bundles", {"name_ro": "x", "ticket_qty": 1, "price_bani": 100,
                                       "items": [{"item_id": a["id"], "qty": 1, "variant_id": a["variants"][0]["id"]}]})
        self.assertEqual((r.status, r.json()["items"][0]["variant_label"]), (201, "S"))

    def test_bundle_create_update_and_views(self):
        shirt = self.make_item()
        b = self.make_bundle(shirt, ticket_value_bani=None, perks=[{"label_ro": "Băutură", "label_en": "Drink", "qty": 2, "station_kind": "bar"}],
                             max_per_order=3, stock=40, sale_from="2030-03-01T10:00", sale_until="2030-05-30T10:00")
        self.assertEqual((b["items_total_bani"], b["ticket_value_effective_bani"]), (4000, 5000))
        self.assertEqual((b["max_per_order"], b["stock"], b["perks"][0]["qty"]), (3, 40, 2))
        self.assertTrue(b["sale_from"].endswith("Z"), "stored as UTC")
        self.assertEqual(b["sale_from"], "2030-03-01T08:00:00.000000Z", "a time without an offset is Romanian time (winter: UTC+2)")
        r = self.req("PATCH", f"/api/bundles/{b['id']}", headers=self.h, body={"price_bani": 12000, "ticket_value_bani": 8000, "active": False})
        j = r.json()
        self.assertEqual((j["price_bani"], j["ticket_value_bani"], j["ticket_value_effective_bani"], j["active"]), (12000, 8000, 8000, False))
        self.assertEqual(len(j["items"]), 1, "a PATCH keeps what it does not name")
        r = self.req("PATCH", f"/api/bundles/{b['id']}", headers=self.h, body={"items": [], "perks": []})
        self.assertEqual((r.json()["items"], r.json()["perks"]), ([], []))
        self.assertEqual(self.req("DELETE", f"/api/bundles/{b['id']}", headers=self.h).json()["active"], False)

    def test_a_bundle_can_be_attached_to_one_event(self):
        b = self.make_bundle(event_id=self.std["id"])
        self.assertEqual((b["event_id"], b["event_title"]), (self.std["id"], "Concert"))
        # a venue cannot attach to somebody else's event
        theirs = self._standard_event(self.other_key)
        r = self.post("/api/bundles", {"name_ro": "x", "ticket_qty": 1, "price_bani": 100, "event_id": theirs["id"]})
        self.assertEqual((r.status, r.json()["field"]), (400, "event_id"))

    # ------------------------------------------------------------------ IDOR
    def test_another_venue_sees_none_of_it(self):
        item = self.make_item()
        bundle = self.make_bundle(item)
        variant = item["variants"][0]["id"]
        calls = [
            ("GET", f"/api/merch/items/{item['id']}", None), ("PATCH", f"/api/merch/items/{item['id']}", {"price_bani": 1}),
            ("PUT", f"/api/merch/items/{item['id']}", {"price_bani": 1}), ("DELETE", f"/api/merch/items/{item['id']}", None),
            ("POST", f"/api/merch/items/{item['id']}/variants", {"label": "Z"}),
            ("PATCH", f"/api/merch/variants/{variant}", {"stock": 99}), ("DELETE", f"/api/merch/variants/{variant}", None),
            ("GET", f"/api/bundles/{bundle['id']}", None), ("PATCH", f"/api/bundles/{bundle['id']}", {"price_bani": 1}),
            ("DELETE", f"/api/bundles/{bundle['id']}", None),
        ]
        for method, path, body in calls:
            with self.subTest(f"{method} {path}"):
                r = self.req(method, path, headers=self.oh, body=body)
                self.assertEqual((r.status, r.json()["error"]), (404, "not_found"), r.text)
        self.assertEqual(self.req("GET", "/api/merch/items", headers=self.oh).json()["items"], [])
        self.assertEqual(self.req("GET", "/api/bundles", headers=self.oh).json()["bundles"], [])
        # a venue cannot build a bundle out of another venue's catalogue
        r = self.post("/api/bundles", {"name_ro": "x", "ticket_qty": 1, "price_bani": 100,
                                       "items": [{"item_id": item["id"], "qty": 1, "buyer_chooses": True}]}, self.oh)
        self.assertEqual((r.status, r.json()["field"]), (400, "items"))
        self.assertEqual(self.req("GET", f"/api/merch/items/{item['id']}", headers=self.h).json()["price_bani"], 4000, "untouched")
        self.assertEqual(self.req("GET", f"/api/merch/variants/{variant}", headers=self.h).status, 405)

    def test_every_settings_endpoint_needs_the_venue_key(self):
        item = self.make_item()
        paths = [("GET", "/api/merch/items"), ("POST", "/api/merch/items"), ("GET", f"/api/merch/items/{item['id']}"),
                 ("PATCH", f"/api/merch/variants/{item['variants'][0]['id']}"), ("GET", "/api/bundles"), ("POST", "/api/bundles"),
                 ("GET", "/api/bundles/templates"), ("POST", "/api/bundles/templates/family"), ("GET", "/api/bundles/overview"),
                 ("GET", "/api/stations"), ("POST", "/api/stations")]
        for method, path in paths:
            with self.subTest(f"{method} {path}"):
                r = self.req(method, path, body={})
                self.assertEqual(r.status, 401, r.text)
                r = self.req(method, path, body={}, headers={"X-Venue-Key": "kv_wrong"})
                self.assertEqual(r.status, 401, r.text)

    # ------------------------------------------------------------------ templates
    def test_every_template_makes_an_inactive_draft_the_venue_then_edits(self):
        listed = self.req("GET", "/api/bundles/templates?lang=en", headers=self.h).json()["templates"]
        self.assertEqual([t["key"] for t in listed],
                         ["food_preorder", "popcorn_drink", "tshirt", "vinyl", "stationery", "dance_drink", "family"])
        self.assertEqual([t["kind"] for t in listed],
                         ["food", "ticket_food", "ticket_merch", "ticket_merch", "ticket_merch", "ticket_food", "family"])
        self.assertEqual(listed[0]["name"], "Food & drinks pre-order")
        self.assertEqual(listed[6]["name"], "Family pack, 2 to 5 people")
        self.assertEqual(self.req("GET", "/api/bundles/templates?lang=ro", headers=self.h).json()["templates"][2]["name"],
                         "Bilet + tricou (alegi mărimea)")
        expect = {  # key: (kind, tickets, items, variants made, sizes)
            "food_preorder": ("food", 0, 2, 2, 0), "popcorn_drink": ("ticket_food", 1, 2, 2, 0),
            "tshirt": ("ticket_merch", 1, 1, 5, 0), "vinyl": ("ticket_merch", 1, 1, 2, 0),
            "stationery": ("ticket_merch", 1, 1, 1, 0), "dance_drink": ("ticket_food", 1, 0, 0, 0),
            "family": ("family", 0, 0, 0, 4)}
        for key, (kind, tickets, n_items, n_variants, n_sizes) in expect.items():
            with self.subTest(key):
                r = self.post(f"/api/bundles/templates/{key}", {})
                self.assertEqual(r.status, 201, r.text)
                b = r.json()["bundle"]
                self.assertEqual((b["active"], b["kind"], b["ticket_qty"], len(b["items"]), len(b["sizes"])),
                                 (False, kind, tickets, n_items, n_sizes))
                self.assertEqual(sum(len(i["variants"]) for i in r.json()["items"]), n_variants)
                # a draft is not for sale
                pub = self.req("GET", f"/api/public/events/{self.std['id']}/bundles").json()
                self.assertNotIn(b["id"], [x["id"] for x in pub["bundles"]])
        self.assertEqual(self.post("/api/bundles/templates/nope", {}).status, 404)
        dance = [b for b in self.req("GET", "/api/bundles", headers=self.h).json()["bundles"] if b["perks"]][0]
        self.assertEqual((dance["perks"][0]["label_en"], dance["perks"][0]["station_kind"]), ("Free drink", "bar"))
        tshirt = [i for i in self.req("GET", "/api/merch/items", headers=self.h).json()["items"] if i["name_en"] == "Band T-shirt"][0]
        self.assertEqual([(v["label"], v["stock"]) for v in tshirt["variants"]], [(s, 0) for s in ("S", "M", "L", "XL", "XXL")])
        self.assertEqual(self.req("GET", "/api/bundles/templates", headers=self.oh).json()["templates"][0]["key"], "food_preorder")
        self.assertEqual(self.req("GET", "/api/bundles", headers=self.oh).json()["bundles"], [], "templates make rows for ONE venue")

    # ------------------------------------------------------------------ what the buyer sees
    def test_public_data_with_stock_hints_and_sold_out(self):
        shirt = self.make_item(sizes=(("S", 5), ("M", 3), ("L", 0)))
        self.make_bundle(shirt, name_en="Ticket + T-shirt", stock=2)
        self.make_bundle(None, name_ro="Doar pentru alt eveniment", event_id=self._standard_event()["id"])
        j = self.req("GET", f"/api/public/events/{self.std['id']}/bundles?lang=en").json()
        self.assertEqual([b["name"] for b in j["bundles"]], ["Ticket + T-shirt"], "a bundle of another event is not shown")
        b = j["bundles"][0]
        self.assertEqual((b["left"], b["sold_out"], b["ticket_qty"], b["price_bani"]), (2, False, 1, 9000))
        variants = b["items"][0]["variants"]
        self.assertEqual([(v["label"], v["left"], v["sold_out"]) for v in variants], [("S", 5, False), ("M", 3, False), ("L", 0, True)])
        self.assertEqual(b["items"][0]["option"], "Size")
        ro = self.req("GET", f"/api/public/events/{self.std['id']}/bundles?lang=ro").json()
        self.assertEqual(ro["bundles"][0]["items"][0]["option"], "Mărime")
        for v in shirt["variants"]:
            self.req("PATCH", f"/api/merch/variants/{v['id']}", headers=self.h, body={"stock": 0})
        self.assertTrue(self.req("GET", f"/api/public/events/{self.std['id']}/bundles").json()["bundles"][0]["sold_out"])

    def test_another_venues_bundles_and_extras_never_show_on_my_event(self):
        theirs_item = self.make_item("Alt tricou", h=self.oh, addon=True)
        self.make_bundle(theirs_item, h=self.oh, name_ro="Pachetul lor")
        mine = self.make_bundle(name_ro="Pachetul meu")
        j = self.req("GET", f"/api/public/events/{self.std['id']}/bundles").json()
        self.assertEqual(([b["id"] for b in j["bundles"]], j["addons"]), ([mine["id"]], []))
        theirs_ev = self._standard_event(self.other_key)
        j2 = self.req("GET", f"/api/public/events/{theirs_ev['id']}/bundles").json()
        self.assertEqual(([b["name"] for b in j2["bundles"]], [a["name"] for a in j2["addons"]]), (["Pachetul lor"], ["Alt tricou"]))
        # and a checkout cannot reach across: my event, their bundle
        r = self.buy(self.std, [{"kind": "bundle", "bundle_id": self.req("GET", "/api/bundles", headers=self.oh).json()["bundles"][0]["id"],
                                 "qty": 1, "choices": {}}])
        self.assertEqual((r.status, r.json()["error"]), (404, "not_found"))

    def test_the_sale_window_and_inactive_bundles_are_hidden(self):
        self.make_bundle(name_ro="Încă nu", sale_from="2030-04-01T10:00")
        self.make_bundle(name_ro="S-a terminat", sale_until="2030-03-01T10:00")
        self.make_bundle(name_ro="Oprit", active=False)
        ok = self.make_bundle(name_ro="Acum", sale_from="2030-03-01T10:00", sale_until="2030-04-01T10:00")
        got = self.req("GET", f"/api/public/events/{self.std['id']}/bundles").json()["bundles"]
        self.assertEqual([b["id"] for b in got], [ok["id"]])

    def test_a_private_event_needs_its_invite_for_the_bundle_data(self):
        key = self.key
        ev = self.req("POST", "/api/events", headers=self.h, body={"title": "Privat", "starts_at": STARTS_API, "capacity": 50,
                                                                    "price_bani": 3000, "visibility": "private"}).json()
        self.req("POST", f"/api/events/{ev['id']}/publish", headers={"X-Venue-Key": key})
        self.make_bundle()
        self.assertEqual(self.req("GET", f"/api/public/events/{ev['id']}/bundles").status, 404)
        self.assertEqual(self.req("GET", f"/api/public/events/{ev['id']}/bundles?invite={ev['invite_token']}").status, 200)

    def test_seated_events_are_refused_clearly(self):
        draft = self.event(self.key, publish=False, capacity=20)
        r = self.post(f"/api/events/{draft['id']}/layout", {"kind": "straight", "rows": 2, "seats_first_row": 10, "aisles": 0})
        self.assertEqual(r.status, 200, r.text)
        self.req("POST", f"/api/events/{draft['id']}/publish", headers=self.h)
        b = self.make_bundle()
        j = self.req("GET", f"/api/public/events/{draft['id']}/bundles").json()
        self.assertEqual((j["seated"], j["bundles"], j["addons"]), (True, [], []))
        for lang, table in (("ro", i18n.RO), ("en", i18n.EN)):
            r = self.buy(draft, [{"kind": "bundle", "bundle_id": b["id"], "qty": 1, "choices": {}}], qs=f"?lang={lang}")
            self.assertEqual((r.status, r.json()["error"]), (400, "bad_input"), r.text)
            self.assertEqual(r.json()["message"], table["bundle.err_seated"])
        page = self.req("GET", f"/e/{draft['id']}").text
        self.assertNotIn("bundles-list", page)

    # ------------------------------------------------------------------ quote and checkout
    def test_quote_equals_checkout_and_the_fee_is_on_the_whole_amount(self):
        shirt = self.make_item()
        b = self.make_bundle(shirt)
        lines = self.lines_for(b, shirt, qty=2)
        q = self.post(f"/api/public/events/{self.std['id']}/bundle-quote", {"qty": 1, "lines": lines}, {})
        self.assertEqual(q.status, 200, q.text)
        j = q.json()
        # 1 plain ticket (5000) + 2 bundles (18000) = 23000; fee 2% = 460 + 120 = 580
        self.assertEqual((j["tickets"], j["subtotal_bani"], j["buyer_fee_bani"], j["total_bani"]), (3, 23000, 580, 23580))
        self.assertEqual(j["buyer_fee_bani"], pricing.quote_subtotal(23000).buyer_fee)
        self.assertEqual([(ln["kind"], ln["qty"], ln["total_bani"]) for ln in j["lines"]], [("tickets", 1, 5000), ("bundle", 2, 18000)])
        self.assertEqual(j["lines"][1]["detail"], ["Tricou (M)"])
        before = self.req("GET", f"/api/merch/items/{shirt['id']}", headers=self.h).json()["variants"]
        self.assertEqual([v["stock"] for v in before], [5, 3, 0], "a quote holds nothing")
        r = self.buy(self.std, lines, qty=1)
        self.assertEqual(r.status, 200, r.text)
        o = r.json()
        self.assertEqual((o["qty"], o["subtotal_bani"], o["buyer_fee_bani"], o["total_bani"]), (3, 23000, 580, 23580))
        self.assertEqual([ln["name"] for ln in o["lines"]], ["Bilet", "Bilet + tricou"])
        after = self.req("GET", f"/api/merch/items/{shirt['id']}", headers=self.h).json()["variants"]
        self.assertEqual([v["stock"] for v in after], [5, 1, 0], "two shirts of size M are held")

    def test_the_quote_refuses_what_checkout_would_refuse(self):
        shirt = self.make_item()
        b = self.make_bundle(shirt)
        for lines, status in ((self.lines_for(b, shirt, "L"), 409), (self.lines_for(b, shirt, "M", 4), 409), ([{"kind": "x"}], 400)):
            r = self.post(f"/api/public/events/{self.std['id']}/bundle-quote", {"qty": 0, "lines": lines}, {})
            self.assertEqual(r.status, status, r.text)

    def test_a_whole_purchase_vouchers_ticket_page_and_pack_list(self):
        shirt = self.make_item()
        b = self.make_bundle(shirt, perks=[{"label_ro": "Băutură gratuită", "label_en": "Free drink", "qty": 1, "station_kind": "bar"}])
        o = self.pay(self.buy(self.std, self.lines_for(b, shirt, "M"), qty=1, email="vera@example.ro"))
        self.assertEqual(o["qty"], 2)
        paid = self.req("GET", f"/api/orders/{o['order_id']}").json()
        self.assertEqual(len(paid["tickets"]), 2)
        v = self.req("GET", f"/api/orders/{o['order_id']}/vouchers?lang=en").json()["vouchers"]
        self.assertEqual(sorted((x["kind"], x["label"], x["station_kind"], x["status"]) for x in v),
                         [("merch", "Tricou (Size: M)", "merch", "unused"), ("perk", "Free drink", "bar", "unused")])
        for x in v:
            self.assertEqual(len(x["token"]), 43)
        for lang, table in (("en", i18n.EN), ("ro", i18n.RO)):
            page = self.req("GET", f"/t/{o['order_id']}?lang={lang}").text
            self.assertIn(table["bundle.included_h"], page)
            self.assertIn(table["bundle.where_bar"], page)
            self.assertIn(table["bundle.where_merch"], page)
            self.assertIn(table["bundle.order_h"], page)
            self.assertIn("bundles.css", page)
            for x in v:
                self.assertEqual(page.count(f'data-token="{x["token"]}"'), 1, "one QR per voucher")
            self.assertEqual(page.count('class="qr" data-token='), 2 + 2, "two tickets and two vouchers")
        page_en = self.req("GET", f"/t/{o['order_id']}?lang=en").text
        self.assertIn("Free drink", page_en)
        self.assertIn("Tricou (Size: M)", page_en)
        self.assertIn("1 &times; Ticket + T-shirt (Tricou (M))", page_en, "the order summary lists the lines")
        self.assertIn("1 &times; Ticket", page_en)
        # the dashboard: pack list and voucher counts
        ov = self.req("GET", "/api/bundles/overview", headers=self.h).json()["events"]
        self.assertEqual(len(ov), 1)
        self.assertEqual([(p["name_ro"], p["variant_label"], p["qty"]) for p in ov[0]["pack_list"]], [("Tricou", "M", 1)])
        self.assertEqual(ov[0]["vouchers"], {"perk": {"total": 1, "redeemed": 0}, "merch": {"total": 1, "redeemed": 0}})
        # the other venue sees nothing of it
        self.assertEqual(self.req("GET", "/api/bundles/overview", headers=self.oh).json()["events"], [])

    def test_an_ordinary_order_has_no_voucher_section(self):
        r = self.checkout(self.std, 1)
        o = self.pay(r)
        page = self.req("GET", f"/t/{o['order_id']}").text
        self.assertNotIn("bundles.css", page)
        self.assertNotIn(i18n.RO["bundle.included_h"], page)
        self.assertEqual(self.req("GET", f"/api/orders/{o['order_id']}/vouchers").json()["vouchers"], [])
        self.assertEqual(self.req("GET", "/api/orders/no-such-order/vouchers").status, 404)

    def test_an_unpaid_order_shows_no_voucher_and_vouchers_arrive_with_payment(self):
        shirt = self.make_item()
        b = self.make_bundle(shirt)
        r = self.buy(self.std, self.lines_for(b, shirt))
        o = r.json()
        self.assertEqual(o["status"], "pending")
        self.assertEqual(self.req("GET", f"/api/orders/{o['order_id']}/vouchers").json()["vouchers"], [])
        self.assertNotIn(i18n.RO["bundle.included_h"], self.req("GET", f"/t/{o['order_id']}").text)
        self.pay(r)
        self.assertEqual(len(self.req("GET", f"/api/orders/{o['order_id']}/vouchers").json()["vouchers"]), 1)

    def test_a_refund_voids_the_vouchers_on_the_page(self):
        shirt = self.make_item()
        b = self.make_bundle(shirt, perks=[{"label_ro": "Băutură", "label_en": "Drink", "qty": 1, "station_kind": "bar"}])
        o = self.pay(self.buy(self.std, self.lines_for(b, shirt)))
        self.engine.void_order(self.vid, o["order_id"])
        v = self.req("GET", f"/api/orders/{o['order_id']}/vouchers").json()
        self.assertEqual(v["vouchers"], [], "a refunded order is no longer paid")
        stock = {x["label"]: x["stock"] for x in self.req("GET", f"/api/merch/items/{shirt['id']}", headers=self.h).json()["variants"]}
        self.assertEqual(stock["M"], 3, "the unredeemed shirt is back")

    def test_checkout_errors_are_real_sentences_in_both_languages(self):
        shirt = self.make_item()
        b = self.make_bundle(shirt, max_per_order=2)
        sold_out = self.lines_for(b, shirt, "L")
        too_many = self.lines_for(b, shirt, "S", 3)
        no_choice = [{"kind": "bundle", "bundle_id": b["id"], "qty": 1, "choices": {}}]
        for lines, status, error, key in ((sold_out, 409, "sold_out", "bundle.err_variant_sold_out"),
                                          (too_many, 400, "bad_input", "bundle.err_max_per_order"),
                                          (no_choice, 400, "bad_input", "bundle.err_choose")):
            for lang, table in (("ro", i18n.RO), ("en", i18n.EN)):
                with self.subTest(key=key, lang=lang):
                    r = self.buy(self.std, lines, qs=f"?lang={lang}")
                    self.assertEqual((r.status, r.json()["error"]), (status, error), r.text)
                    j = r.json()
                    self.assertNotIn("{", j["message"])
                    self.assertTrue(j["message"].startswith(table[key].split("{")[0]), j["message"])
                    needle = {"bundle.err_max_per_order": {"ro": "Bilet + tricou", "en": "Ticket + T-shirt"}}.get(key, {}).get(lang, "Tricou")
                    self.assertIn(needle, j["message"], "the message names what ran out")

    def test_the_replay_of_a_checkout_returns_the_same_order(self):
        shirt = self.make_item()
        b = self.make_bundle(shirt)
        lines = self.lines_for(b, shirt)
        a = self.buy(self.std, lines, idem="replay-key-0001", email="same@example.ro").json()
        again = self.buy(self.std, lines, idem="replay-key-0001", email="same@example.ro").json()
        self.assertEqual(a["order_id"], again["order_id"])
        stock = [v["stock"] for v in self.req("GET", f"/api/merch/items/{shirt['id']}", headers=self.h).json()["variants"]]
        self.assertEqual(stock, [5, 2, 0])
        other = self.buy(self.std, self.lines_for(b, shirt, "S"), idem="replay-key-0001", email="same@example.ro")
        self.assertEqual((other.status, other.json()["error"]), (400, "bad_input"), "the same key with other lines")
        plain = self.req("POST", "/api/checkout", body={"event_id": self.std["id"], "email": "same@example.ro", "qty": 1,
                                                        "idempotency_key": "replay-key-0001", **API_BUYER})
        self.assertEqual(plain.status, 400, "the same key without lines")

    def test_a_checkout_without_lines_is_the_old_checkout(self):
        r = self.checkout(self.std, 2)
        self.assertEqual(r.status, 200, r.text)
        self.assertNotIn("lines", r.json())
        self.assertEqual(r.json()["qty"], 2)

    def test_an_order_needs_a_ticket_and_the_body_must_be_valid(self):
        shirt = self.make_item(addon=True)
        v = shirt["variants"][0]["id"]
        only_merch = [{"kind": "addon", "item_id": shirt["id"], "variant_id": v, "qty": 1}]
        r = self.buy(self.std, only_merch, qty=0, qs="?lang=en")
        self.assertEqual((r.status, r.json()["message"].startswith("An order must have between 1 and 10")), (400, True), r.text)
        self.assertEqual(self.buy(self.std, only_merch, qty=1).status, 200)
        for bad in ({"lines": "x"}, {"lines": {}}, {"lines": [], "qty": -1}, {"lines": [], "qty": 11}, {"lines": [], "qty": "1"}):
            body = {"event_id": self.std["id"], "email": "b@example.ro", "idempotency_key": f"bad-key-{uuid_hex()}", "qty": 1,
                    **API_BUYER, **bad}
            self.assertEqual(self.req("POST", "/api/checkout", body=body).status, 400, bad)
        body = {"event_id": self.std["id"], "email": "n@example.ro", "idempotency_key": f"null-key-{uuid_hex()}", "qty": 1,
                "lines": None, **API_BUYER}
        r = self.req("POST", "/api/checkout", body=body)
        self.assertEqual((r.status, "lines" in r.json()), (200, False), "`lines: null` is the same as no lines")

    def test_addons_are_only_the_items_the_venue_offers_that_way(self):
        keep = self.make_item("Nu e extra")
        extra = self.make_item("Extra", addon=True, sizes=(("", None),), option_name_ro="", option_name_en="")
        j = self.req("GET", f"/api/public/events/{self.std['id']}/bundles").json()
        self.assertEqual([a["name"] for a in j["addons"]], ["Extra"])
        self.assertEqual(j["addons"][0]["variants"][0]["left"], None)
        line = lambda i, v: [{"kind": "addon", "item_id": i["id"], "variant_id": i["variants"][0]["id"] if v is None else v, "qty": 1}]  # noqa: E731
        self.assertEqual(self.buy(self.std, line(keep, None), qty=1).status, 409)
        self.assertEqual(self.buy(self.std, line(extra, None), qty=1, email="x@example.ro").status, 200)

    # ------------------------------------------------------------------ the pages
    def test_an_event_without_bundles_keeps_its_page(self):
        page = self.req("GET", f"/e/{self.std['id']}").text
        self.assertEqual(page.count("<script"), 4)
        self.assertNotIn("bundles.js", page)
        self.assertNotIn("bundles.css", page)
        self.assertNotIn('id="bundles"', page)
        self.assertIn('<span id="sum-qty">1</span> &times; 50,00 RON', page)

    def test_an_event_with_bundles_gets_one_stylesheet_one_script_and_a_mount_point(self):
        plain = self.script_srcs(self.req("GET", f"/e/{self.std['id']}").text)
        self.make_bundle()
        page = self.req("GET", f"/e/{self.std['id']}?lang=en").text
        self.assertEqual(self.script_srcs(page), plain + ["/static/bundles.js", "/static/age.js"],
                         "two scripts more (the picker, then the age confirmation), and they come last")
        self.assertEqual(page.count("<script"), len(plain) + 2, "no inline script")
        self.assertIn('<link rel="stylesheet" href="/static/bundles.css">', page)
        self.assertIn('id="bundles"', page)
        self.assertIn(f'data-url="/api/public/events/{self.std["id"]}/bundles"', page)
        self.assertIn(i18n.EN["bundle.pick_h"], page)
        self.assertLess(page.index('id="qty"'), page.index('id="bundles"'), "under the tickets")
        self.assertLess(page.index('id="bundles"'), page.index('id="name"'), "before the buyer's details")
        self.assertIn('id="sum-total"', page)
        self.assertNotRegex(page, r"<script>[^<]")
        self.assertNotIn(' style="', page)

    def test_a_free_event_with_a_bundle_still_shows_the_summary(self):
        free = self.event(self.key, price=0)
        before = self.req("GET", f"/e/{free['id']}").text
        self.assertNotIn('id="sum-total"', before)
        self.make_bundle()
        after = self.req("GET", f"/e/{free['id']}").text
        self.assertIn('id="sum-total"', after)
        self.assertIn('data-free="1"', after)

    def test_the_settings_page(self):
        r = self.req("GET", "/settings?lang=en")
        self.assertEqual(r.status, 200)
        t = r.text
        self.assertEqual(self.script_srcs(t), ["/static/i18n.js", "/static/common.js", "/static/bundles.js", "/static/settings.js",
                                               "/static/configurator.js"])
        self.assertIn('href="/static/bundles.css"', t)
        for k in ("bundle.tab_items", "bundle.tab_bundles", "bundle.tab_stations"):
            self.assertIn(i18n.EN[k], t)
        for ident in ("panel-items", "panel-bundles", "panel-stations", 'role="tablist"', 'role="tabpanel"'):
            self.assertIn(ident, t)
        self.assertIn("noindex", t)
        self.assertEqual(r.headers["cache-control"], "no-store")
        self.assertNotRegex(t, r"<script>[^<]")

    def test_the_header_links_to_settings_on_every_page(self):
        for path in ("/", "/dashboard", "/start", f"/e/{self.std['id']}"):
            for lang in ("ro", "en"):
                t = self.req("GET", f"{path}?lang={lang}").text
                self.assertIn(f'<a href="/settings">{i18n.tr(lang, "ui.nav_settings")}</a>', t, path)
        self.assertLess(self.req("GET", "/").text.index('href="/dashboard"'), self.req("GET", "/").text.index('href="/settings"'))

    def test_the_dashboard_loads_the_pack_list_script_after_the_others(self):
        d = self.req("GET", "/dashboard").text
        self.assertLess(d.index("dashboard.js"), d.index("imagemgr.js"))
        self.assertLess(d.index("imagemgr.js"), d.index("bundlesdash.js"))
        self.assertIn("KV.bundlesDash.mount", (STATIC / "dashboard.js").read_text(encoding="utf-8"))


class Escaping(BundleApiBase):
    """Names and labels that are markup must never reach a page as markup."""

    EVIL = '<script>alert(1)</script>"\'<img src=x onerror=alert(2)>'

    def test_names_labels_and_perks_are_escaped_on_the_ticket_page(self):
        item = self.make_item(name=self.EVIL, name_en=self.EVIL, sizes=((self.EVIL, 5),))
        b = self.make_bundle(item, name_ro=self.EVIL, name_en=self.EVIL,
                             perks=[{"label_ro": self.EVIL, "label_en": self.EVIL, "qty": 1, "station_kind": "bar"}])
        lines = [{"kind": "bundle", "bundle_id": b["id"], "qty": 1, "choices": {b["items"][0]["id"]: item["variants"][0]["id"]}}]
        o = self.pay(self.buy(self.std, lines))
        for lang in ("ro", "en"):
            page = self.req("GET", f"/t/{o['order_id']}?lang={lang}").text
            self.assertNotIn("<script>alert", page)
            self.assertNotIn("<img src=x", page)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
            self.assertNotRegex(page, r"<script>[^<]")

    def test_the_event_page_carries_no_catalogue_text_at_all(self):
        item = self.make_item(name=self.EVIL, name_en=self.EVIL)
        self.make_bundle(item, name_ro=self.EVIL, name_en=self.EVIL)
        page = self.req("GET", f"/e/{self.std['id']}").text
        self.assertNotIn("alert(1)", page, "bundle names travel as JSON and are drawn as text by bundles.js")
        r = self.req("GET", f"/api/public/events/{self.std['id']}/bundles")
        self.assertTrue(r.headers["content-type"].startswith("application/json"))
        self.assertEqual(r.json()["bundles"][0]["name"], self.EVIL)

    def test_the_browser_scripts_never_build_markup_from_text(self):
        for name in ("bundles.js", "settings.js", "bundlesdash.js", "configurator.js"):
            src = (STATIC / name).read_text(encoding="utf-8")
            for bad in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function", "setAttribute('style'"):
                self.assertNotIn(bad, src, f"{name}: {bad}")
        css = (STATIC / "bundles.css").read_text(encoding="utf-8")
        self.assertNotRegex(css, r"#[0-9a-fA-F]{3,8}\b", "no colour literal: tokens only")
        self.assertNotIn("@import", css)

    def test_a_perk_label_with_markup_is_stored_as_text(self):
        b = self.make_bundle(perks=[{"label_ro": self.EVIL, "label_en": "x", "qty": 1, "station_kind": "bar"}])
        self.assertEqual(b["perks"][0]["label_ro"], self.EVIL)
        self.assertEqual(b["perks"][0]["station_kind"], "bar")


class PosSharedStock(BundleApiBase):
    """The door POS sells the same merch variants and takes them from the SAME stock row as the online shop."""

    def setUp(self):
        super().setUp()
        r = self.req("POST", "/api/pos/devices", headers=self.h, body={"name": "Casa 1"})
        self.assertEqual(r.status, 201, r.text)
        login = self.req("POST", "/api/pos/login", body={"venue_id": self.vid, "device_code": r.json()["code"]})
        self.assertEqual(login.status, 200, login.text)
        self.pos = {"Authorization": f"Bearer {login.json()['session']}"}
        self.shirt = self.make_item(sizes=(("S", 5), ("M", 1), ("L", 0)), price_bani=4000)
        self.pack = self.make_bundle(self.shirt)
        self.m = next(v["id"] for v in self.shirt["variants"] if v["label"] == "M")

    def stock(self, label="M"):
        v = self.req("GET", f"/api/merch/items/{self.shirt['id']}", headers=self.h).json()["variants"]
        return next(x["stock"] for x in v if x["label"] == label)

    def pos_sale(self, variant_id, qty=1, idem=None, **kw):
        return self.req("POST", "/api/pos/sales", headers=self.pos, ip=kw.pop("ip", "10.9.0.1"), body={
            "idempotency_key": idem or f"pos-key-{uuid_hex()}", "method": "card", "tickets": [],
            "items": [{"item_id": variant_id, "qty": qty}]})

    def test_the_catalog_lists_the_variants_with_their_stock(self):
        cat = self.req("GET", "/api/pos/catalog", headers=self.pos).json()["items"]
        got = {i["name"]: i for i in cat}
        self.assertEqual(set(got), {"Tricou (S)", "Tricou (M)", "Tricou (L)"})
        self.assertEqual((got["Tricou (M)"]["stock"], got["Tricou (M)"]["category"], got["Tricou (M)"]["price_bani"],
                          got["Tricou (M)"]["vat_rate_bps"]), (1, "merch", 4000, 1900))
        self.assertEqual(got["Tricou (L)"]["stock"], 0)
        self.assertEqual(got["Tricou (M)"]["id"], self.m)
        for k in ("id", "name", "category", "price_bani", "vat_rate_bps", "stock"):
            self.assertIn(k, got["Tricou (S)"])

    def test_concessions_stay_concessions_and_everything_else_is_merch(self):
        self.make_item("Popcorn", category="concession", sizes=(("", None),), option_name_ro="", option_name_en="")
        self.make_item("Caiet", category="stationery", sizes=(("", None),), option_name_ro="", option_name_en="")
        cat = {i["name"]: i["category"] for i in self.req("GET", "/api/pos/catalog", headers=self.pos).json()["items"]}
        self.assertEqual((cat["Popcorn"], cat["Caiet"]), ("concession", "merch"))

    def test_a_pos_sale_takes_the_shared_stock_and_an_online_order_sees_it(self):
        r = self.pos_sale(self.m)
        self.assertEqual(r.status, 201, r.text)
        sale = r.json()["sale"]
        self.assertEqual((sale["total_bani"], sale["lines"][0]["name"], sale["lines"][0]["category"]), (4000, "Tricou (M)", "merch"))
        self.assertEqual(self.stock("M"), 0, "the online stock is the same row")
        r = self.buy(self.std, self.lines_for(self.pack, self.shirt, "M"))
        self.assertEqual((r.status, r.json()["error"]), (409, "sold_out"), "online: the last M went at the door")
        cat = {i["name"]: i["stock"] for i in self.req("GET", "/api/pos/catalog", headers=self.pos).json()["items"]}
        self.assertEqual(cat["Tricou (M)"], 0)

    def test_an_online_hold_takes_what_the_door_could_have_sold(self):
        self.pay(self.buy(self.std, self.lines_for(self.pack, self.shirt, "M")))
        r = self.pos_sale(self.m)
        self.assertEqual((r.status, r.json()["error"]), (409, "out_of_stock"))
        self.assertEqual(self.stock("M"), 0)

    def test_a_refund_at_the_pos_puts_the_variant_back(self):
        r = self.pos_sale(self.m).json()
        self.assertEqual(self.stock("M"), 0)
        ref = self.req("POST", f"/api/pos/sales/{r['sale']['id']}/refund", headers=self.h, body={})
        self.assertEqual((ref.status, ref.json()["sale"]["status"]), (200, "refunded"))
        self.assertEqual(self.stock("M"), 1)
        self.req("POST", f"/api/pos/sales/{r['sale']['id']}/refund", headers=self.h, body={})
        self.assertEqual(self.stock("M"), 1, "repeating a refund does not add stock twice")

    def test_a_sale_that_fails_gives_everything_back(self):
        r = self.req("POST", "/api/pos/sales", headers=self.pos, body={
            "idempotency_key": f"pos-key-{uuid_hex()}", "method": "card", "tickets": [],
            "items": [{"item_id": next(v["id"] for v in self.shirt["variants"] if v["label"] == "S"), "qty": 2},
                      {"item_id": self.m, "qty": 2}]})
        self.assertEqual((r.status, r.json()["error"]), (409, "out_of_stock"))
        self.assertEqual((self.stock("S"), self.stock("M")), (5, 1), "the first line was not kept")
        card_declined = self.req("POST", "/api/pos/sales", headers=self.pos, body={
            "idempotency_key": f"pos-key-{uuid_hex()}", "method": "card", "test_card": "decline", "tickets": [],
            "items": [{"item_id": self.m, "qty": 1}]})
        self.assertEqual(card_declined.status, 402)
        self.assertEqual(self.stock("M"), 1, "a declined card releases the variant")

    def test_the_pos_never_sells_another_venues_or_an_inactive_variant(self):
        other_item = self.make_item("Alt", h=self.oh)
        theirs = other_item["variants"][0]["id"]
        self.assertEqual(self.pos_sale(theirs).status, 404)
        self.req("DELETE", f"/api/merch/variants/{self.m}", headers=self.h)
        self.assertEqual(self.pos_sale(self.m).status, 404)
        self.req("PATCH", f"/api/merch/items/{self.shirt['id']}", headers=self.h, body={"active": False})
        s_id = next(v["id"] for v in self.shirt["variants"] if v["label"] == "S")
        self.assertEqual(self.pos_sale(s_id).status, 404)
        names = [i["name"] for i in self.req("GET", "/api/pos/catalog", headers=self.pos).json()["items"]]
        self.assertFalse([n for n in names if n.startswith("Tricou")])

    def test_unlimited_variants_sell_without_a_stock_to_run_out(self):
        free = self.make_item("Poster", sizes=(("", None),), option_name_ro="", option_name_en="", price_bani=500)
        vid = free["variants"][0]["id"]
        for _ in range(3):
            self.assertEqual(self.pos_sale(vid, 5).status, 201)
        self.assertIsNone(self.req("GET", f"/api/merch/items/{free['id']}", headers=self.h).json()["variants"][0]["stock"])

    def test_the_shift_report_counts_the_variants(self):
        self.pos_sale(next(v["id"] for v in self.shirt["variants"] if v["label"] == "S"), 2)
        shift = self.req("GET", "/api/pos/shift", headers=self.pos).json()
        self.assertEqual(shift["by_category"]["merch"], {"units": 2, "total_bani": 8000})
        self.assertEqual([(i["name"], i["qty"]) for i in shift["items"]], [("Tricou (S)", 2)])
        self.assertEqual(shift["by_vat_rate"][0]["vat_rate_bps"], 1900)

    def test_pos_and_online_race_for_the_last_shirt(self):
        results, barrier = [], threading.Barrier(10)

        def pos_worker(i):
            barrier.wait()
            try:
                results.append(("pos", self.pos_sale(self.m, ip=f"10.9.1.{i}").status))
            finally:
                self.app._pos_ext.close()
                self.engine.close()

        def web_worker(i):
            barrier.wait()
            try:
                r = self.req("POST", "/api/checkout", ip=f"10.9.2.{i}", body={
                    "event_id": self.std["id"], "email": f"w{i}@example.ro", "qty": 0, "idempotency_key": f"web-key-{i:04d}",
                    "lines": self.lines_for(self.pack, self.shirt, "M"), **API_BUYER})
                results.append(("web", r.status))
            finally:
                self.app._bundles_ext.close()
                self.engine.close()

        threads = [threading.Thread(target=pos_worker, args=(i,)) for i in range(5)] + \
                  [threading.Thread(target=web_worker, args=(i,)) for i in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        wins = [r for r in results if r[1] in (200, 201)]
        self.assertEqual(len(wins), 1, results)
        self.assertEqual(self.stock("M"), 0)


class Texts(unittest.TestCase):
    PREFIXES = ("bundle.", "station.")

    def keys(self, table):
        return {k for k in table if k.startswith(self.PREFIXES)}

    def test_romanian_and_english_have_the_same_keys_and_placeholders(self):
        self.assertEqual(self.keys(i18n.RO), self.keys(i18n.EN))
        self.assertGreater(len(self.keys(i18n.RO)), 150)
        for k in self.keys(i18n.RO):
            self.assertEqual(sorted(re.findall(r"\{(\w+)\}", i18n.RO[k])), sorted(re.findall(r"\{(\w+)\}", i18n.EN[k])), k)
            self.assertTrue(i18n.RO[k].strip() and i18n.EN[k].strip(), k)
        self.assertEqual(i18n.missing_keys(), {"ro_only": [], "en_only": []})

    def test_every_key_the_code_uses_exists(self):
        src = ""
        for rel in ("kronvenue/ext_bundles.py", "kronvenue/bundles_core.py", "kronvenue/ext_stations.py",
                    "kronvenue/web/static/bundles.js", "kronvenue/web/static/settings.js", "kronvenue/web/static/event.js",
                    "kronvenue/web/static/bundlesdash.js", "kronvenue/web/station/station.js", "kronvenue/pages.py",
                    "kronvenue/web/static/configurator.js"):
            if (ROOT / rel).exists():
                src += (ROOT / rel).read_text(encoding="utf-8")
        used = set(re.findall(r"""['"]((?:bundle|station)\.[a-z_0-9-]+)['"]""", src))
        families = ("bundle.cat_", "bundle.res_", "bundle.s_kind_", "bundle.s_perk_at_", "bundle.state_", "bundle.where_",
                    "bundle.js_group_", "bundle.kind_", "bundle.c_type_")
        for k in used - set(families):
            self.assertIn(k, i18n.RO, k)
        for fam, members in (("bundle.cat_", ("merch", "stationery", "media", "concession", "other")),
                             ("bundle.res_", ("accepted", "already_redeemed", "forged", "wrong_station", "void", "event_over")),
                             ("bundle.s_kind_", ("bar", "merch", "door-merch")), ("bundle.s_perk_at_", ("bar", "merch", "other")),
                             ("bundle.state_", ("redeemed", "void")), ("bundle.where_", ("bar", "merch", "other")),
                             ("bundle.js_group_", ("family", "ticket_food", "ticket_merch", "food", "custom")),
                             ("bundle.kind_", ("family", "ticket_food", "ticket_merch", "food", "custom")),
                             ("bundle.c_type_", ("family", "ticket_food", "ticket_merch", "food"))):
            for m in members:
                self.assertIn(fam + m, i18n.RO, fam + m)
        for key in i18n.RO:
            if key.startswith("bundle.") and not key.startswith(families):
                self.assertIn(key, used | {"bundle.dash_item_line"}, f"{key} is dead")

    def test_the_browser_table_has_them(self):
        js = i18n.script_js()
        self.assertIn("bundle.js_left_in", js)
        self.assertIn("Mai sunt doar {n} la {label}.", js)
        self.assertIn("Only {n} left in {label}.", js)

    def test_the_templates_name_every_item_in_both_languages(self):
        from kronvenue import bundles_text
        for tpl in bundles_text.TEMPLATES:
            for field in ("name_ro", "name_en", "desc_ro", "desc_en"):
                self.assertTrue(tpl[field].strip(), (tpl["key"], field))
            for it in tpl["items"]:
                self.assertTrue(it["name_ro"] and it["name_en"])
            for link in tpl["links"]:
                self.assertLess(link["item"], len(tpl["items"]))
            self.assertIn(tpl["bundle"]["kind"], bundles_core.KINDS)
        self.assertEqual([t["key"] for t in bundles_text.TEMPLATES],
                         ["food_preorder", "popcorn_drink", "tshirt", "vinyl", "stationery", "dance_drink", "family"])


class Migration(unittest.TestCase):
    def test_the_postgres_migration_names_every_table(self):
        sql = ((ROOT / "migrations" / "005_bundles.sql").read_text(encoding="utf-8")
               + (ROOT / "migrations" / "006_food_orders.sql").read_text(encoding="utf-8")
               + (ROOT / "migrations" / "007_age_check.sql").read_text(encoding="utf-8"))
        import sqlite3
        c = sqlite3.connect(":memory:")
        c.executescript("CREATE TABLE venues (id TEXT PRIMARY KEY); CREATE TABLE events (id TEXT PRIMARY KEY); "
                        "CREATE TABLE orders (id TEXT PRIMARY KEY);")
        bundles_core.ensure_schema(c)
        from kronvenue import ext_stations
        ext_stations.ensure_schema(c)
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'")} - {"venues", "events", "orders", "sqlite_sequence"}
        self.assertEqual(len(tables), 14, "13 for bundles, merch and stations, and age_confirmations")
        for t in tables:
            self.assertRegex(sql, rf"CREATE TABLE IF NOT EXISTS {t}\b", t)


if __name__ == "__main__":
    unittest.main()
