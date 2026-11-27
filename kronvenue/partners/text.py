"""Romanian and English texts of the partner pages, the /brasov/evenimente block and /admin/partners (`partner.`)."""
from __future__ import annotations

from .. import i18n

RO = {
    "partner.title": "Experiențe în Brașov și împrejurimi",
    "partner.meta": "Tururi în Brașov, excursii de o zi la Bran, Râșnov și Peleș, bilete la muzee și atracții, de la "
                    "parteneri de turism.",
    "partner.lead": "Tururi, excursii de o zi și bilete la muzee și atracții, de la parteneri de turism. Rezervi și "
                    "plătești pe site-ul partenerului.",
    "partner.disclosure": "Link de afiliere: putem primi un comision, fără cost suplimentar pentru tine.",
    "partner.disclosure_page": "Comunicare comercială: linkurile de pe această pagină sunt linkuri de afiliere. Dacă "
                               "rezervi prin ele, putem primi un comision de la partener, fără cost suplimentar pentru "
                               "tine. Prețul final și disponibilitatea le vezi pe site-ul partenerului.",
    "partner.sec_tour": "Tururi în Brașov",
    "partner.sec_daytrip": "Excursii de o zi: Bran, Râșnov, Peleș",
    "partner.sec_museum": "Muzee și atracții",
    "partner.sec_event": "Evenimente cu bilete la parteneri",
    "partner.from": "de la {price}", "partner.duration": "Durată: {d}",
    "partner.by": "Partener: {name}", "partner.cta": "Vezi pe {name}",
    "partner.free_cancel": "Anulare gratuită", "partner.instant": "Confirmare imediată",
    "partner.checked": "Preț verificat: {date}",
    "partner.price_note": "Prețul „de la” este cel mai mic preț pe persoană afișat de partener la ultima verificare, "
                          "în moneda partenerului; prețul final îl vezi pe site-ul lui.",
    "partner.none": "Momentan nu avem oferte de la parteneri.",
    "partner.near_h": "Experiențe lângă Brașov",
    "partner.near_all": "Toate experiențele",
    "partner.back": "Evenimente în Brașov",
    "partner.guide_h": "Experiențe de la parteneri",
    # admin
    "partner.adm_title": "Parteneri: produse și clicuri",
    "partner.adm_providers_h": "Parteneri", "partner.adm_provider": "Partener", "partner.adm_state": "Stare",
    "partner.adm_on": "pornit", "partner.adm_off": "oprit: lipsește {env}",
    "partner.adm_kind": "Tip", "partner.adm_kind_api": "API", "partner.adm_kind_links": "linkuri",
    "partner.adm_cache": "Cache", "partner.adm_last": "Ultima sincronizare", "partner.adm_count": "Produse",
    "partner.adm_add_h": "Adaugă un link GetYourGuide sau Civitatis",
    "partner.adm_add_p": "Lipește adresa produsului de pe site-ul partenerului și scrie tu un titlu scurt (nu copia "
                         "textele lor). Parametrul de afiliere se adaugă singur.",
    "partner.adm_url": "Adresa produsului", "partner.adm_ptitle": "Titlu (scris de tine)",
    "partner.adm_cat": "Categorie", "partner.adm_price": "Preț „de la” (opțional)", "partner.adm_currency": "Monedă",
    "partner.adm_duration": "Durată în ore (opțional)", "partner.adm_location": "Loc (opțional)",
    "partner.adm_add": "Adaugă", "partner.adm_added": "Produs adăugat.", "partner.adm_saved": "Gata.",
    "partner.adm_bad_url": "Adresa nu este un produs {name} (https, pe site-ul {name}).",
    "partner.adm_bad_title": "Scrie un titlu (cel mult 160 de caractere).",
    "partner.adm_bad_price": "Prețul trebuie să fie un număr, de exemplu 45 sau 45,50.",
    "partner.adm_bad_duration": "Durata trebuie să fie un număr de ore între 0,5 și 240.",
    "partner.adm_link_off": "Linkurile {name} sunt oprite: setează {env} pe server.",
    "partner.adm_no_link_provider": "Niciun partener de linkuri nu e pornit: setează GETYOURGUIDE_PARTNER_ID sau "
                                    "CIVITATIS_AID pe server.",
    "partner.adm_list_h": "Produse", "partner.adm_hide": "Ascunde", "partner.adm_show": "Arată",
    "partner.adm_hidden": "ascuns", "partner.adm_expired": "expirat", "partner.adm_live": "afișat",
    "partner.adm_manual": "manual", "partner.adm_none": "Niciun produs încă.",
    "partner.adm_clicks_h": "Clicuri pe zi (ultimele 30 de zile)",
    "partner.adm_clicks_p": "Numărăm doar clicurile pe /go/: fără cookie-uri, fără IP, fără date personale.",
    "partner.adm_day": "Zi", "partner.adm_clicks": "Clicuri", "partner.adm_no_clicks": "Niciun clic încă.",
    "partner.adm_sync": "Produsele de la API vin din sincronizare: python scripts/partners_sync.py (cron).",
    "partner.cat_tour": "Tur", "partner.cat_daytrip": "Excursie de o zi", "partner.cat_museum": "Muzeu",
    "partner.cat_attraction": "Atracție", "partner.cat_event": "Eveniment",
}

EN = {
    "partner.title": "Experiences in and around Brașov",
    "partner.meta": "Tours in Brașov, day trips to Bran, Râșnov and Peleș, museum and attraction tickets, from travel "
                    "partners.",
    "partner.lead": "Tours, day trips and museum and attraction tickets from travel partners. You book and pay on the "
                    "partner's website.",
    "partner.disclosure": "Affiliate link: we may earn a commission at no extra cost to you.",
    "partner.disclosure_page": "Commercial communication: the links on this page are affiliate links. If you book "
                               "through them, the partner may pay us a commission, at no extra cost to you. You see the "
                               "final price and availability on the partner's website.",
    "partner.sec_tour": "Tours in Brașov",
    "partner.sec_daytrip": "Day trips: Bran, Râșnov, Peleș",
    "partner.sec_museum": "Museums and attractions",
    "partner.sec_event": "Events with tickets from partners",
    "partner.from": "from {price}", "partner.duration": "Duration: {d}",
    "partner.by": "Partner: {name}", "partner.cta": "See on {name}",
    "partner.free_cancel": "Free cancellation", "partner.instant": "Instant confirmation",
    "partner.checked": "Price checked: {date}",
    "partner.price_note": "The \"from\" price is the lowest price per person the partner showed when we last checked, "
                          "in the partner's currency; the final price is on their website.",
    "partner.none": "There are no partner offers at the moment.",
    "partner.near_h": "Experiences near Brașov",
    "partner.near_all": "All experiences",
    "partner.back": "Events in Brașov",
    "partner.guide_h": "Experiences from partners",
    "partner.adm_title": "Partners: products and clicks",
    "partner.adm_providers_h": "Partners", "partner.adm_provider": "Partner", "partner.adm_state": "State",
    "partner.adm_on": "on", "partner.adm_off": "off: {env} is not set",
    "partner.adm_kind": "Kind", "partner.adm_kind_api": "API", "partner.adm_kind_links": "links",
    "partner.adm_cache": "Cache", "partner.adm_last": "Last sync", "partner.adm_count": "Products",
    "partner.adm_add_h": "Add a GetYourGuide or Civitatis link",
    "partner.adm_add_p": "Paste the product's address from the partner's website and write a short title yourself (do "
                         "not copy their texts). The affiliate parameter is added for you.",
    "partner.adm_url": "Product address", "partner.adm_ptitle": "Title (your own words)",
    "partner.adm_cat": "Category", "partner.adm_price": "\"From\" price (optional)", "partner.adm_currency": "Currency",
    "partner.adm_duration": "Duration in hours (optional)", "partner.adm_location": "Place (optional)",
    "partner.adm_add": "Add", "partner.adm_added": "Product added.", "partner.adm_saved": "Done.",
    "partner.adm_bad_url": "The address is not a {name} product (https, on the {name} website).",
    "partner.adm_bad_title": "Write a title (at most 160 characters).",
    "partner.adm_bad_price": "The price must be a number, for example 45 or 45.50.",
    "partner.adm_bad_duration": "The duration must be a number of hours from 0.5 to 240.",
    "partner.adm_link_off": "{name} links are off: set {env} on the server.",
    "partner.adm_no_link_provider": "No link partner is on: set GETYOURGUIDE_PARTNER_ID or CIVITATIS_AID on the server.",
    "partner.adm_list_h": "Products", "partner.adm_hide": "Hide", "partner.adm_show": "Show",
    "partner.adm_hidden": "hidden", "partner.adm_expired": "expired", "partner.adm_live": "shown",
    "partner.adm_manual": "manual", "partner.adm_none": "No products yet.",
    "partner.adm_clicks_h": "Clicks per day (last 30 days)",
    "partner.adm_clicks_p": "We count only clicks on /go/: no cookies, no IP addresses, no personal data.",
    "partner.adm_day": "Day", "partner.adm_clicks": "Clicks", "partner.adm_no_clicks": "No clicks yet.",
    "partner.adm_sync": "API products come from the sync: python scripts/partners_sync.py (cron).",
    "partner.cat_tour": "Tour", "partner.cat_daytrip": "Day trip", "partner.cat_museum": "Museum",
    "partner.cat_attraction": "Attraction", "partner.cat_event": "Event",
}

if "partner.title" not in i18n.RO:  # a reload of this module must not register twice
    i18n.register("partner.", RO, EN)
