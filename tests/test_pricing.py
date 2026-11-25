import unittest

from kronvenue import pricing as p


class MonthStatement(unittest.TestCase):
    """Worked examples from the blueprint page: a 30 RON ticket."""

    def total(self, tickets, capacities):
        flat, com = p.month_statement(tickets, capacities, 3000)
        return flat + com

    def test_small_venue(self):
        # 4 small events (50 RON each) + 240 tickets at 3% = 200 + 216
        self.assertEqual(self.total(240, [100] * 4), 41_600)

    def test_medium_venue(self):
        # 8 small events + 300 at 3% and 500 at 2.5% = 400 + 270 + 375
        self.assertEqual(self.total(800, [100] * 8), 104_500)

    def test_big_events_pay_double_flat_fee(self):
        self.assertEqual(p.flat_fee(150), 5_000)
        self.assertEqual(p.flat_fee(151), 10_000)
        self.assertEqual(self.total(1800, [200] * 12), 120_000 + 127_500)


class Commission(unittest.TestCase):
    def test_bands_are_marginal(self):
        self.assertEqual(p.commission(299, 1, 3000), 90)   # ticket 300: 3%
        self.assertEqual(p.commission(300, 1, 3000), 75)   # ticket 301: 2.5%
        self.assertEqual(p.commission(299, 2, 3000), 165)  # order straddling the edge

    def test_minimum_and_cap(self):
        self.assertEqual(p.commission(0, 1, 500), 40)   # 5 RON ticket: 3% = 15 bani, minimum applies
        self.assertEqual(p.commission(0, 1, 30), 30)    # never more than the ticket costs
        self.assertEqual(p.commission(0, 5, 0), 0)      # free tickets

    def test_top_band(self):
        self.assertEqual(p.commission(3000, 1, 3000), 45)  # ticket 3001: 1.5%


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
