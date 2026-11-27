"""The source registry as surveyed on 2026-11-25 (KronVenueBot, at most 5 requests per site: robots.txt, the home
page, one events page and, where the site offers one, its feed). docs/DIRECTORY.md has the same table for people.

A source is enabled only when robots.txt allows its events page AND it publishes structured data, a feed, or a plain
HTML events page we wrote an adapter for. Everything else is registered disabled with the reason, so nobody turns it
on by accident. An aggregator can never be enabled without a written agreement (a CHECK in the table: terms_note must
start with 'AGREEMENT:').
"""
from __future__ import annotations

TERMS_UNREVIEWED = ("Terms of use not found in the survey. We keep only facts (title, date, venue, price text) and the "
                    "link; ask the institution for a written OK and stop at once on request.")

SOURCES = [
    {"name": "Opera Brașov", "kind": "institution", "homepage": "https://www.opera-brasov.ro/",
     "events_url": "https://www.opera-brasov.ro/spectacole/calendar-evenimente/", "method": "adapter", "adapter": "opera",
     "enabled": True, "robots_allowed": True, "terms_note": TERMS_UNREVIEWED,
     "verdict": "robots.txt: Allow /. No JSON-LD, microdata or iCal. Plain-HTML calendar: adapter 'opera'.",
     "default_city": "Brașov", "default_category": "opera", "venue_name": "Opera Brașov",
     "venue_address": "Str. Bisericii Române 51, Brașov", "crawl_interval_hours": 24},
    {"name": "Teatrul Sică Alexandrescu", "kind": "institution", "homepage": "https://teatrulsicaalexandrescu.ro/",
     "events_url": "https://teatrulsicaalexandrescu.ro/program/", "method": "adapter", "adapter": "sica",
     "enabled": True, "robots_allowed": True, "terms_note": TERMS_UNREVIEWED,
     "verdict": "robots.txt: only /wp-admin/ disallowed. No structured data. Plain-HTML /program/ (dates without a "
                "year): adapter 'sica'.",
     "default_city": "Brașov", "default_category": "teatru", "venue_name": "Teatrul Sică Alexandrescu",
     "venue_address": "Piața Teatrului 1, Brașov", "crawl_interval_hours": 24},
    {"name": "Filarmonica Brașov", "kind": "institution", "homepage": "https://filarmonicabrasov.ro/",
     "events_url": None, "method": "ical", "adapter": None, "enabled": False, "robots_allowed": True,
     "terms_note": TERMS_UNREVIEWED,
     "verdict": "robots.txt: no rules. /concerte is a Next.js page: the concert dates are not in the HTML (JavaScript "
                "renders them) and we never run JavaScript. Needs permission or an official feed (iCal / RSS).",
     "default_city": "Brașov", "default_category": "concert", "venue_name": "Filarmonica Brașov",
     "venue_address": "Sala Patria, Bd. Eroilor 29, Brașov", "crawl_interval_hours": 24},
    {"name": "Teatrul pentru Copii Arlechino", "kind": "institution", "homepage": "https://teatrularlechino.ro/",
     "events_url": "https://teatrularlechino.ro/events/?ical=1", "method": "ical", "adapter": None,
     "enabled": True, "robots_allowed": True, "terms_note": TERMS_UNREVIEWED,
     "verdict": "robots.txt: only /wp-admin/ disallowed. Publishes an iCal feed (The Events Calendar, ?ical=1); no "
                "JSON-LD Event on the pages.",
     "default_city": "Brașov", "default_category": "copii", "venue_name": "Teatrul pentru Copii Arlechino",
     "venue_address": "Str. Apollonia Hirscher 10, Brașov", "crawl_interval_hours": 24},
    {"name": "Centrul Cultural Reduta", "kind": "institution", "homepage": "https://www.centrulculturalreduta.ro/",
     "events_url": "https://www.centrulculturalreduta.ro/categorie/evenimente", "method": "adapter", "adapter": "reduta",
     "enabled": True, "robots_allowed": True, "terms_note": TERMS_UNREVIEWED,
     "verdict": "robots.txt: no rules. No structured data; the RSS feed is posts. Plain-HTML events list: adapter 'reduta'.",
     "default_city": "Brașov", "default_category": "altele", "venue_name": "Centrul Cultural Reduta",
     "venue_address": "Str. Apollonia Hirscher 8, Brașov", "crawl_interval_hours": 24},
    {"name": "Muzeul de Artă Brașov", "kind": "institution", "homepage": "https://www.muzeulartabv.ro/",
     "events_url": "https://www.muzeulartabv.ro/ro/activitati-muzeu/expozitii-temporare/incurand.html",
     "method": "adapter", "adapter": None, "enabled": False, "robots_allowed": True, "terms_note": TERMS_UNREVIEWED,
     "verdict": "robots.txt: no rules. Plain-HTML exhibition pages, no structured data, no feed: needs an adapter "
                "(not written: exhibitions are date ranges, few per year).",
     "default_city": "Brașov", "default_category": "expozitie", "venue_name": "Muzeul de Artă Brașov",
     "venue_address": "Bd. Eroilor 21, Brașov", "crawl_interval_hours": 72},
    {"name": "Muzeul Județean de Istorie Brașov", "kind": "institution", "homepage": "https://www.brasovistorie.ro/",
     "events_url": "https://www.brasovistorie.ro/expozitii", "method": "adapter", "adapter": None, "enabled": False,
     "robots_allowed": True, "terms_note": TERMS_UNREVIEWED,
     "verdict": "robots.txt: only /wp-admin/ disallowed. Exhibition pages in plain HTML, no structured data; the RSS "
                "feed is posts without event dates: needs an adapter.",
     "default_city": "Brașov", "default_category": "expozitie", "venue_name": "Muzeul Județean de Istorie Brașov",
     "venue_address": "Piața Sfatului 30, Brașov", "crawl_interval_hours": 72},
    {"name": "Muzeul de Etnografie Brașov", "kind": "institution", "homepage": "https://etnobrasov.ro/",
     "events_url": "https://etnobrasov.ro/evenimente/", "method": "adapter", "adapter": None, "enabled": False,
     "robots_allowed": True, "terms_note": TERMS_UNREVIEWED,
     "verdict": "robots.txt: only /imunify-bot-check disallowed. /evenimente/ is plain HTML without structured data "
                "or dated entries; RSS = posts: needs an adapter or a feed.",
     "default_city": "Brașov", "default_category": "expozitie", "venue_name": "Muzeul de Etnografie Brașov",
     "venue_address": "Bd. Eroilor 21A, Brașov", "crawl_interval_hours": 72},
    {"name": "Muzeul Casa Mureșenilor", "kind": "institution", "homepage": "https://muzeulmuresenilor.ro/",
     "events_url": "https://muzeulmuresenilor.ro/evenimente/?ical=1", "method": "ical", "adapter": None,
     "enabled": True, "robots_allowed": True, "terms_note": TERMS_UNREVIEWED,
     "verdict": "robots.txt: only /wp-admin/ disallowed. Advertises an iCal feed (The Events Calendar); it was empty "
                "on 2026-11-25.",
     "default_city": "Brașov", "default_category": "concert", "venue_name": "Muzeul Casa Mureșenilor",
     "venue_address": "Piața Sfatului 25, Brașov", "crawl_interval_hours": 48},
    {"name": "Cinema City Brașov AFI", "kind": "venue", "homepage": "https://www.cinemacity.ro/",
     "events_url": None, "method": "jsonld", "adapter": None, "enabled": False, "robots_allowed": False,
     "terms_note": "Commercial chain; the programme comes from its booking system. Needs permission or a feed.",
     "verdict": "robots.txt disallows /booking. No structured data in the HTML; the programme is loaded by JavaScript. "
                "Not crawled: needs permission.",
     "default_city": "Brașov", "default_category": "film", "venue_name": "Cinema City AFI Brașov",
     "venue_address": "Bd. 15 Noiembrie 78, Brașov", "crawl_interval_hours": 24},
    {"name": "Cinema One Brașov", "kind": "venue", "homepage": "https://www.cinemaone.ro/",
     "events_url": None, "method": "jsonld", "adapter": None, "enabled": False, "robots_allowed": True,
     "terms_note": "Needs permission or a feed.",
     "verdict": "robots.txt: no rules. The site is a JavaScript-only app (an empty HTML shell); we never run JavaScript. "
                "Needs permission or a feed.",
     "default_city": "Brașov", "default_category": "film", "venue_name": "Cinema One Brașov",
     "venue_address": "Str. Zaharia Stancu 1, Brașov", "crawl_interval_hours": 24},
    {"name": "Deane's Irish Pub", "kind": "restaurant", "homepage": "https://deanes-pub.ro/",
     "events_url": None, "method": "jsonld", "adapter": None, "enabled": False, "robots_allowed": False,
     "terms_note": "Events are announced on Facebook, which is never crawled.",
     "verdict": "The listed site answers 404; no events page found. Facebook only: not crawled.",
     "default_city": "Brașov", "default_category": "concert", "venue_name": "Deane's Irish Pub",
     "venue_address": "Str. Republicii 19, Brașov", "crawl_interval_hours": 24},
    {"name": "O'Peter's Irish Pub", "kind": "restaurant", "homepage": "https://brasov.opeters-pub.ro/",
     "events_url": None, "method": "rss", "adapter": None, "enabled": False, "robots_allowed": True,
     "terms_note": "Events are announced on Facebook, which is never crawled.",
     "verdict": "robots.txt: no rules. No events page; the RSS feed is blog posts without event dates. Not crawled.",
     "default_city": "Brașov", "default_category": "concert", "venue_name": "O'Peter's Irish Pub",
     "venue_address": None, "crawl_interval_hours": 24},
    {"name": "Tipografia", "kind": "restaurant", "homepage": "https://tipo-grafia.ro/",
     "events_url": None, "method": "rss", "adapter": None, "enabled": False, "robots_allowed": True,
     "terms_note": "Needs permission or a feed.",
     "verdict": "robots.txt: only /wp-admin/ disallowed. No events page; the RSS feed is posts without event dates.",
     "default_city": "Brașov", "default_category": "concert", "venue_name": "Tipografia",
     "venue_address": "Str. Postăvarului 1, Brașov", "crawl_interval_hours": 24},
    {"name": "Kruhnen Musik Halle", "kind": "venue", "homepage": "https://kruhnenmusikhalle.ro/",
     "events_url": "https://kruhnenmusikhalle.ro/events/", "method": "adapter", "adapter": "kmhe",
     "enabled": True, "robots_allowed": True, "terms_note": TERMS_UNREVIEWED,
     "verdict": "robots.txt: only WordPress internals disallowed. No structured data, ?ical=1 returns HTML. "
                "Plain-HTML events list: adapter 'kmhe'.",
     "default_city": "Brașov", "default_category": "petrecere", "venue_name": "Kruhnen Musik Halle",
     "venue_address": "Str. Nicolae Titulescu 2P, Brașov", "crawl_interval_hours": 12},
    {"name": "Rockstadt", "kind": "venue", "homepage": "https://rockstadt.ro/",
     "events_url": "https://rockstadt.ro/", "method": "adapter", "adapter": "kmhe",
     "enabled": True, "robots_allowed": True, "terms_note": TERMS_UNREVIEWED,
     "verdict": "robots.txt: only WordPress internals disallowed. JSON-LD is page metadata, not Event. The home page "
                "carries the same plain-HTML events list as Kruhnen: adapter 'kmhe'.",
     "default_city": "Brașov", "default_category": "concert", "venue_name": "Rockstadt",
     "venue_address": "Str. Nicolae Titulescu 2P, Brașov", "crawl_interval_hours": 12},
    {"name": "Zile și Nopți (zilesinopti.ro)", "kind": "aggregator", "homepage": "https://zilesinopti.ro/",
     "events_url": None, "method": "rss", "adapter": None, "enabled": False, "robots_allowed": True,
     "terms_note": ("NO AGREEMENT. The terms (City Guide Media SRL) forbid reproducing, copying, retransmitting, "
                    "publishing or commercially using any part of the site without authorisation. Needs a written "
                    "agreement or an official feed; robots.txt allowing /feed/ is not permission."),
     "verdict": "robots.txt: only /wp-admin/ disallowed. Publishes a WordPress RSS feed (/feed/) of articles without "
                "event dates. Not scraped, not copied.",
     "default_city": None, "default_category": None, "venue_name": None, "venue_address": None,
     "crawl_interval_hours": 24},
]
