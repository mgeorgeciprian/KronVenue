import unittest
from unittest import mock

from kronvenue import pricing as p


class MonthStatement(unittest.TestCase):
    """Worked examples with a 30 RON ticket: 2% commission, no fee per event (since 2026-11-27)."""

    def total(self, tickets, capacities):
        flat, com = p.month_statement(tickets, capacities, 3000)
        return flat + com

    def test_small_venue(self):
        # 4 events, no flat fee + 240 tickets at 2% (0.60 RON each)
        self.assertEqual(self.total(240, [100] * 4), 14_400)

    def test_medium_venue(self):
        # 8 events + 800 tickets at 2%: no volume bands any more
        self.assertEqual(self.total(800, [100] * 8), 48_000)

    def test_big_venue(self):
        # 12 events of 200 seats: still no flat fee
        self.assertEqual(self.total(1800, [200] * 12), 108_000)

    def test_no_flat_fee_after_the_trial(self):
        self.assertFalse(p.has_flat_fee())
        self.assertEqual(p.flat_fee(150), 0)
        self.assertEqual(p.flat_fee(151), 0)

    def test_flat_fee_mechanism_still_works_when_set(self):
        with mock.patch.multiple(p, FLAT_FEE_SMALL_BANI=5_000, FLAT_FEE_BIG_BANI=10_000):
            self.assertTrue(p.has_flat_fee())
            self.assertEqual(p.flat_fee(p.BIG_EVENT_MIN_CAPACITY), 5_000)
            self.assertEqual(p.flat_fee(p.BIG_EVENT_MIN_CAPACITY + 1), 10_000)
            self.assertEqual(self.total(240, [100] * 4), 20_000 + 14_400)
            self.assertEqual(self.total(1800, [200] * 12), 120_000 + 108_000)


class Commission(unittest.TestCase):
    def test_two_percent_on_every_ticket(self):
        self.assertEqual(p.commission(0, 1, 3000), 60)
        self.assertEqual(p.commission(300, 1, 3000), 60)    # no volume band
        self.assertEqual(p.commission(3000, 1, 3000), 60)
        self.assertEqual(p.commission(0, 4, 5000), 400)

    def test_minimum_and_cap(self):
        self.assertEqual(p.commission(0, 1, 500), 30)   # 5 RON ticket: 2% = 10 bani, the 0.30 RON minimum applies
        self.assertEqual(p.commission(0, 1, 20), 20)    # never more than the ticket costs
        self.assertEqual(p.commission(0, 5, 0), 0)      # free tickets

    def test_bands_stay_marginal_when_added(self):
        bands = (p.Band(300, 300, 40), p.Band(10**12, 250, 35))
        with mock.patch.object(p, "BANDS", bands):
            self.assertEqual(p.commission(299, 1, 3000), 90)   # ticket 300: 3%
            self.assertEqual(p.commission(300, 1, 3000), 75)   # ticket 301: 2.5%
            self.assertEqual(p.commission(299, 2, 3000), 165)  # order straddling the edge


class BuyerFee(unittest.TestCase):
    def test_single_ticket(self):
        q = p.quote_order(3000, 1)
        self.assertEqual((q.buyer_fee, q.total), (180, 3180))

    def test_fixed_part_paid_once_per_order(self):
        self.assertEqual(p.quote_order(3000, 4).buyer_fee, 240 + 120)

    def test_free_order_costs_nothing(self):
        self.assertEqual(p.quote_order(0, 3).total, 0)


if __name__ == "__main__":
    unittest.main()
