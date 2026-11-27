"""Partner pages. Romanian first, English with ?lang=en (or the language cookie).

  GET  /brasov/experiente            tours, day trips (Bran, Râșnov, Peleș), museums and attractions, partner events
  GET  /go/<id>                      counts one click (product + Bucharest day, nothing else) and redirects (302) to
                                     the product's affiliate URL, read from the database only and checked against the
                                     provider's host allow-list: never an open redirect, never a cookie
  GET  /admin/partners               the editor page (the /admin/articles sign-in, scope content:write)
  POST /admin/partners/add           a GetYourGuide / Civitatis URL pasted by the editor
  POST /admin/partners/<id>/(hide|show)

Rules kept here (docs/PARTNERS.md): every value is escaped; every partner link goes through /go/<id> with
rel="sponsored noopener" and has the affiliate disclosure next to it; only products that are not hidden, not expired
(the provider's cache rule) and from a provider that is switched on are shown; a page that shows a product of a
provider whose terms ask for no indexing (Viator) is `noindex, follow`, and such products are left out of the
/brasov/evenimente block and of articles. No images and no ratings (no provider allows them yet).
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from .. import pages
from ..api import ApiError, Response
from ..directory import tz
from ..directory.catalog import when_text
from ..directory.normalize import clean_text
from . import registry, text  # noqa: F401  (text registers the partner.* texts)
from .base import CATEGORIES, host_allowed
from .store import PartnerStore

log = logging.getLogger("kronvenue.partners")
L, esc, tr = pages.L, pages.esc, pages.tr

ID_RE = re.compile(r"[0-9a-f-]{36}")
REL = "sponsored noopener"
SECTIONS = (("tour", ("tour",)), ("daytrip", ("daytrip",)), ("museum", ("museum", "attraction")), ("event", ("event",)))
BLOCK_RANK = {"daytrip": 0, "museum": 1, "attraction": 1, "tour": 2}
BLOCK_SIZE = 4
PRICE_RE = re.compile(r"[0-9]{1,6}(?:[.,][0-9]{1,2})?")
HOURS_RE = re.compile(r"[0-9]{1,3}(?:[.,][0-9]{1,2})?")
CURRENCIES = ("EUR", "RON", "USD", "GBP")


def fmt_money(minor: int, cur: str, lang: str) -> str:
    whole, frac = divmod(int(minor), 100)
    grouped = f"{whole:,}".replace(",", "." if lang == "ro" else ",")
    return f"{grouped}{',' if lang == 'ro' else '.'}{frac:02d} {cur}"


def _minutes(m: int) -> str:
    h, mm = divmod(int(m), 60)
    if h and mm:
        return f"{h} h {mm} min"
    return f"{h} h" if h else f"{mm} min"


def fmt_duration(lo, hi) -> str:
    if not lo:
        return ""
    if hi:
        if lo % 60 == 0 and hi % 60 == 0:
            return f"{lo // 60}–{hi // 60} h"
        return f"{_minutes(lo)} – {_minutes(hi)}"
    return _minutes(lo)


def _parse(iso: str) -> datetime:
    dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def fmt_checked(iso: str, lang: str) -> str:
    loc = tz.to_local(_parse(iso))
    months = pages.MONTHS.get(lang, pages.MONTHS["ro"])
    return f"{loc.day} {months[loc.month - 1]} {loc.year}, {loc:%H:%M}"


def article_items(store: PartnerStore, providers: dict, limit: int = BLOCK_SIZE) -> list[dict]:
    """Partner products for an article DRAFT (scripts/articles.py): facts only (title, provider, category, duration,
    place, our /go/ link), never a price (an approved article lives long; the page shows the live row), and only from
    providers whose content may be indexed."""
    on = [n for n, p in providers.items() if p.enabled and p.indexable]
    rows = [r for r in store.visible(on) if r["category"] != "event"]
    rows.sort(key=lambda r: (BLOCK_RANK.get(r["category"], 3), r["title"]))
    out = []
    for r in rows[:limit]:
        prov = providers[r["provider"]]
        # source_homepage None: the article's "Sources" line names the partner in plain text (its only links are
        # the /go/ ones, each with the disclosure)
        out.append({"kind": "partner", "partner_id": r["id"], "title": r["title"], "category": r["category"],
                    "provider": r["provider"], "source": prov.label, "source_homepage": None,
                    "duration_min": r["duration_min"], "duration_max": r["duration_max"], "venue": r["location"],
                    "url": f"/go/{r['id']}", "starts_at": None, "local_date": None})
    return out


class PartnerWeb:
    def __init__(self, app, directory):
        self.app, self.dir = app, directory
        self.store = PartnerStore(app.engine.db_path, clock=app.engine.clock)
        self.providers = registry.build(app.env, base_url=app.base_url)

    # ------------------------------------------------------------------ data
    def enabled(self, *, indexable_only: bool = False) -> list[str]:
        return [n for n, p in self.providers.items() if p.enabled and (p.indexable or not indexable_only)]

    def shown(self, *, indexable_only: bool = False, category: str | None = None) -> list[dict]:
        return self.store.visible(self.enabled(indexable_only=indexable_only), category=category)

    def label(self, row) -> str:
        p = self.providers.get(row["provider"])
        return p.label if p else row["provider"]

    # ------------------------------------------------------------------ markup
    def disclosure(self, lang: str) -> str:
        return f'<p class="pp-aff">{L(lang, "partner.disclosure")}</p>'

    def card(self, row: dict, lang: str, *, heading: str = "h3", compact: bool = False) -> str:
        name = self.label(row)
        cat = row["category"] if row["category"] in CATEGORIES else "attraction"
        meta = [f'<span class="badge">{L(lang, "partner.cat_" + cat)}</span>']
        if row.get("price_from") is not None and row.get("currency"):
            meta.append(f'<strong>{L(lang, "partner.from", price=fmt_money(row["price_from"], row["currency"], lang))}</strong>')
        d = fmt_duration(row.get("duration_min"), row.get("duration_max"))
        if d:
            meta.append(f'<span>{L(lang, "partner.duration", d=d)}</span>')
        lines = [f'<p class="pp-meta">{" ".join(meta)}</p>']      # spacing from the flex gap: no orphan separators
        if row.get("starts_at"):
            lines.append(f'<p class="xev-meta"><time datetime="{esc(row["starts_at"])}">'
                         f'{esc(when_text({"starts_at": row["starts_at"], "all_day": 0}, lang))}</time></p>')
        if row.get("location"):
            lines.append(f'<p>{esc(row["location"])}</p>')
        facts = row.get("facts") or {}
        badges = [L(lang, k) for f, k in (("free_cancellation", "partner.free_cancel"),
                                          ("instant_confirmation", "partner.instant")) if facts.get(f) is True]
        if not compact and badges:
            lines.append(f'<p class="pp-facts">{" · ".join(badges)}</p>')
        src = L(lang, "partner.by", name=name)
        if not compact and row.get("source") == "api" and row.get("price_from") is not None:
            src += " · " + L(lang, "partner.checked", date=fmt_checked(row["fetched_at"], lang))
        return (f'<li class="card xev pp" data-provider="{esc(row["provider"])}"><{heading}>{esc(row["title"])}</{heading}>'
                + "".join(lines)
                + f'<p><a class="btn small" href="/go/{esc(row["id"])}" rel="{REL}">{L(lang, "partner.cta", name=name)}'
                  f'<span class="sr">: {esc(row["title"])}</span></a></p>'
                + self.disclosure(lang)
                + f'<p class="xev-src">{src}</p></li>')

    # ------------------------------------------------------------------ /brasov/experiente
    def page(self, req):
        lang = req.lang
        rows = self.shown()
        sections = []
        for key, cats in SECTIONS:
            items = [r for r in rows if r["category"] in cats]
            if not items:
                continue
            sections.append(f'<section class="dir-sec" aria-labelledby="pp-{key}"><h2 id="pp-{key}">'
                            f'{L(lang, "partner.sec_" + key)}</h2><ul class="list pp-list">'
                            f'{"".join(self.card(r, lang) for r in items)}</ul></section>')
        listing = "".join(sections) or f'<ul class="list"><li class="muted">{L(lang, "partner.none")}</li></ul>'
        body = f"""
<h1>{L(lang, 'partner.title')}</h1>
<p class="lead">{L(lang, 'partner.lead')}</p>
<p class="card note pp-disclosure" role="note">{L(lang, 'partner.disclosure_page')}</p>
{listing}
{f'<p class="hint">{L(lang, "partner.price_note")}</p>' if rows else ''}
<p><a class="btn" href="{esc(self.dir.href('/brasov/evenimente', lang))}">{L(lang, 'partner.back')}</a></p>
"""
        noindex = not rows or any(not getattr(self.providers.get(r["provider"]), "indexable", False) for r in rows)
        title = tr(lang, "partner.title")
        head = self.dir._head(req, "/brasov/experiente", title, tr(lang, "partner.meta"),
                              robots="noindex, follow" if noindex else "")
        return self.dir._public(req, self.dir._layout(req, title, body, head, page="partners"))

    # ------------------------------------------------------------------ the block on /brasov/evenimente
    def events_block(self, lang: str) -> str:
        rows = [r for r in self.shown(indexable_only=True) if r["category"] != "event"]
        if not rows:
            return ""
        rows.sort(key=lambda r: (BLOCK_RANK.get(r["category"], 3), r["price_from"] is None, r["title"]))
        cards = "".join(self.card(r, lang, compact=True) for r in rows[:BLOCK_SIZE])
        return (f'<section class="dir-sec pp-near" aria-labelledby="pp-near-h"><h2 id="pp-near-h">'
                f'{L(lang, "partner.near_h")}</h2><ul class="list pp-list">{cards}</ul>'
                f'<p><a href="{esc(self.dir.href("/brasov/experiente", lang))}">{L(lang, "partner.near_all")}</a></p>'
                f'</section>')

    # ------------------------------------------------------------------ partner items of an article
    def article_section(self, items: list[dict], lang: str) -> str:
        """The partner products an editor approved with an article, drawn from the LIVE rows (a hidden, expired or
        switched-off product disappears from the article too)."""
        on = self.enabled(indexable_only=True)
        rows = []
        for it in items:
            pid = it.get("partner_id")
            row = self.store.is_visible(pid, on) if isinstance(pid, str) and ID_RE.fullmatch(pid) else None
            if row is not None:
                rows.append(row)
        if not rows:
            return ""
        return (f'<section class="dir-sec pp-near"><h2>{L(lang, "partner.guide_h")}</h2><ul class="guide-items">'
                f'{"".join(self.card(r, lang, compact=True) for r in rows)}</ul></section>')

    # ------------------------------------------------------------------ /go/<id>
    def go(self, req, product_id):
        req.lang_from_query = None          # no Set-Cookie on this answer, ever (not even the language cookie)
        if not ID_RE.fullmatch(product_id):
            raise ApiError(404, "not_found", "api.not_found")
        row = self.store.is_visible(product_id, self.enabled())
        prov = self.providers.get(row["provider"]) if row else None
        if row is None or prov is None or not host_allowed(row["affiliate_url"], prov.hosts):
            if row is not None:
                log.warning("partner link refused: %s host not allowed", row["provider"])
            raise ApiError(404, "not_found", "api.not_found")
        purpose = (req.headers.get("sec-purpose") or req.headers.get("purpose") or "").lower()
        if req.method == "GET" and "prefetch" not in purpose:
            try:
                self.store.count_click(product_id)
            except Exception as e:          # a failed count must never block the visitor
                log.error("click count failed: %s", type(e).__name__)
        return Response(302, b"", "text/plain; charset=utf-8",
                        [("Location", row["affiliate_url"]), ("Cache-Control", "no-store"),
                         ("X-Robots-Tag", "noindex, nofollow")])

    # ------------------------------------------------------------------ /admin/partners
    def _admin_layout(self, req, body: str, status: int = 200) -> Response:
        markup = pages.layout(req.lang, tr(req.lang, "partner.adm_title"), f'<div class="dir-admin">{body}</div>',
                              page="admin", styles=("directory.css",), noindex=True)
        return self.app.page(req, markup, private=True, status=status)

    def admin_page(self, req, *, error: str = "", form: dict | None = None, status: int = 200):
        who, problem = self.dir.editor(req)
        if who is None:
            return self.dir.refused(req, problem, "/admin/partners")
        return self._admin_layout(req, self._admin_body(req, error, form or {}), status)

    def _admin_body(self, req, error: str, form: dict) -> str:
        lang = req.lang
        csrf = f'<input type="hidden" name="csrf" value="{esc(self.dir.csrf_for(req))}">'
        last = self.store.last_fetch()
        rows_all = self.store.all()
        counts: dict = {}
        for r in rows_all:
            counts[r["provider"]] = counts.get(r["provider"], 0) + 1
        prov_rows = "".join(
            f'<tr><td>{esc(p.label)}</td><td>{L(lang, "partner.adm_kind_" + p.kind)}</td>'
            f'<td>{L(lang, "partner.adm_on") if p.enabled else L(lang, "partner.adm_off", env=p.env_key)}</td>'
            f'<td>{esc(p.cache_rule)}</td><td>{esc(last.get(n) or "")}</td><td>{counts.get(n, 0)}</td></tr>'
            for n, p in self.providers.items())
        links_on = [p for p in self.providers.values() if p.kind == "links" and p.enabled]
        now = self.store.now_iso()
        clicks = self.store.clicks(30)
        totals: dict = {}
        for c in clicks:
            totals[c["product_id"]] = totals.get(c["product_id"], 0) + c["clicks"]

        def state(r):
            if r["hidden"]:
                return L(lang, "partner.adm_hidden")
            if r["expires_at"] and r["expires_at"] <= now:
                return L(lang, "partner.adm_expired")
            return L(lang, "partner.adm_live")

        def action(r):
            verb = "show" if r["hidden"] else "hide"
            return (f'<form class="inline" method="post" action="/admin/partners/{esc(r["id"])}/{verb}">{csrf}'
                    f'<button class="btn small" type="submit">{L(lang, "partner.adm_" + verb)}'
                    f'<span class="sr">: {esc(r["title"])}</span></button></form>')

        prod_rows = "".join(
            f'<tr><td>{esc(r["title"])}</td><td>{esc(self.label(r))}</td><td>{L(lang, "partner.cat_" + r["category"])}</td>'
            f'<td>{esc(fmt_money(r["price_from"], r["currency"], lang)) if r["price_from"] is not None else ""}</td>'
            f'<td>{state(r)}{" · " + L(lang, "partner.adm_manual") if r["source"] == "manual" else ""}</td>'
            f'<td>{totals.get(r["id"], 0)}</td><td>{action(r)}</td></tr>' for r in rows_all)
        click_rows = "".join(f'<tr><td>{esc(c["day"])}</td><td>{esc(c["title"])}</td>'
                             f'<td>{esc(self.providers[c["provider"]].label if c["provider"] in self.providers else c["provider"])}</td>'
                             f'<td>{int(c["clicks"])}</td></tr>' for c in clicks)
        done = req.query.get("done")
        msg = ""
        if done in ("added", "saved"):
            msg = f'<p class="msg ok" role="status">{L(lang, "partner.adm_" + done)}</p>'
        err = f'<p class="error" role="alert">{esc(error)}</p>' if error else ""

        def val(k):
            return esc(form.get(k, ""))
        cat_opts = "".join(f'<option value="{c}"{" selected" if form.get("category") == c else ""}>'
                           f'{L(lang, "partner.cat_" + c)}</option>' for c in CATEGORIES if c != "event")
        cur_opts = "".join(f'<option value="{c}"{" selected" if form.get("currency", "EUR") == c else ""}>{c}</option>'
                           for c in CURRENCIES)
        if links_on:
            add = f"""<form method="post" action="/admin/partners/add" class="pp-add">{csrf}
<div class="field"><label for="pp-url">{L(lang, 'partner.adm_url')}</label><input id="pp-url" name="url" type="url" maxlength="500" required value="{val('url')}" placeholder="https://www.getyourguide.com/..."></div>
<div class="field"><label for="pp-title">{L(lang, 'partner.adm_ptitle')}</label><input id="pp-title" name="title" type="text" maxlength="160" required value="{val('title')}"></div>
<div class="field"><label for="pp-cat">{L(lang, 'partner.adm_cat')}</label><select id="pp-cat" name="category">{cat_opts}</select></div>
<div class="field"><label for="pp-price">{L(lang, 'partner.adm_price')}</label><input id="pp-price" name="price" type="text" inputmode="decimal" maxlength="10" value="{val('price')}"></div>
<div class="field"><label for="pp-cur">{L(lang, 'partner.adm_currency')}</label><select id="pp-cur" name="currency">{cur_opts}</select></div>
<div class="field"><label for="pp-dur">{L(lang, 'partner.adm_duration')}</label><input id="pp-dur" name="hours" type="text" inputmode="decimal" maxlength="6" value="{val('hours')}"></div>
<div class="field"><label for="pp-loc">{L(lang, 'partner.adm_location')}</label><input id="pp-loc" name="location" type="text" maxlength="120" value="{val('location')}"></div>
<button class="btn primary" type="submit">{L(lang, 'partner.adm_add')}</button></form>"""
        else:
            add = f'<p class="card note">{L(lang, "partner.adm_no_link_provider")}</p>'
        return f"""
<h1>{L(lang, 'partner.adm_title')}</h1>
{self.dir.admin_nav(lang)}
{msg}{err}
<section class="dir-sec"><h2>{L(lang, 'partner.adm_providers_h')}</h2><div class="table-wrap"><table>
<thead><tr><th>{L(lang, 'partner.adm_provider')}</th><th>{L(lang, 'partner.adm_kind')}</th><th>{L(lang, 'partner.adm_state')}</th><th>{L(lang, 'partner.adm_cache')}</th><th>{L(lang, 'partner.adm_last')}</th><th>{L(lang, 'partner.adm_count')}</th></tr></thead>
<tbody>{prov_rows}</tbody></table></div><p class="hint">{L(lang, 'partner.adm_sync')}</p></section>
<section class="card" aria-labelledby="pp-add-h"><h2 id="pp-add-h">{L(lang, 'partner.adm_add_h')}</h2><p class="muted">{L(lang, 'partner.adm_add_p')}</p>{add}</section>
<section class="dir-sec"><h2>{L(lang, 'partner.adm_list_h')}</h2>
{f'<div class="table-wrap"><table><thead><tr><th>{L(lang, "partner.adm_list_h")}</th><th>{L(lang, "partner.adm_provider")}</th><th>{L(lang, "partner.adm_cat")}</th><th>{L(lang, "partner.adm_price")}</th><th>{L(lang, "partner.adm_state")}</th><th>{L(lang, "partner.adm_clicks")}</th><th></th></tr></thead><tbody>{prod_rows}</tbody></table></div>' if prod_rows else f'<p class="muted">{L(lang, "partner.adm_none")}</p>'}</section>
<section class="dir-sec"><h2>{L(lang, 'partner.adm_clicks_h')}</h2><p class="hint">{L(lang, 'partner.adm_clicks_p')}</p>
{f'<div class="table-wrap"><table><thead><tr><th>{L(lang, "partner.adm_day")}</th><th>{L(lang, "partner.adm_list_h")}</th><th>{L(lang, "partner.adm_provider")}</th><th>{L(lang, "partner.adm_clicks")}</th></tr></thead><tbody>{click_rows}</tbody></table></div>' if click_rows else f'<p class="muted">{L(lang, "partner.adm_no_clicks")}</p>'}</section>
<form method="post" action="/admin/logout"><button class="btn small" type="submit">{L(lang, 'dir.adm_logout')}</button></form>
"""

    def admin_add(self, req):
        guard = self.dir.post_guard(req, "/admin/partners")
        if isinstance(guard, Response):
            return guard
        who, form = guard
        lang = req.lang
        url = (form.get("url") or "").strip()
        prov = next((p for p in self.providers.values() if p.kind == "links" and p.clean_product_url(url)), None)

        def fail(message):
            return self._admin_layout(req, self._admin_body(req, message, form), 400)
        if prov is None:
            return fail(tr(lang, "partner.adm_bad_url", name="GetYourGuide / Civitatis"))
        if not prov.enabled:
            return fail(tr(lang, "partner.adm_link_off", name=prov.label, env=prov.env_key))
        title = clean_text(form.get("title"), 200)
        if not title or len(title) > 160:
            return fail(tr(lang, "partner.adm_bad_title"))
        category = form.get("category") if form.get("category") in CATEGORIES[:4] else "tour"
        price, cur = None, None
        raw_price = (form.get("price") or "").strip()
        if raw_price:
            if not PRICE_RE.fullmatch(raw_price):
                return fail(tr(lang, "partner.adm_bad_price"))
            whole, _, frac = raw_price.replace(",", ".").partition(".")
            price = int(whole) * 100 + int((frac + "00")[:2])
            cur = form.get("currency") if form.get("currency") in CURRENCIES else "EUR"
        minutes = None
        raw_h = (form.get("hours") or "").strip()
        if raw_h:
            if not HOURS_RE.fullmatch(raw_h):
                return fail(tr(lang, "partner.adm_bad_duration"))
            minutes = round(float(raw_h.replace(",", ".")) * 60)
            if not 30 <= minutes <= 240 * 60:
                return fail(tr(lang, "partner.adm_bad_duration"))
        product = prov.build(url, title, category, price_from=price, currency=cur, duration_min=minutes,
                             location=clean_text(form.get("location"), 120) or None)
        if product is None:
            return fail(tr(lang, "partner.adm_bad_url", name=prov.label))
        outcome, pid = self.store.upsert(product, ttl=None, source="manual")
        self.dir.gate().audit(who, "partner.add", pid, {"provider": prov.name, "outcome": outcome})
        return self.dir._redirect("/admin/partners?done=added")

    def admin_hide(self, req, product_id, hidden: bool):
        guard = self.dir.post_guard(req, "/admin/partners")
        if isinstance(guard, Response):
            return guard
        who, _form = guard
        if not ID_RE.fullmatch(product_id) or not self.store.set_hidden(product_id, hidden):
            raise ApiError(404, "not_found", "api.not_found")
        self.dir.gate().audit(who, "partner.hide" if hidden else "partner.show", product_id, {})
        return self.dir._redirect("/admin/partners?done=saved")


def routes(app, directory):
    web = PartnerWeb(app, directory)
    app.ext_partners = web
    pid = r"([0-9a-f-]{36})"
    return [
        ("GET", r"/brasov/experiente/?", web.page),
        ("GET", rf"/go/{pid}", web.go),
        ("GET", r"/admin/partners", web.admin_page),
        ("POST", r"/admin/partners/add", web.admin_add),
        ("POST", rf"/admin/partners/{pid}/hide", lambda req, p: web.admin_hide(req, p, True)),
        ("POST", rf"/admin/partners/{pid}/show", lambda req, p: web.admin_hide(req, p, False)),
    ]
