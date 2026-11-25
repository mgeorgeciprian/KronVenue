"""Bundles, merch with variants and vouchers (extension): the venue's catalogue and bundle settings, what the buyer sees on
the event page, checkout with bundle lines, and the 'Included with your ticket' part of the ticket page.

Plugged in by kronvenue.api (`App.EXTENSIONS`). The rules (stock, pricing, vouchers) are in kronvenue/bundles_core.py and
run inside the engine's transaction (`Engine.reserve(..., lines=...)`); this module is only the HTTP and page side.
Stations that redeem the vouchers are in kronvenue/ext_stations.py. Tables: see bundles_core.SCHEMA and
migrations/005_bundles.sql.

Venue (header X-Venue-Key; another venue's id is always 'not found')
  GET/POST        /api/merch/items                 GET/PATCH/PUT/DELETE /api/merch/items/{id}   (DELETE = deactivate)
  POST            /api/merch/items/{id}/variants   PATCH/PUT/DELETE /api/merch/variants/{id}   (stock | stock_delta)
  GET/POST        /api/bundles                     GET/PATCH/PUT/DELETE /api/bundles/{id}      (DELETE = deactivate)
  GET             /api/bundles/templates           POST /api/bundles/templates/{key}           (creates an inactive draft)
  GET             /api/bundles/overview            pack list and voucher counts per event
  Page: /settings
Buyer
  GET  /api/public/events/{id}/bundles             what can be added to the order, with stock hints
  POST /api/public/events/{id}/bundle-quote        {qty, lines} -> prices (nothing is held)
  POST /api/checkout                               the same call, plus `lines` (see bundles_core.normalize_lines)
  GET  /api/orders/{id}/vouchers                   the vouchers of a paid order (the order id is the secret, like /t/<id>)
Not supported in this version: events with reserved seating (a clear error), merch-only orders (an order needs a ticket).
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

from . import bundles_core, bundles_text, db, i18n, pages, pricing, validation
from .api import ID_RE, IDEM_RE, ApiError, RateLimiter, json_response
from .bundles_core import CATEGORIES, PERK_STATIONS, BundleError
from .engine import MAX_QTY, EngineError

log = logging.getLogger("kronvenue")

MAX_ITEMS = 300             # catalogue items per venue
MAX_VARIANTS = 40           # variants per item
MAX_BUNDLES = 100           # bundles per venue
MAX_BUNDLE_ITEMS = 8
MAX_PERKS = 5
MAX_ITEM_PRICE = 10_000_000
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f  ]+")

_FIELD_STATUS = {"not_found": 404, "not_active": 409, "sold_out": 409, "bad_input": 400}


class _FieldError(ApiError):
    """400 whose JSON also names the form field to mark ({"error", "message", "field"})."""

    def __init__(self, key: str, field: str, status: int = 400, code: str = "bad_input", **params):
        super().__init__(status, code, key, **params)
        self.extra = {"field": field}


class _BundleApiError(ApiError):
    """ApiError built from a BundleError: the message is the localised text of its key."""

    def __init__(self, e: BundleError):
        super().__init__(_FIELD_STATUS.get(e.code, 400), e.code, e.key)
        self._e = e

    def text(self, lang: str) -> str:
        return self._e.text(lang)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _clean(value) -> str:
    return " ".join(_CTRL_RE.sub(" ", value).split()) if isinstance(value, str) else ""


def _need_id(value, key: str):
    if not isinstance(value, str) or not ID_RE.match(value):
        raise ApiError(404, "not_found", key)
    return value


def _int(value, field: str, key: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise _FieldError(key, field, lo=lo, hi=hi)
    return value


def _bool(value, field: str) -> int:
    if not isinstance(value, bool):
        raise _FieldError("bundle.v_bool", field)
    return 1 if value else 0


def _opt_int(value, field: str, key: str, lo: int, hi: int):
    return None if value is None else _int(value, field, key, lo, hi)


def _pair(b: dict, base: str, n: int, *, required: bool, key: str = "bundle.v_name") -> tuple[str, str]:
    """Romanian and English text of a field. One of them may be left out: it is then copied from the other."""
    ro, en = b.get(f"{base}_ro"), b.get(f"{base}_en")
    if b.get(base) is not None and ro is None and en is None:
        ro = en = b.get(base)
    for v in (ro, en):
        if v is not None and not isinstance(v, str):
            raise _FieldError(key, f"{base}_ro", n=n)
    ro, en = _clean(ro), _clean(en)
    ro, en = ro or en, en or ro
    if len(ro) > n or len(en) > n or (required and not ro):
        raise _FieldError(key, f"{base}_ro" if len(ro) > n or not ro else f"{base}_en", n=n)
    return ro, en


class Bundles:
    def __init__(self, app):
        self.app = app
        self.engine = app.engine
        self.core = bundles_core.attach(app.engine)
        self._local = threading.local()
        self._quote_rl = RateLimiter(120, 60, clock=app.engine.clock)

    # ------------------------------------------------------------------ plumbing
    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = db.connect(self.engine.db_path)
            self._local.conn = c
        return c

    def close(self) -> None:
        c = getattr(self._local, "conn", None)
        if c is not None:
            c.close()
            self._local.conn = None

    @contextmanager
    def tx(self):
        c = self.conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
        except BaseException:
            c.execute("ROLLBACK")
            raise
        else:
            c.execute("COMMIT")

    def now_s(self) -> str:
        return _iso(self.app.now())

    def venue(self, req) -> str:
        return self.app.venue_id(req)

    # ------------------------------------------------------------------ views
    @staticmethod
    def variant_view(r) -> dict:
        return {"id": r["id"], "label": r["label"], "sku": r["sku"], "stock": r["stock"], "position": r["position"],
                "active": bool(r["active"])}

    def item_view(self, c, r) -> dict:
        rows = c.execute("SELECT * FROM merch_variants WHERE item_id = ? ORDER BY position, id", (r["id"],)).fetchall()
        return {"id": r["id"], "name_ro": r["name_ro"], "name_en": r["name_en"], "desc_ro": r["desc_ro"],
                "desc_en": r["desc_en"], "category": r["category"], "price_bani": r["price_bani"],
                "vat_rate_bps": r["vat_rate_bps"], "option_name_ro": r["option_name_ro"],
                "option_name_en": r["option_name_en"], "addon": bool(r["addon"]), "active": bool(r["active"]),
                "variants": [self.variant_view(v) for v in rows], "created_at": r["created_at"],
                "updated_at": r["updated_at"]}

    def bundle_view(self, c, r) -> dict:
        items, items_total = [], 0
        for bi in c.execute("SELECT * FROM bundle_items WHERE bundle_id = ? ORDER BY position, id", (r["id"],)).fetchall():
            it = c.execute("SELECT * FROM merch_items WHERE id = ?", (bi["item_id"],)).fetchone()
            var = c.execute("SELECT label FROM merch_variants WHERE id = ?", (bi["variant_id"],)).fetchone() \
                if bi["variant_id"] else None
            items_total += (it["price_bani"] if it else 0) * bi["qty"]
            items.append({"id": bi["id"], "item_id": bi["item_id"], "qty": bi["qty"],
                          "buyer_chooses": bool(bi["buyer_chooses"]), "variant_id": bi["variant_id"],
                          "variant_label": var["label"] if var else None,
                          "name_ro": it["name_ro"] if it else "", "name_en": it["name_en"] if it else ""})
        perks = [{"id": p["id"], "label_ro": p["label_ro"], "label_en": p["label_en"], "qty": p["qty"],
                  "station_kind": p["station_kind"]}
                 for p in c.execute("SELECT * FROM bundle_perks WHERE bundle_id = ? ORDER BY position, id", (r["id"],))]
        title = None
        if r["event_id"]:
            ev = c.execute("SELECT title FROM events WHERE id = ?", (r["event_id"],)).fetchone()
            title = ev["title"] if ev else None
        return {"id": r["id"], "event_id": r["event_id"], "event_title": title, "name_ro": r["name_ro"],
                "name_en": r["name_en"], "desc_ro": r["desc_ro"], "desc_en": r["desc_en"],
                "ticket_qty": r["ticket_qty"], "price_bani": r["price_bani"],
                "ticket_value_bani": r["ticket_value_bani"], "items_total_bani": items_total,
                "ticket_value_effective_bani": bundles_core.default_ticket_value(
                    r["price_bani"], r["ticket_qty"], r["ticket_value_bani"], items_total),
                "max_per_order": r["max_per_order"], "stock": r["stock"], "sale_from": r["sale_from"],
                "sale_until": r["sale_until"], "active": bool(r["active"]), "items": items, "perks": perks,
                "created_at": r["created_at"], "updated_at": r["updated_at"]}

    # ------------------------------------------------------------------ lookups (a foreign id is 'not found')
    @staticmethod
    def _item_row(c, item_id: str, vid: str):
        _need_id(item_id, "bundle.e_nf_item")
        row = c.execute("SELECT * FROM merch_items WHERE id = ? AND venue_id = ?", (item_id, vid)).fetchone()
        if row is None:
            raise ApiError(404, "not_found", "bundle.e_nf_item")
        return row

    @staticmethod
    def _bundle_row(c, bundle_id: str, vid: str):
        _need_id(bundle_id, "bundle.e_nf_bundle")
        row = c.execute("SELECT * FROM bundles WHERE id = ? AND venue_id = ?", (bundle_id, vid)).fetchone()
        if row is None:
            raise ApiError(404, "not_found", "bundle.e_nf_bundle")
        return row

    # ------------------------------------------------------------------ settings: items
    def _item_fields(self, b: dict, current=None) -> dict:
        """The fields of `b` that an item takes, checked. On create (`current` is None) the required ones must be there;
        on update only the ones named are returned."""
        out = {}
        if current is None or any(k in b for k in ("name", "name_ro", "name_en")):
            out["name_ro"], out["name_en"] = _pair(b, "name", 80, required=True)
        if current is None or any(k in b for k in ("desc", "desc_ro", "desc_en")):
            out["desc_ro"], out["desc_en"] = _pair(b, "desc", 300, required=False, key="bundle.v_text")
        if current is None or any(k in b for k in ("option_name", "option_name_ro", "option_name_en")):
            out["option_name_ro"], out["option_name_en"] = _pair(b, "option_name", 30, required=False, key="bundle.v_text")
        if "category" in b or current is None:
            if b.get("category") not in CATEGORIES:
                raise _FieldError("bundle.v_category", "category")
            out["category"] = b["category"]
        if "price_bani" in b or current is None:
            out["price_bani"] = _int(b.get("price_bani"), "price_bani", "bundle.v_price", 0, MAX_ITEM_PRICE)
        if "vat_rate_bps" in b or current is None:
            out["vat_rate_bps"] = _int(b.get("vat_rate_bps", 0), "vat_rate_bps", "bundle.v_vat", 0, 10_000)
        for flag in ("addon", "active"):
            if flag in b:
                out[flag] = _bool(b[flag], flag)
        return out

    @staticmethod
    def _variant_fields(b: dict, *, creating: bool) -> dict:
        out = {}
        if creating or "label" in b:
            label = b.get("label", "")
            if not isinstance(label, str) or len(_clean(label)) > 60:
                raise _FieldError("bundle.v_label", "label", n=60)
            out["label"] = _clean(label)
        if "sku" in b:
            sku = b["sku"]
            if sku is not None and (not isinstance(sku, str) or len(_clean(sku)) > 40):
                raise _FieldError("bundle.v_text", "sku", n=40)
            out["sku"] = _clean(sku) or None if sku is not None else None
        if "stock" in b:
            out["stock"] = _opt_int(b["stock"], "stock", "bundle.v_stock", 0, bundles_core.MAX_STOCK)
        if "position" in b:
            out["position"] = _int(b["position"], "position", "bundle.v_int", 0, 1000)
        if "active" in b:
            out["active"] = _bool(b["active"], "active")
        return out

    def _insert_variant(self, c, item_id: str, vid: str, f: dict, position: int) -> str:
        variant_id = str(uuid.uuid4())
        c.execute("INSERT INTO merch_variants (id, item_id, venue_id, label, sku, stock, position, active) "
                  "VALUES (?,?,?,?,?,?,?,?)", (variant_id, item_id, vid, f.get("label", ""), f.get("sku"), f.get("stock"),
                                               f.get("position", position), f.get("active", 1)))
        return variant_id

    def create_item(self, c, vid: str, b: dict) -> str:
        """Insert an item with its variants inside the caller's transaction. Returns the item id."""
        f = self._item_fields(b)
        raw = b.get("variants")
        if raw is None:
            raw = [{"label": "", "stock": b.get("stock")}]
        if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_VARIANTS:
            raise _FieldError("bundle.v_variants", "variants", n=MAX_VARIANTS)
        variants = []
        for v in raw:
            if not isinstance(v, dict):
                raise _FieldError("bundle.v_variants", "variants", n=MAX_VARIANTS)
            variants.append(self._variant_fields({k: v[k] for k in ("label", "sku", "stock") if k in v}, creating=True))
        labels = [v["label"].lower() for v in variants]
        if len(set(labels)) != len(labels) or (len(variants) > 1 and "" in labels):
            raise _FieldError("bundle.e_label_taken", "variants")
        if c.execute("SELECT COUNT(*) FROM merch_items WHERE venue_id = ?", (vid,)).fetchone()[0] >= MAX_ITEMS:
            raise ApiError(409, "bad_input", "bundle.e_limit_items", n=MAX_ITEMS)
        now, item_id = self.now_s(), str(uuid.uuid4())
        c.execute("INSERT INTO merch_items (id, venue_id, name_ro, name_en, desc_ro, desc_en, category, price_bani, "
                  "vat_rate_bps, option_name_ro, option_name_en, addon, active, created_at, updated_at) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (item_id, vid, f["name_ro"], f["name_en"], f["desc_ro"], f["desc_en"], f["category"], f["price_bani"],
                   f["vat_rate_bps"], f["option_name_ro"], f["option_name_en"], f.get("addon", 0), f.get("active", 1),
                   now, now))
        for pos, v in enumerate(variants):
            self._insert_variant(c, item_id, vid, v, pos)
        return item_id

    def api_items_list(self, req):
        vid = self.venue(req)
        c = self.conn()
        rows = c.execute("SELECT * FROM merch_items WHERE venue_id = ? ORDER BY active DESC, category, name_ro, id",
                         (vid,)).fetchall()
        return json_response({"items": [self.item_view(c, r) for r in rows]})

    def api_item_create(self, req):
        vid = self.venue(req)
        with self.tx() as c:
            item_id = self.create_item(c, vid, req.json())
            view = self.item_view(c, c.execute("SELECT * FROM merch_items WHERE id = ?", (item_id,)).fetchone())
        return json_response(view, 201)

    def api_item_get(self, req, item_id):
        vid = self.venue(req)
        c = self.conn()
        return json_response(self.item_view(c, self._item_row(c, item_id, vid)))

    def api_item_update(self, req, item_id):
        vid = self.venue(req)
        _need_id(item_id, "bundle.e_nf_item")
        b = req.json()
        with self.tx() as c:
            row = self._item_row(c, item_id, vid)
            f = self._item_fields(b, current=row)
            if f:
                f["updated_at"] = self.now_s()
                cols = sorted(f)       # fixed names from _item_fields, every value goes through a ? parameter
                c.execute(f"UPDATE merch_items SET {', '.join(k + ' = ?' for k in cols)} WHERE id = ? AND venue_id = ?",
                          (*[f[k] for k in cols], item_id, vid))
            view = self.item_view(c, self._item_row(c, item_id, vid))
        return json_response(view)

    def api_item_delete(self, req, item_id):
        vid = self.venue(req)
        _need_id(item_id, "bundle.e_nf_item")
        with self.tx() as c:
            got = c.execute("UPDATE merch_items SET active = 0, updated_at = ? WHERE id = ? AND venue_id = ?",
                            (self.now_s(), item_id, vid))
            if got.rowcount != 1:
                raise ApiError(404, "not_found", "bundle.e_nf_item")
        return json_response({"id": item_id, "active": False})

    # ------------------------------------------------------------------ settings: variants
    def _variant_row(self, c, variant_id: str, vid: str):
        _need_id(variant_id, "bundle.e_nf_variant")
        row = c.execute("SELECT * FROM merch_variants WHERE id = ? AND venue_id = ?", (variant_id, vid)).fetchone()
        if row is None:
            raise ApiError(404, "not_found", "bundle.e_nf_variant")
        return row

    def api_variant_create(self, req, item_id):
        vid = self.venue(req)
        b = req.json()
        f = self._variant_fields({k: b[k] for k in ("label", "sku", "stock") if k in b}, creating=True)
        with self.tx() as c:
            item = self._item_row(c, item_id, vid)
            existing = c.execute("SELECT label FROM merch_variants WHERE item_id = ?", (item_id,)).fetchall()
            if len(existing) >= MAX_VARIANTS:
                raise _FieldError("bundle.v_variants", "label", 409, n=MAX_VARIANTS)
            if f["label"].lower() in {r["label"].lower() for r in existing}:
                raise _FieldError("bundle.e_label_taken", "label", 409)
            variant_id = self._insert_variant(c, item_id, vid, f, len(existing))
            view = self.variant_view(self._variant_row(c, variant_id, vid))
            c.execute("UPDATE merch_items SET updated_at = ? WHERE id = ?", (self.now_s(), item["id"]))
        return json_response(view, 201)

    def api_variant_update(self, req, variant_id):
        vid = self.venue(req)
        _need_id(variant_id, "bundle.e_nf_variant")
        b = req.json()
        if "stock" in b and "stock_delta" in b:
            raise _FieldError("bundle.v_stock_both", "stock")
        f = self._variant_fields({k: b[k] for k in ("label", "sku", "stock", "position", "active") if k in b},
                                 creating=False)
        delta = (_int(b["stock_delta"], "stock_delta", "bundle.v_stock_delta", -bundles_core.MAX_STOCK,
                      bundles_core.MAX_STOCK) if "stock_delta" in b else None)
        with self.tx() as c:
            row = self._variant_row(c, variant_id, vid)
            if "label" in f and f["label"].lower() in {r["label"].lower() for r in c.execute(
                    "SELECT label FROM merch_variants WHERE item_id = ? AND id <> ?", (row["item_id"], variant_id))}:
                raise _FieldError("bundle.e_label_taken", "label", 409)
            if f:
                cols = sorted(f)
                c.execute(f"UPDATE merch_variants SET {', '.join(k + ' = ?' for k in cols)} WHERE id = ? AND venue_id = ?",
                          (*[f[k] for k in cols], variant_id, vid))
            if delta is not None:  # atomic: never below zero, only where the stock is tracked
                got = c.execute("UPDATE merch_variants SET stock = stock + ? WHERE id = ? AND venue_id = ? "
                                "AND stock IS NOT NULL AND stock + ? >= 0", (delta, variant_id, vid, delta))
                if got.rowcount != 1:
                    raise ApiError(409, "bad_input", "bundle.e_stock_delta")
            view = self.variant_view(self._variant_row(c, variant_id, vid))
        return json_response(view)

    def api_variant_delete(self, req, variant_id):
        vid = self.venue(req)
        _need_id(variant_id, "bundle.e_nf_variant")
        with self.tx() as c:
            got = c.execute("UPDATE merch_variants SET active = 0 WHERE id = ? AND venue_id = ?", (variant_id, vid))
            if got.rowcount != 1:
                raise ApiError(404, "not_found", "bundle.e_nf_variant")
        return json_response({"id": variant_id, "active": False})

    # ------------------------------------------------------------------ settings: bundles
    def _window(self, value, field: str):
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        try:
            return _iso(validation.event_start(value, allow_past=True, max_days=None, field=field))
        except validation.ValidationError:
            raise _FieldError("bundle.v_window", field) from None

    def _bundle_items(self, c, vid: str, raw) -> list[dict]:
        if not isinstance(raw, list) or len(raw) > MAX_BUNDLE_ITEMS:
            raise _FieldError("bundle.v_items", "items", n=MAX_BUNDLE_ITEMS)
        out = []
        for r in raw:
            if not isinstance(r, dict):
                raise _FieldError("bundle.v_items", "items", n=MAX_BUNDLE_ITEMS)
            item = self._item_row_or_field(c, r.get("item_id"), vid)
            qty = _int(r.get("qty", 1), "items", "bundle.v_item_qty", 1, 10)
            chooses = _bool(r.get("buyer_chooses", False), "items")
            variant_id = r.get("variant_id")
            variants = c.execute("SELECT id FROM merch_variants WHERE item_id = ? AND active = 1", (item["id"],)).fetchall()
            if chooses:
                variant_id = None
            elif variant_id is None:
                if len(variants) != 1:
                    raise _FieldError("bundle.v_item_variant", "items", name=item["name_ro"])
                variant_id = variants[0]["id"]
            elif (not isinstance(variant_id, str)
                  or c.execute("SELECT 1 FROM merch_variants WHERE id = ? AND item_id = ?", (variant_id, item["id"])).fetchone() is None):
                raise _FieldError("bundle.v_item_variant", "items", name=item["name_ro"])
            out.append({"item_id": item["id"], "qty": qty, "buyer_chooses": chooses, "variant_id": variant_id})
        return out

    def _item_row_or_field(self, c, item_id, vid: str):
        if not isinstance(item_id, str) or not ID_RE.match(item_id):
            raise _FieldError("bundle.e_nf_item", "items")
        row = c.execute("SELECT * FROM merch_items WHERE id = ? AND venue_id = ?", (item_id, vid)).fetchone()
        if row is None:
            raise _FieldError("bundle.e_nf_item", "items")
        return row

    @staticmethod
    def _bundle_perks(raw) -> list[dict]:
        if not isinstance(raw, list) or len(raw) > MAX_PERKS:
            raise _FieldError("bundle.v_perks", "perks", n=MAX_PERKS)
        out = []
        for p in raw:
            if not isinstance(p, dict):
                raise _FieldError("bundle.v_perks", "perks", n=MAX_PERKS)
            ro, en = _pair(p, "label", 60, required=True, key="bundle.v_perk_label")
            kind = p.get("station_kind", "bar")
            if kind not in PERK_STATIONS:
                raise _FieldError("bundle.v_station_kind", "perks")
            out.append({"label_ro": ro, "label_en": en, "qty": _int(p.get("qty", 1), "perks", "bundle.v_item_qty", 1, 10),
                        "station_kind": kind})
        return out

    def _bundle_fields(self, c, vid: str, b: dict, current: dict | None) -> dict:
        """The whole bundle, validated: `b` over the current values (a PATCH keeps what it does not name)."""
        cur = current or {}

        def pick(key, default=None):
            return b[key] if key in b else cur.get(key, default)

        names = {k: b[k] for k in ("name", "name_ro", "name_en") if k in b} or \
                {"name_ro": cur.get("name_ro"), "name_en": cur.get("name_en")}
        descs = {k: b[k] for k in ("desc", "desc_ro", "desc_en") if k in b} or \
                {"desc_ro": cur.get("desc_ro", ""), "desc_en": cur.get("desc_en", "")}
        out = {}
        out["name_ro"], out["name_en"] = _pair(names, "name", 80, required=True)
        out["desc_ro"], out["desc_en"] = _pair(descs, "desc", 400, required=False, key="bundle.v_text")
        event_id = pick("event_id")
        if event_id is not None:
            try:
                self.app.owned_event(vid, event_id)
            except ApiError:
                raise _FieldError("bundle.v_event", "event_id") from None
        out["event_id"] = event_id
        out["ticket_qty"] = _int(pick("ticket_qty", 1), "ticket_qty", "bundle.v_int", 0, MAX_QTY)
        out["price_bani"] = _int(pick("price_bani"), "price_bani", "bundle.v_price", 0, bundles_core.MAX_PRICE_BANI)
        value = _opt_int(pick("ticket_value_bani"), "ticket_value_bani", "bundle.v_price", 0, bundles_core.MAX_PRICE_BANI)
        if out["ticket_qty"] == 0:
            value = None
        if value is not None and value > out["price_bani"]:
            raise _FieldError("bundle.v_ticket_value", "ticket_value_bani")
        out["ticket_value_bani"] = value
        out["max_per_order"] = _int(pick("max_per_order", 10), "max_per_order", "bundle.v_int", 1, MAX_QTY)
        out["stock"] = _opt_int(pick("stock"), "stock", "bundle.v_stock", 0, bundles_core.MAX_STOCK)
        out["sale_from"] = self._window(pick("sale_from"), "sale_from")
        out["sale_until"] = self._window(pick("sale_until"), "sale_until")
        if out["sale_from"] and out["sale_until"] and out["sale_until"] <= out["sale_from"]:
            raise _FieldError("bundle.v_window_order", "sale_until")
        out["active"] = _bool(pick("active", True), "active")
        out["items"] = self._bundle_items(c, vid, b["items"]) if "items" in b else None
        out["perks"] = self._bundle_perks(b["perks"]) if "perks" in b else None
        has_items = out["items"] if out["items"] is not None else cur.get("items")
        has_perks = out["perks"] if out["perks"] is not None else cur.get("perks")
        if out["ticket_qty"] == 0 and not has_items and not has_perks:
            raise _FieldError("bundle.v_empty", "ticket_qty")   # no tickets, no items, no perks: nothing to sell
        return out

    def _write_bundle_children(self, c, bundle_id: str, f: dict) -> None:
        if f["items"] is not None:
            c.execute("DELETE FROM bundle_items WHERE bundle_id = ?", (bundle_id,))
            for pos, it in enumerate(f["items"]):
                c.execute("INSERT INTO bundle_items (id, bundle_id, item_id, qty, buyer_chooses, variant_id, position) "
                          "VALUES (?,?,?,?,?,?,?)", (str(uuid.uuid4()), bundle_id, it["item_id"], it["qty"],
                                                    1 if it["buyer_chooses"] else 0, it["variant_id"], pos))
        if f["perks"] is not None:
            c.execute("DELETE FROM bundle_perks WHERE bundle_id = ?", (bundle_id,))
            for pos, p in enumerate(f["perks"]):
                c.execute("INSERT INTO bundle_perks (id, bundle_id, label_ro, label_en, qty, station_kind, position) "
                          "VALUES (?,?,?,?,?,?,?)", (str(uuid.uuid4()), bundle_id, p["label_ro"], p["label_en"], p["qty"],
                                                    p["station_kind"], pos))

    def create_bundle(self, c, vid: str, b: dict) -> str:
        f = self._bundle_fields(c, vid, b, None)
        if c.execute("SELECT COUNT(*) FROM bundles WHERE venue_id = ?", (vid,)).fetchone()[0] >= MAX_BUNDLES:
            raise ApiError(409, "bad_input", "bundle.e_limit_bundles", n=MAX_BUNDLES)
        now, bundle_id = self.now_s(), str(uuid.uuid4())
        c.execute("INSERT INTO bundles (id, venue_id, event_id, name_ro, name_en, desc_ro, desc_en, ticket_qty, price_bani, "
                  "ticket_value_bani, max_per_order, stock, sale_from, sale_until, active, created_at, updated_at) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (bundle_id, vid, f["event_id"], f["name_ro"], f["name_en"], f["desc_ro"], f["desc_en"], f["ticket_qty"],
                   f["price_bani"], f["ticket_value_bani"], f["max_per_order"], f["stock"], f["sale_from"],
                   f["sale_until"], f["active"], now, now))
        self._write_bundle_children(c, bundle_id, f)
        return bundle_id

    def api_bundles_list(self, req):
        vid = self.venue(req)
        c = self.conn()
        rows = c.execute("SELECT * FROM bundles WHERE venue_id = ? ORDER BY active DESC, created_at DESC, id",
                         (vid,)).fetchall()
        return json_response({"bundles": [self.bundle_view(c, r) for r in rows]})

    def api_bundle_create(self, req):
        vid = self.venue(req)
        with self.tx() as c:
            bundle_id = self.create_bundle(c, vid, req.json())
            view = self.bundle_view(c, c.execute("SELECT * FROM bundles WHERE id = ?", (bundle_id,)).fetchone())
        return json_response(view, 201)

    def api_bundle_get(self, req, bundle_id):
        vid = self.venue(req)
        c = self.conn()
        return json_response(self.bundle_view(c, self._bundle_row(c, bundle_id, vid)))

    def api_bundle_update(self, req, bundle_id):
        vid = self.venue(req)
        _need_id(bundle_id, "bundle.e_nf_bundle")
        b = req.json()
        with self.tx() as c:
            row = self._bundle_row(c, bundle_id, vid)
            current = self.bundle_view(c, row)
            f = self._bundle_fields(c, vid, b, current)
            c.execute("UPDATE bundles SET event_id = ?, name_ro = ?, name_en = ?, desc_ro = ?, desc_en = ?, ticket_qty = ?, "
                      "price_bani = ?, ticket_value_bani = ?, max_per_order = ?, stock = ?, sale_from = ?, sale_until = ?, "
                      "active = ?, updated_at = ? WHERE id = ? AND venue_id = ?",
                      (f["event_id"], f["name_ro"], f["name_en"], f["desc_ro"], f["desc_en"], f["ticket_qty"],
                       f["price_bani"], f["ticket_value_bani"], f["max_per_order"], f["stock"], f["sale_from"],
                       f["sale_until"], f["active"], self.now_s(), bundle_id, vid))
            self._write_bundle_children(c, bundle_id, f)
            view = self.bundle_view(c, self._bundle_row(c, bundle_id, vid))
        return json_response(view)

    def api_bundle_delete(self, req, bundle_id):
        vid = self.venue(req)
        _need_id(bundle_id, "bundle.e_nf_bundle")
        with self.tx() as c:
            got = c.execute("UPDATE bundles SET active = 0, updated_at = ? WHERE id = ? AND venue_id = ?",
                            (self.now_s(), bundle_id, vid))
            if got.rowcount != 1:
                raise ApiError(404, "not_found", "bundle.e_nf_bundle")
        return json_response({"id": bundle_id, "active": False})

    # ------------------------------------------------------------------ settings: templates
    def api_templates(self, req):
        self.venue(req)
        lang = req.lang
        return json_response({"templates": [
            {"key": t["key"], "name": t[f"name_{lang}"], "description": t[f"desc_{lang}"],
             "creates_items": [i[f"name_{lang}"] for i in t["items"]]} for t in bundles_text.TEMPLATES]})

    def api_template_apply(self, req, key):
        vid = self.venue(req)
        tpl = next((t for t in bundles_text.TEMPLATES if t["key"] == key), None)
        if tpl is None:
            raise ApiError(404, "not_found", "bundle.e_nf_template")
        with self.tx() as c:
            made = []
            for it in tpl["items"]:
                made.append(self.create_item(c, vid, it))
            body = dict(tpl["bundle"])
            body["items"] = [{"item_id": made[ref], "qty": q, "buyer_chooses": chooses}
                             for ref, q, chooses in tpl["links"]]
            body["active"] = False        # a draft: the venue sets prices and stock, then switches it on
            bundle_id = self.create_bundle(c, vid, body)
            bundle = self.bundle_view(c, c.execute("SELECT * FROM bundles WHERE id = ?", (bundle_id,)).fetchone())
            items = [self.item_view(c, c.execute("SELECT * FROM merch_items WHERE id = ?", (i,)).fetchone()) for i in made]
        return json_response({"bundle": bundle, "items": items}, 201)

    # ------------------------------------------------------------------ the buyer: what can be added to the order
    def _event(self, c, event_id: str):
        return c.execute("SELECT id, venue_id, status, starts_at, price_bani, visibility FROM events WHERE id = ?",
                         (event_id,)).fetchone()

    def _on_sale_bundles(self, c, ev, now_s: str):
        return c.execute(
            "SELECT * FROM bundles WHERE venue_id = ? AND active = 1 AND (event_id IS NULL OR event_id = ?) "
            "AND (sale_from IS NULL OR sale_from <= ?) AND (sale_until IS NULL OR sale_until > ?) "
            "ORDER BY price_bani, created_at, id", (ev["venue_id"], ev["id"], now_s, now_s)).fetchall()

    @staticmethod
    def _variant_options(c, item_id: str, only: str | None = None) -> list[dict]:
        out = []
        for v in c.execute("SELECT * FROM merch_variants WHERE item_id = ? AND active = 1 ORDER BY position, id", (item_id,)):
            if only is not None and v["id"] != only:
                continue
            out.append({"id": v["id"], "label": v["label"], "left": v["stock"],
                        "sold_out": v["stock"] is not None and v["stock"] <= 0})
        return out

    def public_data(self, c, ev, lang: str) -> dict:
        now_s = self.now_s()
        seated = c.execute("SELECT 1 FROM seat_layouts WHERE event_id = ?", (ev["id"],)).fetchone() is not None
        out = {"event_id": ev["id"], "seated": seated, "ticket_price_bani": ev["price_bani"], "max_tickets": MAX_QTY,
               "bundles": [], "addons": []}
        if seated:
            return out
        pick = (lambda r, base: r[f"{base}_{lang}"] or r[f"{base}_ro"])
        for b in self._on_sale_bundles(c, ev, now_s):
            items, ok = [], b["stock"] is None or b["stock"] > 0
            for bi in c.execute("SELECT * FROM bundle_items WHERE bundle_id = ? ORDER BY position, id", (b["id"],)):
                it = c.execute("SELECT * FROM merch_items WHERE id = ?", (bi["item_id"],)).fetchone()
                if it is None or not it["active"]:
                    ok = False
                    continue
                opts = self._variant_options(c, it["id"], None if bi["buyer_chooses"] else bi["variant_id"])
                if not opts or all(o["sold_out"] for o in opts):
                    ok = False
                items.append({"id": bi["id"], "name": pick(it, "name"), "qty": bi["qty"], "option": pick(it, "option_name"),
                              "chooses": bool(bi["buyer_chooses"]), "variants": opts})
            perks = [{"label": pick(p, "label"), "qty": p["qty"], "station_kind": p["station_kind"]}
                     for p in c.execute("SELECT * FROM bundle_perks WHERE bundle_id = ? ORDER BY position, id", (b["id"],))]
            out["bundles"].append({"id": b["id"], "name": pick(b, "name"), "description": pick(b, "desc"),
                                   "price_bani": b["price_bani"], "ticket_qty": b["ticket_qty"],
                                   "max_per_order": b["max_per_order"], "left": b["stock"], "sold_out": not ok,
                                   "items": items, "perks": perks})
        for it in c.execute("SELECT * FROM merch_items WHERE venue_id = ? AND active = 1 AND addon = 1 "
                            "ORDER BY category, name_ro, id", (ev["venue_id"],)):
            opts = self._variant_options(c, it["id"])
            if opts:
                out["addons"].append({"id": it["id"], "name": pick(it, "name"), "description": pick(it, "desc"),
                                      "price_bani": it["price_bani"], "option": pick(it, "option_name"),
                                      "category": it["category"], "variants": opts})
        return out

    def api_public_bundles(self, req, event_id):
        ev = self.app._public_event(req, event_id, req.headers.get("x-invite-token") or req.query.get("invite"))
        return json_response(self.public_data(self.conn(), ev, req.lang))

    def api_public_quote(self, req, event_id):
        self._quote_rl.check(req.ip)
        self._quote_rl.add(req.ip)
        ev = self.app._public_event(req, event_id, req.headers.get("x-invite-token") or req.query.get("invite"))
        b = req.json()
        qty = b.get("qty", 0)
        if isinstance(qty, bool) or not isinstance(qty, int) or not 0 <= qty <= MAX_QTY:
            raise ApiError(400, "bad_input", "api.v_qty")
        try:
            plan = self.core.plan(self.conn(), ev, qty, b.get("lines", []), self.now_s(), take=False)
        except BundleError as e:
            raise _BundleApiError(e) from None
        q = pricing.quote_subtotal(plan.subtotal)
        return json_response({"tickets": plan.tickets, "subtotal_bani": q.subtotal, "buyer_fee_bani": q.buyer_fee,
                              "total_bani": q.total, "lines": self.line_texts(plan.lines, req.lang)})

    @staticmethod
    def line_texts(lines: list[dict], lang: str) -> list[dict]:
        """Lines as the buyer reads them: a name, the chosen options, quantity and prices."""
        out = []
        for ln in lines:
            name = ln.get(f"name_{lang}") or ln["name_ro"]
            detail = []
            for it in ln.get("items", []):
                if ln["kind"] == "addon":
                    break
                nm = it.get(f"name_{lang}") or it["name_ro"]
                detail.append(f"{nm} ({it['variant_label']})" if it["variant_label"] else nm)
            label = ln["variant_label"] if ln["kind"] == "addon" else ""
            out.append({"kind": ln["kind"], "name": name, "variant": label, "detail": detail, "qty": ln["qty"],
                        "unit_price_bani": ln["unit_price_bani"], "total_bani": ln["unit_price_bani"] * ln["qty"]})
        return out

    # ------------------------------------------------------------------ the buyer: checkout with lines
    def checkout(self, req):
        """POST /api/checkout. A body without `lines` goes to the handler that was there before, untouched."""
        body = self._peek(req)
        if body is None or body.get("lines") is None:      # no lines (or null): the checkout as it always was
            return self.previous_checkout(req)
        app = self.app
        app.rl["checkout"].check(req.ip)
        app.rl["checkout"].add(req.ip)
        event_id = app.need_id(body.get("event_id"))
        who = app.buyer_details(body)
        qty = body.get("qty", 0)
        if isinstance(qty, bool) or not isinstance(qty, int) or not 0 <= qty <= MAX_QTY:
            raise ApiError(400, "bad_input", "api.v_qty")
        idem = body.get("idempotency_key")
        if not isinstance(idem, str) or not IDEM_RE.match(idem):
            raise ApiError(400, "bad_input", "api.v_idem")
        invite = body.get("invite_token")
        if invite is not None and (not isinstance(invite, str) or len(invite) > 128):
            raise ApiError(400, "bad_input", "api.v_invite")
        app.rl["invite_fail"].check(req.ip)
        try:
            ev = self.engine.get_event(event_id, invite)
            app.need_phone(who, ev)
            order = self.engine.reserve(event_id, who["email"], qty, idem, invite_token=invite, buyer_name=who["name"],
                                        buyer_phone=who["phone"], lines=body["lines"])
            if order["total_bani"] > 0 and app.provider is None and order["status"] == "pending":
                self.engine.cancel_order(order["id"])
                raise ApiError(503, "payments_unavailable", "api.no_payments")
        except BundleError as e:
            raise _BundleApiError(e) from None
        except EngineError as e:
            if e.code == "forbidden" and "too many" not in e.message:
                app.rl["invite_fail"].add(req.ip)
            raise app.from_engine(e, hide_forbidden=True) from None
        app._remember_event(ev)
        with app._lock:
            if len(app._order_lang) > 5000:
                app._order_lang.clear()
            app._order_lang[order["id"]] = req.lang
        payment = None
        if order["status"] == "paid":
            app.save_email(order["id"], req.lang)
            order = self.engine.get_order(order["id"])
        elif order["status"] == "pending":
            payment = dict(app.provider.create_checkout(order))
            payment["test_mode"] = app.test_mode()
        view = app.order_view(order, payment=payment, event=app._event_summary(ev))
        view["lines"] = self.line_texts(order.get("lines", []), req.lang)
        return json_response(view)

    @staticmethod
    def _peek(req):
        try:
            if not req.headers.get("content-type", "").lower().startswith("application/json"):
                return None
            data = json.loads(req.body().decode("utf-8"))
        except (ApiError, ValueError, UnicodeDecodeError, RecursionError):
            return None
        return data if isinstance(data, dict) else None

    # ------------------------------------------------------------------ vouchers of an order
    def api_order_vouchers(self, req, order_id):
        order = self.engine.get_order(order_id)            # not_found for an unknown id
        out = []
        if order["status"] == "paid":
            for v in self.core.vouchers_for(self.conn(), order["id"]):
                out.append(self.voucher_json(v, req.lang))
        return json_response({"order_id": order["id"], "vouchers": out})

    @staticmethod
    def voucher_json(v: dict, lang: str) -> dict:
        return {"id": v["id"], "kind": v["kind"], "label": v[f"label_{lang}"] or v["label_ro"],
                "variant_label": v["variant_label"], "station_kind": v["station_kind"], "status": v["status"],
                "redeemed_at": v["redeemed_at"], "token": v["token"]}

    # ------------------------------------------------------------------ the venue's dashboard: pack list, redemptions
    def api_overview(self, req):
        vid = self.venue(req)
        c = self.conn()
        out = []
        for row in self.engine.venue_dashboard(vid)["events"]:
            ev = row["event"]
            pack = self.core.pack_list(c, ev["id"])
            counts = self.core.voucher_counts(c, ev["id"])
            if pack or counts["perk"]["total"] or counts["merch"]["total"]:
                out.append({"event_id": ev["id"], "title": ev["title"], "pack_list": pack, "vouchers": counts})
        return json_response({"events": out})

    # ------------------------------------------------------------------ the event page
    def event_hook(self, req, view: dict) -> dict | None:
        """The bundle picker on /e/<id>: a mount point, a stylesheet and a script; nothing at all when the event has no
        bundle or add-on on sale, or has reserved seating (the page is then exactly what it was)."""
        c = self.conn()
        ev = self._event(c, view["id"])
        if ev is None or c.execute("SELECT 1 FROM seat_layouts WHERE event_id = ?", (ev["id"],)).fetchone() is not None:
            return None
        if not self._on_sale_bundles(c, ev, self.now_s()) and c.execute(
                "SELECT 1 FROM merch_items WHERE venue_id = ? AND active = 1 AND addon = 1 LIMIT 1",
                (ev["venue_id"],)).fetchone() is None:
            return None
        lang = req.lang
        url = pages.esc(f"/api/public/events/{ev['id']}/bundles")
        quote = pages.esc(f"/api/public/events/{ev['id']}/bundle-quote")
        mount = (f'<section class="card bundles" id="bundles" aria-labelledby="bundles-h" hidden data-url="{url}" '
                 f'data-quote-url="{quote}"><h2 id="bundles-h">{pages.L(lang, "bundle.pick_h")}</h2>'
                 f'<p class="hint">{pages.L(lang, "bundle.pick_help")}</p>'
                 f'<div id="bundles-list"></div><div id="bundles-cart"></div>'
                 f'<p class="msg" id="bundles-msg" role="status"></p></section>')
        return {"head": '<link rel="stylesheet" href="/static/bundles.css">', "bundles": mount, "scripts": ("bundles.js",)}

    # ------------------------------------------------------------------ the ticket page
    def ticket_hook(self, lang: str, order: dict, event: dict | None) -> dict:
        """'Your order' and 'Included with your ticket' (one QR per voucher) under the tickets of a paid order with lines."""
        if order.get("status") != "paid" or not order.get("lines"):
            return {}
        L, esc = pages.L, pages.esc
        rows = []
        for ln in order["lines"]:
            texts = self.line_texts([ln], lang)[0]
            extra = ", ".join(texts["detail"]) if texts["detail"] else texts["variant"]
            rows.append(f'<li><span>{esc(texts["qty"])} &times; {esc(texts["name"])}'
                        f'{(" (" + esc(extra) + ")") if extra else ""}</span>'
                        f'<strong>{esc(pages.money(texts["total_bani"], lang))}</strong></li>')
        summary = (f'<section class="card order-lines" aria-labelledby="ol-h"><h2 id="ol-h">{L(lang, "bundle.order_h")}</h2>'
                   f'<ul class="plain order-list">{"".join(rows)}</ul></section>')
        vouchers = self.core.vouchers_for(self.conn(), order["id"])
        cards = []
        for n, v in enumerate(vouchers, 1):
            label = v[f"label_{lang}"] or v["label_ro"]
            where = L(lang, f"bundle.where_{v['station_kind']}")
            if v["status"] == "unused":
                body = (f'<div class="qr" data-token="{esc(v["token"])}" role="img" '
                        f'aria-label="{L(lang, "bundle.qr_label", n=n)}"></div>'
                        f'<p class="qr-fail muted" hidden>{L(lang, "ticket.noqr")}</p>'
                        f'<code class="code">{esc(v["token"])}</code>')
                state = ""
            else:
                body = ""
                state = (f'<span class="badge{" bad" if v["status"] == "void" else ""}">'
                         f'{L(lang, "bundle.state_" + v["status"])}</span>')
            cards.append(f'<li class="card ticket voucher"><h3>{esc(label)} {state}</h3>'
                         f'<p class="voucher-where">{where}</p>{body}</li>')
        after = ""
        if cards:
            after = (f'<section class="vouchers" aria-labelledby="inc-h"><h2 id="inc-h">{L(lang, "bundle.included_h")}</h2>'
                     f'<p class="muted">{L(lang, "bundle.included_p")}</p>'
                     f'<ul class="tickets">{"".join(cards)}</ul></section>')
        return {"after": summary + after, "styles": ("bundles.css",)}

    # ------------------------------------------------------------------ the settings page
    def page_settings(self, req):
        lang = req.lang
        L = pages.L
        body = f"""
<h1>{L(lang, 'bundle.settings_h')}</h1>
<section id="login" class="card" aria-labelledby="dl-h">
  <h2 id="dl-h">{L(lang, 'dash.key_h')}</h2>
  <p class="muted">{L(lang, 'dash.key_p')}</p>
  <form id="f-login" novalidate>
    {pages._field(lang, 'key', 'dash.key_l', type_='password', extra='autocomplete="off" maxlength="256" required')}
    <p class="error" id="login-err" role="alert"></p>
    <button class="btn primary" type="submit">{L(lang, 'dash.key_btn')}</button>
  </form>
</section>
<div id="board" hidden>
  <p class="right"><button class="btn small" type="button" id="logout">{L(lang, 'dash.logout')}</button></p>
  <div class="tabs" role="tablist" aria-label="{L(lang, 'bundle.tabs')}">
    <button type="button" class="tab" role="tab" id="tab-items" aria-controls="panel-items" aria-selected="true">{L(lang, 'bundle.tab_items')}</button>
    <button type="button" class="tab" role="tab" id="tab-bundles" aria-controls="panel-bundles" aria-selected="false" tabindex="-1">{L(lang, 'bundle.tab_bundles')}</button>
    <button type="button" class="tab" role="tab" id="tab-stations" aria-controls="panel-stations" aria-selected="false" tabindex="-1">{L(lang, 'bundle.tab_stations')}</button>
  </div>
  <section id="panel-items" role="tabpanel" aria-labelledby="tab-items" class="panel"></section>
  <section id="panel-bundles" role="tabpanel" aria-labelledby="tab-bundles" class="panel" hidden></section>
  <section id="panel-stations" role="tabpanel" aria-labelledby="tab-stations" class="panel" hidden></section>
</div>
<p class="error" id="board-err" role="alert"></p>
"""
        markup = pages.layout(lang, i18n.tr(lang, "bundle.settings_h"), body,
                              scripts=("bundles.js", "settings.js"), noindex=True, page="settings",
                              styles=("bundles.css",))
        return self.app.page(req, markup, private=True)


# --------------------------------------------------------------------------- route table

def routes(app):
    b = Bundles(app)
    app._bundles_ext = b
    app.event_media_hooks.append(b.event_hook)
    app.ticket_hooks.append(b.ticket_hook)
    # POST /api/checkout: bodies with `lines` are ours, everything else goes to whatever handled it before this extension
    prev = next((h for m, rx, h in app.routes if m == "POST" and rx.fullmatch("/api/checkout")), None)
    b.previous_checkout = prev or app.api_checkout
    i = r"([A-Za-z0-9-]{1,64})"
    return [
        ("GET", r"/settings", b.page_settings),
        ("GET", r"/api/merch/items", b.api_items_list),
        ("POST", r"/api/merch/items", b.api_item_create),
        ("GET", rf"/api/merch/items/{i}", b.api_item_get),
        ("PATCH", rf"/api/merch/items/{i}", b.api_item_update),
        ("PUT", rf"/api/merch/items/{i}", b.api_item_update),
        ("DELETE", rf"/api/merch/items/{i}", b.api_item_delete),
        ("POST", rf"/api/merch/items/{i}/variants", b.api_variant_create),
        ("PATCH", rf"/api/merch/variants/{i}", b.api_variant_update),
        ("PUT", rf"/api/merch/variants/{i}", b.api_variant_update),
        ("DELETE", rf"/api/merch/variants/{i}", b.api_variant_delete),
        ("GET", r"/api/bundles", b.api_bundles_list),
        ("POST", r"/api/bundles", b.api_bundle_create),
        ("GET", r"/api/bundles/templates", b.api_templates),
        ("POST", r"/api/bundles/templates/([a-z_]{1,32})", b.api_template_apply),
        ("GET", r"/api/bundles/overview", b.api_overview),
        ("GET", rf"/api/bundles/{i}", b.api_bundle_get),
        ("PATCH", rf"/api/bundles/{i}", b.api_bundle_update),
        ("PUT", rf"/api/bundles/{i}", b.api_bundle_update),
        ("DELETE", rf"/api/bundles/{i}", b.api_bundle_delete),
        ("GET", rf"/api/public/events/{i}/bundles", b.api_public_bundles),
        ("POST", rf"/api/public/events/{i}/bundle-quote", b.api_public_quote),
        ("POST", r"/api/checkout", b.checkout),
        ("GET", rf"/api/orders/{i}/vouchers", b.api_order_vouchers),
    ]
