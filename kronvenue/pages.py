"""Server-rendered HTML for KronVenue (string templates, standard library only).

Rules kept here:
- Every dynamic value goes through `esc()` (html.escape, quote=True) before it enters markup.
- All visible text comes from kronvenue.i18n (Romanian and English); nothing is hard-coded.
- No inline scripts and no style attributes (the CSP allows only 'self' and cdnjs scripts).
- Invite tokens and door codes are never rendered here; the browser scripts handle them from
  the one-time API response (or the URL the visitor already holds).
- Pricing numbers come from kronvenue.pricing; rules are not duplicated.
"""
from __future__ import annotations

import html
import json
import re
from datetime import datetime, timedelta, timezone

from . import accounting, buyer, i18n, legal, pricing  # noqa: F401  (buyer and accounting register texts used below)
from . import whitelabel_text  # noqa: F401  (registers the wl.* texts: the dashboard links to the site settings page)
from .i18n import MONTHS, tr

QR_LIB_URL = "https://cdnjs.cloudflare.com/ajax/libs/qrcode-generator/1.4.4/qrcode.min.js"


def esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def L(lang: str, key: str, **kw) -> str:
    """Escaped text from the shared strings table."""
    return esc(tr(lang, key, **kw))


def money(bani: int, lang: str = "ro") -> str:
    """'30,00 RON' in Romanian, '30.00 RON' in English."""
    sign = "-" if bani < 0 else ""
    whole, frac = divmod(abs(int(bani)), 100)
    grouped = f"{whole:,}".replace(",", "." if lang == "ro" else ",")
    return f"{sign}{grouped}{',' if lang == 'ro' else '.'}{frac:02d} RON"


def _pct(bps: int, lang: str) -> str:
    whole, rem = divmod(bps, 100)
    txt = str(whole) if rem == 0 else f"{whole}.{rem:02d}".rstrip("0")
    return txt.replace(".", ",") if lang == "ro" else txt


def _last_sunday(year: int, month: int) -> datetime:
    d = datetime(year, month, 31, 1, 0, tzinfo=timezone.utc)
    return d - timedelta(days=(d.weekday() + 1) % 7)


def ro_local(dt: datetime) -> datetime:
    """UTC -> Romania wall time (EET/EEST by the EU rule), without needing tzdata."""
    dt = dt.astimezone(timezone.utc)
    summer = _last_sunday(dt.year, 3) <= dt < _last_sunday(dt.year, 10)
    return (dt + timedelta(hours=3 if summer else 2)).replace(tzinfo=None)


def fmt_when(iso: str, lang: str = "ro") -> str:
    try:
        loc = ro_local(datetime.fromisoformat(str(iso)))
    except ValueError:
        return ""
    return f"{loc.day} {MONTHS.get(lang, MONTHS['ro'])[loc.month - 1]} {loc.year}, {loc:%H:%M}"


# --------------------------------------------------------------------------- layout

# The venue menu of the header: (group heading, ((href or None for a hint, label key, second-line key), ...)).
# Every page has it in the markup, `hidden`; common.js shows it only while the tab holds a venue key (sessionStorage) and
# then hides the three direct venue links of the nav (VENUE_DIRECT), so the header fits at 320px. Visitors without a key
# (and without JavaScript) get exactly the old header, markup included.
VENUE_MENU = (
    ("nav.vm_manage", (("/dashboard", "nav.vm_dashboard", "nav.vm_dashboard_sub"),
                       ("/settings", "nav.vm_settings", "nav.vm_settings_sub"),
                       ("/site", "nav.vm_site", "nav.vm_site_sub"),
                       ("/prices", "nav.vm_prices", "nav.vm_prices_sub"),
                       ("/members", "nav.vm_members", "nav.vm_members_sub"),
                       (None, "nav.vm_hall", "nav.vm_hall_hint"))),
    ("nav.vm_devices", (("/scan/", "nav.vm_scan", "nav.vm_scan_sub"),
                        ("/door", "nav.vm_pos", "nav.vm_pos_sub"),
                        ("/station/", "nav.vm_station", "nav.vm_station_sub"))),
    ("nav.vm_public", (("/brasov/evenimente", "nav.vm_guide", "nav.vm_guide_sub"),)),
)


def venue_menu(lang: str) -> str:
    """A disclosure (button with aria-expanded + panel), driven by common.js: Escape and a click or focus outside close it."""
    groups = []
    for i, (head, items) in enumerate(VENUE_MENU, 1):
        rows = []
        for href, label, sub in items:
            inner = f'<span class="vm-label">{L(lang, label)}</span><span class="vm-sub">{L(lang, sub)}</span>'
            rows.append(f'<li class="vm-hint">{inner}</li>' if href is None else f'<li><a href="{esc(href)}">{inner}</a></li>')
        groups.append(f'<p class="vm-h" id="vm-h{i}">{L(lang, head)}</p><ul aria-labelledby="vm-h{i}">{"".join(rows)}</ul>')
    return (f'<div class="vmenu" id="venue-menu" hidden>'
            f'<button type="button" class="vmenu-btn" id="venue-menu-btn" aria-expanded="false" aria-controls="venue-menu-panel">'
            f'{L(lang, "nav.vm_button")}<span class="vm-caret" aria-hidden="true"></span></button>'
            f'<div class="vmenu-panel" id="venue-menu-panel" hidden>{"".join(groups)}</div></div>')


def layout(lang: str, title: str, body: str, *, scripts=(), ext_scripts=(), noindex: bool = False,
           page: str = "", styles=(), head: str = "", brand: dict | None = None) -> str:
    """`title` is raw text (escaped here once). `styles` are extra stylesheets from /static/ (seatmap.css).
    `head` is ready-made markup for the head (Open Graph tags from ext_posters; its values are escaped by the caller).
    `brand` (ext_sites, a venue with an active Brand plan): its stylesheet, header mark, footer, name and colour replace
    the KronVenue ones; 'header' and 'footer' are markup escaped by ext_sites."""
    other = "en" if lang == "ro" else "ro"
    robots = '<meta name="robots" content="noindex, nofollow">' if noindex else ""
    if head:
        robots = f"{robots}\n{head}" if robots else head
    extra_css = "".join(f'\n<link rel="stylesheet" href="/static/{esc(s)}">' for s in styles)
    b = brand or {}
    if b.get("css"):
        extra_css += f'\n<link rel="stylesheet" href="{esc(b["css"])}">'
    icon = f'href="{esc(b["icon"])}"' if b.get("icon") else 'href="/scan/icon.svg" type="image/svg+xml"'
    mark = b.get("header") or '<a class="brand" href="/"><span class="dot" aria-hidden="true"></span>KronVenue</a>'
    footer = b.get("footer") or L(lang, "footer.text")
    ext = "".join(f'<script src="{esc(u)}" crossorigin="anonymous" referrerpolicy="no-referrer"></script>'
                  for u in ext_scripts)
    own = "".join(f'<script src="/static/{esc(s)}" defer></script>' for s in ("i18n.js", "common.js", *scripts))
    return f"""<!doctype html>
<html lang="{esc(lang)}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="light dark">
<meta name="theme-color" content="{esc(b.get('theme_color') or '#211a14')}">
<title>{esc(title)} - {esc(b.get('name') or 'KronVenue')}</title>
{robots}
<link rel="icon" {icon}>
<link rel="stylesheet" href="/static/app.css">{extra_css}
</head>
<body data-page="{esc(page)}"{' data-brand="venue"' if brand else ''}>
<a class="skip" href="#main">{L(lang, 'a11y.skip')}</a>
<header class="site">
  <div class="wrap bar">
    {mark}
    <nav aria-label="{L(lang, 'nav.aria')}">
      <a href="/start">{L(lang, 'nav.start')}</a>
      <a href="/dashboard">{L(lang, 'nav.dash')}</a>
      <a href="/settings">{L(lang, 'ui.nav_settings')}</a>
      <a href="/scan/">{L(lang, 'nav.scan')}</a>
      {venue_menu(lang)}
      <button type="button" id="theme-toggle" class="theme" hidden aria-pressed="false" aria-label="{L(lang, 'ui.theme')}"><span aria-hidden="true"></span></button>
      <a id="lang-toggle" class="lang" href="?lang={esc(other)}" data-lang="{esc(other)}" hreflang="{esc(other)}" lang="{esc(other)}" aria-label="{L(lang, 'lang.switch_label')}">{L(lang, 'lang.switch')}</a>
    </nav>
  </div>
</header>
<main id="main" class="wrap" tabindex="-1">
{body}
</main>
<footer class="site"><div class="wrap">{footer}{legal.footer_html(lang)}</div></footer>
{ext}{own}
</body>
</html>
"""


def error_page(lang: str, status: int, message: str | None = None) -> str:
    h = tr(lang, {404: "error.404_h", 410: "error.410_h"}.get(status, "error.h"))
    if message:
        msg = message
    elif status == 404:
        msg = tr(lang, "error.404")
    elif status == 405:
        msg = tr(lang, "error.405")
    else:
        msg = tr(lang, "error.500")
    body = (f'<section class="card center"><h1>{esc(h)}</h1><p>{esc(msg)}</p>'
            f'<p><a class="btn" href="/">{L(lang, "error.home")}</a></p></section>')
    return layout(lang, h, body, noindex=True, page="error")


# --------------------------------------------------------------------------- landing

def date_block(lang: str, iso) -> str:
    """Decorative calendar block: weekday, big day number, month (Romania wall time). Empty when the date is unusable.
    It is aria-hidden: the full date is always printed next to it."""
    try:
        loc = ro_local(datetime.fromisoformat(str(iso)))
    except ValueError:
        return ""
    return (f'<time class="date-block" datetime="{esc(iso)}" aria-hidden="true">'
            f'<span class="wd">{L(lang, f"ui.wd_{loc.weekday()}")}</span><b class="d">{loc.day}</b>'
            f'<span class="m">{L(lang, f"ui.mon_{loc.month}")}</span></time>')


def _event_card(lang: str, ev: dict) -> str:
    price = L(lang, "common.free") if not ev.get("price_bani") else esc(money(ev["price_bani"], lang))
    v = ev.get("venue") or {}
    place = ", ".join(x for x in (v.get("name"), v.get("city")) if x)
    poster = ev.get("poster")  # {'url', 'width', 'height'} from ext_posters: a banner on the card, the stub stays as it was
    img = (f'<img class="ev-img" src="{esc(poster["url"])}" width="{int(poster["width"])}" height="{int(poster["height"])}" '
           f'alt="" loading="lazy" decoding="async">') if poster else ""
    return (f'<li class="card ev{" has-img" if poster else ""}">{img}{date_block(lang, ev["starts_at"])}'
            f'<a class="ev-title" href="/e/{esc(ev["id"])}">{esc(ev["title"])}</a>'
            f'<span class="muted">{esc(fmt_when(ev["starts_at"], lang))}</span>'
            f'<span class="muted">{esc(place)}</span><strong>{price}</strong></li>')


def landing(lang: str, events: list[dict]) -> str:
    bands = pricing.BANDS
    flat_line = (L(lang, "home.price_flat", small=money(pricing.FLAT_FEE_SMALL_BANI, lang),
                   big=money(pricing.FLAT_FEE_BIG_BANI, lang), big_min=pricing.BIG_EVENT_MIN_CAPACITY)
                 if pricing.has_flat_fee() else L(lang, "home.price_noflat"))
    comm_line = (L(lang, "home.price_comm_one", pct=_pct(bands[0].bps, lang), min=money(bands[0].min_bani, lang))
                 if len(bands) == 1 else
                 L(lang, "home.price_comm", hi=_pct(bands[0].bps, lang), lo=_pct(bands[-1].bps, lang)))
    price_lines = [
        L(lang, "home.price_free", n=pricing.FREE_EVENTS, m=pricing.FREE_EVENT_MAX_TICKETS),
        L(lang, "home.price_free_entry", n=pricing.FREE_EVENTS),
        flat_line,
        comm_line,
        L(lang, "home.price_buyer", bps=_pct(pricing.BUYER_FEE_BPS, lang),
          fixed=money(pricing.BUYER_FEE_FIXED_BANI, lang)),
    ]
    items = ("".join(_event_card(lang, e) for e in events[:12])
             or f'<li class="muted">{L(lang, "home.upcoming_none")}</li>')
    body = f"""
<section class="hero">
  <h1>{L(lang, 'home.hero_h')}</h1>
  <p class="lead">{L(lang, 'home.hero_p')}</p>
  <p><a class="btn primary big" href="/start">{L(lang, 'home.cta_start')}</a>
     <a class="btn big" href="/dashboard">{L(lang, 'home.cta_dash')}</a></p>
</section>
<section aria-labelledby="how-h">
  <h2 id="how-h">{L(lang, 'home.how_h')}</h2>
  <div class="grid3">
    <div class="card"><h3>{L(lang, 'home.how1_h')}</h3><p>{L(lang, 'home.how1_p')}</p></div>
    <div class="card"><h3>{L(lang, 'home.how2_h')}</h3><p>{L(lang, 'home.how2_p')}</p></div>
    <div class="card"><h3>{L(lang, 'home.how3_h')}</h3><p>{L(lang, 'home.how3_p')}</p></div>
  </div>
</section>
<section aria-labelledby="price-h">
  <h2 id="price-h">{L(lang, 'home.price_h')}</h2>
  <ul class="plain">{''.join(f'<li>{x}</li>' for x in price_lines)}</ul>
</section>
<section aria-labelledby="up-h">
  <h2 id="up-h">{L(lang, 'home.upcoming_h')}</h2>
  <ul class="list">{items}</ul>
</section>
"""
    return layout(lang, tr(lang, "home.title"), body, page="landing")


# --------------------------------------------------------------------------- onboarding wizard

def _field(lang: str, fid: str, label_key: str, *, type_: str = "text", hint_key: str = "",
           extra: str = "", wrap_attrs: str = "", after: str = "", desc_extra: str = "") -> str:
    """`after`: markup placed under the message (the email typo suggestion); `desc_extra`: its id, added to aria-describedby."""
    hint = f'<p class="hint" id="{fid}-hint">{L(lang, hint_key)}</p>' if hint_key else ""
    desc = f"{fid}-hint {fid}-msg" if hint_key else f"{fid}-msg"
    if desc_extra:
        desc += f" {desc_extra}"
    return (f'<div class="field"{wrap_attrs}><label for="{fid}">{L(lang, label_key)}</label>'
            f'<input id="{fid}" name="{fid}" type="{type_}" aria-describedby="{desc}" {extra}>'
            f'{hint}<p class="msg" id="{fid}-msg" role="status"></p>{after}</div>')


def start_page(lang: str, payout: str = "iban") -> str:
    """The onboarding wizard. `payout` is "stripe" when the server takes cards through Stripe Connect (step 2 then sends
    the venue to Stripe's sign-up instead of asking for an IBAN)."""
    if payout == "stripe":
        step2 = f"""<p>{L(lang, 'wiz.stripe_p')}</p>
  <p class="muted" id="stripe-state" role="status"></p>
  <p class="error" id="err2" role="alert"></p>
  <button class="btn primary big" type="button" id="stripe-go">{L(lang, 'wiz.stripe_btn')}</button>
  <button class="btn" type="button" id="stripe-check" hidden>{L(lang, 'wiz.stripe_check')}</button>"""
    else:
        step2 = f"""<form id="f-payout" novalidate>
    {_field(lang, 'iban', 'wiz.f_iban', hint_key='wiz.f_iban_hint', extra='autocapitalize="characters" autocomplete="off" maxlength="42" required')}
    <p class="error" id="err2" role="alert"></p>
    <button class="btn primary big" type="submit">{L(lang, 'wiz.next')}</button>
  </form>"""
    steps = "".join(
        f'<li data-step="{i}"><span class="n">{i}</span> {L(lang, k)}</li>'
        for i, k in ((1, "wiz.s1"), (2, "wiz.s2"), (3, "wiz.s3"), (4, "wiz.s4")))
    s1 = "".join([
        _field(lang, "owner_email", "wiz.f_email", type_="email", extra='autocomplete="email" maxlength="254" required',
               wrap_attrs=' id="owner-wrap"'),
        _field(lang, "name", "wiz.f_name", extra='autocomplete="organization" maxlength="200" required'),
        _field(lang, "address", "wiz.f_address", extra='autocomplete="street-address" maxlength="300" required'),
        _field(lang, "city", "wiz.f_city", extra='autocomplete="address-level2" maxlength="100" required'),
        _field(lang, "capacity", "wiz.f_capacity", type_="number",
               extra='inputmode="numeric" min="1" max="5000" step="1" required'),
        _field(lang, "company_tax_id", "wiz.f_tax", hint_key="wiz.f_tax_hint",
               extra='autocapitalize="characters" maxlength="32" required'),
    ])
    s4 = "".join([
        _field(lang, "title", "wiz.f_title", extra='maxlength="200" required'),
        _field(lang, "starts_at", "wiz.f_when", type_="datetime-local", hint_key="buyer.date_hint", extra="required"),
        _field(lang, "ev_capacity", "wiz.f_count", type_="number",
               extra='inputmode="numeric" min="1" max="5000" step="1" required'),
        _field(lang, "price", "wiz.f_price", hint_key="wiz.f_price_hint", extra='inputmode="decimal" value="30" required'),
    ])
    body = f"""
<h1>{L(lang, 'wiz.title')}</h1>
<div id="wizard" data-free-events="{pricing.FREE_EVENTS}" data-free-max="{pricing.FREE_EVENT_MAX_TICKETS}" data-payout="{payout}">
<ol class="steps" aria-label="{L(lang, 'wiz.progress')}">{steps}</ol>

<section id="keybox" class="card note" hidden aria-labelledby="keybox-h">
  <h2 id="keybox-h">{L(lang, 'wiz.key_h')}</h2>
  <p>{L(lang, 'wiz.key_p')}</p>
  <p><output id="keyval" class="mono"></output></p>
  <button type="button" class="btn" id="keycopy">{L(lang, 'common.copy')}</button>
</section>

<section id="step1" class="card" data-step="1" aria-labelledby="s1-h">
  <h2 id="s1-h" tabindex="-1">{L(lang, 'wiz.s1_h')}</h2>
  <p class="muted">{L(lang, 'wiz.s1_p')}</p>
  <form id="f-profile" novalidate data-contract-version="{esc(legal.version('contract-local'))}">
    {s1}
    <div class="field check" id="contract-wrap"><input id="contract_ack" type="checkbox" required>
      <label for="contract_ack">{legal.wizard_ack(lang)}</label></div>
    <p class="msg" id="contract_ack-msg" role="status"></p>
    <p class="error" id="err1" role="alert"></p>
    <button class="btn primary big" type="submit">{L(lang, 'wiz.next')}</button>
  </form>
  <details class="resume">
    <summary>{L(lang, 'wiz.have_key')}</summary>
    <form id="f-key" novalidate>
      {_field(lang, 'existing_key', 'dash.key_l', type_='password', extra='autocomplete="off" maxlength="256"')}
      <button class="btn" type="submit">{L(lang, 'wiz.use_key')}</button>
    </form>
  </details>
</section>

<section id="step2" class="card" data-step="2" aria-labelledby="s2-h" hidden>
  <h2 id="s2-h" tabindex="-1">{L(lang, 'wiz.s2_stripe_h' if payout == 'stripe' else 'wiz.s2_h')}</h2>
  {step2}
</section>

<dialog id="welcome" aria-labelledby="welcome-h">
  <h2 id="welcome-h">{L(lang, 'wiz.welcome_h')}</h2>
  <p>{L(lang, 'wiz.welcome_p', n=pricing.FREE_EVENTS, m=pricing.FREE_EVENT_MAX_TICKETS)}</p>
  <button type="button" class="btn primary big" id="welcome-ok">{L(lang, 'wiz.welcome_btn')}</button>
</dialog>

<section id="step4" class="card" data-step="4" aria-labelledby="s4-h" hidden>
  <h2 id="s4-h" tabindex="-1">{L(lang, 'wiz.s4')}</h2>
  <form id="f-event" novalidate>
    {s4}
    <div class="field check">
      <input id="private" name="private" type="checkbox" aria-describedby="private-hint">
      <label for="private">{L(lang, 'wiz.f_private')}</label>
      <p class="hint" id="private-hint">{L(lang, 'wiz.f_private_hint')}</p>
    </div>
    <div class="field check">
      <input id="require_phone" name="require_phone" type="checkbox" checked aria-describedby="require_phone-hint">
      <label for="require_phone">{L(lang, 'buyer.f_require_phone')}</label>
      <p class="hint" id="require_phone-hint">{L(lang, 'buyer.f_require_phone_hint')}</p>
    </div>
    <p class="error" id="err4" role="alert"></p>
    <button class="btn primary big" type="submit">{L(lang, 'wiz.publish')}</button>
  </form>
</section>

<section id="done" class="card note" hidden aria-labelledby="done-h">
  <h2 id="done-h" tabindex="-1">{L(lang, 'wiz.done_h')}</h2>
  <p>{L(lang, 'wiz.done_p')}</p>
  <p id="done-cap" class="muted" hidden></p>
  <p><a id="done-event" class="btn" href="/">{L(lang, 'wiz.done_event')}</a></p>
  <div id="done-invite" hidden>
    <label for="invite-url">{L(lang, 'wiz.done_invite')}</label>
    <input id="invite-url" type="text" readonly>
    <button type="button" class="btn" id="invite-copy">{L(lang, 'common.copy')}</button>
  </div>
  <p><a id="done-door" class="btn" href="/dashboard">{L(lang, 'wiz.done_door')}</a>
     <a class="btn primary" href="/dashboard">{L(lang, 'wiz.done_dash')}</a></p>
</section>
</div>
"""
    return layout(lang, tr(lang, "wiz.title"), body, scripts=("validate.js", "start.js"), noindex=True, page="start")


# --------------------------------------------------------------------------- public event page

def _seat_price_text(lang: str, prices: dict, card: dict | None = None) -> str:
    """Price line of a seated event: one price, 'from X' when seat types (or, with a price card, categories) differ,
    'Free' when all are free."""
    if card:   # every category of every seat type, as the checkout prices it
        prices = {f"{t}:{k}": p for t, v in card["seat_types"].items() for k, p in v["prices"].items()}
    lo, hi = min(prices.values(), default=0), max(prices.values(), default=0)
    if hi == 0:
        return L(lang, "common.free")
    return esc(money(lo, lang)) if lo == hi else L(lang, "seat.price_from", price=money(lo, lang))


def _seat_picker(lang: str, ev: dict, seating: dict) -> str:
    """Server part of the seat picker; kronvenue/web/static/seatmap.js draws the map into #seatmap."""
    tools = "".join(
        f'<button type="button" class="btn small" id="sp-zoom-{k}" aria-label="{L(lang, key)}">{sym}</button>'
        for k, key, sym in (("out", "seat.zoom_out", "&minus;"), ("fit", "seat.zoom_fit", "&#9635;"),
                            ("in", "seat.zoom_in", "+")))
    return f"""
  <section class="card seatpicker" id="seatpicker" aria-labelledby="sp-h" data-seats-url="{esc(seating['seats_url'])}" data-quote-url="{esc(seating['quote_url'])}">
    <h2 id="sp-h">{L(lang, 'seat.pick_h')}</h2>
    <p class="hint" id="sp-help">{L(lang, 'seat.pick_help')}</p>
    <noscript><p class="error">{L(lang, 'seat.noscript')}</p></noscript>
    <ul class="sp-legend" id="sp-legend" aria-label="{L(lang, 'seat.legend')}"></ul>
    <div class="sp-tools" role="group">{tools}</div>
    <div class="sp-scroll" id="sp-scroll"><div id="seatmap" class="sp-map"></div></div>
    <p class="msg" id="sp-status" role="status" aria-live="polite">{L(lang, 'seat.js_loading')}</p>
    <h3 id="sp-sel-h">{L(lang, 'seat.selected_h')}</h3>
    <ul class="sp-selected" id="sp-selected" aria-labelledby="sp-sel-h"><li class="muted">{L(lang, 'seat.selected_none')}</li></ul>
  </section>"""


def event_page(lang: str, ev: dict, *, on_sale_reason: str, test_mode: bool, seating: dict | None = None,
               media: dict | None = None) -> str:
    """`ev` is the API's public event view. `on_sale_reason` is '' when tickets can be bought,
    else 'sold_out' or 'ended'. `seating` is set for an event with a seat layout (ext_seating): the quantity
    stepper is replaced by the seat picker and the price comes from the chosen seats, not from `ev['quotes']`.
    `media` (ext_posters, via App.event_media): {'top': poster and thumbnails, 'head': Open Graph tags, 'scripts': (...)};
    all of it is built and escaped by the extension, and an event without images renders exactly as before."""
    media = media or {}
    seated = seating is not None
    quotes = ev.get("quotes") or []
    max_qty = max(1, min(10, int(ev["remaining"])))
    q1 = quotes[0] if quotes else {"subtotal_bani": 0, "buyer_fee_bani": 0, "total_bani": 0}
    free = ev["price_bani"] == 0 and not seated
    v = ev.get("venue") or {}
    place = ", ".join(x for x in (v.get("name"), v.get("address"), v.get("city")) if x)
    price_txt = (_seat_price_text(lang, seating["prices"], seating.get("pricing")) if seated
                 else L(lang, "common.free") if free else esc(money(ev["price_bani"], lang)))
    badge = f'<span class="badge">{L(lang, "event.private_badge")}</span>' if ev["visibility"] == "private" else ""
    qdata = esc(json.dumps([[q["subtotal_bani"], q["buyer_fee_bani"], q["total_bani"]] for q in quotes]))
    if on_sale_reason:
        key = "event.sold_out" if on_sale_reason == "sold_out" else "event.ended"
        buy = f'<p class="note card" role="status">{L(lang, key)}</p>'
    else:
        withdraw = (f'<div class="card note" id="withdraw"><h3>{L(lang, "event.withdraw_h")}</h3>'
                    f'<p>{L(lang, "event.withdraw_p")}</p>'
                    f'<div class="field check" id="ack-wrap"><input id="ack" type="checkbox">'
                    f'<label for="ack">{L(lang, "event.withdraw_ack")}</label></div>'
                    f'<p class="msg" id="ack-msg" role="status"></p></div>')
        sum_what = (f'<span id="sum-qty">0</span>' if seated
                    else f'<span id="sum-qty">1</span> &times; {price_txt}')
        sum_block = "" if free and not media.get("bundles") else f"""
  <div class="card sum-card" aria-labelledby="sum-h">
    <h3 id="sum-h">{L(lang, 'event.sum_h')}</h3>
    <dl class="sum" aria-live="polite">
      <div><dt>{L(lang, 'event.sum_tickets')} ({sum_what})</dt><dd id="sum-sub">{esc(money(q1['subtotal_bani'], lang))}</dd></div>
      <div><dt>{L(lang, 'event.sum_fee')}</dt><dd id="sum-fee">{esc(money(q1['buyer_fee_bani'], lang))}</dd></div>
      <div class="total"><dt>{L(lang, 'event.sum_total')}</dt><dd id="sum-total">{esc(money(q1['total_bani'], lang))}</dd></div>
    </dl>
    <p class="hint">{L(lang, 'event.sum_incl')}</p>
  </div>"""
        label = (L(lang, "seat.pick_h") if seated else L(lang, "event.buy_free") if free
                 else L(lang, "event.buy_total", total=money(q1["total_bani"], lang)))
        if seated:  # the chosen seats are the quantity: seatmap.js keeps this hidden field equal to their number
            qty_field = (f'{_seat_picker(lang, ev, seating)}\n'
                         f'  <input id="qty" name="qty" type="hidden" value="0">\n'
                         f'  <p class="msg" id="qty-msg" role="status"></p>')
        else:
            qty_field = f"""<div class="field">
    <label for="qty" id="qty-label">{L(lang, 'event.qty')}</label>
    <div class="qty" role="group" aria-labelledby="qty-label">
      <button type="button" id="qty-minus" class="btn" aria-label="{L(lang, 'event.qty_less')}">&minus;</button>
      <input id="qty" name="qty" type="number" inputmode="numeric" min="1" max="{max_qty}" value="1" aria-describedby="qty-msg">
      <button type="button" id="qty-plus" class="btn" aria-label="{L(lang, 'event.qty_more')}">+</button>
    </div>
    <p class="msg" id="qty-msg" role="status"></p>
  </div>"""
        ask_phone = bool(ev.get("require_phone", True))  # the venue can turn the phone question off for an event
        # name, email, phone: the browser checks them as the server does (validate.js) and shows each message under its field
        suggest = ('<p class="suggest" id="email-suggest-line" role="status">'
                   '<button type="button" class="suggest-btn" id="email-suggest" hidden></button></p>')
        buyer_fields = "".join([
            _field(lang, 'name', 'buyer.name_l', hint_key='buyer.name_hint',
                   extra='autocomplete="name" autocapitalize="words" spellcheck="false" maxlength="80" required'),
            _field(lang, 'email', 'event.email', type_='email', hint_key='event.email_hint', after=suggest,
                   desc_extra='email-suggest-line',
                   extra='autocomplete="email" inputmode="email" autocapitalize="none" spellcheck="false" maxlength="254" required'),
            _field(lang, 'phone', 'buyer.phone_l' if ask_phone else 'buyer.phone_l_opt', type_='tel',
                   hint_key='buyer.phone_hint',
                   extra='autocomplete="tel" inputmode="tel" maxlength="30"' + (' required' if ask_phone else '')),
        ])
        buy = f"""
<form id="buy" novalidate data-max="{max_qty}" data-free="{1 if free else 0}" data-require-phone="{1 if ask_phone else 0}">
  {qty_field}
  {media.get('bundles', '')}
  {buyer_fields}
  <p class="hint" id="buyer-privacy">{L(lang, 'buyer.privacy')}</p>
  {media.get('consent', '')}
  {sum_block}
  {withdraw}
  <p class="error" id="buy-err" role="alert"></p>
  <p class="hint legal-note" id="legal-note">{legal.checkout_notice(lang)}</p>
  <button class="btn primary big" type="submit" id="buy-btn">{label}</button>
  <div id="pay-test" class="card note" hidden>
    <p id="pay-instr"></p>
    <button type="button" class="btn primary" id="pay-test-btn"></button>
  </div>
</form>"""
    body = f"""
<article class="event" id="event" data-event-id="{esc(ev['id'])}" data-quotes="{qdata}" data-test-mode="{1 if test_mode else 0}" data-visibility="{esc(ev['visibility'])}">{media.get('top', '')}
  <h1>{esc(ev['title'])} {badge}</h1>
  <dl class="facts">
    <div><dt>{L(lang, 'event.when')}</dt><dd>{esc(fmt_when(ev['starts_at'], lang))}</dd></div>
    <div><dt>{L(lang, 'event.where')}</dt><dd>{esc(place)}</dd></div>
    <div><dt>{L(lang, 'event.price')}</dt><dd>{price_txt}</dd></div>
    <div><dt>{L(lang, 'event.left')}</dt><dd>{esc(ev['remaining'])}</dd></div>
  </dl>
  {buy}
</article>
"""
    return layout(lang, ev["title"], body,
                  scripts=("validate.js", *(("seatmap.js", "event.js") if seated else ("event.js",)),
                           *media.get("scripts", ())),
                  noindex=ev["visibility"] == "private", page="event", styles=("seatmap.css",) if seated else (),
                  head=media.get("head", ""), brand=media.get("brand"))


# --------------------------------------------------------------------------- ticket page

def _seat_text(lang: str, seat: dict) -> str:
    """'Row E, seat 7' (plus 'VIP' or 'Wheelchair space') for a ticket bound to a seat."""
    from . import ext_seating  # also registers the seat.* texts; imported here because ext_seating imports pages
    return ext_seating.seat_text(lang, seat)


def ticket_page(lang: str, order: dict, event: dict | None, extras: list | None = None,
                brand: dict | None = None) -> str:
    """`extras` come from extensions (ext_wallet) as a list of dicts {'per_ticket': {ticket_id: html}, 'after': html,
    'styles': (css names,)}; the html is built by the extension and escaped there. `brand`: see `layout`."""
    ev = event or {}
    per_ticket: dict = {}
    after, extra_styles = "", ()
    only_body, h1_key = "", "ticket.h"      # an order WITHOUT tickets (a food & drinks pre-order): its own body and heading
    for ex in extras or ():
        per_ticket.update(ex.get("per_ticket") or {})
        after += ex.get("after") or ""
        extra_styles += tuple(ex.get("styles") or ())
        only_body += ex.get("body") or ""
        h1_key = ex.get("h1") or h1_key
    title = ev.get("title", "")
    when = fmt_when(ev.get("starts_at", ""), lang) if ev.get("starts_at") else ""
    status = order["status"]
    head = (f'<p class="muted">{L(lang, "ticket.for")} <strong>{esc(title)}</strong>'
            f'{(" - " + esc(when)) if when else ""}</p>')
    if status == "paid":
        cards = []
        v = ev.get("venue") or {}
        place = ", ".join(x for x in (v.get("name"), v.get("city")) if x)
        # every ticket carries its own event name and date, so one ticket on its own (a screenshot) still says what it is for
        stub_head = ""
        if title or when:
            stub_head = (f'<div class="ticket-head">{date_block(lang, ev.get("starts_at"))}<p class="ticket-event">'
                         f'<strong>{esc(title)}</strong>{f"<span>{esc(when)}</span>" if when else ""}'
                         f'{f"<span>{esc(place)}</span>" if place else ""}</p></div>')
        for i, t in enumerate(order.get("tickets", []), 1):
            state = ""
            if t.get("void"):
                state = f'<span class="badge bad">{L(lang, "ticket.void")}</span>'
            elif t.get("used_at"):
                state = f'<span class="badge">{L(lang, "ticket.used")}</span>'
            seat = (f'<p class="seat-line"><strong>{esc(_seat_text(lang, t["seat"]))}</strong></p>'
                    if t.get("seat") else "")
            cards.append(
                f'<li class="card ticket">{stub_head}<h2>{L(lang, "ticket.one")} {i} {state}</h2>{seat}'
                f'<div class="qr" data-token="{esc(t["token"])}" role="img" aria-label="{L(lang, "ticket.qr_label", n=i)}"></div>'
                f'<p class="qr-fail muted" hidden>{L(lang, "ticket.noqr")}</p>'
                f'<p class="muted">{L(lang, "ticket.code")}</p><code class="code">{esc(t["token"])}</code>'
                f'{per_ticket.get(t["id"], "")}</li>')
        if not cards:
            inner = only_body or f'<section class="card"><h2>{L(lang, "ticket.other_h")}</h2></section>'
        else:
            h1_key = "ticket.h"
            inner = (f'<p>{L(lang, "ticket.show")}</p><ul class="tickets">{"".join(cards)}</ul>'
                     f'<p class="muted">{L(lang, "ticket.save")}</p>{after}')
    elif status == "pending":
        inner = (f'<section class="card note" role="status"><h2>{L(lang, "ticket.pending_h")}</h2>'
                 f'<p>{L(lang, "ticket.pending_p")}</p></section>')
    elif status == "refunded":
        inner = (f'<section class="card note" role="status"><h2>{L(lang, "ticket.refunded_h")}</h2>'
                 f'<p>{L(lang, "ticket.refunded_p", total=money(order.get("total_bani") or 0, lang))}</p></section>')
    elif status == "expired":
        inner = (f'<section class="card note"><h2>{L(lang, "ticket.expired_h")}</h2><p>{L(lang, "ticket.expired_p")}</p>'
                 f'<p><a class="btn" href="/e/{esc(order["event_id"])}">{L(lang, "ticket.event_page")}</a></p></section>')
    else:
        inner = f'<section class="card"><h2>{L(lang, "ticket.other_h")}</h2></section>'
    if status != "paid":
        h1_key = "ticket.h"
    body = (f'<div id="ticketpage" data-order-id="{esc(order["id"])}" data-status="{esc(status)}">'
            f'<h1>{L(lang, h1_key)}</h1>{head}{inner}</div>')
    seated = any(t.get("seat") for t in order.get("tickets", []))
    return layout(lang, tr(lang, h1_key), body, scripts=("ticket.js",),
                  ext_scripts=(QR_LIB_URL,) if status == "paid" else (), noindex=True, page="ticket",
                  styles=(("seatmap.css",) if seated else ()) + extra_styles, brand=brand)


# --------------------------------------------------------------------------- dashboard + door code

def dashboard_page(lang: str) -> str:
    body = f"""
<h1>{L(lang, 'dash.h')}</h1>
<section id="login" class="card" aria-labelledby="dl-h">
  <h2 id="dl-h">{L(lang, 'dash.key_h')}</h2>
  <p class="muted">{L(lang, 'dash.key_p')}</p>
  <form id="f-login" novalidate>
    {_field(lang, 'key', 'dash.key_l', type_='password', extra='autocomplete="off" maxlength="256" required')}
    <p class="error" id="login-err" role="alert"></p>
    <button class="btn primary" type="submit">{L(lang, 'dash.key_btn')}</button>
  </form>
</section>
<div id="board" hidden>
  <p class="right"><a class="btn small" href="/site">{L(lang, 'wl.dash_link')}</a> <a class="btn small" href="/prices">{L(lang, 'price.nav_prices')}</a> <a class="btn small" href="/members">{L(lang, 'price.nav_members')}</a> <button class="btn small" type="button" id="logout">{L(lang, 'dash.logout')}</button></p>
  <section class="card note" id="contract-update" aria-labelledby="cu-h" hidden>
    <h2 id="cu-h">{L(lang, 'legal.dash_h')}</h2>
    <p id="cu-p"></p>
    <p><a id="cu-read" href="/contract-local" target="_blank" rel="noopener"></a></p>
    <div class="field check"><input id="cu-ack" type="checkbox" aria-describedby="cu-msg"><label for="cu-ack" id="cu-ack-l"></label></div>
    <p class="msg" id="cu-msg" role="status"></p>
    <button class="btn primary" type="button" id="cu-btn"></button>
  </section>
  <div class="grid3" id="totals"></div>
  <section class="card pay-issues" id="pay-issues" aria-labelledby="pay-issues-h" hidden>
    <h2 id="pay-issues-h">{L(lang, 'dash.pay_issues_h', n=0)}</h2>
    <p>{L(lang, 'dash.pay_issues_p')}</p>
    <ul class="plain" id="pay-issues-list"></ul>
  </section>
  <section class="card pay-issues" id="refund-fails" aria-labelledby="rf-fails-h" hidden>
    <h2 id="rf-fails-h">{L(lang, 'refund.fail_h')}</h2>
    <p>{L(lang, 'refund.fail_p')}</p>
    <ul class="plain" id="rf-fails-list"></ul>
  </section>
  <h2>{L(lang, 'dash.events')}</h2>
  <p id="none" class="muted" hidden>{L(lang, 'dash.none')} <a href="/start">{L(lang, 'dash.new')}</a></p>
  <ul class="list" id="events"></ul>
  <section class="card" id="export-box" aria-labelledby="exp-h">
    <h2 id="exp-h">{L(lang, 'export.h')}</h2>
    <p class="hint">{L(lang, 'export.p')}</p>
    <div class="field"><label for="exp-month">{L(lang, 'export.month')}</label>
      <input id="exp-month" type="month" aria-describedby="exp-msg"></div>
    <div class="actions"><button class="btn" type="button" id="exp-tickets">{L(lang, 'export.tickets')}</button>
      <button class="btn" type="button" id="exp-items">{L(lang, 'export.items')}</button></div>
    <p class="msg" id="exp-msg" role="status"></p>
  </section>
  <section class="card" id="key-box" aria-labelledby="kb-h">
    <h2 id="kb-h">{L(lang, 'apikey.h')}</h2>
    <p class="hint">{L(lang, 'apikey.p')}</p>
    <div class="field check"><input id="kb-ack" type="checkbox" aria-describedby="kb-msg"><label for="kb-ack">{L(lang, 'apikey.ack')}</label></div>
    <p><button class="btn" type="button" id="kb-btn">{L(lang, 'apikey.btn')}</button></p>
    <div class="note" id="kb-new" hidden>
      <p><strong>{L(lang, 'apikey.new_h')}</strong></p>
      <p><output id="kb-val" class="mono"></output></p>
      <p><button type="button" class="btn" id="kb-copy">{L(lang, 'common.copy')}</button></p>
      <p class="hint">{L(lang, 'apikey.new_p')}</p>
    </div>
    <p class="msg" id="kb-msg" role="status"></p>
  </section>
</div>
<p class="error" id="board-err" role="alert"></p>
"""
    return layout(lang, tr(lang, "dash.h"), body, scripts=("dashboard.js", "imagemgr.js", "bundlesdash.js", "consentdash.js", "pricesdash.js", "legaldash.js", "keydash.js",
                                                         "refundsdash.js", "exportdash.js", "editdash.js"),
                  noindex=True, page="dashboard", styles=("prices.css",))


def doorcode_page(lang: str, event_id: str) -> str:
    body = f"""
<div id="door" data-event-id="{esc(event_id)}">
<h1>{L(lang, 'door.h')}</h1>
<p>{L(lang, 'door.p')}</p>
<section id="login" class="card" hidden aria-labelledby="dl-h">
  <h2 id="dl-h">{L(lang, 'dash.key_h')}</h2>
  <form id="f-login" novalidate>
    {_field(lang, 'key', 'dash.key_l', type_='password', extra='autocomplete="off" maxlength="256" required')}
    <button class="btn primary" type="submit">{L(lang, 'dash.key_btn')}</button>
  </form>
</section>
<section id="panel" class="card">
  <button class="btn primary big" type="button" id="gen">{L(lang, 'door.btn')}</button>
  <div id="result" hidden>
    <p class="muted">{L(lang, 'door.once')}</p>
    <output id="code" class="bigcode mono" aria-live="assertive"></output>
  </div>
  <p class="error" id="door-err" role="alert"></p>
</section>
<p><a class="btn" href="/scan/">{L(lang, 'door.scan')}</a> <a class="btn" href="/dashboard">{L(lang, 'door.back')}</a></p>
</div>
"""
    return layout(lang, tr(lang, "door.h"), body, scripts=("doorcode.js",), noindex=True, page="door")


# --------------------------------------------------------------------------- email (written to the outbox; kronvenue/mailer.py sends it)

def render_email(lang: str, order: dict, event: dict | None, base_url: str,
                 brand: dict | None = None) -> tuple[str, str, str]:
    """(subject, plain text, HTML with inline CSS). The QR itself is only a link plus the text code. `brand` (ext_sites,
    active Brand plan): the venue's logo or name in the header, its colours (checked hex values) and the small
    "Tickets by KronVenue" line unless the venue hides it."""
    lang = lang if lang in ("ro", "en") else "ro"
    ev = event or {}
    title = str(ev.get("title") or "KronVenue")
    when = fmt_when(ev.get("starts_at", ""), lang) if ev.get("starts_at") else ""
    url = f"{base_url.rstrip('/')}/t/{order['id']}"
    codes = [t["token"] for t in order.get("tickets", [])]
    total = tr(lang, "common.free") if not order.get("total_bani") else money(order["total_bani"], lang)
    qty = order.get("qty", len(codes))
    seats = [_seat_text(lang, t["seat"]) for t in order.get("tickets", []) if t.get("seat")]  # reserved seating only
    seats_label = f"{tr(lang, 'seat.email_seats')}: {'; '.join(seats)}" if seats else ""
    seats_html = (f'<p style="margin:0 0 4px;font-size:15px"><strong>{esc(seats_label)}</strong></p>\n'
                  if seats else "")
    # Header values may not hold any line separator (CR, LF, VT, FF, NEL, U+2028/9) or control character.
    subject_title = re.sub(r"[\x00-\x1f\x7f-\x9f  ]+", " ", title).strip() or "KronVenue"
    no_tickets = not codes     # a food & drinks pre-order (ext_bundles): the link opens its vouchers, there are no ticket codes
    intro_key = "bundle.email_intro" if no_tickets else "email.intro"
    link_key, open_key, foot_key = (("bundle.email_link", "bundle.email_open", "bundle.email_foot") if no_tickets
                                    else ("email.link", "email.open", "email.foot"))
    subject = tr(lang, "bundle.email_subject" if no_tickets else "email.subject", title=subject_title)
    text = "\n".join([
        tr(lang, "email.hello"), "", f"{tr(lang, intro_key)} {title}.",
        f"{tr(lang, 'email.when')}: {when}" if when else "",
        *([] if no_tickets else [f"{tr(lang, 'email.qty')}: {qty}"]), *([seats_label] if seats else []),
        f"{tr(lang, 'email.total')}: {total}", "",
        f"{tr(lang, link_key)}:", url, "", *([] if no_tickets else [f"{tr(lang, 'email.codes')}:", *codes, ""]),
        tr(lang, foot_key), ""])
    code_rows = "".join(
        f'<tr><td style="padding:6px 0;font-family:Consolas,Menlo,monospace;font-size:13px;word-break:break-all;color:#241c15">{esc(c)}</td></tr>'
        for c in codes)
    bc, logo = (brand or {}).get("colours") or {}, (brand or {}).get("logo")
    mark = esc(brand["name"]) if brand else "KronVenue"
    if logo:   # a wide logo carries the name itself
        wide = logo["width"] / logo["height"] >= 1.6
        mark = (f'<img src="{esc(logo["url"])}" alt="{mark if wide else ""}" height="40" '
                f'style="display:inline-block;height:40px;width:auto;max-width:240px;border:0;vertical-align:middle">'
                + ("" if wide else f' <span style="vertical-align:middle">{mark}</span>'))
    by = (f'<p style="margin:12px 0 0;font-size:12px;color:#5e5246">{L(lang, "site.footer_by")}</p>'
          if brand and not brand.get("hide_kronvenue") else "")
    htm = f"""<!doctype html>
<html lang="{esc(lang)}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"></head>
<body style="margin:0;padding:0;background:#f4efe8;font-family:Arial,Helvetica,sans-serif;color:#241c15">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f4efe8"><tr><td align="center" style="padding:16px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px;background:#ffffff;border-radius:8px;overflow:hidden">
<tr><td style="background:{esc(bc.get('bg', '#211a14'))};padding:16px 20px;color:{esc(bc.get('fg', '#ffb23e'))};font-size:20px;font-weight:bold">{mark}</td></tr>
<tr><td style="padding:20px">
<p style="margin:0 0 12px;font-size:16px">{L(lang, 'email.hello')}</p>
<p style="margin:0 0 12px;font-size:16px">{L(lang, intro_key)} <strong>{esc(title)}</strong>.</p>
<p style="margin:0 0 4px;font-size:15px">{L(lang, 'email.when')}: {esc(when)}</p>
{'' if no_tickets else f'<p style="margin:0 0 4px;font-size:15px">{L(lang, "email.qty")}: {esc(qty)}</p>'}
{seats_html}<p style="margin:0 0 16px;font-size:15px">{L(lang, 'email.total')}: {esc(total)}</p>
<p style="margin:0 0 20px"><a href="{esc(url)}" style="display:inline-block;background:{esc(bc.get('accent', '#ffb23e'))};color:{esc(bc.get('on_accent', '#2a1a05'))};text-decoration:none;font-weight:bold;padding:12px 20px;border-radius:6px">{L(lang, open_key)}</a></p>
{'' if no_tickets else f'<p style="margin:0 0 6px;font-size:14px;color:#5e5246">{L(lang, "email.codes")}</p><table role="presentation" width="100%" cellpadding="0" cellspacing="0">{code_rows}</table>'}
<p style="margin:16px 0 0;font-size:13px;color:#5e5246">{L(lang, foot_key)}</p>{by}
</td></tr></table></td></tr></table></body></html>
"""
    return subject, text, htm


# --------------------------------------------------------------------------- design-pass strings ("ui." prefix)
# Registered here, at import time, so the server pages and the browser scripts (via /static/i18n.js) share them.
_UI_RO = {
    "ui.theme": "Temă întunecată", "ui.nav_settings": "Setări",
    "ui.pill_trial": "Perioadă gratuită", "ui.pill_soldout": "Epuizat",
    "ui.progress": "Vândute {sold} din {cap}",
    **{f"ui.wd_{i}": d for i, d in enumerate(("Lun", "Mar", "Mie", "Joi", "Vin", "Sâm", "Dum"))},
    **{f"ui.mon_{i}": m for i, m in enumerate(("ian", "feb", "mar", "apr", "mai", "iun", "iul", "aug", "sep", "oct", "noi", "dec"), 1)},
}
_UI_EN = {
    "ui.theme": "Dark theme", "ui.nav_settings": "Settings",
    "ui.pill_trial": "Free period", "ui.pill_soldout": "Sold out",
    "ui.progress": "Sold {sold} of {cap}",
    **{f"ui.wd_{i}": d for i, d in enumerate(("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"))},
    **{f"ui.mon_{i}": m for i, m in enumerate(("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), 1)},
}
if "ui.theme" not in i18n.RO:      # a reload of this module must not register twice
    i18n.register("ui.", _UI_RO, _UI_EN)

# The venue menu of the header (VENUE_MENU above). The older nav.* keys live in i18n.py; these are new ones.
_NAV_RO = {
    "nav.vm_button": "Locația mea",
    "nav.vm_manage": "Administrare", "nav.vm_devices": "La intrare și la bar", "nav.vm_public": "Public",
    "nav.vm_dashboard": "Panou", "nav.vm_dashboard_sub": "Evenimente, vânzări, coduri de intrare",
    "nav.vm_settings": "Setări", "nav.vm_settings_sub": "Pachete, merch, stații",
    "nav.vm_site": "Site și brand", "nav.vm_site_sub": "Pagina locației, white label",
    "nav.vm_prices": "Prețuri", "nav.vm_prices_sub": "Carduri de preț și categorii de bilete",
    "nav.vm_members": "Membri", "nav.vm_members_sub": "Programul de fidelitate",
    "nav.vm_hall": "Proiectarea sălii", "nav.vm_hall_hint": "Se deschide din rândul evenimentului, în Panou.",
    "nav.vm_scan": "Scanner", "nav.vm_scan_sub": "Biletele la intrare",
    "nav.vm_pos": "Casa (POS)", "nav.vm_pos_sub": "Vânzări la ușă: plăți, dispozitive, deschide casa",
    "nav.vm_station": "Stație", "nav.vm_station_sub": "Vouchere la bar și la masa de merch",
    "nav.vm_guide": "Ghid Brașov", "nav.vm_guide_sub": "Evenimentele din oraș",
}
_NAV_EN = {
    "nav.vm_button": "My venue",
    "nav.vm_manage": "Manage", "nav.vm_devices": "At the door and the bar", "nav.vm_public": "Public",
    "nav.vm_dashboard": "Dashboard", "nav.vm_dashboard_sub": "Events, sales, door codes",
    "nav.vm_settings": "Settings", "nav.vm_settings_sub": "Bundles, merch, stations",
    "nav.vm_site": "Site and brand", "nav.vm_site_sub": "The venue page, white label",
    "nav.vm_prices": "Prices", "nav.vm_prices_sub": "Price cards and ticket categories",
    "nav.vm_members": "Members", "nav.vm_members_sub": "The loyalty programme",
    "nav.vm_hall": "Hall designer", "nav.vm_hall_hint": "Open it from the event's row on the Dashboard.",
    "nav.vm_scan": "Scanner", "nav.vm_scan_sub": "Tickets at the door",
    "nav.vm_pos": "Till (POS)", "nav.vm_pos_sub": "Door sales: payments, devices, open the till",
    "nav.vm_station": "Station", "nav.vm_station_sub": "Vouchers at the bar and the merch table",
    "nav.vm_guide": "Brașov guide", "nav.vm_guide_sub": "Events in town",
}
if "nav.vm_button" not in i18n.RO:
    i18n.register("nav.", _NAV_RO, _NAV_EN)