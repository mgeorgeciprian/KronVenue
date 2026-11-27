"""Travel partners (affiliate): tours, day trips, museum and attraction tickets, events. Standard library only.

Modules
  http.py       the HTTP client every adapter uses: https only, timeouts, retries with backoff on 429 / 5xx that
                honour Retry-After, a per-provider request rate, a response size cap, JSON checks, no key in any log
  base.py       the Provider interface, the normalised Product, category and money helpers
  viator.py     Viator Partner API v2 (Basic Access)
  tiqets.py     Tiqets Distributor API (Essential access for affiliates)
  ticketmaster.py  Ticketmaster Discovery API v2
  links.py      link-only builders for GetYourGuide (partner_id) and Civitatis (aid): no API, a curated list
  registry.py   builds the providers from the environment (each one off while its key or id is missing)
  store.py      tables partner_products (the cache, facts only) and partner_clicks (per product and day)
  sync.py       one sync run (scripts/partners_sync.py, cron)
  web.py        /brasov/experiente, /go/<id>, the block on /brasov/evenimente, /admin/partners
  text.py       the RO / EN texts (prefix `partner.`)

docs/PARTNERS.md has the research (documentation links, rules, what the owner must do to switch each one on).
The routes are registered by kronvenue/ext_directory.py.
"""
