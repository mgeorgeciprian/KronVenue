"""Second payments on orders that were already paid ("payment issues", engine.payment_exceptions): the venue closes them
from its Dashboard.

    POST /api/venues/me/payment-issues/{id}/refund    venue key: give the SECOND payment back whole at the provider
                                                      (Stripe: that payment intent, with its application fee), then close
    POST /api/venues/me/payment-issues/{id}/resolve   venue key, {"note"?}: close it without a refund here (the money
                                                      was settled another way)

The order and its tickets never change: the first payment stands. A refund through the app e-mails the buyer
(outbox dup-refund-<issue>.eml). What was done is kept in payment_issue_actions (refund reference or note, time). Both
calls are safe to repeat: the provider's refund is idempotent per issue and a closed issue stays closed.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formatdate

from . import db, i18n, mailer, pages
from .api import ApiError, RateLimiter, json_response
from .engine import EngineError
from .payments import PaymentError

log = logging.getLogger("kronvenue.payissues")

CALLS = (60, 600)        # per venue
NOTE_MAX = 200

SCHEMA = """
CREATE TABLE IF NOT EXISTS payment_issue_actions (
  issue_id    TEXT PRIMARY KEY REFERENCES payment_exceptions(id),
  venue_id    TEXT NOT NULL,
  resolution  TEXT NOT NULL CHECK (resolution IN ('refunded', 'settled')),
  refund_ref  TEXT NOT NULL DEFAULT '',
  note        TEXT NOT NULL DEFAULT '',
  resolved_at TEXT NOT NULL
);
"""

RO = {
    "payiss.e_nf": "Problema de plată nu există.",
    "payiss.e_refund": "Rambursarea nu a mers: {detail}. Încearcă din nou sau rezolv-o din contul Stripe și marcheaz-o rezolvată.",
    "payiss.e_note": "Nota are cel mult {n} de caractere.",
    "payiss.refund": "Rambursează a doua plată",
    "payiss.resolve": "Marchează rezolvat",
    "payiss.ask_refund": "Returnezi integral a doua plată ({amount})? Prima plată și biletele rămân valabile.",
    "payiss.yes_refund": "Da, returnează {amount}",
    "payiss.ask_resolve": "Marchezi problema ca rezolvată fără rambursare din aplicație (de exemplu, ai returnat banii din "
                          "contul Stripe)? Avertizarea dispare din Panou.",
    "payiss.yes_resolve": "Da, e rezolvată",
    "payiss.no": "Renunț",
    "payiss.done_refund": "A doua plată a fost returnată.",
    "payiss.done_resolve": "Problema a fost marcată rezolvată.",
    "payiss.mail_subject": "Ți-am returnat plata dublă: {title}",
    "payiss.mail_body": "Comanda ta pentru „{title}” a fost plătită de două ori. Ți-am returnat a doua plată, {amount}, pe "
                        "cardul folosit; banii ajung în câteva zile lucrătoare, după termenele băncii tale.",
    "payiss.mail_valid": "Biletele tale rămân valabile: nu trebuie să faci nimic.",
    "payiss.mail_tickets": "Biletele tale: {url}",
    "payiss.mail_sign": "Mulțumim,\nKronVenue",
}
EN = {
    "payiss.e_nf": "There is no such payment issue.",
    "payiss.e_refund": "The refund did not go through: {detail}. Try again, or settle it in your Stripe account and mark it resolved.",
    "payiss.e_note": "The note is at most {n} characters.",
    "payiss.refund": "Refund the second payment",
    "payiss.resolve": "Mark as resolved",
    "payiss.ask_refund": "Give the second payment ({amount}) back in full? The first payment and the tickets stay valid.",
    "payiss.yes_refund": "Yes, give back {amount}",
    "payiss.ask_resolve": "Mark the issue as resolved without a refund from the app (for example, you gave the money back in "
                          "your Stripe account)? The warning leaves the Dashboard.",
    "payiss.yes_resolve": "Yes, it is resolved",
    "payiss.no": "Cancel",
    "payiss.done_refund": "The second payment was given back.",
    "payiss.done_resolve": "The issue was marked as resolved.",
    "payiss.mail_subject": "We gave back your double payment: {title}",
    "payiss.mail_body": "Your order for \"{title}\" was paid twice. We gave the second payment, {amount}, back to the card "
                        "you used; the money arrives within a few working days, depending on your bank.",
    "payiss.mail_valid": "Your tickets stay valid: there is nothing you need to do.",
    "payiss.mail_tickets": "Your tickets: {url}",
    "payiss.mail_sign": "Thank you,\nKronVenue",
}
i18n.register("payiss.", RO, EN)


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class PayIssues:
    def __init__(self, app):
        self.app = app
        self.engine = app.engine
        self._local = threading.local()
        self.conn().executescript(SCHEMA)
        app.rl.setdefault("pay_issues", RateLimiter(*CALLS))

    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = db.connect(self.engine.db_path)
            self._local.conn = c
        return c

    def _issue(self, req, issue_id) -> tuple[str, dict]:
        vid = self.app.venue_id(req)
        self.app.rl["pay_issues"].check(vid)
        self.app.rl["pay_issues"].add(vid)
        try:
            return vid, self.engine.payment_issue(vid, issue_id)
        except EngineError:                                 # another venue's issue is exactly like an unknown one
            raise ApiError(404, "not_found", "payiss.e_nf") from None

    def _record(self, vid, issue, resolution, refund_ref="", note=""):
        self.conn().execute(
            "INSERT INTO payment_issue_actions (issue_id, venue_id, resolution, refund_ref, note, resolved_at) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (issue_id) DO NOTHING",
            (issue["id"], vid, resolution, refund_ref[:200], note[:NOTE_MAX], _iso(self.engine.clock())))

    @staticmethod
    def _view(issue: dict) -> dict:
        return {k: issue[k] for k in ("id", "status", "event_id", "event_title", "psp_ref", "amount_bani", "created_at")}

    def refund(self, req, issue_id):
        vid, issue = self._issue(req, issue_id)
        if issue["status"] == "open":
            provider = self.app.provider
            try:
                if provider is None:
                    raise PaymentError("not_supported", "no payment provider")
                res = provider.refund_payment({"order_id": issue["order_id"], "id": issue["order_id"]}, issue["psp_ref"],
                                              f"dup-{issue['id']}")
            except PaymentError as e:
                raise ApiError(502, "refund_failed", "payiss.e_refund", detail=e.message) from None
            self._record(vid, issue, "refunded", refund_ref=str(res.get("refund_ref") or ""))
            issue = self.engine.resolve_payment_issue(vid, issue["id"])
            self.send_email(issue)
        return json_response({"issue": self._view(issue)})

    def resolve(self, req, issue_id):
        vid, issue = self._issue(req, issue_id)
        b = req.json() if req.body() else {}
        note = b.get("note", "") if isinstance(b, dict) else ""
        if not isinstance(note, str) or len(note) > NOTE_MAX:
            raise ApiError(400, "bad_input", "payiss.e_note", n=NOTE_MAX)
        if issue["status"] == "open":
            self._record(vid, issue, "settled", note=note.strip())
            issue = self.engine.resolve_payment_issue(vid, issue["id"])
        return json_response({"issue": self._view(issue)})

    def send_email(self, issue: dict) -> None:
        """Tell the buyer the second payment went back (outbox dup-refund-<issue>.eml). Never twice; never raises."""
        app = self.app
        name = f"dup-refund-{issue['id']}.eml"
        try:
            if mailer.already_handled(app.outbox, name) or issue["buyer_email"].endswith("@pos.kronvenue.invalid"):
                return
            lang = app._order_lang.get(issue["order_id"]) or i18n.DEFAULT
            tr = i18n.tr
            amount = pages.money(issue["amount_bani"], lang) if issue["amount_bani"] is not None else ""
            lines = [tr(lang, "payiss.mail_body", title=issue["event_title"], amount=amount), tr(lang, "payiss.mail_valid"),
                     "", tr(lang, "payiss.mail_tickets", url=f"{app.base_url}/t/{issue['order_id']}"), "",
                     tr(lang, "payiss.mail_sign")]
            msg = EmailMessage()
            msg["From"] = "KronVenue <no-reply@kronvenue.invalid>"
            msg["To"] = issue["buyer_email"]
            msg["Subject"] = tr(lang, "payiss.mail_subject", title=issue["event_title"])
            msg["Date"] = formatdate(localtime=False)
            msg["Message-ID"] = f"<{uuid.uuid4()}@kronvenue.invalid>"
            msg["X-KronVenue-Outbox"] = "saved-not-sent"
            msg.set_content("\n".join(lines))
            app.outbox.mkdir(parents=True, exist_ok=True)
            path = app.outbox / name
            tmp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
            tmp.write_bytes(bytes(msg))
            os.replace(tmp, path)
        except (OSError, ValueError, KeyError) as e:
            log.error("double-payment e-mail not written: %s", type(e).__name__)


def routes(app):
    p = PayIssues(app)
    hid = r"([0-9a-f-]{36})"
    return [
        ("POST", rf"/api/venues/me/payment-issues/{hid}/refund", p.refund),
        ("POST", rf"/api/venues/me/payment-issues/{hid}/resolve", p.resolve),
    ]
