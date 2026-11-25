"""QA: races between reserve, hold expiry and payment confirmation. The invariant after every round:
events.sold == tickets held or sold (pending + paid orders), issued tickets == paid quantity, sold <= capacity."""
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_support import Clock, Engine, EngineError, MASTER, STARTS  # noqa: E402


class Races(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = os.path.join(self._tmp.name, "kv.db")
        self.clock = Clock()
        self.eng = Engine(self.path, MASTER, clock=self.clock)
        vid = self.eng.create_venue("race@example.ro")["venue_id"]
        self.eng.save_profile(vid, "Club", "Str 1", "Cluj", 500, "RO77")
        self.eng.link_payout(vid, "acct_race")
        self.vid = vid

    def tearDown(self):
        self.eng.close()
        self._tmp.cleanup()

    def run_threads(self, fns):
        barrier = threading.Barrier(len(fns))
        out = [None] * len(fns)

        def worker(i):
            eng = Engine(self.path, MASTER, clock=self.clock)
            try:
                barrier.wait(timeout=30)
                out[i] = ("ok", fns[i](eng))
            except EngineError as e:
                out[i] = ("err", e.code)
            except BaseException as e:  # surfaced by the assertions
                out[i] = ("crash", repr(e))
            finally:
                eng.close()

        ts = [threading.Thread(target=worker, args=(i,)) for i in range(len(fns))]
        [t.start() for t in ts]
        [t.join(timeout=120) for t in ts]
        self.assertNotIn(None, out)
        self.assertEqual([o for o in out if o[0] == "crash"], [])
        return out

    def assert_consistent(self, event_id):
        c = self.eng._conn()
        ev = c.execute("SELECT sold, capacity FROM events WHERE id = ?", (event_id,)).fetchone()
        live = c.execute("SELECT COALESCE(SUM(qty), 0) FROM orders WHERE event_id = ? AND status IN ('pending', 'paid')",
                         (event_id,)).fetchone()[0]
        paid = c.execute("SELECT COALESCE(SUM(qty), 0) FROM orders WHERE event_id = ? AND status = 'paid'",
                         (event_id,)).fetchone()[0]
        tickets = c.execute("SELECT COUNT(*) FROM tickets WHERE event_id = ?", (event_id,)).fetchone()[0]
        self.assertEqual(ev["sold"], live)
        self.assertLessEqual(ev["sold"], ev["capacity"])
        self.assertEqual(tickets, paid)

    def test_stale_holds_are_released_exactly_once_under_load(self):
        ev = self.eng.create_event(self.vid, "Race", STARTS, 6, 2000)
        self.eng.publish_event(ev["id"])
        for i in range(6):
            self.eng.reserve(ev["id"], f"h{i}@example.ro", 1, f"hold-{i}-key")
        self.clock.t += 700
        out = self.run_threads([lambda e, i=i: e.reserve(ev["id"], f"n{i}@example.ro", 1, f"new-{i}-key")
                                for i in range(12)])
        self.assertEqual(sum(1 for o in out if o[0] == "ok"), 6)
        self.assertEqual({o[1] for o in out if o[0] == "err"}, {"sold_out"})
        self.assert_consistent(ev["id"])
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 6)

    def test_late_payment_racing_a_new_reservation_never_oversells_or_loses_money(self):
        for rnd in range(6):
            ev = self.eng.create_event(self.vid, f"Late{rnd}", STARTS, 3, 2000)
            self.eng.publish_event(ev["id"])
            old = self.eng.reserve(ev["id"], "old@example.ro", 3, f"old-{rnd}-key")
            self.clock.t += 700  # hold over, stock not yet swept
            out = self.run_threads([
                lambda e: len(e.confirm_paid(f"evt-{rnd}", old["id"], f"ref-{rnd}")),
                lambda e: e.reserve(ev["id"], "new@example.ro", 3, f"new-{rnd}-key")["id"],
                lambda e: e.expire_holds(),
            ])
            self.assert_consistent(ev["id"])
            status = self.eng.get_order(old["id"])["status"]
            self.assertIn(status, ("paid", "refund_due"))  # a buyer who paid is never left with nothing
            if status == "refund_due":
                self.assertEqual(out[0], ("ok", 0))
            else:
                self.assertEqual(out[0], ("ok", 3))
            self.clock.t += 700


if __name__ == "__main__":
    unittest.main()
