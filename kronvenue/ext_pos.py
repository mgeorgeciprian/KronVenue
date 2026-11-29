"""KronVenue point of sale (extension): tickets, merch and concessions sold on the spot at the door.

Plugged in by kronvenue.api (`App.EXTENSIONS`): `routes(app)` returns the route table. NOT a bar/restaurant POS: no
tables, tabs or kitchen. The POS never issues fiscal receipts (Romanian cash-register rules are unresolved); every
receipt says so, in both languages.

Tables (created lazily by `ensure_schema`): pos_items, pos_devices, pos_sessions, pos_sales. All money is integer bani.
The merch variants of ext_bundles (merch_variants: sizes, formats) are listed in the catalog and sold here too, from the
SAME stock row as the online shop (a conditional UPDATE in the sale's transaction); a failed sale or a refund puts them back.

Venue manager (header X-Venue-Key)
  GET/PUT    /api/pos/settings         {cash, terminal, fiscal_ack}: how the door takes money (page /door)
  GET/POST   /api/pos/items            GET/PUT/PATCH/DELETE /api/pos/items/{id}   (DELETE = deactivate)
  GET/POST   /api/pos/devices          POST /api/pos/devices/{id}/code (new code, ends sessions)
  DELETE     /api/pos/devices/{id}     (revokes the device and its sessions)
  GET        /api/pos/devices/{id}/shift-report?from=&to=
  GET        /api/pos/sales?device_id=&status=&from=&to=&limit=&offset=
  GET        /api/pos/sales/{id}       POST /api/pos/sales/{id}/refund   (refund is venue-authorised only)
POS staff (header Authorization: Bearer <session>, from a 6-digit device code)
  POST /api/pos/login {venue_id, device_code}   POST /api/pos/logout   GET /api/pos/catalog   GET /api/pos/shift
  POST /api/pos/sales {idempotency_key, method: card|cash, tickets: [{event_id, qty, category?}], items: [{item_id, qty}],
                       admit?, member_token?, use_points?, expected_total_bani?}
  POST /api/pos/quote {tickets, items, member_token, use_points}  (what a member's sale would cost now; nothing held)
  POST /api/pos/member/start, /api/pos/member/verify  (ext_members: the member's code, for this venue)
  GET  /api/pos/sales/{id}  (receipt of a sale of the same venue)
Pages: /pos/ (web/pos/*, the till for staff), /door (the manager's setup: payments, devices; posadmin.js).

How a sale stays safe
  1. One transaction decrements item stock with conditional UPDATEs (never below zero) and writes a 'pending' sale.
  2. Tickets go through the ENGINE (reserve, then confirm_paid with psp_event_id 'pos-<sale id>'), so stock is shared
     with online sales and the oversell guard is the engine's own. No buyer fee is charged at the door; the
     commission rules stay the engine's.
  3. How the money is taken is the venue's choice (pos_settings, set on /door with the fiscal-receipt confirmation):
     cash, or a card on the venue's OWN terminal; both are recorded, the money never passes through KronVenue and the
     venue issues the fiscal receipt with its own cash register. Without the venue's terminal, a card needs a provider
     that can charge a card present (`pos_charge`), or the fake provider in test mode. KRONVENUE_POS_CASH=1 still
     allows cash for every venue of the server.
  5. `"admit": true` on a sale marks its tickets as used at once (the buyer walks in): the door count is right and the
     QR cannot be passed to someone else.
  4. Any failure undoes everything (hold released, stock restored, pending row dropped). A sale stuck in 'pending'
     (process died) is undone by the sweeper after STALE_SALE_SECONDS.
  6. A member checked by code at the till gets the member price, and can pay with points, on the tickets of events with
     a price card. The till first asks /api/pos/quote (worked out like the sale, order by order) and shows that total;
     the sale carries it as `expected_total_bani` and takes nothing when it would come to another amount.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import secrets
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from . import age, api, db, i18n, pages
from .api import ID_RE, IDEM_RE, ApiError, RateLimiter, Response, html_response, json_response
from .engine import MAX_QTY as ENGINE_ORDER_MAX  # the engine sells at most this many tickets per order
from .engine import EngineError

log = logging.getLogger("kronvenue")

POS_DIR = api.WEB_DIR / "pos"

CASH_ENV = "KRONVENUE_POS_CASH"
SESSION_SECONDS = 12 * 3600
MAX_FAILURES = 5                 # wrong device codes per venue per window
FAIL_WINDOW_SECONDS = 600
STALE_SALE_SECONDS = 900         # a pending sale older than this is undone by the sweeper
SWEEP_EVERY_SECONDS = 15
MAX_TICKETS_PER_LINE = 50
MAX_ITEM_QTY = 99
MAX_LINES = 30
MAX_DEVICES = 20                 # active devices per venue
MAX_ITEMS = 500                  # items per venue
MAX_PRICE_BANI = 10_000_000
MAX_STOCK = 1_000_000
BUYER_DOMAIN = "pos.kronvenue.invalid"   # POS buyers have no email: one unique, undeliverable address per order
METHODS = ("card", "cash")
CATEGORIES = ("merch", "concession")
REPORT_CATEGORIES = ("ticket", "merch", "concession")

# --------------------------------------------------------------------------- texts (Romanian and English)

_RO = {
    # --- page and login
    "pos.title": "Casă", "pos.brand": "KronVenue Casă", "pos.skip": "Sari la conținut",
    "pos.login_h": "Autentificare casă",
    "pos.login_p": "Introdu codul de 6 cifre al dispozitivului, primit de la managerul locației.",
    "pos.f_venue": "ID locație", "pos.f_venue_hint": "Se completează singur din linkul primit de la manager.",
    "pos.f_code": "Cod dispozitiv (6 cifre)", "pos.btn_login": "Intră", "pos.btn_logout": "Ieși",
    "pos.js_need_both": "Completează ID-ul locației și codul de 6 cifre.",
    "pos.session_gone": "Sesiunea s-a încheiat. Autentifică-te din nou.",
    # --- catalog
    "pos.tabs_aria": "Categorii", "pos.cat_ticket": "Bilete", "pos.cat_merch": "Marfă",
    "pos.cat_concession": "Gustări și băuturi",
    "pos.none_tickets": "Nu sunt evenimente cu bilete la vânzare astăzi.",
    "pos.none_items": "Niciun articol în această categorie.",
    "pos.left_n": "{n} rămase", "pos.stock_n": "stoc {n}", "pos.sold_out": "Epuizat",
    "pos.when_at": "ora {time}",
    # --- cart and payment
    "pos.cart_h": "Coș", "pos.cart_empty": "Coșul este gol. Atinge un articol sau un eveniment ca să-l adaugi.",
    "pos.total": "Total", "pos.btn_charge": "Încasează", "pos.btn_clear": "Golește coșul",
    "pos.qty_less": "Mai puțin: {name}", "pos.qty_more": "Mai mult: {name}",
    "pos.pay_h": "Plată", "pos.pay_due": "De plătit", "pos.pay_choose": "Alege metoda de plată.",
    "pos.pay_card": "Card", "pos.pay_cash": "Numerar",
    "pos.pay_cash_off": "Numerarul nu este pornit: managerul îl poate porni din Panou, la Casa de la ușă.",
    "pos.pay_terminal_note": "Card: încasează întâi suma pe terminalul locației, apoi apasă Card.",
    "pos.pay_admit": "Intră acum: biletele se marchează scanate (cumpărătorul intră direct).",
    "pos.receipt_admitted": "A intrat",
    "pos.method_terminal": "Card (terminalul locației)",
    "pos.pay_test_note": "Mod test: plata cu cardul este simulată, nu se mută bani.",
    "pos.pay_no_card": "Cardul nu este pornit: managerul poate porni plata pe terminalul locației din Panou, la Casa de la ușă.",
    "pos.pay_working": "Se procesează vânzarea...", "pos.btn_back_cart": "Înapoi la coș",
    # --- receipt
    "pos.receipt_h": "Confirmare vânzare",
    "pos.receipt_label": "Nu este bon fiscal / Not a fiscal receipt",
    "pos.receipt_note": "Nu este bon fiscal. Locația trebuie să emită bonul fiscal cu casa de marcat proprie, "
                        "acolo unde legea o cere.",
    "pos.receipt_no": "Nr.", "pos.receipt_when": "Data", "pos.receipt_method": "Plată",
    "pos.receipt_total": "Total", "pos.receipt_vat": "Din care TVA (articole)",
    "pos.receipt_tickets_h": "Bilete: arată codul QR la intrare",
    "pos.receipt_ticket": "Bilet {n}", "pos.receipt_qr": "Cod QR pentru biletul {n}",
    "pos.receipt_noqr": "Codul QR nu s-a putut afișa. Folosește codul text.",
    "pos.receipt_refunded": "RAMBURSAT", "pos.receipt_void": "Anulat",
    "pos.btn_new_sale": "Vânzare nouă", "pos.btn_print": "Tipărește",
    "pos.method_card": "Card", "pos.method_cash": "Numerar",
    # --- shift summary
    "pos.btn_shift": "Tură", "pos.btn_back": "Înapoi",
    "pos.shift_h": "Sumar tură", "pos.shift_p": "Vânzările de astăzi de pe acest dispozitiv.",
    "pos.shift_sales": "Vânzări", "pos.shift_total": "Încasat",
    "pos.shift_by_method": "După metoda de plată", "pos.shift_by_cat": "După categorie",
    "pos.shift_tickets": "Bilete vândute", "pos.shift_items": "Articole vândute",
    "pos.shift_refunded": "Rambursate", "pos.shift_recent": "Ultimele vânzări",
    "pos.shift_none": "Nicio vânzare încă.", "pos.shift_open": "Deschide",
    # --- API errors
    "pos.err_login": "Locație sau cod de dispozitiv invalid.",
    "pos.err_cash_disabled": "Plata în numerar este dezactivată: regulile pentru casa de marcat nu sunt rezolvate "
                             "încă. Folosește cardul.",
    "pos.err_card_unavailable": "Plata cu cardul nu este disponibilă pe acest server.",
    "pos.err_card_declined": "Cardul a fost refuzat. Nu s-a vândut nimic.",
    "pos.err_total_changed": "Totalul s-a schimbat între timp. Nu s-a vândut nimic: verifică suma nouă și încasează din nou.",
    "pos.mem_h": "Membru {name}",
    "pos.mem_q": "Cumpărătorul are card de membru?",
    "pos.mem_card": "Numărul cardului", "pos.mem_email": "Emailul de pe card",
    "pos.mem_send": "Trimite codul", "pos.mem_sent": "Dacă datele sunt ale unui membru, codul a plecat la {email}. Cere-i cele 6 cifre.",
    "pos.mem_code": "Codul de 6 cifre", "pos.mem_verify": "Verifică", "pos.mem_again": "Alt card",
    "pos.mem_on": "Membru {tier}: {n} puncte.",
    "pos.mem_points": "Plătește cu punctele (valorează {value})",
    "pos.mem_off": "Fără membru",
    "pos.mem_quoting": "Se calculează prețul de membru...",
    "pos.mem_line_member": "Bilete cu preț de membru: {n}",
    "pos.mem_line_points": "Puncte folosite: {n} (−{value})",
    "pos.mem_cats_only": "Prețul de membru și punctele se aplică doar biletelor cu categorii.",
    "pos.receipt_points": "Plătit cu puncte",
    "pos.err_empty_cart": "Coșul este gol.", "pos.err_bad_cart": "Coșul trimis nu este valid.",
    "pos.err_too_many_lines": "Prea multe linii în coș (maxim {n}).",
    "pos.err_item_unavailable": "Articolul nu mai este disponibil: {name}.",
    "pos.err_out_of_stock": "Stoc insuficient: {name}.",
    "pos.err_event_unavailable": "Evenimentul nu este disponibil pentru vânzare la casă.",
    "pos.err_event_private": "Evenimentele private nu se vând la casă.",
    "pos.err_event_seated": "{title} are locuri numerotate, iar la casă nu se poate alege un loc. Biletele se vând doar "
                            "online: cumpărătorul își alege locul pe harta sălii, de pe pagina evenimentului.",
    "pos.err_event_started": "Evenimentul a început deja: {title}.",
    "pos.err_sold_out": "Nu mai sunt bilete: {title}.",
    "pos.err_sale_in_progress": "Vânzarea este în curs. Încearcă din nou peste câteva secunde.",
    "pos.err_idem_reuse": "Cheia vânzării a fost deja folosită cu un alt coș.",
    "pos.err_nf_item": "Articolul nu există.", "pos.err_nf_device": "Dispozitivul nu există.",
    "pos.err_nf_sale": "Vânzarea nu există.",
    "pos.err_not_refundable": "Această vânzare nu poate fi rambursată.",
    "pos.err_device_limit": "Ai atins limita de {n} dispozitive active.",
    "pos.err_item_limit": "Ai atins limita de {n} articole.",
    "pos.err_stock_delta": "Stocul nu poate fi ajustat: articolul nu are stoc urmărit sau stocul ar deveni negativ.",
    # --- API validation
    "pos.v_name": "Numele este obligatoriu (maxim {n} de caractere).",
    "pos.v_device_name": "Numele dispozitivului este obligatoriu (maxim {n} de caractere).",
    "pos.v_category": "Categoria trebuie să fie merch sau concession.",
    "pos.v_price": "Prețul trebuie să fie un număr întreg de bani între {lo} și {hi}.",
    "pos.v_vat": "Cota TVA (în sutimi de procent, 900 = 9%) trebuie să fie un număr întreg între {lo} și {hi}.",
    "pos.v_stock": "Stocul trebuie să fie un număr întreg între {lo} și {hi}, sau null dacă nu îl urmărești.",
    "pos.v_stock_delta": "Ajustarea stocului trebuie să fie un număr întreg între {lo} și {hi}.",
    "pos.v_stock_both": "Trimite fie stock, fie stock_delta, nu pe amândouă.",
    "pos.v_active": "active trebuie să fie true sau false.",
    "pos.v_method": "Metoda de plată trebuie să fie card sau cash.",
    "pos.v_status": "Starea trebuie să fie paid sau refunded.",
    "pos.v_time": "Data trebuie să fie în format ISO-8601, de exemplu 2030-06-01T00:00:00Z.",
    "pos.v_range": "Valoarea trebuie să fie un număr întreg între {lo} și {hi}.",
}

# --- the manager's page /door (posadmin.js)
_ADM_RO = {
    "posadm.h": "Casa de la ușă",
    "posadm.lead": "Vinde bilete, merch și băuturi la intrare de pe orice telefon sau tabletă. Biletele vândute la ușă "
                   "sunt aceleași ca online: un singur stoc, fără vânzări peste capacitate.",
    "posadm.login": "Intră mai întâi în Panou cu cheia locației.", "posadm.login_link": "Mergi la Panou",
    "posadm.pay_h": "1. Cum încasezi la ușă",
    "posadm.pay_p": "Banii încasați la ușă nu trec prin KronVenue: îi primești direct, în numerar sau pe terminalul tău "
                    "de card. Casa KronVenue înregistrează vânzarea și emite biletele. Comisionul pentru biletele "
                    "vândute la ușă se facturează lunar.",
    "posadm.cash": "Numerar",
    "posadm.terminal": "Card, pe terminalul locației (POS-ul băncii tale)",
    "posadm.ack": "Confirm că emitem bonul fiscal cu casa de marcat a locației pentru fiecare vânzare la ușă. Confirmarea "
                  "KronVenue nu este bon fiscal.",
    "posadm.save": "Salvează",
    "posadm.saved": "Salvat. Casa vede schimbarea la următoarea vânzare.",
    "posadm.e_input": "Trimite cash și terminal ca true sau false.",
    "posadm.e_ack": "Ca să pornești numerarul sau cardul, bifează confirmarea despre bonul fiscal.",
    "posadm.dev_h": "2. Dispozitivele casei",
    "posadm.dev_p": "Fiecare telefon sau tabletă de la intrare are un nume și un cod de 6 cifre. Codul se vede o singură "
                    "dată; dacă îl pierzi, generezi altul.",
    "posadm.dev_name": "Numele dispozitivului", "posadm.dev_ph": "Intrare principală",
    "posadm.dev_add": "Adaugă dispozitiv",
    "posadm.dev_none": "Niciun dispozitiv încă.",
    "posadm.dev_last": "ultima intrare: {when}", "posadm.dev_never": "nu a intrat încă",
    "posadm.dev_code": "Cod nou", "posadm.dev_remove": "Scoate",
    "posadm.dev_removed": "Dispozitivul a fost scos; sesiunile lui s-au închis.",
    "posadm.code_h": "Codul pentru {name}",
    "posadm.code_link": "Pe dispozitiv, deschide:",
    "posadm.code_once": "Notează codul acum: nu se mai afișează. Un cod nou închide sesiunile vechi.",
    "posadm.open_h": "4. Deschide casa",
    "posadm.items_h": "3. Ce vinzi la ușă: gustări, băuturi, marfă",
    "posadm.items_p": "Articolele apar în casă la „Gustări și băuturi” și „Marfă”. Marfa cu mărimi, vândută și online, se "
                      "adaugă din Setări, la Marfă, și apare singură și aici, în casă.",
    "posadm.items_none": "Niciun articol încă.",
    "posadm.it_name": "Denumire", "posadm.it_name_ph": "Bere 0,5 l",
    "posadm.it_cat": "Categorie", "posadm.cat_concession": "Gustări și băuturi", "posadm.cat_merch": "Marfă",
    "posadm.it_price": "Preț (RON, cu TVA)",
    "posadm.it_vat": "Cota TVA de pe bonul fiscal",
    "posadm.it_vat_hint": "Cota o confirmă contabilul tău; casa doar o arată pe confirmarea vânzării.",
    "posadm.vat_0": "0% (neplătitor de TVA)",
    "posadm.it_stock": "Stoc (gol = nu urmăresc stocul)",
    "posadm.it_add": "Adaugă articolul",
    "posadm.it_save": "Salvează", "posadm.it_edit": "Modifică", "posadm.it_off": "Scoate din casă",
    "posadm.it_on": "Pune înapoi în casă", "posadm.it_cancel": "Renunț",
    "posadm.it_line": "{price} · TVA {vat} · {stock}",
    "posadm.it_stock_n": "stoc {n}", "posadm.it_stock_free": "fără stoc urmărit",
    "posadm.it_inactive": "scos din casă",
    "posadm.it_saved": "Articolul a fost salvat.",
    "posadm.e_price": "Scrie prețul în lei, de exemplu 12 sau 12,50.",
    "posadm.e_stock": "Stocul este un număr întreg, de la 0 în sus, sau gol.",
    "posadm.sales_h": "5. Vânzările de la ușă",
    "posadm.sales_p": "Ultimele vânzări ale caselor tale. La o rambursare dai tu banii înapoi (numerar sau pe terminal); "
                      "casa face biletele nevalabile și pune stocul la loc.",
    "posadm.sales_none": "Nicio vânzare la ușă încă.",
    "posadm.sales_load": "Reîncarcă",
    "posadm.sale_line": "{when} · nr. {number} · {device} · {method} · {total}",
    "posadm.sale_refunded": "rambursată",
    "posadm.sale_refund": "Rambursează",
    "posadm.sale_ask": "Rambursezi vânzarea nr. {number} ({total})? Dai banii înapoi tu, în numerar sau pe terminal; biletele "
                       "ei devin nevalabile, iar stocul revine.",
    "posadm.sale_yes": "Da, rambursează {total}",
    "posadm.sale_done": "Vânzarea nr. {number} a fost rambursată.",
    "posadm.m_cash": "numerar", "posadm.m_card": "card", "posadm.m_terminal": "card pe terminal",
    "posadm.open_1": "Pe telefonul sau tableta de la intrare, deschide linkul casei (de mai jos sau din codul de mai sus).",
    "posadm.open_2": "Introdu codul de 6 cifre al dispozitivului.",
    "posadm.open_3": "Alege biletele, încasează, iar cumpărătorul primește codul QR pe ecran sau tipărit. Cu „Intră acum”, "
                     "biletele se marchează direct ca scanate.",
    "posadm.open_btn": "Deschide casa",
}
_ADM_EN = {
    "posadm.h": "Door till",
    "posadm.lead": "Sell tickets, merch and drinks at the door from any phone or tablet. Door tickets are the same as "
                   "online ones: one stock, no selling over capacity.",
    "posadm.login": "Sign in to the Dashboard first, with the venue key.", "posadm.login_link": "Go to the Dashboard",
    "posadm.pay_h": "1. How you take money at the door",
    "posadm.pay_p": "Money taken at the door does not go through KronVenue: you get it directly, in cash or on your own "
                    "card terminal. The KronVenue till records the sale and issues the tickets. The commission on door "
                    "tickets is invoiced monthly.",
    "posadm.cash": "Cash",
    "posadm.terminal": "Card, on the venue's terminal (your bank's card reader)",
    "posadm.ack": "We confirm that we issue the fiscal receipt with the venue's cash register for every door sale. The "
                  "KronVenue confirmation is not a fiscal receipt.",
    "posadm.save": "Save",
    "posadm.saved": "Saved. The till sees the change at its next sale.",
    "posadm.e_input": "Send cash and terminal as true or false.",
    "posadm.e_ack": "To turn on cash or card, tick the fiscal receipt confirmation.",
    "posadm.dev_h": "2. Till devices",
    "posadm.dev_p": "Every phone or tablet at the door has a name and a 6-digit code. The code shows once; if you lose "
                    "it, make a new one.",
    "posadm.dev_name": "Device name", "posadm.dev_ph": "Main entrance",
    "posadm.dev_add": "Add device",
    "posadm.dev_none": "No devices yet.",
    "posadm.dev_last": "last sign-in: {when}", "posadm.dev_never": "not signed in yet",
    "posadm.dev_code": "New code", "posadm.dev_remove": "Remove",
    "posadm.dev_removed": "The device was removed; its sessions are closed.",
    "posadm.code_h": "The code for {name}",
    "posadm.code_link": "On the device, open:",
    "posadm.code_once": "Write the code down now: it is not shown again. A new code ends the old sessions.",
    "posadm.open_h": "4. Open the till",
    "posadm.items_h": "3. What you sell at the door: snacks, drinks, merch",
    "posadm.items_p": "Items show in the till under \u201cSnacks and drinks\u201d and \u201cMerch\u201d. Merch with "
                      "sizes, sold online too, is added in Settings under Merch and shows in the till by itself.",
    "posadm.items_none": "No items yet.",
    "posadm.it_name": "Name", "posadm.it_name_ph": "Beer 0.5 l",
    "posadm.it_cat": "Category", "posadm.cat_concession": "Snacks and drinks", "posadm.cat_merch": "Merch",
    "posadm.it_price": "Price (RON, VAT included)",
    "posadm.it_vat": "VAT rate on the fiscal receipt",
    "posadm.it_vat_hint": "Your accountant confirms the rate; the till only shows it on the sale confirmation.",
    "posadm.vat_0": "0% (not VAT registered)",
    "posadm.it_stock": "Stock (empty = not tracked)",
    "posadm.it_add": "Add the item",
    "posadm.it_save": "Save", "posadm.it_edit": "Edit", "posadm.it_off": "Take out of the till",
    "posadm.it_on": "Put back in the till", "posadm.it_cancel": "Cancel",
    "posadm.it_line": "{price} · VAT {vat} · {stock}",
    "posadm.it_stock_n": "stock {n}", "posadm.it_stock_free": "stock not tracked",
    "posadm.it_inactive": "out of the till",
    "posadm.it_saved": "The item was saved.",
    "posadm.e_price": "Write the price in lei, for example 12 or 12.50.",
    "posadm.e_stock": "The stock is a whole number from 0 up, or empty.",
    "posadm.sales_h": "5. Door sales",
    "posadm.sales_p": "The latest sales of your tills. For a refund you give the money back yourself (cash or on the "
                      "terminal); the till voids the tickets and puts the stock back.",
    "posadm.sales_none": "No door sales yet.",
    "posadm.sales_load": "Reload",
    "posadm.sale_line": "{when} · no. {number} · {device} · {method} · {total}",
    "posadm.sale_refunded": "refunded",
    "posadm.sale_refund": "Refund",
    "posadm.sale_ask": "Refund sale no. {number} ({total})? You give the money back yourself, in cash or on the terminal; "
                       "its tickets stop being valid and the stock goes back.",
    "posadm.sale_yes": "Yes, refund {total}",
    "posadm.sale_done": "Sale no. {number} was refunded.",
    "posadm.m_cash": "cash", "posadm.m_card": "card", "posadm.m_terminal": "card on the terminal",
    "posadm.open_1": "On the phone or tablet at the door, open the till link (below, or from the code above).",
    "posadm.open_2": "Enter the device's 6-digit code.",
    "posadm.open_3": "Pick the tickets, take the money, and the buyer gets the QR code on screen or printed. With "
                     "\u201cAdmit now\u201d the tickets are marked as scanned straight away.",
    "posadm.open_btn": "Open the till",
}

_EN = {
    "pos.title": "Point of sale", "pos.brand": "KronVenue POS", "pos.skip": "Skip to content",
    "pos.login_h": "POS login",
    "pos.login_p": "Enter the 6-digit device code your venue manager gave you.",
    "pos.f_venue": "Venue ID", "pos.f_venue_hint": "Filled in automatically from the link your manager gave you.",
    "pos.f_code": "Device code (6 digits)", "pos.btn_login": "Log in", "pos.btn_logout": "Log out",
    "pos.js_need_both": "Enter the venue ID and the 6-digit code.",
    "pos.session_gone": "Your session ended. Please log in again.",
    "pos.tabs_aria": "Categories", "pos.cat_ticket": "Tickets", "pos.cat_merch": "Merch",
    "pos.cat_concession": "Concessions",
    "pos.none_tickets": "No events with tickets on sale today.",
    "pos.none_items": "No items in this category.",
    "pos.left_n": "{n} left", "pos.stock_n": "stock {n}", "pos.sold_out": "Sold out",
    "pos.when_at": "at {time}",
    "pos.cart_h": "Cart", "pos.cart_empty": "The cart is empty. Tap an item or an event to add it.",
    "pos.total": "Total", "pos.btn_charge": "Charge", "pos.btn_clear": "Clear cart",
    "pos.qty_less": "Less: {name}", "pos.qty_more": "More: {name}",
    "pos.pay_h": "Payment", "pos.pay_due": "Amount due", "pos.pay_choose": "Choose the payment method.",
    "pos.pay_card": "Card", "pos.pay_cash": "Cash",
    "pos.pay_cash_off": "Cash is not turned on: the manager can turn it on in the Dashboard, under Door till.",
    "pos.pay_terminal_note": "Card: first take the amount on the venue's terminal, then press Card.",
    "pos.pay_admit": "Admit now: the tickets are marked as scanned (the buyer walks straight in).",
    "pos.receipt_admitted": "Admitted",
    "pos.method_terminal": "Card (venue terminal)",
    "pos.pay_test_note": "Test mode: card payments are simulated, no money moves.",
    "pos.pay_no_card": "Card is not turned on: the manager can turn on payments on the venue's terminal in the Dashboard, under Door till.",
    "pos.pay_working": "Processing the sale...", "pos.btn_back_cart": "Back to cart",
    "pos.receipt_h": "Sale receipt",
    "pos.receipt_label": "Not a fiscal receipt / Nu este bon fiscal",
    "pos.receipt_note": "This is not a fiscal receipt. The venue must issue the fiscal receipt with its own "
                        "cash register where the law requires it.",
    "pos.receipt_no": "No.", "pos.receipt_when": "Date", "pos.receipt_method": "Payment",
    "pos.receipt_total": "Total", "pos.receipt_vat": "Of which VAT (items)",
    "pos.receipt_tickets_h": "Tickets: show the QR code at the door",
    "pos.receipt_ticket": "Ticket {n}", "pos.receipt_qr": "QR code for ticket {n}",
    "pos.receipt_noqr": "The QR code could not be drawn. Use the text code.",
    "pos.receipt_refunded": "REFUNDED", "pos.receipt_void": "Void",
    "pos.btn_new_sale": "New sale", "pos.btn_print": "Print",
    "pos.method_card": "Card", "pos.method_cash": "Cash",
    "pos.btn_shift": "Shift", "pos.btn_back": "Back",
    "pos.shift_h": "Shift summary", "pos.shift_p": "Today's sales from this device.",
    "pos.shift_sales": "Sales", "pos.shift_total": "Collected",
    "pos.shift_by_method": "By payment method", "pos.shift_by_cat": "By category",
    "pos.shift_tickets": "Tickets sold", "pos.shift_items": "Items sold",
    "pos.shift_refunded": "Refunded", "pos.shift_recent": "Latest sales",
    "pos.shift_none": "No sales yet.", "pos.shift_open": "Open",
    "pos.err_login": "Invalid venue or device code.",
    "pos.err_cash_disabled": "Cash payments are turned off: the cash-register rules are not settled yet. "
                             "Use card.",
    "pos.err_card_unavailable": "Card payments are not available on this server.",
    "pos.err_card_declined": "The card was declined. Nothing was sold.",
    "pos.err_total_changed": "The total changed meanwhile. Nothing was sold: check the new amount and take the payment again.",
    "pos.mem_h": "{name} member",
    "pos.mem_q": "Does the buyer have a member card?",
    "pos.mem_card": "Card number", "pos.mem_email": "E-mail on the card",
    "pos.mem_send": "Send the code", "pos.mem_sent": "If these are a member's details, the code went to {email}. Ask for the 6 digits.",
    "pos.mem_code": "The 6-digit code", "pos.mem_verify": "Check", "pos.mem_again": "Another card",
    "pos.mem_on": "{tier} member: {n} points.",
    "pos.mem_points": "Pay with points (worth {value})",
    "pos.mem_off": "No member",
    "pos.mem_quoting": "Working out the member price...",
    "pos.mem_line_member": "Tickets at the member price: {n}",
    "pos.mem_line_points": "Points used: {n} (−{value})",
    "pos.mem_cats_only": "The member price and points apply only to tickets with categories.",
    "pos.receipt_points": "Paid with points",
    "pos.err_empty_cart": "The cart is empty.", "pos.err_bad_cart": "The cart that was sent is not valid.",
    "pos.err_too_many_lines": "Too many lines in the cart (max {n}).",
    "pos.err_item_unavailable": "The item is no longer available: {name}.",
    "pos.err_out_of_stock": "Not enough stock: {name}.",
    "pos.err_event_unavailable": "The event is not available for sale at the door.",
    "pos.err_event_private": "Private events cannot be sold at the door.",
    "pos.err_event_seated": "{title} has numbered seats, and the till cannot choose a seat. Tickets for it are sold only "
                            "online: the buyer picks a seat on the seat map of the event page.",
    "pos.err_event_started": "The event has already started: {title}.",
    "pos.err_sold_out": "No tickets left: {title}.",
    "pos.err_sale_in_progress": "The sale is still in progress. Try again in a few seconds.",
    "pos.err_idem_reuse": "That sale key was already used with a different cart.",
    "pos.err_nf_item": "The item does not exist.", "pos.err_nf_device": "The device does not exist.",
    "pos.err_nf_sale": "The sale does not exist.",
    "pos.err_not_refundable": "This sale cannot be refunded.",
    "pos.err_device_limit": "You reached the limit of {n} active devices.",
    "pos.err_item_limit": "You reached the limit of {n} items.",
    "pos.err_stock_delta": "The stock cannot be adjusted: the item has no tracked stock or it would go negative.",
    "pos.v_name": "The name is required (max {n} characters).",
    "pos.v_device_name": "The device name is required (max {n} characters).",
    "pos.v_category": "The category must be merch or concession.",
    "pos.v_price": "The price must be a whole number of bani between {lo} and {hi}.",
    "pos.v_vat": "The VAT rate (in hundredths of a percent, 900 = 9%) must be a whole number between {lo} and {hi}.",
    "pos.v_stock": "Stock must be a whole number between {lo} and {hi}, or null if you do not track it.",
    "pos.v_stock_delta": "The stock adjustment must be a whole number between {lo} and {hi}.",
    "pos.v_stock_both": "Send either stock or stock_delta, not both.",
    "pos.v_active": "active must be true or false.",
    "pos.v_method": "The payment method must be card or cash.",
    "pos.v_status": "The status must be paid or refunded.",
    "pos.v_time": "The date must be ISO-8601, for example 2030-06-01T00:00:00Z.",
    "pos.v_range": "The value must be a whole number between {lo} and {hi}.",
}

if "pos.title" not in i18n.RO:  # import-time registration; guarded so a reload cannot raise
    i18n.register("pos.", _RO, _EN)
    i18n.register("posadm.", _ADM_RO, _ADM_EN)


# --------------------------------------------------------------------------- schema

SCHEMA = """
CREATE TABLE IF NOT EXISTS pos_items (
  id           TEXT PRIMARY KEY,
  venue_id     TEXT NOT NULL REFERENCES venues(id),
  name         TEXT NOT NULL,
  category     TEXT NOT NULL CHECK (category IN ('merch','concession')),
  price_bani   INTEGER NOT NULL CHECK (price_bani >= 0),
  vat_rate_bps INTEGER NOT NULL CHECK (vat_rate_bps BETWEEN 0 AND 10000),
  stock        INTEGER CHECK (stock IS NULL OR stock >= 0),
  active       INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0,1)),
  created_at   TEXT NOT NULL,
  updated_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS pos_items_venue ON pos_items (venue_id, active, category, name);

CREATE TABLE IF NOT EXISTS pos_devices (
  id            TEXT PRIMARY KEY,
  venue_id      TEXT NOT NULL REFERENCES venues(id),
  name          TEXT NOT NULL,
  code_hash     TEXT NOT NULL,
  active        INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0,1)),
  created_at    TEXT NOT NULL,
  last_login_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS pos_devices_code ON pos_devices (venue_id, code_hash) WHERE active = 1;
CREATE INDEX IF NOT EXISTS pos_devices_venue ON pos_devices (venue_id);

CREATE TABLE IF NOT EXISTS pos_sessions (
  token_hash TEXT PRIMARY KEY,
  device_id  TEXT NOT NULL REFERENCES pos_devices(id),
  venue_id   TEXT NOT NULL,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS pos_sessions_device ON pos_sessions (device_id);

CREATE TABLE IF NOT EXISTS pos_sales (
  id              TEXT PRIMARY KEY,
  venue_id        TEXT NOT NULL REFERENCES venues(id),
  device_id       TEXT NOT NULL REFERENCES pos_devices(id),
  idempotency_key TEXT NOT NULL,
  cart_sig        TEXT NOT NULL,
  lines           TEXT NOT NULL,
  subtotal_bani   INTEGER NOT NULL CHECK (subtotal_bani >= 0),
  method          TEXT NOT NULL CHECK (method IN ('card','cash')),
  status          TEXT NOT NULL CHECK (status IN ('pending','paid','refunded')),
  payment_ref     TEXT,
  created_at      TEXT NOT NULL,
  paid_at         TEXT,
  refunded_at     TEXT,
  UNIQUE (device_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS pos_sales_venue ON pos_sales (venue_id, created_at);
CREATE INDEX IF NOT EXISTS pos_sales_device ON pos_sales (device_id, created_at);
CREATE TABLE IF NOT EXISTS pos_settings (
  venue_id      TEXT PRIMARY KEY REFERENCES venues(id),
  cash          INTEGER NOT NULL DEFAULT 0 CHECK (cash IN (0, 1)),
  terminal      INTEGER NOT NULL DEFAULT 0 CHECK (terminal IN (0, 1)),
  fiscal_ack_at TEXT,
  updated_at    TEXT NOT NULL
);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the POS tables if they do not exist (idempotent, safe to call on every start)."""
    conn.executescript(SCHEMA)


# --------------------------------------------------------------------------- small helpers

_CATEGORY_RE = re.compile(r"^[a-z][a-z0-9_-]{0,23}$")   # a ticket category key of a price card (kronvenue/price_rules.py)

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f  ]+")


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _same(a: str | None, b: str | None) -> bool:
    return a is not None and b is not None and hmac.compare_digest(a.encode(), b.encode())


def _round_div(n: int, d: int) -> int:
    return (n + d // 2) // d


def _vat_included(gross_bani: int, rate_bps: int) -> int:
    """VAT contained in a price that already includes it."""
    return _round_div(gross_bani * rate_bps, 10_000 + rate_bps)


def _variant_name(row) -> str:
    """'Tricou (M)': what the till shows for a merch variant of the bundles catalogue."""
    return f"{row['name_ro']} ({row['label']})" if row["label"] else row["name_ro"]


def _pos_category(category: str) -> str:
    """The till has two item categories: food and drink stay 'concession', everything else is 'merch'."""
    return "concession" if category == "concession" else "merch"


def _need_text(value, key: str, n: int) -> str:
    if not isinstance(value, str):
        raise ApiError(400, "bad_input", key, n=n)
    text = " ".join(_CTRL_RE.sub(" ", value).split())
    if not text or len(text) > n:
        raise ApiError(400, "bad_input", key, n=n)
    return text


def _need_int(value, key: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise ApiError(400, "bad_input", key, lo=lo, hi=hi)
    return value


def _need_id(value, key: str = "pos.err_nf_sale") -> str:
    if not isinstance(value, str) or not ID_RE.match(value):
        raise ApiError(404, "not_found", key)
    return value


def _day_bounds(now: datetime, days: int = 1) -> tuple[datetime, datetime]:
    """[start, end) in UTC of `days` Romanian local day(s) that begin with the one containing `now`."""
    local = pages.ro_local(now)
    start_local = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return now - (local - start_local), now + (start_local + timedelta(days=days) - local)


def _parse_ts(value, key: str = "pos.v_time") -> datetime:
    try:
        dt = datetime.fromisoformat(value.strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError, AttributeError):
        raise ApiError(400, "bad_input", key) from None


# --------------------------------------------------------------------------- the extension

class Pos:
    def __init__(self, app):
        self.app = app
        self.engine = app.engine
        self._local = threading.local()
        self._schema_lock = threading.Lock()
        self._schema_ready = False
        self._login_rl = RateLimiter(MAX_FAILURES, FAIL_WINDOW_SECONDS, clock=self.engine.clock)
        self._sweep_lock = threading.Lock()
        self._last_sweep: float | None = None
        self._code_key: bytes | None = None

    # ------------------------------------------------------------------ plumbing
    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = db.connect(self.engine.db_path)
            self._local.conn = c
        if not self._schema_ready:
            with self._schema_lock:
                if not self._schema_ready:
                    ensure_schema(c)
                    self._schema_ready = True
        return c

    def close(self) -> None:
        """Close this thread's connection (tests; other threads' connections close when the thread ends)."""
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

    def door_settings(self, venue_id: str) -> dict:
        r = self.conn().execute("SELECT * FROM pos_settings WHERE venue_id = ?", (venue_id,)).fetchone()
        return {"cash": bool(r and r["cash"]), "terminal": bool(r and r["terminal"]),
                "fiscal_ack_at": r["fiscal_ack_at"] if r else None}

    def cash_enabled(self, venue_id: str | None = None) -> bool:
        """Cash for this venue: its own setting (/door), or KRONVENUE_POS_CASH=1 for every venue of the server."""
        if str(self.app.env.get(CASH_ENV, "")).strip() == "1":
            return True
        return venue_id is not None and self.door_settings(venue_id)["cash"]

    def card_kind(self, venue_id: str) -> str | None:
        """'terminal' (the venue's own card terminal: recorded, no money through KronVenue), 'integrated' (a provider
        with a card-present charge), 'test' (the fake provider in test mode) or None (no card at this door)."""
        if self.door_settings(venue_id)["terminal"]:
            return "terminal"
        p = self.app.provider
        if p is not None and callable(getattr(p, "pos_charge", None)):
            return "integrated"
        if p is not None and getattr(p, "name", "") == "fake" and self.app.test_mode():
            return "test"
        return None

    def code_hash(self, venue_id: str, code: str) -> str:
        """Keyed hash of a device code (10^6 codes: a bare hash would be brute-forceable from a leaked database).
        Same idea as the engine's door-code hash: the key derives from the master secret, which is not in the DB."""
        if self._code_key is None:
            master = getattr(self.engine, "_master", None)
            if not isinstance(master, (bytes, bytearray)):
                raise RuntimeError("the engine has no master secret")
            self._code_key = hmac.new(bytes(master), b"kronvenue/pos-device-code/v1", hashlib.sha256).digest()
        return hmac.new(self._code_key, f"{venue_id}/{code}".encode(), hashlib.sha256).hexdigest()

    # ------------------------------------------------------------------ auth
    def venue(self, req) -> str:
        return self.app.venue_id(req)

    def staff(self, req) -> dict:
        self.app.rl["auth_fail"].check(req.ip)
        auth = req.headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        sess = self._session(token) if token else None
        if sess is None:
            if token:
                self.app.rl["auth_fail"].add(req.ip)
            raise ApiError(401, "unauthorized", "api.session")
        return sess

    def _session(self, token: str) -> dict | None:
        if not token or len(token) > 256:
            return None
        h = _sha256(token)
        row = self.conn().execute(
            "SELECT s.token_hash, s.device_id, s.venue_id, s.expires_at, d.name, d.active FROM pos_sessions s "
            "JOIN pos_devices d ON d.id = s.device_id WHERE s.token_hash = ?", (h,)).fetchone()
        if row is None or not _same(row["token_hash"], h) or row["expires_at"] <= self.now_s() or not row["active"]:
            return None
        return {"device_id": row["device_id"], "venue_id": row["venue_id"], "device_name": row["name"],
                "token_hash": h}

    # ------------------------------------------------------------------ pages
    def pos_redirect(self, req):
        return Response(301, b"", "text/plain; charset=utf-8", [("Location", "/pos/")])

    def pos_file(self, req, rel):
        rel = rel or "index.html"
        if rel == "index.html":
            return self._render_index(req)
        return self.app._serve(req, POS_DIR, rel, cache="no-cache")

    def _render_index(self, req) -> Response:
        path = POS_DIR / "index.html"
        try:
            template = path.read_text(encoding="utf-8")
        except OSError:
            raise ApiError(404, "not_found", "api.not_found") from None
        lang = req.lang
        other = "en" if lang == "ro" else "ro"

        def fill(m):
            key = m.group(1)
            if key == "lang":
                return pages.esc(lang)
            if key == "other":
                return pages.esc(other)
            return pages.esc(i18n.tr(lang, key))

        resp = html_response(re.sub(r"\{\{([A-Za-z0-9_.]+)\}\}", fill, template))
        resp.set("Cache-Control", "no-store")
        resp.set("X-Robots-Tag", "noindex, nofollow")
        return resp

    # ------------------------------------------------------------------ views
    @staticmethod
    def item_view(row) -> dict:
        return {"id": row["id"], "name": row["name"], "category": row["category"], "price_bani": row["price_bani"],
                "vat_rate_bps": row["vat_rate_bps"], "stock": row["stock"], "active": bool(row["active"]),
                "created_at": row["created_at"], "updated_at": row["updated_at"]}

    @staticmethod
    def device_view(row) -> dict:
        return {"id": row["id"], "name": row["name"], "active": bool(row["active"]),
                "created_at": row["created_at"], "last_login_at": row["last_login_at"]}

    @staticmethod
    def sale_view(row, *, manager: bool = False) -> dict:
        out = {"id": row["id"], "number": row["id"][:8].upper(), "device_id": row["device_id"],
               "method": row["method"], "status": row["status"], "subtotal_bani": row["subtotal_bani"],
               "total_bani": row["subtotal_bani"], "created_at": row["created_at"], "paid_at": row["paid_at"],
               "refunded_at": row["refunded_at"], "lines": json.loads(row["lines"])}
        if manager:
            out["payment_ref"] = row["payment_ref"]
        return out

    def receipt(self, row, lang: str) -> dict:
        sale = self.sale_view(row)
        venue = self.engine.get_venue(row["venue_id"])
        tickets, vat = [], {}
        for ln in sale["lines"]:
            if ln["type"] == "item" and ln.get("vat_bani") is not None:
                g = vat.setdefault(ln["vat_rate_bps"], {"vat_rate_bps": ln["vat_rate_bps"], "gross_bani": 0, "vat_bani": 0})
                g["gross_bani"] += ln["total_bani"]
                g["vat_bani"] += ln["vat_bani"]
            if ln["type"] != "ticket":
                continue
            for o in ln.get("orders", []):
                try:
                    order = self.engine.get_order(o["order_id"])
                except EngineError:
                    continue
                for t in order.get("tickets", []):  # only a paid order lists tickets: a refunded one lists none
                    tk = {"ticket_id": t["id"], "event_id": ln["event_id"], "title": ln["title"],
                          "token": t["token"], "void": t["void"], "admitted": bool(t.get("used_at"))}
                    if t.get("category"):           # price cards: the ticket's category (and "check ID")
                        tk["category"] = t["category"]
                    tickets.append(tk)
        pts = sum(ln.get("points_used", 0) for ln in sale["lines"])
        pts_bani = sum(ln.get("points_bani", 0) for ln in sale["lines"])
        return {"number": sale["number"], "sale_id": sale["id"], "status": sale["status"], "method": sale["method"],
                "points": {"used": pts, "bani": pts_bani} if pts else None,
                "card_terminal": row["payment_ref"] == "terminal",
                "issued_at": sale["paid_at"] or sale["created_at"], "refunded_at": sale["refunded_at"],
                "venue": {"name": venue.get("name"), "address": venue.get("address"), "city": venue.get("city"),
                          "company_tax_id": venue.get("company_tax_id")},
                "lines": sale["lines"], "total_bani": sale["total_bani"],
                "vat": sorted(vat.values(), key=lambda g: g["vat_rate_bps"]), "tickets": tickets,
                "fiscal": False, "label": i18n.tr(lang, "pos.receipt_label"), "note": i18n.tr(lang, "pos.receipt_note")}

    def sale_response(self, row, lang: str, status: int = 200, *, manager: bool = False) -> Response:
        return json_response({"sale": self.sale_view(row, manager=manager), "receipt": self.receipt(row, lang)}, status)

    # ------------------------------------------------------------------ manager: items
    def _item_row(self, c, item_id: str, venue_id: str):
        _need_id(item_id, "pos.err_nf_item")
        row = c.execute("SELECT * FROM pos_items WHERE id = ? AND venue_id = ?", (item_id, venue_id)).fetchone()
        if row is None:
            raise ApiError(404, "not_found", "pos.err_nf_item")
        return row

    @staticmethod
    def _stock_value(value):
        if value is None:
            return None
        return _need_int(value, "pos.v_stock", 0, MAX_STOCK)

    @staticmethod
    def _bool(value) -> int:
        if not isinstance(value, bool):
            raise ApiError(400, "bad_input", "pos.v_active")
        return 1 if value else 0

    def api_items_list(self, req):
        vid = self.venue(req)
        sql, params = "SELECT * FROM pos_items WHERE venue_id = ?", [vid]
        cat = req.query.get("category")
        if cat is not None:
            if cat not in CATEGORIES:
                raise ApiError(400, "bad_input", "pos.v_category")
            sql += " AND category = ?"
            params.append(cat)
        if req.query.get("active") in ("0", "1"):
            sql += " AND active = ?"
            params.append(int(req.query["active"]))
        rows = self.conn().execute(sql + " ORDER BY category, name, id", params).fetchall()
        return json_response({"items": [self.item_view(r) for r in rows]})

    def api_item_create(self, req):
        vid = self.venue(req)
        b = req.json()
        name = _need_text(b.get("name"), "pos.v_name", 80)
        category = b.get("category")
        if category not in CATEGORIES:
            raise ApiError(400, "bad_input", "pos.v_category")
        price = _need_int(b.get("price_bani"), "pos.v_price", 0, MAX_PRICE_BANI)
        vat = _need_int(b.get("vat_rate_bps"), "pos.v_vat", 0, 10_000)
        stock = self._stock_value(b.get("stock"))
        active = self._bool(b["active"]) if "active" in b else 1
        now = self.now_s()
        item_id = str(uuid.uuid4())
        with self.tx() as c:
            if c.execute("SELECT COUNT(*) FROM pos_items WHERE venue_id = ?", (vid,)).fetchone()[0] >= MAX_ITEMS:
                raise ApiError(409, "bad_input", "pos.err_item_limit", n=MAX_ITEMS)
            c.execute("INSERT INTO pos_items (id, venue_id, name, category, price_bani, vat_rate_bps, stock, active, "
                      "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (item_id, vid, name, category, price, vat, stock, active, now, now))
            row = c.execute("SELECT * FROM pos_items WHERE id = ?", (item_id,)).fetchone()
        return json_response(self.item_view(row), 201)

    def api_item_get(self, req, item_id):
        vid = self.venue(req)
        return json_response(self.item_view(self._item_row(self.conn(), item_id, vid)))

    def api_item_update(self, req, item_id):
        vid = self.venue(req)
        _need_id(item_id, "pos.err_nf_item")
        b = req.json()
        if "stock" in b and "stock_delta" in b:
            raise ApiError(400, "bad_input", "pos.v_stock_both")
        sets: list[str] = []   # fixed column fragments only; every value goes through a ? parameter
        params: list = []
        if "name" in b:
            sets.append("name = ?")
            params.append(_need_text(b["name"], "pos.v_name", 80))
        if "category" in b:
            if b["category"] not in CATEGORIES:
                raise ApiError(400, "bad_input", "pos.v_category")
            sets.append("category = ?")
            params.append(b["category"])
        if "price_bani" in b:
            sets.append("price_bani = ?")
            params.append(_need_int(b["price_bani"], "pos.v_price", 0, MAX_PRICE_BANI))
        if "vat_rate_bps" in b:
            sets.append("vat_rate_bps = ?")
            params.append(_need_int(b["vat_rate_bps"], "pos.v_vat", 0, 10_000))
        if "stock" in b:
            sets.append("stock = ?")
            params.append(self._stock_value(b["stock"]))
        if "active" in b:
            sets.append("active = ?")
            params.append(self._bool(b["active"]))
        delta = _need_int(b["stock_delta"], "pos.v_stock_delta", -MAX_STOCK, MAX_STOCK) if "stock_delta" in b else None
        with self.tx() as c:
            self._item_row(c, item_id, vid)
            sets.append("updated_at = ?")
            params.append(self.now_s())
            c.execute(f"UPDATE pos_items SET {', '.join(sets)} WHERE id = ? AND venue_id = ?", (*params, item_id, vid))
            if delta is not None:  # atomic: never below zero, only for items whose stock is tracked
                got = c.execute("UPDATE pos_items SET stock = stock + ? WHERE id = ? AND venue_id = ? "
                                "AND stock IS NOT NULL AND stock + ? >= 0", (delta, item_id, vid, delta))
                if got.rowcount != 1:
                    raise ApiError(409, "bad_input", "pos.err_stock_delta")
            row = self._item_row(c, item_id, vid)
        return json_response(self.item_view(row))

    def api_item_delete(self, req, item_id):
        vid = self.venue(req)
        _need_id(item_id, "pos.err_nf_item")
        with self.tx() as c:
            got = c.execute("UPDATE pos_items SET active = 0, updated_at = ? WHERE id = ? AND venue_id = ?",
                            (self.now_s(), item_id, vid))
            if got.rowcount != 1:
                raise ApiError(404, "not_found", "pos.err_nf_item")
        return json_response({"id": item_id, "active": False})

    # ------------------------------------------------------------------ manager: devices
    def _device_row(self, c, device_id: str, venue_id: str):
        _need_id(device_id, "pos.err_nf_device")
        row = c.execute("SELECT * FROM pos_devices WHERE id = ? AND venue_id = ?", (device_id, venue_id)).fetchone()
        if row is None:
            raise ApiError(404, "not_found", "pos.err_nf_device")
        return row

    def api_devices_list(self, req):
        vid = self.venue(req)
        rows = self.conn().execute("SELECT * FROM pos_devices WHERE venue_id = ? ORDER BY created_at, id", (vid,)).fetchall()
        return json_response({"devices": [self.device_view(r) for r in rows]})

    def api_device_create(self, req):
        vid = self.venue(req)
        name = _need_text(req.json().get("name"), "pos.v_device_name", 60)
        device_id = str(uuid.uuid4())
        for _ in range(25):  # a code already used by another active device of this venue is simply redrawn
            code = f"{secrets.randbelow(10 ** 6):06d}"
            try:
                with self.tx() as c:
                    if c.execute("SELECT COUNT(*) FROM pos_devices WHERE venue_id = ? AND active = 1",
                                 (vid,)).fetchone()[0] >= MAX_DEVICES:
                        raise ApiError(409, "bad_input", "pos.err_device_limit", n=MAX_DEVICES)
                    c.execute("INSERT INTO pos_devices (id, venue_id, name, code_hash, active, created_at) "
                              "VALUES (?,?,?,?,1,?)", (device_id, vid, name, self.code_hash(vid, code), self.now_s()))
                break
            except sqlite3.IntegrityError:
                continue
        else:
            raise ApiError(500, "server_error", "api.server")
        return json_response({"id": device_id, "name": name, "code": code, "venue_id": vid,
                              "login_url": f"{self.app.base_url}/pos/?venue={vid}"}, 201)

    def api_device_code(self, req, device_id):
        vid = self.venue(req)
        for _ in range(25):
            code = f"{secrets.randbelow(10 ** 6):06d}"
            try:
                with self.tx() as c:
                    row = self._device_row(c, device_id, vid)
                    if not row["active"]:
                        raise ApiError(404, "not_found", "pos.err_nf_device")
                    c.execute("UPDATE pos_devices SET code_hash = ? WHERE id = ?", (self.code_hash(vid, code), device_id))
                    c.execute("DELETE FROM pos_sessions WHERE device_id = ?", (device_id,))  # old code, old sessions
                break
            except sqlite3.IntegrityError:
                continue
        else:
            raise ApiError(500, "server_error", "api.server")
        return json_response({"id": device_id, "code": code})

    def api_device_delete(self, req, device_id):
        vid = self.venue(req)
        with self.tx() as c:
            self._device_row(c, device_id, vid)
            c.execute("UPDATE pos_devices SET active = 0 WHERE id = ?", (device_id,))
            c.execute("DELETE FROM pos_sessions WHERE device_id = ?", (device_id,))
        return json_response({"id": device_id, "active": False})

    # ------------------------------------------------------------------ manager: how the door takes money
    def settings_view(self, vid: str) -> dict:
        s = self.door_settings(vid)
        p = self.app.provider
        return {**s, "cash_server": str(self.app.env.get(CASH_ENV, "")).strip() == "1",
                "card_integrated": p is not None and callable(getattr(p, "pos_charge", None)),
                "test_mode": self.app.test_mode(), "venue_id": vid}

    def api_settings_get(self, req):
        return json_response(self.settings_view(self.venue(req)))

    def api_settings_put(self, req):
        """{cash: bool, terminal: bool, fiscal_ack: bool}. Turning either on needs fiscal_ack: the venue confirms it issues
        the fiscal receipt with its own cash register for every door sale (venue contract art. 5.4)."""
        vid = self.venue(req)
        b = req.json()
        cash, terminal, ack = b.get("cash"), b.get("terminal"), b.get("fiscal_ack", False)
        if not isinstance(cash, bool) or not isinstance(terminal, bool) or not isinstance(ack, bool):
            raise ApiError(400, "bad_input", "posadm.e_input")
        if (cash or terminal) and not ack:
            raise ApiError(400, "bad_input", "posadm.e_ack")
        now = self.now_s()
        with self.tx() as c:
            c.execute("INSERT INTO pos_settings (venue_id, cash, terminal, fiscal_ack_at, updated_at) VALUES (?, ?, ?, ?, ?) "
                      "ON CONFLICT (venue_id) DO UPDATE SET cash = excluded.cash, terminal = excluded.terminal, "
                      "fiscal_ack_at = COALESCE(excluded.fiscal_ack_at, pos_settings.fiscal_ack_at), updated_at = excluded.updated_at",
                      (vid, int(cash), int(terminal), now if ack else None, now))
        return json_response(self.settings_view(vid))

    def page_door(self, req):
        lang = req.lang
        L = pages.L
        body = f"""
<h1>{L(lang, 'posadm.h')}</h1>
<p class="lead">{L(lang, 'posadm.lead')}</p>
<section id="door-login" class="card" hidden><p>{L(lang, 'posadm.login')} <a href="/dashboard">{L(lang, 'posadm.login_link')}</a></p></section>
<div id="door-board" hidden>
  <section class="card" aria-labelledby="door-pay-h">
    <h2 id="door-pay-h">{L(lang, 'posadm.pay_h')}</h2>
    <p class="hint">{L(lang, 'posadm.pay_p')}</p>
    <div class="field check"><input id="door-cash" type="checkbox"><label for="door-cash">{L(lang, 'posadm.cash')}</label></div>
    <div class="field check"><input id="door-terminal" type="checkbox"><label for="door-terminal">{L(lang, 'posadm.terminal')}</label></div>
    <div class="field check"><input id="door-ack" type="checkbox" aria-describedby="door-pay-msg"><label for="door-ack">{L(lang, 'posadm.ack')}</label></div>
    <p class="msg" id="door-pay-msg" role="status"></p>
    <button class="btn primary" type="button" id="door-pay-save">{L(lang, 'posadm.save')}</button>
  </section>
  <section class="card" aria-labelledby="door-dev-h">
    <h2 id="door-dev-h">{L(lang, 'posadm.dev_h')}</h2>
    <p class="hint">{L(lang, 'posadm.dev_p')}</p>
    <ul class="list" id="door-devices"></ul>
    <div class="field"><label for="door-dev-name">{L(lang, 'posadm.dev_name')}</label>
      <input id="door-dev-name" type="text" maxlength="60" placeholder="{pages.esc(pages.tr(lang, 'posadm.dev_ph'))}" aria-describedby="door-dev-msg"></div>
    <button class="btn" type="button" id="door-dev-add">{L(lang, 'posadm.dev_add')}</button>
    <p class="msg" id="door-dev-msg" role="status"></p>
    <div class="card note" id="door-code" hidden tabindex="-1" role="group" aria-labelledby="door-code-h">
      <h3 id="door-code-h"></h3>
      <p class="door-code-value mono" id="door-code-value"></p>
      <p>{L(lang, 'posadm.code_link')} <a id="door-code-link" href="/pos/"></a></p>
      <p class="hint">{L(lang, 'posadm.code_once')}</p>
    </div>
  </section>
  <section class="card" aria-labelledby="door-items-h">
    <h2 id="door-items-h">{L(lang, 'posadm.items_h')}</h2>
    <p class="hint">{L(lang, 'posadm.items_p')}</p>
    <ul class="list" id="door-items"></ul>
    <form id="door-item-form" class="door-item-form" novalidate>
      <div class="field"><label for="door-it-name">{L(lang, 'posadm.it_name')}</label>
        <input id="door-it-name" type="text" maxlength="80" required placeholder="{pages.esc(pages.tr(lang, 'posadm.it_name_ph'))}"></div>
      <div class="field"><label for="door-it-cat">{L(lang, 'posadm.it_cat')}</label>
        <select id="door-it-cat"><option value="concession">{L(lang, 'posadm.cat_concession')}</option>
          <option value="merch">{L(lang, 'posadm.cat_merch')}</option></select></div>
      <div class="field"><label for="door-it-price">{L(lang, 'posadm.it_price')}</label>
        <input id="door-it-price" type="text" inputmode="decimal" maxlength="12" required></div>
      <div class="field"><label for="door-it-vat">{L(lang, 'posadm.it_vat')}</label>
        <select id="door-it-vat" aria-describedby="door-it-vat-hint"><option value="2100">21%</option><option value="1100">11%</option>
          <option value="0">{L(lang, 'posadm.vat_0')}</option></select>
        <p class="hint" id="door-it-vat-hint">{L(lang, 'posadm.it_vat_hint')}</p></div>
      <div class="field"><label for="door-it-stock">{L(lang, 'posadm.it_stock')}</label>
        <input id="door-it-stock" type="number" inputmode="numeric" min="0" max="1000000"></div>
      <p class="msg" id="door-item-msg" role="status"></p>
      <button class="btn" type="submit" id="door-it-add">{L(lang, 'posadm.it_add')}</button>
    </form>
  </section>
  <section class="card" aria-labelledby="door-open-h">
    <h2 id="door-open-h">{L(lang, 'posadm.open_h')}</h2>
    <ol class="plain">
      <li>{L(lang, 'posadm.open_1')}</li><li>{L(lang, 'posadm.open_2')}</li><li>{L(lang, 'posadm.open_3')}</li>
    </ol>
    <p><a class="btn" id="door-open" href="/pos/">{L(lang, 'posadm.open_btn')}</a></p>
  </section>
  <section class="card" aria-labelledby="door-sales-h">
    <h2 id="door-sales-h">{L(lang, 'posadm.sales_h')}</h2>
    <p class="hint">{L(lang, 'posadm.sales_p')}</p>
    <ul class="list" id="door-sales"></ul>
    <p class="msg" id="door-sales-msg" role="status"></p>
    <button class="btn small" type="button" id="door-sales-load">{L(lang, 'posadm.sales_load')}</button>
  </section>
</div>
<p class="error" id="door-err" role="alert"></p>
"""
        markup = pages.layout(lang, i18n.tr(lang, "posadm.h"), body, scripts=("posadmin.js",), noindex=True, page="door")
        return self.app.page(req, markup, private=True)

    # ------------------------------------------------------------------ staff: login
    def api_login(self, req):
        self.app.rl["login_fail"].check(req.ip)
        b = req.json()
        vid, code = b.get("venue_id"), b.get("device_code")
        if (not isinstance(vid, str) or not ID_RE.match(vid) or not isinstance(code, str)
                or not re.fullmatch(r"[0-9]{6}", code)):
            self.app.rl["login_fail"].add(req.ip)
            raise ApiError(403, "forbidden", "pos.err_login")
        self._login_rl.check(vid)  # 429 after repeated wrong codes for this venue (sessions already open keep working)
        want = self.code_hash(vid, code)
        row = self.conn().execute("SELECT * FROM pos_devices WHERE venue_id = ? AND code_hash = ? AND active = 1",
                                  (vid, want)).fetchone()
        if row is None or not _same(row["code_hash"], want):
            self._login_rl.add(vid)
            self.app.rl["login_fail"].add(req.ip)
            raise ApiError(403, "forbidden", "pos.err_login")
        token = secrets.token_urlsafe(32)
        now = self.now()
        expires = _iso(now + timedelta(seconds=SESSION_SECONDS))
        with self.tx() as c:
            c.execute("DELETE FROM pos_sessions WHERE expires_at <= ?", (_iso(now),))
            c.execute("INSERT INTO pos_sessions (token_hash, device_id, venue_id, created_at, expires_at) "
                      "VALUES (?,?,?,?,?)", (_sha256(token), row["id"], vid, _iso(now), expires))
            c.execute("UPDATE pos_devices SET last_login_at = ? WHERE id = ?", (_iso(now), row["id"]))
        venue = self.engine.get_venue(vid)
        return json_response({"session": token, "expires_at": expires,
                              "device": {"id": row["id"], "name": row["name"]},
                              "venue": {"id": vid, "name": venue.get("name")}})

    def api_logout(self, req):
        s = self.staff(req)
        with self.tx() as c:
            c.execute("DELETE FROM pos_sessions WHERE token_hash = ?", (s["token_hash"],))
        return json_response({"ok": True})

    # ------------------------------------------------------------------ staff: catalog
    def _card_ready(self) -> bool:
        p = self.app.provider
        if p is None:
            return False
        return callable(getattr(p, "pos_charge", None)) or (getattr(p, "name", "") == "fake" and self.app.test_mode())

    def todays_events(self, venue_id: str, days: int = 1) -> list[dict]:
        """The venue's public, published events that start between now and the end of today (Romanian time)."""
        now = self.now()
        _, end = _day_bounds(now, days)
        city = self.engine.get_venue(venue_id).get("city")
        prices = getattr(self.app, "_prices_ext", None)     # price cards: the ticket categories the till offers (ext_prices)
        out = []
        for ev in self.engine.list_public_events(city):
            if ev["venue_id"] == venue_id and _iso(now) < ev["starts_at"] < _iso(end):
                row = {"id": ev["id"], "title": ev["title"], "starts_at": ev["starts_at"],
                       "price_bani": ev["price_bani"], "capacity": ev["capacity"],
                       "remaining": ev["remaining"]}
                cats = prices.pos_categories(ev["id"]) if prices is not None else []
                if cats:     # an event without a card looks exactly as before
                    row["categories"] = cats
                out.append(row)
        return out

    def api_catalog(self, req):
        s = self.staff(req)
        vid = s["venue_id"]
        venue = self.engine.get_venue(vid)
        rows = self.conn().execute("SELECT * FROM pos_items WHERE venue_id = ? AND active = 1 "
                                   "ORDER BY category, name, id", (vid,)).fetchall()
        items = [{k: v for k, v in self.item_view(r).items() if k not in ("active", "created_at", "updated_at")}
                 for r in rows]
        # The merch catalogue of the bundles extension (sizes, formats) is sold here too, from the SAME stock row as online.
        items += [{"id": r["vid"], "name": _variant_name(r), "category": _pos_category(r["category"]),
                   "price_bani": r["price_bani"], "vat_rate_bps": r["vat_rate_bps"], "stock": r["stock"],
                   "age_check": age.voucher_age(r["age_restricted"])}      # 18 for "contains alcohol": the till shows "Check age"
                  for r in self._merch_variants(self.conn(), vid)]
        return json_response({
            "venue": {"id": vid, "name": venue.get("name")}, "device": {"id": s["device_id"], "name": s["device_name"]},
            "items": items, "events": self.todays_events(vid), "now": self.now_s(),
            "methods": {"card": self.card_kind(vid) is not None, "card_kind": self.card_kind(vid),
                        "cash": self.cash_enabled(vid), "test_mode": self.app.test_mode()},
            "members": self.members_info(vid, req.lang)})

    # ------------------------------------------------------------------ members at the till (ext_members)
    def members_info(self, venue_id: str, lang: str) -> dict | None:
        """{name, points}: the venue's member programme is on (points: they can pay); None otherwise."""
        if getattr(self.app, "_members_ext", None) is None:
            return None
        from . import members
        prog = members.program(self.conn(), venue_id)
        if not prog["enabled"]:
            return None
        return {"name": prog[f"name_{lang}"] or prog["name_ro"], "points": members.points_value(prog) > 0}

    def _member(self, venue_id: str, b: dict) -> tuple[str | None, bool]:
        """(member id, use points) of a sale or quote body. The member token comes from /api/pos/member/verify."""
        token, pts = b.get("member_token"), b.get("use_points", False)
        if not isinstance(pts, bool):
            raise ApiError(400, "bad_input", "price.v_bool")
        if token is None:
            if pts:
                raise ApiError(400, "bad_input", "price.err_points_member")
            return None, False
        if getattr(self.app, "_members_ext", None) is None or not isinstance(token, str) or len(token) > 512:
            raise ApiError(400, "member_token", "price.mem_err_token")
        from . import members
        m = members.member_for_token(self.conn(), venue_id, token, self.now())
        if m is None:
            raise ApiError(400, "member_token", "price.mem_err_token")
        return m["id"], pts

    # ------------------------------------------------------------------ sales
    @staticmethod
    def _parse_cart(b: dict) -> tuple[dict, dict]:
        raw_t, raw_i = b.get("tickets", []), b.get("items", [])
        if not isinstance(raw_t, list) or not isinstance(raw_i, list):
            raise ApiError(400, "bad_input", "pos.err_bad_cart")
        if len(raw_t) + len(raw_i) > MAX_LINES:
            raise ApiError(400, "bad_input", "pos.err_too_many_lines", n=MAX_LINES)
        tickets: dict[str, int] = {}
        items: dict[str, int] = {}
        for raw, idkey, target, cap in ((raw_t, "event_id", tickets, MAX_TICKETS_PER_LINE),
                                        (raw_i, "item_id", items, MAX_ITEM_QTY)):
            for ln in raw:
                ident = ln.get(idkey) if isinstance(ln, dict) else None
                qty = ln.get("qty") if isinstance(ln, dict) else None
                if (not isinstance(ident, str) or not ID_RE.match(ident) or isinstance(qty, bool)
                        or not isinstance(qty, int) or not 1 <= qty <= cap):
                    raise ApiError(400, "bad_input", "pos.err_bad_cart")
                cat = ln.get("category") if target is tickets else None   # price cards: a ticket category (ext_prices)
                if cat is not None:
                    if not isinstance(cat, str) or not _CATEGORY_RE.match(cat):
                        raise ApiError(400, "bad_input", "pos.err_bad_cart")
                    ident = f"{ident}|{cat}"
                target[ident] = target.get(ident, 0) + qty
                if target[ident] > cap:
                    raise ApiError(400, "bad_input", "pos.err_bad_cart")
        if not tickets and not items:
            raise ApiError(400, "bad_input", "pos.err_empty_cart")
        return tickets, items

    def _resolve_events(self, venue_id: str, tickets: dict) -> dict:
        """Events of THIS venue that can be sold at the door. Another venue's event looks exactly like a missing one."""
        now_s = self.now_s()
        out = {}
        for key in tickets:
            eid = key.split("|", 1)[0]       # 'event id|category' on an event with a price card
            if eid in out:
                continue
            try:
                ev = self.engine.get_event(eid)
            except EngineError as e:
                if e.code == "forbidden" and any(r["event"]["id"] == eid for r in
                                                 self.engine.venue_dashboard(venue_id)["events"]):
                    raise ApiError(409, "not_active", "pos.err_event_private") from None
                raise ApiError(404, "not_found", "pos.err_event_unavailable") from None
            if ev["venue_id"] != venue_id:
                raise ApiError(404, "not_found", "pos.err_event_unavailable")
            if ev["visibility"] != "public" or ev["status"] != "published":
                raise ApiError(409, "not_active", "pos.err_event_unavailable")
            if ev["starts_at"] <= now_s:
                raise ApiError(410, "expired", "pos.err_event_started", title=ev["title"])
            out[eid] = ev
        return out

    def _category_line(self, key: str, qty: int, events: dict) -> dict:
        """A ticket line of ONE category (price cards, kronvenue/ext_prices.py): its labels and the card's price now. The engine
        prices it again inside the sale's transaction and the line's total becomes the engine's own (see _reserve_tickets)."""
        eid, cat = key.split("|", 1)
        prices = getattr(self.app, "_prices_ext", None)
        found = next((c for c in (prices.pos_categories(eid) if prices is not None else []) if c["key"] == cat), None)
        if found is None:
            raise ApiError(400, "bad_input", "price.err_category", category=cat)
        return {"type": "ticket", "category": "ticket", "event_id": eid, "title": events[eid]["title"], "qty": qty,
                "ticket_category": cat, "category_ro": found["label_ro"], "category_en": found["label_en"],
                "id_check": found["id_check"], "unit_price_bani": found["price_bani"],
                "total_bani": found["price_bani"] * qty, "orders": []}

    def _begin_sale(self, sale_id, venue_id, device_id, idem, sig, method, items, ticket_lines, ticket_total):
        """Phase 1, one transaction: take item stock (conditional UPDATEs, never below zero) and record the pending sale."""
        now = self.now_s()
        lines = list(ticket_lines)
        item_total = 0
        with self.tx() as c:
            for item_id, qty in items.items():
                row = c.execute("SELECT * FROM pos_items WHERE id = ? AND venue_id = ?", (item_id, venue_id)).fetchone()
                if row is None:  # not a POS item: maybe a merch variant (shared stock with the online shop)
                    variant = next(iter(self._merch_variants(c, venue_id, item_id)), None)
                    if variant is not None:
                        got = c.execute(
                            "UPDATE merch_variants SET stock = CASE WHEN stock IS NULL THEN NULL ELSE stock - ? END "
                            "WHERE id = ? AND venue_id = ? AND active = 1 AND (stock IS NULL OR stock >= ?)",
                            (qty, item_id, venue_id, qty))
                        if got.rowcount != 1:
                            raise ApiError(409, "out_of_stock", "pos.err_out_of_stock", name=_variant_name(variant))
                        total = variant["price_bani"] * qty
                        item_total += total
                        lines.append({"type": "item", "category": _pos_category(variant["category"]), "item_id": item_id,
                                      "name": _variant_name(variant), "qty": qty, "unit_price_bani": variant["price_bani"],
                                      "total_bani": total, "vat_rate_bps": variant["vat_rate_bps"],
                                      "vat_bani": _vat_included(total, variant["vat_rate_bps"]), "merch_variant": True})
                        continue
                if row is None:  # another venue's item looks exactly like a missing one
                    raise ApiError(404, "not_found", "pos.err_nf_item")
                if not row["active"]:
                    raise ApiError(409, "not_active", "pos.err_item_unavailable", name=row["name"])
                got = c.execute(
                    "UPDATE pos_items SET stock = CASE WHEN stock IS NULL THEN NULL ELSE stock - ? END, updated_at = ? "
                    "WHERE id = ? AND venue_id = ? AND active = 1 AND (stock IS NULL OR stock >= ?)",
                    (qty, now, item_id, venue_id, qty))
                if got.rowcount != 1:
                    raise ApiError(409, "out_of_stock", "pos.err_out_of_stock", name=row["name"])
                total = row["price_bani"] * qty
                item_total += total
                lines.append({"type": "item", "category": row["category"], "item_id": item_id, "name": row["name"],
                              "qty": qty, "unit_price_bani": row["price_bani"], "total_bani": total,
                              "vat_rate_bps": row["vat_rate_bps"], "vat_bani": _vat_included(total, row["vat_rate_bps"])})
            c.execute("INSERT INTO pos_sales (id, venue_id, device_id, idempotency_key, cart_sig, lines, subtotal_bani, "
                      "method, status, created_at) VALUES (?,?,?,?,?,?,?,?,'pending',?)",
                      (sale_id, venue_id, device_id, idem, sig, json.dumps(lines, separators=(",", ":")),
                       item_total + ticket_total, method, now))
        return lines, item_total

    def _merch_variants(self, c, venue_id: str, only: str | None = None) -> list:
        """Active variants of the venue's merch catalogue (kronvenue/bundles_core.py), or one of them by id. Empty when the
        bundles extension has not created its tables."""
        sql = ("SELECT v.id AS vid, v.label, v.stock, i.name_ro, i.category, i.price_bani, i.vat_rate_bps, i.age_restricted "
               "FROM merch_variants v JOIN merch_items i ON i.id = v.item_id "
               "WHERE v.venue_id = ? AND v.active = 1 AND i.active = 1")
        params: list = [venue_id]
        if only is not None:
            sql += " AND v.id = ?"
            params.append(only)
        try:
            return c.execute(sql + " ORDER BY i.category, i.name_ro, v.position, v.id", params).fetchall()
        except sqlite3.OperationalError:
            return []

    @staticmethod
    def _give_back(c, ln: dict, venue_id: str) -> None:
        """Put the stock of one item line back (a failed sale, a refund): the POS item or the merch variant it came from."""
        if ln.get("merch_variant"):
            c.execute("UPDATE merch_variants SET stock = stock + ? WHERE id = ? AND venue_id = ? AND stock IS NOT NULL",
                      (ln["qty"], ln["item_id"], venue_id))
        else:
            c.execute("UPDATE pos_items SET stock = stock + ? WHERE id = ? AND venue_id = ? AND stock IS NOT NULL",
                      (ln["qty"], ln["item_id"], venue_id))

    def _reserve_tickets(self, sale_id, venue_id, ticket_lines, events, member_id=None, use_points=False) -> list[dict]:
        """Phase 2: sell tickets through the engine (shared stock). Returns the engine orders, in order. A verified member
        gets the member price, and (use_points) pays with points, on the lines of an event with a price card: each order
        in turn, so the points the earlier ones took are no longer there."""
        orders: list[dict] = []
        n = 0
        for ln in ticket_lines:
            left = ln["qty"]
            ln["orders"] = []
            while left > 0:
                chunk = min(ENGINE_ORDER_MAX, left)
                suffix = "" if n == 0 else f"-{n + 1}"
                try:
                    extra = {"categories": [ln["ticket_category"]] * chunk} if ln.get("ticket_category") else {}
                    if extra and member_id is not None:
                        extra.update(member_id=member_id, use_points=use_points)
                    order = self.engine.reserve(ln["event_id"], f"pos-{sale_id}-{n}@{BUYER_DOMAIN}", chunk,
                                                f"pos-{sale_id}-{n}", door_sale=True, **extra)
                except EngineError as e:
                    if getattr(e, "key", None):     # a price-card or member refusal (price_rules, members): its own text
                        from .ext_prices import RuleApiError
                        raise RuleApiError(e) from None
                    title = events[ln["event_id"]]["title"]
                    if e.code == "sold_out":
                        raise ApiError(409, "sold_out", "pos.err_sold_out", title=title) from None
                    if e.code == "expired":
                        raise ApiError(410, "expired", "pos.err_event_started", title=title) from None
                    if e.code in ("not_active", "not_found", "forbidden"):
                        raise ApiError(409, "not_active", "pos.err_event_unavailable") from None
                    if e.code == "bad_input" and "seats" in e.message:  # a seat-map event needs a seat choice
                        raise ApiError(409, "not_active", "pos.err_event_seated", title=title) from None
                    raise self.app.from_engine(e) from None
                rec = {"order_id": order["id"], "qty": chunk, "subtotal_bani": order["subtotal_bani"],
                       "status": order["status"], "psp_event_id": f"pos-{sale_id}{suffix}",
                       "title": events[ln["event_id"]]["title"]}
                orders.append(rec)
                ln["orders"].append({"order_id": order["id"], "qty": chunk, "subtotal_bani": order["subtotal_bani"]})
                if use_points:
                    self._note_points(ln, order["id"])
                left -= chunk
                n += 1
            ln["total_bani"] = sum(o["subtotal_bani"] for o in ln["orders"])  # the engine's own arithmetic
            ln["unit_price_bani"] = ln["total_bani"] // ln["qty"] if ln["qty"] else 0
        return orders

    def _note_points(self, ln: dict, order_id: str) -> None:
        from . import members
        spend = members.spend_of(self.conn(), order_id)
        if spend is not None:
            ln["points_used"] = ln.get("points_used", 0) + spend["points"]
            ln["points_bani"] = ln.get("points_bani", 0) + spend["value_bani"]

    def _charge_card(self, sale_id: str, total: int, body: dict, venue_id: str) -> str:
        """Approve a card payment through the provider interface and return the payment reference.

        The PaymentProvider interface has no card-present charge, so a provider may offer an optional
        `pos_charge(sale) -> {"approved": bool, "psp_ref": str}` (card terminal). The FakeProvider in test mode
        approves (a request with "test_card": "decline" is declined). Any other provider without that method makes
        card sales unavailable: a sale is never marked paid without evidence of payment. A venue that takes cards on its OWN
        terminal (/door) records the sale as paid on its word, like cash: the reference is then 'terminal'."""
        if self.card_kind(venue_id) == "terminal":
            return "terminal"
        p = self.app.provider
        if p is None or not self._card_ready():
            raise ApiError(503, "payments_unavailable", "pos.err_card_unavailable")
        terminal = getattr(p, "pos_charge", None)
        if callable(terminal):
            res = terminal({"sale_id": sale_id, "total_bani": total, "currency": "RON", "channel": "pos"})
            approved = isinstance(res, dict) and res.get("approved") is True
            ref = str(res.get("psp_ref") or "") if isinstance(res, dict) else ""
        else:
            approved = body.get("test_card") != "decline"
            ref = f"fake-pos-{sale_id}"
        if not approved:
            raise ApiError(402, "card_declined", "pos.err_card_declined")
        return ref or f"pos-{sale_id}"

    def _abort(self, sale_id: str, venue_id: str, orders: list[dict]) -> None:
        """Undo a sale that did not finish: void its ticket orders (hold released / tickets void), give the item
        stock back and drop the pending row. Never raises (it runs while another error is being handled)."""
        try:
            with self.tx() as c:
                row = c.execute("SELECT lines, status FROM pos_sales WHERE id = ?", (sale_id,)).fetchone()
                if row is not None and row["status"] == "pending":
                    for ln in json.loads(row["lines"]):
                        if ln["type"] == "item":
                            self._give_back(c, ln, venue_id)
                    c.execute("DELETE FROM pos_sales WHERE id = ? AND status = 'pending'", (sale_id,))
        except Exception as e:  # noqa: BLE001
            log.error("pos abort (stock) failed: %s", type(e).__name__)
        for o in orders:
            try:
                self.engine.void_order(venue_id, o["order_id"])
            except Exception as e:  # noqa: BLE001
                log.error("pos abort (order) failed: %s", type(e).__name__)

    def sweep(self, force: bool = False) -> int:
        """Undo sales stuck in 'pending' (the process died mid-sale). Runs at most every SWEEP_EVERY_SECONDS."""
        now = self.engine.clock()
        with self._sweep_lock:
            if not force and self._last_sweep is not None and 0 <= now - self._last_sweep < SWEEP_EVERY_SECONDS:
                return 0
            self._last_sweep = now
        cutoff = _iso(self.now() - timedelta(seconds=STALE_SALE_SECONDS))
        rows = self.conn().execute("SELECT id, venue_id, lines FROM pos_sales WHERE status = 'pending' "
                                   "AND created_at <= ?", (cutoff,)).fetchall()
        for r in rows:
            orders = [{"order_id": o["order_id"]} for ln in json.loads(r["lines"]) if ln["type"] == "ticket"
                      for o in ln.get("orders", [])]
            self._abort(r["id"], r["venue_id"], orders)
        return len(rows)

    def _replay(self, device_id: str, idem: str, sig: str, lang: str):
        row = self.conn().execute("SELECT * FROM pos_sales WHERE device_id = ? AND idempotency_key = ?",
                                  (device_id, idem)).fetchone()
        if row is None:
            return None
        if row["cart_sig"] != sig:
            raise ApiError(400, "bad_input", "pos.err_idem_reuse")
        if row["status"] == "pending":
            raise ApiError(409, "in_progress", "pos.err_sale_in_progress", headers=[("Retry-After", "3")])
        return self.sale_response(row, lang, 200)

    def api_sale(self, req):
        s = self.staff(req)
        vid, did = s["venue_id"], s["device_id"]
        b = req.json()
        idem = b.get("idempotency_key")
        if not isinstance(idem, str) or not IDEM_RE.match(idem):
            raise ApiError(400, "bad_input", "api.v_idem")
        method = b.get("method")
        if method not in METHODS:
            raise ApiError(400, "bad_input", "pos.v_method")
        if method == "cash" and not self.cash_enabled(vid):
            raise ApiError(403, "cash_disabled", "pos.err_cash_disabled")
        admit = b.get("admit", False)
        if not isinstance(admit, bool):
            raise ApiError(400, "bad_input", "pos.err_bad_cart")
        expected = b.get("expected_total_bani")
        if expected is not None and (isinstance(expected, bool) or not isinstance(expected, int) or expected < 0):
            raise ApiError(400, "bad_input", "pos.err_bad_cart")
        tickets, items = self._parse_cart(b)
        member_id, use_points = self._member(vid, b)
        sig = json.dumps([method, sorted(tickets.items()), sorted(items.items())]
                         + ([member_id, use_points] if member_id else []), separators=(",", ":"))
        self.sweep()
        replay = self._replay(did, idem, sig, req.lang)
        if replay is not None:
            return replay
        events = self._resolve_events(vid, tickets)
        sale_id = str(uuid.uuid4())
        ticket_lines = [{"type": "ticket", "category": "ticket", "event_id": eid, "title": events[eid]["title"],
                         "qty": qty, "unit_price_bani": events[eid]["price_bani"],
                         "total_bani": events[eid]["price_bani"] * qty, "orders": []} for eid, qty in tickets.items()
                        if "|" not in eid]
        ticket_lines += [self._category_line(key, qty, events) for key, qty in tickets.items() if "|" in key]
        ticket_total = sum(ln["total_bani"] for ln in ticket_lines)
        try:
            lines, _ = self._begin_sale(sale_id, vid, did, idem, sig, method, items, ticket_lines, ticket_total)
        except sqlite3.IntegrityError:  # the same key arrived twice at once: the other request owns the sale
            replay = self._replay(did, idem, sig, req.lang)
            if replay is not None:
                return replay
            raise ApiError(409, "in_progress", "pos.err_sale_in_progress") from None
        orders: list[dict] = []
        card_ref = None
        try:
            orders = self._reserve_tickets(sale_id, vid, [ln for ln in lines if ln["type"] == "ticket"], events,
                                           member_id, use_points)
            total = sum(ln["total_bani"] for ln in lines)
            if expected is not None and expected != total:   # the till showed another amount: take nothing
                raise ApiError(409, "total_changed", "pos.err_total_changed")
            with self.tx() as c:  # ids first: if the process dies now, the sweeper can still void these orders
                c.execute("UPDATE pos_sales SET lines = ?, subtotal_bani = ? WHERE id = ? AND status = 'pending'",
                          (json.dumps(lines, separators=(",", ":")), total, sale_id))
            if total > 0 and method == "card":
                card_ref = self._charge_card(sale_id, total, b, vid)
            for o in orders:
                if o["status"] == "paid":  # free tickets: the engine confirmed them at reserve time
                    continue
                got = self.engine.confirm_paid(o["psp_event_id"], o["order_id"], o["psp_event_id"])
                if len(got) != o["qty"]:  # the hold ran out and the seats were gone: nothing was issued
                    raise ApiError(409, "sold_out", "pos.err_sold_out", title=o["title"])
            now = self.now_s()
            with self.tx() as c:
                done = c.execute("UPDATE pos_sales SET status = 'paid', payment_ref = ?, paid_at = ? "
                                 "WHERE id = ? AND status = 'pending'", (card_ref, now, sale_id))
                if done.rowcount != 1:
                    raise ApiError(409, "in_progress", "pos.err_sale_in_progress")
                row = c.execute("SELECT * FROM pos_sales WHERE id = ?", (sale_id,)).fetchone()
        except BaseException:
            if card_ref is not None and card_ref != "terminal":   # the venue's own terminal: the staff refunds it there
                self._reverse_card(sale_id, card_ref)
            self._abort(sale_id, vid, orders)
            raise
        if admit:                     # the buyer walks in now: the tickets count as scanned
            for o in orders:
                try:
                    self.engine.admit_order(o["order_id"])
                except EngineError as e:
                    log.error("pos admit failed: %s", e.code)
        return self.sale_response(row, req.lang, 201)

    def api_quote(self, req):
        """POST /api/pos/quote {tickets, items, member_token, use_points}: what the sale would cost now, worked out the way
        the sale works it out (each ticket line in turn, in the same orders, with the member-price tickets and the points
        of the earlier orders already counted). Nothing is held or taken. The till shows this total and sends it back as
        `expected_total_bani`: a sale that would come to another amount is refused (pos.err_total_changed)."""
        s = self.staff(req)
        vid = s["venue_id"]
        b = req.json()
        tickets, items = self._parse_cart(b)
        member_id, use_points = self._member(vid, b)
        events = self._resolve_events(vid, tickets)
        prices = getattr(self.app, "_prices_ext", None)
        c = self.conn()
        now = self.now()
        lines, spent, extra = [], 0, {}
        for key, qty in tickets.items():
            line = {"key": key, "qty": qty, "total_bani": 0, "member": 0, "points_used": 0, "points_bani": 0}
            lines.append(line)
            if "|" not in key:
                line["total_bani"] = events[key]["price_bani"] * qty
                continue
            self._category_line(key, qty, events)          # the category must still be on the card
            eid, cat = key.split("|", 1)
            left = qty
            while left > 0:
                chunk = min(ENGINE_ORDER_MAX, left)
                try:
                    plan = prices.core.quote(c, events[eid], [cat] * chunk, None, member_id, now, use_points=use_points,
                                             door=True, spent_before=spent, member_extra=extra.get(eid, 0))
                except EngineError as e:
                    if getattr(e, "key", None):
                        from .ext_prices import RuleApiError
                        raise RuleApiError(e) from None
                    raise self.app.from_engine(e) from None
                spent += plan.points_used
                extra[eid] = extra.get(eid, 0) + plan.member_applied
                line["total_bani"] += plan.subtotal
                line["member"] += plan.member_applied
                line["points_used"] += plan.points_used
                line["points_bani"] += plan.points_bani
                left -= chunk
        items_bani = 0
        for item_id, qty in items.items():
            row = c.execute("SELECT price_bani FROM pos_items WHERE id = ? AND venue_id = ? AND active = 1",
                            (item_id, vid)).fetchone()
            if row is None:
                row = next(iter(self._merch_variants(c, vid, item_id)), None)
            if row is None:
                raise ApiError(404, "not_found", "pos.err_nf_item")
            items_bani += row["price_bani"] * qty
        out = {"lines": lines, "items_bani": items_bani,
               "total_bani": items_bani + sum(ln["total_bani"] for ln in lines), "points": None}
        if member_id is not None:
            from . import members
            m = members.member_row(c, vid, member_id)
            out["points"] = {"balance": max(0, int(m["points"])), "value_bani": members.points_value(members.program(c, vid)),
                             "used": spent, "bani": sum(ln["points_bani"] for ln in lines)}
        return json_response(out)

    def _reverse_card(self, sale_id: str, ref: str) -> None:
        """A card was approved but the sale then failed: ask the provider to void it if it can; else flag for review."""
        p = self.app.provider
        void = getattr(p, "pos_void", None)
        try:
            if callable(void):
                void({"sale_id": sale_id, "psp_ref": ref})
            elif getattr(p, "name", "") != "fake":
                log.error("pos: card approved but sale %s failed; refund by hand", sale_id)
        except Exception as e:  # noqa: BLE001
            log.error("pos: card void failed for sale %s: %s", sale_id, type(e).__name__)

    # ------------------------------------------------------------------ sales: manager and receipts
    def _sale_row(self, sale_id: str, venue_id: str):
        _need_id(sale_id)
        row = self.conn().execute("SELECT * FROM pos_sales WHERE id = ? AND venue_id = ? AND status <> 'pending'",
                                  (sale_id, venue_id)).fetchone()
        if row is None:
            raise ApiError(404, "not_found", "pos.err_nf_sale")
        return row

    def api_sale_get(self, req, sale_id):
        manager = bool(req.headers.get("x-venue-key"))
        vid = self.venue(req) if manager else self.staff(req)["venue_id"]
        return self.sale_response(self._sale_row(sale_id, vid), req.lang, 200, manager=manager)

    def _window(self, req) -> tuple[datetime, datetime]:
        start, end = _day_bounds(self.now())
        if "from" in req.query:
            start = _parse_ts(req.query["from"])
            end = start + timedelta(days=1)
        if "to" in req.query:
            end = _parse_ts(req.query["to"])
        return start, end

    @staticmethod
    def _int_query(req, name: str, default: int, lo: int, hi: int) -> int:
        if name not in req.query:
            return default
        try:
            v = int(req.query[name])
        except ValueError:
            raise ApiError(400, "bad_input", "pos.v_range", lo=lo, hi=hi) from None
        if not lo <= v <= hi:
            raise ApiError(400, "bad_input", "pos.v_range", lo=lo, hi=hi)
        return v

    def api_sales_list(self, req):
        vid = self.venue(req)
        start, end = self._window(req) if ("from" in req.query or "to" in req.query) else (None, None)
        where, params = ["venue_id = ?", "status <> 'pending'"], [vid]
        if "device_id" in req.query:
            where.append("device_id = ?")
            params.append(req.query["device_id"][:64])
        if "status" in req.query:
            if req.query["status"] not in ("paid", "refunded"):
                raise ApiError(400, "bad_input", "pos.v_status")
            where.append("status = ?")
            params.append(req.query["status"])
        if start is not None:
            where += ["created_at >= ?", "created_at < ?"]
            params += [_iso(start), _iso(end)]
        limit = self._int_query(req, "limit", 50, 1, 200)
        offset = self._int_query(req, "offset", 0, 0, 1_000_000)
        c = self.conn()
        count = c.execute(f"SELECT COUNT(*) FROM pos_sales WHERE {' AND '.join(where)}", params).fetchone()[0]
        rows = c.execute(f"SELECT * FROM pos_sales WHERE {' AND '.join(where)} ORDER BY created_at DESC, id "
                         f"LIMIT ? OFFSET ?", (*params, limit, offset)).fetchall()
        return json_response({"sales": [self.sale_view(r, manager=True) for r in rows], "count": count,
                              "limit": limit, "offset": offset})

    def api_refund(self, req, sale_id):
        vid = self.venue(req)
        row = self._sale_row(sale_id, vid)
        if row["status"] == "paid":  # an already refunded sale is returned as it is (repeating a refund is harmless)
            for ln in json.loads(row["lines"]):  # engine first (idempotent): void the tickets, give the seats back
                for o in ln.get("orders", []) if ln["type"] == "ticket" else []:
                    try:
                        self.engine.void_order(vid, o["order_id"])
                    except EngineError:
                        raise ApiError(409, "not_active", "pos.err_not_refundable") from None
            with self.tx() as c:  # the status flip is the guard: only one request restores the stock
                flipped = c.execute("UPDATE pos_sales SET status = 'refunded', refunded_at = ? "
                                    "WHERE id = ? AND venue_id = ? AND status = 'paid'", (self.now_s(), sale_id, vid))
                if flipped.rowcount == 1:
                    for ln in json.loads(row["lines"]):
                        if ln["type"] == "item":
                            self._give_back(c, ln, vid)
        return self.sale_response(self._sale_row(sale_id, vid), req.lang, 200, manager=True)

    # ------------------------------------------------------------------ shift reports
    def report(self, venue_id: str, device_id: str | None, start: datetime, end: datetime) -> dict:
        sql = ("SELECT status, method, subtotal_bani, lines FROM pos_sales WHERE venue_id = ? "
               "AND status IN ('paid','refunded') AND created_at >= ? AND created_at < ?")
        params: list = [venue_id, _iso(start), _iso(end)]
        if device_id:
            sql += " AND device_id = ?"
            params.append(device_id)
        sales = {"count": 0, "total_bani": 0}
        refunded = {"count": 0, "total_bani": 0}
        by_method = {m: {"sales": 0, "total_bani": 0} for m in METHODS}
        by_cat = {k: {"units": 0, "total_bani": 0} for k in REPORT_CATEGORIES}
        by_vat: dict[int, dict] = {}
        by_item: dict[str, dict] = {}
        tickets_sold = items_sold = 0
        for r in self.conn().execute(sql, params):
            if r["status"] == "refunded":
                refunded["count"] += 1
                refunded["total_bani"] += r["subtotal_bani"]
                continue
            sales["count"] += 1
            sales["total_bani"] += r["subtotal_bani"]
            by_method[r["method"]]["sales"] += 1
            by_method[r["method"]]["total_bani"] += r["subtotal_bani"]
            for ln in json.loads(r["lines"]):
                cat = by_cat[ln["category"]]
                cat["units"] += ln["qty"]
                cat["total_bani"] += ln["total_bani"]
                if ln["type"] == "ticket":
                    tickets_sold += ln["qty"]
                    continue
                items_sold += ln["qty"]
                g = by_vat.setdefault(ln["vat_rate_bps"], {"vat_rate_bps": ln["vat_rate_bps"], "gross_bani": 0, "vat_bani": 0})
                g["gross_bani"] += ln["total_bani"]
                g["vat_bani"] += ln["vat_bani"]
                it = by_item.setdefault(ln["item_id"], {"item_id": ln["item_id"], "name": ln["name"],
                                                        "category": ln["category"], "qty": 0, "total_bani": 0})
                it["qty"] += ln["qty"]
                it["total_bani"] += ln["total_bani"]
        return {"from": _iso(start), "to": _iso(end), "sales": sales, "refunded": refunded, "by_method": by_method,
                "by_category": by_cat, "tickets_sold": tickets_sold, "items_sold": items_sold,
                "by_vat_rate": sorted(by_vat.values(), key=lambda g: g["vat_rate_bps"]),
                "items": sorted(by_item.values(), key=lambda g: (g["category"], g["name"]))}

    def api_device_report(self, req, device_id):
        vid = self.venue(req)
        row = self._device_row(self.conn(), device_id, vid)
        start, end = self._window(req)
        out = self.report(vid, device_id, start, end)
        out["device"] = {"id": row["id"], "name": row["name"], "active": bool(row["active"])}
        return json_response(out)

    def api_shift(self, req):
        s = self.staff(req)
        start, end = self._window(req)
        out = self.report(s["venue_id"], s["device_id"], start, end)
        out["device"] = {"id": s["device_id"], "name": s["device_name"]}
        rows = self.conn().execute(
            "SELECT id, status, method, subtotal_bani, created_at FROM pos_sales WHERE venue_id = ? AND device_id = ? "
            "AND status IN ('paid','refunded') AND created_at >= ? AND created_at < ? "
            "ORDER BY created_at DESC, id LIMIT 20", (s["venue_id"], s["device_id"], _iso(start), _iso(end))).fetchall()
        out["recent"] = [{"id": r["id"], "number": r["id"][:8].upper(), "status": r["status"], "method": r["method"],
                          "total_bani": r["subtotal_bani"], "created_at": r["created_at"]} for r in rows]
        return json_response(out)


# --------------------------------------------------------------------------- route table

def routes(app):
    pos = Pos(app)
    app._pos_ext = pos  # handle for tests and tooling
    i = r"([A-Za-z0-9-]{1,64})"
    return [
        ("GET", r"/pos", pos.pos_redirect),
        ("GET", r"/pos/(.*)", pos.pos_file),
        # staff
        ("POST", r"/api/pos/login", pos.api_login),
        ("POST", r"/api/pos/logout", pos.api_logout),
        ("GET", r"/api/pos/catalog", pos.api_catalog),
        ("GET", r"/api/pos/shift", pos.api_shift),
        ("POST", r"/api/pos/sales", pos.api_sale),
        ("POST", r"/api/pos/quote", pos.api_quote),
        # venue manager
        ("GET", r"/api/pos/sales", pos.api_sales_list),
        ("GET", rf"/api/pos/sales/{i}", pos.api_sale_get),
        ("POST", rf"/api/pos/sales/{i}/refund", pos.api_refund),
        ("GET", r"/api/pos/items", pos.api_items_list),
        ("POST", r"/api/pos/items", pos.api_item_create),
        ("GET", rf"/api/pos/items/{i}", pos.api_item_get),
        ("PUT", rf"/api/pos/items/{i}", pos.api_item_update),
        ("PATCH", rf"/api/pos/items/{i}", pos.api_item_update),
        ("DELETE", rf"/api/pos/items/{i}", pos.api_item_delete),
        ("GET", r"/api/pos/devices", pos.api_devices_list),
        ("POST", r"/api/pos/devices", pos.api_device_create),
        ("POST", rf"/api/pos/devices/{i}/code", pos.api_device_code),
        ("DELETE", rf"/api/pos/devices/{i}", pos.api_device_delete),
        ("GET", rf"/api/pos/devices/{i}/shift-report", pos.api_device_report),
        ("GET", r"/api/pos/settings", pos.api_settings_get),
        ("PUT", r"/api/pos/settings", pos.api_settings_put),
        ("GET", r"/door", pos.page_door),
    ]
