"""The legal pages and the venue's acceptance of its contract (kronvenue/legal.py holds the texts and their rules).

    GET  /termeni  /confidentialitate  /contract-local    the documents, in the page's language (Romanian fallback)
    GET  /terms    /privacy            /venue-contract    the same pages under English paths
    POST /api/venues/me/legal/accept   venue key, {"document": "contract-local", "version": "..."}
                                       records that the venue accepted that version (the current one only)
    GET  /api/venues/me/legal          venue key -> {"contract-local": {"current": v, "accepted": [versions],
                                                                        "needs_acceptance": bool}}
    POST /api/events/{id}/publish      wrapped: 403 contract_required while the venue must re-accept the contract

Re-acceptance: when the contract file gets a new version, a venue that accepted an earlier version must accept the new
one before it publishes another event (the dashboard shows the request, legaldash.js). Events already published keep
selling. A venue that never accepted any version (created through the API, without the wizard) is not blocked here.

An acceptance row keeps the document, the version, the time and the language; it is never changed or deleted, so the
history shows which version each venue accepted and when.
"""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone

from . import db, legal, pages
from .api import ApiError, json_response

SCHEMA = """
CREATE TABLE IF NOT EXISTS legal_acceptances (
  venue_id    TEXT NOT NULL REFERENCES venues(id),
  document    TEXT NOT NULL,
  version     TEXT NOT NULL,
  lang        TEXT NOT NULL,
  accepted_at TEXT NOT NULL,
  PRIMARY KEY (venue_id, document, version)
);
"""

ACCEPTABLE = ("contract-local",)
ALIASES = {"terms": "termeni", "privacy": "confidentialitate", "venue-contract": "contract-local"}


class LegalRoutes:
    def __init__(self, app):
        self.app = app
        self._local = threading.local()
        self.conn().executescript(SCHEMA)

    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = db.connect(self.app.engine.db_path)
            self._local.conn = c
        return c

    # ---------------------------------------------------------------- pages
    def page(self, req, slug):
        slug = ALIASES.get(slug, slug)
        doc = legal.load(slug, req.lang)
        if doc is None:
            raise ApiError(404, "not_found", "api.nf_route")
        meta, body, fallback = doc
        title = meta.get("title") or slug
        lang = req.lang
        parts = [f'<article class="legal-doc" id="legal-{pages.esc(slug)}">', f"<h1>{pages.esc(title)}</h1>",
                 f'<p class="muted">{pages.L(lang, "legal.version", v=meta.get("version", "0"), d=meta.get("updated", "-"))}</p>']
        if meta.get("status") != "approved":
            parts.append(f'<p class="card note" role="note">{pages.L(lang, "legal.draft")}</p>')
        if fallback:
            parts.append(f'<p class="card note" role="note">{pages.L(lang, "legal.ro_only")}</p>')
        parts.append(f'<div lang="ro">{legal.render(legal.fill(body))}</div>' if fallback else legal.render(legal.fill(body)))
        parts.append("</article>")
        markup = pages.layout(lang, title, "\n".join(parts), page="legal")
        return self.app.page(req, markup)

    # ---------------------------------------------------------------- acceptance
    def accept(self, req):
        vid = self.app.venue_id(req)
        b = req.json()
        document = b.get("document")
        if document not in ACCEPTABLE:
            raise ApiError(400, "bad_input", "legal.e_document")
        current = legal.version(document)
        if b.get("version") != current:
            raise ApiError(409, "version_changed", "legal.e_version")
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        self.conn().execute("INSERT INTO legal_acceptances (venue_id, document, version, lang, accepted_at) "
                            "VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING", (vid, document, current, req.lang, now))
        return json_response(self.state(vid))

    def status(self, req):
        return json_response(self.state(self.app.venue_id(req)))

    def state(self, vid: str) -> dict:
        out = {}
        for document in ACCEPTABLE:
            rows = self.conn().execute("SELECT version, accepted_at FROM legal_acceptances WHERE venue_id = ? AND "
                                       "document = ? ORDER BY accepted_at", (vid, document)).fetchall()
            current = legal.version(document)
            versions = {r["version"] for r in rows}
            out[document] = {"current": current,
                             "accepted": [{"version": r["version"], "accepted_at": r["accepted_at"]} for r in rows],
                             "needs_acceptance": bool(versions) and current not in versions}
        return out

    def needs_acceptance(self, vid: str, document: str = "contract-local") -> bool:
        """True when the venue accepted an earlier version of the document but not the current one."""
        return self.state(vid)[document]["needs_acceptance"]

    # ---------------------------------------------------------------- the publish gate
    def publish(self, req, event_id):
        vid = self.app.venue_id(req)
        if self.needs_acceptance(vid):
            raise ApiError(403, "contract_required", "legal.e_contract", v=legal.version("contract-local"))
        return self.previous_publish(req, event_id)


def routes(app):
    r = LegalRoutes(app)
    i = r"([A-Za-z0-9-]{1,64})"
    probe = "/api/events/x/publish"
    r.previous_publish = next((h for m, rx, h in app.routes if m == "POST" and rx.fullmatch(probe)), app.api_publish)
    slugs = "|".join([*legal.DOCS, *ALIASES])
    return [
        ("GET", rf"/({slugs})", r.page),
        ("POST", r"/api/venues/me/legal/accept", r.accept),
        ("GET", r"/api/venues/me/legal", r.status),
        ("POST", rf"/api/events/{i}/publish", r.publish),
    ]
