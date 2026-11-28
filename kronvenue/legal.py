"""Legal texts and the company details every page must show.

The texts live in kronvenue/legal_texts/<slug>.<lang>.md (plain Markdown with a small header), so a lawyer-approved version
is a file change, not a code change:

    ---
    title: Termeni și condiții
    version: 1.0
    status: approved            draft = the page shows a "draft, awaiting legal approval" banner
    updated: 2026-12-15
    ---
    ## Art. 1. ...

`{{company.name}}`, `{{company.cui}}`, `{{company.regcom}}`, `{{company.address}}`, `{{company.email}}`,
`{{company.phone}}` and `{{site}}` are filled from the server settings (KRONVENUE_COMPANY_NAME, _CUI, _REGCOM, _ADDRESS,
_EMAIL, _PHONE, and the host of KRONVENUE_BASE_URL); a missing value shows as a bracketed placeholder. An English file
that does not exist yet falls back to the Romanian one, with a note. The Markdown subset is small on purpose: headings
(##, ###), paragraphs, **bold**, links to https:// or to a path on this site, and lists (-, 1.) one level deep.
Everything else is escaped.
"""
from __future__ import annotations

import html
import os
import re
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from .i18n import register, tr

DIR = Path(__file__).resolve().parent / "legal_texts"
DOCS = ("termeni", "confidentialitate", "contract-local")   # the slugs, also the page paths
ANPC_SAL_URL = "https://anpc.ro/ce-este-sal/"

COMPANY_KEYS = {"name": "KRONVENUE_COMPANY_NAME", "cui": "KRONVENUE_COMPANY_CUI", "regcom": "KRONVENUE_COMPANY_REGCOM",
                "address": "KRONVENUE_COMPANY_ADDRESS", "email": "KRONVENUE_COMPANY_EMAIL",
                "phone": "KRONVENUE_COMPANY_PHONE"}
PLACEHOLDERS = {"name": "[Denumire firmă]", "cui": "[CUI]", "regcom": "[Nr. Reg. Com.]", "address": "[Adresa sediului]",
                "email": "[E-mail de contact]", "phone": "[Telefon]"}


RO = {
    "legal.version": "Versiunea {v}, actualizată la {d}",
    "legal.draft": "Ciornă în curs de aprobare juridică: textul se poate schimba înainte de lansare.",
    "legal.ro_only": "Versiunea în limba engleză este în pregătire; se aplică textul în limba română de mai jos.",
    "legal.footer_terms": "Termeni", "legal.footer_privacy": "Confidențialitate",
    "legal.footer_contract": "Contract pentru localuri", "legal.footer_anpc": "ANPC – SAL",
    "legal.footer_cui": "CUI {v}", "legal.footer_regcom": "Reg. Com. {v}",
    "legal.checkout": "Prin plată accepți {terms} și {privacy}.",
    "legal.checkout_terms": "Termenii", "legal.checkout_privacy": "Politica de confidențialitate",
    "legal.wiz_ack": "Accept {contract} și acordul de prelucrare a datelor din anexa lui (versiunea {v}).",
    "legal.wiz_contract": "contractul KronVenue pentru localuri",
    "legal.wiz_need": "Ca să continui, bifează acceptarea contractului.",
    "legal.e_document": "Documentul nu poate fi acceptat.",
    "legal.e_version": "Versiunea s-a schimbat: reîncarcă pagina și citește versiunea curentă.",
    "legal.e_contract": "Contractul KronVenue pentru localuri are o versiune nouă ({v}). Acceptă-o în Panou ca să publici "
                        "evenimente noi; cele deja publicate se vând în continuare.",
    "legal.dash_h": "Contractul pentru localuri s-a actualizat",
    "legal.dash_p": "Ai acceptat versiunea {old}. Versiunea curentă este {v}. Ca să publici evenimente noi, citește "
                    "contractul și acceptă noua versiune. Evenimentele deja publicate se vând în continuare.",
    "legal.dash_read": "Citește contractul (versiunea {v})",
    "legal.dash_ack": "Am citit și accept versiunea {v} a contractului, cu acordul de prelucrare a datelor din anexa lui.",
    "legal.dash_btn": "Accept versiunea {v}",
    "legal.dash_need": "Bifează mai întâi că ai citit și accepți noua versiune.",
    "legal.dash_done": "Ai acceptat versiunea {v} a contractului.",
}
EN = {
    "legal.version": "Version {v}, updated on {d}",
    "legal.draft": "Draft awaiting legal approval: the text may change before launch.",
    "legal.ro_only": "The English version is being prepared; the Romanian text below applies.",
    "legal.footer_terms": "Terms", "legal.footer_privacy": "Privacy",
    "legal.footer_contract": "Contract for venues", "legal.footer_anpc": "ANPC – ADR",
    "legal.footer_cui": "Tax ID {v}", "legal.footer_regcom": "Trade Reg. {v}",
    "legal.checkout": "By paying you accept the {terms} and the {privacy}.",
    "legal.checkout_terms": "Terms", "legal.checkout_privacy": "Privacy policy",
    "legal.wiz_ack": "I accept {contract} and the data processing agreement in its annex (version {v}).",
    "legal.wiz_contract": "the KronVenue contract for venues",
    "legal.wiz_need": "To continue, tick the acceptance of the contract.",
    "legal.e_document": "This document cannot be accepted.",
    "legal.e_version": "The version has changed: reload the page and read the current one.",
    "legal.e_contract": "The KronVenue contract for venues has a new version ({v}). Accept it in the Dashboard to publish "
                        "new events; events already published keep selling.",
    "legal.dash_h": "The contract for venues has been updated",
    "legal.dash_p": "You accepted version {old}. The current version is {v}. To publish new events, read the contract "
                    "and accept the new version. Events already published keep selling.",
    "legal.dash_read": "Read the contract (version {v})",
    "legal.dash_ack": "I have read and accept version {v} of the contract, with the data processing agreement in its annex.",
    "legal.dash_btn": "Accept version {v}",
    "legal.dash_need": "First tick that you have read and accept the new version.",
    "legal.dash_done": "You accepted version {v} of the contract.",
}
register("legal.", RO, EN)


def esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _linked(lang: str, key: str, links: dict) -> str:
    """An escaped sentence whose {placeholders} become the given links (label key, href)."""
    marks = {name: f"\x00{i}\x00" for i, name in enumerate(links)}
    text = esc(tr(lang, key, **marks))
    for name, (label_key, href) in links.items():
        text = text.replace(marks[name], f'<a href="{esc(href)}">{esc(tr(lang, label_key))}</a>')
    return text


def checkout_notice(lang: str) -> str:
    """The line next to the pay button: the terms and the privacy policy, as links."""
    return _linked(lang, "legal.checkout", {"terms": ("legal.checkout_terms", "/termeni"),
                                            "privacy": ("legal.checkout_privacy", "/confidentialitate")})


def wizard_ack(lang: str) -> str:
    """The label of the venue's contract tick in the wizard, with a link to the contract (escaped)."""
    marks = {"contract": "\x00C\x00"}
    text = esc(tr(lang, "legal.wiz_ack", v=version("contract-local"), **marks))
    link = f'<a href="/contract-local" target="_blank" rel="noopener">{esc(tr(lang, "legal.wiz_contract"))}</a>'
    return text.replace(marks["contract"], link)


def footer_html(lang: str, env=None) -> str:
    """The operator's details and the legal links, on every page (white-label venue sites included)."""
    c = company(env)
    who = [esc(c["name"])] if c["name"] else []
    if c["cui"]:
        who.append(esc(tr(lang, "legal.footer_cui", v=c["cui"])))
    if c["regcom"]:
        who.append(esc(tr(lang, "legal.footer_regcom", v=c["regcom"])))
    who += [esc(c[k]) for k in ("address", "email", "phone") if c[k]]
    links = [f'<a href="/termeni">{esc(tr(lang, "legal.footer_terms"))}</a>',
             f'<a href="/confidentialitate">{esc(tr(lang, "legal.footer_privacy"))}</a>',
             f'<a href="/contract-local">{esc(tr(lang, "legal.footer_contract"))}</a>',
             f'<a href="{ANPC_SAL_URL}" rel="nofollow noopener">{esc(tr(lang, "legal.footer_anpc"))}</a>']
    company_line = f'<p class="legal-co">{" · ".join(who)}</p>' if who else ""
    return f'<div class="legal-foot">{company_line}<p class="legal-links">{" · ".join(links)}</p></div>'


def company(env=None) -> dict:
    """The operator's details from the environment; empty strings for what is not set."""
    env = os.environ if env is None else env
    return {k: (env.get(var) or "").strip() for k, var in COMPANY_KEYS.items()}


def site_host(env=None) -> str:
    env = os.environ if env is None else env
    return urlsplit(env.get("KRONVENUE_BASE_URL") or "").hostname or "kronvenue.ro"


# --------------------------------------------------------------------------- documents

@lru_cache(maxsize=32)
def _read(path: str, mtime: float) -> tuple[dict, str]:
    text = Path(path).read_text(encoding="utf-8")
    meta: dict = {}
    if text.startswith("---\n"):
        head, _, text = text[4:].partition("\n---\n")
        for line in head.splitlines():
            k, sep, v = line.partition(":")
            if sep:
                meta[k.strip()] = v.strip()
    return meta, text


def load(slug: str, lang: str) -> tuple[dict, str, bool] | None:
    """(header, Markdown body, is_fallback) of a document, or None if the slug is unknown or has no file at all."""
    if slug not in DOCS:
        return None
    for code, fallback in ((lang, False), ("ro", lang != "ro")):
        p = DIR / f"{slug}.{code}.md"
        if p.is_file():
            meta, body = _read(str(p), p.stat().st_mtime)
            return dict(meta), body, fallback
    return None


def version(slug: str) -> str:
    """The current version of the Romanian text (the one that binds)."""
    doc = load(slug, "ro")
    return doc[0].get("version", "0") if doc else "0"


def fill(text: str, env=None) -> str:
    c = company(env)

    def one(m):
        key = m.group(1)
        if key == "site":
            return site_host(env)
        name = key.split(".", 1)[1] if key.startswith("company.") else ""
        if name in c:
            return c[name] or PLACEHOLDERS[name]
        return m.group(0)
    return re.sub(r"\{\{\s*([a-z.]+)\s*\}\}", one, text)


# --------------------------------------------------------------------------- the Markdown subset

_LINK = re.compile(r"\[([^\]\n]+)\]\(((?:https://|/(?!/))[^)\s\"'<>]*)\)")
_BOLD = re.compile(r"\*\*(.+?)\*\*")


def inline(text: str) -> str:
    out, pos = [], 0
    for m in _LINK.finditer(text):
        out.append(_BOLD.sub(r"<strong>\1</strong>", esc(text[pos:m.start()])))
        ext = ' rel="noopener"' if m.group(2).startswith("https://") else ""
        out.append(f'<a href="{esc(m.group(2))}"{ext}>{_BOLD.sub(r"<strong>\1</strong>", esc(m.group(1)))}</a>')
        pos = m.end()
    out.append(_BOLD.sub(r"<strong>\1</strong>", esc(text[pos:])))
    return "".join(out)


def render(md: str) -> str:
    out: list[str] = []
    para: list[str] = []
    stack: list[str] = []

    def flush_para():
        if para:
            out.append(f"<p>{inline(' '.join(para))}</p>")
            para.clear()

    def close_lists(depth: int = 0):
        while len(stack) > depth:
            out.append(f"</li></{stack.pop()}>")

    for raw in md.splitlines():
        line = raw.rstrip()
        item = re.match(r"^( *)(-|\d+\.) (.+)$", line)
        if item:
            flush_para()
            depth = min(len(item.group(1)) // 4, 1)
            kind = "ul" if item.group(2) == "-" else "ol"
            close_lists(depth + 1)
            if len(stack) == depth + 1 and stack[-1] != kind:
                close_lists(depth)
            if len(stack) < depth + 1:
                out.append(f"<{kind}>")
                stack.append(kind)
            else:
                out.append("</li>")
            out.append(f"<li>{inline(item.group(3))}")
            continue
        if not line.strip():
            flush_para()
            close_lists()
            continue
        head = re.match(r"^(#{2,3}) (.+)$", line)
        if head:
            flush_para()
            close_lists()
            level = len(head.group(1))
            out.append(f"<h{level}>{inline(head.group(2))}</h{level}>")
            continue
        close_lists()
        para.append(line.strip())
    flush_para()
    close_lists()
    return "\n".join(out)
