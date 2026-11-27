"""Shared helpers for tests/test_bundles.py and tests/test_stations.py (not a test module).

Catalogue rows are inserted with plain SQL here so the engine tests do not depend on the HTTP layer."""
import os
import re
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_support import BUYER as API_BUYER  # noqa: E402
from qa_support import ApiCase, EngineCase  # noqa: E402

from kronvenue import bundles_core, db  # noqa: E402
from kronvenue.engine import EngineError  # noqa: E402

ENGINE_BUYER = {"buyer_name": "Ion Popescu", "buyer_phone": "0722 123 456"}


def uid():
    return str(uuid.uuid4())


class Catalogue:
    """Insert items, variants and bundles straight into the database of an Engine."""

    def __init__(self, eng):
        self.eng = eng
        self.core = bundles_core.attach(eng)

    def conn(self):
        c = db.connect(self.eng.db_path)
        return c

    def item(self, venue_id, name="Tricou", name_en="T-shirt", category="merch", price=4000, sizes=(("S", 5), ("M", 5), ("L", 5)),
             option=("Mărime", "Size"), addon=0, active=1, desc=("", "")):
        """-> {'id', 'variants': {label: id}}. `sizes` is [(label, stock or None)]."""
        iid = uid()
        c = self.conn()
        try:
            c.execute("INSERT INTO merch_items (id, venue_id, name_ro, name_en, desc_ro, desc_en, category, price_bani, "
                      "vat_rate_bps, option_name_ro, option_name_en, addon, active, created_at, updated_at) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (iid, venue_id, name, name_en, desc[0], desc[1], category, price, 1900, option[0], option[1], addon,
                       active, "2030-01-01T00:00:00.000000Z", "2030-01-01T00:00:00.000000Z"))
            variants = {}
            for pos, (label, stock) in enumerate(sizes):
                vid = uid()
                variants[label] = vid
                c.execute("INSERT INTO merch_variants (id, item_id, venue_id, label, stock, position) VALUES (?,?,?,?,?,?)",
                          (vid, iid, venue_id, label, stock, pos))
        finally:
            c.close()
        return {"id": iid, "variants": variants}

    def bundle(self, venue_id, name="Pachet", name_en="Pack", ticket_qty=1, price=14000, ticket_value=None, items=(),
               perks=(), event_id=None, max_per_order=10, stock=None, sale_from=None, sale_until=None, active=1,
               kind="custom", sizes=(), note=("", "")):
        """`items`: [(item dict, qty, 'choose' | variant label[, per_person])]; `perks`: [(label_ro, label_en, qty,
        station_kind[, per_person])]; `sizes` (kind 'family'): [(people, price_bani[, ticket_value_bani])].
        A family pack stores ticket_qty 0 and its lowest size price; a food pack stores ticket_qty 0.
        -> {'id', 'items': [bundle_item ids]}"""
        bid = uid()
        if kind == "family":
            ticket_qty, price = 0, min(s[1] for s in sizes)
        elif kind == "food":
            ticket_qty = 0
        c = self.conn()
        ids = []
        try:
            c.execute("INSERT INTO bundles (id, venue_id, event_id, name_ro, name_en, kind, note_ro, note_en, ticket_qty, "
                      "price_bani, ticket_value_bani, max_per_order, stock, sale_from, sale_until, active, created_at, "
                      "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (bid, venue_id, event_id, name, name_en, kind, note[0], note[1], ticket_qty, price, ticket_value,
                       max_per_order, stock, sale_from, sale_until, active, "2030-01-01T00:00:00.000000Z",
                       "2030-01-01T00:00:00.000000Z"))
            for pos, row in enumerate(items):
                item, qty, how, per_person = (*row, 0)[:4]
                biid = uid()
                ids.append(biid)
                fixed = None if how == "choose" else item["variants"][how]
                c.execute("INSERT INTO bundle_items (id, bundle_id, item_id, qty, buyer_chooses, variant_id, position, "
                          "per_person) VALUES (?,?,?,?,?,?,?,?)",
                          (biid, bid, item["id"], qty, 1 if how == "choose" else 0, fixed, pos, 1 if per_person else 0))
            for pos, row in enumerate(perks):
                ro, en, qty, station, per_person = (*row, 0)[:5]
                c.execute("INSERT INTO bundle_perks (id, bundle_id, label_ro, label_en, qty, station_kind, position, "
                          "per_person) VALUES (?,?,?,?,?,?,?,?)", (uid(), bid, ro, en, qty, station, pos, 1 if per_person else 0))
            for row in sizes:
                people, size_price, part = (*row, None)[:3]
                c.execute("INSERT INTO bundle_sizes (id, bundle_id, size, price_bani, ticket_value_bani) VALUES (?,?,?,?,?)",
                          (uid(), bid, people, size_price, part))
        finally:
            c.close()
        return {"id": bid, "items": ids}

    def stock(self, variant_id):
        c = self.conn()
        try:
            return c.execute("SELECT stock FROM merch_variants WHERE id = ?", (variant_id,)).fetchone()[0]
        finally:
            c.close()

    def bundle_stock(self, bundle_id):
        c = self.conn()
        try:
            return c.execute("SELECT stock FROM bundles WHERE id = ?", (bundle_id,)).fetchone()[0]
        finally:
            c.close()

    def set_stock(self, variant_id, stock):
        c = self.conn()
        try:
            c.execute("UPDATE merch_variants SET stock = ? WHERE id = ?", (stock, variant_id))
        finally:
            c.close()

    def vouchers(self, order_id):
        c = self.conn()
        try:
            return self.core.vouchers_for(c, order_id)
        finally:
            c.close()


def bundle_line(bundle, qty=1, choices=None, size=None):
    """A `lines` entry for Engine.reserve. `choices` maps the position of the bundle item (0, 1, ...) to a variant id.
    `size` is the number of people of a family pack."""
    ch = {bundle["items"][pos]: vid for pos, vid in (choices or {}).items()}
    line = {"kind": "bundle", "bundle_id": bundle["id"], "qty": qty, "choices": ch}
    if size is not None:
        line["size"] = size
    return line


def addon_line(item, label, qty=1):
    return {"kind": "addon", "item_id": item["id"], "variant_id": item["variants"][label], "qty": qty}


class BundleApiBase(ApiCase):
    """Helpers for the HTTP tests: two venues, an event on the standard tier, shortcuts for catalogue and checkout."""

    def setUp(self):
        super().setUp()
        self.key = self.venue()
        self.h = {"X-Venue-Key": self.key}
        self.other_key = self.venue()
        self.oh = {"X-Venue-Key": self.other_key}
        self.vid = self.req("GET", "/api/venues/me", headers=self.h).json()["venue_id"]
        self.std = self._standard_event()

    def _standard_event(self, key=None, **kw):
        key = key or self.key
        for _ in range(2):                      # the first two events of a venue are the free trial
            self.event(key)
        return self.event(key, price=kw.pop("price", 5000), **kw)

    def post(self, path, body, h=None, **kw):
        return self.req("POST", path, headers=h or self.h, body=body, **kw)

    def make_item(self, name="Tricou", sizes=(("S", 5), ("M", 3), ("L", 0)), h=None, **kw):
        body = {"name_ro": name, "name_en": kw.pop("name_en", name), "category": kw.pop("category", "merch"),
                "price_bani": kw.pop("price_bani", 4000), "vat_rate_bps": 1900, "option_name_ro": "Mărime",
                "option_name_en": "Size", "variants": [{"label": s, "stock": n} for s, n in sizes], **kw}
        r = self.post("/api/merch/items", body, h)
        self.assertEqual(r.status, 201, r.text)
        return r.json()

    def make_bundle(self, item=None, h=None, **kw):
        body = {"name_ro": "Bilet + tricou", "name_en": "Ticket + T-shirt", "ticket_qty": 1, "price_bani": 9000, **kw}
        if item is not None and "items" not in kw:
            body["items"] = [{"item_id": item["id"], "qty": 1, "buyer_chooses": True}]
        r = self.post("/api/bundles", body, h)
        self.assertEqual(r.status, 201, r.text)
        return r.json()

    def buy(self, ev, lines, qty=0, **kw):
        qs = kw.pop("qs", "")
        body = {"event_id": ev["id"], "email": kw.pop("email", "buyer@example.ro"), "qty": qty, "lines": lines,
                "idempotency_key": kw.pop("idem", f"idem-{uid().replace("-", "")}"), **API_BUYER, **kw}
        return self.req("POST", "/api/checkout" + qs, body=body)

    def pay(self, r):
        self.assertEqual(r.status, 200, r.text)
        o = r.json()
        if o["status"] == "pending":
            p = self.req("POST", o["payment"]["test_complete_path"])
            self.assertEqual(p.status, 200, p.text)
        return o

    def lines_for(self, bundle, shirt, size="M", qty=1):
        v = next(v["id"] for v in shirt["variants"] if v["label"] == size)
        return [{"kind": "bundle", "bundle_id": bundle["id"], "qty": qty, "choices": {bundle["items"][0]["id"]: v}}]

    def script_srcs(self, text):
        return re.findall(r'<script src="([^"]+)"', text)


class BundleEngineCase(EngineCase):
    def setUp(self):
        super().setUp()
        self.cat = Catalogue(self.eng)
        self.vid = self.venue()
        self.n_orders = 0

    def std_event(self, vid=None, **kw):
        """An event on the standard tier (the first two events of a venue are the free trial)."""
        vid = vid or self.vid
        for _ in range(2):
            self.event(vid)
        return self.event(vid, **kw)

    def buy(self, ev, lines, qty=0, email=None, key=None, pay=False, **kw):
        self.n_orders += 1
        o = self.eng.reserve(ev["id"], email or f"buyer{self.n_orders}@example.ro", qty,
                             key or f"idem-key-{self.n_orders:04d}", lines=lines, **{**ENGINE_BUYER, **kw})
        if pay and o["status"] == "pending":
            self.eng.confirm_paid(f"psp-{o['id']}", o["id"], f"ref-{o['id']}")
            o = self.eng.get_order(o["id"])
        return o

    def code_of(self, fn):
        with self.assertRaises(EngineError) as cm:
            fn()
        return cm.exception.code

    def error_of(self, fn):
        with self.assertRaises(EngineError) as cm:
            fn()
        return cm.exception
