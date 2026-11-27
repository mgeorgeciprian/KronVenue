# KronVenue design system

Charcoal slate and neon mint, on a high-contrast, practical, friendly-direct interface. Romanian first.
The subject is tickets for pub quizzes, stand-up nights and small theatres, so the one signature element is the **ticket stub**.

Files: `kronvenue/web/static/app.css` (every page rendered by `pages.py`, also the developer docs), `kronvenue/web/pos/pos.css` (the till), `kronvenue/web/scan/scan.css` (the door scanner). `seatmap.css` and the docs stylesheet sit on top of `app.css` and use its token names.

CSP: `style-src 'self'`. No external fonts, no CDN CSS, no `<style>`, no `style=""` attributes, no `@import`. This is also a GDPR choice (no font host sees the visitor). Use the system font stack only.

## Principles

1. Mint is a **fill** with dark slate text (`--on-mint`). Never mint text on a light background. Mint-coloured text on light uses `--green` (a darker green, 6.7:1 on white). On dark, `--green` is mint itself.
2. Dark slate "ink" surfaces (`--ink-bg`) carry the brand in both themes: header, hero, tickets, the first dashboard tile, the door code.
3. Tickets and the price breakdown look like real stubs (notches, perforation). Nothing else gets a gimmick.
4. Left-aligned layouts, asymmetric grids. No accent bars on rounded cards, no purple, no emoji decoration, no gradients except the ones that build the stub.
5. Every state is visible without colour: glyphs (`!`, check), dashed vs solid, weight, text.
6. Romanian is about 20% longer than English. Nothing is fixed-width for text, everything wraps (`overflow-wrap`, `minmax(0, 1fr)`), and nothing may scroll horizontally at 320px.

## Tokens

All colours are custom properties on `:root`. The dark values are defined twice, identically:

```css
@media (prefers-color-scheme: dark) { :root:not([data-theme="light"]) { ... } }
:root[data-theme="dark"] { ... }          /* explicit switch */
:root[data-theme="light"] { color-scheme: light; }
```

Default is light. With no attribute the OS preference decides. Set `data-theme="light"` or `"dark"` on `<html>` to force a theme (no toggle exists in the UI yet). If you change a dark value, change it in **both** blocks. `body` takes its background from `--bg`.

| Token | Light | Dark | Use |
|---|---|---|---|
| `--bg` | `#e9eef1` | `#12171b` | page, and the colour of every stub notch |
| `--card` | `#ffffff` | `#1b2227` | cards, inputs |
| `--card-2` | `#f2f5f7` | `#161c21` | sunken: code, read-only, notices |
| `--fg` | `#1e252b` | `#e9eff2` | text |
| `--muted` | `#4a5863` | `#a9b6be` | secondary text (6.3:1 min) |
| `--line` | `#d0d9df` | `#2d3841` | hairlines |
| `--line-strong` | `#7b8a96` | `#6b7a86` | field borders, perforations (3:1 min) |
| `--green` / `--link` / `--ok` | `#00694f` | `#00f5ad` | mint-coloured text and links |
| `--mint-wash` / `--mint-line` | `#dcf9ef` / `#7fdcbc` | `#10302a` / `#1f6a55` | `.note` blocks, done step |
| `--mint-edge` | `#008a66` | `#00f5ad` | outline of a mint fill (3.7:1 on the light page) |
| `--bad` / `--bad-wash` | `#b3261e` / `#fdecea` | `#ff9a92` / `#3a1f1e` | errors |
| `--warn` / `--warn-wash` | `#7a4f00` / `#fff3d4` | `#ffcf70` / `#3a2f12` | warnings |
| `--focus` | `#1a5fd1` | `#8cc4ff` | focus ring (blue on purpose, so it never looks like a mint state) |
| `--ink-bg` / `--ink-fg` / `--ink-muted` | `#1e252b` / `#f1f5f7` / `#b4c1c9` | `#222b32` (bg) | dark slate surfaces |
| `--ink-line`, `--ink-line-strong`, `--ink-edge` | slate lines on ink | `--ink-edge` `#36434d` | borders on ink |

Seat picker colours are `--sp-*` tokens in `seatmap.css` (also on `:root`, same two dark blocks).

Fixed brand tokens (same in both themes): `--charcoal #1e252b`, `--mint #00f5ad`, `--mint-hover #00e0a0`, `--mint-press #00c78d`, `--on-mint #12201b`.

Checked pairs (WCAG): body text 13 to 15:1, muted 6.3 to 8.7:1, `--green` on card 6.7:1 (light), `--on-mint` on mint 11.8:1, focus ring 5:1, field border 3.5:1, error and warning text 5.6 to 7:1. Re-check when you touch a colour: take each foreground token against `--bg`, `--card`, `--card-2` and its wash in both themes (4.5:1 for text, 3:1 for borders and focus rings).

POS and scanner are dark only (dim foyers and doors). They repeat the same brand values in their own `:root`; their extra semantic colours: accepted `#00835a` (white text 4.8:1, the text is also huge), rejected `#c9243b` (5.5:1), duplicate `#f2a100` with `#1a1200` text (8.7:1).

## Type

System stack: `system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif`. Code, ticket codes, door code, API keys: `ui-monospace, "SF Mono", "Cascadia Mono", Consolas, Menlo, monospace` (`--mono`).

| Token | Size | Use |
|---|---|---|
| `--fs-xs` | 12px | uppercase labels (`dt`, `.label`, badges, pills), letter-spacing .08em |
| `--fs-sm` | 14px | hints, messages, meta |
| `--fs-md` | 16px | body, inputs (16px prevents iOS zoom) |
| `--fs-lg` | 20px | h2, lead, event titles |
| `--fs-xl` | 28px | h1, big numbers (totals, tiles) |
| `--fs-2xl` | 40px | hero h1 (fluid from 30px), first dashboard figure |

Headings: weight 800, tracking `-.02em` to `-.04em`, `text-wrap: balance`. Body line length is capped at 65ch (`p, li, dd`). Money, counts, dates use `font-variant-numeric: tabular-nums` (`.btn`, `dd`, `.stat`, `.ev strong`, `dl.sum`, inputs of type number). Uppercase is for labels only, never for sentences.

## Spacing and shape

4px scale: `--s1` 4, `--s2` 8, `--s3` 12, `--s4` 16, `--s5` 20, `--s6` 24, `--s8` 32, `--s10` 40, `--s12` 48, `--s16` 64. Use flex/grid `gap`, not margins between siblings, inside components. Page gutter 16px (24px from 640px) and grows with `env(safe-area-inset-*)`. Cards use `--card-pad` (16px, 24px from 640px); the stub notches depend on it, so use the token.

Radii differ per family on purpose: pill 999, chip 6, field 8, button 10, card 14, stub 18, dialog and hero 20, segmented stepper 12.

Motion: 150 to 200ms (`--ease`), only colour, border, a 1px press, a 2px card lift, a dialog rise. `prefers-reduced-motion` turns all of it off (and the loading spinner stops rotating).

## Components (class reference)

- **Header**: `header.site` is sticky and safe-area aware, charcoal in both themes. Brand mark is a mint mini ticket (`.brand .dot`, built with a mask). The language switch `nav a.lang` is a pill with a 44px hit area; below 600px it rides on the brand row and the three links get their own row. Current section: a mint underline from `body[data-page]`.
- **Venue menu** (`pages.venue_menu`, `.vmenu`, driven by `common.js`): in the markup on every page but `hidden`; shown only while the tab holds a venue key, and then it replaces the direct Dashboard / Settings / Scanner links (so the header fits at 320px). A disclosure: `button.vmenu-btn[aria-expanded][aria-controls]` (44px, chevron that turns) opens `.vmenu-panel`, an ink panel of grouped links (`p.vm-h` group labels, 48px rows with a `.vm-label` and a muted `.vm-sub` line, `aria-current="page"` with a mint inset bar). The hall designer is a dashed `.vm-hint` row, not a link (it opens from an event row). Escape closes it and puts focus back on the button; a click or a focus move outside closes it. Below 600px the panel spans the header width and scrolls inside. Texts `nav.vm_*`.
- **Payment issues** (`section.card.pay-issues#pay-issues` on the dashboard, `dashboard.js`): hidden unless a buyer paid an order twice; amber wash and a 2px `--warn` border, a `!` glyph before the heading, one line per open issue (text only).
- **Buttons** `.btn`: secondary = outline. `.btn.primary` = mint fill, dark text. `.big` 56px, default 48px, `.small` 40px (only inside dense rows next to larger targets; POS and scanner small buttons are 44px). States: hover, active (1px press), `:focus-visible` ring, `[disabled]` (55% opacity), **loading**: a disabled submit button, `#gen`, `#pay-test-btn`, `.btn[aria-busy="true"]` or `.btn.loading` shows a spinner automatically.
- **Fields** `.field > label + input + .hint + .msg`. `.msg` is the live region (`role="status"`) and reserves its height so the form does not jump. States come from the JS: `.msg.bad` (red, `!` glyph, red field, tinted), `.msg.warn` (amber, `!` glyph), `.msg.ok` (green, check glyph, green border), via `:has()`. `aria-invalid="true"` styles the input directly. `.error` blocks (`role="alert"`) are collapsed when empty and a red notice when filled. Checkbox rows `.field.check` have a 48px tap row. The email field has one more child, `p.suggest > button.suggest-btn` (dashed outline, 44px, link colour): the tappable "Did you mean ...?" for a likely typo; the button is `hidden` until `event.js` has an address to offer. Checkout messages come from the server's code (`buyer.err_<code>`), shown under the field on blur and on submit.
- **Quantity stepper** `.qty`: one segmented control (minus, number, plus), 52px high, no spinners.
- **Wizard stepper** `ol.steps`: four columns on phones (number circle over the label, top rail), a vertical rail with connectors in a left column from 880px (`#wizard` becomes a two-column grid). `li.current`: mint circle, bold label, dark rail. `li.done`: check mark in the circle, green rail. Upcoming: outlined number. Readable at 320px.
- **Welcome dialog** `dialog`: 20px radius, mint mini ticket on top, rises in 180ms.
- **"Cât plătești"** `dl.sum` inside a `.card`: dashed row separators, then a perforated tear line above `.total` with two notches, total at 28px.
- **Withdrawal notice** `#withdraw`: 2px solid border in `--fg`, small caps heading, 14px text, the acknowledgement checkbox in its own bordered row.
- **Event facts** `dl.facts`: a card with uppercase labels; from 800px the event page is a two-column grid (facts sticky left, purchase right); with a seat picker it stays one column.
- **Event card on home** `li.card.ev`: a stub (see below) with a calendar block on the left (`time.date-block`: weekday, day number, month; decorative, `aria-hidden`, the full date is printed beside it). The whole card is the link (`.ev-title::after`). With a poster the card is `li.card.ev.has-img`: an `img.ev-img` banner (7.5rem high, `object-fit: cover`, `alt=""` because the title names the event) spans the date and title columns above them, and the mint price stub keeps its full height. Without a poster nothing changes.
- **Posters and gallery** (`ext_posters.py`, `gallery.js`, CSS at the end of `app.css`): on the event page `.media` is the first child of `article.event`: `figure.poster.poster-tall|poster-sq|poster-wide` (the server picks the shape class from the real width and height; `width`/`height` attributes reserve the box, so nothing shifts) and `ul.thumbs > li > a.thumb` for the other images. Every image link has `data-gallery`; `gallery.js` opens `.lb`, a dark slate dialog (`role="dialog"`, `aria-modal`, Escape, arrow keys, swipe, Tab stays inside, the page behind is `inert`, focus returns to the link). Without the script the links open the plain image. The venue's image manager (`.imgmgr`, built by `imagemgr.js` under each dashboard row) uses plain buttons for the order, never drag only.
- **Tickets** `ul.tickets > li.card.ticket`: dark slate stub. Top: `.ticket-head` (date block, event name, date, venue), then `Bilet n` and the seat, then the perforation, the white QR tile and the mono code. Each ticket names its event, so one ticket on its own still says what it is for. Prints in black and white.
- **Dashboard**: `#totals` tiles first (the first one is a dark slate tile with a 40px mint figure), then `.evrow` rows: title, meta line, a 3-column `dl` of figures separated by a dashed rule, actions.
- **Pills** `.pill.published | .draft | .cancelled | .trial | .soldout` (status, built by `dashboard.js`), `.badge` / `.badge.bad` (outlined). **Progress** `progress.progress` (quiet 6px bar in `--fg`, sold of capacity, with an `aria-label`).
- **Empty and error states**: `#none`, `.list > li.muted` get a dashed box; the error page card has the mint mini ticket.
- **Toasts** `KV.toast(text, 'ok'|'bad')` in `common.js` appends a `.toast` to a `.toasts` live region (`role="status"`, created on load). Copy buttons use it (`KV.copy`). Text goes in as text, never markup.\n- **Theme switch** `#theme-toggle` (`button.theme`, `aria-pressed="true"` means dark) sits in the header nav. It is `hidden` in the markup and shown by `common.js`. It sets `<html data-theme>`, remembers the choice in `localStorage` key `kv_theme` (try/catch, so a blocked store only loses persistence) and re-applies it at the top of `common.js` on every page. Without a saved choice the OS preference decides.\n- **Busy buttons** `KV.busy(btn, on)` sets `disabled` and `aria-busy` together; the stylesheet draws the spinner.
- **Notes** `.card.note`: mint wash fill and mint-line border (no side accent bar).
- **Hall designer** (`/hall/<event id>`, `ext_hall.py`, `hall.js`, `hall.css` on top of `seatmap.css`): a two-column page from 900px (shape controls left; map, bulk edit, summary right), one column below. Every number has a slider and a number field (`.hall-pair`); the map is the buyer picker's own SVG seats (`.sp-seat`), plus a dashed seat with a cross for a removed seat; zoom buttons and a scroll box instead of gestures. Warnings are `.hall-note` (`.bad`, default amber, `.ok`) with a leading glyph; confirmations are `.hall-confirm` inside the page, never `alert` or `confirm`. Live region `#h-live` (`.hall-sr`) announces counts. Tokens only: no colour is written in `hall.css`.
- **Scanner result seat** (`scan.css`, `.result-seat-main`, `.result-seat-kind`): on a seated ticket the row and seat come first, in 4.5rem type, above the status, with a bordered VIP or wheelchair marker (a shape, not only a colour); a general-admission ticket shows no seat line.
- **Wallet actions** (`wallet.css`, added by `ext_wallet` through the ticket page hook): `.wallet-actions` is a wrapping row of `.btn` text links (48px touch targets) inside the ticket stub, under the code (only for a provider that is configured), `.wallet-note` is the DEMO line, `.wallet-more` holds the calendar `.btn` and the save hint under the ticket list. Text only: no Apple or Google logos or artwork. Hidden in print.

- **Bundles, vouchers and settings** (`bundles.css`, loaded only where they appear: by the event page hook, the ticket page hook and `/settings`; tokens only, no colour is written in it). Event page: `section.card.bundles#bundles` (under the quantity stepper, above the buyer fields) holds `li.card.bundle` cards drawn by `bundles.js` as text (a name, a price at `--fs-xl`, the included list, one `<select>` per item the buyer chooses, a `.qty` stepper, stock hints "Only 3 left in M", a dashed border and a disabled button when sold out) and the selection list `.cart`. The summary card (`.sum-card`) gets `ul.order-list#bundle-sum` with the server's quote; the plain "Bilete" row hides with `.is-off`. Ticket page: `section.order-lines` (your order) and `section.vouchers` with `li.card.ticket.voucher`, one QR per voucher, a bold `.voucher-where` line ("Show this code at the bar") and a `.badge` for used or void ones (no QR then). `/settings`: `.tabs > button.tab[role=tab]` (mint fill when selected, arrow keys move) over `.panel`s with `.card.form`, `.variants` rows (label, stock, Save, Remove), `.bundle-rows` and `.templates` buttons; every action is a button, nothing is drag-only.
- **Bundle configurator** (`configurator.js` + the end of `bundles.css`, inside the Bundles tab of `/settings`): `section.configurator` with the step bar `ol.steps` (1 Type, 2 Contents and price, 3 Availability, 4 Publish; `aria-current="step"`, a border-top segment per step, never colour alone) over `.cfg-grid` (form left, `.cfg-preview` right from 880px, one column below, the preview sticky). The form is a real `<form>`: Enter goes to the next step, errors are focused and written in a `.msg`/`p.error[role=alert]` line, each step heading takes focus when the step changes. Type step = `fieldset.type-options` with radio rows `.type-option` (24px radios, name and one sentence each, the chosen one in `--mint-wash`). Family sizes = `ul.cfg-sizes` (people, price, ticket part per row; 2 columns under 520px) plus a "base price + per extra person" helper in a `details`. The preview is the buyer's own card (`KV_BUNDLE_UI.card`, button off) with "You save X RON" in `--green` under the price. Review step = `dl.summary`. No drag, no hover-only controls.
- **Buyer page by type**: the picker groups the cards under an `h3` per kind (family packs, ticket + food, ticket + merch, food and drinks, other), a family card has a size `<select>` ("2 people: 80.00 RON") before the pack counter, and when the selection holds only food bundles a hint and a "No tickets, food only" `.btn` appear under the selection list; one tap sets the plain ticket count to 0 (the stepper can also go to 0 whenever a bundle brings tickets).
- **Age check** (`age.js`, the end of `bundles.css`, banners in `station.css`, `pos.css`, `scan.css`; words in `kronvenue/age.py`). Buyer: `div.card.age-confirm#age-box[role=group]` between the privacy line and the marketing boxes, one `.field.check` ("I confirm that I am 18 or older", never ticked, 24px box), a hint and a `.msg` line (`#age-msg`) that carries the refusal with the error glyph and takes focus on the box; it is `hidden` until the event has a limit or the selection holds a flagged item. Cards of such bundles say it in a bold `.age-note`; a flagged item in /settings has an `18+` `.badge`; a flagged voucher on the ticket page has the same badge and a "Bring ID" line. Staff: the banner is a boxed block (4px white border on charcoal, 900 weight, 1.8 to 3.2rem) under the status word on the station page (accepted AND already used, the same on the green and the amber screen), in the POS cart above the total, and under the word on the scanner (accepted and already scanned); it is text and a border, never colour alone, and the scanner overlay stays up 3.5 s instead of 1.8 s when it shows. Dashboard: a labelled `<select>` (No limit, 16+, 18+) in every event row, saved on change with a status line.
- **Ticket categories and price cards** (`prices.css`, tokens only; `prices.js` on the event page, `pricecards.js` on `/prices`, `members.js` on `/members`, `pricesdash.js` in dashboard rows; words under `price.*`). Event page: `section.card.prices#prices` sits in the bundles slot; general admission gets one `li.cat-row` per category (name and a dashed `.badge.id-badge` "ID required", the price in `tabular-nums`, the standard `.qty` stepper) and the plain stepper's label and control hide (its `.msg` line stays for "1 to 10 tickets"); reserved seating gets one labelled `<select>` per chosen seat. The member check is a `details.member-box` (card number, e-mail, then the 6-digit code with `autocomplete="one-time-code"`), and a `.card.note.member-on` once it applies. The summary card lists the server's quote in `ul.price-sum` (grouped "2 × Adult") and hides the plain tickets row (`.pc-off`). Ticket stub: `p.ticket-cat` (category, price, badges) on the ink surface. Venue pages: `.pc-page` (tabs from `bundles.css`), editor `fieldset`s with `.pc-rows` grids that wrap at 320px, and the live preview `table.pc-grid` in a `.pc-scroll` box (one table per format: categories by time band; free cells muted). Door: `.result-cat` (bordered line) or the boxed `.result-age.result-idcheck` "Check ID: Student" banner (the age banner's style, overlay 3.5 s); the till shows the same words in `#cart-idcheck`.
- **Station page** (`web/station/`, dark like the scanner, same tokens): login (venue id from `?venue=`, 6-digit code), counter, camera with the mint reticle, manual code, full-screen result: green `.accepted` (check mark, the voucher name, "hand over"), amber `.duplicate` (already used, with the time) and red `.rejected` (invalid, wrong station, void, event over, no connection). ONLINE ONLY: nothing is cached or queued.
- **Marketing opt-ins** (`ext_consent.py`, no stylesheet of its own): `.card.consent#consent[role=group]` under the buyer fields, with `data-version` and `data-lang` (sent back at checkout), two `.field.check` rows `#mk-email` and `#mk-sms` (never `checked`; `#mk-sms` is `disabled` until `event.js` sees a valid phone, and `#mk-sms-hint` then hides) and the `#consent-explain` hint with the privacy link. The venue's card on the dashboard is `section.card#consent-dash` (built by `consentdash.js`, text only). The buyer pages (`/unsubscribe/…`, `/consent/confirm/…`, `/t/<order>/marketing`, `/privacy/…`) are plain `layout()` pages with `.card` / `.card.note` and one POST form each.

## Ticket stub construction

Three techniques, all pure CSS, no images:

1. **True mask** (when the cut position is fixed): used by the event card `.ev`. The stub width is a fixed `--stub: 6.75rem` and the card is a two-column grid, so the perforation sits at `calc(100% - var(--stub))`. Two radial-gradient masks cut half circles at the top and bottom edges (`top / 100% 51%` and `bottom / 100% 51%` so the halves overlap by 2% and no seam shows). The stub fill is a hard-stop linear gradient (`card` then `--stub-bg` mint), the dashed perforation is a 1.5px `repeating-linear-gradient`, and a ring gradient redraws the card border around each notch (`background-origin: border-box`). Same idea for the hero (a repeating mask of half circles along the bottom edge), POS tiles (notches at `50%` height), the receipt (torn bottom) and every mini ticket glyph.
2. **Faked cut with the page colour** (when the cut position depends on content): the tear line above the total and above each QR. A `::before` spans the card edge to edge (`left/right: calc(-1 * var(--card-pad) - 1px)`; on `.ticket .qr`, which already bleeds to the padding box, `-1px`), 24px tall, centred on the divider, with three layers: a left and a right radial gradient (hole filled with `var(--bg)`, a 1px ring in `--cut-ring`) and a dashed 2px line (`--cut-dash`). Because the hole is painted in `--bg`, **stubs must sit directly on the page background**. If you put one on another surface, override `--bg` locally.
3. **Focus**: masks clip outlines outside the box. `.ev` draws its focus ring on the inside (`.ev-title:focus-visible::after`, offset -4px) and POS tiles use `outline-offset: -8px`.

Always provide a `-webkit-mask` twin next to `mask`. In forced-colors and print the masks are removed.

## Accessibility rules

- Text 4.5:1, large text and UI borders 3:1 (see the token table). The focus ring is 3px `--focus`, offset 2px, visible on every interactive element; inside charcoal surfaces it is mint.
- Touch targets: 48px (`.btn`), 52px (fields, quantity stepper), 56px (big), POS 52 to 64px, scanner 52 to 68px.
- Never colour alone: statuses have words, validation has glyphs, steps have check marks, seat states (seatmap.css) have shapes.
- Live regions (`.msg`, `.error`) keep their element in the page when empty (zero height), never `display: none`, so screen readers announce changes.
- Landmarks and the skip link are in `layout()`; do not hide them.
- `prefers-reduced-motion`, `prefers-contrast: more` (POS, scanner), `forced-colors` (masks off, system colours) are handled.
- 320px: no horizontal scroll anywhere (checked with a bounding-box sweep on home, wizard, event, free event, tickets, dashboard, door code, 404, in `ro` and `en`).

## Rules for adding things

- New colour: add it as a token to `:root`, to **both** dark blocks, and re-check its contrast pairs. Never write a hex value inside a component rule (the only literals are brand constants, `#fff` text on ink, and QR white).
- New visible text for the design layer goes through i18n under the `ui.` prefix (registered at the bottom of `kronvenue/pages.py`, Romanian and English together, same placeholders). The table reaches the browser scripts through `/static/i18n.js`, so `KV.t('ui.x')` works. Dynamic values are escaped (`esc()` on the server, `textContent` and `h()` in scripts).
- New component: left-aligned, 4px scale, a radius from the family list above, a visible focus state, a disabled and an error state if it is interactive.
- Money in `tabular-nums`. Codes in `--mono`. Dates and money are never split across lines on purpose (`white-space: nowrap` only on short money cells).
- Keep selectors the scripts rely on working: `#event`, `#buy`, `#qty`, `.qty`, `#qty-minus/plus`, `#sum-*`, `.msg(.bad|.ok|.warn)`, `.error`, `.steps li(.current|.done)`, `.qr`, `.qr-fail`, `.badge`, `.card.stat`, `.card.evrow`, `.actions`, `#welcome`, `.tile`, `.tab`, `.cart-line`, `.result.accepted|duplicate|rejected`, `.status.online|offline|conflict`, `#torch-btn.on`, and everything in `seatmap.css` (`.seatpicker`, `.sp-*`, `--bg --line --muted --fg --focus`).

## Known follow-ups

- `seatmap.css` now keeps its `--sp-*` seat colours on `:root` with the same two dark blocks, so `[data-theme]` works for seats too. Keep it in step with `app.css`.
- The early theme application lives in `common.js` (deferred), so a visitor whose saved theme differs from the OS may see one frame of the other theme. A blocking `<script src>` in the head would remove it, but `tests/test_seating.py` pins the script count of an ordinary event page at 3.
