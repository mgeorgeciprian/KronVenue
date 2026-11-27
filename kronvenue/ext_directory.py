"""Extension entry point for the Brașov events directory (see kronvenue/directory/ and docs/DIRECTORY.md) and the
travel partners (kronvenue/partners/, docs/PARTNERS.md).

Pages: /brasov/evenimente, /brasov/locatii/<slug>, /brasov/ghid[/<slug>], /brasov/sitemap.xml, /bot, /admin/articles,
/brasov/experiente, /go/<id>, /admin/partners.
The crawler, the article drafts and the partner sync run from cron (scripts/crawl.py, scripts/articles.py,
scripts/partners_sync.py), never inside a request.
"""
from __future__ import annotations

from .directory import web as _directory_web
from .partners import web as _partners_web


def routes(app):
    """App._load_extensions calls this: the directory's routes, then the partners' (which share its sign-in)."""
    out = _directory_web.routes(app)
    return out + _partners_web.routes(app, app.ext_directory)
