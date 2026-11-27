"""Bundles, merch variants and vouchers: the data and the rules behind kronvenue/ext_bundles.py. No HTTP in here.

What exists
  merch_items / merch_variants   the venue's catalogue. An item has an optional option (Size, Format) and one or more
                                 variants (M, 'Vinyl 12" black'); a variant carries its own stock (NULL = unlimited).
  bundles / bundle_items / bundle_perks   a fixed-price pack of tickets, items and perks (a free drink, ...).
  order_lines / order_line_items / order_meta   what an order bought (names, prices and the chosen variant are SNAPSHOTS).
  vouchers                       one signed QR per perk unit and per merch unit, redeemed at a station (ext_stations.py).

How it plugs into the engine (kronvenue/engine.py): `Engine.lines` is an object with the methods of `BundleCore`. The
engine calls them inside its own transaction, so stock, the order and the lines commit or roll back together:
  plan / record     Engine.reserve(..., lines=[...])   (stock is taken with conditional UPDATEs, never below zero)
  release           the hold ran out, or the order was cancelled / voided while unpaid (stock goes back)
  reclaim           a late payment on an expired order takes the stock again, or reports that it is gone
  commission_prices Engine.confirm_paid: the ticket part of the order, one price per ticket
  on_paid           vouchers are issued (once)
  on_void           a paid order is refunded: unused vouchers are void, unredeemed merch goes back on the shelf

Money: integer bani. The platform commission applies to the TICKET PART only (`ticket_value_bani` of a bundle, split
over its tickets); merch and consumption carry none. The buyer fee is computed by pricing.quote_subtotal on the whole
amount charged (done by the engine). Nothing here changes a pricing rule.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from dataclasses import dataclass, field

from . import db, pricing, tokens
from .engine import MAX_QTY, EngineError

# What a bundle is. The configurator in /settings creates the first four; 'custom' is a bundle made by hand (the older form).
#   food         food & drinks pre-order, NO ticket: vouchers for the bar. Items are concession items only.
#   ticket_food  tickets + food & drinks and/or perks (a free drink)
#   ticket_merch tickets + merch (T-shirt, vinyl, stationery), the buyer may choose size or format
#   family       a pack of VARIABLE size: the venue sets which sizes are offered and a price for each (bundle_sizes)
KINDS = ("custom", "food", "ticket_food", "ticket_merch", "family")
FOOD_CATEGORY = "concession"
CATEGORIES = ("merch", "stationery", "media", "concession", "other")
PERK_STATIONS = ("bar", "merch", "other")
STATION_KINDS = ("bar", "merch", "door-merch")
MAX_LINES = 20
MAX_VOUCHERS_PER_ORDER = 200
MAX_PRICE_BANI = 100_000_000
MAX_STOCK = 1_000_000
ID_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS merch_items (
  id             TEXT PRIMARY KEY,
  venue_id       TEXT NOT NULL REFERENCES venues(id),
  name_ro        TEXT NOT NULL,
  name_en        TEXT NOT NULL,
  desc_ro        TEXT NOT NULL DEFAULT '',
  desc_en        TEXT NOT NULL DEFAULT '',
  category       TEXT NOT NULL CHECK (category IN ('merch','stationery','media','concession','other')),
  price_bani     INTEGER NOT NULL CHECK (price_bani >= 0),
  vat_rate_bps   INTEGER NOT NULL DEFAULT 0 CHECK (vat_rate_bps BETWEEN 0 AND 10000),
  option_name_ro TEXT NOT NULL DEFAULT '',
  option_name_en TEXT NOT NULL DEFAULT '',
  addon          INTEGER NOT NULL DEFAULT 0 CHECK (addon IN (0,1)),
  active         INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0,1)),
  age_restricted INTEGER NOT NULL DEFAULT 0 CHECK (age_restricted IN (0,1)),   -- "contains alcohol (18+)", ticked by the venue
  created_at     TEXT NOT NULL,
  updated_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS merch_items_venue ON merch_items (venue_id, active);

CREATE TABLE IF NOT EXISTS merch_variants (
  id       TEXT PRIMARY KEY,
  item_id  TEXT NOT NULL REFERENCES merch_items(id),
  venue_id TEXT NOT NULL,
  label    TEXT NOT NULL,
  sku      TEXT,
  stock    INTEGER CHECK (stock IS NULL OR stock >= 0),
  position INTEGER NOT NULL DEFAULT 0,
  active   INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0,1))
);
CREATE INDEX IF NOT EXISTS merch_variants_item ON merch_variants (item_id, position);

CREATE TABLE IF NOT EXISTS bundles (
  id                TEXT PRIMARY KEY,
  venue_id          TEXT NOT NULL REFERENCES venues(id),
  event_id          TEXT REFERENCES events(id),
  name_ro           TEXT NOT NULL,
  name_en           TEXT NOT NULL,
  desc_ro           TEXT NOT NULL DEFAULT '',
  desc_en           TEXT NOT NULL DEFAULT '',
  kind              TEXT NOT NULL DEFAULT 'custom' CHECK (kind IN ('custom','food','ticket_food','ticket_merch','family')),
  note_ro           TEXT NOT NULL DEFAULT '',
  note_en           TEXT NOT NULL DEFAULT '',
  ticket_qty        INTEGER NOT NULL CHECK (ticket_qty BETWEEN 0 AND 10),
  price_bani        INTEGER NOT NULL CHECK (price_bani >= 0),
  ticket_value_bani INTEGER CHECK (ticket_value_bani IS NULL OR ticket_value_bani >= 0),
  max_per_order     INTEGER NOT NULL DEFAULT 10 CHECK (max_per_order BETWEEN 1 AND 10),
  stock             INTEGER CHECK (stock IS NULL OR stock >= 0),
  sale_from         TEXT,
  sale_until        TEXT,
  active            INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0,1)),
  created_at        TEXT NOT NULL,
  updated_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS bundles_venue ON bundles (venue_id, event_id);

CREATE TABLE IF NOT EXISTS bundle_items (
  id            TEXT PRIMARY KEY,
  bundle_id     TEXT NOT NULL REFERENCES bundles(id),
  item_id       TEXT NOT NULL REFERENCES merch_items(id),
  qty           INTEGER NOT NULL CHECK (qty BETWEEN 1 AND 10),
  buyer_chooses INTEGER NOT NULL DEFAULT 0 CHECK (buyer_chooses IN (0,1)),
  variant_id    TEXT REFERENCES merch_variants(id),
  position      INTEGER NOT NULL DEFAULT 0,
  per_person    INTEGER NOT NULL DEFAULT 0 CHECK (per_person IN (0,1))
);
CREATE INDEX IF NOT EXISTS bundle_items_bundle ON bundle_items (bundle_id, position);

-- A family or group pack of VARIABLE size: one row per size on offer, with its own price and (optionally) its own ticket part.
CREATE TABLE IF NOT EXISTS bundle_sizes (
  id                TEXT PRIMARY KEY,
  bundle_id         TEXT NOT NULL REFERENCES bundles(id),
  size              INTEGER NOT NULL CHECK (size BETWEEN 1 AND 10),
  price_bani        INTEGER NOT NULL CHECK (price_bani >= 0),
  ticket_value_bani INTEGER CHECK (ticket_value_bani IS NULL OR ticket_value_bani >= 0),
  UNIQUE (bundle_id, size)
);

CREATE TABLE IF NOT EXISTS bundle_perks (
  id           TEXT PRIMARY KEY,
  bundle_id    TEXT NOT NULL REFERENCES bundles(id),
  label_ro     TEXT NOT NULL,
  label_en     TEXT NOT NULL,
  qty          INTEGER NOT NULL CHECK (qty BETWEEN 1 AND 10),
  station_kind TEXT NOT NULL CHECK (station_kind IN ('bar','merch','other')),
  position     INTEGER NOT NULL DEFAULT 0,
  per_person   INTEGER NOT NULL DEFAULT 0 CHECK (per_person IN (0,1)),
  age_restricted INTEGER NOT NULL DEFAULT 0 CHECK (age_restricted IN (0,1))
);
CREATE INDEX IF NOT EXISTS bundle_perks_bundle ON bundle_perks (bundle_id, position);

CREATE TABLE IF NOT EXISTS order_meta (
  order_id  TEXT PRIMARY KEY REFERENCES orders(id),
  lines_sig TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS order_lines (
  id                TEXT PRIMARY KEY,
  order_id          TEXT NOT NULL REFERENCES orders(id),
  seq               INTEGER NOT NULL,
  kind              TEXT NOT NULL CHECK (kind IN ('tickets','bundle','addon')),
  bundle_id         TEXT,
  item_id           TEXT,
  variant_id        TEXT,
  qty               INTEGER NOT NULL CHECK (qty > 0),
  unit_price_bani   INTEGER NOT NULL CHECK (unit_price_bani >= 0),
  ticket_qty        INTEGER NOT NULL DEFAULT 0,
  ticket_value_bani INTEGER NOT NULL DEFAULT 0,
  name_ro           TEXT NOT NULL,
  name_en           TEXT NOT NULL,
  variant_label     TEXT NOT NULL DEFAULT '',
  perks_json        TEXT NOT NULL DEFAULT '[]',
  stock_taken       INTEGER NOT NULL DEFAULT 0 CHECK (stock_taken IN (0,1)),
  size              INTEGER                                        -- people in a family pack (NULL for everything else)
);
CREATE INDEX IF NOT EXISTS order_lines_order ON order_lines (order_id, seq);

CREATE TABLE IF NOT EXISTS order_line_items (
  id              TEXT PRIMARY KEY,
  line_id         TEXT NOT NULL REFERENCES order_lines(id),
  order_id        TEXT NOT NULL,
  item_id         TEXT NOT NULL,
  variant_id      TEXT NOT NULL,
  qty             INTEGER NOT NULL CHECK (qty > 0),
  unit_price_bani INTEGER NOT NULL,
  name_ro         TEXT NOT NULL,
  name_en         TEXT NOT NULL,
  option_ro       TEXT NOT NULL DEFAULT '',
  option_en       TEXT NOT NULL DEFAULT '',
  variant_label   TEXT NOT NULL DEFAULT '',
  category        TEXT NOT NULL,
  age_restricted  INTEGER NOT NULL DEFAULT 0 CHECK (age_restricted IN (0,1))   -- the item's flag when it was bought
);
CREATE INDEX IF NOT EXISTS order_line_items_order ON order_line_items (order_id);
CREATE INDEX IF NOT EXISTS order_line_items_variant ON order_line_items (variant_id);

CREATE TABLE IF NOT EXISTS vouchers (
  id            TEXT PRIMARY KEY,
  order_id      TEXT NOT NULL REFERENCES orders(id),
  event_id      TEXT NOT NULL REFERENCES events(id),
  line_id       TEXT,
  kind          TEXT NOT NULL CHECK (kind IN ('perk','merch')),
  label_ro      TEXT NOT NULL,
  label_en      TEXT NOT NULL,
  item_id       TEXT,
  variant_id    TEXT,
  variant_label TEXT NOT NULL DEFAULT '',
  station_kind  TEXT NOT NULL CHECK (station_kind IN ('bar','merch','other')),
  status        TEXT NOT NULL DEFAULT 'unused' CHECK (status IN ('unused','redeemed','void')),
  redeemed_at   TEXT,
  station_id    TEXT,
  created_at    TEXT NOT NULL,
  age_restricted INTEGER NOT NULL DEFAULT 0 CHECK (age_restricted IN (0,1))    -- staff must check age (kronvenue/age.py)
);
CREATE INDEX IF NOT EXISTS vouchers_order ON vouchers (order_id);
CREATE INDEX IF NOT EXISTS vouchers_event ON vouchers (event_id, status);

-- What the buyer ticked at checkout ("I confirm that I am 18 or older"), kept with the order: which age, why it was asked, the
-- version of the wording and the exact sentence in the buyer's language, and when. Written right after the order is made (a
-- replay of the same checkout writes it once). An order that needed no confirmation has no row.
CREATE TABLE IF NOT EXISTS age_confirmations (
  order_id        TEXT PRIMARY KEY REFERENCES orders(id),
  age             INTEGER NOT NULL CHECK (age IN (16, 18)),
  reason          TEXT NOT NULL CHECK (reason IN ('item', 'event', 'both')),
  wording_version TEXT NOT NULL,
  wording         TEXT NOT NULL,
  lang            TEXT NOT NULL,
  confirmed_at    TEXT NOT NULL
);
"""


# Columns added after the first release of these tables (bundle types, family packs, per-person items). A database made
# before them gets them here ("add column if missing"). Mirrored for PostgreSQL in migrations/006_food_orders.sql.
ADDED_COLUMNS = (
    ("bundles", "kind", "TEXT NOT NULL DEFAULT 'custom' CHECK (kind IN ('custom','food','ticket_food','ticket_merch','family'))"),
    ("bundles", "note_ro", "TEXT NOT NULL DEFAULT ''"),
    ("bundles", "note_en", "TEXT NOT NULL DEFAULT ''"),
    ("bundle_items", "per_person", "INTEGER NOT NULL DEFAULT 0 CHECK (per_person IN (0,1))"),
    ("bundle_perks", "per_person", "INTEGER NOT NULL DEFAULT 0 CHECK (per_person IN (0,1))"),
    ("order_lines", "size", "INTEGER"),
    # the age check (kronvenue/age.py); mirrored in migrations/007_age_check.sql
    ("merch_items", "age_restricted", "INTEGER NOT NULL DEFAULT 0 CHECK (age_restricted IN (0,1))"),
    ("bundle_perks", "age_restricted", "INTEGER NOT NULL DEFAULT 0 CHECK (age_restricted IN (0,1))"),
    ("order_line_items", "age_restricted", "INTEGER NOT NULL DEFAULT 0 CHECK (age_restricted IN (0,1))"),
    ("vouchers", "age_restricted", "INTEGER NOT NULL DEFAULT 0 CHECK (age_restricted IN (0,1))"),
)


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the tables if they do not exist and add the columns an older copy lacks (idempotent). Never call it inside a
    transaction: executescript commits."""
    conn.executescript(SCHEMA)
    for table, column, decl in ADDED_COLUMNS:
        if column in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
            continue
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        except sqlite3.OperationalError as e:   # another process added it between the check and the ALTER
            if "duplicate column" not in str(e).lower():
                raise


def attach(engine) -> "BundleCore":
    """Give `engine` its bundle hook (once) and make sure the tables exist. Safe to call again."""
    core = getattr(engine, "lines", None)
    if core is None:
        conn = db.connect(engine.db_path)
        try:
            ensure_schema(conn)
        finally:
            conn.close()
        core = BundleCore(engine._master)
        engine.lines = core
    return core


class BundleError(EngineError):
    """A business-rule failure with a localisable message: `key` is an i18n key, `params` fill it. A parameter that has
    `_ro` and `_en` forms (names snapshotted in both languages) is resolved for the language asked for."""

    def __init__(self, code: str, message: str, key: str, **params):
        super().__init__(code, message)
        self.key, self.params = key, params

    def text(self, lang: str) -> str:
        from . import i18n
        plain = {k: v for k, v in self.params.items() if not (k.endswith("_ro") or k.endswith("_en"))}
        for k, v in self.params.items():
            if k.endswith("_ro") and k[:-3] not in plain:
                plain[k[:-3]] = self.params.get(f"{k[:-3]}_{lang}", v)
        return i18n.tr(lang, self.key, **plain)


def _bad(message: str, key: str, **params) -> BundleError:
    return BundleError("bad_input", message, key, **params)


# --------------------------------------------------------------------------- the request lines

def normalize_lines(lines) -> list[dict]:
    """Check the SHAPE of the `lines` of a checkout and return them in a canonical form.
    bundle: {"kind": "bundle", "bundle_id", "qty": 1-10, "choices": {bundle_item_id: variant_id}, "size": 1-10}
            (`size` only for a family pack: how many people; it must be one of the sizes the venue offers)
    addon:  {"kind": "addon", "item_id", "variant_id", "qty": 1-10}"""
    if not isinstance(lines, list) or len(lines) > MAX_LINES:
        raise _bad(f"lines must be a list (max {MAX_LINES})", "bundle.err_lines", n=MAX_LINES)
    out = []
    for ln in lines:
        if not isinstance(ln, dict):
            raise _bad("a line must be an object", "bundle.err_line")
        qty = ln.get("qty")
        if isinstance(qty, bool) or not isinstance(qty, int) or not 1 <= qty <= MAX_QTY:
            raise _bad(f"a line quantity must be between 1 and {MAX_QTY}", "bundle.err_line_qty", n=MAX_QTY)
        kind = ln.get("kind")
        if kind == "bundle":
            bid, choices, size = ln.get("bundle_id"), ln.get("choices", {}), ln.get("size")
            if set(ln) - {"kind", "bundle_id", "qty", "choices", "size"} or not isinstance(bid, str) or not ID_RE.match(bid):
                raise _bad("a bundle line is not valid", "bundle.err_line")
            if not isinstance(choices, dict) or len(choices) > 20 or not all(
                    isinstance(k, str) and ID_RE.match(k) and isinstance(v, str) and ID_RE.match(v)
                    for k, v in choices.items()):
                raise _bad("the choices of a bundle line are not valid", "bundle.err_line")
            if "size" in ln and (isinstance(size, bool) or not isinstance(size, int)
                                 or not pricing.FAMILY_MIN_SIZE <= size <= pricing.FAMILY_MAX_SIZE):
                raise _bad("the size of a pack must be a whole number of people", "bundle.err_line")
            norm = {"kind": "bundle", "bundle_id": bid, "qty": qty, "choices": dict(sorted(choices.items()))}
            if size is not None:
                norm["size"] = size
            out.append(norm)
        elif kind == "addon":
            iid, vid = ln.get("item_id"), ln.get("variant_id")
            if set(ln) - {"kind", "item_id", "variant_id", "qty"} or not all(
                    isinstance(x, str) and ID_RE.match(x) for x in (iid, vid)):
                raise _bad("an add-on line is not valid", "bundle.err_line")
            out.append({"kind": "addon", "item_id": iid, "variant_id": vid, "qty": qty})
        else:
            raise _bad("a line must be a bundle or an add-on", "bundle.err_line")
    return out


def signature(plain_qty: int, lines: list[dict]) -> str:
    """What an idempotency-key replay must repeat exactly: the plain ticket count and the (order-independent) lines."""
    canon = sorted(json.dumps(ln, sort_keys=True, separators=(",", ":")) for ln in lines)
    return hashlib.sha256(json.dumps([plain_qty, canon], separators=(",", ":")).encode()).hexdigest()


def split_value(value: int, n: int) -> list[int]:
    """`value` bani spread over `n` tickets, the bani that do not divide go one each to the first tickets."""
    if n <= 0:
        return []
    base, rem = divmod(value, n)
    return [base + 1] * rem + [base] * (n - rem)


def default_ticket_value(price: int, ticket_qty: int, declared, items_total: int) -> int:
    """The ticket part of ONE bundle: what the venue declared, else the price minus the items; never below 0, never above
    the price; 0 for a bundle without tickets."""
    if ticket_qty <= 0:
        return 0
    value = declared if declared is not None else price - items_total
    return max(0, min(price, value))


@dataclass
class Plan:
    tickets: int = 0
    subtotal: int = 0
    lines: list = field(default_factory=list)
    age_restricted: bool = False   # some item or perk of the order is marked "contains alcohol (18+)"


class BundleCore:
    def __init__(self, master: bytes):
        self._master = bytes(master)

    @staticmethod
    def normalize(lines) -> list[dict]:
        return normalize_lines(lines)

    @staticmethod
    def signature(plain_qty: int, lines: list[dict]) -> str:
        return signature(plain_qty, lines)

    # ------------------------------------------------------------------ reading
    @staticmethod
    def _variant(c, cache: dict, variant_id: str):
        if variant_id not in cache:
            cache[variant_id] = c.execute(
                "SELECT v.id AS vid, v.item_id, v.label, v.stock, v.active AS vactive, i.* FROM merch_variants v "
                "JOIN merch_items i ON i.id = v.item_id WHERE v.id = ?", (variant_id,)).fetchone()
        return cache[variant_id]

    @staticmethod
    def _item_snapshot(row, variant_label: str, qty: int) -> dict:
        return {"item_id": row["item_id"] if "item_id" in row.keys() else row["id"], "variant_id": row["vid"],
                "qty": qty, "unit_price_bani": row["price_bani"], "name_ro": row["name_ro"], "name_en": row["name_en"],
                "option_ro": row["option_name_ro"], "option_en": row["option_name_en"],
                "variant_label": variant_label, "category": row["category"],
                "age_restricted": int(row["age_restricted"]) if "age_restricted" in row.keys() else 0}

    # ------------------------------------------------------------------ planning (inside the engine's transaction)
    def plan(self, c, ev, plain_qty: int, lines, now_s: str, take: bool = True) -> Plan:
        """Validate the lines of an order for event row `ev`, price them and (take=True) take the stock with
        conditional UPDATEs. A failure raises BundleError and the caller's transaction rolls everything back.
        take=False prices without touching the stock (the quote shown to the buyer)."""
        if c.execute("SELECT 1 FROM seat_layouts WHERE event_id = ?", (ev["id"],)).fetchone() is not None:
            raise BundleError("bad_input", "bundles are not available for events with reserved seating",
                              "bundle.err_seated")
        parsed = normalize_lines(lines)
        plan = Plan()
        price = ev["price_bani"]
        if plain_qty:
            plan.lines.append({"kind": "tickets", "bundle_id": None, "item_id": None, "variant_id": None,
                               "qty": plain_qty, "unit_price_bani": price, "ticket_qty": 1, "ticket_value_bani": price,
                               "name_ro": "Bilet", "name_en": "Ticket", "variant_label": "", "perks": [], "items": []})
            plan.tickets += plain_qty
            plan.subtotal += price * plain_qty
        per_bundle: dict[str, int] = {}
        for ln in parsed:
            if ln["kind"] == "bundle":
                per_bundle[ln["bundle_id"]] = per_bundle.get(ln["bundle_id"], 0) + ln["qty"]
        bundles = {}
        for bid, total in per_bundle.items():
            b = c.execute("SELECT * FROM bundles WHERE id = ?", (bid,)).fetchone()
            # another venue's bundle, a bundle of another event and a missing one all look the same
            if b is None or b["venue_id"] != ev["venue_id"] or b["event_id"] not in (None, ev["id"]):
                raise BundleError("not_found", "bundle not found", "bundle.err_nf_bundle")
            if not b["active"]:
                raise BundleError("not_active", "bundle is not on sale", "bundle.err_off", name_ro=b["name_ro"],
                                  name_en=b["name_en"])
            if b["sale_from"] and b["sale_from"] > now_s:
                raise BundleError("not_active", "bundle sale has not started", "bundle.err_not_yet",
                                  name_ro=b["name_ro"], name_en=b["name_en"])
            if b["sale_until"] and b["sale_until"] <= now_s:
                raise BundleError("not_active", "bundle sale is over", "bundle.err_window_over",
                                  name_ro=b["name_ro"], name_en=b["name_en"])
            if total > b["max_per_order"]:
                raise _bad(f"at most {b['max_per_order']} of this bundle per order", "bundle.err_max_per_order",
                           name_ro=b["name_ro"], name_en=b["name_en"], n=b["max_per_order"])
            bundles[bid] = b
        vcache: dict = {}
        need: dict[str, int] = {}          # variant id -> units needed by the whole order
        bundle_take: dict[str, int] = {}   # bundle id -> units
        for ln in parsed:
            qty = ln["qty"]
            if ln["kind"] == "bundle":
                b = bundles[ln["bundle_id"]]
                names = {"name_ro": b["name_ro"], "name_en": b["name_en"]}
                # A family pack has a price (and a ticket part) per SIZE; every other bundle has one price and ticket_qty.
                size = ln.get("size")
                if b["kind"] == "family":
                    if size is None:
                        raise _bad("choose the size of the pack", "bundle.err_size", **names)
                    srow = c.execute("SELECT * FROM bundle_sizes WHERE bundle_id = ? AND size = ?",
                                     (b["id"], size)).fetchone()
                    if srow is None:
                        raise _bad("that size is not offered", "bundle.err_size_not_offered", n=size, **names)
                    unit_price, tickets_each, declared = srow["price_bani"], size, srow["ticket_value_bani"]
                else:
                    if size is not None:
                        raise _bad("this bundle has no sizes", "bundle.err_size_unexpected", **names)
                    unit_price, tickets_each, declared = b["price_bani"], b["ticket_qty"], b["ticket_value_bani"]
                people = size if b["kind"] == "family" else 1
                rows = c.execute("SELECT * FROM bundle_items WHERE bundle_id = ? ORDER BY position, id",
                                 (b["id"],)).fetchall()
                known = {r["id"] for r in rows}
                if set(ln["choices"]) - known:
                    raise _bad("a choice does not belong to this bundle", "bundle.err_choice")
                items, items_total = [], 0
                for r in rows:
                    v = self._pick_variant(c, vcache, r, ln["choices"].get(r["id"]), b)
                    if not v["active"]:
                        raise BundleError("not_active", "an item of the bundle is not available", "bundle.err_item_off",
                                          name_ro=v["name_ro"], name_en=v["name_en"])
                    per_pack = r["qty"] * (people if r["per_person"] else 1)   # 'one popcorn each' multiplies by the size
                    units = per_pack * qty
                    need[v["vid"]] = need.get(v["vid"], 0) + units
                    items_total += v["price_bani"] * per_pack
                    items.append(self._item_snapshot(v, v["label"], units))
                perks = [{"label_ro": p["label_ro"], "label_en": p["label_en"],
                          "qty": p["qty"] * (people if p["per_person"] else 1), "station_kind": p["station_kind"],
                          "age_restricted": bool(p["age_restricted"])}
                         for p in c.execute("SELECT * FROM bundle_perks WHERE bundle_id = ? ORDER BY position, id",
                                            (b["id"],))]
                if any(i["age_restricted"] for i in items) or any(p["age_restricted"] for p in perks):
                    plan.age_restricted = True
                value = default_ticket_value(unit_price, tickets_each, declared, items_total)
                plan.lines.append({"kind": "bundle", "bundle_id": b["id"], "item_id": None, "variant_id": None,
                                   "qty": qty, "unit_price_bani": unit_price, "ticket_qty": tickets_each,
                                   "ticket_value_bani": value, "name_ro": b["name_ro"], "name_en": b["name_en"],
                                   "variant_label": ", ".join(i["variant_label"] for i in items if i["variant_label"]),
                                   "perks": perks, "items": items, "size": size})
                plan.tickets += tickets_each * qty
                plan.subtotal += unit_price * qty
                bundle_take[b["id"]] = bundle_take.get(b["id"], 0) + qty
            else:
                v = self._variant(c, vcache, ln["variant_id"])
                if (v is None or v["venue_id"] != ev["venue_id"] or v["item_id"] != ln["item_id"]):
                    raise BundleError("not_found", "item not found", "bundle.err_nf_item")
                if not (v["active"] and v["vactive"] and v["addon"]):
                    raise BundleError("not_active", "this item is not on sale", "bundle.err_item_off",
                                      name_ro=v["name_ro"], name_en=v["name_en"])
                need[v["vid"]] = need.get(v["vid"], 0) + qty
                if v["age_restricted"]:
                    plan.age_restricted = True
                plan.lines.append({"kind": "addon", "bundle_id": None, "item_id": v["item_id"], "variant_id": v["vid"],
                                   "qty": qty, "unit_price_bani": v["price_bani"], "ticket_qty": 0,
                                   "ticket_value_bani": 0, "name_ro": v["name_ro"], "name_en": v["name_en"],
                                   "variant_label": v["label"], "perks": [],
                                   "items": [self._item_snapshot(v, v["label"], qty)]})
                plan.subtotal += v["price_bani"] * qty
        # An order has 1 to MAX_QTY tickets, with ONE exception: a food & drinks pre-order (only bundles of kind 'food', no
        # plain tickets) has none. It does not touch the event's capacity, owes no commission and must cost something.
        food_only = (plain_qty == 0 and bool(parsed) and all(
            ln["kind"] == "bundle" and bundles[ln["bundle_id"]]["kind"] == "food" for ln in parsed))
        if plan.tickets > MAX_QTY or (plan.tickets == 0 and not (food_only and plan.subtotal > 0)):
            raise _bad(f"an order needs between 1 and {MAX_QTY} tickets in all", "bundle.err_tickets", n=MAX_QTY)
        if self._voucher_count(plan) > MAX_VOUCHERS_PER_ORDER:
            raise _bad("too many items in one order", "bundle.err_too_many")
        for bid, units in bundle_take.items():
            self._take(c, "bundles", bid, units, take, bundles[bid]["name_ro"], bundles[bid]["name_en"], "",
                       "bundle.err_bundle_sold_out")
        for vid, units in need.items():
            v = vcache[vid]
            self._take(c, "merch_variants", vid, units, take, v["name_ro"], v["name_en"], v["label"],
                       "bundle.err_variant_sold_out")
        for ln in plan.lines:
            ln["stock_taken"] = 1 if take else 0
        return plan

    def _pick_variant(self, c, cache: dict, bi, chosen, bundle):
        """The variant of one bundle item: the fixed one, or the buyer's choice (which must belong to the item)."""
        item = c.execute("SELECT * FROM merch_items WHERE id = ?", (bi["item_id"],)).fetchone()
        if item is None or item["venue_id"] != bundle["venue_id"]:
            raise BundleError("not_found", "item not found", "bundle.err_nf_item")
        want = bi["variant_id"]
        if want is None:
            if chosen is None:
                rows = c.execute("SELECT id FROM merch_variants WHERE item_id = ? AND active = 1",
                                 (item["id"],)).fetchall()
                if len(rows) != 1:
                    raise _bad("choose an option", "bundle.err_choose", name_ro=item["name_ro"], name_en=item["name_en"])
                want = rows[0]["id"]
            else:
                want = chosen
        elif chosen is not None and chosen != want:
            raise _bad("this option is fixed by the bundle", "bundle.err_choice")
        v = self._variant(c, cache, want)
        if v is None or v["item_id"] != item["id"] or not v["vactive"]:
            raise _bad("that option does not belong to the item", "bundle.err_choice")
        return {**dict(v), "active": v["active"]}

    @staticmethod
    def _voucher_count(plan: Plan) -> int:
        total = 0
        for ln in plan.lines:
            total += sum(p["qty"] for p in ln["perks"]) * ln["qty"] + sum(i["qty"] for i in ln["items"])
        return total

    @staticmethod
    def _take(c, table: str, row_id: str, units: int, take: bool, name_ro: str, name_en: str, label: str,
              key: str) -> None:
        """Take `units` from a stock column with ONE conditional UPDATE (never below zero). NULL stock is unlimited."""
        column = "stock"
        if take:
            got = c.execute(f"UPDATE {table} SET {column} = CASE WHEN {column} IS NULL THEN NULL ELSE {column} - ? END "
                            f"WHERE id = ? AND ({column} IS NULL OR {column} >= ?)", (units, row_id, units))
            ok = got.rowcount == 1
        else:
            row = c.execute(f"SELECT {column} FROM {table} WHERE id = ?", (row_id,)).fetchone()
            ok = row is not None and (row[column] is None or row[column] >= units)
        if not ok:
            left = c.execute(f"SELECT {column} FROM {table} WHERE id = ?", (row_id,)).fetchone()
            raise BundleError("sold_out", "not enough stock", key, name_ro=name_ro, name_en=name_en, label=label,
                              left=0 if left is None or left[column] is None else left[column])

    # ------------------------------------------------------------------ recording
    def record(self, c, order_id: str, plan: Plan, sig: str) -> None:
        c.execute("INSERT INTO order_meta (order_id, lines_sig) VALUES (?, ?)", (order_id, sig))
        for seq, ln in enumerate(plan.lines):
            lid = str(uuid.uuid4())
            c.execute("INSERT INTO order_lines (id, order_id, seq, kind, bundle_id, item_id, variant_id, qty, "
                      "unit_price_bani, ticket_qty, ticket_value_bani, name_ro, name_en, variant_label, perks_json, "
                      "stock_taken, size) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (lid, order_id, seq, ln["kind"], ln["bundle_id"], ln["item_id"], ln["variant_id"], ln["qty"],
                       ln["unit_price_bani"], ln["ticket_qty"], ln["ticket_value_bani"], ln["name_ro"], ln["name_en"],
                       ln["variant_label"], json.dumps(ln["perks"], separators=(",", ":")), ln["stock_taken"],
                       ln.get("size")))
            for it in ln["items"]:
                c.execute("INSERT INTO order_line_items (id, line_id, order_id, item_id, variant_id, qty, "
                          "unit_price_bani, name_ro, name_en, option_ro, option_en, variant_label, category, age_restricted) "
                          "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (str(uuid.uuid4()), lid, order_id, it["item_id"], it["variant_id"], it["qty"],
                           it["unit_price_bani"], it["name_ro"], it["name_en"], it["option_ro"], it["option_en"],
                           it["variant_label"], it["category"], 1 if it.get("age_restricted") else 0))

    @staticmethod
    def sig_of(c, order_id: str):
        row = c.execute("SELECT lines_sig FROM order_meta WHERE order_id = ?", (order_id,)).fetchone()
        return None if row is None else row["lines_sig"]

    # ------------------------------------------------------------------ stock going back and coming again
    @staticmethod
    def release(c, order_id: str) -> None:
        """The order will not be paid (hold ran out, cancelled, voided unpaid): its stock goes back, once."""
        lines = c.execute("SELECT id, bundle_id, qty FROM order_lines WHERE order_id = ? AND stock_taken = 1",
                          (order_id,)).fetchall()
        for ln in lines:
            if c.execute("UPDATE order_lines SET stock_taken = 0 WHERE id = ? AND stock_taken = 1",
                         (ln["id"],)).rowcount != 1:
                continue
            if ln["bundle_id"]:
                c.execute("UPDATE bundles SET stock = stock + ? WHERE id = ? AND stock IS NOT NULL",
                          (ln["qty"], ln["bundle_id"]))
            for it in c.execute("SELECT variant_id, qty FROM order_line_items WHERE line_id = ?", (ln["id"],)):
                c.execute("UPDATE merch_variants SET stock = stock + ? WHERE id = ? AND stock IS NOT NULL",
                          (it["qty"], it["variant_id"]))

    @staticmethod
    def reclaim(c, order_id: str) -> bool:
        """A late payment on an expired order: take the stock again. True when all of it was there (or nothing was
        held), False when something ran out; then nothing is changed."""
        lines = c.execute("SELECT id, bundle_id, qty FROM order_lines WHERE order_id = ? AND stock_taken = 0",
                          (order_id,)).fetchall()
        if not lines:
            return True
        c.execute("SAVEPOINT kv_reclaim")
        try:
            for ln in lines:
                if ln["bundle_id"]:
                    got = c.execute("UPDATE bundles SET stock = CASE WHEN stock IS NULL THEN NULL ELSE stock - ? END "
                                    "WHERE id = ? AND (stock IS NULL OR stock >= ?)", (ln["qty"], ln["bundle_id"], ln["qty"]))
                    if got.rowcount != 1:
                        raise LookupError
                for it in c.execute("SELECT variant_id, qty FROM order_line_items WHERE line_id = ?",
                                    (ln["id"],)).fetchall():
                    got = c.execute("UPDATE merch_variants SET stock = CASE WHEN stock IS NULL THEN NULL ELSE stock - ? END "
                                    "WHERE id = ? AND (stock IS NULL OR stock >= ?)", (it["qty"], it["variant_id"], it["qty"]))
                    if got.rowcount != 1:
                        raise LookupError
                c.execute("UPDATE order_lines SET stock_taken = 1 WHERE id = ?", (ln["id"],))
        except LookupError:
            c.execute("ROLLBACK TO kv_reclaim")
            c.execute("RELEASE kv_reclaim")
            return False
        c.execute("RELEASE kv_reclaim")
        return True

    # ------------------------------------------------------------------ paying
    @staticmethod
    def commission_prices(c, order_id: str):
        """One price per ticket of the order: the plain tickets at their price, a bundle's ticket part split over its
        tickets. None when the order has no lines (the engine then uses the old rule)."""
        rows = c.execute("SELECT * FROM order_lines WHERE order_id = ? ORDER BY seq", (order_id,)).fetchall()
        if not rows:
            return None
        prices: list[int] = []
        for r in rows:
            if r["kind"] == "tickets":
                prices += [r["unit_price_bani"]] * r["qty"]
            elif r["kind"] == "bundle" and r["ticket_qty"] > 0:
                prices += split_value(r["ticket_value_bani"], r["ticket_qty"]) * r["qty"]
        return prices

    @staticmethod
    def has_lines(c, order_id: str) -> bool:
        return c.execute("SELECT 1 FROM order_meta WHERE order_id = ?", (order_id,)).fetchone() is not None

    @staticmethod
    def lines_restricted(c, lines) -> bool:
        """Does any NORMALIZED line hold an item or a perk the venue marked "contains alcohol (18+)" (kronvenue/age.py)? Plain
        reads of the current flags: checkout asks this before the order is made; the order then keeps its own snapshot."""
        bundle_ids = sorted({ln["bundle_id"] for ln in lines if ln["kind"] == "bundle"})
        variant_ids = sorted({ln["variant_id"] for ln in lines if ln["kind"] == "addon"})
        if bundle_ids:
            marks = ",".join("?" * len(bundle_ids))      # only placeholders are built here; the ids are parameters
            if c.execute(f"SELECT 1 FROM bundle_items bi JOIN merch_items i ON i.id = bi.item_id "
                         f"WHERE bi.bundle_id IN ({marks}) AND i.age_restricted = 1 "
                         f"UNION ALL SELECT 1 FROM bundle_perks WHERE bundle_id IN ({marks}) AND age_restricted = 1 LIMIT 1",
                         bundle_ids + bundle_ids).fetchone() is not None:
                return True
        if variant_ids:
            marks = ",".join("?" * len(variant_ids))
            if c.execute(f"SELECT 1 FROM merch_variants v JOIN merch_items i ON i.id = v.item_id "
                         f"WHERE v.id IN ({marks}) AND i.age_restricted = 1 LIMIT 1", variant_ids).fetchone() is not None:
                return True
        return False

    @staticmethod
    def record_age(c, order_id: str, age: int, reason: str, version: str, wording: str, lang: str, now_s: str) -> None:
        """Keep what the buyer ticked with the order (once: a replay of the same checkout changes nothing)."""
        c.execute("INSERT OR IGNORE INTO age_confirmations (order_id, age, reason, wording_version, wording, lang, "
                  "confirmed_at) VALUES (?,?,?,?,?,?,?)", (order_id, age, reason, version, wording, lang, now_s))

    @staticmethod
    def age_confirmation(c, order_id: str):
        """The stored confirmation of an order as a dict, or None."""
        r = c.execute("SELECT * FROM age_confirmations WHERE order_id = ?", (order_id,)).fetchone()
        return None if r is None else dict(r)

    def on_paid(self, c, order_id: str, event_id: str, now_s: str) -> None:
        """Issue the vouchers of a paid order: one per perk unit and one per merch unit. Runs once per order."""
        if not self.has_lines(c, order_id):
            return
        if c.execute("SELECT 1 FROM vouchers WHERE order_id = ?", (order_id,)).fetchone() is not None:
            return
        for ln in c.execute("SELECT * FROM order_lines WHERE order_id = ? ORDER BY seq", (order_id,)).fetchall():
            if ln["kind"] == "bundle":
                for _ in range(ln["qty"]):
                    for p in json.loads(ln["perks_json"]):
                        for _ in range(p["qty"]):
                            self._voucher(c, order_id, event_id, ln["id"], "perk", p["label_ro"], p["label_en"],
                                          None, None, "", p["station_kind"], now_s, bool(p.get("age_restricted")))
            for it in c.execute("SELECT * FROM order_line_items WHERE line_id = ? ORDER BY id", (ln["id"],)).fetchall():
                label_ro = self._label(it["name_ro"], it["option_ro"], it["variant_label"])
                label_en = self._label(it["name_en"], it["option_en"], it["variant_label"])
                kind = "bar" if it["category"] == "concession" else "merch"
                for _ in range(it["qty"]):
                    self._voucher(c, order_id, event_id, ln["id"], "merch", label_ro, label_en, it["item_id"],
                                  it["variant_id"], it["variant_label"], kind, now_s, bool(it["age_restricted"]))

    @staticmethod
    def _label(name: str, option: str, variant: str) -> str:
        if not variant:
            return name
        return f"{name} ({option}: {variant})" if option else f"{name} ({variant})"

    @staticmethod
    def _voucher(c, order_id, event_id, line_id, kind, label_ro, label_en, item_id, variant_id, variant_label,
                 station_kind, now_s, age_restricted=False) -> None:
        c.execute("INSERT INTO vouchers (id, order_id, event_id, line_id, kind, label_ro, label_en, item_id, variant_id, "
                  "variant_label, station_kind, status, created_at, age_restricted) VALUES (?,?,?,?,?,?,?,?,?,?,?,'unused',?,?)",
                  (str(uuid.uuid4()), order_id, event_id, line_id, kind, label_ro, label_en, item_id, variant_id,
                   variant_label, station_kind, now_s, 1 if age_restricted else 0))

    @staticmethod
    def on_void(c, order_id: str) -> None:
        """A paid order is refunded. Unused vouchers become void, unredeemed merch goes back on the shelf, the bundle
        cap comes back. A redeemed voucher stays redeemed (the goods are gone) and keeps its stock taken."""
        if c.execute("SELECT 1 FROM order_meta WHERE order_id = ?", (order_id,)).fetchone() is None:
            return
        for v in c.execute("SELECT id, kind, variant_id FROM vouchers WHERE order_id = ? AND status = 'unused'",
                           (order_id,)).fetchall():
            if c.execute("UPDATE vouchers SET status = 'void' WHERE id = ? AND status = 'unused'",
                         (v["id"],)).rowcount == 1 and v["kind"] == "merch" and v["variant_id"]:
                c.execute("UPDATE merch_variants SET stock = stock + 1 WHERE id = ? AND stock IS NOT NULL",
                          (v["variant_id"],))
        for ln in c.execute("SELECT id, bundle_id, qty FROM order_lines WHERE order_id = ? AND stock_taken = 1",
                            (order_id,)).fetchall():
            c.execute("UPDATE order_lines SET stock_taken = 0 WHERE id = ?", (ln["id"],))
            if ln["bundle_id"]:
                c.execute("UPDATE bundles SET stock = stock + ? WHERE id = ? AND stock IS NOT NULL",
                          (ln["qty"], ln["bundle_id"]))

    # ------------------------------------------------------------------ reading an order back
    @staticmethod
    def lines_for(c, order_id: str) -> list[dict]:
        out = []
        for ln in c.execute("SELECT * FROM order_lines WHERE order_id = ? ORDER BY seq", (order_id,)).fetchall():
            items = [{"item_id": i["item_id"], "variant_id": i["variant_id"], "qty": i["qty"],
                      "name_ro": i["name_ro"], "name_en": i["name_en"], "option_ro": i["option_ro"],
                      "option_en": i["option_en"], "variant_label": i["variant_label"]}
                     for i in c.execute("SELECT * FROM order_line_items WHERE line_id = ? ORDER BY id", (ln["id"],))]
            out.append({"kind": ln["kind"], "bundle_id": ln["bundle_id"], "qty": ln["qty"],
                        "unit_price_bani": ln["unit_price_bani"], "total_bani": ln["unit_price_bani"] * ln["qty"],
                        "ticket_qty": ln["ticket_qty"], "ticket_value_bani": ln["ticket_value_bani"],
                        "name_ro": ln["name_ro"], "name_en": ln["name_en"], "variant_label": ln["variant_label"],
                        "size": ln["size"], "items": items, "perks": json.loads(ln["perks_json"])})
        return out

    def vouchers_for(self, c, order_id: str) -> list[dict]:
        rows = c.execute("SELECT v.*, e.key_version FROM vouchers v JOIN events e ON e.id = v.event_id "
                         "WHERE v.order_id = ? ORDER BY v.created_at, v.rowid", (order_id,)).fetchall()
        return [self.voucher_view(r) for r in rows]

    def voucher_view(self, r) -> dict:
        return {"id": r["id"], "order_id": r["order_id"], "event_id": r["event_id"], "kind": r["kind"],
                "label_ro": r["label_ro"], "label_en": r["label_en"], "variant_label": r["variant_label"],
                "station_kind": r["station_kind"], "status": r["status"], "redeemed_at": r["redeemed_at"],
                "age_restricted": bool(r["age_restricted"]),
                "token": self.voucher_token(r["id"], r["event_id"], r["key_version"])}

    def voucher_token(self, voucher_id: str, event_id: str, key_version: int) -> str:
        key = tokens.voucher_key(self._master, event_id, key_version)
        return tokens.sign_voucher(key, uuid.UUID(voucher_id))

    def find_voucher(self, c, token):
        """(voucher row, event row) when `token` is a genuine voucher token, else None. Ticket tokens never pass."""
        vid = tokens.split_id(token) if isinstance(token, str) else None
        if vid is None:
            return None
        row = c.execute("SELECT v.*, e.venue_id AS ev_venue, e.starts_at AS ev_starts, e.key_version AS ev_key, "
                        "e.title AS ev_title FROM vouchers v JOIN events e ON e.id = v.event_id WHERE v.id = ?",
                        (str(vid),)).fetchone()
        if row is None:
            return None
        key = tokens.voucher_key(self._master, row["event_id"], row["ev_key"])
        return row if tokens.verify_voucher(key, token) is not None else None

    # ------------------------------------------------------------------ what to prepare, what was redeemed
    @staticmethod
    def pack_list(c, event_id: str) -> list[dict]:
        """Units to prepare for an event, per item and variant, from paid orders only."""
        rows = c.execute(
            "SELECT i.item_id, i.variant_id, i.name_ro, i.name_en, i.option_ro, i.option_en, i.variant_label, "
            "SUM(i.qty) AS qty FROM order_line_items i JOIN orders o ON o.id = i.order_id "
            "WHERE o.event_id = ? AND o.status = 'paid' "
            "GROUP BY i.item_id, i.variant_id, i.name_ro, i.name_en, i.option_ro, i.option_en, i.variant_label "
            "ORDER BY i.name_ro, i.variant_label", (event_id,)).fetchall()
        return [{"item_id": r["item_id"], "variant_id": r["variant_id"], "name_ro": r["name_ro"],
                 "name_en": r["name_en"], "option_ro": r["option_ro"], "option_en": r["option_en"],
                 "variant_label": r["variant_label"], "qty": r["qty"]} for r in rows]

    @staticmethod
    def voucher_counts(c, event_id: str) -> dict:
        out = {"perk": {"total": 0, "redeemed": 0}, "merch": {"total": 0, "redeemed": 0}}
        for r in c.execute("SELECT kind, status, COUNT(*) AS n FROM vouchers WHERE event_id = ? AND status <> 'void' "
                           "GROUP BY kind, status", (event_id,)):
            out[r["kind"]]["total"] += r["n"]
            if r["status"] == "redeemed":
                out[r["kind"]]["redeemed"] += r["n"]
        return out
