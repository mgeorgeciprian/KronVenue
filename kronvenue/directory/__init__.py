"""Brașov events directory: a lawful, polite crawler of venue and institution sites, the public directory pages,
and editor-approved guide articles. Standard library only.

Modules
  tz.py        Europe/Bucharest wall time without tzdata (the EU summer-time rule)
  normalize.py cleaning of scraped text (control characters, tags, length caps), URLs, dates, the Brașov-area
               filter, categories, prices; turns a parser record into the stored shape (facts + link, never a
               description or an image)
  fetcher.py   KronVenueBot: robots.txt before every request, 1 request per 10 s per host, a page budget,
               timeouts, a body cap, gzip, ETag / If-Modified-Since; no JavaScript, no cookies, no login
  parsers.py   schema.org Event in JSON-LD and microdata, iCalendar, RSS / Atom (event module), site adapters
  store.py     tables directory_sources, directory_events (+ links per source), the HTTP cache, articles;
               dedupe across sources and removal of vanished events
  seeds.py     the source registry with the verdicts of the seeding survey (see docs/DIRECTORY.md)
  crawler.py   runs the due sources once (used by scripts/crawl.py); a lock file so runs never overlap
  articles.py  draft guide articles from templates (facts from the directory only); optional AI intro
  claude.py    a tiny Claude Messages API client (urllib), off without ANTHROPIC_API_KEY
  web.py       the pages: /brasov/evenimente, /brasov/locatii/<slug>, /brasov/ghid/<slug>, /brasov/sitemap.xml,
               /bot, and the editor's /admin/articles
  text.py      the RO / EN texts (prefix `dir.`)

The extension entry point is kronvenue/ext_directory.py (listed in App.EXTENSIONS).
"""
