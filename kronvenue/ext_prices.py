"""Price cards and ticket categories (extension): the venue's cards, its holiday list and the format + card of each event; the
buyer's categories on the event page, their live quote and checkout; the category on the ticket page, the POS and the door.

Plugged in by kronvenue.api (`App.EXTENSIONS`). The rules (resolution order, rounding, snapshot) are in
kronvenue/price_rules.py and run inside the engine's checkout transaction (`Engine.reserve(..., categories=, member_id=)`
through `Engine.prices`); this module is only the HTTP and page side. Members (tiers, one-time codes) are in
kronvenue/members.py and kronvenue/ext_members.py. Tables: price_rules.SCHEMA, migrations/009_prices.sql.

Venue (header X-Venue-Key; another venue's card or event is always 'not found')
  GET/POST            /api/price-cards                 GET/PUT/PATCH/DELETE /api/price-cards/{id} (DELETE: only unused cards)
  GET                 /api/price-cards/template        a starter card (not saved) and the allowed formats, days and modes
  POST                /api/price-cards/preview         {card, day} -> the resolved grid format x time band x category (no write)
  GET/PUT             /api/prices/holidays             the venue's holiday list ('holiday' day rule)
  GET                 /api/prices/holidays/romania?year=  Romania's legal days off of a year, as a suggestion (no write)
  GET                 /api/prices/events               the venue's events with their format and card
  PUT                 /api/events/{id}/pricing         {format, card_id} (null clears), the event's price follows the card
  GET                 /api/events/{id}/price-preview   the resolved table of one event (every category, the steps)
  Page: /prices
Buyer
  GET  /api/public/events/{id}/prices                  categories and their prices (empty for an event without a card)
  POST /api/public/events/{id}/price-quote             {categories, seats?, member_token?} -> per-ticket prices, fee, total
  POST /api/checkout                                   plus `categories` (one key per ticket; with `seats`, per seat as
                                                       given) and `member_token`; a body with neither goes on untouched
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

from . import i18n, members, pages, price_rules, pricing
from .api import ID_RE, IDEM_RE, ApiError, RateLimiter, json_response
from .engine import MAX_QTY, EngineError
from .price_rules import FORMATS, PriceError

log = logging.getLogger("kronvenue")

_STATUS = {"not_found": 404, "not_active": 409, "sold_out": 409, "bad_input": 400, "forbidden": 403, "conflict": 409,
           "expired": 410}


class RuleApiError(ApiError):
    """ApiError from a PriceError or a MemberError: the localised text of its key, and the form field when it has one."""

    def __init__(self, e):
        super().__init__(_STATUS.get(e.code, 400), e.code, e.key)
        self._e = e
        if getattr(e, "field", None):
            self.extra = {"field": e.field}

    def text(self, lang: str) -> str:
        return self._e.text(lang)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _need_id(value, key: str):
    if not isinstance(value, str) or not ID_RE.match(value):
        raise ApiError(404, "not_found", key)
    return value


def _peek(req):
    try:
        if not req.headers.get("content-type", "").lower().startswith("application/json"):
            return None
        data = json.loads(req.body().decode("utf-8"))
    except (ApiError, ValueError, UnicodeDecodeError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


class Prices:
    def __init__(self, app):
        self.app = app
        self.engine = app.engine
        self.core = price_rules.attach(app.engine)
        self._local = threading.local()
        self._quote_rl = RateLimiter(240, 60, clock=app.engine.clock)       # per IP: the live price while choosing
        self._preview_rl = RateLimiter(240, 60, clock=app.engine.clock)     # per venue: the card editor's live grid
        from .ext_seating import Seating
        self._seating = Seating(app)          # its error mapping and order decoration for seated checkouts

    # ------------------------------------------------------------------ plumbing
    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            from . import db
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

    def now(self) -> datetime:
        return self.app.now()

    def now_s(self) -> str:
        return _iso(self.now())

    # ------------------------------------------------------------------ venue: cards
    @staticmethod
    def card_view(c, row) -> dict:
        used = c.execute("SELECT COUNT(*) FROM event_pricing WHERE card_id = ?", (row["id"],)).fetchone()[0]
        return {"id": row["id"], **json.loads(row["rules_json"]), "name": row["name"], "used_by": used,
                "created_at": row["created_at"], "updated_at": row["updated_at"]}

    def _card_row(self, c, card_id, vid: str):
        _need_id(card_id, "price.err_nf_card")
        row = c.execute("SELECT * FROM price_cards WHERE id = ? AND venue_id = ?", (card_id, vid)).fetchone()
        if row is None:
            raise ApiError(404, "not_found", "price.err_nf_card")
        return row

    @staticmethod
    def _clean(body) -> dict:
        try:
            return price_rules.clean_card(body.get("card", body) if isinstance(body, dict) else body)
        except PriceError as e:
            raise RuleApiError(e) from None

    def api_cards(self, req):
        vid = self.app.venue_id(req)
        c = self.conn()
        rows = c.execute("SELECT * FROM price_cards WHERE venue_id = ? ORDER BY created_at, id", (vid,)).fetchall()
        return json_response({"cards": [self.card_view(c, r) for r in rows]})

    def api_card_create(self, req):
        vid = self.app.venue_id(req)
        card = self._clean(req.json())
        now = self.now_s()
        with self.tx() as c:
            if c.execute("SELECT COUNT(*) FROM price_cards WHERE venue_id = ?", (vid,)).fetchone()[0] >= price_rules.MAX_CARDS:
                raise ApiError(409, "limit", "price.err_too_many", n=price_rules.MAX_CARDS)
            cid = str(uuid.uuid4())
            c.execute("INSERT INTO price_cards (id, venue_id, name, rules_json, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                      (cid, vid, card["name"], json.dumps(card, separators=(",", ":"), ensure_ascii=False), now, now))
            return json_response(self.card_view(c, c.execute("SELECT * FROM price_cards WHERE id = ?", (cid,)).fetchone()), 201)

    def api_card_get(self, req, card_id):
        vid = self.app.venue_id(req)
        c = self.conn()
        return json_response(self.card_view(c, self._card_row(c, card_id, vid)))

    def api_card_update(self, req, card_id):
        """A whole card (PUT and PATCH both replace it). Upcoming events that use it get the new prices for NEW orders; paid
        and pending orders keep the prices they were made with."""
        vid = self.app.venue_id(req)
        body = req.json()
        card = self._clean(body)
        now = self.now_s()
        with self.tx() as c:
            row = self._card_row(c, card_id, vid)
            c.execute("UPDATE price_cards SET name = ?, rules_json = ?, updated_at = ? WHERE id = ?",
                      (card["name"], json.dumps(card, separators=(",", ":"), ensure_ascii=False), now, row["id"]))
            self.core.sync_event_prices(c, vid, now, card_id=row["id"])
            return json_response(self.card_view(c, c.execute("SELECT * FROM price_cards WHERE id = ?", (row["id"],)).fetchone()))

    def api_card_delete(self, req, card_id):
        vid = self.app.venue_id(req)
        with self.tx() as c:
            row = self._card_row(c, card_id, vid)
            if c.execute("SELECT 1 FROM event_pricing WHERE card_id = ?", (row["id"],)).fetchone() is not None:
                raise ApiError(409, "in_use", "price.err_in_use")
            c.execute("DELETE FROM price_cards WHERE id = ?", (row["id"],))
        return json_response({"id": row["id"], "deleted": True})

    def api_template(self, req):
        self.app.venue_id(req)
        return json_response({"card": price_rules.template_card(), "formats": list(FORMATS),
                              "day_tokens": list(price_rules.DAY_TOKENS), "adjust_modes": list(price_rules.ADJUST_MODES),
                              "category_modes": list(price_rules.CATEGORY_MODES), "limits": {
                                  "bands": price_rules.MAX_BANDS, "day_rules": price_rules.MAX_DAY_RULES,
                                  "categories": price_rules.MAX_CATEGORIES}})

    def api_preview(self, req):
        vid = self.app.venue_id(req)
        self._preview_rl.check(vid)
        self._preview_rl.add(vid)
        body = req.json()
        card = self._clean(body.get("card"))
        day = body.get("day")
        if day is not None and not isinstance(day, str):
            raise ApiError(400, "bad_input", "price.v_preview_day")
        try:
            return json_response(price_rules.preview_grid(card, day or None))
        except PriceError as e:
            raise RuleApiError(e) from None

    # ------------------------------------------------------------------ venue: holidays
    def api_holidays(self, req):
        vid = self.app.venue_id(req)
        rows = self.conn().execute("SELECT day, name FROM price_holidays WHERE venue_id = ? ORDER BY day", (vid,)).fetchall()
        return json_response({"holidays": [{"date": r["day"], "name": r["name"]} for r in rows]})

    def api_holidays_put(self, req):
        """Replace the venue's holiday list. Upcoming carded events get their price again (a 'holiday' rule may change)."""
        vid = self.app.venue_id(req)
        raw = req.json().get("holidays")
        if not isinstance(raw, list) or len(raw) > price_rules.MAX_HOLIDAYS:
            raise RuleApiError(price_rules._bad("price.v_holidays", "holidays", n=price_rules.MAX_HOLIDAYS))
        days = {}
        for i, h in enumerate(raw):
            d = h.get("date") if isinstance(h, dict) else None
            name = h.get("name", "") if isinstance(h, dict) else None
            ok = isinstance(d, str) and price_rules._DAY_RE.match(d) and isinstance(name, str) and len(name) <= 60
            if ok:
                try:
                    datetime.strptime(d, "%Y-%m-%d")
                except ValueError:
                    ok = False
            if not ok:
                raise RuleApiError(price_rules._bad("price.v_holiday", f"holidays[{i}]"))
            days[d] = " ".join(price_rules._CTRL.sub(" ", name).split())
        now = self.now_s()
        with self.tx() as c:
            c.execute("DELETE FROM price_holidays WHERE venue_id = ?", (vid,))
            for d, name in sorted(days.items()):
                c.execute("INSERT INTO price_holidays (venue_id, day, name) VALUES (?, ?, ?)", (vid, d, name))
            self.core.sync_event_prices(c, vid, now)
        return json_response({"holidays": [{"date": d, "name": n} for d, n in sorted(days.items())]})

    def api_holidays_romania(self, req):
        self.app.venue_id(req)
        try:
            year = int(req.query.get("year", ""))
        except ValueError:
            year = 0
        try:
            days = price_rules.romanian_holidays(year)
        except PriceError as e:
            raise RuleApiError(e) from None
        return json_response({"year": year, "holidays": [{"date": d, "name": n} for d, n in days]})

    # ------------------------------------------------------------------ venue: events
    def _owned_event(self, c, vid: str, event_id):
        _need_id(event_id, "api.nf_event")
        ev = c.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
        if ev is None or ev["venue_id"] != vid:          # another venue's event looks like a missing one
            raise ApiError(404, "not_found", "api.nf_event")
        return ev

    def api_events(self, req):
        vid = self.app.venue_id(req)
        rows = self.conn().execute(
            "SELECT e.id, e.title, e.starts_at, e.status, e.price_bani, p.format, p.card_id FROM events e "
            "LEFT JOIN event_pricing p ON p.event_id = e.id WHERE e.venue_id = ? ORDER BY e.starts_at, e.id", (vid,)).fetchall()
        return json_response({"formats": list(FORMATS), "events": [
            {"event_id": r["id"], "title": r["title"], "starts_at": r["starts_at"], "status": r["status"],
             "price_bani": r["price_bani"], "format": r["format"], "card_id": r["card_id"]} for r in rows]})

    def api_event_pricing(self, req, event_id):
        """PUT {format, card_id}: either may be null (no format / no card). Omitted keys keep their value. With a card, the
        event's own price becomes the card's default category for its start time (new orders only)."""
        vid = self.app.venue_id(req)
        body = req.json()
        if set(body) - {"format", "card_id"}:
            raise ApiError(400, "bad_input", "price.v_unknown", field_name=sorted(set(body) - {"format", "card_id"})[0][:40])
        now = self.now_s()
        with self.tx() as c:
            ev = self._owned_event(c, vid, event_id)
            cur = c.execute("SELECT * FROM event_pricing WHERE event_id = ?", (ev["id"],)).fetchone()
            fmt = cur["format"] if cur is not None else None
            card_id = cur["card_id"] if cur is not None else None
            if "format" in body:
                try:
                    fmt = price_rules.clean_format(body["format"])
                except PriceError as e:
                    raise RuleApiError(e) from None
            if "card_id" in body:
                card_id = body["card_id"]
                if card_id is not None:
                    card_id = self._card_row(c, card_id, vid)["id"]
            c.execute("INSERT INTO event_pricing (event_id, venue_id, format, card_id, updated_at) VALUES (?,?,?,?,?) "
                      "ON CONFLICT (event_id) DO UPDATE SET format = excluded.format, card_id = excluded.card_id, "
                      "updated_at = excluded.updated_at", (ev["id"], vid, fmt, card_id, now))
            self.core.sync_event_prices(c, vid, now, event_id=ev["id"])
            ev = c.execute("SELECT * FROM events WHERE id = ?", (ev["id"],)).fetchone()
            return json_response({"event_id": ev["id"], "format": fmt, "card_id": card_id, "price_bani": ev["price_bani"],
                                  "table": self.core.table_for_event(c, ev)})

    def api_event_preview(self, req, event_id):
        vid = self.app.venue_id(req)
        c = self.conn()
        ev = self._owned_event(c, vid, event_id)
        ep = self.core.pricing_row(c, ev["id"])
        return json_response({"event_id": ev["id"], "title": ev["title"], "starts_at": ev["starts_at"],
                              "format": ep["format"] if ep else None, "table": self.core.table_for_event(c, ev)})

    # ------------------------------------------------------------------ buyer: categories and quote
    def public_categories(self, c, ev, lang: str) -> dict:
        table = self.core.table_for_event(c, ev)
        seated = c.execute("SELECT 1 FROM seat_layouts WHERE event_id = ?", (ev["id"],)).fetchone() is not None
        out = {"event_id": ev["id"], "seated": seated, "format": None, "categories": [], "max_tickets": MAX_QTY,
               "members": None}
        if table is None:
            return out
        out["format"] = table["format"]
        out["band"] = (table["band_label"] or {}).get(lang) if table["band_label"] else None
        out["day_rule"] = (table["day_rule_label"] or {}).get(lang) if table["day_rule_label"] else None
        out["categories"] = [{"key": cat["key"], "label": price_rules.category_label(cat, lang),
                              "price_bani": cat["price_bani"], "requires_id_check": cat["requires_id_check"]}
                             for cat in table["categories"]]
        prog = members.program(c, ev["venue_id"])
        if prog["enabled"] and c.execute("SELECT 1 FROM members WHERE venue_id = ? AND active = 1 LIMIT 1",
                                         (ev["venue_id"],)).fetchone() is not None:
            out["members"] = {"name": prog[f"name_{lang}"] or prog["name_ro"], "max_tickets": prog["max_member_tickets"]}
        return out

    def api_public_prices(self, req, event_id):
        ev = self.app._public_event(req, event_id, req.headers.get("x-invite-token") or req.query.get("invite"))
        return json_response(self.public_categories(self.conn(), ev, req.lang))

    def member_id(self, c, ev, token) -> str | None:
        """The member a checkout token proves, for this event's venue; None without a token. A bad token is a 400."""
        if token is None:
            return None
        m = members.member_for_token(c, ev["venue_id"], token, self.now())
        if m is None:
            raise ApiError(400, "member_token", "price.mem_err_token")
        return m["id"]

    @staticmethod
    def _shape(b: dict, seated: bool):
        """(categories, seats) of a quote or checkout body, shape-checked."""
        cats, seats = b.get("categories"), b.get("seats")
        if seats is not None:
            if not isinstance(seats, list) or not 1 <= len(seats) <= MAX_QTY or not all(
                    isinstance(s, str) and len(s) <= 8 for s in seats):
                raise ApiError(400, "bad_input", "seat.e_list")
            seats = [s.strip().upper() for s in seats]
        if cats is not None and (not isinstance(cats, list) or not 1 <= len(cats) <= MAX_QTY or not all(
                isinstance(k, str) and len(k) <= 24 for k in cats)):
            raise ApiError(400, "bad_input", "price.err_categories", n=len(seats) if seats else MAX_QTY)
        if seats is not None and cats is not None and len(cats) != len(seats):
            raise ApiError(400, "bad_input", "price.err_categories", n=len(seats))
        return cats, seats

    @staticmethod
    def use_points(b: dict) -> bool:
        v = b.get("use_points", False)
        if not isinstance(v, bool):
            raise ApiError(400, "bad_input", "price.v_bool", field="use_points")
        return v

    @staticmethod
    def points_view(plan) -> dict | None:
        """The member's points in a quote: balance before the order, bani per 100 points (0: not spendable here), and
        what this order would use."""
        if plan.member_id is None:
            return None
        return {"balance": plan.points_balance or 0, "value_bani": plan.points_value, "used": plan.points_used,
                "bani": plan.points_bani}

    def ticket_lines(self, plan, lang: str, seats=None) -> list[dict]:
        """Each ticket: `price_bani` is what is paid for it, `points_bani` what points paid of it (quotes only)."""
        return [{"category": it["category"], "label": it[f"label_{lang}"] if f"label_{lang}" in it else it["label_ro"],
                 "price_bani": it["unit_price_bani"], "points_bani": it.get("points_bani", 0),
                 "category_bani": it["category_bani"],
                 "surcharge_bani": it["surcharge_bani"], "member": bool(it["member_tier"]),
                 "requires_id_check": bool(it.get("id_check", it.get("requires_id_check"))), "seat": it["seat_id"]}
                for it in plan]

    def api_quote(self, req, event_id):
        self._quote_rl.check(req.ip)
        self._quote_rl.add(req.ip)
        ev = self.app._public_event(req, event_id, req.headers.get("x-invite-token") or req.query.get("invite"))
        b = req.json()
        c = self.conn()
        cats, seats = self._shape(b, False)
        if cats is None and seats is None:
            raise ApiError(400, "bad_input", "price.err_categories", n=MAX_QTY)
        member = self.member_id(c, ev, b.get("member_token"))
        pts = self.use_points(b)
        try:
            plan = self.core.quote(c, ev, cats, seats, member, self.now(), use_points=pts)
        except (PriceError, members.MemberError) as e:
            raise RuleApiError(e) from None
        q = pricing.quote_subtotal(plan.subtotal)
        return json_response({"event_id": ev["id"], "tickets": self.ticket_lines(plan.items, req.lang),
                              "subtotal_bani": q.subtotal, "buyer_fee_bani": q.buyer_fee, "total_bani": q.total,
                              "member": None if member is None else {"tier": plan.member_tier, "applied": plan.member_applied,
                                                                     "left": plan.member_left},
                              "points": self.points_view(plan)})

    # ------------------------------------------------------------------ checkout
    def checkout(self, req):
        """POST /api/checkout. A body with `categories`, `member_token` or `use_points` is ours; everything else goes on to
        the handler that was there before, untouched (on an event with a card the engine still prices it, with the default
        category)."""
        body = _peek(req)
        if body is None or (body.get("categories") is None and body.get("member_token") is None
                            and body.get("use_points") is None):
            return self.previous_checkout(req)
        if body.get("lines") is not None:
            raise ApiError(400, "bad_input", "price.err_bundle_mix")
        return self.price_checkout(req, body)

    def price_checkout(self, req, b: dict):
        app = self.app
        app.rl["checkout"].check(req.ip)
        app.rl["checkout"].add(req.ip)
        event_id = app.need_id(b.get("event_id"))
        who = app.buyer_details(b)
        bundles = getattr(app, "_bundles_ext", None)     # the age tick ("I am 18 or older") is asked the same way here
        need = bundles._age_gate(b) if bundles is not None else None
        cats, seats = self._shape(b, False)
        qty = b.get("qty")
        if isinstance(qty, bool) or not isinstance(qty, int) or not 1 <= qty <= MAX_QTY:
            raise ApiError(400, "bad_input", "api.v_qty")
        if seats is not None and qty != len(seats):
            raise ApiError(400, "bad_input", "seat.e_qty")
        if cats is not None and len(cats) != qty:
            raise ApiError(400, "bad_input", "price.err_categories", n=qty)
        idem = b.get("idempotency_key")
        if not isinstance(idem, str) or not IDEM_RE.match(idem):
            raise ApiError(400, "bad_input", "api.v_idem")
        invite = b.get("invite_token")
        if invite is not None and (not isinstance(invite, str) or len(invite) > 128):
            raise ApiError(400, "bad_input", "api.v_invite")
        pts = self.use_points(b)
        app.rl["invite_fail"].check(req.ip)
        try:
            ev = self.engine.get_event(event_id, invite)
            app.need_phone(who, ev)
            member = self.member_id(self.conn(), ev, b.get("member_token"))
            plan = self.core.quote(self.conn(), ev, cats if cats is not None else None, seats, member, self.now(),
                                   use_points=pts) if (cats is not None or seats is not None) else None
            if plan is not None and plan.subtotal > 0 and app.provider is None:
                raise ApiError(503, "payments_unavailable", "api.no_payments")     # before holding anything
            order = self.engine.reserve(event_id, who["email"], qty, idem, invite_token=invite, seats=seats,
                                        buyer_name=who["name"], buyer_phone=who["phone"], categories=cats, member_id=member,
                                        use_points=pts)
        except (PriceError, members.MemberError) as e:
            raise RuleApiError(e) from None
        except EngineError as e:
            if e.code == "forbidden" and "too many" not in e.message:
                app.rl["invite_fail"].add(req.ip)
            if seats is not None:
                return self._seating.failure(req, e, hide_forbidden=True)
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
            payment = app.start_payment(order)
        view = app.order_view(order, payment=payment, event=app._event_summary(ev))
        if order.get("seats"):
            view = self._seating.decorate(view, order)
        view["ticket_prices"] = self.ticket_lines(order.get("ticket_prices", []), req.lang)
        spend = members.spend_of(self.conn(), order["id"])
        if spend is not None:
            view["points"] = {"used": spend["points"], "bani": spend["value_bani"], "status": spend["status"]}
        if need is not None:
            bundles._age_keep(need, json.dumps({"order_id": order["id"]}).encode(), req.lang)
        return json_response(view)

    # ------------------------------------------------------------------ the POS
    def pos_categories(self, event_id: str) -> list[dict]:
        """The categories the till offers for an event ([] without a card): key, labels, price, id check."""
        c = self.conn()
        ev = c.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
        table = self.core.table_for_event(c, ev) if ev is not None else None
        if table is None:
            return []
        return [{"key": cat["key"], "label_ro": price_rules.category_label(cat, "ro"),
                 "label_en": price_rules.category_label(cat, "en"), "price_bani": cat["price_bani"],
                 "id_check": cat["requires_id_check"]} for cat in table["categories"]]

    # ------------------------------------------------------------------ pages
    def event_hook(self, req, view: dict) -> dict | None:
        """The category picker on /e/<id> (and the member box): nothing at all for an event without a card."""
        c = self.conn()
        ev = c.execute("SELECT * FROM events WHERE id = ?", (view["id"],)).fetchone()
        if ev is None or self.core.card_for_event(c, ev["id"]) is None:
            return None
        lang, L, esc = req.lang, pages.L, pages.esc
        seated = c.execute("SELECT 1 FROM seat_layouts WHERE event_id = ?", (ev["id"],)).fetchone() is not None
        base = f"/api/public/events/{ev['id']}"
        html = (f'<section class="card prices" id="prices" aria-labelledby="prices-h" data-url="{esc(base + "/prices")}" '
                f'data-quote-url="{esc(base + "/price-quote")}" data-member-url="{esc(base + "/member")}" '
                f'data-seated="{1 if seated else 0}">'
                f'<h2 id="prices-h">{L(lang, "price.pick_h")}</h2>'
                f'<p class="hint" id="prices-help">{L(lang, "price.pick_seats_help" if seated else "price.pick_help")}</p>'
                f'<noscript><p class="error">{L(lang, "price.noscript")}</p></noscript>'
                f'<div id="prices-list"></div><div id="prices-member"></div>'
                f'<p class="msg" id="prices-msg" role="status"></p></section>')
        return {"bundles": html, "head": '<link rel="stylesheet" href="/static/prices.css">', "scripts": ("prices.js",)}

    def ticket_hook(self, lang: str, order: dict, event: dict | None) -> dict:
        """The category of each ticket (and 'ID required') on the ticket page."""
        per = {}
        for t in order.get("tickets", []) if order.get("status") == "paid" else []:
            cat = t.get("category")
            if not cat:
                continue
            label = cat.get(f"label_{lang}") or cat["label_ro"]
            badge = (f' <span class="badge id-badge">{pages.L(lang, "price.id_badge")}</span>' if cat["id_check"] else "")
            member = f' <span class="badge">{pages.L(lang, "price.member_badge")}</span>' if cat.get("member") else ""
            per[t["id"]] = (f'<p class="ticket-cat"><strong>{pages.esc(label)}</strong> &middot; '
                            f'{pages.esc(pages.money(cat["price_bani"], lang))}{member}{badge}</p>')
        return {"per_ticket": per, "styles": ("prices.css",)} if per else {}

    def page_prices(self, req):
        lang, L = req.lang, pages.L
        body = f"""
<h1>{L(lang, 'price.page_h')}</h1>
<section id="login" class="card" aria-labelledby="dl-h">
  <h2 id="dl-h">{L(lang, 'dash.key_h')}</h2>
  <p class="muted">{L(lang, 'dash.key_p')}</p>
  <form id="f-login" novalidate>
    {pages._field(lang, 'key', 'dash.key_l', type_='password', extra='autocomplete="off" maxlength="256" required')}
    <p class="error" id="login-err" role="alert"></p>
    <button class="btn primary" type="submit">{L(lang, 'dash.key_btn')}</button>
  </form>
</section>
<div id="board" class="pc-page" hidden>
  <p class="right"><a class="btn small" href="/members">{L(lang, 'price.nav_members')}</a> <a class="btn small" href="/dashboard">{L(lang, 'door.back')}</a> <button class="btn small" type="button" id="logout">{L(lang, 'dash.logout')}</button></p>
  <p class="muted">{L(lang, 'price.page_p')}</p>
  <div class="tabs" role="tablist" aria-label="{L(lang, 'price.page_h')}">
    <button type="button" class="tab" role="tab" id="tab-cards" aria-controls="panel-cards" aria-selected="true">{L(lang, 'price.tab_cards')}</button>
    <button type="button" class="tab" role="tab" id="tab-events" aria-controls="panel-events" aria-selected="false" tabindex="-1">{L(lang, 'price.tab_events')}</button>
    <button type="button" class="tab" role="tab" id="tab-holidays" aria-controls="panel-holidays" aria-selected="false" tabindex="-1">{L(lang, 'price.tab_holidays')}</button>
  </div>
  <section id="panel-cards" role="tabpanel" aria-labelledby="tab-cards" class="panel"></section>
  <section id="panel-events" role="tabpanel" aria-labelledby="tab-events" class="panel" hidden></section>
  <section id="panel-holidays" role="tabpanel" aria-labelledby="tab-holidays" class="panel" hidden></section>
</div>
<p class="error" id="board-err" role="alert"></p>
"""
        markup = pages.layout(lang, i18n.tr(lang, "price.page_h"), body, scripts=("pricecards.js",), noindex=True,
                              page="prices", styles=("bundles.css", "prices.css"))
        return self.app.page(req, markup, private=True)


# =============================================================================== texts (buyer and venue pages)
_RO = {
    "price.pick_h": "Tipuri de bilete",
    "price.pick_help": "Alege câte bilete vrei din fiecare categorie. Reducerile pentru elevi, studenți și pensionari se verifică la intrare.",
    "price.pick_seats_help": "Alege locurile pe hartă, apoi categoria fiecărui loc. Suplimentul VIP se adaugă la prețul categoriei.",
    "price.noscript": "Alegerea categoriilor are nevoie de JavaScript.",
    "price.member_badge": "Preț de membru",
    "price.err_nf_card": "Cartela de prețuri nu a fost găsită.",
    "price.err_in_use": "Cartela este folosită de cel puțin un eveniment. Scoate-o întâi de la evenimente.",
    "price.err_too_many": "O locație poate avea cel mult {n} cartele de prețuri.",
    "price.page_h": "Prețuri",
    "price.page_p": "Cartele de prețuri: preț de bază pe format (2D, 3D, IMAX), intervale orare, reguli pe zile și categorii de bilete. "
                    "Ordinea de calcul: format, interval orar, zi, categorie, nivel de membru; suplimentul VIP se adaugă la final.",
    "price.tab_cards": "Cartele", "price.tab_events": "Evenimente", "price.tab_holidays": "Sărbători",
    "price.nav_prices": "Prețuri", "price.nav_members": "Membri",
    # --- event page (prices.js)
    "price.js_loading": "Se calculează prețul...", "price.js_none": "Alege cel puțin un bilet.",
    "price.js_less": "Mai puține bilete: {label}", "price.js_more": "Mai multe bilete: {label}",
    "price.js_seat_cat": "Categoria pentru locul {seat}", "price.js_line": "{n} × {label}",
    "price.js_bundles_note": "Categoriile nu se combină cu pachetele: biletele simple de lângă un pachet au prețul standard.",
    "price.js_member_q": "Ai card de membru {name}?", "price.js_card_l": "Numărul cardului",
    "price.js_email_l": "Emailul de pe card", "price.js_send": "Trimite codul pe email",
    "price.js_sent": "Dacă datele sunt ale unui membru, am trimis un cod de 6 cifre la {email}. Este valabil 10 minute.",
    "price.js_code_l": "Codul de 6 cifre din email", "price.js_verify": "Verifică codul", "price.js_again": "Alt card",
    "price.js_member_on": "Preț de membru {tier}: se aplică la cel mult {n} bilete.",
    "price.js_member_none": "Ai folosit deja prețul de membru pentru acest eveniment.",
    "price.js_member_off": "Renunță la prețul de membru",
    "price.js_points_use": "Plătește cu punctele: ai {n} puncte, adică {value}.",
    "price.js_points_line": "Puncte folosite ({n})",
    "price.js_points_min": "Plata cu cardul are minimum 2,00 lei, așa că punctele acoperă puțin mai puțin.",
}
_EN = {
    "price.pick_h": "Ticket types",
    "price.pick_help": "Choose how many tickets of each category you want. Pupil, student and pensioner discounts are checked at the door.",
    "price.pick_seats_help": "Choose your seats on the map, then the category of each seat. The VIP surcharge is added to the category price.",
    "price.noscript": "Choosing categories needs JavaScript.",
    "price.member_badge": "Member price",
    "price.err_nf_card": "Price card not found.",
    "price.err_in_use": "The card is used by at least one event. Remove it from those events first.",
    "price.err_too_many": "A venue can have at most {n} price cards.",
    "price.page_h": "Prices",
    "price.page_p": "Price cards: a base price per format (2D, 3D, IMAX), time bands, day rules and ticket categories. "
                    "Order of calculation: format, time band, day, category, member tier; the VIP surcharge is added last.",
    "price.tab_cards": "Cards", "price.tab_events": "Events", "price.tab_holidays": "Holidays",
    "price.nav_prices": "Prices", "price.nav_members": "Members",
    "price.js_loading": "Working out the price...", "price.js_none": "Choose at least one ticket.",
    "price.js_less": "Fewer tickets: {label}", "price.js_more": "More tickets: {label}",
    "price.js_seat_cat": "Category for seat {seat}", "price.js_line": "{n} × {label}",
    "price.js_bundles_note": "Categories do not combine with bundles: plain tickets next to a bundle have the standard price.",
    "price.js_member_q": "Do you have a {name} member card?", "price.js_card_l": "Card number",
    "price.js_email_l": "E-mail on the card", "price.js_send": "Send the code by e-mail",
    "price.js_sent": "If these are a member's details, we sent a 6-digit code to {email}. It is valid for 10 minutes.",
    "price.js_code_l": "The 6-digit code from the e-mail", "price.js_verify": "Check the code", "price.js_again": "Another card",
    "price.js_member_on": "{tier} member price: applies to at most {n} tickets.",
    "price.js_member_none": "You have already used the member price for this event.",
    "price.js_member_off": "Drop the member price",
    "price.js_points_use": "Pay with points: you have {n} points, worth {value}.",
    "price.js_points_line": "Points used ({n})",
    "price.js_points_min": "A card payment is at least 2.00 lei, so the points cover a little less.",
}
if "price.pick_h" not in i18n.RO:
    i18n.register("price.", _RO, _EN)

# --- the venue's /prices page (pricecards.js) and the dashboard row (pricesdash.js)
_UI_RO = {
    "price.day_mon": "Lun", "price.day_tue": "Mar", "price.day_wed": "Mie", "price.day_thu": "Joi", "price.day_fri": "Vin",
    "price.day_sat": "Sâm", "price.day_sun": "Dum", "price.day_weekend": "Weekend", "price.day_holiday": "Sărbătoare",
    "price.ui_cards_h": "Cartele de prețuri", "price.ui_new_tpl": "Cartelă nouă (model cinema)", "price.ui_new_empty": "Cartelă goală",
    "price.ui_no_cards": "Nu ai încă nicio cartelă. Pornește de la modelul de cinema și schimbă prețurile.",
    "price.ui_edit": "Modifică", "price.ui_copy": "Copiază", "price.ui_delete": "Șterge", "price.ui_copy_of": "Copie: {name}",
    "price.ui_deleted": "Cartela a fost ștearsă.", "price.ui_base_only": "Preț de bază {price}",
    "price.ui_card_sum": "{bands} intervale orare · {rules} reguli de zi · {cats} categorii · folosită la {events} evenimente",
    "price.ui_key": "Cheie", "price.ui_label_ro": "Nume (RO)", "price.ui_label_en": "Nume (EN)", "price.ui_from": "De la",
    "price.ui_to": "Până la", "price.ui_mode": "Cum se aplică", "price.ui_value": "Valoare",
    "price.ui_mode_amount": "+/- lei", "price.ui_mode_percent": "+/- %", "price.ui_mode_price": "Preț fix (lei)",
    "price.ui_mode_off": "% reducere", "price.ui_days": "Zile", "price.ui_age_min": "Vârsta minimă", "price.ui_age_max": "Vârsta maximă",
    "price.ui_id_check": "Se cere legitimație la intrare", "price.ui_remove": "Scoate",
    "price.ui_max_rows": "Cel mult {n} rânduri.", "price.ui_edit_h": "Modifici: {name}", "price.ui_new_h": "Cartelă nouă",
    "price.ui_name": "Numele cartelei", "price.ui_base": "Preț de bază (lei)", "price.ui_general": "General",
    "price.ui_base_hint": "Folosit pentru un eveniment fără format sau cu un format care nu are preț mai jos.",
    "price.ui_formats": "Preț pe format", "price.ui_formats_hint": "Lasă gol un format ca să folosească prețul de bază.",
    "price.ui_format_price": "{format} (lei)", "price.ui_format_none": "preț de bază",
    "price.ui_add_band": "Adaugă interval orar", "price.ui_bands": "Intervale orare",
    "price.ui_bands_hint": "Ora de început a evenimentului, în România. „De la” intră în interval, „Până la” nu (17:00 este seara, 16:59 nu). "
                           "Un interval poate trece de miezul nopții (22:00-06:00). Intervalele nu se suprapun.",
    "price.ui_add_rule": "Adaugă regulă de zi", "price.ui_rules": "Reguli pe zile",
    "price.ui_rules_hint": "Se aplică PRIMA regulă din listă care se potrivește cu ziua evenimentului: pune „Sărbătoare” înaintea lui „Weekend” "
                           "dacă vrei să câștige.",
    "price.ui_add_cat": "Adaugă categorie", "price.ui_cats": "Categorii de bilete",
    "price.ui_cats_hint": "Prima categorie este cea implicită (prețul afișat al evenimentului). Reducerea se calculează din prețul după oră și zi.",
    "price.ui_save": "Salvează", "price.ui_cancel": "Renunță", "price.ui_fix_field": "Verifică valoarea marcată.",
    "price.ui_saved": "Salvat.", "price.ui_preview_h": "Previzualizare prețuri",
    "price.ui_preview_hint": "Prețul fiecărei categorii pe format și interval orar, calculat de server exact ca la vânzare (fără preț de membru și fără supliment VIP).",
    "price.ui_preview_day": "Zi", "price.ui_preview_plain": "Zi obișnuită (fără regulă)", "price.ui_other_fmt": "Alt format / fără format",
    "price.ui_grid_caption": "{format} · bază {price}", "price.ui_grid_cat": "Categorie", "price.ui_grid_price": "Preț",
    "price.ui_id_short": "legitimație",
    "price.ui_events_h": "Formatul și cartela fiecărui eveniment",
    "price.ui_events_hint": "Cu o cartelă, prețul afișat al evenimentului devine prețul categoriei implicite. Comenzile plătite nu se schimbă.",
    "price.ui_event_preview": "Vezi prețurile", "price.ui_no_format": "Fără format", "price.ui_no_card": "Fără cartelă (un singur preț)",
    "price.ui_event_saved": "Salvat. Prețul afișat: {price}.", "price.ui_format": "Format", "price.ui_card": "Cartelă de prețuri",
    "price.ui_event_no_card": "Evenimentul nu are cartelă: are un singur preț.",
    "price.ui_step_base": "Bază pentru {format}: {price}", "price.ui_step_band": "Interval „{band}”: {price}",
    "price.ui_step_no_band": "Niciun interval orar", "price.ui_step_day": "Regula „{rule}”: {price}",
    "price.ui_step_no_day": "Nicio regulă de zi", "price.ui_local": "Începe la {when} (ora României)",
    "price.ui_hol_h": "Sărbători", "price.ui_hol_hint": "Zilele în care se aplică regula „Sărbătoare”. Le poți completa cu zilele libere legale și apoi modifica.",
    "price.ui_hol_date": "Data (AAAA-LL-ZZ)", "price.ui_hol_name": "Nume", "price.ui_hol_add": "Adaugă o zi",
    "price.ui_hol_fill": "Adaugă zilele libere legale din România", "price.ui_hol_filled": "Am adăugat zilele libere. Salvează ca să se aplice.",
    "price.ui_hol_year": "Anul",
    "price.dash_links": "Prețuri și membri",
}
_UI_EN = {
    "price.day_mon": "Mon", "price.day_tue": "Tue", "price.day_wed": "Wed", "price.day_thu": "Thu", "price.day_fri": "Fri",
    "price.day_sat": "Sat", "price.day_sun": "Sun", "price.day_weekend": "Weekend", "price.day_holiday": "Holiday",
    "price.ui_cards_h": "Price cards", "price.ui_new_tpl": "New card (cinema template)", "price.ui_new_empty": "Empty card",
    "price.ui_no_cards": "No card yet. Start from the cinema template and change the prices.",
    "price.ui_edit": "Edit", "price.ui_copy": "Copy", "price.ui_delete": "Delete", "price.ui_copy_of": "Copy: {name}",
    "price.ui_deleted": "The card was deleted.", "price.ui_base_only": "Base price {price}",
    "price.ui_card_sum": "{bands} time bands · {rules} day rules · {cats} categories · used by {events} events",
    "price.ui_key": "Key", "price.ui_label_ro": "Name (RO)", "price.ui_label_en": "Name (EN)", "price.ui_from": "From",
    "price.ui_to": "Until", "price.ui_mode": "How it applies", "price.ui_value": "Value",
    "price.ui_mode_amount": "+/- RON", "price.ui_mode_percent": "+/- %", "price.ui_mode_price": "Fixed price (RON)",
    "price.ui_mode_off": "% off", "price.ui_days": "Days", "price.ui_age_min": "Minimum age", "price.ui_age_max": "Maximum age",
    "price.ui_id_check": "ID is checked at the door", "price.ui_remove": "Remove",
    "price.ui_max_rows": "At most {n} rows.", "price.ui_edit_h": "Editing: {name}", "price.ui_new_h": "New card",
    "price.ui_name": "Card name", "price.ui_base": "Base price (RON)", "price.ui_general": "General",
    "price.ui_base_hint": "Used for an event with no format, or a format that has no price below.",
    "price.ui_formats": "Price per format", "price.ui_formats_hint": "Leave a format empty to use the base price.",
    "price.ui_format_price": "{format} (RON)", "price.ui_format_none": "base price",
    "price.ui_add_band": "Add a time band", "price.ui_bands": "Time bands",
    "price.ui_bands_hint": "The event's start time in Romania. \"From\" is in the band, \"Until\" is not (17:00 is evening, 16:59 is not). "
                           "A band may cross midnight (22:00-06:00). Bands never overlap.",
    "price.ui_add_rule": "Add a day rule", "price.ui_rules": "Day rules",
    "price.ui_rules_hint": "The FIRST rule in the list that matches the event's day applies: put \"Holiday\" before \"Weekend\" if it should win.",
    "price.ui_add_cat": "Add a category", "price.ui_cats": "Ticket categories",
    "price.ui_cats_hint": "The first category is the default (the event's shown price). Discounts are worked out from the price after time and day.",
    "price.ui_save": "Save", "price.ui_cancel": "Cancel", "price.ui_fix_field": "Check the marked value.",
    "price.ui_saved": "Saved.", "price.ui_preview_h": "Price preview",
    "price.ui_preview_hint": "Every category's price per format and time band, worked out by the server exactly as at checkout (no member price, no VIP surcharge).",
    "price.ui_preview_day": "Day", "price.ui_preview_plain": "Ordinary day (no rule)", "price.ui_other_fmt": "Other format / no format",
    "price.ui_grid_caption": "{format} · base {price}", "price.ui_grid_cat": "Category", "price.ui_grid_price": "Price",
    "price.ui_id_short": "ID",
    "price.ui_events_h": "Format and card of each event",
    "price.ui_events_hint": "With a card, the event's shown price becomes the default category's price. Paid orders never change.",
    "price.ui_event_preview": "See the prices", "price.ui_no_format": "No format", "price.ui_no_card": "No card (one price)",
    "price.ui_event_saved": "Saved. Shown price: {price}.", "price.ui_format": "Format", "price.ui_card": "Price card",
    "price.ui_event_no_card": "The event has no card: it has one price.",
    "price.ui_step_base": "Base for {format}: {price}", "price.ui_step_band": "Band \"{band}\": {price}",
    "price.ui_step_no_band": "No time band", "price.ui_step_day": "Rule \"{rule}\": {price}",
    "price.ui_step_no_day": "No day rule", "price.ui_local": "Starts at {when} (Romanian time)",
    "price.ui_hol_h": "Holidays", "price.ui_hol_hint": "The days the \"Holiday\" rule applies to. Fill in Romania's legal days off, then edit.",
    "price.ui_hol_date": "Date (YYYY-MM-DD)", "price.ui_hol_name": "Name", "price.ui_hol_add": "Add a day",
    "price.ui_hol_fill": "Add Romania's legal days off", "price.ui_hol_filled": "Days off added. Save to apply them.",
    "price.ui_hol_year": "Year",
    "price.dash_links": "Prices and members",
}
if "price.ui_cards_h" not in i18n.RO:
    i18n.register("price.", _UI_RO, _UI_EN)


def routes(app):
    p = Prices(app)
    app._prices_ext = p
    app.event_media_hooks.append(p.event_hook)
    app.ticket_hooks.append(p.ticket_hook)
    # POST /api/checkout: bodies with categories or a member token are ours, everything else goes to the previous handler
    prev = next((h for m, rx, h in app.routes if m == "POST" and rx.fullmatch("/api/checkout")), None)
    p.previous_checkout = prev or app.api_checkout
    i = r"([A-Za-z0-9-]{1,64})"
    return [
        ("GET", r"/prices", p.page_prices),
        ("GET", r"/api/price-cards", p.api_cards),
        ("POST", r"/api/price-cards", p.api_card_create),
        ("GET", r"/api/price-cards/template", p.api_template),
        ("POST", r"/api/price-cards/preview", p.api_preview),
        ("GET", rf"/api/price-cards/{i}", p.api_card_get),
        ("PUT", rf"/api/price-cards/{i}", p.api_card_update),
        ("PATCH", rf"/api/price-cards/{i}", p.api_card_update),
        ("DELETE", rf"/api/price-cards/{i}", p.api_card_delete),
        ("GET", r"/api/prices/holidays", p.api_holidays),
        ("PUT", r"/api/prices/holidays", p.api_holidays_put),
        ("GET", r"/api/prices/holidays/romania", p.api_holidays_romania),
        ("GET", r"/api/prices/events", p.api_events),
        ("PUT", rf"/api/events/{i}/pricing", p.api_event_pricing),
        ("GET", rf"/api/events/{i}/price-preview", p.api_event_preview),
        ("GET", rf"/api/public/events/{i}/prices", p.api_public_prices),
        ("POST", rf"/api/public/events/{i}/price-quote", p.api_quote),
        ("POST", r"/api/checkout", p.checkout),
    ]
