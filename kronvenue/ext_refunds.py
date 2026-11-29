"""Online refunds and event cancellation, from the venue's Dashboard.

KronVenue's refund policy (buyer terms art. 4.3 and 7, venue contract art. 2.7-2.8): a refund is always the WHOLE order,
ticket price and processing fee, and KronVenue gives its fee and commission back to the venue; Stripe's own processing
fee stays with the platform. There are no partial refunds here.

    GET  /api/events/{id}/orders               venue key: the event's online orders, for refunds
         -> {"event_id", "event_status", "orders": [{ref, buyer, email_hint, qty, subtotal_bani, buyer_fee_bani,
             total_bani, status, paid_at, refund}], "to_refund": n}
    POST /api/events/{id}/orders/{ref}/refund  venue key: refund that order in full -> {"order": row}
    POST /api/events/{id}/cancel               venue key, {"confirm": true}: stop sales, then refund every order
         -> {"event_status": "cancelled", "refunded": n, "failed": [{ref, message}], "remaining": n}
         Refunds run in batches (at most BATCH orders or BUDGET seconds per call): call again while `remaining` > 0.

For each order: the payment provider refunds first (PaymentProvider.refund, idempotent per order), then
Engine.refund_order (tickets void, unused places back on sale, vouchers void, member points back), then the buyer's
email (outbox refund-<order>.eml). A free order has nothing to give back: on a cancelled event its tickets are voided and
the buyer is told. Every attempt is kept in order_refunds (a failed one with the provider's reason, so the venue sees it
and can try again). A refund made in the Stripe Dashboard arrives as charge.refunded and is applied the same way.

Buyer data: the list shows the buyer's name and a shortened address (enough to find the person who asks for a refund),
never the order id (it opens the tickets); the calls are rate limited per venue. Door (POS) sales are refunded in the
till, not here: their money never went through the provider.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formatdate

from . import db, i18n, mailer, pages
from .api import ApiError, RateLimiter, json_response
from .engine import EngineError
from .payments import PaymentError

log = logging.getLogger("kronvenue.refunds")

BATCH = 25                 # orders refunded per cancel call at most
BUDGET = 12.0              # seconds of provider calls per cancel call at most (well under the server's timeout)
LIST_CALLS = (60, 600)     # per venue
ACT_CALLS = (300, 600)     # per venue: a cancellation of a full hall takes a few dozen calls

SCHEMA = """
CREATE TABLE IF NOT EXISTS order_refunds (
  order_id    TEXT PRIMARY KEY REFERENCES orders(id),
  venue_id    TEXT NOT NULL,
  event_id    TEXT NOT NULL,
  amount_bani INTEGER NOT NULL CHECK (amount_bani >= 0),
  provider    TEXT NOT NULL,
  refund_ref  TEXT NOT NULL DEFAULT '',
  status      TEXT NOT NULL CHECK (status IN ('succeeded', 'pending', 'failed')),
  reason      TEXT NOT NULL CHECK (reason IN ('venue', 'event_cancelled', 'provider_dashboard')),
  message     TEXT NOT NULL DEFAULT '',
  created_at  TEXT NOT NULL,
  updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS order_refunds_event ON order_refunds (event_id);
"""

RO = {
    "refund.e_confirm": "Confirmă anularea: trimite {\"confirm\": true}.",
    "refund.e_ref": "Comanda nu există la acest eveniment.",
    "refund.e_provider": "Rambursarea nu a mers: {detail}. Încearcă din nou; dacă se repetă, scrie-ne.",
    "refund.e_state": "Comanda nu poate fi rambursată (stare: {status}).",
    "refund.mail_subject": "Rambursare: {title}",
    "refund.mail_subject_cancel": "Eveniment anulat: {title}",
    "refund.mail_cancel": "Organizatorul a anulat evenimentul „{title}” ({when}).",
    "refund.mail_venue": "Organizatorul evenimentului „{title}” ({when}) ți-a rambursat comanda.",
    "refund.mail_paid": "Primești înapoi integral suma plătită: {total} (bilete {subtotal} + taxa de procesare {fee}). "
                        "Banii ajung pe cardul folosit la plată în câteva zile lucrătoare, după termenele băncii tale.",
    "refund.mail_free": "Biletele tale erau gratuite, deci nu ai nimic de primit înapoi.",
    "refund.mail_void": "Biletele acestei comenzi nu mai sunt valabile.",
    "refund.mail_order": "Comanda: {url}",
    "refund.mail_sign": "Mulțumim,\nKronVenue",
    # dashboard (refundsdash.js)
    "refund.btn": "Comenzi și rambursări",
    "refund.h": "Comenzi online",
    "refund.policy": "O rambursare este întotdeauna integrală: cumpărătorul primește biletele și taxa de procesare, "
                     "iar KronVenue îți returnează comisionul și taxa pentru acea comandă.",
    "refund.none": "Nicio comandă online încă.",
    "refund.row": "{buyer} ({email}) · {qty} · {total}",
    "refund.qty_1": "1 bilet", "refund.qty_n": "{n} bilete", "refund.qty_de": "{n} de bilete",
    "refund.st_paid": "Plătită", "refund.st_refund_due": "De rambursat", "refund.st_refunded": "Rambursată",
    "refund.st_pending": "Rambursare în curs",
    "refund.st_failed": "Rambursarea nu a mers: {message}",
    "refund.act": "Rambursează",
    "refund.ask": "Rambursezi integral {total} lui {buyer}? Biletele nu mai sunt valabile, iar locurile revin la vânzare.",
    "refund.yes": "Da, rambursează {total}",
    "refund.no": "Renunț",
    "refund.done": "Comanda a fost rambursată ({total}).",
    "refund.cancel_btn": "Anulează evenimentul",
    "refund.cancel_h": "Anulezi evenimentul?",
    "refund.cancel_p": "Vânzările se opresc imediat, evenimentul dispare din liste, iar fiecare cumpărător online "
                       "primește banii înapoi integral (bilete + taxa de procesare) și un e-mail. Anularea nu se mai "
                       "poate retrage.",
    "refund.cancel_ack": "Înțeleg că anularea este definitivă și că toate comenzile online se rambursează.",
    "refund.cancel_need": "Bifează mai întâi că înțelegi că anularea este definitivă.",
    "refund.cancel_go": "Anulează și rambursează tot",
    "refund.cancel_progress": "Rambursate: {done}. Rămase: {left}.",
    "refund.cancel_done": "Evenimentul este anulat și toate comenzile online sunt rambursate.",
    "refund.cancel_left": "Evenimentul este anulat. Au rămas {left} comenzi nerambursate; vezi motivul la fiecare și "
                          "încearcă din nou.",
    "refund.cancel_retry": "Rambursează comenzile rămase",
    "refund.to_refund": "De rambursat: {n} comenzi.",
}
EN = {
    "refund.e_confirm": "Confirm the cancellation: send {\"confirm\": true}.",
    "refund.e_ref": "There is no such order for this event.",
    "refund.e_provider": "The refund did not go through: {detail}. Try again; if it happens again, write to us.",
    "refund.e_state": "This order cannot be refunded (status: {status}).",
    "refund.mail_subject": "Refund: {title}",
    "refund.mail_subject_cancel": "Event cancelled: {title}",
    "refund.mail_cancel": "The organiser has cancelled the event \"{title}\" ({when}).",
    "refund.mail_venue": "The organiser of \"{title}\" ({when}) has refunded your order.",
    "refund.mail_paid": "You get the whole amount back: {total} (tickets {subtotal} + processing fee {fee}). "
                        "The money reaches the card you paid with within a few working days, depending on your bank.",
    "refund.mail_free": "Your tickets were free, so there is nothing to pay back.",
    "refund.mail_void": "The tickets of this order are no longer valid.",
    "refund.mail_order": "Your order: {url}",
    "refund.mail_sign": "Thank you,\nKronVenue",
    "refund.btn": "Orders and refunds",
    "refund.h": "Online orders",
    "refund.policy": "A refund is always in full: the buyer gets the tickets and the processing fee back, and KronVenue "
                     "gives you back the commission and fee of that order.",
    "refund.none": "No online orders yet.",
    "refund.row": "{buyer} ({email}) · {qty} · {total}",
    "refund.qty_1": "1 ticket", "refund.qty_n": "{n} tickets", "refund.qty_de": "{n} tickets",
    "refund.st_paid": "Paid", "refund.st_refund_due": "To refund", "refund.st_refunded": "Refunded",
    "refund.st_pending": "Refund in progress",
    "refund.st_failed": "The refund did not go through: {message}",
    "refund.act": "Refund",
    "refund.ask": "Refund {total} in full to {buyer}? The tickets stop being valid and the places go back on sale.",
    "refund.yes": "Yes, refund {total}",
    "refund.no": "Keep it",
    "refund.done": "The order was refunded ({total}).",
    "refund.cancel_btn": "Cancel the event",
    "refund.cancel_h": "Cancel this event?",
    "refund.cancel_p": "Sales stop at once, the event leaves the lists, and every online buyer gets their money back in "
                       "full (tickets + processing fee) and an email. A cancellation cannot be undone.",
    "refund.cancel_ack": "I understand that the cancellation is final and that every online order is refunded.",
    "refund.cancel_need": "First tick that you understand the cancellation is final.",
    "refund.cancel_go": "Cancel and refund everything",
    "refund.cancel_progress": "Refunded: {done}. Left: {left}.",
    "refund.cancel_done": "The event is cancelled and every online order is refunded.",
    "refund.cancel_left": "The event is cancelled. {left} orders are not refunded yet; see the reason on each and try "
                          "again.",
    "refund.cancel_retry": "Refund the remaining orders",
    "refund.to_refund": "To refund: {n} orders.",
}
i18n.register("refund.", RO, EN)


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def email_hint(address: str | None) -> str:
    """'maria.pop@example.ro' -> 'ma***@example.ro': enough to recognise the person, not to write to them."""
    local, sep, domain = str(address or "").partition("@")
    if not sep:
        return "***"
    return f"{local[:2]}***@{domain}"


class Refunds:
    def __init__(self, app):
        self.app = app
        self.engine = app.engine
        self._local = threading.local()
        self.conn().executescript(SCHEMA)
        app.rl.setdefault("refund_list", RateLimiter(*LIST_CALLS))
        app.rl.setdefault("refund_act", RateLimiter(*ACT_CALLS))

    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = db.connect(self.engine.db_path)
            self._local.conn = c
        return c

    # ---------------------------------------------------------------- storage
    def _records(self, event_id: str) -> dict:
        rows = self.conn().execute("SELECT * FROM order_refunds WHERE event_id = ?", (event_id,)).fetchall()
        return {r["order_id"]: r for r in rows}

    def _save(self, vid, order, *, status, reason, refund_ref="", message="") -> None:
        now = _iso(self.engine.clock())          # the engine's clock: the refund date sits on the same timeline as payments
        self.conn().execute(
            "INSERT INTO order_refunds (order_id, venue_id, event_id, amount_bani, provider, refund_ref, status, reason, "
            "message, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (order_id) DO UPDATE "
            "SET refund_ref = CASE WHEN excluded.refund_ref <> '' THEN excluded.refund_ref ELSE order_refunds.refund_ref END, "
            "status = excluded.status, reason = excluded.reason, message = excluded.message, updated_at = excluded.updated_at",
            (order["order_id"], vid, order.get("event_id") or "", int(order["total_bani"]),
             getattr(self.app.provider, "name", "none"), refund_ref[:200], status, reason, message[:300], now, now))

    # ---------------------------------------------------------------- one refund
    def refund_one(self, vid: str, event_id: str, order: dict, reason: str) -> dict:
        """Refund one order of `engine.online_orders`. Returns {"ok": bool, "message": str}."""
        if order["status"] == "refunded":
            return {"ok": True, "message": ""}
        if order["status"] not in ("paid", "refund_due"):
            return {"ok": False, "message": i18n.tr(i18n.DEFAULT, "refund.e_state", status=order["status"])}
        order = {**order, "event_id": event_id, "id": order["order_id"]}
        status, ref = "succeeded", ""
        if int(order["total_bani"]) > 0:
            provider = self.app.provider
            try:
                if provider is None:
                    raise PaymentError("not_supported", "no payment provider")
                res = provider.refund(order)
            except PaymentError as e:
                self._save(vid, order, status="failed", reason=reason, message=e.message)
                return {"ok": False, "message": e.message}
            except Exception as e:  # a network failure the provider did not wrap: never a half-done refund
                log.error("refund call failed: %s", type(e).__name__)
                self._save(vid, order, status="failed", reason=reason, message=type(e).__name__)
                return {"ok": False, "message": type(e).__name__}
            status, ref = res.get("status", "succeeded"), str(res.get("refund_ref") or "")
        self.engine.refund_order(vid, order["order_id"])
        self._save(vid, order, status="pending" if status == "pending" else "succeeded", reason=reason, refund_ref=ref)
        self.send_email(order["order_id"], cancelled=(reason == "event_cancelled"))
        return {"ok": True, "message": ""}

    # ---------------------------------------------------------------- buyer email
    def send_email(self, order_id: str, *, cancelled: bool) -> None:
        """Tell the buyer (outbox refund-<order>.eml, delivered by the mail sender). Never twice; never raises."""
        app = self.app
        try:
            order = self.engine.get_order(order_id)
            name = f"refund-{order['id']}.eml"
            if order["buyer_email"].endswith("@pos.kronvenue.invalid") or mailer.already_handled(app.outbox, name):
                return
            lang = app._order_lang.get(order["id"]) or i18n.DEFAULT
            event = app.event_for_order(order["event_id"]) or {}
            title = event.get("title") or ""
            when = pages.fmt_when(event["starts_at"], lang) if event.get("starts_at") else ""
            tr = i18n.tr
            lines = [tr(lang, "refund.mail_cancel" if cancelled else "refund.mail_venue", title=title, when=when), ""]
            if int(order["total_bani"]) > 0:
                lines.append(tr(lang, "refund.mail_paid", total=pages.money(order["total_bani"], lang),
                                subtotal=pages.money(order["subtotal_bani"], lang),
                                fee=pages.money(order["buyer_fee_bani"], lang)))
            else:
                lines.append(tr(lang, "refund.mail_free"))
            lines += [tr(lang, "refund.mail_void"), "", tr(lang, "refund.mail_order", url=f"{app.base_url}/t/{order['id']}"),
                      "", tr(lang, "refund.mail_sign")]
            msg = EmailMessage()
            msg["From"] = "KronVenue <no-reply@kronvenue.invalid>"
            msg["To"] = order["buyer_email"]
            msg["Subject"] = tr(lang, "refund.mail_subject_cancel" if cancelled else "refund.mail_subject", title=title)
            msg["Date"] = formatdate(localtime=False)
            msg["Message-ID"] = f"<{uuid.uuid4()}@kronvenue.invalid>"
            msg["X-KronVenue-Outbox"] = "saved-not-sent"
            msg.set_content("\n".join(lines))
            app.outbox.mkdir(parents=True, exist_ok=True)
            path = app.outbox / name
            tmp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
            tmp.write_bytes(bytes(msg))
            os.replace(tmp, path)
        except (OSError, EngineError, ValueError, KeyError) as e:
            log.error("refund email not written: %s", type(e).__name__)

    # ---------------------------------------------------------------- API
    def _rows(self, vid: str, event_id: str) -> tuple[list[dict], dict]:
        orders = self.engine.online_orders(vid, event_id)   # 'not found' for another venue's event
        return orders, self._records(event_id)

    @staticmethod
    def _public(o: dict, rec) -> dict:
        refund = None
        if rec is not None:
            refund = {"status": rec["status"], "at": rec["updated_at"], "message": rec["message"] if rec["status"] == "failed" else ""}
        return {"ref": o["ref"], "buyer": o["name"] or "", "email_hint": email_hint(o["email"]), "qty": o["qty"],
                "subtotal_bani": o["subtotal_bani"], "buyer_fee_bani": o["buyer_fee_bani"], "total_bani": o["total_bani"],
                "status": o["status"], "paid_at": o["paid_at"], "refund": refund}

    def _limit(self, name: str, vid: str) -> None:
        self.app.rl[name].check(vid)
        self.app.rl[name].add(vid)

    def _no_store(self, resp):
        resp.set("Cache-Control", "no-store")
        resp.set("X-Robots-Tag", "noindex, nofollow")
        return resp

    def list(self, req, event_id):
        vid = self.app.venue_id(req)
        self._limit("refund_list", vid)
        orders, recs = self._rows(vid, event_id)            # checks that the event is this venue's
        status = self._event_status(event_id)
        return self._no_store(json_response({
            "event_id": event_id, "event_status": status,
            "orders": [self._public(o, recs.get(o["order_id"])) for o in orders],
            "to_refund": sum(1 for o in orders if o["status"] in ("paid", "refund_due") and
                             (status == "cancelled" or o["status"] == "refund_due"))}))

    def _event_status(self, event_id: str) -> str:
        row = self.conn().execute("SELECT status FROM events WHERE id = ?", (event_id,)).fetchone()
        return row["status"] if row else ""

    def refund(self, req, event_id, ref):
        vid = self.app.venue_id(req)
        self._limit("refund_act", vid)
        orders, _ = self._rows(vid, event_id)
        order = next((o for o in orders if o["ref"] == ref), None)
        if order is None:
            raise ApiError(404, "not_found", "refund.e_ref")
        if order["status"] not in ("paid", "refund_due", "refunded"):
            raise ApiError(409, "not_active", "refund.e_state", status=order["status"])
        res = self.refund_one(vid, event_id, order, "venue")
        if not res["ok"]:
            raise ApiError(502, "refund_failed", "refund.e_provider", detail=res["message"])
        orders, recs = self._rows(vid, event_id)
        row = next(o for o in orders if o["ref"] == ref)
        return self._no_store(json_response({"order": self._public(row, recs.get(row["order_id"]))}))

    def cancel(self, req, event_id):
        vid = self.app.venue_id(req)
        self._limit("refund_act", vid)
        body = req.json()
        if body.get("confirm") is not True:
            raise ApiError(400, "bad_input", "refund.e_confirm")
        self.engine.cancel_event(vid, event_id)
        orders, recs = self._rows(vid, event_id)
        todo = [o for o in orders if o["status"] in ("paid", "refund_due")]
        todo.sort(key=lambda o: recs.get(o["order_id"]) is not None)   # never tried first, earlier failures after
        start, done, failed = time.monotonic(), 0, []
        for n, o in enumerate(todo):
            if n >= BATCH or time.monotonic() - start > BUDGET:
                break
            res = self.refund_one(vid, event_id, o, "event_cancelled")
            if res["ok"]:
                done += 1
            else:
                failed.append({"ref": o["ref"], "message": res["message"]})
        remaining = len(todo) - done
        return self._no_store(json_response({"event_status": "cancelled", "refunded": done, "failed": failed,
                                             "remaining": remaining}))

    # ---------------------------------------------------------------- provider webhook
    def on_webhook(self, evt: dict) -> None:
        """A whole refund made outside KronVenue (the Stripe Dashboard): apply it like ours. Never raises."""
        r = evt.get("refund")
        if not r or not r.get("full"):
            return
        try:
            hit = self.engine.order_for_psp_ref(r.get("psp_ref"))
            if hit is None or hit["status"] not in ("paid", "refund_due"):
                return
            order = self.engine.get_order(hit["order_id"])
            self.engine.refund_order(hit["venue_id"], hit["order_id"])
            self._save(hit["venue_id"], {"order_id": order["id"], "event_id": order["event_id"],
                                         "total_bani": order["total_bani"]},
                       status="succeeded", reason="provider_dashboard", refund_ref=str(r.get("refund_ref") or ""))
            self.send_email(order["id"], cancelled=self._event_status(order["event_id"]) == "cancelled")
        except (EngineError, sqlite3.Error) as e:
            log.error("refund webhook not applied: %s", type(e).__name__)


def routes(app):
    r = Refunds(app)
    app.refunds = r
    app.webhook_hooks.append(r.on_webhook)
    i = r"([A-Za-z0-9-]{1,64})"
    return [
        ("GET", rf"/api/events/{i}/orders", r.list),
        ("POST", rf"/api/events/{i}/orders/([0-9a-f]{{20}})/refund", r.refund),
        ("POST", rf"/api/events/{i}/cancel", r.cancel),
    ]
