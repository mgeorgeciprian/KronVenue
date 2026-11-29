"""Paying for tickets with member points (kronvenue/members.py, price_rules.plan, ext_prices, ext_pos): the venue sets what
100 points are worth; a verified member pays part or all of the tickets with points online and at the door till. Points
are held when the order is made, spent when it is paid, given back when it ends unpaid, returned on a refund; online the
card part never drops below Stripe's 2.00 RON minimum; the fee and the commission follow what is really paid; the till's
price quote matches its sale, and a sale whose total changed takes nothing."""
import os
import sys
import unittest
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_members import MemberCase  # noqa: E402
from kronvenue import i18n, members, price_rules  # noqa: E402


class PointsCase(MemberCase):
    """Gold member Ana (15% off, member price on at most 2 tickets per event); adult 4400 -> 3740, child 1500 -> 1275."""

    def setUp(self):
        super().setUp()
        self.vid = self.engine.get_event(self.ev["id"])["venue_id"]

    def program(self, **kw):
        r = self.req("PUT", "/api/members/program", headers=self.h, body=kw)
        self.assertEqual(r.status, 200, r.text)
        return r.json()

    def set_points(self, n, member=None):
        self.app._members_ext.conn().execute("UPDATE members SET points = ? WHERE id = ?", (n, (member or self.m)["id"]))

    def points(self, member=None):
        return self.req("GET", f"/api/members/{(member or self.m)['id']}", headers=self.h).json()["points"]

    def spend(self, order_id):
        return members.spend_of(self.app._members_ext.conn(), order_id)

    def quote(self, cats, tok, **extra):
        return self.req("POST", f"/api/public/events/{self.ev['id']}/price-quote",
                        body={"categories": cats, "member_token": tok, **extra})


class Rules(unittest.TestCase):
    def test_the_discount_and_the_card_minimum(self):
        self.assertEqual(price_rules.points_discount(3740, 1000, 100, door=False), 1000)
        self.assertEqual(price_rules.points_discount(3740, 99999, 100, door=False), 3740, "all of it: a free order")
        # 3700 bani of points would leave 40 to pay by card (161 with the fee): the points pay less, leaving 78 (200 in all)
        self.assertEqual(price_rules.points_discount(3740, 3700, 100, door=False), 3662)
        self.assertEqual(price_rules.points_discount(3740, 3700, 100, door=True), 3700, "no minimum at the door")
        self.assertEqual(price_rules.points_discount(150, 100, 100, door=False), 72, "1.50 lei: the card part stays 0.78")
        self.assertEqual(price_rules.points_discount(70, 50, 100, door=False), 0, "under the minimum anyway: no points")
        self.assertEqual(price_rules.points_discount(70, 100, 100, door=False), 70, "unless they pay all of it")
        self.assertEqual(price_rules.points_discount(3740, 1000, 0, door=False), 0)
        self.assertEqual(price_rules.spread_discount([1500, 3740, 3740], 4000), [1500, 0, 3480], "dearest first")
        self.assertEqual(members.points_for(50, 500), 1000)
        self.assertEqual(members.points_for(150, 10), 7, "rounded up: never a free ban")


class Online(PointsCase):
    def setUp(self):
        super().setUp()
        self.program(points_value_bani=100)                   # 100 points = 1 leu: one point is one ban
        self.set_points(1000)

    def test_verify_and_quote_show_the_points(self):
        cid = self.start().json()["challenge_id"]
        v = self.verify(cid, self.outbox_code(cid)).json()
        self.assertEqual((v["points"], v["points_value_bani"]), (1000, 100))
        tok = v["member_token"]
        q = self.quote(["adult"], tok).json()
        self.assertEqual(q["points"], {"balance": 1000, "value_bani": 100, "used": 0, "bani": 0}, "not asked: not used")
        q = self.quote(["adult"], tok, use_points=True).json()
        self.assertEqual(q["points"], {"balance": 1000, "value_bani": 100, "used": 1000, "bani": 1000})
        self.assertEqual((q["tickets"][0]["price_bani"], q["tickets"][0]["points_bani"]), (2740, 1000))
        self.assertEqual((q["subtotal_bani"], q["buyer_fee_bani"], q["total_bani"]), (2740, 175, 2915))
        self.assertEqual(self.points(), 1000, "a quote holds nothing")

    def test_points_pay_part_held_then_spent_and_returned_on_a_refund(self):
        tok = self.token()
        r = self.buy(self.ev, ["adult"], member_token=tok, use_points=True)
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual(r.json()["points"], {"used": 1000, "bani": 1000, "status": "held"})
        self.assertEqual(self.points(), 0, "held at once: the same points cannot pay twice")
        o = self.pay(r)
        self.assertEqual((o["subtotal_bani"], o["buyer_fee_bani"], o["total_bani"]), (2740, 175, 2915))
        self.assertEqual(price_rules.PriceCore.commission_prices(self.app._members_ext.conn(), o["id"]), [2740],
                         "the commission is worked out on what is really paid")
        self.assertEqual(self.spend(o["id"])["status"], "spent")
        self.assertEqual(self.points(), 27, "points are earned on the 27.40 lei really paid")
        m = self.req("GET", f"/api/members/{self.m['id']}", headers=self.h).json()
        self.assertEqual([x["kind"] for x in m["history"]], ["earn"], "spending is not in the tier progress")
        self.engine.void_order(self.vid, o["id"])
        self.engine.void_order(self.vid, o["id"])                      # a second refund changes nothing
        self.assertEqual(self.spend(o["id"])["status"], "returned")
        self.assertEqual(self.points(), 1000, "the earned points go, the spent points come back")

    def test_points_that_cover_everything_make_a_free_order(self):
        self.set_points(5000)
        tok = self.token()
        r = self.buy(self.ev, ["child"], member_token=tok, use_points=True)
        self.assertEqual((r.status, r.json()["status"]), (200, "paid"), r.text)
        o = self.engine.get_order(r.json()["order_id"])
        self.assertEqual((o["subtotal_bani"], o["total_bani"], o["commission_bani"]), (0, 0, 0))
        self.assertEqual((self.spend(o["id"])["points"], self.spend(o["id"])["status"]), (1275, "spent"))
        self.assertEqual(self.points(), 3725)

    def test_online_the_card_part_stays_at_least_two_lei(self):
        self.set_points(3700)
        tok = self.token()
        q = self.quote(["adult"], tok, use_points=True).json()
        self.assertEqual((q["points"]["used"], q["subtotal_bani"], q["total_bani"]), (3662, 78, 200))
        o = self.pay(self.buy(self.ev, ["adult"], member_token=tok, use_points=True))
        self.assertEqual(o["total_bani"], 200)
        self.assertEqual(self.points(), 3700 - 3662 + 0)          # 78 bani paid: no whole leu, no points earned

    def test_a_value_below_a_ban_per_point_rounds_the_points_up(self):
        self.program(points_value_bani=50)                         # 100 points = 50 bani
        self.set_points(1001)
        tok = self.token()
        o = self.pay(self.buy(self.ev, ["adult"], member_token=tok, use_points=True))
        self.assertEqual((o["subtotal_bani"], self.spend(o["id"])["points"]), (3740 - 500, 1000))

    def test_points_come_back_when_the_order_ends_unpaid_and_go_again_on_a_late_payment(self):
        tok = self.token()
        r = self.buy(self.ev, ["adult"], member_token=tok, use_points=True)
        self.engine.cancel_order(r.json()["order_id"])
        self.assertEqual((self.points(), self.spend(r.json()["order_id"])["status"]), (1000, "released"))
        r = self.buy(self.ev, ["adult"], member_token=tok, use_points=True, email="late@example.ro")
        self.assertEqual(self.points(), 0)
        self.clock.t += 601
        self.engine.expire_holds()
        self.assertEqual(self.points(), 1000, "the hold ran out: the points are the member's again")
        o = self.pay(r)                                             # the payment arrives after all: the lower price was paid
        self.assertEqual((o["status"], self.spend(o["id"])["status"]), ("paid", "spent"))
        self.assertEqual(self.points(), 27)

    def test_refusals(self):
        tok = self.token()
        r = self.buy(self.ev, ["adult"], use_points=True)
        self.assertEqual((r.status, r.json()["message"]), (400, i18n.RO["price.err_points_member"]))
        r = self.buy(self.ev, ["adult"], member_token=tok, use_points="yes")
        self.assertEqual(r.status, 400)
        self.program(points_value_bani=0)
        r = self.buy(self.ev, ["adult"], member_token=tok, use_points=True)
        self.assertEqual((r.status, r.json()["message"]), (400, i18n.RO["price.err_points_off"]))
        self.assertEqual(self.points(), 1000, "nothing was held")

    def test_a_replay_must_ask_for_the_points_again(self):
        tok = self.token()
        idem = f"k-{uuid.uuid4()}"
        self.assertEqual(self.buy(self.ev, ["adult"], member_token=tok, use_points=True, idem=idem).status, 200)
        r = self.buy(self.ev, ["adult"], member_token=tok, idem=idem)
        self.assertEqual(r.status, 400, "the same key without the points is another order")
        again = self.buy(self.ev, ["adult"], member_token=tok, use_points=True, idem=idem)
        self.assertEqual(again.status, 200)
        self.assertEqual(self.points(), 0, "the replay held nothing more")

    def test_the_programme_value_is_checked(self):
        self.assertEqual(self.req("GET", "/api/members/program", headers=self.h).json()["points_value_bani"], 100)
        for bad in (-1, 100_001, "5", True):
            r = self.req("PUT", "/api/members/program", headers=self.h, body={"points_value_bani": bad})
            self.assertEqual((r.status, r.json().get("field")), (400, "points_value_bani"), bad)
        self.assertEqual(self.program(points_value_bani=250)["points_value_bani"], 250)


class Door(PointsCase):
    def setUp(self):
        super().setUp()
        self.program(points_value_bani=100)
        self.set_points(1000)
        dev = self.req("POST", "/api/pos/devices", headers=self.h, body={"name": "Casa 1"}).json()
        r = self.req("POST", "/api/pos/login", body={"venue_id": dev["venue_id"], "device_code": dev["code"]})
        self.assertEqual(r.status, 200, r.text)
        self.sh = {"Authorization": "Bearer " + r.json()["session"]}

    def tearDown(self):
        self.app._pos_ext.close()
        super().tearDown()

    def pos_member(self):
        r = self.req("POST", "/api/pos/member/start", headers=self.sh,
                     body={"card_number": "GOLD-0001", "email": "ana@example.ro"})
        self.assertEqual(r.status, 200, r.text)
        cid = r.json()["challenge_id"]
        v = self.req("POST", "/api/pos/member/verify", headers=self.sh, body={"challenge_id": cid, "code": self.outbox_code(cid)})
        self.assertEqual(v.status, 200, v.text)
        return v.json()

    def cart(self, cat="adult", qty=2, **extra):
        return {"tickets": [{"event_id": self.ev["id"], "qty": qty, "category": cat}], "items": [], **extra}

    def sale(self, body):
        return self.req("POST", "/api/pos/sales", headers=self.sh,
                        body={"idempotency_key": f"pos-{uuid.uuid4()}", "method": "card", **body})

    def test_the_till_checks_the_member_and_the_quote_matches_the_sale(self):
        v = self.pos_member()
        self.assertEqual((v["tier"], v["points"], v["points_value_bani"]), ("gold", 1000, 100))
        cat = self.req("GET", "/api/pos/catalog", headers=self.sh).json()
        self.assertEqual(cat["members"]["points"], True)
        body = self.cart(member_token=v["member_token"], use_points=True)
        q = self.req("POST", "/api/pos/quote", headers=self.sh, body=body)
        self.assertEqual(q.status, 200, q.text)
        q = q.json()
        # 2 adults at the member price (7480), 1000 bani of points off, no buyer fee at the door
        self.assertEqual((q["total_bani"], q["lines"][0]["member"], q["points"]["used"]), (6480, 2, 1000))
        self.assertEqual(self.points(), 1000, "a quote holds nothing")
        r = self.sale({**body, "expected_total_bani": q["total_bani"]})
        self.assertEqual(r.status, 201, r.text)
        rc = r.json()["receipt"]
        self.assertEqual((rc["total_bani"], rc["points"]), (6480, {"used": 1000, "bani": 1000}))
        self.assertEqual(self.points(), 64, "spent at the door, and 64 points earned on the 64.80 lei paid")

    def test_a_sale_of_several_orders_is_quoted_like_it_is_sold(self):
        self.set_points(5000)
        v = self.pos_member()
        body = self.cart(qty=12, member_token=v["member_token"], use_points=True)
        q = self.req("POST", "/api/pos/quote", headers=self.sh, body=body).json()
        # first order of 10: 2 member prices (7480) + 8 x 4400 - 5000 of points; second of 2: no member price, no points
        self.assertEqual((q["total_bani"], q["points"]["used"]), (42680 - 5000 + 8800, 5000))
        r = self.sale({**body, "expected_total_bani": q["total_bani"]})
        self.assertEqual((r.status, r.json()["receipt"]["total_bani"]), (201, q["total_bani"]), r.text)

    def test_a_sale_whose_total_changed_takes_nothing(self):
        v = self.pos_member()
        sold = self.engine.get_event(self.ev["id"])["sold"]
        r = self.sale(self.cart(member_token=v["member_token"], use_points=True, expected_total_bani=7480))
        self.assertEqual((r.status, r.json()["error"]), (409, "total_changed"), r.text)
        self.assertEqual(self.engine.get_event(self.ev["id"])["sold"], sold)
        self.assertEqual(self.points(), 1000, "the points the sale held are back")

    def test_points_can_pay_the_whole_ticket_at_the_door(self):
        self.set_points(100_000)
        v = self.pos_member()
        r = self.sale(self.cart(cat="child", qty=1, member_token=v["member_token"], use_points=True))
        self.assertEqual(r.status, 201, r.text)
        rc = r.json()["receipt"]
        self.assertEqual((rc["total_bani"], rc["points"]["used"], len(rc["tickets"])), (0, 1275, 1))
        self.assertEqual(self.points(), 100_000 - 1275)

    def test_a_refunded_till_sale_gives_the_points_back(self):
        v = self.pos_member()
        r = self.sale(self.cart(qty=1, member_token=v["member_token"], use_points=True))
        self.assertEqual(r.status, 201, r.text)
        self.assertEqual(self.points(), 27)
        f = self.req("POST", f"/api/pos/sales/{r.json()['sale']['id']}/refund", headers=self.h)
        self.assertEqual(f.status, 200, f.text)
        self.assertEqual(self.points(), 1000)

    def test_refusals(self):
        r = self.req("POST", "/api/pos/member/start", body={"card_number": "GOLD-0001", "email": "ana@example.ro"})
        self.assertEqual(r.status, 401, "only a signed-in till")
        r = self.req("POST", "/api/pos/quote", headers=self.sh, body=self.cart(use_points=True))
        self.assertEqual((r.status, r.json()["message"]), (400, i18n.RO["price.err_points_member"]))
        r = self.sale(self.cart(member_token="not-a-token"))
        self.assertEqual((r.status, r.json()["error"]), (400, "member_token"))


if __name__ == "__main__":
    unittest.main()
