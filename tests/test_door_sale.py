"""Door (POS) sales carry no online buyer fee, so the dashboard's buyer-fee total stays true."""
import unittest

from tests.qa_support import EngineCase


class DoorSaleFee(EngineCase):
    def test_door_sale_has_no_buyer_fee_and_online_sale_does(self):
        vid = self.venue()
        ev = self.event(vid, capacity=100, price=3000)
        eid = ev["event_id"]

        online = self.eng.reserve(eid, "online@example.ro", 2, "k-online")
        self.assertEqual(online["buyer_fee_bani"], 240)
        self.assertEqual(online["total_bani"], 6240)

        door = self.eng.reserve(eid, "door@example.ro", 2, "k-door", door_sale=True)
        self.assertEqual(door["buyer_fee_bani"], 0)
        self.assertEqual(door["subtotal_bani"], 6000)
        self.assertEqual(door["total_bani"], 6000)

        self.eng.confirm_paid("psp-online", online["order_id"], "ref-1")
        self.eng.confirm_paid("psp-door", door["order_id"], "ref-2")
        row = self.eng.venue_dashboard(vid)["events"][0]
        self.assertEqual(row["buyer_fees_bani"], 240)  # only the online order paid a fee


if __name__ == "__main__":
    unittest.main()
