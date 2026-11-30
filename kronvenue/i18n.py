"""The one strings table of the KronVenue web layer: Romanian (default) and English.

Used by pages, the browser scripts (served as /static/i18n.js), API error messages and the
outbox email. Every key lives in both languages; tests fail if one side is missing a key.
Keys are dotted (group.name) so a key never reads like normal prose.
"""
from __future__ import annotations

import json
import re

LANGS = ("ro", "en")
DEFAULT = "ro"

MONTHS = {
    "ro": ["ianuarie", "februarie", "martie", "aprilie", "mai", "iunie", "iulie", "august",
           "septembrie", "octombrie", "noiembrie", "decembrie"],
    "en": ["January", "February", "March", "April", "May", "June", "July", "August",
           "September", "October", "November", "December"],
}

RO = {
    # --- shell
    "a11y.skip": "Sari la conținut",
    "nav.start": "Începe", "nav.dash": "Panou", "nav.scan": "Scanner", "nav.aria": "Navigare principală",
    "lang.switch": "EN", "lang.switch_label": "Switch to English",
    "footer.text": "KronVenue. Bilete pentru evenimente locale, fără abonament.",
    "common.free": "Gratuit", "common.copy": "Copiază", "common.copied": "Copiat",
    # --- landing
    "home.title": "Bilete pentru evenimente locale",
    "home.hero_h": "Vinde bilete la evenimentele locației tale.",
    "home.hero_p": "Creezi evenimentul în două minute, publici, iar clienții cumpără de pe telefon. "
                   "La ușă scanezi biletele cu telefonul, chiar și fără internet.",
    "home.cta_start": "Începe gratuit", "home.cta_dash": "Mergi la panou",
    "home.how_h": "Cum funcționează",
    "home.how1_h": "1. Profilul locației", "home.how1_p": "Nume, adresă, capacitate și datele firmei.",
    "home.how2_h": "2. Plata către tine", "home.how2_p": "Adaugi contul IBAN în care primești banii (acum, în mod test).",
    "home.how3_h": "3. Primul eveniment", "home.how3_p": "Titlu, dată, număr de bilete, preț. Public sau doar pe invitație.",
    "home.price_h": "Prețuri clare",
    "home.price_free": "Primele {n} evenimente cu plată sunt fără comision, cu până la {m} de bilete fiecare.",
    "home.price_free_entry": "Evenimentele cu intrare liberă nu costă nimic: fără comision și fără limită de bilete. "
                             "Nu consumă cele {n} evenimente de probă.",
    "home.price_flat": "După aceea: {small} pe eveniment (până la {big_min} de bilete) sau {big} pe eveniment (mai mare).",
    "home.price_noflat": "După aceea: nicio taxă pe eveniment și niciun abonament.",
    "home.price_comm": "Comision per bilet plătit: de la {hi}% la {lo}%, în funcție de câte bilete vinzi pe lună. "
                       "Biletele gratuite nu au comision.",
    "home.price_comm_one": "Comision de {pct}% pe bilet plătit (cel puțin {min}, dar niciodată peste prețul biletului). "
                           "Biletele gratuite nu au comision.",
    "home.price_buyer": "Cumpărătorul vede de la început prețul final: biletele plus o taxă de procesare "
                        "({bps}% din bilete + {fixed} pe comandă).",
    "home.upcoming_h": "Evenimente în curând", "home.upcoming_none": "Momentan nu sunt evenimente publice.",
    # --- event page
    "event.when": "Când", "event.where": "Unde", "event.price": "Preț bilet", "event.left": "Locuri rămase",
    "event.qty": "Număr de bilete", "event.qty_less": "Mai puține bilete", "event.qty_more": "Mai multe bilete",
    "event.email": "Emailul tău", "event.email_hint": "Trimitem biletele aici.",
    "event.sum_h": "Cât plătești", "event.sum_tickets": "Bilete", "event.sum_fee": "Taxă de procesare",
    "event.sum_total": "Total",
    "event.sum_incl": "Prețul final, cu taxa inclusă. Nu se adaugă nimic la plată.",
    "event.withdraw_h": "Dreptul de retragere",
    "event.withdraw_p": "Conform art. 16 lit. l) din OUG 34/2014, biletele pentru un eveniment cu dată și oră stabilite "
                        "nu se pot returna în 14 zile de la cumpărare.",
    "event.withdraw_ack": "Am citit și înțeleg că nu am drept de retragere pentru acest bilet.",
    "event.buy_free": "Ia biletul gratuit", "event.buy_total": "Plătește {total}",
    "event.sold_out": "Epuizat", "event.ended": "Evenimentul a început sau s-a încheiat.",
    "event.private_badge": "Eveniment privat",
    # --- ticket page
    "ticket.h": "Biletele tale", "ticket.for": "Pentru", "ticket.code": "Cod text (dacă scanarea nu merge)",
    "ticket.one": "Bilet", "ticket.qr_label": "Cod QR pentru biletul {n}",
    "ticket.show": "Arată codul QR la intrare.",
    "ticket.pending_h": "Așteptăm plata",
    "ticket.pending_p": "Biletele apar aici imediat ce plata este confirmată. Pagina se actualizează singură.",
    "ticket.expired_h": "Rezervarea a expirat",
    "ticket.expired_p": "Locurile au fost eliberate. Poți încerca din nou de pe pagina evenimentului.",
    "ticket.refunded_h": "Comanda a fost rambursată",
    "ticket.refunded_p": "Suma plătită ({total}) se întoarce integral pe cardul folosit la plată, în câteva zile lucrătoare. Biletele acestei comenzi nu mai sunt valabile.",
    "ticket.other_h": "Comanda nu are bilete active", "ticket.void": "Anulat", "ticket.used": "Folosit",
    "ticket.noqr": "Codul QR nu s-a putut afișa. Folosește codul text de mai jos.",
    "ticket.save": "Salvează această pagină sau emailul primit. Biletele sunt personale, nu le distribui.",
    "ticket.event_page": "Pagina evenimentului",
    # --- dashboard
    "dash.h": "Panou locație", "dash.key_h": "Intră cu cheia API",
    "dash.key_p": "Cheia ta a fost afișată o singură dată, la creare. Se păstrează doar cât ține această filă.",
    "dash.key_l": "Cheia API", "dash.key_btn": "Intră", "dash.logout": "Ieși",
    "dash.month": "Bilete vândute luna aceasta", "dash.due": "De plată luna aceasta",
    "dash.free_left": "Evenimente de probă rămase", "dash.events": "Evenimentele tale",
    "dash.none": "Nu ai niciun eveniment încă.", "dash.new": "Creează un eveniment",
    "dash.sold": "Vândute", "dash.held": "Rezervate", "dash.left": "Rămase", "dash.gross": "Încasat (bilete)",
    "dash.fees": "Taxe cumpărători", "dash.comm": "Comision", "dash.door": "Cod de ușă",
    "dash.open": "Deschide pagina", "dash.status": "Stare", "dash.private": "privat",
    "dash.loading": "Se încarcă...",
    "dash.pay_issues_h": "Probleme de plată deschise: {n}",
    "dash.pay_issues_p": "Aceste comenzi erau deja plătite și au mai primit o plată: cumpărătorul a plătit de două ori. "
                         "Comanda și biletele rămân la fel. Returnează a doua plată cu butonul de la fiecare; dacă ai "
                         "returnat-o altfel (din contul Stripe), marcheaz-o rezolvată. Nimic nu se returnează singur.",
    "dash.pay_issue_line": "{event}: a doua plată de {amount} (referința {ref}), primită pe {when}. Comanda {order}.",
    "dash.pay_issue_noamount": "sumă necomunicată",
    "status.draft": "Ciornă", "status.published": "Publicat", "status.cancelled": "Anulat",
    # --- door code
    "door.h": "Cod de ușă",
    "door.p": "Personalul de la intrare folosește acest cod de 6 cifre în aplicația Scanner. Un cod nou îl înlocuiește pe cel vechi.",
    "door.btn": "Generează cod nou", "door.once": "Codul se afișează o singură dată. Notează-l acum.",
    "door.scan": "Deschide Scanner", "door.back": "Înapoi la panou",
    "door.cleared": "Codul a fost șters din pagină.",
    # --- error pages
    "error.h": "Ceva nu a mers", "error.404": "Pagina nu există.", "error.404_h": "Nu am găsit pagina", "error.410_h": "Eveniment anulat",
    "error.405": "Metodă nepermisă.", "error.500": "Eroare pe server. Încearcă din nou în câteva minute.",
    "error.home": "Înapoi la prima pagină",
    # --- wizard
    "wiz.title": "Pornește în 4 pași", "wiz.progress": "Progres",
    "wiz.s1": "Locația", "wiz.s2": "Plăți", "wiz.s3": "Bun venit", "wiz.s4": "Primul eveniment",
    "wiz.s1_h": "Profilul locației", "wiz.s1_p": "Salvăm fiecare pas. Poți continua mai târziu cu aceeași cheie.",
    "wiz.s2_h": "Plata către tine (mod test)",
    "wiz.s2_stripe_h": "Plățile cu cardul (Stripe)",
    "wiz.stripe_p": "Banii din bilete ajung direct în contul Stripe al localului. Stripe îți cere datele firmei și contul "
                    "bancar, apoi te aduce înapoi aici. KronVenue își reține doar comisionul și taxa de procesare; "
                    "taxele Stripe le plătește KronVenue.",
    "wiz.stripe_btn": "Conectează contul Stripe",
    "wiz.stripe_check": "Am terminat, verifică din nou",
    "js.stripe_wait": "Te ducem la Stripe…",
    "js.stripe_checking": "Verificăm contul Stripe…",
    "js.stripe_pending": "Stripe încă verifică datele sau mai cere câteva informații. Continuă cu butonul „Conectează "
                         "contul Stripe”.",
    "js.stripe_ready": "Contul Stripe e gata: localul poate primi plăți cu cardul.",
    "wiz.f_email": "Email proprietar", "wiz.f_name": "Numele locației", "wiz.f_address": "Adresa",
    "wiz.f_city": "Orașul", "wiz.f_capacity": "Capacitate (persoane)", "wiz.f_tax": "CUI / cod fiscal",
    "wiz.f_tax_hint": "Exemplu: RO12345678", "wiz.f_iban": "Cont IBAN pentru încasări",
    "wiz.f_iban_hint": "Mod test: nu se mută bani. Exemplu: RO49AAAA1B31007593840000",
    "wiz.f_title": "Titlul evenimentului", "wiz.f_when": "Data și ora", "wiz.f_count": "Număr de bilete",
    "wiz.f_price": "Preț bilet (RON)", "wiz.f_price_hint": "Pune 0 pentru bilete gratuite.",
    "wiz.f_private": "Eveniment privat (doar cu link de invitație)",
    "wiz.f_private_hint": "Evenimentele private nu apar în nicio listă.",
    "wiz.next": "Salvează și continuă", "wiz.publish": "Publică evenimentul",
    "wiz.have_key": "Am deja o cheie API", "wiz.use_key": "Folosește cheia",
    "wiz.key_h": "Salvează cheia API acum",
    "wiz.key_p": "O vezi o singură dată. Fără ea nu poți intra în panou din altă filă sau de pe alt telefon. Din Panou îți poți face oricând una nouă; dacă ai pierdut-o, scrie-ne de pe emailul proprietarului.",
    "wiz.welcome_h": "Primele 2 evenimente cu plată sunt fără comision",
    "wiz.welcome_p": "Publici primele {n} evenimente cu plată fără taxă fixă și fără comision, cu până la {m} de bilete "
                     "fiecare. Evenimentele cu intrare liberă nu costă nimic și nu au limită de bilete. "
                     "Apoi se aplică prețurile din pagina principală.",
    "wiz.welcome_btn": "Creez primul eveniment",
    "wiz.done_h": "Evenimentul este publicat", "wiz.done_p": "Trimite linkul mai departe.",
    "wiz.done_invite": "Link de invitație (se afișează o singură dată)",
    "wiz.done_dash": "Mergi la panou", "wiz.done_door": "Generează codul de ușă",
    "wiz.done_cap": "Capacitatea a fost limitată la {m} de bilete pentru evenimentele din perioada gratuită.",
    "wiz.done_event": "Pagina evenimentului",
    # --- browser script messages
    "js.working": "Se procesează...", "js.saving": "Se salvează...", "js.ok": "În regulă.",
    "js.err_network": "Nu ne-am putut conecta. Verifică internetul și încearcă din nou.",
    "js.err_generic": "Ceva nu a mers. Încearcă din nou.",
    "js.v_required": "Câmp obligatoriu.",
    "js.v_email": "Introdu o adresă de email validă.",
    "js.v_max": "Maxim {n} de caractere.",
    "js.v_int_range": "Introdu un număr întreg între {lo} și {hi}.",
    "js.v_capacity_venue": "Maxim {n} de locuri: atât are locația ta.",
    "js.v_capacity_trial": "Perioada gratuită: acest eveniment va avea cel mult {n} de bilete.",
    "js.v_tax": "Doar litere și cifre, între 2 și 32 de caractere.",
    "js.v_iban_format": "Formă greșită. Exemplu: RO49AAAA1B31007593840000.",
    "js.v_iban_sum": "IBAN invalid: suma de control nu se potrivește. Verifică numărul.",
    "js.v_iban_ok": "IBAN valid.",
    "js.v_date_invalid": "Alege data și ora.",
    "js.v_date_future": "Data trebuie să fie în viitor.",
    "js.v_price": "Preț valid, de exemplu 30 sau 30,50 (maxim 2 zecimale).",
    "js.v_price_free": "Bilete gratuite: cumpărătorii nu plătesc nimic, iar evenimentul nu consumă un eveniment de probă.",
    "js.v_qty": "Alege între 1 și {n} bilete.",
    "js.v_ack": "Bifează că ai citit informarea despre dreptul de retragere.",
    "js.v_key": "Introdu cheia API.",
    "js.pay_test": "Plătește (test)", "js.pay_wait": "Plata se confirmă...",
    "js.pay_test_note": "Mod test: nu se face nicio plată reală. Folosește butonul ca să marchezi comanda ca plătită.",
    "js.pay_other": "Comanda este rezervată 10 minute. Finalizează plata, apoi deschide pagina biletelor.",
    "js.key_bad": "Cheia nu este validă. Verific-o și încearcă din nou.",
    "js.copy_fail": "Nu am putut copia. Selectează textul și copiază-l manual.",
    # --- email (outbox)
    "email.subject": "Biletele tale pentru {title}", "email.hello": "Salut,",
    "email.intro": "Plata a fost confirmată. Biletele tale pentru", "email.when": "Când",
    "email.open": "Deschide biletele", "email.codes": "Coduri text (dacă scanarea nu merge)",
    "email.link": "Biletele cu cod QR sunt aici", "email.foot": "Biletele sunt personale. Nu le distribui.",
    "email.qty": "Număr de bilete", "email.total": "Total plătit",
    # --- API messages (error codes stay stable, only the text changes)
    "api.not_found": "Nu am găsit ce cauți.", "api.nf_event": "Evenimentul nu există.",
    "api.event_cancelled": "Evenimentul a fost anulat de organizator. Cei care au cumpărat bilete online primesc banii înapoi integral.",
    "api.nf_order": "Comanda nu există.", "api.nf_route": "Adresa nu există.",
    "api.not_active": "Acțiunea nu este disponibilă acum.", "api.sold_out": "Nu mai sunt bilete.",
    "api.bad_input": "Datele trimise nu sunt valide.", "api.forbidden": "Nu ai acces.",
    "api.expired": "Perioada a expirat.", "api.unauthorized": "Cheie API lipsă sau invalidă.",
    "api.session": "Sesiune lipsă, invalidă sau expirată.", "api.rate_limited": "Prea multe încercări. Încearcă mai târziu.",
    "api.bad_json": "Corpul cererii trebuie să fie JSON valid (obiect).",
    "api.unsupported": "Trimite Content-Type: application/json.",
    "api.too_large": "Cererea este prea mare.", "api.method": "Metodă nepermisă pentru această adresă.",
    "api.server": "Eroare pe server. Încearcă din nou.", "api.login_failed": "Eveniment sau cod de ușă invalid.",
    "api.no_payments": "Plățile nu sunt configurate încă pe acest server.",
    "api.no_payments_venue": "Acest local nu poate primi încă plăți cu cardul. Încearcă mai târziu.",
    "api.stripe_unavailable": "Stripe nu răspunde acum. Încearcă din nou peste un minut.",
    "api.bad_signature": "Semnătură invalidă.", "api.bad_payload": "Conținut invalid.",
    "api.v_email": "Introdu o adresă de email validă.", "api.v_qty": "Numărul de bilete trebuie să fie între 1 și 10.",
    "api.v_idem": "Cheia de idempotență trebuie să aibă între 8 și 128 de caractere (litere, cifre, - _ . :).",
    "api.v_id": "Identificator invalid.", "api.v_text": "{field} este obligatoriu (maxim {n} de caractere).",
    "api.v_iban": "Contul trebuie să fie un IBAN valid.", "api.v_invite": "Token de invitație invalid.",
    "api.v_door": "Codul de ușă trebuie să aibă 6 cifre.",
    "api.e_email_taken": "Acest email este deja înregistrat.", "api.e_tax_taken": "Acest cod fiscal este deja înregistrat.",
    "api.e_payout_taken": "Acest cont de plată este deja legat.",
    "api.e_range": "{field} trebuie să fie un număr întreg între {lo} și {hi}.",
    "api.e_required": "{field} este obligatoriu (maxim {n} de caractere).",
    "api.e_future": "Data evenimentului trebuie să fie în viitor.",
    "api.e_cap_venue": "Capacitatea evenimentului depășește capacitatea locației.",
    "api.e_profile_first": "Completează mai întâi profilul locației.",
    "api.e_not_onboarded": "Locația nu a terminat pașii de înscriere.",
    "api.e_started": "Evenimentul a început deja.", "api.e_not_on_sale": "Evenimentul nu este la vânzare.",
    "api.e_not_enough": "Nu mai sunt suficiente bilete.", "api.e_hold_gone": "Rezervarea a expirat și biletele nu mai sunt disponibile.",
    "api.e_refunded": "Comanda a fost rambursată.", "api.e_iso": "{field} trebuie să fie o dată validă (ISO-8601).",
    "api.e_visibility": "Vizibilitatea trebuie să fie public sau privat.",
    "api.e_scans": "Lista de scanări este invalidă.",
    "api.e_idem_reuse": "Cheia de idempotență a fost deja folosită cu alte date. Reîncarcă pagina și încearcă din nou.",
    "api.e_limit": "Ai atins limita de bilete gratuite pentru acest eveniment.",
    "api.e_amount": "Suma plătită nu corespunde totalului comenzii.",
    "field.token": "Codul biletului", "field.amount_bani": "Suma",
    "field.capacity": "Capacitatea", "field.qty": "Numărul de bilete", "field.price_bani": "Prețul",
    "field.title": "Titlul", "field.name": "Numele", "field.address": "Adresa", "field.city": "Orașul",
    "field.company_tax_id": "Codul fiscal", "field.starts_at": "Data de început", "field.account_ref": "Contul",
    "field.device_id": "ID-ul dispozitivului", "field.idempotency_key": "Cheia de idempotență",
    "field.scanned_at": "Ora scanării", "field.owner_email": "Emailul",
    # --- the venue's API key (Dashboard, keydash.js)
    "apikey.h": "Cheia de acces",
    "apikey.p": "Cu cheia intri în Panou și în celelalte pagini ale localului, iar programele tale apelează API-ul. Fă-ți una nouă dacă cheia a ajuns la cineva care nu trebuie să o aibă sau dacă un telefon cu ea s-a pierdut. Cheia veche nu mai merge din acel moment, nicăieri: în alte file, pe telefoane, în scripturi și în integrări pui cheia nouă.",
    "apikey.ack": "Înțeleg că cheia de acum nu va mai merge nicăieri.",
    "apikey.btn": "Fă-mi o cheie nouă",
    "apikey.need_ack": "Bifează întâi că înțelegi că cheia de acum nu va mai merge.",
    "apikey.new_h": "Cheia nouă. Salveaz-o acum: o vezi o singură dată.",
    "apikey.new_p": "În fila aceasta ești deja intrat cu ea. Pune-o într-un manager de parole.",
    "apikey.done": "Gata: cheia veche nu mai merge.",
    "apikey.v_confirm": "Trimite confirm: true ca să faci o cheie nouă (cheia de acum nu va mai merge).",
}

EN = {
    "a11y.skip": "Skip to content",
    "nav.start": "Start", "nav.dash": "Dashboard", "nav.scan": "Scanner", "nav.aria": "Main navigation",
    "lang.switch": "RO", "lang.switch_label": "Comută în română",
    "footer.text": "KronVenue. Tickets for local events, no subscription.",
    "common.free": "Free", "common.copy": "Copy", "common.copied": "Copied",
    "home.title": "Tickets for local events",
    "home.hero_h": "Sell tickets to your venue's events.",
    "home.hero_p": "Create an event in two minutes, publish it, and let people buy from their phone. "
                   "At the door you scan tickets with a phone, even without internet.",
    "home.cta_start": "Start free", "home.cta_dash": "Go to dashboard",
    "home.how_h": "How it works",
    "home.how1_h": "1. Venue profile", "home.how1_p": "Name, address, capacity and company details.",
    "home.how2_h": "2. Payout to you", "home.how2_p": "Add the IBAN that receives your money (test mode for now).",
    "home.how3_h": "3. First event", "home.how3_p": "Title, date, ticket count, price. Public or invite-only.",
    "home.price_h": "Plain pricing",
    "home.price_free": "Your first {n} paid events carry no commission, up to {m} tickets each.",
    "home.price_free_entry": "Free-entry events cost nothing: no commission and no ticket limit. "
                             "They do not use up your {n} trial events.",
    "home.price_flat": "After that: {small} per event (up to {big_min} tickets) or {big} per event (bigger).",
    "home.price_noflat": "After that: no fee per event and no subscription.",
    "home.price_comm": "Commission per paid ticket: from {hi}% down to {lo}%, depending on how many tickets you sell "
                       "in a month. Free tickets carry no commission.",
    "home.price_comm_one": "Commission of {pct}% per paid ticket (at least {min}, never more than the ticket price). "
                           "Free tickets carry no commission.",
    "home.price_buyer": "Buyers see the final price from the start: tickets plus a processing fee "
                        "({bps}% of tickets + {fixed} per order).",
    "home.upcoming_h": "Coming up", "home.upcoming_none": "There are no public events right now.",
    "event.when": "When", "event.where": "Where", "event.price": "Ticket price", "event.left": "Places left",
    "event.qty": "Number of tickets", "event.qty_less": "Fewer tickets", "event.qty_more": "More tickets",
    "event.email": "Your email", "event.email_hint": "We send the tickets here.",
    "event.sum_h": "What you pay", "event.sum_tickets": "Tickets", "event.sum_fee": "Processing fee",
    "event.sum_total": "Total",
    "event.sum_incl": "Final price, fee included. Nothing is added at payment.",
    "event.withdraw_h": "Right of withdrawal",
    "event.withdraw_p": "Under art. 16(l) of Romanian Government Emergency Ordinance 34/2014, tickets for an event with a "
                        "fixed date and time cannot be returned within 14 days of purchase.",
    "event.withdraw_ack": "I have read this and understand I have no right of withdrawal for this ticket.",
    "event.buy_free": "Get the free ticket", "event.buy_total": "Pay {total}",
    "event.sold_out": "Sold out", "event.ended": "The event has started or ended.",
    "event.private_badge": "Private event",
    "ticket.h": "Your tickets", "ticket.for": "For", "ticket.code": "Text code (if scanning fails)",
    "ticket.one": "Ticket", "ticket.qr_label": "QR code for ticket {n}",
    "ticket.show": "Show the QR code at the entrance.",
    "ticket.pending_h": "Waiting for payment",
    "ticket.pending_p": "Your tickets appear here as soon as the payment is confirmed. This page refreshes by itself.",
    "ticket.expired_h": "The reservation expired",
    "ticket.expired_p": "The places were released. You can try again from the event page.",
    "ticket.refunded_h": "This order was refunded",
    "ticket.refunded_p": "The amount you paid ({total}) goes back in full to the card you paid with, within a few working days. The tickets of this order are no longer valid.",
    "ticket.other_h": "This order has no active tickets", "ticket.void": "Void", "ticket.used": "Used",
    "ticket.noqr": "The QR code could not be drawn. Use the text code below.",
    "ticket.save": "Save this page or the email you received. Tickets are personal, do not share them.",
    "ticket.event_page": "Event page",
    "dash.h": "Venue dashboard", "dash.key_h": "Sign in with your API key",
    "dash.key_p": "Your key was shown once, when you created the venue. It is kept only while this tab is open.",
    "dash.key_l": "API key", "dash.key_btn": "Sign in", "dash.logout": "Sign out",
    "dash.month": "Tickets sold this month", "dash.due": "Due this month",
    "dash.free_left": "Trial events left", "dash.events": "Your events",
    "dash.none": "You have no events yet.", "dash.new": "Create an event",
    "dash.sold": "Sold", "dash.held": "Held", "dash.left": "Remaining", "dash.gross": "Gross (tickets)",
    "dash.fees": "Buyer fees", "dash.comm": "Commission", "dash.door": "Door code",
    "dash.open": "Open page", "dash.status": "Status", "dash.private": "private",
    "dash.loading": "Loading...",
    "dash.pay_issues_h": "Open payment issues: {n}",
    "dash.pay_issues_p": "These orders were already paid and received another payment: the buyer paid twice. The order "
                         "and its tickets stay as they are. Give the second payment back with the button on each; if you "
                         "gave it back another way (in your Stripe account), mark it resolved. Nothing is refunded by itself.",
    "dash.pay_issue_line": "{event}: second payment of {amount} (reference {ref}), received on {when}. Order {order}.",
    "dash.pay_issue_noamount": "amount not given",
    "status.draft": "Draft", "status.published": "Published", "status.cancelled": "Cancelled",
    "door.h": "Door code",
    "door.p": "Door staff use this 6-digit code in the Scanner app. A new code replaces the old one.",
    "door.btn": "Generate new code", "door.once": "The code is shown once. Write it down now.",
    "door.scan": "Open Scanner", "door.back": "Back to dashboard",
    "door.cleared": "The code was cleared from this page.",
    "error.h": "Something went wrong", "error.404": "That page does not exist.", "error.404_h": "Page not found", "error.410_h": "Event cancelled",
    "error.405": "Method not allowed.", "error.500": "Server error. Try again in a few minutes.",
    "error.home": "Back to the home page",
    "wiz.title": "Get started in 4 steps", "wiz.progress": "Progress",
    "wiz.s1": "Venue", "wiz.s2": "Payout", "wiz.s3": "Welcome", "wiz.s4": "First event",
    "wiz.s1_h": "Venue profile", "wiz.s1_p": "Every step is saved. You can continue later with the same key.",
    "wiz.s2_h": "Payout to you (test mode)",
    "wiz.s2_stripe_h": "Card payments (Stripe)",
    "wiz.stripe_p": "Ticket money goes straight to the venue's own Stripe account. Stripe asks for the company details and "
                    "the bank account, then sends you back here. KronVenue keeps only its commission and the processing "
                    "fee; KronVenue pays Stripe's fees.",
    "wiz.stripe_btn": "Connect the Stripe account",
    "wiz.stripe_check": "I am done, check again",
    "js.stripe_wait": "Taking you to Stripe…",
    "js.stripe_checking": "Checking the Stripe account…",
    "js.stripe_pending": "Stripe is still checking the details or needs a little more information. Continue with "
                         "\"Connect the Stripe account\".",
    "js.stripe_ready": "The Stripe account is ready: the venue can take card payments.",
    "wiz.f_email": "Owner email", "wiz.f_name": "Venue name", "wiz.f_address": "Address",
    "wiz.f_city": "City", "wiz.f_capacity": "Capacity (people)", "wiz.f_tax": "Company tax ID",
    "wiz.f_tax_hint": "Example: RO12345678", "wiz.f_iban": "IBAN for payouts",
    "wiz.f_iban_hint": "Test mode: no money moves. Example: RO49AAAA1B31007593840000",
    "wiz.f_title": "Event title", "wiz.f_when": "Date and time", "wiz.f_count": "Number of tickets",
    "wiz.f_price": "Ticket price (RON)", "wiz.f_price_hint": "Enter 0 for free tickets.",
    "wiz.f_private": "Private event (invite link only)",
    "wiz.f_private_hint": "Private events never appear in any list.",
    "wiz.next": "Save and continue", "wiz.publish": "Publish the event",
    "wiz.have_key": "I already have an API key", "wiz.use_key": "Use this key",
    "wiz.key_h": "Save your API key now",
    "wiz.key_p": "You see it once. Without it you cannot open the dashboard from another tab or phone. You can make a new one from the Dashboard at any time; if you lost it, write to us from the owner's e-mail.",
    "wiz.welcome_h": "Your first 2 paid events carry no commission",
    "wiz.welcome_p": "Publish your first {n} paid events with no flat fee and no commission, up to {m} tickets each. "
                     "Free-entry events cost nothing and have no ticket limit. "
                     "After that the prices on the home page apply.",
    "wiz.welcome_btn": "Create my first event",
    "wiz.done_h": "Your event is published", "wiz.done_p": "Share the link.",
    "wiz.done_invite": "Invite link (shown once)",
    "wiz.done_dash": "Go to dashboard", "wiz.done_door": "Generate the door code",
    "wiz.done_cap": "Capacity was limited to {m} tickets for events in the free period.",
    "wiz.done_event": "Event page",
    "js.working": "Working...", "js.saving": "Saving...", "js.ok": "Looks good.",
    "js.err_network": "Could not connect. Check your internet and try again.",
    "js.err_generic": "Something went wrong. Try again.",
    "js.v_required": "Required.",
    "js.v_email": "Enter a valid email address.",
    "js.v_max": "At most {n} characters.",
    "js.v_int_range": "Enter a whole number between {lo} and {hi}.",
    "js.v_capacity_venue": "At most {n} places: that is your venue's capacity.",
    "js.v_capacity_trial": "Free period: this event will have at most {n} tickets.",
    "js.v_tax": "Letters and digits only, 2 to 32 characters.",
    "js.v_iban_format": "Wrong format. Example: RO49AAAA1B31007593840000.",
    "js.v_iban_sum": "Invalid IBAN: the checksum does not match. Check the number.",
    "js.v_iban_ok": "Valid IBAN.",
    "js.v_date_invalid": "Pick a date and time.",
    "js.v_date_future": "The date must be in the future.",
    "js.v_price": "A valid price, for example 30 or 30.50 (at most 2 decimals).",
    "js.v_price_free": "Free tickets: buyers pay nothing, and the event does not use up a trial event.",
    "js.v_qty": "Choose between 1 and {n} tickets.",
    "js.v_ack": "Tick the box to confirm you read the withdrawal notice.",
    "js.v_key": "Enter the API key.",
    "js.pay_test": "Pay (test)", "js.pay_wait": "Confirming payment...",
    "js.pay_test_note": "Test mode: no real payment is made. Use the button to mark the order as paid.",
    "js.pay_other": "Your order is held for 10 minutes. Finish the payment, then open your tickets page.",
    "js.key_bad": "That key is not valid. Check it and try again.",
    "js.copy_fail": "Could not copy. Select the text and copy it by hand.",
    "email.subject": "Your tickets for {title}", "email.hello": "Hello,",
    "email.intro": "Your order is confirmed. Your tickets for", "email.when": "When",
    "email.open": "Open your tickets", "email.codes": "Text codes (if scanning fails)",
    "email.link": "Your tickets with QR codes are here", "email.foot": "Tickets are personal. Do not share them.",
    "email.qty": "Tickets", "email.total": "Total paid",
    "api.not_found": "We could not find that.", "api.nf_event": "That event does not exist.",
    "api.event_cancelled": "The organiser has cancelled this event. Everyone who bought tickets online gets their money back in full.",
    "api.nf_order": "That order does not exist.", "api.nf_route": "That address does not exist.",
    "api.not_active": "This action is not available right now.", "api.sold_out": "No tickets left.",
    "api.bad_input": "The data sent is not valid.", "api.forbidden": "You do not have access.",
    "api.expired": "The time window has passed.", "api.unauthorized": "Missing or invalid API key.",
    "api.session": "Missing, invalid or expired session.", "api.rate_limited": "Too many attempts. Try again later.",
    "api.bad_json": "The request body must be valid JSON (an object).",
    "api.unsupported": "Send Content-Type: application/json.",
    "api.too_large": "The request is too large.", "api.method": "Method not allowed for this address.",
    "api.server": "Server error. Try again.", "api.login_failed": "Invalid event or door code.",
    "api.no_payments": "Payments are not configured on this server yet.",
    "api.no_payments_venue": "This venue cannot take card payments yet. Please try again later.",
    "api.stripe_unavailable": "Stripe is not answering right now. Please try again in a minute.",
    "api.bad_signature": "Invalid signature.", "api.bad_payload": "Invalid payload.",
    "api.v_email": "Enter a valid email address.", "api.v_qty": "The ticket count must be between 1 and 10.",
    "api.v_idem": "The idempotency key must be 8 to 128 characters (letters, digits, - _ . :).",
    "api.v_id": "Invalid identifier.", "api.v_text": "{field} is required (max {n} characters).",
    "api.v_iban": "The account must be a valid IBAN.", "api.v_invite": "Invalid invite token.",
    "api.v_door": "The door code must be 6 digits.",
    "api.e_email_taken": "This email is already registered.", "api.e_tax_taken": "This company tax ID is already registered.",
    "api.e_payout_taken": "This payout account is already linked.",
    "api.e_range": "{field} must be a whole number between {lo} and {hi}.",
    "api.e_required": "{field} is required (max {n} characters).",
    "api.e_future": "The event date must be in the future.",
    "api.e_cap_venue": "The event capacity exceeds the venue capacity.",
    "api.e_profile_first": "Complete the venue profile first.",
    "api.e_not_onboarded": "The venue has not finished onboarding.",
    "api.e_started": "The event has already started.", "api.e_not_on_sale": "The event is not on sale.",
    "api.e_not_enough": "Not enough tickets left.", "api.e_hold_gone": "The reservation expired and the tickets are gone.",
    "api.e_refunded": "The order was refunded.", "api.e_iso": "{field} must be a valid date (ISO-8601).",
    "api.e_visibility": "Visibility must be public or private.",
    "api.e_scans": "The scan list is invalid.",
    "api.e_idem_reuse": "That idempotency key was already used with different details. Reload the page and try again.",
    "api.e_limit": "You reached the free ticket limit for this event.",
    "api.e_amount": "The amount paid does not match the order total.",
    "field.token": "Ticket code", "field.amount_bani": "Amount",
    "field.capacity": "Capacity", "field.qty": "Ticket count", "field.price_bani": "Price",
    "field.title": "Title", "field.name": "Name", "field.address": "Address", "field.city": "City",
    "field.company_tax_id": "Company tax ID", "field.starts_at": "Start date", "field.account_ref": "Account",
    "field.device_id": "Device ID", "field.idempotency_key": "Idempotency key",
    "field.scanned_at": "Scan time", "field.owner_email": "Email",
    "apikey.h": "Access key",
    "apikey.p": "The key opens the Dashboard and the venue's other pages, and your programs call the API with it. Make a new one if the key reached someone who should not have it or a phone with it was lost. The old key stops working at that moment, everywhere: put the new one in other tabs, phones, scripts and integrations.",
    "apikey.ack": "I understand the current key will stop working everywhere.",
    "apikey.btn": "Make me a new key",
    "apikey.need_ack": "First tick that you understand the current key will stop working.",
    "apikey.new_h": "Your new key. Save it now: you see it only once.",
    "apikey.new_p": "This tab already uses it. Put it in a password manager.",
    "apikey.done": "Done: the old key no longer works.",
    "apikey.v_confirm": "Send confirm: true to make a new key (the current key will stop working).",
}

STRINGS = {"ro": RO, "en": EN}


def register(prefix: str, ro: dict, en: dict) -> None:
    """Let an extension module add its own texts. Keys must start with `prefix`, exist in both languages,
    and never overwrite an existing key. Call it at import time of the extension."""
    if set(ro) != set(en):
        raise ValueError(f"{prefix}: Romanian and English keys differ: {sorted(set(ro) ^ set(en))}")
    for key in ro:
        if not key.startswith(prefix):
            raise ValueError(f"{key!r} does not start with {prefix!r}")
        if key in RO:
            raise ValueError(f"{key!r} already exists")
    RO.update(ro)
    EN.update(en)


def missing_keys() -> dict:
    """Keys present in one language only. Both lists must be empty."""
    return {"ro_only": sorted(set(RO) - set(EN)), "en_only": sorted(set(EN) - set(RO))}


def tr(lang: str, key: str, **kw) -> str:
    """Raw (unescaped) text. Unknown language falls back to Romanian; unknown key returns the key."""
    d = STRINGS.get(lang) or RO
    text = d.get(key)
    if text is None:
        text = RO.get(key, key)
    if kw:
        text = text.format(**{k: str(v) for k, v in kw.items()})
    return text


_ACCEPT_RE = re.compile(r"^\s*([A-Za-z*-]{1,16})\s*(?:;\s*q\s*=\s*([0-9.]{1,5}))?\s*$")


def from_accept_language(header: str | None) -> str | None:
    """Best supported language from an Accept-Language header, or None."""
    if not header or len(header) > 300:
        return None
    best, best_q = None, 0.0
    for part in header.split(",")[:20]:
        m = _ACCEPT_RE.match(part)
        if not m:
            continue
        tag = m.group(1).lower().split("-")[0]
        try:
            q = float(m.group(2)) if m.group(2) else 1.0
        except ValueError:
            continue
        if tag in LANGS and q > best_q:
            best, best_q = tag, q
    return best


def pick_lang(query_lang: str | None, cookie_lang: str | None, accept_language: str | None) -> str:
    """?lang= first, then cookie, then Accept-Language, default Romanian."""
    for cand in (query_lang, cookie_lang):
        if cand in LANGS:
            return cand
    return from_accept_language(accept_language) or DEFAULT


def script_js() -> str:
    """JavaScript that exposes the whole table to the browser scripts as window.KV_I18N."""
    # The developer docs are rendered on the server, so their long texts are not sent to every page.
    browser = {lang: {k: v for k, v in table.items() if not k.startswith("docs.")} for lang, table in STRINGS.items()}
    return "window.KV_I18N = " + json.dumps(browser, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/") + ";\n"


# --------------------------------------------------------------------------- API error messages

_PATTERNS = [
    (re.compile(r"a valid (?:owner )?email is required"), "api.v_email", None),
    (re.compile(r"company tax id is already registered"), "api.e_tax_taken", None),
    (re.compile(r"email is already registered"), "api.e_email_taken", None),
    (re.compile(r"payout account is already linked"), "api.e_payout_taken", None),
    (re.compile(r"^(\w+) must be an integer between (-?\d+) and (-?\d+)"), "api.e_range", ("field", "lo", "hi")),
    (re.compile(r"^(\w+) is required \(max (\d+) characters\)"), "api.e_required", ("field", "n")),
    (re.compile(r"starts_at must be in the future"), "api.e_future", None),
    (re.compile(r"event capacity exceeds venue capacity"), "api.e_cap_venue", None),
    (re.compile(r"complete the venue profile first"), "api.e_profile_first", None),
    (re.compile(r"venue onboarding is not complete"), "api.e_not_onboarded", None),
    (re.compile(r"event already started"), "api.e_started", None),
    (re.compile(r"event is not on sale"), "api.e_not_on_sale", None),
    (re.compile(r"not enough tickets left"), "api.e_not_enough", None),
    (re.compile(r"hold expired and the tickets are gone"), "api.e_hold_gone", None),
    (re.compile(r"order was refunded"), "api.e_refunded", None),
    (re.compile(r"^(\w+) (?:must be an ISO-8601 string|is not a valid ISO-8601 time)"), "api.e_iso", ("field",)),
    (re.compile(r"visibility must be public or private"), "api.e_visibility", None),
    (re.compile(r"scans must be a list|each scan needs"), "api.e_scans", None),
    (re.compile(r"idempotency_key was already used"), "api.e_idem_reuse", None),
    (re.compile(r"ticket limit per email reached"), "api.e_limit", None),
    (re.compile(r"payment amount does not match"), "api.e_amount", None),
    (re.compile(r"^event not found"), "api.nf_event", None),
    (re.compile(r"^order not found"), "api.nf_order", None),
]

_CODE_KEYS = {
    "not_found": "api.not_found", "not_active": "api.not_active", "sold_out": "api.sold_out",
    "bad_input": "api.bad_input", "forbidden": "api.forbidden", "expired": "api.expired",
}


def engine_message(lang: str, code: str, message: str) -> str:
    """Localised text for an EngineError. The stable machine code is returned separately by the API."""
    for rx, key, groups in _PATTERNS:
        m = rx.search(message or "")
        if m:
            kw = {}
            if groups:
                for name, val in zip(groups, m.groups()):
                    kw[name] = tr(lang, f"field.{val}") if name == "field" and f"field.{val}" in RO else val
            return tr(lang, key, **kw)
    return tr(lang, _CODE_KEYS.get(code, "api.bad_input"))
