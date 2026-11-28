# Brașov events directory, crawler and guide articles

An events directory for Brașov (`/brasov/evenimente`), venue pages (`/brasov/locatii/<slug>`) and editor-approved
guide articles (`/brasov/ghid/<slug>`). KronVenue's own events are listed first and sold here; every other event is
facts plus a link to the organiser, filled by a polite crawler that runs from cron. Code: `kronvenue/directory/`
(entry point `kronvenue/ext_directory.py`), scripts in `scripts/`, tests in `tests/test_directory.py` (offline).

## How it fits together

| Part | File | What it does |
|---|---|---|
| Registry | `directory/seeds.py`, table `directory_sources` | Who we read, how (`jsonld`, `microdata`, `ical`, `rss`, `adapter`), how often, the survey verdict, the last run |
| Fetcher | `directory/fetcher.py` | `KronVenueBot/1.0 (+<base_url>/bot)`; robots.txt before every request; 1 request / 10 s / host; page budget; 15 s timeouts, 40 s deadline, 2 MiB cap (also after gzip); ETag / If-Modified-Since; no JavaScript, no cookies, no login; refuses private addresses |
| Parsers | `directory/parsers.py` | schema.org Event in JSON-LD and microdata, iCalendar, RSS / Atom with event dates, and adapters for plain-HTML events pages (`opera`, `sica`, `reduta`, `kmhe`) |
| Normalising | `directory/normalize.py` | Title, start / end (Europe/Bucharest), venue, address, city (Brașov area only), category, price text, original URL. Text cleaned (tags, control and bidi characters) and capped |
| Storage | `directory/store.py` | `directory_events` (deduplicated: same Bucharest day, start within 3 h, similar title and venue), `directory_event_links` (attribution per source, `gone_at`), `directory_venues`, `directory_http_cache`, `directory_articles` |
| Crawler | `directory/crawler.py`, `scripts/crawl.py` | Runs due sources once, a lock file so runs never overlap, removal of vanished events |
| Pages | `directory/web.py`, `web/static/directory.css` | Directory with filters, venue pages, guide, sitemap, `/bot`, the editor page `/admin/articles` |
| Articles | `directory/articles.py`, `scripts/articles.py` | Drafts from four templates; optional AI intro (`directory/claude.py`) |

An event disappears from the directory when every source that listed it stops listing it (after a complete run of
that source). A page that suddenly parses to nothing removes nothing (`empty_parse`: the layout probably changed, a
person must look at the adapter). Past events are history, not removals.

## Legal and safety rules (keep them)

1. **robots.txt is law for the bot.** Checked before every request, redirects included; `Crawl-delay` honoured;
   401 / 403 / 5xx or unreachable robots.txt = do not crawl. A refusal clears `robots_allowed` and disables the source.
2. **Terms of use.** robots.txt allowing a path is not permission to republish. A site whose terms forbid reuse is not
   crawled. Aggregators (sites that collect other people's events) are never crawled without a written agreement:
   the table refuses `enabled = 1` for `kind = 'aggregator'` unless `terms_note` starts with `AGREEMENT:`.
3. **Copyright and the EU database right** (Directive 96/9/EC, Law 8/1996 in Romania). We store only facts (title,
   date, time, venue, address, price text) and the original link. Never descriptions, images, posters, reviews,
   performer biographies, or a substantial part of anyone's listing. Images on our pages come only from KronVenue's
   own events. External events get no Event JSON-LD (we do not claim them) and their links carry
   `rel="nofollow noopener"`.
4. **Attribution.** Every external event shows `Sursa: <source>` with a link, and the ticket button says
   "Bilete pe site-ul organizatorului".
5. **Takedown on request.** `python scripts/directory_admin.py takedown "<name>" --yes` disables the source and deletes
   the events only it reported. Promise on `/bot`: within two working days. Set `KRONVENUE_BOT_CONTACT` to a real
   address before going live (the page shows a placeholder until then).
6. **No personal data.** Organiser e-mails, phones and people's details in the sources are never read into the
   database. Performer names that are part of an event title are public facts of the event.
7. **Never work around a protection.** No JavaScript execution, no login, no cookies, no captcha solving, no paywall,
   no changing the User-Agent, no proxies. 401 / 402 / 403 / 429 / 503 or a challenge page stops and disables the source.
8. **Facebook and Instagram events are not crawled.** Meta's terms forbid automated collection without written
   permission; venues that publish only there (Kronstadt Comedy Club, Aftăr, Deane's) need to send us their events or
   sell through KronVenue.
9. **Articles are never published automatically.** Google's spam policies treat pages generated in bulk to rank as
   "scaled content abuse". Four templates, at most one article per template and period, none with fewer than three
   events, and every one is a draft until an editor reads, checks and approves it (`/admin/articles` or
   `scripts/directory_admin.py approve ID --editor NAME`).

## Source survey (2026-11-25)

KronVenueBot made at most five requests per site (robots.txt, home page, one events page, and the site's own feed
where it advertises one). Trimmed fixtures from the survey are in `tests/fixtures/directory/`.

| Source | Kind | robots.txt | Structured data / feed | Method | State |
|---|---|---|---|---|---|
| Opera Brașov (opera-brasov.ro) | institution | Allow / | none | adapter `opera` (calendar page) | enabled |
| Teatrul Sică Alexandrescu | institution | only /wp-admin/ | none | adapter `sica` (/program/) | enabled |
| Filarmonica Brașov | institution | no rules | none; Next.js, dates not in the HTML | - | **needs permission or a feed** |
| Teatrul pentru Copii Arlechino | institution | only /wp-admin/ | iCal feed (`/events/?ical=1`) | ical | enabled |
| Centrul Cultural Reduta | institution | no rules | none (RSS = posts) | adapter `reduta` | enabled |
| Muzeul de Artă Brașov | institution | no rules | none | - | **needs adapter** (exhibitions) |
| Muzeul Județean de Istorie | institution | only /wp-admin/ | none (RSS = posts) | - | **needs adapter** |
| Muzeul de Etnografie | institution | only /imunify-bot-check | none, no dated list found | - | **needs adapter or a feed** |
| Muzeul Casa Mureșenilor | institution | only /wp-admin/ | iCal feed advertised, empty on the survey day | ical | enabled |
| Cinema City AFI Brașov | venue | disallows /booking | none; programme loaded by JavaScript | - | **needs permission** |
| Cinema One Brașov | venue | no rules | none; JavaScript-only app | - | **needs permission or a feed** |
| Deane's Irish Pub | restaurant | - | listed site answers 404 | - | Facebook only, not crawled |
| O'Peter's Irish Pub | restaurant | no rules | none, no events page (RSS = posts) | - | not crawled |
| Tipografia | restaurant | only /wp-admin/ | none, no events page | - | not crawled |
| Kruhnen Musik Halle | venue | WordPress internals only | none (`?ical=1` returns HTML) | adapter `kmhe` | enabled |
| Rockstadt | venue | WordPress internals only | JSON-LD is page metadata, not Event | adapter `kmhe` (home page list) | enabled |
| Kronstadt Comedy Club | venue | - | Facebook only | - | not crawled |
| Aftăr (Hours / Stube) | venue | - | no website found, Facebook and listings only | - | not crawled |
| Club 99 | venue | - | in Bucharest, not Brașov | - | out of area |
| zilesinopti.ro | aggregator | only /wp-admin/ | WordPress RSS `/feed/` (articles, no event dates) | - | **disabled: needs a written agreement** |

**zilesinopti.ro.** Only robots.txt and the existence of `/feed/` were checked; nothing from the site was stored. Its
terms (operator City Guide Media SRL) forbid unauthorised reproduction, copying, retransmission, publication or
commercial use of any part of the site and name no licence route. robots.txt allowing `/feed/` is not permission.
The feed carries articles, not structured events. To use it: a written agreement or an official event feed,
recorded with `scripts/directory_admin.py set-terms "Zile și Nopți (zilesinopti.ro)" "AGREEMENT: ..."`.

None of the enabled institutions has a reviewed terms-of-use page; facts plus a link are low-risk, but ask each one
for a written OK (or, better, a feed) and stop at once if one objects.

## Running it

Environment (the same as the web app plus):

| Variable | Use |
|---|---|
| `KRONVENUE_DB` | SQLite file (the app's) |
| `KRONVENUE_BASE_URL` | The public site, e.g. `https://bilete.example.ro`. The User-Agent links to `<base>/bot`, so set it before the first crawl |
| `KRONVENUE_BOT_CONTACT` | The opt-out / takedown e-mail shown on `/bot` |
| `KRONVENUE_ADMIN_TOKEN` | Legacy only. `/admin/articles` signs in with a `kva_` admin token with the scope `content:write` (`docs/ADMIN-API.md` section 6); this variable (20+ characters) is still accepted until you remove it. Failed tokens: 5 per 15 min per IP on the form, plus the admin API's limits |
| `KRONVENUE_CRAWL_LOCK` | Lock file (default `kronvenue-crawl.lock` next to the database) |
| `ANTHROPIC_API_KEY` | Optional; only `scripts/articles.py --ai` uses it (model `claude-opus-5-5`) |

`scripts/crawl.py` exit codes: 0 ok, 1 a source failed or refused, 2 bad arguments, 3 another run holds the lock.
Try a source without writing anything: `python scripts/crawl.py --source "Rockstadt" --dry-run`.

### Linux VPS (cron)

On a server installed with the kit (`docs/DEPLOY.md`, step 12) these jobs are systemd timers you switch on:
`systemctl enable --now kronvenue-crawl.timer kronvenue-articles-weekend.timer kronvenue-articles-month.timer`.
Without the kit: keep the variables in a root-readable file, e.g. `/etc/kronvenue/env` (`KRONVENUE_DB=...` lines, `chmod 600`), and use
the user that runs the app:

```cron
# crawler: every hour at :17; each source is fetched only when its own interval (12-72 h) has passed
17 * * * *  cd /srv/kronvenue && set -a && . /etc/kronvenue/env && set +a && /usr/bin/python3 scripts/crawl.py >> /var/log/kronvenue/crawl.log 2>&1
# weekend drafts on Wednesday and Thursday mornings, monthly drafts from the 20th (the generator only refreshes drafts)
40 6 * * 3,4  cd /srv/kronvenue && set -a && . /etc/kronvenue/env && set +a && /usr/bin/python3 scripts/articles.py --template weekend >> /var/log/kronvenue/articles.log 2>&1
50 6 20,25 * * cd /srv/kronvenue && set -a && . /etc/kronvenue/env && set +a && /usr/bin/python3 scripts/articles.py --template concerts --template standup --template free >> /var/log/kronvenue/articles.log 2>&1
```

Add `--ai` to the articles lines only if you want AI intros (they still need approval). Rotate the logs with logrotate.

### Windows (Task Scheduler)

Nothing is scheduled on this development machine. On a Windows server, put the variables in a small wrapper, e.g.
`C:\kronvenue\crawl.cmd`:

```bat
@echo off
set KRONVENUE_DB=C:\kronvenue\data\kronvenue.sqlite
set KRONVENUE_BASE_URL=https://bilete.example.ro
cd /d C:\kronvenue\app
"C:\Program Files\Python312\python.exe" scripts\crawl.py >> C:\kronvenue\logs\crawl.log 2>&1
```

and register it (an elevated prompt; `articles.cmd` the same way with `scripts\articles.py`):

```bat
schtasks /Create /TN "KronVenue\Crawl" /TR "C:\kronvenue\crawl.cmd" /SC HOURLY /ST 00:17 /RU "KRONVENUE\svc-kronvenue"
schtasks /Create /TN "KronVenue\Articles weekend" /TR "C:\kronvenue\articles.cmd" /SC WEEKLY /D WED,THU /ST 06:40 /RU "KRONVENUE\svc-kronvenue"
```

## Editor workflow

1. `scripts/articles.py` (cron) creates or refreshes drafts.
2. Sign in at `/admin/articles` with a `kva_` token that has `content:write` (cookie session: 8 hours, HttpOnly,
   SameSite=Strict, the token's id and an HMAC, never the token itself, checked again on every request; every action
   has a CSRF value and is audited). Scripts may send `Authorization: Bearer <token>`. The weekend draft may also list
   up to 4 partner products as facts (`docs/PARTNERS.md`); they too wait for the editor's approval.
3. Open the preview, read every line, check dates and links on the organisers' pages, improve the text where you know
   more, then approve with your name. Reject thin or repetitive drafts.
4. A published article shows its date, sources and links, a canonical URL, Open Graph tags and Article JSON-LD, and
   appears in `/brasov/sitemap.xml`. Unpublishing takes it off at once. The generator never touches a published or
   rejected article.

Command line (on the server): `python scripts/directory_admin.py list | show ID | approve ID --editor NAME |
unpublish ID | reject ID | sources | enable NAME | disable NAME | set-terms NAME TEXT | takedown NAME --yes`.

## Adding a source

1. Find the official site with a normal search. Read robots.txt and the terms of use. Aggregators: written agreement
   first.
2. Prefer structured data or a feed (JSON-LD, microdata, iCal, RSS with event dates). If the events page is plain HTML
   and robots.txt allows it, write an adapter in `parsers.py` (`ADAPTERS`), save a trimmed fixture (facts only: no
   descriptions, no images) and add a test.
3. Add the source to `seeds.py` with its verdict; it is inserted on the next run (existing rows are never overwritten,
   so an editor's disable survives deploys).

## Known gaps

- No header link to the directory yet: at 320px the header's link row is full (four links and the theme button) and
  does not wrap, so a fifth link would scroll sideways. Needs a design decision (wrap the row, or a menu).
- `/brasov/sitemap.xml` is not announced in robots.txt (the main robots.txt is shared with ext_sites); submit it in
  Google Search Console.
- No PostgreSQL migration for the `directory_*` tables yet.
- The editor rate limit is in memory per process.
- Venue pages for KronVenue venues use a slug from the venue name; two venues with the same name would share a page.
