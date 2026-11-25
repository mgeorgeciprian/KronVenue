import os
import tempfile
import threading
import unittest
from datetime import datetime, timezone

from kronvenue.engine import Engine, EngineError

MASTER = b"test-master-secret"
NOW = datetime(2030, 3, 10, 12, 0, tzinfo=timezone.utc).timestamp()
STARTS = "2030-06-01T20:00:00+00:00"


def clock():
    return NOW


class Concurrency(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = os.path.join(self._tmp.name, "kv.db")
        self.eng = Engine(self.path, MASTER, clock=clock)
        v = self.eng.create_venue("owner@example.ro")["venue_id"]
        self.eng.save_profile(v, "Club", "Str 1", "Cluj", 500, "RO1")
        self.eng.link_payout(v, "acct_1")
        self.vid = v

    def tearDown(self):
        self.eng.close()
        self._tmp.cleanup()

    def run_threads(self, n, fn):
        """Run fn(i, engine) in n threads, each with its own Engine (own connection); release together."""
        barrier = threading.Barrier(n)
        results = [None] * n

        def worker(i):
            eng = Engine(self.path, MASTER, clock=clock)
            try:
                barrier.wait(timeout=30)
                results[i] = ("ok", fn(i, eng))
            except EngineError as e:
                results[i] = ("err", e.code)
            except BaseException as e:  # surfaced by the assertions below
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

    def test_last_five_of_fifty(self):
        ev = self.eng.create_event(self.vid, "Big night", STARTS, 50, 2000)
        self.eng.publish_event(ev["id"])
        for i in range(4):
            self.eng.reserve(ev["id"], "pre@example.ro", 10, f"pre{i}")
        self.eng.reserve(ev["id"], "pre@example.ro", 5, "pre4")
        self.assertEqual(self.eng.get_event(ev["id"])["remaining"], 5)  # 45 sold

        results = self.run_threads(
            24, lambda i, e: e.reserve(ev["id"], f"b{i}@example.ro", 1, f"thread-{i}")["id"])
        ok = [r for r in results if r[0] == "ok"]
        errs = [r for r in results if r[0] == "err"]
        self.assertEqual(len(ok), 5)
        self.assertEqual(len(errs), 19)
        self.assertEqual({r[1] for r in errs}, {"sold_out"})
        self.assertEqual(len({r[1] for r in ok}), 5)
        final = self.eng.get_event(ev["id"])
        self.assertEqual(final["sold"], 50)
        self.assertLessEqual(final["sold"], final["capacity"])
        total = self.eng._conn().execute("SELECT SUM(qty) FROM orders WHERE status = 'pending'").fetchone()[0]
        self.assertEqual(total, 50)

    def test_mixed_quantities_never_oversell(self):
        ev = self.eng.create_event(self.vid, "Mixed", STARTS, 50, 1000)
        self.eng.publish_event(ev["id"])
        results = self.run_threads(
            30, lambda i, e: e.reserve(ev["id"], f"b{i}@example.ro", 1 + i % 4, f"m-{i}")["qty"])
        granted = sum(r[1] for r in results if r[0] == "ok")
        self.assertLessEqual(granted, 50)
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], granted)
        self.assertEqual({r[1] for r in results if r[0] == "err"} - {"sold_out"}, set())
        self.assertGreater(granted, 40)

    def test_same_idempotency_key_creates_one_order(self):
        ev = self.eng.create_event(self.vid, "Idem", STARTS, 50, 1000)
        self.eng.publish_event(ev["id"])
        results = self.run_threads(20, lambda i, e: e.reserve(ev["id"], "same@example.ro", 2, "same-key")["id"])
        self.assertEqual(len({r[1] for r in results}), 1)
        self.assertEqual(self.eng.get_event(ev["id"])["sold"], 2)

    def test_confirm_paid_replays_issue_tickets_once(self):
        ev = self.eng.create_event(self.vid, "Pay", STARTS, 50, 1000)
        self.eng.publish_event(ev["id"])
        order = self.eng.reserve(ev["id"], "p@example.ro", 3, "pay-1")
        results = self.run_threads(10, lambda i, e: [t["id"] for t in e.confirm_paid("evt-same", order["id"], "ref-1")])
        self.assertEqual(len({tuple(r[1]) for r in results}), 1)
        n = self.eng._conn().execute("SELECT COUNT(*) FROM tickets WHERE order_id = ?", (order["id"],)).fetchone()[0]
        self.assertEqual(n, 3)

    def test_free_trial_claimed_atomically(self):
        events = [self.eng.create_event(self.vid, f"E{i}", STARTS, 40, 1000) for i in range(8)]
        results = self.run_threads(8, lambda i, e: e.publish_event(events[i]["id"])["tier"])
        tiers = sorted(r[1] for r in results)
        self.assertEqual(tiers, ["free_trial"] * 2 + ["standard"] * 6)
        self.assertEqual(self.eng.get_venue(self.vid)["free_events_used"], 2)


if __name__ == "__main__":
    unittest.main()
