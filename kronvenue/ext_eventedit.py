"""Changing an event after it was created, from the Dashboard ("Modifică" under the event; editdash.js).

    PATCH /api/events/{id}   venue key, any of {title, starts_at, capacity, price_bani, require_phone}
          -> {"event": the owner's view, "changed": [fields], "notified": n}

The rules are Engine.update_event's: a draft takes anything; a published event that has not started takes a new title,
a new start (a postponement or a new hour), more or fewer places (never below what is sold and held), the phone setting,
and a new price only while nothing is sold or held. A seated event keeps the capacity of its hall; a cancelled one is
closed.

A NEW START of a published event is a change the buyers must hear about (buyer terms art. 7.2): every paid online order
with tickets gets an e-mail with the old and the new date, that the tickets stay valid, and that a buyer who cannot come
can ask for a full refund within 14 days (the venue refunds it from "Orders and refunds"). One e-mail per order and per
new date (outbox moved-<order>-<date digest>.eml), so repeating the same change sends nothing twice.
"""
from __future__ import annotations

import hashlib
import logging
import os
import uuid
from email.message import EmailMessage
from email.utils import formatdate

from . import i18n, legal, mailer, pages
from .api import ApiError, RateLimiter, json_response
from .engine import EngineError

log = logging.getLogger("kronvenue.eventedit")

CALLS = (60, 600)        # per venue

RO = {
    "evedit.e_nothing": "Nu ai trimis nimic de schimbat.",
    "evedit.e_field": "Câmpul nu se poate schimba: {field}.",
    "evedit.e_cancelled": "Un eveniment anulat nu se mai poate modifica.",
    "evedit.e_started": "Evenimentul a început deja: nu se mai poate modifica.",
    "evedit.e_seated": "Evenimentul are locuri numerotate: capacitatea urmează sala.",
    "evedit.e_venue_cap": "Capacitatea depășește capacitatea locației.",
    "evedit.e_below_sold": "Capacitatea nu poate scădea sub cele {n} bilete vândute sau rezervate.",
    "evedit.e_trial_cap": "Un eveniment din perioada gratuită are cel mult {n} bilete.",
    "evedit.e_price_sold": "Prețul se poate schimba doar cât timp nu s-a vândut și nu e rezervat niciun bilet.",
    "evedit.mail_subject": "Data s-a schimbat: {title}",
    "evedit.mail_moved": "Organizatorul a mutat evenimentul „{title}”.",
    "evedit.mail_new": "Data nouă: {when}",
    "evedit.mail_old": "Data veche: {when}",
    "evedit.mail_valid": "Biletele tale rămân valabile pentru noua dată: nu trebuie să faci nimic.",
    "evedit.mail_refund": "Dacă nu poți veni la noua dată, poți cere rambursarea integrală (biletele și taxa de procesare) "
                          "în 14 zile de la acest anunț{contact}.",
    "evedit.mail_contact": ", scriind la {email}",
    "evedit.mail_contact_none": ", de la organizator (datele lui sunt pe pagina evenimentului)",
    "evedit.mail_tickets": "Biletele tale: {url}",
    "evedit.mail_sign": "Mulțumim,\nKronVenue",
    # dashboard (editdash.js)
    "evedit.btn": "Modifică",
    "evedit.h": "Modifică evenimentul",
    "evedit.title": "Titlu", "evedit.when": "Data și ora (ora României)", "evedit.capacity": "Număr de bilete",
    "evedit.price": "Preț bilet (RON)", "evedit.phone": "Cere numărul de telefon la cumpărare",
    "evedit.price_locked": "Prețul nu se mai schimbă: s-au vândut deja bilete.",
    "evedit.capacity_seated": "Locuri numerotate: capacitatea urmează sala.",
    "evedit.moved_ask": "Ai schimbat data unui eveniment cu bilete vândute. Fiecare cumpărător online primește un e-mail cu "
                        "noua dată: biletele rămân valabile, iar cine nu poate veni poate cere rambursarea integrală.",
    "evedit.moved_yes": "Salvează și anunță cumpărătorii",
    "evedit.save": "Salvează", "evedit.cancel": "Renunț",
    "evedit.saved": "Modificările au fost salvate.",
    "evedit.saved_notified": "Modificările au fost salvate. Am anunțat {n} cumpărători.",
    "evedit.saved_notified_1": "Modificările au fost salvate. Am anunțat un cumpărător.",
    "evedit.saved_notified_de": "Modificările au fost salvate. Am anunțat {n} de cumpărători.",
    "evedit.none": "Nu ai schimbat nimic.",
    "evedit.e_price_format": "Scrie prețul în lei, de exemplu 45 sau 45,50.",
}
EN = {
    "evedit.e_nothing": "You sent nothing to change.",
    "evedit.e_field": "This field cannot be changed: {field}.",
    "evedit.e_cancelled": "A cancelled event can no longer be changed.",
    "evedit.e_started": "The event has already started: it can no longer be changed.",
    "evedit.e_seated": "The event has numbered seats: its capacity follows the hall.",
    "evedit.e_venue_cap": "The capacity is above the venue's capacity.",
    "evedit.e_below_sold": "The capacity cannot go below the {n} tickets sold or held.",
    "evedit.e_trial_cap": "A free-trial event has at most {n} tickets.",
    "evedit.e_price_sold": "The price can change only while no ticket is sold or held.",
    "evedit.mail_subject": "New date: {title}",
    "evedit.mail_moved": "The organiser has moved \"{title}\".",
    "evedit.mail_new": "New date: {when}",
    "evedit.mail_old": "Old date: {when}",
    "evedit.mail_valid": "Your tickets stay valid for the new date: there is nothing you need to do.",
    "evedit.mail_refund": "If you cannot come on the new date, you can ask for a full refund (tickets and processing fee) "
                          "within 14 days of this notice{contact}.",
    "evedit.mail_contact": ", by writing to {email}",
    "evedit.mail_contact_none": ", from the organiser (their details are on the event page)",
    "evedit.mail_tickets": "Your tickets: {url}",
    "evedit.mail_sign": "Thank you,\nKronVenue",
    "evedit.btn": "Edit",
    "evedit.h": "Edit the event",
    "evedit.title": "Title", "evedit.when": "Date and time (Romanian time)", "evedit.capacity": "Number of tickets",
    "evedit.price": "Ticket price (RON)", "evedit.phone": "Ask for a phone number at checkout",
    "evedit.price_locked": "The price can no longer change: tickets have been sold.",
    "evedit.capacity_seated": "Numbered seats: the capacity follows the hall.",
    "evedit.moved_ask": "You changed the date of an event with tickets sold. Every online buyer gets an e-mail with the new "
                        "date: the tickets stay valid, and anyone who cannot come can ask for a full refund.",
    "evedit.moved_yes": "Save and tell the buyers",
    "evedit.save": "Save", "evedit.cancel": "Cancel",
    "evedit.saved": "The changes were saved.",
    "evedit.saved_notified": "The changes were saved. {n} buyers were told.",
    "evedit.saved_notified_1": "The changes were saved. One buyer was told.",
    "evedit.saved_notified_de": "The changes were saved. {n} buyers were told.",
    "evedit.none": "You did not change anything.",
    "evedit.e_price_format": "Write the price in lei, for example 45 or 45.50.",
}
i18n.register("evedit.", RO, EN)

# Engine messages -> (status, code, text key, parameter extractor)
_ERRORS = [                    # the first match wins: specific texts before the generic "<field> cannot be changed"
    ("nothing to change", 400, "bad_input", "evedit.e_nothing"),
    ("a cancelled event cannot be changed", 409, "not_active", "evedit.e_cancelled"),
    ("event already started", 410, "expired", "evedit.e_started"),
    ("the capacity of a seated event follows its hall", 400, "bad_input", "evedit.e_seated"),
    ("event capacity exceeds venue capacity", 400, "bad_input", "evedit.e_venue_cap"),
    ("capacity cannot go below", 400, "bad_input", "evedit.e_below_sold"),
    ("a free-trial event has at most", 400, "bad_input", "evedit.e_trial_cap"),
    ("the price can change only", 409, "not_active", "evedit.e_price_sold"),
    ("cannot be changed", 400, "bad_input", "evedit.e_field"),
]


def _number(message: str) -> str:
    return next((w for w in message.split() if w.isdigit()), "")


class EventEdit:
    def __init__(self, app):
        self.app = app
        app.rl.setdefault("event_edit", RateLimiter(*CALLS))

    def patch(self, req, event_id):
        app = self.app
        vid = app.venue_id(req)
        app.rl["event_edit"].check(vid)
        app.rl["event_edit"].add(vid)
        body = req.json()
        try:
            ev, before = app.engine.update_event(vid, event_id, body)
        except EngineError as e:
            for text, status, code, key in _ERRORS:
                if text in e.message:
                    field = e.message.split(" cannot be changed")[0] if key == "evedit.e_field" else ""
                    raise ApiError(status, code, key, n=_number(e.message), field=field[:40]) from None
            raise
        app._remember_event(ev)                   # ticket pages and e-mails read the new title and date
        notified = 0
        if "starts_at" in before and ev["status"] == "published":
            notified = self.tell_buyers(ev, before["starts_at"])
        return json_response({"event": app.event_view(ev, owner=True), "changed": sorted(before), "notified": notified})

    # ---------------------------------------------------------------- buyers
    def tell_buyers(self, ev: dict, old_start: str) -> int:
        """One e-mail per paid online order with tickets; returns how many were written. Never raises."""
        app, n = self.app, 0
        digest = hashlib.sha256(ev["starts_at"].encode()).hexdigest()[:10]
        company_email = legal.company().get("email") or ""
        for b in app.engine.ticket_buyers(ev["id"]):
            name = f"moved-{b['order_id']}-{digest}.eml"
            try:
                if mailer.already_handled(app.outbox, name):
                    continue
                lang = app._order_lang.get(b["order_id"]) or i18n.DEFAULT
                tr = i18n.tr
                contact = (tr(lang, "evedit.mail_contact", email=company_email) if company_email
                           else tr(lang, "evedit.mail_contact_none"))
                lines = [tr(lang, "evedit.mail_moved", title=ev["title"]), "",
                         tr(lang, "evedit.mail_new", when=pages.fmt_when(ev["starts_at"], lang)),
                         tr(lang, "evedit.mail_old", when=pages.fmt_when(old_start, lang)), "",
                         tr(lang, "evedit.mail_valid"), tr(lang, "evedit.mail_refund", contact=contact), "",
                         tr(lang, "evedit.mail_tickets", url=f"{app.base_url}/t/{b['order_id']}"), "",
                         tr(lang, "evedit.mail_sign")]
                msg = EmailMessage()
                msg["From"] = "KronVenue <no-reply@kronvenue.invalid>"
                msg["To"] = b["email"]
                msg["Subject"] = tr(lang, "evedit.mail_subject", title=ev["title"])
                msg["Date"] = formatdate(localtime=False)
                msg["Message-ID"] = f"<{uuid.uuid4()}@kronvenue.invalid>"
                msg["X-KronVenue-Outbox"] = "saved-not-sent"
                msg.set_content("\n".join(lines))
                app.outbox.mkdir(parents=True, exist_ok=True)
                path = app.outbox / name
                tmp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
                tmp.write_bytes(bytes(msg))
                os.replace(tmp, path)
                n += 1
            except (OSError, ValueError) as e:
                log.error("date-change e-mail not written: %s", type(e).__name__)
        return n


def routes(app):
    e = EventEdit(app)
    return [("PATCH", r"/api/events/([A-Za-z0-9-]{1,64})", e.patch)]
