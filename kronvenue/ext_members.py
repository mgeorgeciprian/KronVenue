"""Members (extension): the venue's loyalty programme and member list, and the buyer's member check at checkout by a one-time
code sent by e-mail (no password). The rules are in kronvenue/members.py; the member price is applied by
kronvenue/price_rules.py inside the engine's checkout transaction.

Venue (header X-Venue-Key; PERSONAL DATA: another venue's member is always 'not found')
  GET/PUT  /api/members/program        tiers (names, order, member price per category, thresholds), cap per order,
                                       points per RON, automatic upgrade, points_value_bani (what 100 points pay)
  GET/POST /api/members                ?q= (card, e-mail or name) &tier= &active= &limit= &offset=
  GET/PATCH /api/members/{id}          email, name, tier, active (false = deactivated: no member price, no code)
  POST     /api/members/import         {csv, dry_run}: every row is checked first; with any error nothing is written
  GET      /api/members/export.csv     every cell that could run as a spreadsheet formula is neutralised
  Page: /members
Buyer (on an event page of the venue)
  POST /api/public/events/{id}/member/start   {card_number, email} -> {challenge_id}; the 6-digit code goes to the outbox
  POST /api/public/events/{id}/member/verify  {challenge_id, code} -> {member_token, tier, max_tickets, left, points,
                                                points_value_bani}
The door till (a POS device login, see kronvenue/ext_pos.py): the same code check, for the device's venue
  POST /api/pos/member/start   {card_number, email} -> {challenge_id}
  POST /api/pos/member/verify  {challenge_id, code} -> {member_token, tier, tier_name, points, points_value_bani}
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formatdate

from . import i18n, members, pages
from .api import ID_RE, ApiError, RateLimiter, Response, json_response
from .ext_prices import RuleApiError
from .members import MemberError

log = logging.getLogger("kronvenue")

IMPORT_LIMIT = 1024 * 1024


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class Members:
    def __init__(self, app):
        self.app = app
        self.engine = app.engine
        from . import price_rules
        price_rules.attach(app.engine)               # also creates the members' tables
        self._local = threading.local()
        self._key = members.otp_key(app.engine._master)
        clock = app.engine.clock
        self.rl_start_ip = RateLimiter(10, 600, clock=clock)
        self.rl_start_card = RateLimiter(5, 600, clock=clock)
        self.rl_verify_ip = RateLimiter(30, 600, clock=clock)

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

    @staticmethod
    def _private(resp: Response) -> Response:
        resp.set("Cache-Control", "no-store")
        return resp

    # ------------------------------------------------------------------ venue: programme
    def api_program(self, req):
        vid = self.app.venue_id(req)
        return self._private(json_response(members.program(self.conn(), vid)))

    def api_program_put(self, req):
        vid = self.app.venue_id(req)
        body = req.json()
        try:
            prog = members.clean_program({**{k: v for k, v in members.program(self.conn(), vid).items()
                                             if k in members.PROGRAM_KEYS}, **body})
        except MemberError as e:
            raise RuleApiError(e) from None
        with self.tx() as c:
            members.save_program(c, vid, prog, self.now_s())
        return self._private(json_response(prog))

    # ------------------------------------------------------------------ venue: members
    def _member(self, c, vid: str, member_id):
        if not isinstance(member_id, str) or not ID_RE.match(member_id):
            raise ApiError(404, "not_found", "price.mem_err_nf")
        row = members.member_row(c, vid, member_id)
        if row is None:
            raise ApiError(404, "not_found", "price.mem_err_nf")
        return row

    def api_list(self, req):
        vid = self.app.venue_id(req)
        c = self.conn()
        prog = members.program(c, vid)
        where, params = ["venue_id = ?"], [vid]
        q = (req.query.get("q") or "").strip()[:80]
        if q:
            like = "%" + q.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            where.append("(lower(card_number) LIKE ? ESCAPE '\\' OR email LIKE ? ESCAPE '\\' OR lower(name) LIKE ? ESCAPE '\\')")
            params += [like, like, like]
        if req.query.get("tier"):
            where.append("tier = ?")
            params.append(req.query["tier"][:24])
        if req.query.get("active") in ("0", "1"):
            where.append("active = ?")
            params.append(int(req.query["active"]))
        try:
            limit = min(200, max(1, int(req.query.get("limit", "50"))))
            offset = min(1_000_000, max(0, int(req.query.get("offset", "0"))))
        except ValueError:
            raise ApiError(400, "bad_input", "api.bad_input") from None
        sql = " AND ".join(where)
        count = c.execute(f"SELECT COUNT(*) FROM members WHERE {sql}", params).fetchone()[0]
        rows = c.execute(f"SELECT * FROM members WHERE {sql} ORDER BY created_at DESC, id LIMIT ? OFFSET ?",
                         (*params, limit, offset)).fetchall()
        return self._private(json_response({"members": [members.member_view(r, prog) for r in rows], "count": count,
                                            "limit": limit, "offset": offset}))

    def api_create(self, req):
        vid = self.app.venue_id(req)
        b = req.json()
        with self.tx() as c:
            prog = members.program(c, vid)
            try:
                mid = members.add_member(c, vid, prog, b.get("card_number"), b.get("email"), b.get("name"), b.get("tier"),
                                         self.now_s())
            except MemberError as e:
                raise RuleApiError(e) from None
            return self._private(json_response(members.member_view(members.member_row(c, vid, mid), prog), 201))

    def api_get(self, req, member_id):
        vid = self.app.venue_id(req)
        c = self.conn()
        row = self._member(c, vid, member_id)
        out = members.member_view(row, members.program(c, vid))
        out["history"] = [{"order_id": r["order_id"], "kind": r["kind"], "points": r["points"], "at": r["at"]}
                          for r in c.execute("SELECT * FROM member_points WHERE member_id = ? ORDER BY id DESC LIMIT 50",
                                             (row["id"],))]
        return self._private(json_response(out))

    def api_patch(self, req, member_id):
        vid = self.app.venue_id(req)
        b = req.json()
        if set(b) - {"email", "name", "tier", "active", "card_number"}:
            raise ApiError(400, "bad_input", "price.v_unknown", field_name=sorted(set(b) - {"email", "name", "tier", "active",
                                                                                         "card_number"})[0][:40])
        now = self.now_s()
        with self.tx() as c:
            row = self._member(c, vid, member_id)
            prog = members.program(c, vid)
            try:
                card = members.clean_card_number(b["card_number"]) if "card_number" in b else row["card_number"]
                email = members.clean_email(b["email"]) if "email" in b else row["email"]
                name = members.clean_name(b["name"]) if "name" in b else row["name"]
                tier = members.clean_tier(prog, b["tier"]) if "tier" in b else row["tier"]
            except MemberError as e:
                raise RuleApiError(e) from None
            active = row["active"]
            if "active" in b:
                if not isinstance(b["active"], bool):
                    raise ApiError(400, "bad_input", "price.v_bool")
                active = 1 if b["active"] else 0
            try:
                c.execute("UPDATE members SET card_number = ?, email = ?, name = ?, tier = ?, active = ?, updated_at = ? "
                          "WHERE id = ? AND venue_id = ?", (card, email, name, tier, active, now, row["id"], vid))
            except sqlite3.IntegrityError:
                raise ApiError(409, "conflict", "price.mem_err_card_taken") from None
            if not active:       # a deactivated member's open checks end now
                c.execute("UPDATE member_challenges SET token_expires_at = ? WHERE member_id = ? AND token_expires_at > ?",
                          (now, row["id"], now))
            return self._private(json_response(members.member_view(members.member_row(c, vid, row["id"]), prog)))

    def api_import(self, req):
        """{csv, dry_run}. Every row is checked; with any error nothing is written and the answer lists every error with its
        line. An existing card number is updated (e-mail, name, tier), a new one added."""
        vid = self.app.venue_id(req)
        try:
            body = json.loads(req.body(limit=IMPORT_LIMIT + 4096).decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise ApiError(400, "bad_json", "api.bad_json") from None
        if not req.headers.get("content-type", "").lower().startswith("application/json") or not isinstance(body, dict):
            raise ApiError(415, "unsupported_media_type", "api.unsupported")
        text, dry = body.get("csv"), body.get("dry_run", False)
        if not isinstance(text, str) or len(text) > IMPORT_LIMIT or not isinstance(dry, bool):
            raise ApiError(400, "bad_input", "price.mem_csv_empty")
        lang = req.lang
        with self.tx() as c:
            prog = members.program(c, vid)
            rows, errors = members.parse_csv(text, prog)
            out_errors = [{"line": e["line"], "field": e["field"],
                           "message": i18n.tr(lang, e["key"], **(e.get("params") or {}))} for e in errors]
            added = updated = 0
            existing = {r["card_number"]: r["id"] for r in c.execute("SELECT id, card_number FROM members WHERE venue_id = ?",
                                                                     (vid,))}
            for r in rows:
                if r["card_number"] in existing:
                    updated += 1
                else:
                    added += 1
            if errors:
                return self._private(json_response({"ok": False, "dry_run": dry, "added": 0, "updated": 0,
                                                    "would_add": added, "would_update": updated, "errors": out_errors}, 400))
            if not dry:
                now = self.now_s()
                for r in rows:
                    if r["card_number"] in existing:
                        c.execute("UPDATE members SET email = ?, name = ?, tier = ?, updated_at = ? WHERE id = ?",
                                  (r["email"], r["name"], r["tier"], now, existing[r["card_number"]]))
                    else:
                        c.execute("INSERT INTO members (id, venue_id, card_number, email, name, tier, created_at, updated_at) "
                                  "VALUES (?,?,?,?,?,?,?,?)", (str(uuid.uuid4()), vid, r["card_number"], r["email"],
                                                               r["name"], r["tier"], now, now))
            log.info("members import: venue=%s rows=%d dry_run=%s", vid, len(rows), dry)
            return self._private(json_response({"ok": True, "dry_run": dry, "added": 0 if dry else added,
                                                "updated": 0 if dry else updated, "would_add": added,
                                                "would_update": updated, "errors": []}))

    def api_export(self, req):
        vid = self.app.venue_id(req)
        c = self.conn()
        rows = c.execute("SELECT * FROM members WHERE venue_id = ? ORDER BY card_number", (vid,)).fetchall()
        log.info("members export: venue=%s rows=%d", vid, len(rows))
        body = members.export_csv(rows, members.program(c, vid))
        resp = Response(200, ("﻿" + body).encode("utf-8"), "text/csv; charset=utf-8",
                        [("Content-Disposition", f'attachment; filename="members-{self.now().strftime("%Y%m%d")}.csv"')])
        return self._private(resp)

    # ------------------------------------------------------------------ buyer: one-time code
    def _event(self, req, event_id):
        return self.app._public_event(req, event_id, req.headers.get("x-invite-token") or req.query.get("invite"))

    def api_start(self, req, event_id):
        self.rl_start_ip.check(req.ip)
        self.rl_start_ip.add(req.ip)
        ev = self._event(req, event_id)
        return self._start(req, ev["venue_id"])

    def _pos_venue(self, req) -> str:
        """The venue of the till device that is signed in (401 otherwise)."""
        pos = getattr(self.app, "_pos_ext", None)
        if pos is None:
            raise ApiError(404, "not_found")
        return pos.staff(req)["venue_id"]

    def api_pos_start(self, req):
        vid = self._pos_venue(req)
        self.rl_start_ip.check(req.ip)
        self.rl_start_ip.add(req.ip)
        return self._start(req, vid)

    def _start(self, req, venue_id: str):
        ev = {"venue_id": venue_id}
        b = req.json()
        try:
            card = members.clean_card_number(b.get("card_number"))
            email = members.clean_email(b.get("email"))
        except MemberError as e:
            raise RuleApiError(e) from None
        key = f"{ev['venue_id']}:{card}"
        self.rl_start_card.check(key)
        self.rl_start_card.add(key)
        c = self.conn()
        if not members.program(c, ev["venue_id"])["enabled"]:
            raise ApiError(409, "not_active", "price.mem_err_disabled")
        with self.tx() as c:
            cid, code, m = members.start_challenge(c, self._key, ev["venue_id"], card, email, self.now())
        if code is not None:
            self._write_code(ev, m, cid, code, req.lang)
        # The same answer whether or not the pair matched: the form cannot tell who is a member.
        return self._private(json_response({"challenge_id": cid, "expires_in": members.OTP_SECONDS,
                                            "sent_to": members.mask_email(email)}))

    def _write_code(self, ev, m, cid: str, code: str, lang: str) -> None:
        """The code e-mail, written to the outbox like every other e-mail (the mail sender delivers it when SMTP is
        configured)."""
        try:
            venue = self.engine.get_venue(ev["venue_id"]).get("name") or "KronVenue"
            msg = EmailMessage()
            msg["From"] = "KronVenue <no-reply@kronvenue.invalid>"
            msg["To"] = m["email"]
            msg["Subject"] = i18n.tr(lang, "price.mem_email_subject", code=code)
            msg["Date"] = formatdate(localtime=False)
            msg["Message-ID"] = f"<{uuid.uuid4()}@kronvenue.invalid>"
            msg["X-KronVenue-Outbox"] = "saved-not-sent"
            msg.set_content(i18n.tr(lang, "price.mem_email_body", code=code, venue=re.sub(r"[\r\n]+", " ", venue)) + "\n")
            outbox = self.app.outbox
            outbox.mkdir(parents=True, exist_ok=True)
            path = outbox / f"member-code-{cid}.eml"
            tmp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
            tmp.write_bytes(bytes(msg))
            os.replace(tmp, path)
        except (OSError, ValueError) as e:
            log.error("member code outbox write failed: %s", type(e).__name__)

    def api_verify(self, req, event_id):
        self.rl_verify_ip.check(req.ip)
        self.rl_verify_ip.add(req.ip)
        ev = self._event(req, event_id)
        res, prog, m, tier = self._verify(req, ev["venue_id"])
        c = self.conn()
        used = self.engine.prices.member_used(c, ev["id"], m["id"], self.now_s()) if self.engine.prices else 0
        return self._private(json_response({
            "member_token": res["token"], "expires_in": members.TOKEN_SECONDS, "tier": m["tier"],
            "tier_name": tier.get(f"name_{req.lang}") or tier["name_ro"], "max_tickets": prog["max_member_tickets"],
            "left": max(0, prog["max_member_tickets"] - used),
            "points": max(0, int(m["points"])), "points_value_bani": members.points_value(prog)}))

    def api_pos_verify(self, req):
        vid = self._pos_venue(req)
        self.rl_verify_ip.check(req.ip)
        self.rl_verify_ip.add(req.ip)
        res, prog, m, tier = self._verify(req, vid)
        return self._private(json_response({
            "member_token": res["token"], "expires_in": members.TOKEN_SECONDS, "tier": m["tier"],
            "tier_name": tier.get(f"name_{req.lang}") or tier["name_ro"], "max_tickets": prog["max_member_tickets"],
            "points": max(0, int(m["points"])), "points_value_bani": members.points_value(prog)}))

    def _verify(self, req, venue_id: str):
        """Check the code; (result, programme, member, tier) when right, else the 400 the form shows."""
        ev = {"venue_id": venue_id}
        b = req.json()
        cid, code = b.get("challenge_id"), b.get("code")
        if not isinstance(cid, str) or not ID_RE.match(cid):
            raise ApiError(400, "code_wrong", "price.mem_err_expired")
        if not isinstance(code, str) or not members.CODE_RE.match(code.strip()):
            raise ApiError(400, "bad_input", "price.mem_v_code")
        with self.tx() as c:           # a wrong try is counted and committed before the answer
            res = members.verify_challenge(c, self._key, ev["venue_id"], cid, code.strip(), self.now())
        if not res["ok"]:
            key = {"wrong": "price.mem_err_code", "expired": "price.mem_err_expired",
                   "attempts": "price.mem_err_attempts"}[res["reason"]]
            err = ApiError(400, f"code_{res['reason']}", key, left=res["left"])
            err.extra = {"left": res["left"]}
            raise err
        prog = members.program(self.conn(), ev["venue_id"])
        m = res["member"]
        tier = members.tier_of(prog, m["tier"]) or {"name_ro": m["tier"], "name_en": m["tier"]}
        return res, prog, m, tier

    # ------------------------------------------------------------------ page
    def page_members(self, req):
        lang, L = req.lang, pages.L
        body = f"""
<h1>{L(lang, 'price.mem_page_h')}</h1>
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
  <p class="right"><a class="btn small" href="/prices">{L(lang, 'price.nav_prices')}</a> <a class="btn small" href="/dashboard">{L(lang, 'door.back')}</a> <button class="btn small" type="button" id="logout">{L(lang, 'dash.logout')}</button></p>
  <p class="muted">{L(lang, 'price.mem_page_p')}</p>
  <div class="tabs" role="tablist" aria-label="{L(lang, 'price.mem_page_h')}">
    <button type="button" class="tab" role="tab" id="tab-list" aria-controls="panel-list" aria-selected="true">{L(lang, 'price.mem_tab_list')}</button>
    <button type="button" class="tab" role="tab" id="tab-tiers" aria-controls="panel-tiers" aria-selected="false" tabindex="-1">{L(lang, 'price.mem_tab_tiers')}</button>
    <button type="button" class="tab" role="tab" id="tab-import" aria-controls="panel-import" aria-selected="false" tabindex="-1">{L(lang, 'price.mem_tab_import')}</button>
  </div>
  <section id="panel-list" role="tabpanel" aria-labelledby="tab-list" class="panel"></section>
  <section id="panel-tiers" role="tabpanel" aria-labelledby="tab-tiers" class="panel" hidden></section>
  <section id="panel-import" role="tabpanel" aria-labelledby="tab-import" class="panel" hidden></section>
</div>
<p class="error" id="board-err" role="alert"></p>
"""
        markup = pages.layout(lang, i18n.tr(lang, "price.mem_page_h"), body, scripts=("members.js",), noindex=True,
                              page="members", styles=("bundles.css", "prices.css"))
        return self.app.page(req, markup, private=True)


_RO = {
    "price.mem_page_h": "Membri",
    "price.mem_page_p": "Programul de fidelitate al locației: niveluri cu preț de membru pe categorie, puncte la comenzile plătite și "
                        "lista membrilor. Datele membrilor sunt date personale: le vezi doar tu.",
    "price.mem_tab_list": "Membri", "price.mem_tab_tiers": "Niveluri și reguli", "price.mem_tab_import": "Import și export",
    # members.js
    "price.mui_all_tiers": "Toate nivelurile", "price.mui_add": "Adaugă membrul", "price.mui_add_h": "Membru nou",
    "price.mui_email": "Email", "price.mui_name": "Nume", "price.mui_tier": "Nivel", "price.mui_added": "Membrul a fost adăugat.",
    "price.mui_any": "Toți", "price.mui_active": "Activi", "price.mui_inactive": "Dezactivat", "price.mui_search": "Caută",
    "price.mui_q": "Card, email sau nume", "price.mui_status": "Stare", "price.mui_list_h": "Lista membrilor",
    "price.mui_count": "{n} membri", "price.mui_prev": "Înapoi", "price.mui_next": "Mai departe",
    "price.mui_deactivate": "Dezactivează", "price.mui_reactivate": "Reactivează", "price.mui_points": "{n} puncte",
    "price.mui_saved": "Salvat.", "price.mui_rule_none": "Fără preț de membru",
    "price.mui_tier_ro": "Nume nivel (RO)", "price.mui_tier_en": "Nume nivel (EN)",
    "price.mui_default_rule": "Preț de membru (toate categoriile)", "price.mui_min_points": "Prag: puncte în 12 luni",
    "price.mui_min_spend": "Prag: cheltuieli în 12 luni (lei)", "price.mui_category": "Categorie",
    "price.mui_cat_rule": "Preț de membru pentru categorie", "price.mui_add_cat_rule": "Preț special pentru o categorie",
    "price.mui_no_cats": "Creează întâi o cartelă de prețuri cu categorii.",
    "price.mui_cat_hint": "O categorie fără rând aici primește prețul de membru general al nivelului. Membrul plătește mereu prețul mai mic.",
    "price.mui_up": "Sus", "price.mui_down": "Jos", "price.mui_up_aria": "Mută nivelul mai sus", "price.mui_down_aria": "Mută nivelul mai jos",
    "price.mui_up_none": "Fără trecere automată", "price.mui_up_points": "După puncte (12 luni)", "price.mui_up_spend": "După cheltuieli (12 luni)",
    "price.mui_add_tier": "Adaugă nivel", "price.mui_prog_h": "Programul", "price.mui_enabled": "Programul de membri este activ",
    "price.mui_prog_ro": "Numele programului (RO)", "price.mui_prog_en": "Numele programului (EN)",
    "price.mui_cap": "Bilete cu preț de membru per membru și eveniment", "price.mui_ppr": "Puncte pe leu plătit",
    "price.mui_pval": "Cât valorează 100 de puncte (lei)",
    "price.mui_pval_hint": "Membrii plătesc biletele cu puncte, online și la casă, la această valoare. Lasă 0 ca punctele să nu se poată folosi la plată. Punctele cheltuite nu scad nivelul membrului.",
    "price.mui_upgrade": "Trecere automată la nivel superior",
    "price.mui_prog_hint": "Limita oprește un membru să cumpere bilete reduse pentru un grup. Punctele se dau la comenzile plătite și se retrag la rambursare.",
    "price.mui_tiers_h": "Niveluri (în ordine, de la cel mai mic)",
    "price.mui_tiers_hint": "Un membru urcă automat la cel mai înalt nivel al cărui prag îl atinge; nu coboară niciodată singur.",
    "price.mui_import_h": "Import din CSV",
    "price.mui_import_hint": "Primul rând: card_number,email,name,tier (separate prin virgulă sau punct și virgulă). Un card existent se actualizează. "
                             "Verifică întâi: dacă un rând are o greșeală, nu se importă nimic.",
    "price.mui_too_big": "Fișierul are peste 1 MB.", "price.mui_dry_ok": "Totul e în regulă: {add} membri noi, {upd} actualizați. Apasă Importă.",
    "price.mui_done": "Import făcut: {add} membri noi, {upd} actualizați.", "price.mui_errors": "{n} rânduri au greșeli. Nu s-a importat nimic.",
    "price.mui_row_error": "Rândul {line}: {message}", "price.mui_check": "Verifică", "price.mui_import": "Importă",
    "price.mui_file": "Fișier CSV", "price.mui_csv": "Conținutul CSV", "price.mui_export_h": "Export",
    "price.mui_export_hint": "Toți membrii, într-un CSV sigur de deschis în Excel (celulele care ar putea rula o formulă sunt neutralizate).",
    "price.mui_export": "Descarcă CSV",
}
_EN = {
    "price.mem_page_h": "Members",
    "price.mem_page_p": "The venue's loyalty programme: tiers with a member price per category, points on paid orders and the member "
                        "list. Member data is personal data: only you can see it.",
    "price.mem_tab_list": "Members", "price.mem_tab_tiers": "Tiers and rules", "price.mem_tab_import": "Import and export",
    "price.mui_all_tiers": "All tiers", "price.mui_add": "Add the member", "price.mui_add_h": "New member",
    "price.mui_email": "E-mail", "price.mui_name": "Name", "price.mui_tier": "Tier", "price.mui_added": "The member was added.",
    "price.mui_any": "All", "price.mui_active": "Active", "price.mui_inactive": "Deactivated", "price.mui_search": "Search",
    "price.mui_q": "Card, e-mail or name", "price.mui_status": "Status", "price.mui_list_h": "Member list",
    "price.mui_count": "{n} members", "price.mui_prev": "Back", "price.mui_next": "Next",
    "price.mui_deactivate": "Deactivate", "price.mui_reactivate": "Reactivate", "price.mui_points": "{n} points",
    "price.mui_saved": "Saved.", "price.mui_rule_none": "No member price",
    "price.mui_tier_ro": "Tier name (RO)", "price.mui_tier_en": "Tier name (EN)",
    "price.mui_default_rule": "Member price (every category)", "price.mui_min_points": "Threshold: points in 12 months",
    "price.mui_min_spend": "Threshold: spend in 12 months (RON)", "price.mui_category": "Category",
    "price.mui_cat_rule": "Member price for the category", "price.mui_add_cat_rule": "Special price for a category",
    "price.mui_no_cats": "Create a price card with categories first.",
    "price.mui_cat_hint": "A category with no row here gets the tier's general member price. The member always pays the lower price.",
    "price.mui_up": "Up", "price.mui_down": "Down", "price.mui_up_aria": "Move the tier up", "price.mui_down_aria": "Move the tier down",
    "price.mui_up_none": "No automatic upgrade", "price.mui_up_points": "By points (12 months)", "price.mui_up_spend": "By spend (12 months)",
    "price.mui_add_tier": "Add a tier", "price.mui_prog_h": "Programme", "price.mui_enabled": "The member programme is on",
    "price.mui_prog_ro": "Programme name (RO)", "price.mui_prog_en": "Programme name (EN)",
    "price.mui_cap": "Member-price tickets per member and event", "price.mui_ppr": "Points per RON paid",
    "price.mui_pval": "What 100 points are worth (lei)",
    "price.mui_pval_hint": "Members pay for tickets with points, online and at the till, at this value. Leave 0 so points cannot be used to pay. Points spent never lower a member's tier.",
    "price.mui_upgrade": "Automatic upgrade",
    "price.mui_prog_hint": "The cap stops one member from buying discounted tickets for a group. Points are given on paid orders and taken back on a refund.",
    "price.mui_tiers_h": "Tiers (in order, lowest first)",
    "price.mui_tiers_hint": "A member moves up by itself to the highest tier whose threshold it reaches; nobody moves down by itself.",
    "price.mui_import_h": "Import from CSV",
    "price.mui_import_hint": "First row: card_number,email,name,tier (separated by commas or semicolons). An existing card is updated. "
                             "Check first: if one row has a mistake, nothing is imported.",
    "price.mui_too_big": "The file is over 1 MB.", "price.mui_dry_ok": "All good: {add} new members, {upd} updated. Press Import.",
    "price.mui_done": "Imported: {add} new members, {upd} updated.", "price.mui_errors": "{n} rows have mistakes. Nothing was imported.",
    "price.mui_row_error": "Row {line}: {message}", "price.mui_check": "Check", "price.mui_import": "Import",
    "price.mui_file": "CSV file", "price.mui_csv": "CSV content", "price.mui_export_h": "Export",
    "price.mui_export_hint": "Every member, in a CSV that is safe to open in Excel (cells that could run a formula are neutralised).",
    "price.mui_export": "Download CSV",
}
if "price.mem_page_h" not in i18n.RO:
    i18n.register("price.", _RO, _EN)


def routes(app):
    m = Members(app)
    app._members_ext = m
    i = r"([A-Za-z0-9-]{1,64})"
    return [
        ("GET", r"/members", m.page_members),
        ("GET", r"/api/members/program", m.api_program),
        ("PUT", r"/api/members/program", m.api_program_put),
        ("POST", r"/api/members/import", m.api_import),
        ("GET", r"/api/members/export\.csv", m.api_export),
        ("GET", r"/api/members", m.api_list),
        ("POST", r"/api/members", m.api_create),
        ("GET", rf"/api/members/{i}", m.api_get),
        ("PATCH", rf"/api/members/{i}", m.api_patch),
        ("POST", rf"/api/public/events/{i}/member/start", m.api_start),
        ("POST", rf"/api/public/events/{i}/member/verify", m.api_verify),
        ("POST", r"/api/pos/member/start", m.api_pos_start),
        ("POST", r"/api/pos/member/verify", m.api_pos_verify),
    ]
