"""Romanian and English texts of the directory, the guide, the bot page and the editor page (prefix `dir.`)."""
from __future__ import annotations

from .. import i18n

RO = {
    # directory
    "dir.title": "Evenimente în Brașov",
    "dir.meta": "Agenda evenimentelor din Brașov: concerte, teatru, stand-up, expoziții și evenimente gratuite. "
                "Biletele KronVenue le cumperi aici, pentru restul te trimitem la organizator.",
    "dir.lead": "Ce se întâmplă în oraș. Biletele vândute prin KronVenue le cumperi direct de aici; pentru celelalte "
                "evenimente te trimitem pe site-ul organizatorului.",
    "dir.when_aria": "Perioada", "dir.when_all": "Toate", "dir.when_today": "Azi",
    "dir.when_weekend": "Weekendul acesta", "dir.when_week": "Săptămâna aceasta",
    "dir.f_cat": "Categorie", "dir.f_price": "Preț", "dir.f_venue": "Locație", "dir.any": "Oricare",
    "dir.free": "Gratuit", "dir.paid": "Cu plată", "dir.apply": "Filtrează", "dir.reset": "Toate evenimentele",
    "dir.count": "Evenimente găsite: {n}",
    "dir.kv_h": "Bilete pe KronVenue",
    "dir.kv_note": "Le cumperi direct de aici, cu prețul final afișat de la început.",
    "dir.ext_h": "Din agenda orașului",
    "dir.ext_note": "Evenimente anunțate de locații și instituții din Brașov. Biletele se cumpără pe site-ul "
                    "organizatorului; acolo verifici și ora, și prețul.",
    "dir.ext_cta": "Bilete pe site-ul organizatorului",
    "dir.source": "Sursa: {name}",
    "dir.none": "Niciun eveniment pentru filtrele alese.",
    "dir.cat_concert": "Concert", "dir.cat_opera": "Operă și balet", "dir.cat_teatru": "Teatru",
    "dir.cat_standup": "Stand-up", "dir.cat_film": "Film", "dir.cat_expozitie": "Expoziție",
    "dir.cat_copii": "Pentru copii", "dir.cat_petrecere": "Petrecere", "dir.cat_festival": "Festival",
    "dir.cat_altele": "Altele",
    "dir.nav_guide": "Ghid Brașov",
    # venue pages
    "dir.venue_title": "{name}: evenimente în Brașov",
    "dir.venue_meta": "Evenimente la {name}, Brașov: date, ore și linkuri către bilete.",
    "dir.venue_address": "Adresă", "dir.venue_city": "Oraș",
    "dir.venue_none": "Momentan nu avem evenimente viitoare la această locație.",
    "dir.venue_upcoming": "Evenimente viitoare",
    # guide
    "dir.guide_h": "Ghid Brașov",
    "dir.guide_meta": "Ce faci în Brașov: articole scrise din agenda de evenimente și citite de un editor înainte de "
                      "publicare.",
    "dir.guide_none": "Nu am publicat încă niciun articol.",
    "dir.published": "Publicat {date}", "dir.updated": "actualizat {date}", "dir.sources": "Surse: {names}",
    "dir.guide_check": "Datele vin de la organizatori. Verifică ora și prețul pe pagina lor înainte să pleci.",
    "dir.guide_buy": "Cumpără bilete", "dir.guide_back": "Toate evenimentele din Brașov",
    "dir.guide_summary_h": "Pe scurt",
    # bot page
    "dir.bot_title": "KronVenueBot",
    "dir.bot_h": "KronVenueBot: cine este și ce citește",
    "dir.bot_p1": "KronVenueBot este robotul KronVenue. Citește agenda publică a câtorva locații și instituții din "
                  "Brașov, ca să le arătăm evenimentele în ghidul nostru, cu link către pagina lor.",
    "dir.bot_ua": "Se prezintă cu acest User-Agent:",
    "dir.bot_rules_h": "Reguli pe care le respectă",
    "dir.bot_r1": "Citește robots.txt înainte de fiecare cerere și respectă Disallow și Crawl-delay.",
    "dir.bot_r2": "Cel mult o cerere la 10 secunde pe același site și doar câteva pagini pe rulare, de obicei o dată "
                  "pe zi.",
    "dir.bot_r3": "Nu rulează JavaScript, nu se autentifică și nu ocolește paywall-uri, captcha sau alte protecții "
                  "anti-bot. Dacă un site îl refuză, se oprește.",
    "dir.bot_r4": "Păstrează doar faptele (titlu, dată, oră, locație, prețul afișat) și linkul către pagina "
                  "originală. Nu copiază descrieri sau imagini și nu colectează date personale.",
    "dir.bot_r5": "La fiecare eveniment afișăm sursa, iar pentru bilete trimitem vizitatorul la organizator.",
    "dir.bot_optout_h": "Cum îl oprești",
    "dir.bot_optout_p": "Adaugă în robots.txt de pe site-ul tău:",
    "dir.bot_contact": "Pentru ștergerea datelor sau orice întrebare: {contact}. Oprim sursa și ștergem evenimentele "
                       "ei în cel mult două zile lucrătoare.",
    "dir.bot_contact_missing": "[adresă de contact pentru opt-out: de completat]",
    "dir.bot_list_h": "Site-uri citite acum",
    "dir.bot_list_none": "Momentan niciunul.",
    # editor page
    "dir.adm_title": "Articole: aprobare",
    "dir.adm_token_hint": "Un token de administrare kva_ cu dreptul content:write (pe server: scripts/admin.py "
                          "create-token --scopes content:write). Vechiul KRONVENUE_ADMIN_TOKEN încă merge; înlocuiește-l.",
    "dir.adm_scope": "Tokenul este valid, dar nu are dreptul content:write. Creează pe server un token de superuser cu "
                     "acest drept.",
    "dir.adm_nav": "Pagini de administrare", "dir.adm_nav_articles": "Articole",
    "dir.adm_nav_partners": "Parteneri", "dir.adm_nav_admin": "Administrare platformă",
    "dir.adm_login_h": "Intră ca editor", "dir.adm_token": "Token de administrare", "dir.adm_login": "Intră",
    "dir.adm_bad": "Token greșit.", "dir.adm_logout": "Ieși",
    "dir.adm_policy_h": "De ce nu publicăm nimic automat",
    "dir.adm_policy": "Politicile Google împotriva spamului tratează paginile generate automat, în număr mare, cu "
                      "scopul de a urca în căutări drept „scaled content abuse”. De aceea fiecare articol rămâne "
                      "ciornă până când îl citești, verifici datele și linkurile și îl aprobi. Nu aproba ce n-ai "
                      "citit; respinge articolele subțiri sau repetitive și adaugă ce știi tu despre oraș.",
    "dir.adm_drafts_h": "Ciorne", "dir.adm_published_h": "Publicate", "dir.adm_rejected_h": "Respinse",
    "dir.adm_none": "Nimic aici.", "dir.adm_preview": "Previzualizează", "dir.adm_approve": "Aprobă și publică",
    "dir.adm_reject": "Respinge", "dir.adm_unpublish": "Retrage", "dir.adm_editor": "Numele tău (editor)",
    "dir.adm_ai": "Intro scris cu AI: verifică fiecare afirmație.", "dir.adm_tpl": "Intro din șablon",
    "dir.adm_items": "{n} evenimente", "dir.adm_period": "Perioada: {p}",
    "dir.adm_draft": "Ciornă", "dir.adm_pub": "Publicat", "dir.adm_rej": "Respins",
    "dir.adm_sources_h": "Surse", "dir.adm_src": "Sursă", "dir.adm_src_on": "Activă",
    "dir.adm_src_last": "Ultima rulare", "dir.adm_src_status": "Rezultat", "dir.yes": "da", "dir.no": "nu",
    "dir.adm_done": "Gata.", "dir.adm_csrf": "Formularul a expirat. Reîncarcă pagina și încearcă din nou.",
    "dir.adm_preview_note": "Previzualizare: această ciornă nu este publică.",
    "dir.adm_cli": "Același lucru din linia de comandă: python scripts/directory_admin.py list | approve ID | reject ID | "
                   "unpublish ID.",
}

EN = {
    "dir.title": "Events in Brașov",
    "dir.meta": "What's on in Brașov: concerts, theatre, stand-up, exhibitions and free events. KronVenue tickets are "
                "sold here; for the rest we send you to the organiser.",
    "dir.lead": "What's on in town. Tickets sold through KronVenue can be bought right here; for every other event we "
                "send you to the organiser's website.",
    "dir.when_aria": "When", "dir.when_all": "All", "dir.when_today": "Today",
    "dir.when_weekend": "This weekend", "dir.when_week": "This week",
    "dir.f_cat": "Category", "dir.f_price": "Price", "dir.f_venue": "Venue", "dir.any": "Any",
    "dir.free": "Free", "dir.paid": "Paid", "dir.apply": "Filter", "dir.reset": "All events",
    "dir.count": "Events found: {n}",
    "dir.kv_h": "Tickets on KronVenue",
    "dir.kv_note": "Buy them right here, with the final price shown from the start.",
    "dir.ext_h": "From around town",
    "dir.ext_note": "Events announced by venues and institutions in Brașov. Tickets are sold on the organiser's "
                    "website; check the time and the price there.",
    "dir.ext_cta": "Tickets on the organiser's website",
    "dir.source": "Source: {name}",
    "dir.none": "No events match these filters.",
    "dir.cat_concert": "Concert", "dir.cat_opera": "Opera and ballet", "dir.cat_teatru": "Theatre",
    "dir.cat_standup": "Stand-up", "dir.cat_film": "Film", "dir.cat_expozitie": "Exhibition",
    "dir.cat_copii": "For children", "dir.cat_petrecere": "Party", "dir.cat_festival": "Festival",
    "dir.cat_altele": "Other",
    "dir.nav_guide": "Brașov guide",
    "dir.venue_title": "{name}: events in Brașov",
    "dir.venue_meta": "Events at {name}, Brașov: dates, times and ticket links.",
    "dir.venue_address": "Address", "dir.venue_city": "City",
    "dir.venue_none": "There are no upcoming events at this venue right now.",
    "dir.venue_upcoming": "Upcoming events",
    "dir.guide_h": "Brașov guide",
    "dir.guide_meta": "What to do in Brașov: articles written from the events calendar and read by an editor before "
                      "they are published.",
    "dir.guide_none": "No articles have been published yet.",
    "dir.published": "Published {date}", "dir.updated": "updated {date}", "dir.sources": "Sources: {names}",
    "dir.guide_check": "The details come from the organisers. Check the time and the price on their page before you go.",
    "dir.guide_buy": "Buy tickets", "dir.guide_back": "All events in Brașov",
    "dir.guide_summary_h": "In short",
    "dir.bot_title": "KronVenueBot",
    "dir.bot_h": "KronVenueBot: who it is and what it reads",
    "dir.bot_p1": "KronVenueBot is KronVenue's robot. It reads the public events calendar of a few venues and "
                  "institutions in Brașov, so that we can show their events in our guide, with a link to their page.",
    "dir.bot_ua": "It identifies itself with this User-Agent:",
    "dir.bot_rules_h": "Rules it follows",
    "dir.bot_r1": "It reads robots.txt before every request and obeys Disallow and Crawl-delay.",
    "dir.bot_r2": "At most one request every 10 seconds to the same site and only a few pages per run, usually once "
                  "a day.",
    "dir.bot_r3": "It never runs JavaScript, never logs in and never works around paywalls, captchas or other anti-bot "
                  "measures. If a site refuses it, it stops.",
    "dir.bot_r4": "It keeps only the facts (title, date, time, venue, the price shown) and the link to the original "
                  "page. It copies no descriptions or images and collects no personal data.",
    "dir.bot_r5": "Every event shows its source, and for tickets we send the visitor to the organiser.",
    "dir.bot_optout_h": "How to stop it",
    "dir.bot_optout_p": "Add this to your site's robots.txt:",
    "dir.bot_contact": "To have your data removed, or for any question: {contact}. We stop the source and delete its "
                       "events within two working days.",
    "dir.bot_contact_missing": "[opt-out contact address: to be filled in]",
    "dir.bot_list_h": "Sites read now",
    "dir.bot_list_none": "None at the moment.",
    "dir.adm_title": "Articles: approval",
    "dir.adm_token_hint": "A kva_ admin token with the content:write scope (on the server: scripts/admin.py "
                          "create-token --scopes content:write). The old KRONVENUE_ADMIN_TOKEN still works; replace it.",
    "dir.adm_scope": "The token is valid but lacks the content:write scope. Create a superuser token with this scope on "
                     "the server.",
    "dir.adm_nav": "Admin pages", "dir.adm_nav_articles": "Articles",
    "dir.adm_nav_partners": "Partners", "dir.adm_nav_admin": "Platform admin",
    "dir.adm_login_h": "Sign in as an editor", "dir.adm_token": "Admin token", "dir.adm_login": "Sign in",
    "dir.adm_bad": "Wrong token.", "dir.adm_logout": "Sign out",
    "dir.adm_policy_h": "Why nothing is published automatically",
    "dir.adm_policy": "Google's spam policies treat pages generated automatically and in bulk to rank in search as "
                      "\"scaled content abuse\". That is why every article stays a draft until you read it, check the "
                      "dates and links, and approve it. Do not approve what you have not read; reject thin or "
                      "repetitive articles and add what you know about the town.",
    "dir.adm_drafts_h": "Drafts", "dir.adm_published_h": "Published", "dir.adm_rejected_h": "Rejected",
    "dir.adm_none": "Nothing here.", "dir.adm_preview": "Preview", "dir.adm_approve": "Approve and publish",
    "dir.adm_reject": "Reject", "dir.adm_unpublish": "Unpublish", "dir.adm_editor": "Your name (editor)",
    "dir.adm_ai": "AI-written intro: check every statement.", "dir.adm_tpl": "Template intro",
    "dir.adm_items": "{n} events", "dir.adm_period": "Period: {p}",
    "dir.adm_draft": "Draft", "dir.adm_pub": "Published", "dir.adm_rej": "Rejected",
    "dir.adm_sources_h": "Sources", "dir.adm_src": "Source", "dir.adm_src_on": "Enabled",
    "dir.adm_src_last": "Last run", "dir.adm_src_status": "Result", "dir.yes": "yes", "dir.no": "no",
    "dir.adm_done": "Done.", "dir.adm_csrf": "The form expired. Reload the page and try again.",
    "dir.adm_preview_note": "Preview: this draft is not public.",
    "dir.adm_cli": "The same from the command line: python scripts/directory_admin.py list | approve ID | reject ID | "
                   "unpublish ID.",
}

if "dir.title" not in i18n.RO:  # a reload of this module must not register twice
    i18n.register("dir.", RO, EN)
