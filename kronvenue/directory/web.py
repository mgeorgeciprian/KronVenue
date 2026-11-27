"""The directory's pages. Romanian first, English with ?lang=en (or the language cookie).

  GET  /brasov/evenimente            events: KronVenue's own (buyable, first) then the directory's (link out)
                                     filters: when=today|weekend|week|all, cat=<category>, price=free|paid, venue=<slug>
  GET  /brasov/locatii/<slug>        a venue and its upcoming events
  GET  /brasov/ghid                  published guide articles
  GET  /brasov/ghid/<slug>           one PUBLISHED article (a draft is 404 here)
  GET  /brasov/sitemap.xml           directory, venues with events, published articles, KronVenue's Brașov events
  GET  /bot                          what KronVenueBot is, its rules, how to opt out
  GET  /admin/articles               the editor page (admin token with the scope content:write; login form, cookie)
  GET  /admin/articles/<id>          preview of any article (editor only)
  POST /admin/login, /admin/logout, /admin/articles/<id>/(approve|unpublish|reject)

Rules kept here: every value is escaped (pages.esc); external events never get Event JSON-LD (we do not claim them),
their link carries rel="nofollow noopener" and the source is named; only KronVenue's own events get JSON-LD and
images (posters through App.card_hooks). Admin: the token goes through admin_auth (require_admin with the scope
content:write: kva_ tokens, or the legacy KRONVENUE_ADMIN_TOKEN), failed attempts are rate-limited per IP, the session
cookie names the token's id with an HMAC keyed from the master secret (never the token), and the token is checked
again on every request; HttpOnly, SameSite=Strict, Path=/admin; every POST needs a CSRF value; every change is
audited. The partner admin (/admin/partners, kronvenue/partners/web.py) shares this sign-in.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlencode, urlsplit
from xml.sax.saxutils import escape as xml_escape

from .. import admin_auth, pages
from ..admin_auth import Caller
from ..api import ApiError, RateLimiter, Response
from . import text  # noqa: F401  (registers the dir.* texts)
from . import tz
from .articles import sources_of
from .catalog import Catalog, KV_SOURCE, week_bounds, when_text
from .fetcher import BOT_TOKEN, user_agent
from .normalize import CATEGORIES, clean_text
from .seeds import SOURCES
from .store import Store

log = logging.getLogger("kronvenue.directory")

L, esc, tr = pages.L, pages.esc, pages.tr
WHENS = ("all", "today", "weekend", "week")
SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,79}")
ID_RE = re.compile(r"[0-9a-f-]{36}")
EXT_REL = "nofollow noopener"
PUBLIC_CACHE = "public, max-age=120"
ADMIN_COOKIE = "kv_admin"
SESSION_SECONDS = 8 * 3600
MIN_TOKEN = 20
EDITOR_SCOPE = "content:write"
NEXT_PATHS = ("/admin/articles", "/admin/partners")
SESSION_TAG = b"kronvenue/editor-session/v1"
EMAIL_RE = re.compile(r"[A-Za-z0-9._+-]{1,64}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,24}")


def _json_ld(data: dict) -> str:
    raw = json.dumps(data, ensure_ascii=True, separators=(",", ":"))
    raw = raw.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return f'<script type="application/ld+json">{raw}</script>'


def _parse(iso: str) -> datetime:
    dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class DirectoryWeb:
    def __init__(self, app):
        self.app = app
        self.store = Store(app.engine.db_path, clock=app.engine.clock)
        self.catalog = Catalog(app.engine, self.store)
        self.rl = {"admin_fail": RateLimiter(5, 900), "admin_post": RateLimiter(60, 600)}
        self._seeded = False

    # ------------------------------------------------------------------ helpers
    def ensure(self) -> None:
        if not self._seeded:
            try:
                self.store.seed(SOURCES)
            except Exception as e:  # the pages must work even if seeding fails (read-only database, for example)
                log.error("directory seed failed: %s", type(e).__name__)
            self._seeded = True

    @property
    def base(self) -> str:
        return self.app.base_url

    def href(self, path: str, lang: str, **params) -> str:
        q = {k: v for k, v in params.items() if v}
        if lang == "en":
            q["lang"] = "en"
        return path + ("?" + urlencode(q) if q else "")

    def _public(self, req, markup: str, *, status: int = 200) -> Response:
        resp = self.app.page(req, markup, status=status)
        if status == 200:
            resp.set("Cache-Control", PUBLIC_CACHE)
        return resp

    def _head(self, req, path: str, title: str, desc: str, *, robots: str = "", og_type: str = "website",
              ld: list[str] = (), extra: str = "") -> str:
        lang = req.lang
        url_ro = f"{self.base}{path}"
        url_en = f"{url_ro}?lang=en"
        canonical = url_ro if lang == "ro" else url_en
        locale, alt = ("ro_RO", "en_US") if lang == "ro" else ("en_US", "ro_RO")
        parts = [
            f'<meta name="description" content="{esc(desc)}">',
            f'<link rel="canonical" href="{esc(canonical)}">',
            f'<link rel="alternate" hreflang="ro" href="{esc(url_ro)}">',
            f'<link rel="alternate" hreflang="en" href="{esc(url_en)}">',
            f'<link rel="alternate" hreflang="x-default" href="{esc(url_ro)}">',
            f'<meta property="og:type" content="{esc(og_type)}">',
            '<meta property="og:site_name" content="KronVenue">',
            f'<meta property="og:title" content="{esc(title)}">',
            f'<meta property="og:description" content="{esc(desc)}">',
            f'<meta property="og:url" content="{esc(canonical)}">',
            f'<meta property="og:locale" content="{locale}">',
            f'<meta property="og:locale:alternate" content="{alt}">',
        ]
        if robots:
            parts.insert(0, f'<meta name="robots" content="{esc(robots)}">')
        return "\n".join(parts) + (("\n" + extra) if extra else "") + ("\n" + "\n".join(ld) if ld else "")

    def _layout(self, req, title: str, body: str, head: str = "", *, noindex: bool = False, page: str = "directory") -> str:
        return pages.layout(req.lang, title, body, page=page, styles=("directory.css",), head=head, noindex=noindex)

    def now(self) -> datetime:
        return self.app.now()

    def partner_part(self, fn) -> str:
        """Markup from the partners extension (kronvenue/partners/web.py); never takes a directory page down."""
        partners = getattr(self.app, "ext_partners", None)
        if partners is None:
            return ""
        try:
            return fn(partners) or ""
        except Exception as e:
            log.error("partner block failed: %s", type(e).__name__)
            return ""

    # ------------------------------------------------------------------ cards
    def kv_cards(self, items: list[dict], lang: str) -> str:
        views = [{"id": it["id"], "title": it["title"], "starts_at": it["starts_at"], "price_bani": it["price_bani"],
                  "venue": {"name": it.get("venue"), "city": it.get("city")}} for it in items]
        for hook in self.app.card_hooks:  # ext_posters: posters of KronVenue's OWN events only
            try:
                hook(views)
            except Exception as e:
                log.error("card hook failed: %s", type(e).__name__)
        return "".join(pages._event_card(lang, v) for v in views)

    def ext_card(self, it: dict, lang: str, heading: str = "h3") -> str:
        """A card for an event from another site: facts, the organiser's link, the source. Not the ticket stub."""
        venue = esc(it.get("venue") or "")
        if it.get("venue") and it.get("venue_slug") and SLUG_RE.fullmatch(it["venue_slug"]):
            venue = f'<a href="{esc(self.href("/brasov/locatii/" + it["venue_slug"], lang))}">{venue}</a>'
        price = L(lang, "dir.free") if it.get("is_free") else esc(it.get("price_text") or "")
        cat = it.get("category") if it.get("category") in CATEGORIES else "altele"
        src = esc(it.get("source") or "")
        home = it.get("source_homepage")
        if home and urlsplit(home).scheme in ("http", "https"):
            src = f'<a href="{esc(home)}" rel="{EXT_REL}">{src}</a>'
        url = it["url"]
        if urlsplit(url).scheme not in ("http", "https"):
            return ""  # never a javascript: or data: link (normalize already refuses them; checked again here)
        return (f'<li class="card xev" data-kind="ext"><{heading}>{esc(it["title"])}</{heading}>'
                f'<p class="xev-meta"><time datetime="{esc(it["starts_at"])}">{esc(when_text(it, lang))}</time></p>'
                + (f"<p>{venue}</p>" if venue else "")
                + f'<p><span class="badge">{L(lang, "dir.cat_" + cat)}</span> {price}</p>'
                f'<p><a class="btn small" href="{esc(url)}" rel="{EXT_REL}">{L(lang, "dir.ext_cta")}'
                f'<span class="sr">: {esc(it["title"])}</span></a></p>'
                f'<p class="xev-src">{esc(tr(lang, "dir.source", name="").strip())} {src}</p></li>')

    def event_ld(self, it: dict) -> str:
        """schema.org Event for one of KronVenue's OWN events (never for an external one)."""
        url = f"{self.base}/e/{it['id']}"
        price = it.get("price_bani") or 0
        place: dict = {"@type": "Place", "name": it.get("venue") or "Brașov"}
        addr = {"@type": "PostalAddress", "addressCountry": "RO", "addressLocality": it.get("city") or "Brașov"}
        if it.get("address"):
            addr["streetAddress"] = it["address"]
        place["address"] = addr
        return _json_ld({
            "@context": "https://schema.org", "@type": "Event", "name": it["title"],
            "startDate": tz.local_aware(_parse(it["starts_at"])).isoformat(),
            "eventStatus": "https://schema.org/EventScheduled",
            "eventAttendanceMode": "https://schema.org/OfflineEventAttendanceMode", "url": url, "location": place,
            "offers": {"@type": "Offer", "url": url, "price": f"{price // 100}.{price % 100:02d}", "priceCurrency": "RON",
                       "availability": "https://schema.org/InStock" if it.get("remaining", 1) > 0
                       else "https://schema.org/SoldOut"}})

    # ------------------------------------------------------------------ /brasov/evenimente
    def page_events(self, req):
        self.ensure()
        lang, q, now = req.lang, req.query, self.now()
        when = q.get("when") if q.get("when") in WHENS else "all"
        cat = q.get("cat") if q.get("cat") in CATEGORIES else ""
        price = q.get("price") if q.get("price") in ("free", "paid") else ""
        venue = q.get("venue") if SLUG_RE.fullmatch(q.get("venue") or "") else ""
        bounds = week_bounds(now)
        everything = self.catalog.items(*bounds["all"])
        start, end = bounds[when]
        sel = [it for it in everything if start <= _parse(it["starts_at"]) < end]
        if cat:
            sel = [it for it in sel if it["category"] == cat]
        if price:
            sel = [it for it in sel if it.get("is_free") is (price == "free")]
        if venue:
            sel = [it for it in sel if it.get("venue_slug") == venue]
        kv = [it for it in sel if it["kind"] == "kv"]
        ext = [it for it in sel if it["kind"] == "ext"][:200]
        filtered = bool(when != "all" or cat or price or venue)

        venues = {}
        for it in everything:
            if it.get("venue_slug") and it.get("venue"):
                venues.setdefault(it["venue_slug"], it["venue"])
        whens = "".join(
            f'<li><a class="btn small" href="{esc(self.href("/brasov/evenimente", lang, when=w if w != "all" else "", cat=cat, price=price, venue=venue))}"'
            + (' aria-current="page"' if w == when else "") + f'>{L(lang, "dir.when_" + w)}</a></li>' for w in WHENS)

        def options(current, pairs):
            return "".join(f'<option value="{esc(v)}"' + (" selected" if v == current else "") + f">{esc(label)}</option>"
                           for v, label in pairs)
        cat_opts = options(cat, [("", tr(lang, "dir.any"))] + [(c, tr(lang, f"dir.cat_{c}")) for c in CATEGORIES])
        price_opts = options(price, [("", tr(lang, "dir.any")), ("free", tr(lang, "dir.free")), ("paid", tr(lang, "dir.paid"))])
        venue_opts = options(venue, [("", tr(lang, "dir.any"))] + sorted(venues.items(), key=lambda kv_: kv_[1].lower()))
        lang_field = '<input type="hidden" name="lang" value="en">' if lang == "en" else ""
        when_field = f'<input type="hidden" name="when" value="{esc(when)}">' if when != "all" else ""

        kv_html = ""
        if kv:
            kv_html = (f'<section class="dir-sec" aria-labelledby="kv-h"><h2 id="kv-h">{L(lang, "dir.kv_h")}</h2>'
                       f'<p class="muted">{L(lang, "dir.kv_note")}</p><ul class="list">{self.kv_cards(kv, lang)}</ul></section>')
        ext_html = ""
        if ext:
            ext_html = (f'<section class="dir-sec" aria-labelledby="ext-h"><h2 id="ext-h">{L(lang, "dir.ext_h")}</h2>'
                        f'<p class="muted">{L(lang, "dir.ext_note")}</p>'
                        f'<ul class="list">{"".join(self.ext_card(it, lang) for it in ext)}</ul></section>')
        none = "" if (kv or ext) else f'<ul class="list"><li class="muted">{L(lang, "dir.none")}</li></ul>'
        reset = (f'<p><a href="{esc(self.href("/brasov/evenimente", lang))}">{L(lang, "dir.reset")}</a></p>'
                 if filtered else "")
        near = self.partner_part(lambda p: p.events_block(lang))
        body = f"""
<h1>{L(lang, 'dir.title')}</h1>
<p class="lead">{L(lang, 'dir.lead')}</p>
<nav aria-label="{L(lang, 'dir.when_aria')}"><ul class="dir-when">{whens}</ul></nav>
<form class="card dir-filter" method="get" action="/brasov/evenimente" role="search">
  {lang_field}{when_field}
  <div class="field"><label for="f-cat">{L(lang, 'dir.f_cat')}</label><select id="f-cat" name="cat">{cat_opts}</select></div>
  <div class="field"><label for="f-price">{L(lang, 'dir.f_price')}</label><select id="f-price" name="price">{price_opts}</select></div>
  <div class="field"><label for="f-venue">{L(lang, 'dir.f_venue')}</label><select id="f-venue" name="venue">{venue_opts}</select></div>
  <div class="field"><button class="btn primary" type="submit">{L(lang, 'dir.apply')}</button></div>
</form>
<p class="dir-count" role="status">{L(lang, 'dir.count', n=len(kv) + len(ext))}</p>
{reset}{kv_html}{ext_html}{none}{near}
<p><a href="{esc(self.href('/brasov/ghid', lang))}">{L(lang, 'dir.nav_guide')}</a></p>
"""
        title = tr(lang, "dir.title")
        head = self._head(req, "/brasov/evenimente", title, tr(lang, "dir.meta"),
                          robots="noindex, follow" if filtered else "", ld=[self.event_ld(it) for it in kv[:50]])
        return self._public(req, self._layout(req, title, body, head))

    # ------------------------------------------------------------------ /brasov/locatii/<slug>
    def page_venue(self, req, slug):
        self.ensure()
        if not SLUG_RE.fullmatch(slug):
            raise ApiError(404, "not_found", "api.not_found")
        lang, now = req.lang, self.now()
        items = self.catalog.items(now, now + timedelta(days=90), venue_slug=slug)
        v = self.store.venue(slug)
        if v is None and not items:
            raise ApiError(404, "not_found", "api.not_found")
        name = (v or {}).get("name") or items[0]["venue"]
        address = (v or {}).get("address") or next((it.get("address") for it in items if it.get("address")), None)
        kv = [it for it in items if it["kind"] == "kv"]
        ext = [it for it in items if it["kind"] == "ext"]
        facts = ""
        if address:
            facts = (f'<dl class="facts"><div><dt>{L(lang, "dir.venue_address")}</dt><dd>{esc(address)}</dd></div></dl>')
        lists = ""
        if kv:
            lists += (f'<section class="dir-sec" aria-labelledby="kv-h"><h2 id="kv-h">{L(lang, "dir.kv_h")}</h2>'
                      f'<ul class="list">{self.kv_cards(kv, lang)}</ul></section>')
        if ext:
            lists += (f'<section class="dir-sec" aria-labelledby="ext-h"><h2 id="ext-h">{L(lang, "dir.venue_upcoming")}</h2>'
                      f'<p class="muted">{L(lang, "dir.ext_note")}</p>'
                      f'<ul class="list">{"".join(self.ext_card(it, lang) for it in ext)}</ul></section>')
        if not lists:
            lists = f'<ul class="list"><li class="muted">{L(lang, "dir.venue_none")}</li></ul>'
        body = (f'<h1>{esc(name)}</h1>{facts}{lists}'
                f'<p><a class="btn" href="{esc(self.href("/brasov/evenimente", lang))}">{L(lang, "dir.guide_back")}</a></p>')
        title = tr(lang, "dir.venue_title", name=name)
        head = self._head(req, f"/brasov/locatii/{slug}", title, tr(lang, "dir.venue_meta", name=name),
                          robots="" if items else "noindex, follow", ld=[self.event_ld(it) for it in kv[:50]])
        return self._public(req, self._layout(req, title, body, head))

    # ------------------------------------------------------------------ guide articles
    def page_guide_index(self, req):
        self.ensure()
        lang = req.lang
        arts = self.store.articles("published")
        rows = "".join(
            f'<li class="card"><h2><a href="{esc(self.href("/brasov/ghid/" + a["slug"], lang))}">'
            f'{esc(a["title_" + lang])}</a></h2><p class="guide-meta">'
            f'{L(lang, "dir.published", date=self._date(a["published_at"], lang))}</p></li>' for a in arts)
        body = (f'<h1>{L(lang, "dir.guide_h")}</h1><p class="lead">{L(lang, "dir.guide_meta")}</p>'
                + (f'<ul class="list">{rows}</ul>' if rows else f'<ul class="list"><li class="muted">{L(lang, "dir.guide_none")}</li></ul>')
                + f'<p><a class="btn" href="{esc(self.href("/brasov/evenimente", lang))}">{L(lang, "dir.guide_back")}</a></p>')
        title = tr(lang, "dir.guide_h")
        head = self._head(req, "/brasov/ghid", title, tr(lang, "dir.guide_meta"), robots="" if rows else "noindex, follow")
        return self._public(req, self._layout(req, title, body, head))

    def page_article(self, req, slug):
        self.ensure()
        art = self.store.article(slug=slug) if SLUG_RE.fullmatch(slug) else None
        if art is None or art["status"] != "published":
            raise ApiError(404, "not_found", "api.not_found")  # drafts and rejected articles are never public
        return self._public(req, self.render_article(req, art))

    @staticmethod
    def _date(iso, lang: str) -> str:
        if not iso:
            return ""
        loc = tz.to_local(_parse(iso))
        months = pages.MONTHS.get(lang, pages.MONTHS["ro"])
        return f"{loc.day} {months[loc.month - 1]} {loc.year}"

    def render_article(self, req, art: dict, *, preview: bool = False) -> str:
        lang = req.lang
        title, intro = art[f"title_{lang}"], art[f"intro_{lang}"]
        summary = art.get(f"summary_{lang}") or ""
        path = f"/brasov/ghid/{art['slug']}"
        srcs = sources_of(art)
        src_html = ", ".join(
            (f'<a href="{esc(h)}" rel="{EXT_REL}">{esc(n)}</a>' if h and urlsplit(h).scheme in ("http", "https")
             else esc(n)) for n, h in srcs)
        meta = []
        if art.get("published_at"):
            meta.append(L(lang, "dir.published", date=self._date(art["published_at"], lang)))
            if art.get("updated_at") and art["updated_at"][:10] > art["published_at"][:10]:
                meta.append(L(lang, "dir.updated", date=self._date(art["updated_at"], lang)))
        days: dict[str, list] = {}
        partner_items = []
        for it in art.get("items") or []:
            if it.get("kind") == "partner":      # partner products (facts) approved with the article
                partner_items.append(it)
                continue
            days.setdefault(it["local_date"], []).append(it)
        sections = []
        for d, its in sorted(days.items()):
            cards = []
            for it in its:
                if it["kind"] == "kv":
                    price = L(lang, "common.free") if not it.get("price_bani") else esc(pages.money(it["price_bani"], lang))
                    cards.append(
                        f'<li class="card xev" data-kind="kv"><h3>{esc(it["title"])}</h3>'
                        f'<p class="xev-meta"><time datetime="{esc(it["starts_at"])}">{esc(when_text(it, lang))}</time></p>'
                        + (f'<p>{esc(it.get("venue") or "")}</p>' if it.get("venue") else "")
                        + f'<p><strong>{price}</strong></p>'
                        f'<p><a class="btn primary small" href="{esc(self._local_path(it["url"]))}">{L(lang, "dir.guide_buy")}'
                        f'<span class="sr">: {esc(it["title"])}</span></a></p>'
                        f'<p class="xev-src">{L(lang, "dir.source", name=KV_SOURCE)}</p></li>')
                else:
                    cards.append(self.ext_card(it, lang))
            first = its[0]
            day_title = when_text({"starts_at": first["starts_at"], "all_day": 1}, lang)
            sections.append(f'<section class="guide-day"><h2>{esc(day_title)}</h2><ul class="guide-items">'
                            f'{"".join(cards)}</ul></section>')
        banner = f'<p class="card note" role="status">{L(lang, "dir.adm_preview_note")}</p>' if preview else ""
        intro_html = "".join(f'<p class="lead">{esc(p)}</p>' for p in intro.split("\n") if p.strip())
        summary_html = (f'<section class="dir-sec"><h2>{L(lang, "dir.guide_summary_h")}</h2><p>{esc(summary)}</p></section>'
                        if summary else "")
        sources_label = esc(tr(lang, "dir.sources", names="").strip())
        body = f"""
{banner}<article class="guide">
<h1>{esc(title)}</h1>
<p class="guide-meta">{" · ".join(meta)}{" · " if meta and src_html else ""}{sources_label} {src_html}</p>
{intro_html}
<p class="hint">{L(lang, 'dir.guide_check')}</p>
{"".join(sections)}
{self.partner_part(lambda p: p.article_section(partner_items, lang)) if partner_items else ""}
{summary_html}
<p><a class="btn" href="{esc(self.href('/brasov/evenimente', lang))}">{L(lang, 'dir.guide_back')}</a></p>
</article>
"""
        canonical = f"{self.base}{path}" + ("?lang=en" if lang == "en" else "")
        ld = _json_ld({
            "@context": "https://schema.org", "@type": "Article", "headline": title[:110],
            "description": clean_text(intro, 300), "inLanguage": lang, "mainEntityOfPage": canonical,
            "datePublished": art.get("published_at"), "dateModified": art.get("updated_at"),
            "author": {"@type": "Organization", "name": "KronVenue", "url": self.base + "/"},
            "publisher": {"@type": "Organization", "name": "KronVenue", "url": self.base + "/"},
            "about": {"@type": "City", "name": "Brașov"}}) if not preview else ""
        extra = (f'<meta property="article:published_time" content="{esc(art["published_at"])}">'
                 if art.get("published_at") else "")
        head = self._head(req, path, title, clean_text(intro, 160), og_type="article", ld=[ld] if ld else [],
                          extra=extra, robots="noindex, nofollow" if preview else "")
        return self._layout(req, title, body, head, noindex=False, page="guide")

    def _local_path(self, url: str) -> str:
        """An absolute URL on our own site -> its path (links to our event pages stay on the host being viewed)."""
        if url.startswith(self.base + "/"):
            return url[len(self.base):]
        return url if url.startswith("/e/") else "/"

    # ------------------------------------------------------------------ sitemap
    def sitemap(self, req):
        self.ensure()
        now = self.now()
        entries = [(f"{self.base}/brasov/evenimente", None)]
        published = self.store.articles("published")
        if published:
            entries.append((f"{self.base}/brasov/ghid", None))
        for a in published:
            entries.append((f"{self.base}/brasov/ghid/{a['slug']}", (a.get("updated_at") or "")[:10] or None))
        items = self.catalog.items(now, now + timedelta(days=90))
        seen = set()
        for it in items:
            slug = it.get("venue_slug")
            if slug and slug not in seen and SLUG_RE.fullmatch(slug):
                seen.add(slug)
                entries.append((f"{self.base}/brasov/locatii/{slug}", None))
        for it in items:
            if it["kind"] == "kv":
                entries.append((f"{self.base}/e/{it['id']}", (it.get("published_at") or "")[:10] or None))
        rows = "".join(f"<url><loc>{xml_escape(loc)}</loc>" + (f"<lastmod>{xml_escape(m)}</lastmod>" if m else "")
                       + "</url>" for loc, m in entries)
        xml = ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
               + rows + "</urlset>\n")
        return Response(200, xml.encode("utf-8"), "application/xml; charset=utf-8", [("Cache-Control", "public, max-age=600")])

    # ------------------------------------------------------------------ /bot
    def page_bot(self, req):
        self.ensure()
        lang = req.lang
        contact = (self.app.env.get("KRONVENUE_BOT_CONTACT") or "").strip()
        if EMAIL_RE.fullmatch(contact):
            contact_html = f'<a href="mailto:{esc(contact)}">{esc(contact)}</a>'
        else:
            contact_html = f"<strong>{L(lang, 'dir.bot_contact_missing')}</strong>"
        enabled = [s for s in self.store.sources() if s["enabled"]]
        rows = "".join(f'<li><a href="{esc(s["homepage"])}" rel="{EXT_REL}">{esc(s["name"])}</a></li>' for s in enabled)
        rules = "".join(f"<li>{L(lang, f'dir.bot_r{i}')}</li>" for i in range(1, 6))
        contact_line = esc(tr(lang, "dir.bot_contact", contact="\x00")).replace("\x00", contact_html)
        body = f"""
<h1>{L(lang, 'dir.bot_h')}</h1>
<p class="lead">{L(lang, 'dir.bot_p1')}</p>
<p>{L(lang, 'dir.bot_ua')}</p>
<pre class="card mono dir-pre">{esc(user_agent(self.base))}</pre>
<section aria-labelledby="bot-rules"><h2 id="bot-rules">{L(lang, 'dir.bot_rules_h')}</h2><ul class="plain">{rules}</ul></section>
<section aria-labelledby="bot-out"><h2 id="bot-out">{L(lang, 'dir.bot_optout_h')}</h2>
<p>{L(lang, 'dir.bot_optout_p')}</p>
<pre class="card mono dir-pre">User-agent: {BOT_TOKEN}
Disallow: /</pre>
<p>{contact_line}</p>
</section>
<section aria-labelledby="bot-list"><h2 id="bot-list">{L(lang, 'dir.bot_list_h')}</h2>
{f'<ul class="plain">{rows}</ul>' if rows else f'<p class="muted">{L(lang, "dir.bot_list_none")}</p>'}
</section>
"""
        title = tr(lang, "dir.bot_title")
        head = self._head(req, "/bot", title, tr(lang, "dir.bot_p1"))
        return self._public(req, self._layout(req, title, body, head, page="bot"))

    # ------------------------------------------------------------------ editor: authentication (admin_auth)
    def gate(self):
        return admin_auth.gate(self.app)

    def _key(self) -> bytes:
        master = getattr(self.app.engine, "_master", None)
        if not isinstance(master, (bytes, bytearray)) or not master:
            raise RuntimeError("the engine has no master secret")
        return hmac.new(bytes(master), SESSION_TAG, hashlib.sha256).digest()

    def _env_mark(self) -> str:
        """A short hash of the legacy env token: a session made with it ends when the variable changes."""
        t = (self.app.env.get(admin_auth.ENV_TOKEN) or "").strip()
        return hashlib.sha256(t.encode("utf-8")).hexdigest()[:16] if len(t) >= MIN_TOKEN else ""

    def _sig(self, exp: str, kind: str, tid: str) -> str:
        mark = self._env_mark() if kind == "e" else ""
        return hmac.new(self._key(), f"session|{exp}|{kind}|{tid}|{mark}".encode(), hashlib.sha256).hexdigest()

    def _session_value(self, who: Caller) -> str:
        exp = str(int(self.app.engine.clock()) + SESSION_SECONDS)
        kind, tid = ("t", who.token_id) if who.token_id else ("e", "-")
        return f"{exp}.{kind}.{tid}.{self._sig(exp, kind, tid)}"

    def session_caller(self, req) -> Caller | None:
        """The editor behind a valid, unexpired session cookie whose token is still live and has content:write."""
        raw = req.cookies.get(ADMIN_COOKIE, "")
        if not raw or len(raw) > 200 or raw.count(".") != 3:
            return None
        exp, kind, tid, sig = raw.split(".")
        if not exp.isdigit() or int(exp) < self.app.engine.clock() or kind not in ("t", "e"):
            return None
        if kind == "e" and (tid != "-" or not self._env_mark()):
            return None
        if not hmac.compare_digest(self._sig(exp, kind, tid).encode(), sig.encode()):
            return None
        g = self.gate()
        if kind == "e":
            return Caller("env-token", "superuser", frozenset(admin_auth.SCOPES), ip_hash=g.ip_hash(req.ip))
        who = g.session_caller(req, tid)
        return who if who is not None and who.can(EDITOR_SCOPE) else None

    def _csrf(self, raw_session: str) -> str:
        return hmac.new(self._key(), f"csrf|{raw_session}".encode(), hashlib.sha256).hexdigest()[:40]

    def csrf_for(self, req) -> str:
        raw = req.cookies.get(ADMIN_COOKIE, "")
        return self._csrf(raw) if raw and self.session_caller(req) is not None else ""

    def editor(self, req) -> tuple[Caller | None, str]:
        """(caller, '') for a valid session or `Authorization: Bearer <token>` (scripts) with content:write;
        (None, 'login') without a valid one; (None, 'scope') for a valid token without the scope. Failed bearer tokens
        count toward the per-IP limits (this page's and admin_auth's); 429 once a limit is reached."""
        who = self.session_caller(req)
        if who is not None:
            return who, ""
        auth = req.headers.get("authorization", "")
        if auth[:7].lower() != "bearer ":
            return None, "login"
        self.rl["admin_fail"].check(req.ip)
        try:
            return self.gate().require(req, EDITOR_SCOPE), ""
        except ApiError as e:
            if e.status == 401:
                self.rl["admin_fail"].add(req.ip)
                return None, "login"
            if e.status == 403:
                return None, "scope"
            raise

    def refused(self, req, problem: str, next_path: str = "/admin/articles") -> Response:
        if problem == "scope":
            return self._admin_page(req, f'<h1>{L(req.lang, "dir.adm_title")}</h1>'
                                         f'<p class="card note" role="alert">{L(req.lang, "dir.adm_scope")}</p>', status=403)
        return self._admin_page(req, self._login_form(req, next_path=next_path), status=401)

    def post_guard(self, req, next_path: str = "/admin/articles"):
        """Every editor POST: rate limit, same origin, a session or a bearer token, the form, the CSRF value (session
        only). Returns (caller, form) or a Response to send instead."""
        self.rl["admin_post"].check(req.ip)
        self.rl["admin_post"].add(req.ip)
        if not self._same_origin(req):
            raise ApiError(403, "forbidden", "api.forbidden")
        who = self.session_caller(req)
        by_cookie = who is not None
        if who is None:
            who, problem = self.editor(req)
            if who is None:
                return self.refused(req, problem, next_path)
        form = self._form(req)
        if by_cookie and not hmac.compare_digest(form.get("csrf", "").encode(),
                                                 self._csrf(req.cookies.get(ADMIN_COOKIE, "")).encode()):
            return self._admin_page(req, f'<p class="error" role="alert">{L(req.lang, "dir.adm_csrf")}</p>', status=403)
        return who, form

    def _form(self, req) -> dict:
        ctype = req.headers.get("content-type", "").split(";")[0].strip().lower()
        if ctype != "application/x-www-form-urlencoded":
            raise ApiError(415, "unsupported_media_type", "api.unsupported")
        try:
            data = parse_qs(req.body().decode("utf-8"), max_num_fields=10, keep_blank_values=True)
        except (UnicodeDecodeError, ValueError):
            raise ApiError(400, "bad_input", "api.bad_input") from None
        return {k: v[0][:512] for k, v in data.items() if v}

    def _same_origin(self, req) -> bool:
        """Refuse a form posted from another site. Browsers say so in Sec-Fetch-Site; the Origin header is checked when
        it names a real origin (this site sends Referrer-Policy: no-referrer, so its own forms post `Origin: null`).
        The real protections stay the SameSite=Strict cookie and the CSRF value."""
        site = (req.headers.get("sec-fetch-site") or "").lower()
        if site and site not in ("same-origin", "none"):
            return False
        origin = (req.headers.get("origin") or "").strip()
        if not origin or origin == "null":
            return True
        host = (req.headers.get("host") or "").lower()
        return (urlsplit(origin).netloc or "").lower() in (host, urlsplit(self.base).netloc.lower())

    def _admin_page(self, req, body: str, status: int = 200) -> Response:
        markup = pages.layout(req.lang, tr(req.lang, "dir.adm_title"), f'<div class="dir-admin">{body}</div>',
                              page="admin", styles=("directory.css",), noindex=True)
        return self.app.page(req, markup, private=True, status=status)

    def _redirect(self, location: str, cookie: str | None = None) -> Response:
        headers = [("Location", location), ("Cache-Control", "no-store")]
        if cookie is not None:
            headers.append(("Set-Cookie", cookie))
        return Response(303, b"", "text/plain; charset=utf-8", headers)

    def _cookie(self, value: str, max_age: int) -> str:
        secure = "; Secure" if self.base.startswith("https://") else ""
        return f"{ADMIN_COOKIE}={value}; Path=/admin; Max-Age={max_age}; HttpOnly; SameSite=Strict{secure}"

    def _login_form(self, req, error: str = "", next_path: str = "/admin/articles") -> str:
        lang = req.lang
        err = f'<p class="error" role="alert">{esc(error)}</p>' if error else '<p class="error" role="alert"></p>'
        nxt = next_path if next_path in NEXT_PATHS else "/admin/articles"
        return (f'<h1>{L(lang, "dir.adm_title")}</h1><section class="card" aria-labelledby="adm-login">'
                f'<h2 id="adm-login">{L(lang, "dir.adm_login_h")}</h2>'
                f'<form method="post" action="/admin/login"><input type="hidden" name="next" value="{esc(nxt)}">'
                f'<div class="field"><label for="adm-token">{L(lang, "dir.adm_token")}</label>'
                f'<input id="adm-token" name="token" type="password" autocomplete="current-password" maxlength="512" required'
                f' aria-describedby="adm-token-hint"><p class="hint" id="adm-token-hint">{L(lang, "dir.adm_token_hint")}</p></div>'
                f'{err}<button class="btn primary" type="submit">{L(lang, "dir.adm_login")}</button></form></section>')

    def admin_nav(self, lang: str) -> str:
        return (f'<nav class="dir-adm-nav" aria-label="{L(lang, "dir.adm_nav")}"><a href="/admin/articles">'
                f'{L(lang, "dir.adm_nav_articles")}</a> · <a href="/admin/partners">{L(lang, "dir.adm_nav_partners")}</a>'
                f' · <a href="/admin">{L(lang, "dir.adm_nav_admin")}</a></nav>')

    # ------------------------------------------------------------------ editor: pages and actions
    def admin_login(self, req):
        self.rl["admin_fail"].check(req.ip)
        if not self._same_origin(req):
            raise ApiError(403, "forbidden", "api.forbidden")
        form = self._form(req)
        nxt = form.get("next") if form.get("next") in NEXT_PATHS else "/admin/articles"
        g = self.gate()
        try:
            who = g.require_token(req, form.get("token", ""), EDITOR_SCOPE)
        except ApiError as e:
            if e.status == 401:
                self.rl["admin_fail"].add(req.ip)
                return self._admin_page(req, self._login_form(req, tr(req.lang, "dir.adm_bad"), nxt), status=401)
            if e.status == 403:
                return self.refused(req, "scope")
            raise
        g.audit(who, "editor.login", None, {"page": nxt})
        return self._redirect(nxt, self._cookie(self._session_value(who), SESSION_SECONDS))

    def admin_logout(self, req):
        return self._redirect("/admin/articles", self._cookie("", 0))

    def admin_list(self, req):
        self.ensure()
        who, problem = self.editor(req)
        if who is None:
            return self.refused(req, problem)
        lang = req.lang
        csrf = self.csrf_for(req)
        groups = {"draft": [], "published": [], "rejected": []}
        for a in self.store.articles():
            groups.setdefault(a["status"], []).append(a)

        def card(a):
            aid = esc(a["id"])
            badge = {"draft": ("pill draft", "dir.adm_draft"), "published": ("pill published", "dir.adm_pub"),
                     "rejected": ("pill cancelled", "dir.adm_rej")}[a["status"]]
            ai = (f'<p class="msg warn">{L(lang, "dir.adm_ai")}</p>' if a["intro_source"] == "ai"
                  else f'<p class="muted">{L(lang, "dir.adm_tpl")}</p>')
            hidden = f'<input type="hidden" name="csrf" value="{esc(csrf)}">'
            actions = [f'<a class="btn small" href="/admin/articles/{aid}">{L(lang, "dir.adm_preview")}</a>']
            if a["status"] == "draft":
                actions.append(
                    f'<form class="inline" method="post" action="/admin/articles/{aid}/approve">{hidden}'
                    f'<div class="field"><label for="ed-{aid}">{L(lang, "dir.adm_editor")}</label>'
                    f'<input id="ed-{aid}" name="editor" type="text" maxlength="80" autocomplete="name"></div>'
                    f'<button class="btn primary small" type="submit">{L(lang, "dir.adm_approve")}</button></form>')
                actions.append(f'<form class="inline" method="post" action="/admin/articles/{aid}/reject">{hidden}'
                               f'<button class="btn small" type="submit">{L(lang, "dir.adm_reject")}</button></form>')
            elif a["status"] == "published":
                actions.append(f'<a class="btn small" href="/brasov/ghid/{esc(a["slug"])}">/brasov/ghid/{esc(a["slug"])}</a>')
                actions.append(f'<form class="inline" method="post" action="/admin/articles/{aid}/unpublish">{hidden}'
                               f'<button class="btn small" type="submit">{L(lang, "dir.adm_unpublish")}</button></form>')
            n_events = sum(1 for i in a["items"] if i.get("kind") != "partner")
            return (f'<li class="card"><h3>{esc(a["title_" + lang])} <span class="{badge[0]}">{L(lang, badge[1])}</span></h3>'
                    f'<p class="muted">{L(lang, "dir.adm_period", p=a["period_key"])} · {L(lang, "dir.adm_items", n=n_events)}'
                    f' · {esc(a["updated_at"])}</p>{ai}<div class="actions">{"".join(actions)}</div></li>')

        def group(key, h):
            items = groups.get(key) or []
            inner = "".join(card(a) for a in items) or f'<li class="muted">{L(lang, "dir.adm_none")}</li>'
            return f'<section class="dir-sec"><h2>{L(lang, h)}</h2><ul class="list">{inner}</ul></section>'

        src_rows = "".join(
            f'<tr><td>{esc(s["name"])}</td><td>{L(lang, "dir.yes" if s["enabled"] else "dir.no")}</td>'
            f'<td>{esc(s["last_run"] or "")}</td><td>{esc(s["last_status"] or s["verdict"] or "")}</td></tr>'
            for s in self.store.sources())
        done = f'<p class="msg ok" role="status">{L(lang, "dir.adm_done")}</p>' if req.query.get("done") == "1" else ""
        body = f"""
<h1>{L(lang, 'dir.adm_title')}</h1>
{self.admin_nav(lang)}
{done}
<section class="card note" aria-labelledby="adm-policy"><h2 id="adm-policy">{L(lang, 'dir.adm_policy_h')}</h2>
<p>{L(lang, 'dir.adm_policy')}</p><p class="hint">{L(lang, 'dir.adm_cli')}</p></section>
{group('draft', 'dir.adm_drafts_h')}{group('published', 'dir.adm_published_h')}{group('rejected', 'dir.adm_rejected_h')}
<section class="dir-sec"><h2>{L(lang, 'dir.adm_sources_h')}</h2><div class="table-wrap"><table>
<thead><tr><th>{L(lang, 'dir.adm_src')}</th><th>{L(lang, 'dir.adm_src_on')}</th><th>{L(lang, 'dir.adm_src_last')}</th><th>{L(lang, 'dir.adm_src_status')}</th></tr></thead>
<tbody>{src_rows}</tbody></table></div></section>
<form method="post" action="/admin/logout"><button class="btn small" type="submit">{L(lang, 'dir.adm_logout')}</button></form>
"""
        return self._admin_page(req, body)

    def admin_preview(self, req, article_id):
        self.ensure()
        who, problem = self.editor(req)
        if who is None:
            return self.refused(req, problem)
        art = self.store.article(id=article_id) if ID_RE.fullmatch(article_id) else None
        if art is None:
            raise ApiError(404, "not_found", "api.not_found")
        return self.app.page(req, self.render_article(req, art, preview=True), private=True)

    def admin_action(self, req, article_id, action):
        guard = self.post_guard(req)
        if isinstance(guard, Response):
            return guard
        who, form = guard
        if not ID_RE.fullmatch(article_id) or self.store.article(id=article_id) is None:
            raise ApiError(404, "not_found", "api.not_found")
        status = {"approve": "published", "unpublish": "draft", "reject": "rejected"}[action]
        editor = clean_text(form.get("editor", ""), 80) or "editor"
        self.store.set_article_status(article_id, status, editor)
        self.gate().audit(who, f"article.{action}", article_id, {"status": status})
        log.info("article %s -> %s", article_id, status)
        return self._redirect("/admin/articles?done=1")


# --------------------------------------------------------------------------- routes

def routes(app):
    web = DirectoryWeb(app)
    app.ext_directory = web
    slug = r"([a-z0-9][a-z0-9-]{0,79})"
    aid = r"([0-9a-f-]{36})"
    return [
        ("GET", r"/brasov/evenimente/?", web.page_events),
        ("GET", rf"/brasov/locatii/{slug}", web.page_venue),
        ("GET", r"/brasov/ghid/?", web.page_guide_index),
        ("GET", rf"/brasov/ghid/{slug}", web.page_article),
        ("GET", r"/brasov/sitemap\.xml", web.sitemap),
        ("GET", r"/bot", web.page_bot),
        ("GET", r"/admin/articles", web.admin_list),
        ("GET", rf"/admin/articles/{aid}", web.admin_preview),
        ("POST", r"/admin/login", web.admin_login),
        ("POST", r"/admin/logout", web.admin_logout),
        ("POST", rf"/admin/articles/{aid}/approve", lambda req, a: web.admin_action(req, a, "approve")),
        ("POST", rf"/admin/articles/{aid}/unpublish", lambda req, a: web.admin_action(req, a, "unpublish")),
        ("POST", rf"/admin/articles/{aid}/reject", lambda req, a: web.admin_action(req, a, "reject")),
    ]
