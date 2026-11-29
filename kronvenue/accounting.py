"""Monthly accounting export: what KronVenue invoices each venue, and every sale and refund behind it.

CSV files for a calendar month in ROMANIAN time (Europe/Bucharest), UTF-8 with a BOM, ';' between fields, CRLF, amounts
in RON with a decimal comma, so they open as they are in a Romanian Excel. Cells that a spreadsheet could run as a
formula (= + - @ tab CR at the start of a TEXT cell) get a leading apostrophe; amounts are numbers and are never touched.

  invoice_rows(...)  -> facturare-YYYY-MM.csv   one row per venue: the basis of KronVenue's invoice to it
  line_rows(...)     -> comenzi-YYYY-MM.csv     one row per sale (paid in the month) and per refund (made in the month)

Rules (venue contract art. 2-4, refund policy A):
  - A sale belongs to the month it was PAID in, whatever happened to it later. A refund is its own line, in the month it
    was made, with the amounts negative: a credit against the earlier invoice. So an exported month never changes.
  - Online: KronVenue's part is the buyer fee + the commission, withheld by Stripe at payment; a refund gives both back.
  - Door (POS): no buyer fee; the commission is invoiced and paid by bank transfer (art. 2.6); a door refund credits it.
  - Brand plan: pricing.BRAND_PLAN_MONTHLY_BANI for each venue whose plan was active on any day of the month (the plan
    keeps only its last day, not its start, so a plan granted mid-month counts the whole month).
No buyer data ever: no names, addresses or phones. An order is named by its opaque reference (Engine.order_ref), never
its id (the id opens the tickets), plus the payment reference (Stripe's pi_..., or the door sale number).
"""
from __future__ import annotations

import csv
import io
import json
import sqlite3
from datetime import date, datetime, timezone

from . import i18n, pricing
from .directory import tz

RO = {
    "export.h": "Export pentru contabilitate",
    "export.p": "Vânzările unei luni, în ora României, ca fișiere CSV care se deschid direct în Excel. Rambursările apar "
                "în luna în care s-au făcut, cu sume negative. Fără date ale cumpărătorilor.",
    "export.month": "Luna",
    "export.tickets": "Bilete: vânzări și rambursări (CSV)",
    "export.items": "Articole vândute la ușă (CSV)",
    "export.done": "Fișierul a fost descărcat: {name}.",
    "export.e_month": "Alege o lună (AAAA-LL), cel mult luna curentă.",
}
EN = {
    "export.h": "Export for your accountant",
    "export.p": "A month of sales, in Romanian time, as CSV files that open as they are in Excel. Refunds are in the month "
                "they were made, with negative amounts. No buyer data.",
    "export.month": "Month",
    "export.tickets": "Tickets: sales and refunds (CSV)",
    "export.items": "Items sold at the door (CSV)",
    "export.done": "Downloaded: {name}.",
    "export.e_month": "Choose a month (YYYY-MM), at most the current one.",
}
i18n.register("export.", RO, EN)

CSV_DANGER = ("=", "+", "-", "@", "\t", "\r")

INVOICE_COLUMNS = [
    ("venue", "Local"), ("cui", "CUI"), ("address", "Adresă"), ("city", "Oraș"), ("email", "E-mail"),
    ("online_orders", "Comenzi online"), ("online_tickets", "Bilete online"),
    ("online_value", "Valoare comenzi online (RON)"), ("buyer_fees", "Taxe de procesare (RON)"),
    ("online_commission", "Comision online (RON)"),
    ("door_tickets", "Bilete la ușă"), ("door_value", "Valoare bilete la ușă (RON)"),
    ("door_commission", "Comision la ușă (RON)"), ("brand", "Plan Brand (RON)"),
    ("refund_fees", "Stornare taxe de procesare (RON)"), ("refund_online_commission", "Stornare comision online (RON)"),
    ("refund_door_commission", "Stornare comision la ușă (RON)"),
    ("kronvenue_total", "Total venit KronVenue (RON)"), ("withheld", "Reținut prin Stripe, net (RON)"),
    ("to_collect", "De încasat prin transfer (RON)"),
]
LINE_COLUMNS = [
    ("when", "Data (ora României)"), ("kind", "Tip"), ("channel", "Canal"), ("method", "Plată"),
    ("venue", "Local"), ("cui", "CUI"), ("event", "Eveniment"), ("event_date", "Data evenimentului"),
    ("ref", "Referință comandă"), ("payment_ref", "Referință plată"), ("tickets", "Bilete"),
    ("value", "Valoare fără taxă (RON)"), ("buyer_fee", "Taxă de procesare (RON)"), ("commission", "Comision (RON)"),
    ("trial", "Eveniment de probă"),
]
ITEM_COLUMNS = [
    ("when", "Data (ora României)"), ("kind", "Tip"), ("method", "Plată"), ("name", "Articol"), ("category", "Categorie"),
    ("qty", "Cantitate"), ("value", "Valoare (RON)"), ("vat", "TVA inclus (RON)"), ("sale", "Vânzare la ușă"),
]
KINDS = {"sale": "vânzare", "refund": "rambursare"}
CHANNELS = {"online": "online", "door": "la ușă"}
METHODS = {"online": "card online", "card": "card", "cash": "numerar", "terminal": "card, terminalul localului"}
ITEM_CATEGORIES = {"merch": "marfă", "concession": "gustări și băuturi"}


# --------------------------------------------------------------------------- the month
def month_bounds(year: int, month: int) -> tuple[str, str]:
    """[first moment, first moment of the next month) of a Romanian calendar month, as the engine's UTC strings."""
    nxt = (year + (month == 12), 1 if month == 12 else month + 1)
    start = tz.local_to_utc(datetime(year, month, 1))
    end = tz.local_to_utc(datetime(nxt[0], nxt[1], 1))
    fmt = "%Y-%m-%dT%H:%M:%S.%fZ"
    return start.strftime(fmt), end.strftime(fmt)


def _local(iso: str | None, with_time: bool = True) -> str:
    if not iso:
        return ""
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    loc = tz.to_local(dt)
    return loc.strftime("%Y-%m-%d %H:%M") if with_time else loc.strftime("%Y-%m-%d")


def _table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def _sale_of(psp_ref: str | None) -> str | None:
    """'pos-<sale id>' or 'pos-<sale id>-<n>' -> the door sale id."""
    if not psp_ref or not psp_ref.startswith("pos-"):
        return None
    return psp_ref[4:40]


# --------------------------------------------------------------------------- the lines
def line_rows(conn: sqlite3.Connection, order_ref, start: str, end: str, venue_id: str | None = None) -> list[dict]:
    """Every ticket sale paid in [start, end) and every refund made in it, oldest first. Amounts in bani (refunds
    negative). `order_ref(order_id)` names an order without its id."""
    only = " AND e.venue_id = ?" if venue_id else ""
    extra = (venue_id,) if venue_id else ()
    pos = _table(conn, "pos_sales")
    door_method: dict = {}
    if pos:
        door_method = {r["id"]: (r["method"], r["payment_ref"], r["refunded_at"]) for r in conn.execute(
            "SELECT id, method, payment_ref, refunded_at FROM pos_sales WHERE status IN ('paid', 'refunded')"
            + (" AND venue_id = ?" if venue_id else ""), extra)}
    cols = ("o.id, o.qty, o.subtotal_bani, o.buyer_fee_bani, o.commission_bani, o.psp_ref, o.paid_at, o.status, "
            "e.title, e.starts_at, e.tier, v.id AS venue_id, v.name AS venue, v.company_tax_id AS cui")
    base = "FROM orders o JOIN events e ON e.id = o.event_id JOIN venues v ON v.id = e.venue_id"
    out: list[dict] = []

    def line(r, kind: str, when: str, sign: int) -> dict:
        sale = _sale_of(r["psp_ref"])
        if sale is not None:
            method, pref, _ = door_method.get(sale, ("card", None, None))
            method = "terminal" if pref == "terminal" else method
            channel, payment_ref = "door", f"casa {sale[:8].upper()}"
        else:
            channel, method, payment_ref = "online", "online", r["psp_ref"] or ""
            if r["id"] in payment_ref:          # a test payment's reference holds the order id, which opens the tickets
                payment_ref = "test"
        return {"when_iso": when, "when": _local(when), "kind": kind, "channel": channel, "method": method,
                "venue_id": r["venue_id"], "venue": r["venue"] or "", "cui": r["cui"] or "", "event": r["title"] or "",
                "event_date": _local(r["starts_at"], with_time=False), "ref": order_ref(r["id"]),
                "payment_ref": payment_ref, "tickets": sign * int(r["qty"]), "value": sign * int(r["subtotal_bani"]),
                "buyer_fee": sign * int(r["buyer_fee_bani"]), "commission": sign * int(r["commission_bani"]),
                "trial": r["tier"] == "free_trial"}

    for r in conn.execute(f"SELECT {cols} {base} WHERE o.status IN ('paid', 'refunded', 'refund_due') "
                          f"AND o.paid_at >= ? AND o.paid_at < ?{only}", (start, end, *extra)):
        out.append(line(r, "sale", r["paid_at"], 1))
    if _table(conn, "order_refunds"):              # online refunds (ext_refunds), dated when they were made
        for r in conn.execute(f"SELECT {cols}, f.updated_at AS refunded_at {base} JOIN order_refunds f ON f.order_id = o.id "
                              f"WHERE f.status IN ('succeeded', 'pending') AND o.status = 'refunded' "
                              f"AND f.updated_at >= ? AND f.updated_at < ?{only}", (start, end, *extra)):
            out.append(line(r, "refund", r["refunded_at"], -1))
    if pos:                                         # door refunds: the whole sale, dated by the sale's refund
        for r in conn.execute(f"SELECT {cols} {base} WHERE o.status = 'refunded' AND o.psp_ref LIKE 'pos-%'{only}", extra):
            refunded_at = door_method.get(_sale_of(r["psp_ref"]), (None, None, None))[2]
            if refunded_at and start <= refunded_at < end:
                out.append(line(r, "refund", refunded_at, -1))
    out.sort(key=lambda x: (x["when_iso"], x["kind"], x["ref"]))
    return out


def item_rows(conn: sqlite3.Connection, start: str, end: str, venue_id: str) -> list[dict]:
    """The venue's door sales of merch and concessions in the month (paid in it; a refund made in it is a negative line)."""
    if not _table(conn, "pos_sales"):
        return []
    out: list[dict] = []
    for r in conn.execute("SELECT * FROM pos_sales WHERE venue_id = ? AND status IN ('paid', 'refunded') AND "
                          "((paid_at >= ? AND paid_at < ?) OR (refunded_at >= ? AND refunded_at < ?))",
                          (venue_id, start, end, start, end)):
        method = "terminal" if r["payment_ref"] == "terminal" else r["method"]
        for when, kind, sign in ((r["paid_at"], "sale", 1), (r["refunded_at"], "refund", -1)):
            if not when or not start <= when < end:
                continue
            for ln in json.loads(r["lines"]):
                if ln.get("type") != "item":
                    continue
                out.append({"when_iso": when, "when": _local(when), "kind": kind, "method": method,
                            "name": ln.get("name") or "", "category": ln.get("category") or "",
                            "qty": sign * int(ln.get("qty") or 0), "value": sign * int(ln.get("total_bani") or 0),
                            "vat": sign * int(ln.get("vat_bani") or 0) if ln.get("vat_bani") is not None else None,
                            "sale": r["id"][:8].upper()})
    out.sort(key=lambda x: (x["when_iso"], x["kind"], x["sale"]))
    return out


# --------------------------------------------------------------------------- the invoice basis
def invoice_rows(conn: sqlite3.Connection, order_ref, year: int, month: int) -> list[dict]:
    """One row per venue that had a sale, a refund or the Brand plan in the month, biggest KronVenue total first."""
    start, end = month_bounds(year, month)
    rows: dict = {}

    def row(venue_id: str) -> dict:
        return rows.setdefault(venue_id, {k: 0 for k, _ in INVOICE_COLUMNS if k not in ("venue", "cui", "address",
                                                                                       "city", "email")})
    for ln in line_rows(conn, order_ref, start, end):
        r = row(ln["venue_id"])
        if ln["kind"] == "sale" and ln["channel"] == "online":
            r["online_orders"] += 1
            r["online_tickets"] += ln["tickets"]
            r["online_value"] += ln["value"]
            r["buyer_fees"] += ln["buyer_fee"]
            r["online_commission"] += ln["commission"]
        elif ln["kind"] == "sale":
            r["door_tickets"] += ln["tickets"]
            r["door_value"] += ln["value"]
            r["door_commission"] += ln["commission"]
        elif ln["channel"] == "online":
            r["refund_fees"] += ln["buyer_fee"]
            r["refund_online_commission"] += ln["commission"]
        else:
            r["refund_door_commission"] += ln["commission"]
    first = date(year, month, 1).isoformat()
    if _table(conn, "venue_plans"):
        for p in conn.execute("SELECT venue_id FROM venue_plans WHERE site_plan = 'brand' AND brand_until >= ?", (first,)):
            row(p["venue_id"])["brand"] = pricing.BRAND_PLAN_MONTHLY_BANI
    for r in rows.values():
        r["withheld"] = r["buyer_fees"] + r["online_commission"] + r["refund_fees"] + r["refund_online_commission"]
        r["to_collect"] = r["door_commission"] + r["refund_door_commission"] + r["brand"]
        r["kronvenue_total"] = r["withheld"] + r["to_collect"]
    if rows:
        marks = ",".join("?" * len(rows))
        for v in conn.execute(f"SELECT id, name, company_tax_id, address, city, owner_email FROM venues WHERE id IN ({marks})",
                              list(rows)):
            rows[v["id"]].update(venue=v["name"] or "", cui=v["company_tax_id"] or "", address=v["address"] or "",
                                 city=v["city"] or "", email=v["owner_email"] or "")
    out = [{"venue_id": vid, **r} for vid, r in rows.items()]
    out.sort(key=lambda r: (-r["kronvenue_total"], r.get("venue", ""), r["venue_id"]))
    return out


# --------------------------------------------------------------------------- CSV
def _cell(value, money: bool) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "da" if value else "nu"
    if money:
        n = int(value)
        return f"{'-' if n < 0 else ''}{abs(n) // 100},{abs(n) % 100:02d}"
    if isinstance(value, int):
        return str(value)
    s = str(value)
    return "'" + s if s.startswith(CSV_DANGER) else s


def to_csv(rows: list[dict], columns: list[tuple[str, str]], money: set[str]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\r\n", quoting=csv.QUOTE_MINIMAL)
    w.writerow([label for _, label in columns])
    for r in rows:
        w.writerow([_cell(_shown(key, r.get(key)), key in money) for key, _ in columns])
    return ("﻿" + buf.getvalue()).encode("utf-8")


def _shown(key: str, value):
    if key == "kind":
        return KINDS.get(value, value)
    if key == "channel":
        return CHANNELS.get(value, value)
    if key == "method":
        return METHODS.get(value, value)
    if key == "category":
        return ITEM_CATEGORIES.get(value, value)
    return value


INVOICE_MONEY = {"online_value", "buyer_fees", "online_commission", "door_value", "door_commission", "brand",
                 "refund_fees", "refund_online_commission", "refund_door_commission", "kronvenue_total", "withheld",
                 "to_collect"}
LINE_MONEY = {"value", "buyer_fee", "commission"}
ITEM_MONEY = {"value", "vat"}


def invoices_csv(conn, order_ref, year: int, month: int) -> bytes:
    return to_csv(invoice_rows(conn, order_ref, year, month), INVOICE_COLUMNS, INVOICE_MONEY)


def lines_csv(conn, order_ref, year: int, month: int, venue_id: str | None = None) -> bytes:
    start, end = month_bounds(year, month)
    return to_csv(line_rows(conn, order_ref, start, end, venue_id), LINE_COLUMNS, LINE_MONEY)


def items_csv(conn, year: int, month: int, venue_id: str) -> bytes:
    start, end = month_bounds(year, month)
    return to_csv(item_rows(conn, start, end, venue_id), ITEM_COLUMNS, ITEM_MONEY)
