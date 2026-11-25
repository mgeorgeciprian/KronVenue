"""The hall designer: a KronVenue extension module. A venue designs the room of a seated event from its panel.

Loaded by `kronvenue.api.App` (see `App.EXTENSIONS`). It builds on ext_seating (the generator and the layout routes) and
adds only the pieces the designer page needs:

  GET  /hall/{event_id}          the designer page (a shell: it holds no event data; the browser loads everything with the
                                 venue key from sessionStorage, exactly like /dashboard)
  POST /api/layout/preview       venue key, rate limited: the seats a layout request would give, NOT saved. The same
                                 checks and limits as POST /api/events/{id}/layout (it calls the same function), plus
                                 hand edits (`overrides`) and the stage text (`stage_label`)
  GET  /api/venues/me/halls      venue key: which of my events have a seat layout (the dashboard links to them)

Saving and removing a layout use the existing /api/events/{id}/layout routes (draft events only, enforced there).
Texts: the `hall.*` table below, Romanian and English. Browser side: web/static/hall.js and hall.css.
"""
from __future__ import annotations

import json

from . import ext_seating as es
from . import i18n, pages, pricing
from .api import ID_RE, ApiError, RateLimiter, json_response

# =============================================================================== texts
RO = {
    # --- page
    "hall.title": "Proiectează sala", "hall.back": "Înapoi la panou",
    "hall.key_h": "Autentifică-te cu cheia locației",
    "hall.key_p": "Sala se proiectează cu cheia API a locației. Deschide panoul, introdu cheia și revino aici.",
    "hall.go_dashboard": "Deschide panoul",
    "hall.loading": "Se încarcă sala...",
    "hall.shape_h": "Forma sălii", "hall.f_kind": "Tipul sălii",
    "hall.kind_straight": "Rânduri drepte", "hall.kind_curved": "Rânduri curbate", "hall.kind_fan": "Evantai",
    "hall.kind_amphitheatre": "Amfiteatru", "hall.kind_screening_room": "Sală de cinema (cu ecran)",
    "hall.f_rows": "Rânduri", "hall.f_seats_first_row": "Locuri în primul rând",
    "hall.f_extra_per_row": "Locuri în plus pe fiecare rând", "hall.f_arc_deg": "Arcul rândurilor (grade)",
    "hall.f_aisles": "Culoare (împart rândul în secțiuni)", "hall.f_vip_rows": "Rânduri VIP",
    "hall.f_wheelchair": "Locuri pentru scaun cu rotile",
    "hall.slider": "{name} (glisor)", "hall.range_hint": "Între {lo} și {hi}.",
    "hall.arc_off": "Acest tip de sală are rânduri drepte, fără arc.",
    "hall.stage_h": "Scena sau ecranul", "hall.f_stage": "Text pe scenă sau ecran",
    "hall.stage_hint": "De exemplu SCENA MARE. Lasă gol pentru textul obișnuit. Cel mult {max} de caractere.",
    "hall.f_vip_from": "Rândurile VIP sunt în", "hall.vip_back": "spatele sălii", "hall.vip_front": "fața sălii",
    "hall.price_h": "Prețuri", "hall.price_std": "Loc standard: {price}",
    "hall.price_std_hint": "Este prețul biletului evenimentului.",
    "hall.f_vip_sur": "Supliment VIP (RON)", "hall.vip_hint": "Se adaugă la prețul standard. De exemplu 15 sau 15,50.",
    "hall.vip_price": "Loc VIP: {price}",
    "hall.f_wc_price": "Preț loc pentru scaun cu rotile (RON)",
    "hall.wc_hint": "Lasă gol ca să coste cât un loc standard.", "hall.wc_price": "Loc pentru scaun cu rotile: {price}",
    "hall.map_h": "Harta sălii",
    "hall.map_help": "Apasă pe un loc ca să-i schimbi tipul: standard, VIP, scaun cu rotile, apoi scos din sală. "
                     "De la tastatură: săgețile te mută între locuri, Spațiu sau Enter schimbă tipul.",
    "hall.map_label": "Harta sălii, locuri de proiectat", "hall.tools": "Mărire și modificări",
    "hall.undo": "Anulează", "hall.redo": "Refă",
    "hall.legend": "Legendă", "hall.type_blocked": "Loc scos (nu există)",
    "hall.bulk_h": "Schimbă un rând sau o secțiune", "hall.f_target": "Alege rândul sau secțiunea",
    "hall.f_bulk_type": "Setează tipul", "hall.apply": "Aplică",
    "hall.target_row": "Rândul {row}", "hall.target_section": "Secțiunea {n}",
    "hall.reset_edits": "Șterge modificările de mână",
    "hall.sum_h": "Rezumat", "hall.sum_seats": "{n} locuri", "hall.sum_line": "{type}: {n} × {price}",
    "hall.sum_removed": "Scoase din sală: {n}", "hall.sum_capacity": "Capacitatea locației: {n} de locuri",
    "hall.sum_sum": "Dacă se vând toate locurile",
    "hall.save": "Salvează sala", "hall.remove": "Șterge sala", "hall.dirty": "Modificări nesalvate.",
    "hall.clean": "Sala salvată este la zi.",
    "hall.confirm_yes": "Da, continuă", "hall.confirm_no": "Nu, înapoi",
    # --- browser (js)
    "hall.js_event_price": "Preț standard: {price}",
    "hall.js_ro_published": "Evenimentul este publicat, deci sala nu se mai poate schimba. Mai jos vezi starea fiecărui loc.",
    "hall.js_ro_none": "Acest eveniment nu are locuri numerotate.",
    "hall.js_ro_cancelled": "Evenimentul este anulat: sala nu se mai poate schimba.",
    "hall.js_no_layout": "Evenimentul nu are încă o sală. Alege o formă și salveaz-o.",
    "hall.js_not_found": "Nu am găsit acest eveniment în contul tău.",
    "hall.js_state_counts": "{free} libere, {held} ținute, {sold} vândute",
    "hall.js_state_h": "Starea locurilor",
    "hall.js_rate": "Prea multe previzualizări într-un timp scurt. Reîncerc imediat.",
    "hall.js_dropped": "{n} modificări de mână nu se mai potrivesc cu sala și au fost scoase.",
    "hall.js_live_counts": "{n} locuri: {standard} standard, {vip} VIP, {wheelchair} pentru scaun cu rotile, {removed} scoase.",
    "hall.js_live_seat": "{seat}: {type}.",
    "hall.js_live_bulk": "{target}: {n} locuri schimbate în {type}.",
    "hall.js_live_undo": "Ultima modificare a fost anulată.", "hall.js_live_redo": "Modificarea a fost refăcută.",
    "hall.js_live_reset": "Modificările de mână au fost șterse.",
    "hall.js_seat_aria": "{seat}, {type}. Spațiu schimbă tipul.",
    "hall.js_seat_state": "{seat}, {type}, {state}.",
    "hall.js_w_venue": "Sala are {n} de locuri, mai multe decât capacitatea locației ({cap}). Micșorează sala ca s-o poți salva.",
    "hall.js_w_trial_h": "Peste {max} de locuri nu intră în perioada gratuită",
    "hall.js_w_trial_p": "Un eveniment din perioada gratuită poate avea cel mult {max} de locuri, iar sala are {n}. "
                         "Mai ai {left} evenimente gratuite, așa că sala nu poate fi publicată gratuit. Poți s-o micșorezi "
                         "la cel mult {max} de locuri sau o poți publica ca eveniment cu plată: taxă fixă de {fee} pe "
                         "eveniment, plus comision pe fiecare bilet vândut, fără să consumi un eveniment gratuit.",
    "hall.js_w_trial_paid": "Continuă ca eveniment cu plată",
    "hall.js_w_trial_paid_on": "Ai ales evenimentul cu plată: la publicare se aplică taxa fixă de {fee}, iar un eveniment "
                               "gratuit nu se consumă.",
    "hall.js_w_trial_unpaid": "Renunț la evenimentul cu plată",
    "hall.js_w_paid_note": "Evenimentul se va publica cu plată (taxă fixă de {fee}). Sala are {n} de locuri.",
    "hall.js_saving": "Se salvează sala...",
    "hall.js_saved": "Sala a fost salvată: {n} locuri.",
    "hall.js_save_fail": "Sala nu s-a salvat.",
    "hall.js_price_bad": "Preț valid, de exemplu 15 sau 15,50 (maxim 2 zecimale).",
    "hall.js_remove_q": "Ștergi sala? Evenimentul revine la intrare liberă și rămâne cu {n} de bilete.",
    "hall.js_removed": "Sala a fost ștearsă. Evenimentul este din nou cu intrare liberă.",
    "hall.js_reset_q": "Ștergi cele {n} modificări făcute de mână? Locurile revin la ce a generat forma aleasă.",
    "hall.js_reset_none": "Nu ai nicio modificare de mână.",
    "hall.js_publish_h": "Publică evenimentul",
    "hall.js_publish_p": "Sala este salvată. Publicarea face evenimentul vizibil cumpărătorilor.",
    "hall.js_publish": "Publică evenimentul", "hall.js_publish_paid": "Publică ca eveniment cu plată",
    "hall.js_publish_q": "Publici acum evenimentul {title}? Sala nu se mai poate schimba după publicare.",
    "hall.js_publish_q_paid": "Publici acum evenimentul {title} ca eveniment cu plată (taxă fixă de {fee})? Sala nu se "
                              "mai poate schimba după publicare.",
    "hall.js_publish_save_first": "Salvează mai întâi sala.",
    "hall.js_publishing": "Se publică...", "hall.js_published": "Evenimentul a fost publicat.",
    "hall.js_publish_fail": "Evenimentul nu s-a publicat.",
    # --- dashboard
    "hall.design": "Proiectează sala",
    "hall.view": "Vezi sala", "hall.design_aria": "Proiectează sala pentru {title}",
    "hall.view_aria": "Vezi sala pentru {title}",
}

EN = {
    "hall.title": "Design the hall", "hall.back": "Back to the dashboard",
    "hall.key_h": "Sign in with your venue key",
    "hall.key_p": "The hall is designed with your venue's API key. Open the dashboard, enter the key and come back here.",
    "hall.go_dashboard": "Open the dashboard",
    "hall.loading": "Loading the hall...",
    "hall.shape_h": "Shape of the hall", "hall.f_kind": "Type of hall",
    "hall.kind_straight": "Straight rows", "hall.kind_curved": "Curved rows", "hall.kind_fan": "Fan",
    "hall.kind_amphitheatre": "Amphitheatre", "hall.kind_screening_room": "Screening room (with a screen)",
    "hall.f_rows": "Rows", "hall.f_seats_first_row": "Seats in the first row",
    "hall.f_extra_per_row": "Extra seats on each row", "hall.f_arc_deg": "Arc of the rows (degrees)",
    "hall.f_aisles": "Aisles (they split each row into sections)", "hall.f_vip_rows": "VIP rows",
    "hall.f_wheelchair": "Wheelchair spaces",
    "hall.slider": "{name} (slider)", "hall.range_hint": "Between {lo} and {hi}.",
    "hall.arc_off": "This type of hall has straight rows, so there is no arc.",
    "hall.stage_h": "Stage or screen", "hall.f_stage": "Text on the stage or screen",
    "hall.stage_hint": "For example MAIN STAGE. Leave empty for the usual text. At most {max} characters.",
    "hall.f_vip_from": "The VIP rows are at", "hall.vip_back": "the back of the hall", "hall.vip_front": "the front of the hall",
    "hall.price_h": "Prices", "hall.price_std": "Standard seat: {price}",
    "hall.price_std_hint": "This is the ticket price of the event.",
    "hall.f_vip_sur": "VIP surcharge (RON)", "hall.vip_hint": "Added to the standard price. For example 15 or 15.50.",
    "hall.vip_price": "VIP seat: {price}",
    "hall.f_wc_price": "Price of a wheelchair space (RON)",
    "hall.wc_hint": "Leave empty to charge the standard price.", "hall.wc_price": "Wheelchair space: {price}",
    "hall.map_h": "Hall map",
    "hall.map_help": "Select a seat to change its type: standard, VIP, wheelchair space, then removed from the hall. "
                     "With the keyboard: arrow keys move between seats, Space or Enter changes the type.",
    "hall.map_label": "Hall map, seats to design", "hall.tools": "Zoom and edits",
    "hall.undo": "Undo", "hall.redo": "Redo",
    "hall.legend": "Legend", "hall.type_blocked": "Removed seat (does not exist)",
    "hall.bulk_h": "Change a whole row or section", "hall.f_target": "Choose the row or section",
    "hall.f_bulk_type": "Set the type", "hall.apply": "Apply",
    "hall.target_row": "Row {row}", "hall.target_section": "Section {n}",
    "hall.reset_edits": "Clear hand edits",
    "hall.sum_h": "Summary", "hall.sum_seats": "{n} seats", "hall.sum_line": "{type}: {n} × {price}",
    "hall.sum_removed": "Removed from the hall: {n}", "hall.sum_capacity": "Venue capacity: {n} seats",
    "hall.sum_sum": "If every seat sells",
    "hall.save": "Save the hall", "hall.remove": "Remove the hall", "hall.dirty": "Unsaved changes.",
    "hall.clean": "The saved hall is up to date.",
    "hall.confirm_yes": "Yes, continue", "hall.confirm_no": "No, go back",
    "hall.js_event_price": "Standard price: {price}",
    "hall.js_ro_published": "The event is published, so the hall can no longer be changed. Below is the state of every seat.",
    "hall.js_ro_none": "This event has no numbered seats.",
    "hall.js_ro_cancelled": "The event is cancelled: the hall can no longer be changed.",
    "hall.js_no_layout": "This event has no hall yet. Choose a shape and save it.",
    "hall.js_not_found": "We could not find this event in your account.",
    "hall.js_state_counts": "{free} free, {held} held, {sold} sold",
    "hall.js_state_h": "State of the seats",
    "hall.js_rate": "Too many previews in a short time. Trying again in a moment.",
    "hall.js_dropped": "{n} hand edits no longer fit the hall and were removed.",
    "hall.js_live_counts": "{n} seats: {standard} standard, {vip} VIP, {wheelchair} wheelchair, {removed} removed.",
    "hall.js_live_seat": "{seat}: {type}.",
    "hall.js_live_bulk": "{target}: {n} seats changed to {type}.",
    "hall.js_live_undo": "The last change was undone.", "hall.js_live_redo": "The change was redone.",
    "hall.js_live_reset": "The hand edits were cleared.",
    "hall.js_seat_aria": "{seat}, {type}. Space changes the type.",
    "hall.js_seat_state": "{seat}, {type}, {state}.",
    "hall.js_w_venue": "The hall has {n} seats, more than the capacity of your venue ({cap}). Make it smaller to save it.",
    "hall.js_w_trial_h": "More than {max} seats cannot use the free period",
    "hall.js_w_trial_p": "An event in the free period can have at most {max} seats, and this hall has {n}. You still have "
                         "{left} free events, so the hall cannot be published for free. You can make it smaller (at most "
                         "{max} seats) or publish it as a paid event: a flat fee of {fee} per event plus commission on "
                         "every ticket sold, without using up a free event.",
    "hall.js_w_trial_paid": "Continue as a paid event",
    "hall.js_w_trial_paid_on": "You chose a paid event: publishing applies the flat fee of {fee} and no free event is used up.",
    "hall.js_w_trial_unpaid": "Never mind, no paid event",
    "hall.js_w_paid_note": "The event will be published as a paid event (flat fee {fee}). The hall has {n} seats.",
    "hall.js_saving": "Saving the hall...",
    "hall.js_saved": "The hall was saved: {n} seats.",
    "hall.js_save_fail": "The hall was not saved.",
    "hall.js_price_bad": "A valid price, for example 15 or 15.50 (at most 2 decimals).",
    "hall.js_remove_q": "Remove the hall? The event goes back to general admission and keeps {n} tickets.",
    "hall.js_removed": "The hall was removed. The event is general admission again.",
    "hall.js_reset_q": "Clear the {n} hand edits? The seats go back to what the chosen shape generates.",
    "hall.js_reset_none": "There are no hand edits.",
    "hall.js_publish_h": "Publish the event",
    "hall.js_publish_p": "The hall is saved. Publishing makes the event visible to buyers.",
    "hall.js_publish": "Publish the event", "hall.js_publish_paid": "Publish as a paid event",
    "hall.js_publish_q": "Publish the event {title} now? The hall can no longer be changed after publishing.",
    "hall.js_publish_q_paid": "Publish the event {title} now as a paid event (flat fee {fee})? The hall can no longer be "
                              "changed after publishing.",
    "hall.js_publish_save_first": "Save the hall first.",
    "hall.js_publishing": "Publishing...", "hall.js_published": "The event was published.",
    "hall.js_publish_fail": "The event was not published.",
    "hall.design": "Design hall",
    "hall.view": "View hall", "hall.design_aria": "Design the hall for {title}",
    "hall.view_aria": "View the hall for {title}",
}

i18n.register("hall.", RO, EN)

PARAMS = ("rows", "seats_first_row", "extra_per_row", "arc_deg", "aisles", "vip_rows", "wheelchair")
PREVIEW_LIMIT = (240, 60)    # previews per venue key and minute: a slider drag is ~4 a second, debounced in the browser


def config() -> dict:
    """What hall.js needs to know about layouts, taken from ext_seating so the two never disagree."""
    return {
        "kinds": {k: {"geometry": spec["geometry"], "front": spec["front"], "defaults": spec["defaults"]}
                  for k, spec in es.KINDS.items()},
        "ranges": {k: list(v) for k, v in es.PARAM_RANGES.items()},
        "max_seats": es.MAX_SEATS, "max_label": es.MAX_STAGE_LABEL,
        "free_max": pricing.FREE_EVENT_MAX_TICKETS, "types": list(es.OVERRIDE_TYPES),
    }


# =============================================================================== the page
def _control(lang: str, name: str) -> str:
    lo, hi = es.PARAM_RANGES[name]
    label = pages.L(lang, f"hall.f_{name}")
    default = es.KINDS["straight"]["defaults"].get(name, lo)
    return (f'<div class="field hall-ctl" data-param="{name}">'
            f'<label for="h-n-{name}">{label}</label>'
            f'<div class="hall-pair">'
            f'<input type="range" id="h-r-{name}" min="{lo}" max="{hi}" step="1" value="{default}" '
            f'aria-label="{pages.esc(i18n.tr(lang, "hall.slider", name=i18n.tr(lang, f"hall.f_{name}")))}">'
            f'<input type="number" id="h-n-{name}" inputmode="numeric" min="{lo}" max="{hi}" step="1" value="{default}" '
            f'aria-describedby="h-h-{name} h-m-{name}">'
            f'</div>'
            f'<p class="hint" id="h-h-{name}">{pages.L(lang, "hall.range_hint", lo=lo, hi=hi)}</p>'
            f'<p class="msg" id="h-m-{name}" role="status"></p></div>')


def hall_page(lang: str, event_id: str) -> str:
    """The designer shell. It holds no data of the event: the browser asks the API with the venue key."""
    L, esc = pages.L, pages.esc
    cfg = esc(json.dumps(config(), separators=(",", ":")))
    kinds = "".join(f'<option value="{k}">{L(lang, "hall.kind_" + k)}</option>' for k in es.KINDS)
    controls = "".join(_control(lang, n) for n in PARAMS)
    zoom = "".join(
        f'<button type="button" class="btn small" id="h-zoom-{k}" aria-label="{L(lang, key)}">{sym}</button>'
        for k, key, sym in (("out", "seat.zoom_out", "&minus;"), ("fit", "seat.zoom_fit", "&#9635;"),
                            ("in", "seat.zoom_in", "+")))
    types = "".join(f'<option value="{t}">{L(lang, "hall.type_blocked") if t == "blocked" else L(lang, "seat.type_" + t)}</option>'
                    for t in es.OVERRIDE_TYPES)
    body = f"""
<div id="hall" data-event-id="{esc(event_id)}" data-config="{cfg}">
<p class="hall-back"><a class="btn small" href="/dashboard">{L(lang, 'hall.back')}</a></p>
<h1 id="hall-h">{L(lang, 'hall.title')}</h1>
<p class="muted" id="h-event"></p>
<p class="error" id="h-err" role="alert"></p>

<section id="h-login" class="card" hidden aria-labelledby="h-login-h">
  <h2 id="h-login-h">{L(lang, 'hall.key_h')}</h2>
  <p>{L(lang, 'hall.key_p')}</p>
  <p><a class="btn primary" href="/dashboard">{L(lang, 'hall.go_dashboard')}</a></p>
</section>

<p class="msg" id="h-loading" role="status">{L(lang, 'hall.loading')}</p>
<div id="h-main" hidden>
  <p class="card note" id="h-ro" role="status" hidden></p>
  <div class="hall-grid">
    <div class="hall-side" id="h-side">
      <form class="card" id="h-form" aria-labelledby="h-shape-h" novalidate>
        <h2 id="h-shape-h">{L(lang, 'hall.shape_h')}</h2>
        <div class="field"><label for="h-kind">{L(lang, 'hall.f_kind')}</label><select id="h-kind">{kinds}</select></div>
        {controls}
        <fieldset class="hall-fs">
          <legend>{L(lang, 'hall.stage_h')}</legend>
          <div class="field"><label for="h-stage">{L(lang, 'hall.f_stage')}</label>
            <input type="text" id="h-stage" maxlength="{es.MAX_STAGE_LABEL}" autocomplete="off" aria-describedby="h-stage-hint">
            <p class="hint" id="h-stage-hint">{L(lang, 'hall.stage_hint', max=es.MAX_STAGE_LABEL)}</p></div>
          <div class="field"><label for="h-vipfrom">{L(lang, 'hall.f_vip_from')}</label>
            <select id="h-vipfrom"><option value="back">{L(lang, 'hall.vip_back')}</option>
            <option value="front">{L(lang, 'hall.vip_front')}</option></select></div>
        </fieldset>
        <fieldset class="hall-fs">
          <legend>{L(lang, 'hall.price_h')}</legend>
          <p id="h-std-price" class="hall-price"></p>
          <p class="hint">{L(lang, 'hall.price_std_hint')}</p>
          <div class="field"><label for="h-vip">{L(lang, 'hall.f_vip_sur')}</label>
            <input type="text" id="h-vip" inputmode="decimal" autocomplete="off" value="0" aria-describedby="h-vip-hint h-vip-msg">
            <p class="hint" id="h-vip-hint">{L(lang, 'hall.vip_hint')}</p>
            <p class="msg" id="h-vip-msg" role="status"></p></div>
          <p id="h-vip-price" class="hall-price"></p>
          <div class="field"><label for="h-wc">{L(lang, 'hall.f_wc_price')}</label>
            <input type="text" id="h-wc" inputmode="decimal" autocomplete="off" value="" aria-describedby="h-wc-hint h-wc-msg">
            <p class="hint" id="h-wc-hint">{L(lang, 'hall.wc_hint')}</p>
            <p class="msg" id="h-wc-msg" role="status"></p></div>
          <p id="h-wc-price" class="hall-price"></p>
        </fieldset>
      </form>
    </div>
    <div class="hall-main">
      <section class="card hall-map" id="h-mapcard" aria-labelledby="h-map-h">
        <h2 id="h-map-h">{L(lang, 'hall.map_h')}</h2>
        <p class="hint" id="h-map-help">{L(lang, 'hall.map_help')}</p>
        <ul class="sp-legend" id="h-legend" aria-label="{L(lang, 'hall.legend')}"></ul>
        <div class="sp-tools" role="group" aria-label="{L(lang, 'hall.tools')}">{zoom}
          <button type="button" class="btn small" id="h-undo" disabled>{L(lang, 'hall.undo')}</button>
          <button type="button" class="btn small" id="h-redo" disabled>{L(lang, 'hall.redo')}</button>
        </div>
        <div class="sp-scroll hall-scroll" id="h-scroll"><div id="h-map" class="sp-map"></div></div>
        <p class="msg" id="h-status" role="status"></p>
        <div class="hall-bulk" role="group" aria-labelledby="h-bulk-h" id="h-bulk">
          <h3 id="h-bulk-h">{L(lang, 'hall.bulk_h')}</h3>
          <div class="hall-bulk-row">
            <div class="field"><label for="h-target">{L(lang, 'hall.f_target')}</label><select id="h-target"></select></div>
            <div class="field"><label for="h-bulk-type">{L(lang, 'hall.f_bulk_type')}</label><select id="h-bulk-type">{types}</select></div>
            <button type="button" class="btn" id="h-apply">{L(lang, 'hall.apply')}</button>
          </div>
          <p><button type="button" class="btn small" id="h-reset">{L(lang, 'hall.reset_edits')}</button></p>
        </div>
      </section>
      <section class="card hall-sum" id="h-sumcard" aria-labelledby="h-sum-h">
        <h2 id="h-sum-h">{L(lang, 'hall.sum_h')}</h2>
        <p class="hall-total" id="h-total"></p>
        <ul class="plain hall-lines" id="h-lines"></ul>
        <p class="muted" id="h-cap"></p>
        <div id="h-warn" class="hall-warn" role="status"></div>
        <div id="h-confirm" class="hall-confirm" tabindex="-1" hidden role="group" aria-labelledby="h-confirm-q">
          <p id="h-confirm-q"></p>
          <p><button type="button" class="btn primary" id="h-confirm-yes">{L(lang, 'hall.confirm_yes')}</button>
             <button type="button" class="btn" id="h-confirm-no">{L(lang, 'hall.confirm_no')}</button></p>
        </div>
        <p class="msg" id="h-save-msg" role="status"></p>
        <p class="hall-actions" id="h-actions"><button type="button" class="btn primary big" id="h-save">{L(lang, 'hall.save')}</button>
           <button type="button" class="btn" id="h-remove">{L(lang, 'hall.remove')}</button></p>
        <div id="h-publish" class="hall-publish" hidden>
          <h3 id="h-publish-h"></h3><p id="h-publish-p" class="muted"></p>
          <p><button type="button" class="btn primary" id="h-publish-btn"></button></p>
        </div>
      </section>
    </div>
  </div>
  <p class="hall-sr" id="h-live" role="status" aria-live="polite"></p>
</div>
</div>
"""
    return pages.layout(lang, i18n.tr(lang, "hall.title"), body, scripts=("hall.js",), styles=("seatmap.css", "hall.css"),
                        noindex=True, page="hall")


# =============================================================================== routes
class Hall:
    def __init__(self, app):
        self.app = app
        self.engine = app.engine
        app.rl.setdefault("layout_preview", RateLimiter(*PREVIEW_LIMIT))

    def page(self, req, event_id):
        if not ID_RE.match(event_id):
            raise ApiError(404, "not_found", "api.nf_event")
        return self.app.page(req, hall_page(req.lang, event_id), private=True)

    def preview(self, req):
        """The seats a layout request would give, without saving anything. Venue key required; limited per venue key."""
        app = self.app
        vid = app.venue_id(req)
        limiter = app.rl["layout_preview"]
        limiter.check(vid)
        limiter.add(vid)
        body = req.json()
        layout, dropped = es.layout_from_body(body, preview=True)
        seats = layout["seats"]
        counts = {t: 0 for t in es.OVERRIDE_TYPES}
        for s in seats:
            counts[s["type"]] += 1
        n = len(seats) - counts["blocked"]
        info = {k: layout[k] for k in ("front", "sections", "rows", "bounds", "params", "overrides", "front_label") if k in layout}
        return json_response({"kind": layout["kind"], "seat_count": n, "counts": counts,
                              "flat_fee_bani": pricing.flat_fee(n), "layout": info, "seats": seats,
                              "dropped_overrides": dropped})

    def halls(self, req):
        app = self.app
        vid = app.venue_id(req)
        out = []
        for row in self.engine.venue_dashboard(vid)["events"]:
            info = self.engine.seat_layout(row["event"]["id"])
            if info is not None:
                out.append({"event_id": row["event"]["id"], "seat_count": info["seat_count"], "kind": info["kind"]})
        return json_response({"halls": out})


def routes(app):
    h = Hall(app)
    i = r"([A-Za-z0-9-]{1,64})"
    return [
        ("GET", rf"/hall/{i}", h.page),
        ("POST", r"/api/layout/preview", h.preview),
        ("GET", r"/api/venues/me/halls", h.halls),
    ]
