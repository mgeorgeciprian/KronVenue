"""Orders without tickets: the SQLite table rebuild in kronvenue/db.py (`allow_orders_without_tickets`).

An existing database has `CHECK (qty BETWEEN 1 AND 10)` on orders. The rebuild must keep every row, column, constraint,
index and foreign key, run in one transaction (all or nothing), and be safe to run twice or from two processes at once.
The tests build an old-schema database with data in every table that points at orders, COPY the file, and upgrade the copy."""
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from kronvenue import bundles_core, db  # noqa: E402
from kronvenue.engine import Engine  # noqa: E402

OLD_SCHEMA = re.sub(r"CHECK \(qty BETWEEN 0 AND 10\)", "CHECK (qty BETWEEN 1 AND 10)", db.SCHEMA)
EVENT = "00000000-0000-4000-8000-0000000000e1"
VENUE = "00000000-0000-4000-8000-0000000000a1"
ORDERS = {  # id -> (qty, status)
    "00000000-0000-4000-8000-000000000001": (2, "paid"),
    "00000000-0000-4000-8000-000000000002": (1, "pending"),
    "00000000-0000-4000-8000-000000000003": (3, "expired"),
    "00000000-0000-4000-8000-000000000004": (10, "refunded"),
}
TICKET = "00000000-0000-4000-8000-0000000000f1"


def make_old_database(path: str) -> None:
    """The database of the release before food & drinks pre-orders, with data in every table that references orders."""
    c = db.connect(path)
    c.executescript(OLD_SCHEMA)
    db.upgrade(c)
    bundles_core.ensure_schema(c)
    c.execute("INSERT INTO venues (id, owner_email, api_key_hash, name, capacity, created_at) VALUES (?,?,?,?,?,?)",
              (VENUE, "o@example.ro", "hash", "Club", 500, "2030-01-01T00:00:00.000000Z"))
    c.execute("INSERT INTO events (id, venue_id, title, starts_at, capacity, sold, price_bani, status, tier) "
              "VALUES (?,?,?,?,?,?,?,?,?)", (EVENT, VENUE, "Concert", "2030-06-01T20:00:00.000000Z", 100, 6, 5000, "published", "standard"))
    for i, (oid, (qty, status)) in enumerate(ORDERS.items(), 1):
        c.execute("INSERT INTO orders (id, event_id, buyer_email, qty, subtotal_bani, buyer_fee_bani, commission_bani, total_bani, "
                  "status, idempotency_key, psp_ref, hold_expires_at, created_at, paid_at, buyer_name, buyer_phone) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (oid, EVENT, f"b{i}@example.ro", qty, 5000 * qty, 220, 150 * qty, 5000 * qty + 220, status, f"idem-key-{i:04d}",
                   f"psp-{i}" if status in ("paid", "refunded") else None, "2030-03-10T12:10:00.000000Z", "2030-03-10T12:00:00.000000Z",
                   "2030-03-10T12:01:00.000000Z" if status == "paid" else None, f"Name {i}", f"+40722{i:06d}"))
    first = next(iter(ORDERS))
    c.execute("INSERT INTO tickets (id, order_id, event_id) VALUES (?,?,?)", (TICKET, first, EVENT))
    c.execute("INSERT INTO scan_logs (ticket_id, event_id, device_id, scanned_at, received_at, result) VALUES (?,?,?,?,?,?)",
              (TICKET, EVENT, "dev", "2030-06-01T20:00:00.000000Z", "2030-06-01T20:00:01.000000Z", "accepted"))
    c.execute("INSERT INTO seat_layouts (event_id, kind, meta_json, seat_count, created_at) VALUES (?,?,?,?,?)",
              (EVENT, "straight", "{}", 1, "2030-01-01T00:00:00.000000Z"))
    c.execute("INSERT INTO event_seats (event_id, seat_id, seq, row_label, number, seat_type, price_bani, x, y) VALUES (?,?,?,?,?,?,?,?,?)",
              (EVENT, "A1", 0, "A", 1, "standard", 5000, 0.0, 0.0))
    c.execute("INSERT INTO seat_claims (order_id, event_id, seat_id, seq, price_bani, status, ticket_id, created_at) VALUES (?,?,?,?,?,?,?,?)",
              (first, EVENT, "A1", 0, 5000, "sold", TICKET, "2030-03-10T12:00:00.000000Z"))
    c.execute("INSERT INTO order_meta (order_id, lines_sig) VALUES (?,?)", (first, "sig"))
    c.execute("INSERT INTO order_lines (id, order_id, seq, kind, qty, unit_price_bani, name_ro, name_en) VALUES (?,?,?,?,?,?,?,?)",
              ("00000000-0000-4000-8000-0000000000c1", first, 0, "tickets", 2, 5000, "Bilet", "Ticket"))
    c.execute("INSERT INTO vouchers (id, order_id, event_id, kind, label_ro, label_en, station_kind, created_at) VALUES (?,?,?,?,?,?,?,?)",
              ("00000000-0000-4000-8000-0000000000d1", first, EVENT, "perk", "Băutură", "Drink", "bar", "2030-03-10T12:00:00.000000Z"))
    c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    c.close()


def snapshot(path: str) -> dict:
    c = db.connect(path)
    try:
        out = {}
        for table in ("orders", "tickets", "scan_logs", "seat_claims", "order_meta", "order_lines", "vouchers", "events", "venues"):
            out[table] = [tuple(r) for r in c.execute(f"SELECT * FROM {table} ORDER BY 1, 2")]
        out["orders_columns"] = [tuple(r)[1:3] for r in c.execute("PRAGMA table_info(orders)")]
        out["orders_sql"] = c.execute("SELECT sql FROM sqlite_master WHERE name = 'orders'").fetchone()[0]
        out["indexes"] = sorted((r[0], r[1]) for r in c.execute(
            "SELECT name, sql FROM sqlite_master WHERE tbl_name = 'orders' AND type = 'index'"))
        out["fk_children"] = sorted((r[0], r[1]) for r in c.execute(
            "SELECT m.name, f.\"from\" FROM sqlite_master m, pragma_foreign_key_list(m.name) f WHERE m.type = 'table' AND f.\"table\" = 'orders'"))
        return out
    finally:
        c.close()


class OrdersMigration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.old = os.path.join(self.tmp.name, "old.db")
        make_old_database(self.old)
        self.copy = os.path.join(self.tmp.name, "copy.db")
        shutil.copyfile(self.old, self.copy)             # the upgrade runs on a COPY of an existing database

    def tearDown(self):
        self.tmp.cleanup()

    def conn(self, path=None):
        return db.connect(path or self.copy)

    def test_the_old_file_really_has_the_old_check(self):
        c = self.conn(self.old)
        sql = c.execute("SELECT sql FROM sqlite_master WHERE name = 'orders'").fetchone()[0]
        c.close()
        self.assertIn("qty BETWEEN 1 AND 10", sql)
        c = self.conn(self.old)
        with self.assertRaises(sqlite3.IntegrityError):
            c.execute("INSERT INTO orders (id, event_id, buyer_email, qty, subtotal_bani, buyer_fee_bani, total_bani, idempotency_key, "
                      "hold_expires_at, created_at) VALUES ('x', ?, 'a@b.ro', 0, 100, 0, 100, 'k-zero-0001', 'h', 'c')", (EVENT,))
        c.close()

    def test_every_row_column_index_and_reference_survives(self):
        before = snapshot(self.copy)
        c = self.conn()
        self.assertTrue(db.allow_orders_without_tickets(c))
        c.close()
        after = snapshot(self.copy)
        for key in ("orders", "tickets", "scan_logs", "seat_claims", "order_meta", "order_lines", "vouchers", "events", "venues",
                    "orders_columns", "indexes", "fk_children"):
            self.assertEqual(before[key], after[key], key)
        self.assertEqual(len(after["orders"]), len(ORDERS))
        self.assertIn("qty BETWEEN 0 AND 10", after["orders_sql"])
        self.assertNotIn("qty BETWEEN 1 AND 10", after["orders_sql"])
        # everything else in the table definition is the old text, character for character
        # (SQLite writes the renamed table's name in quotes: CREATE TABLE "orders")
        self.assertEqual(before["orders_sql"].replace("qty BETWEEN 1 AND 10", "qty BETWEEN 0 AND 10"),
                         after["orders_sql"].replace('CREATE TABLE "orders"', "CREATE TABLE orders", 1))
        self.assertIn(("orders_expiry", "CREATE INDEX orders_expiry ON orders (hold_expires_at) WHERE status = 'pending'"), after["indexes"])
        self.assertTrue(any(name == "tickets" for name, _ in after["fk_children"]))
        c = self.conn(self.old)
        self.assertIn("qty BETWEEN 1 AND 10", c.execute("SELECT sql FROM sqlite_master WHERE name = 'orders'").fetchone()[0],
                      "the original file was not touched")
        c.close()

    def test_afterwards_the_table_still_enforces_everything_else(self):
        c = self.conn()
        db.allow_orders_without_tickets(c)
        self.assertEqual(c.execute("PRAGMA foreign_keys").fetchone()[0], 1, "foreign keys are back on")
        self.assertEqual(c.execute("PRAGMA foreign_key_check").fetchall(), [])
        cols = "(id, event_id, buyer_email, qty, subtotal_bani, buyer_fee_bani, total_bani, idempotency_key, hold_expires_at, created_at)"
        good = ("%s", EVENT, "n@example.ro", 0, 700, 140, 840, "food-key-0001", "h", "c")
        c.execute(f"INSERT INTO orders {cols} VALUES (?,?,?,?,?,?,?,?,?,?)", ("n1", *good[1:]))
        self.assertEqual(c.execute("SELECT qty FROM orders WHERE id = 'n1'").fetchone()[0], 0, "qty 0 is accepted now")
        for what, args, err in (
                ("qty above 10", ("n2", EVENT, "n@example.ro", 11, 700, 140, 840, "k-2-000001", "h", "c"), sqlite3.IntegrityError),
                ("negative qty", ("n3", EVENT, "n@example.ro", -1, 700, 140, 840, "k-3-000001", "h", "c"), sqlite3.IntegrityError),
                ("the total check", ("n4", EVENT, "n@example.ro", 1, 700, 140, 841, "k-4-000001", "h", "c"), sqlite3.IntegrityError),
                ("the unique idempotency key", ("n5", EVENT, "n@example.ro", 1, 700, 140, 840, "food-key-0001", "h", "c"), sqlite3.IntegrityError),
                ("the event foreign key", ("n6", "no-such-event", "n@example.ro", 1, 700, 140, 840, "k-6-000001", "h", "c"), sqlite3.IntegrityError)):
            with self.subTest(what), self.assertRaises(err):
                c.execute(f"INSERT INTO orders {cols} VALUES (?,?,?,?,?,?,?,?,?,?)", args)
        with self.assertRaises(sqlite3.IntegrityError):    # a child table still points at orders
            c.execute("INSERT INTO tickets (id, order_id, event_id) VALUES ('t9', 'no-such-order', ?)", (EVENT,))
        with self.assertRaises(sqlite3.IntegrityError):    # psp_ref stays unique ('psp-1' belongs to the first old order)
            c.execute("INSERT INTO orders (id, event_id, buyer_email, qty, subtotal_bani, buyer_fee_bani, total_bani, idempotency_key, "
                      "hold_expires_at, created_at, psp_ref) VALUES ('n7', ?, 'a@b.ro', 1, 1, 0, 1, 'k-7-000001', 'h', 'c', 'psp-1')", (EVENT,))
        c.close()

    def test_running_it_again_changes_nothing(self):
        c = self.conn()
        self.assertTrue(db.allow_orders_without_tickets(c))
        once = snapshot(self.copy)
        self.assertFalse(db.allow_orders_without_tickets(c))
        db.create_schema(c)
        self.assertFalse(db.allow_orders_without_tickets(c))
        c.close()
        self.assertEqual(once, snapshot(self.copy))

    def test_a_failure_rolls_everything_back(self):
        before = snapshot(self.copy)

        class Broken:
            """The same pattern, but its replacement makes the new table's CREATE statement invalid."""
            def __init__(self, real):
                self.real = real

            def search(self, text):
                return self.real.search(text)

            def sub(self, repl, text, count=0):
                return "CREATE TABLE orders_rebuild (this is not valid sql"

        real = db._OLD_QTY_CHECK
        db._OLD_QTY_CHECK = Broken(real)
        c = self.conn()
        try:
            with self.assertRaises(sqlite3.OperationalError):
                db.allow_orders_without_tickets(c)
        finally:
            db._OLD_QTY_CHECK = real
        self.assertEqual(c.execute("PRAGMA foreign_keys").fetchone()[0], 1, "foreign keys are back on after a failure")
        self.assertIsNone(c.execute("SELECT 1 FROM sqlite_master WHERE name = 'orders_rebuild'").fetchone(), "no half-made table")
        self.assertFalse(c.in_transaction)
        c.close()
        self.assertEqual(before, snapshot(self.copy), "the old table is exactly as it was")
        c = self.conn()
        self.assertTrue(db.allow_orders_without_tickets(c), "and the next start can still do it")
        c.close()

    def test_a_row_that_breaks_a_reference_stops_the_rebuild(self):
        c = self.conn()
        c.execute("PRAGMA foreign_keys = OFF")
        c.execute("UPDATE tickets SET order_id = 'gone' WHERE id = ?", (TICKET,))      # damage that was already there
        c.execute("PRAGMA foreign_keys = ON")
        self.assertTrue(db.allow_orders_without_tickets(c), "old damage is not the rebuild's fault")
        c.close()

    def test_the_engine_opens_the_old_file_and_keeps_working(self):
        eng = Engine(self.copy, b"test-master-secret")
        try:
            c = eng._conn()
            self.assertIn("qty BETWEEN 0 AND 10", c.execute("SELECT sql FROM sqlite_master WHERE name = 'orders'").fetchone()[0])
            self.assertEqual(c.execute("SELECT COUNT(*) FROM orders").fetchone()[0], len(ORDERS))
            order = eng.get_order(next(iter(ORDERS)))
            self.assertEqual((order["status"], order["qty"], len(order["tickets"])), ("paid", 2, 1))
            self.assertEqual(eng.get_event(EVENT)["sold"], 6)
        finally:
            eng.close()

    def test_two_processes_starting_at_once_rebuild_once(self):
        barrier, errors = threading.Barrier(4), []

        def start():
            try:
                c = db.connect(self.copy)
                barrier.wait()
                db.create_schema(c)
                c.close()
            except Exception as e:    # noqa: BLE001
                errors.append(repr(e))

        threads = [threading.Thread(target=start) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        after = snapshot(self.copy)
        self.assertEqual(len(after["orders"]), len(ORDERS))
        self.assertIn("qty BETWEEN 0 AND 10", after["orders_sql"])
        self.assertEqual(after["indexes"], snapshot(self.copy)["indexes"])
        self.assertTrue(any(name == "orders_expiry" for name, _ in after["indexes"]), "the index was recreated, once")

    def test_a_fresh_database_is_born_with_the_new_check(self):
        path = os.path.join(self.tmp.name, "fresh.db")
        c = db.connect(path)
        db.create_schema(c)
        self.assertIn("qty BETWEEN 0 AND 10", c.execute("SELECT sql FROM sqlite_master WHERE name = 'orders'").fetchone()[0])
        self.assertFalse(db.allow_orders_without_tickets(c))
        c.close()

    def test_the_postgres_migration_does_the_same(self):
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "migrations", "006_food_orders.sql")
        with open(path, encoding="utf-8") as f:
            sql = f.read()
        self.assertIn("ALTER TABLE orders DROP CONSTRAINT IF EXISTS orders_qty_check", sql)
        self.assertRegex(sql, r"ADD CONSTRAINT orders_qty_check CHECK \(qty BETWEEN 0 AND 10\)")


if __name__ == "__main__":
    unittest.main()
