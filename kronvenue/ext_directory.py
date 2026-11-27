"""Extension entry point for the Brașov events directory (see kronvenue/directory/ and docs/DIRECTORY.md).

Pages: /brasov/evenimente, /brasov/locatii/<slug>, /brasov/ghid[/<slug>], /brasov/sitemap.xml, /bot, /admin/articles.
The crawler and the article drafts run from cron (scripts/crawl.py, scripts/articles.py), never inside a request.
"""
from __future__ import annotations

from .directory.web import routes  # noqa: F401  (App._load_extensions calls kronvenue.ext_directory.routes(app))
