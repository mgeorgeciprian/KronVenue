"""Event posters and photo galleries: a KronVenue extension module.

Each event can have up to MAX_IMAGES (6) images; the one with the lowest position is the poster. Extension module (see
`App.EXTENSIONS` in api.py): `routes(app)` returns the routes, the module calls only documented Engine methods
(through `App.owned_event` and `App._public_event`) and owns one table, `event_images`, created lazily by
`ensure_schema` (SQLite here, portable SQL). The image BYTES live on disk, never in the database.

Venue API (X-Venue-Key; the event must belong to the venue; draft and published events):
  POST   /api/events/{id}/images              RAW body (Content-Type image/jpeg, image/png or image/webp, at most
                                              2 MiB), optional headers X-Alt-Ro / X-Alt-En (URL-encoded)
  PUT    /api/events/{id}/images/order        {"order": [image ids]}  (a JSON list is accepted too): new order
  PUT    /api/events/{id}/images/{image_id}   {"alt_ro": ..., "alt_en": ...}  (null or "" clears a text)
  DELETE /api/events/{id}/images/{image_id}   removes the row and the file; the others move up
Public:
  GET    /api/public/events/{id}/images       images of a published public event; private and draft events only for
                                              the owner venue (X-Venue-Key), everybody else gets the usual 404
  GET    /media/e/{event_id}/{image_id}       the image itself (no file extension in the URL)

Files: <KRONVENUE_MEDIA_DIR, default ./kronvenue-media>/<first 2 hex of the id>/<id>.<jpg|png|webp>. The name is the
random 128-bit image id; the client's file name is never read, stored or used. The directory is created on first upload.

What is checked (all from the bytes, the Content-Type header only has to agree): the magic bytes, then a full parse of
the container: PNG chunks with their CRCs and the zlib stream, JPEG segments up to the end-of-image marker, WebP
RIFF chunks. Real width and height must be 400 to 4000 px. Refused: SVG, GIF, animated PNG (acTL) and WebP, truncated or
corrupt files, unsupported variants. Data after the end of the image is cut off. What is rewritten while parsing:
  JPEG  APPn and comment segments are dropped (EXIF with GPS, XMP, Photoshop, maker notes) except the JFIF header, the
        ICC colour profile and Adobe's colour flag. The EXIF orientation is kept as a minimal EXIF segment that holds
        only the orientation, so phone photos still stand upright, and the stored width and height are the displayed ones.
  PNG   only the whitelisted chunks stay (headers, palette, data, transparency, colour space, ICC); text, EXIF, time
        and every unknown ancillary chunk are dropped.
  WebP  EXIF and XMP chunks, unknown chunks and animation are dropped; ICC and alpha stay. (WebP orientation is ignored.)

Serving rules (`/media/...`): the image is delivered only when the visitor could see its event. A public published
event: everybody. A private event: the request must carry the invite token as `?t=` (checked through the engine) or
the owner's X-Venue-Key. A draft event: the owner only. Everything else, including an unknown id, is the same 404.
Responses carry `X-Content-Type-Options: nosniff` and `Content-Security-Policy: default-src 'none'; sandbox`, an ETag
and a one-year immutable cache (image ids are random and never reused; `private` unless the event is public).

Page integration: the extension adds itself to `App.event_media_hooks` (poster, thumbnails and Open Graph tags on the
event page; pages.event_page takes them as `media`) and `App.card_hooks` (the banner on home-page cards). Open Graph tags
(og:title, og:image with an absolute URL from the base URL, ...) are written only for public published events. The
page of a PRIVATE event prints the poster URLs with the visitor's own `?invite=` token as `?t=`: the page itself has
already checked that token, the response is `no-store`, and no Open Graph tags are written. The gallery script
(`gallery.js`) is added to a page only when the event has images, so other event pages keep their script list.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import secrets
import sqlite3
import struct
import threading
import unicodedata
import zlib
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote, unquote

from . import db, i18n, pages
from .api import ApiError, RateLimiter, Response, json_response

log = logging.getLogger("kronvenue.posters")

# --------------------------------------------------------------------------- limits

MAX_IMAGES = 6
MAX_BYTES = 2 * 1024 * 1024
MIN_SIDE, MAX_SIDE = 400, 4000
ALT_MAX = 200
ALLOWED_TYPES = ("image/jpeg", "image/png", "image/webp")
EXT = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
DEFAULT_MEDIA_DIR = "kronvenue-media"
MEDIA_CSP = "default-src 'none'; sandbox"
IMMUTABLE = "max-age=31536000, immutable"

IMAGE_ID_RE = re.compile(r"[0-9a-f]{32}")
# control characters, bidi marks and overrides, zero-width characters, line and paragraph separators, byte-order mark
_BAD_RANGES = ((0x00, 0x08), (0x0B, 0x0C), (0x0E, 0x1F), (0x7F, 0x9F), (0x061C, 0x061C), (0x200B, 0x200F), (0x2028, 0x202E),
               (0x2060, 0x2060), (0x2066, 0x2069), (0xFEFF, 0xFEFF))
ALT_BAD = re.compile("[" + "".join("\\" + f"u{a:04x}-" + "\\" + f"u{b:04x}" for a, b in _BAD_RANGES) + "]")

# --------------------------------------------------------------------------- texts (Romanian and English)

RO = {
    # --- API errors
    "poster.nf_image": "Imaginea nu există.",
    "poster.e_status": "Imaginile se pot adăuga doar la evenimente în ciornă sau publicate.",
    "poster.e_limit": "Un eveniment poate avea cel mult {n} imagini. Șterge una înainte să adaugi alta.",
    "poster.v_ctype": "Trimite Content-Type: image/jpeg, image/png sau image/webp.",
    "poster.v_mismatch": "Conținutul fișierului nu corespunde cu Content-Type.",
    "poster.v_empty": "Cererea nu conține nicio imagine.",
    "poster.v_big": "Imaginea are peste {mb} MiB.",
    "poster.v_type": "Imaginea trebuie să fie JPEG, PNG sau WebP. SVG, GIF și alte formate nu sunt acceptate.",
    "poster.v_corrupt": "Fișierul este stricat sau incomplet.",
    "poster.v_animated": "Imaginile animate nu sunt acceptate.",
    "poster.v_unsupported": "Această variantă de fișier nu este acceptată (de exemplu JPEG cu codare aritmetică).",
    "poster.v_small": "Imaginea este prea mică ({w} × {h} px). Fiecare latură trebuie să aibă cel puțin {min} px.",
    "poster.v_large": "Imaginea este prea mare ({w} × {h} px). Fiecare latură trebuie să aibă cel mult {max} px.",
    "poster.v_alt": "Textul alternativ trebuie să aibă cel mult {n} de caractere, fără caractere de control.",
    "poster.v_order": "Lista trebuie să conțină exact imaginile evenimentului, fiecare o singură dată.",
    "poster.v_body": "Trimite un obiect JSON cu cheile alt_ro și alt_en.",
    "poster.v_unknown": "Câmp necunoscut: {name}.",
    # --- event page and cards
    "poster.alt_default": "Afișul evenimentului {title}",
    "poster.alt_n": "Imaginea {n} din {total}: {title}",
    "poster.gallery_label": "Galerie foto",
    # --- lightbox (browser)
    "poster.js_close": "Închide", "poster.js_prev": "Imaginea anterioară", "poster.js_next": "Imaginea următoare",
    "poster.js_counter": "{n} din {total}",
    # --- image manager in the venue dashboard (browser)
    "poster.js_manage": "Imagini",
    "poster.js_manage_n": "Imaginile evenimentului {title}",
    "poster.js_title": "Imagini ({n} din {max})",
    "poster.js_help": "Prima imagine este afișul evenimentului. Poți adăuga până la {max} imagini JPEG, PNG sau WebP, "
                      "de cel puțin {min} px pe fiecare latură. Le micșorăm singuri înainte de trimitere.",
    "poster.js_choose": "Alege imagini", "poster.js_loading": "Se încarcă imaginile...",
    "poster.js_empty": "Nu ai adăugat nicio imagine.", "poster.js_poster": "Afiș",
    "poster.js_up": "Mai sus", "poster.js_down": "Mai jos",
    "poster.js_up_n": "Mută imaginea {n} mai sus", "poster.js_down_n": "Mută imaginea {n} mai jos",
    "poster.js_del": "Șterge", "poster.js_del_n": "Șterge imaginea {n}",
    "poster.js_confirm_del": "Ștergi această imagine? Nu se mai poate recupera.",
    "poster.js_item": "Imaginea {n}", "poster.js_preview": "Previzualizare, imaginea {n}",
    "poster.js_alt_ro": "Text alternativ în română", "poster.js_alt_en": "Text alternativ în engleză",
    "poster.js_alt_hint": "Descrie imaginea pentru cine nu o vede. Dacă îl lași gol, folosim titlul evenimentului.",
    "poster.js_save": "Salvează textele", "poster.js_save_n": "Salvează textele imaginii {n}",
    "poster.js_saved": "Textele au fost salvate.", "poster.js_deleted": "Imaginea a fost ștearsă.",
    "poster.js_moved": "Imaginea a ajuns pe locul {n}.",
    "poster.js_preparing": "Se pregătește {name} ({i} din {total})...",
    "poster.js_sending": "Se trimite {name} ({i} din {total})...",
    "poster.js_progress": "Trimiterea imaginii {name}",
    "poster.js_done": "{n} imagini adăugate.", "poster.js_added": "Imaginea a fost adăugată.",
    "poster.js_err_read": "Nu am putut citi fișierul {name}.",
    "poster.js_err_small": "{name} este prea mică: fiecare latură trebuie să aibă cel puțin {min} px.",
    "poster.js_err_full": "Ai deja {max} imagini. Șterge una ca să adaugi altele.",
    "poster.js_skipped": "Doar {n} imagini încap (cel mult {max} per eveniment). Restul au fost lăsate deoparte.",
    "poster.js_err_upload": "{name}: {msg}",
}

EN = {
    "poster.nf_image": "That image does not exist.",
    "poster.e_status": "Images can only be added to draft or published events.",
    "poster.e_limit": "An event can have at most {n} images. Delete one before adding another.",
    "poster.v_ctype": "Send Content-Type: image/jpeg, image/png or image/webp.",
    "poster.v_mismatch": "The file content does not match the Content-Type.",
    "poster.v_empty": "The request contains no image.",
    "poster.v_big": "The image is larger than {mb} MiB.",
    "poster.v_type": "The image must be JPEG, PNG or WebP. SVG, GIF and other formats are not accepted.",
    "poster.v_corrupt": "The file is damaged or incomplete.",
    "poster.v_animated": "Animated images are not accepted.",
    "poster.v_unsupported": "This file variant is not supported (for example arithmetic-coded JPEG).",
    "poster.v_small": "The image is too small ({w} × {h} px). Each side must be at least {min} px.",
    "poster.v_large": "The image is too large ({w} × {h} px). Each side must be at most {max} px.",
    "poster.v_alt": "The alternative text must be at most {n} characters, with no control characters.",
    "poster.v_order": "The list must contain exactly the event's images, each one once.",
    "poster.v_body": "Send a JSON object with the keys alt_ro and alt_en.",
    "poster.v_unknown": "Unknown field: {name}.",
    "poster.alt_default": "Poster of {title}",
    "poster.alt_n": "Image {n} of {total}: {title}",
    "poster.gallery_label": "Photo gallery",
    "poster.js_close": "Close", "poster.js_prev": "Previous image", "poster.js_next": "Next image",
    "poster.js_counter": "{n} of {total}",
    "poster.js_manage": "Images",
    "poster.js_manage_n": "Images of {title}",
    "poster.js_title": "Images ({n} of {max})",
    "poster.js_help": "The first image is the event poster. You can add up to {max} JPEG, PNG or WebP images, "
                      "at least {min} px on each side. We shrink them for you before sending.",
    "poster.js_choose": "Choose images", "poster.js_loading": "Loading images...",
    "poster.js_empty": "You have not added any image yet.", "poster.js_poster": "Poster",
    "poster.js_up": "Up", "poster.js_down": "Down",
    "poster.js_up_n": "Move image {n} up", "poster.js_down_n": "Move image {n} down",
    "poster.js_del": "Delete", "poster.js_del_n": "Delete image {n}",
    "poster.js_confirm_del": "Delete this image? It cannot be recovered.",
    "poster.js_item": "Image {n}", "poster.js_preview": "Preview, image {n}",
    "poster.js_alt_ro": "Alternative text in Romanian", "poster.js_alt_en": "Alternative text in English",
    "poster.js_alt_hint": "Describe the image for people who cannot see it. If you leave it empty we use the event title.",
    "poster.js_save": "Save texts", "poster.js_save_n": "Save the texts of image {n}",
    "poster.js_saved": "The texts were saved.", "poster.js_deleted": "The image was deleted.",
    "poster.js_moved": "The image is now number {n}.",
    "poster.js_preparing": "Preparing {name} ({i} of {total})...",
    "poster.js_sending": "Sending {name} ({i} of {total})...",
    "poster.js_progress": "Upload of {name}",
    "poster.js_done": "{n} images added.", "poster.js_added": "The image was added.",
    "poster.js_err_read": "We could not read the file {name}.",
    "poster.js_err_small": "{name} is too small: each side must be at least {min} px.",
    "poster.js_err_full": "You already have {max} images. Delete one to add more.",
    "poster.js_skipped": "Only {n} images fit (at most {max} per event). The rest were left out.",
    "poster.js_err_upload": "{name}: {msg}",
}

i18n.register("poster.", RO, EN)


# =============================================================================== image parsing (pure functions)

class ImageError(Exception):
    """The upload is not an acceptable image. `key` is a `poster.v_*` text key, `params` its values."""

    def __init__(self, key: str, **params):
        super().__init__(key)
        self.key, self.params = key, params


class Parsed(NamedTuple):
    mime: str
    width: int       # as displayed (the EXIF orientation of a JPEG is applied)
    height: int
    data: bytes      # the clean file that is stored: no trailing data, no metadata that was parsed and dropped


def sniff(data: bytes) -> str | None:
    """The image type by its first bytes, or None."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _check_dims(w: int, h: int, sides: tuple[int, int] = (MIN_SIDE, MAX_SIDE)) -> None:
    lo, hi = sides
    if w < lo or h < lo:
        raise ImageError("poster.v_small", w=w, h=h, min=lo)
    if w > hi or h > hi:
        raise ImageError("poster.v_large", w=w, h=h, max=hi)


def _corrupt() -> ImageError:
    return ImageError("poster.v_corrupt")


# ----------------------------------------------------------------------------- PNG

_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_PNG_KEEP = frozenset({b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS", b"gAMA", b"cHRM", b"sRGB", b"iCCP", b"sBIT",
                       b"bKGD", b"pHYs"})
_PNG_ANIMATION = frozenset({b"acTL", b"fcTL", b"fdAT"})
_PNG_DEPTHS = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
_PNG_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
_ADAM7 = ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4), (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2))
_PNG_CHUNK_NAME = re.compile(rb"[A-Za-z]{4}")


def _png_raw_size(w: int, h: int, color: int, depth: int, interlace: int) -> int:
    """Size of the decompressed image data (filter bytes included)."""
    bits = _PNG_CHANNELS[color] * depth

    def one(pw: int, ph: int) -> int:
        return 0 if pw <= 0 or ph <= 0 else ph * (1 + (pw * bits + 7) // 8)

    if not interlace:
        return one(w, h)
    return sum(one((w - x0 + dx - 1) // dx, (h - y0 + dy - 1) // dy) for x0, y0, dx, dy in _ADAM7)


def _parse_png(data: bytes, sides: tuple[int, int] = (MIN_SIDE, MAX_SIDE)) -> tuple[int, int, bytes]:
    n, pos = len(data), len(_PNG_SIG)
    view = memoryview(data)
    kept = [_PNG_SIG]
    first = True
    width = height = color = depth = interlace = 0
    seen_plte = idat_started = idat_ended = False
    idat = bytearray()
    while True:
        if pos + 12 > n:
            raise _corrupt()                                    # no IEND: truncated
        length = int.from_bytes(data[pos:pos + 4], "big")
        ctype = bytes(data[pos + 4:pos + 8])
        end = pos + 12 + length
        if length > 0x7FFFFFFF or end > n or not _PNG_CHUNK_NAME.fullmatch(ctype):
            raise _corrupt()
        if zlib.crc32(view[pos + 4:pos + 8 + length]) != int.from_bytes(data[pos + 8 + length:end], "big"):
            raise _corrupt()
        body = data[pos + 8:pos + 8 + length]
        if first:
            if ctype != b"IHDR" or length != 13:
                raise _corrupt()
            width, height, depth, color, comp, filt, interlace = struct.unpack(">IIBBBBB", body)
            if (width < 1 or height < 1 or depth not in _PNG_DEPTHS.get(color, ()) or comp or filt
                    or interlace not in (0, 1)):
                raise _corrupt()
            _check_dims(width, height, sides)                   # before anything is decompressed
            first = False
        elif ctype == b"IHDR":
            raise _corrupt()
        elif ctype in _PNG_ANIMATION:
            raise ImageError("poster.v_animated")
        elif ctype == b"IDAT":
            if idat_ended:
                raise _corrupt()                                # IDAT chunks must be consecutive
            idat_started = True
            idat += body
        else:
            if idat_started:
                idat_ended = True
            if ctype == b"PLTE":
                if idat_started or seen_plte:
                    raise _corrupt()
                seen_plte = True
            elif ctype == b"IEND":
                if length != 0:
                    raise _corrupt()
                kept.append(data[pos:end])
                break                                           # everything after IEND is dropped
            elif ctype[0] & 0x20 == 0:
                raise ImageError("poster.v_unsupported")        # an unknown critical chunk
        if ctype in _PNG_KEEP and ctype != b"IEND":
            kept.append(data[pos:end])
        pos = end
    if not idat or (color == 3 and not seen_plte):
        raise _corrupt()
    # the compressed data must be one complete zlib stream of exactly the size the header promises
    expected = _png_raw_size(width, height, color, depth, interlace)
    d, total, pending = zlib.decompressobj(), 0, bytes(idat)
    try:
        while pending and not d.eof:
            out = d.decompress(pending, 1 << 20)
            total += len(out)
            if total > expected:
                raise _corrupt()
            tail = d.unconsumed_tail
            if not out and len(tail) >= len(pending):
                break
            pending = tail
    except zlib.error:
        raise _corrupt() from None
    if not d.eof or total != expected:
        raise _corrupt()
    return width, height, b"".join(kept)


# ----------------------------------------------------------------------------- JPEG

_JPEG_MARKER_AFTER_SCAN = re.compile(rb"\xff[^\x00\xd0-\xd7\xff]")   # linear time on any input, unlike \xff+[...]
_JPEG_SOF = frozenset(set(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC})
_JPEG_SOF_SUPPORTED = (0xC0, 0xC1, 0xC2)                            # baseline, extended, progressive (Huffman, 8 bit)


def _exif_orientation(payload: bytes) -> int:
    """The EXIF orientation (1 to 8) of an APP1 payload, 1 when it is absent or cannot be read."""
    try:
        if payload[:6] != b"Exif\x00\x00":
            return 1
        tiff = payload[6:]
        order = {b"II": "<", b"MM": ">"}.get(bytes(tiff[:2]))
        if order is None or struct.unpack(order + "H", tiff[2:4])[0] != 42:
            return 1
        off = struct.unpack(order + "I", tiff[4:8])[0]
        count = struct.unpack(order + "H", tiff[off:off + 2])[0]
        for k in range(min(count, 64)):
            entry = tiff[off + 2 + 12 * k:off + 14 + 12 * k]
            tag, typ, cnt = struct.unpack(order + "HHI", entry[:8])
            if tag == 0x0112 and typ == 3 and cnt == 1:
                value = struct.unpack(order + "H", entry[8:10])[0]
                return value if 1 <= value <= 8 else 1
    except (struct.error, IndexError):
        pass
    return 1


def _orientation_segment(orientation: int) -> bytes:
    """An APP1 segment that holds nothing but the orientation (big-endian TIFF, one IFD entry)."""
    tiff = (b"MM\x00\x2a\x00\x00\x00\x08" + b"\x00\x01" + b"\x01\x12\x00\x03\x00\x00\x00\x01" + bytes([0, orientation])
            + b"\x00\x00" + b"\x00\x00\x00\x00")
    payload = b"Exif\x00\x00" + tiff
    return b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload


def _parse_jpeg(data: bytes, sides: tuple[int, int] = (MIN_SIDE, MAX_SIDE)) -> tuple[int, int, bytes]:
    n = len(data)
    out = [b"\xff\xd8"]
    pos = 2
    size: tuple[int, int] | None = None
    scans = 0
    orientation, exif_done = 1, False
    while True:
        if pos >= n or data[pos] != 0xFF:
            raise _corrupt()                                    # truncated, or garbage between segments
        m = pos + 1
        while m < n and data[m] == 0xFF:                        # fill bytes
            m += 1
        if m >= n:
            raise _corrupt()
        marker, pos = data[m], m + 1
        if marker == 0xD9:                                      # end of image: all that follows is dropped
            if size is None or not scans:
                raise _corrupt()
            out.append(b"\xff\xd9")
            break
        if marker == 0x00 or marker == 0x01 or 0xD0 <= marker <= 0xD8:
            raise _corrupt()                                    # stuffing, TEM, RSTn or SOI outside a scan
        if pos + 2 > n:
            raise _corrupt()
        length = int.from_bytes(data[pos:pos + 2], "big")
        end = pos + length
        if length < 2 or end > n:
            raise _corrupt()
        payload = data[pos + 2:end]
        segment = data[m - 1:end]
        if marker in _JPEG_SOF:
            if marker not in _JPEG_SOF_SUPPORTED:
                raise ImageError("poster.v_unsupported")        # lossless, differential, arithmetic
            if size is not None or scans:
                raise _corrupt()
            if len(payload) < 6:
                raise _corrupt()
            precision, h, w, comps = struct.unpack(">BHHB", payload[:6])
            if w == 0 or h == 0 or comps not in (1, 3, 4) or len(payload) != 6 + 3 * comps:
                raise _corrupt()
            if precision != 8:
                raise ImageError("poster.v_unsupported")
            _check_dims(w, h, sides)
            size = (w, h)
            out.append(segment)
        elif marker == 0xDA:                                    # start of scan: entropy-coded data follows
            if size is None or not payload or len(payload) != 4 + 2 * payload[0]:
                raise _corrupt()
            scans += 1
            nxt = _JPEG_MARKER_AFTER_SCAN.search(data, end)
            if nxt is None:
                raise _corrupt()
            out.append(segment)
            out.append(data[end:nxt.start()])
            pos = nxt.start()
            continue
        elif 0xE0 <= marker <= 0xEF:                            # APPn: keep only what the picture needs
            if marker == 0xE0 and payload[:5] == b"JFIF\x00" and length == 16:
                out.append(segment)                             # the plain JFIF header (no embedded thumbnail)
            elif marker == 0xE1 and payload[:6] == b"Exif\x00\x00":
                if not exif_done:
                    exif_done = True
                    orientation = _exif_orientation(payload)
                    if orientation != 1:
                        out.append(_orientation_segment(orientation))
            elif marker == 0xE2 and payload[:12] == b"ICC_PROFILE\x00":
                out.append(segment)                             # the colour profile
            elif marker == 0xEE and payload[:5] == b"Adobe" and length <= 32:
                out.append(segment)                             # the colour transform flag, needed to decode
        elif marker == 0xFE:
            pass                                                # comment
        else:
            out.append(segment)                                 # tables and the rest
        pos = end
    w, h = size
    if orientation >= 5:
        w, h = h, w
    return w, h, b"".join(out)


# ----------------------------------------------------------------------------- WebP

def _riff_chunk(fourcc: bytes, body: bytes) -> bytes:
    return fourcc + struct.pack("<I", len(body)) + body + (b"\x00" if len(body) & 1 else b"")


def _parse_webp(data: bytes, sides: tuple[int, int] = (MIN_SIDE, MAX_SIDE)) -> tuple[int, int, bytes]:
    # `sides` only keeps the parsers' signatures alike: a WebP header is tiny, its size is checked by parse_image
    n = len(data)
    if n < 20:
        raise _corrupt()
    total = struct.unpack("<I", data[4:8])[0] + 8
    if total < 20 or total > n:
        raise _corrupt()                                        # shorter than the RIFF header says: truncated
    pos, chunks = 12, []
    while pos < total:
        if pos + 8 > total:
            raise _corrupt()
        fourcc, size = bytes(data[pos:pos + 4]), struct.unpack("<I", data[pos + 4:pos + 8])[0]
        end = pos + 8 + size
        if end > total:
            raise _corrupt()
        chunks.append((fourcc, data[pos + 8:end]))
        pos = end + (size & 1)
    names = [c[0] for c in chunks]
    if b"ANIM" in names or b"ANMF" in names:
        raise ImageError("poster.v_animated")
    vp8x = None
    if chunks and chunks[0][0] == b"VP8X":
        body = chunks[0][1]
        if len(body) != 10:
            raise _corrupt()
        if body[0] & 0x02:
            raise ImageError("poster.v_animated")
        vp8x = (body[0], 1 + int.from_bytes(body[4:7], "little"), 1 + int.from_bytes(body[7:10], "little"))
    images = [c for c in chunks if c[0] in (b"VP8 ", b"VP8L")]
    if len(images) != 1:
        raise _corrupt()
    kind, body = images[0]
    if kind == b"VP8 ":                                         # lossy: frame tag, start code, 14-bit sizes
        if len(body) < 10 or body[0] & 1 or body[3:6] != b"\x9d\x01\x2a":
            raise _corrupt()
        w, h = struct.unpack("<HH", body[6:10])
        w, h = w & 0x3FFF, h & 0x3FFF
    else:                                                       # lossless: signature, 14-bit sizes minus one, version
        if len(body) < 5 or body[0] != 0x2F:
            raise _corrupt()
        bits = int.from_bytes(body[1:5], "little")
        w, h = (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
        if bits >> 29:
            raise ImageError("poster.v_unsupported")
    if w < 1 or h < 1 or (vp8x is not None and (vp8x[1], vp8x[2]) != (w, h)):
        raise _corrupt()
    parts = []
    if vp8x is not None:
        icc = next((b for f, b in chunks if f == b"ICCP"), None)
        alpha = next((b for f, b in chunks if f == b"ALPH"), None) if kind == b"VP8 " else None
        flags = vp8x[0] & 0x10 | (0x20 if icc is not None else 0)      # alpha and ICC stay; EXIF, XMP, animation go
        parts.append(_riff_chunk(b"VP8X", bytes([flags]) + b"\x00\x00\x00" + (w - 1).to_bytes(3, "little")
                                 + (h - 1).to_bytes(3, "little")))
        if icc is not None:
            parts.append(_riff_chunk(b"ICCP", icc))
        if alpha is not None:
            parts.append(_riff_chunk(b"ALPH", alpha))
    parts.append(_riff_chunk(kind, body))
    payload = b"WEBP" + b"".join(parts)
    return w, h, b"RIFF" + struct.pack("<I", len(payload)) + payload


_PARSERS = {"image/png": _parse_png, "image/jpeg": _parse_jpeg, "image/webp": _parse_webp}


def parse_image(data: bytes, *, min_side: int = MIN_SIDE, max_side: int = MAX_SIDE) -> Parsed:
    """Validate an upload from its bytes and return the clean file to store. Raises ImageError. `min_side`/`max_side`
    let another kind of image use the same parser with its own size rule (the venue logo in ext_sites: 64 to 2000 px)."""
    sides = (min_side, max_side)
    mime = sniff(data)
    if mime is None:
        raise ImageError("poster.v_type")
    try:
        w, h, clean = _PARSERS[mime](data, sides)
    except (struct.error, IndexError, ValueError, OverflowError, zlib.error):
        raise _corrupt() from None
    _check_dims(w, h, sides)
    return Parsed(mime, w, h, clean)


# =============================================================================== storage

SCHEMA = """
CREATE TABLE IF NOT EXISTS event_images (
  id         TEXT PRIMARY KEY CHECK (length(id) = 32),
  event_id   TEXT NOT NULL REFERENCES events(id),
  position   INTEGER NOT NULL CHECK (position >= 1),
  mime       TEXT NOT NULL CHECK (mime IN ('image/jpeg', 'image/png', 'image/webp')),
  width      INTEGER NOT NULL CHECK (width > 0),
  height     INTEGER NOT NULL CHECK (height > 0),
  bytes      INTEGER NOT NULL CHECK (bytes > 0),
  alt_ro     TEXT,
  alt_en     TEXT,
  created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS event_images_position ON event_images (event_id, position);
"""


def ensure_schema(db_path: str) -> None:
    """Create the table if it is missing (idempotent, safe to call from several processes)."""
    conn = db.connect(db_path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


def clean_alt(value) -> str | None:
    """Alternative text: one line, NFC, at most ALT_MAX characters; empty means 'not set'. Raises ApiError."""
    if value is None:
        return None
    bad = ApiError(400, "bad_input", "poster.v_alt", n=ALT_MAX)
    if not isinstance(value, str):
        raise bad
    try:
        value.encode("utf-8")                                   # a lone surrogate would crash the database layer
    except UnicodeEncodeError:
        raise bad from None
    text = unicodedata.normalize("NFC", " ".join(value.split()))
    if len(text) > ALT_MAX or ALT_BAD.search(text):
        raise bad
    return text or None


def _etag_matches(header: str, etag: str) -> bool:
    return bool(header) and any(t.strip() in ("*", etag, "W/" + etag) for t in header.split(","))


def _not_found() -> ApiError:
    return ApiError(404, "not_found", "api.not_found")


# =============================================================================== the service

class Posters:
    """Everything the extension does, bound to one App (`app.ext_posters`)."""

    def __init__(self, app):
        self.app = app
        self.engine = app.engine
        self.rl = {"upload": RateLimiter(60, 3600), "write": RateLimiter(300, 3600)}
        self._ready = False
        self._lock = threading.Lock()
        self._dir: Path | None = None

    # ------------------------------------------------------------------ storage
    @property
    def media_dir(self) -> Path:
        if self._dir is None:
            self._dir = Path(self.app.env.get("KRONVENUE_MEDIA_DIR") or DEFAULT_MEDIA_DIR).resolve()
        return self._dir

    def file_path(self, image_id: str, mime: str) -> Path:
        """Where an image lives. Built only from the stored id and mime, never from client input."""
        if not IMAGE_ID_RE.fullmatch(image_id) or mime not in EXT:
            raise ValueError("bad image id")
        return self.media_dir / image_id[:2] / f"{image_id}.{EXT[mime]}"

    def _connect(self) -> sqlite3.Connection:
        if not self._ready:
            with self._lock:
                if not self._ready:
                    ensure_schema(self.engine.db_path)
                    self._ready = True
        return db.connect(self.engine.db_path)

    @contextlib.contextmanager
    def _read(self):
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextlib.contextmanager
    def _tx(self):
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")
        finally:
            conn.close()

    def rows(self, event_id: str) -> list[dict]:
        with self._read() as c:
            return [dict(r) for r in c.execute("SELECT * FROM event_images WHERE event_id = ? ORDER BY position",
                                               (event_id,)).fetchall()]

    def row(self, image_id: str, event_id: str) -> dict | None:
        with self._read() as c:
            r = c.execute("SELECT * FROM event_images WHERE id = ? AND event_id = ?", (image_id, event_id)).fetchone()
        return dict(r) if r else None

    def posters(self, event_ids: list[str]) -> dict[str, dict]:
        """event id -> its first image, for the cards on the home page (one query)."""
        if not event_ids:
            return {}
        marks = ", ".join("?" for _ in event_ids)
        with self._read() as c:
            found = c.execute(
                f"SELECT i.* FROM event_images i WHERE i.event_id IN ({marks}) AND i.position = "
                "(SELECT MIN(j.position) FROM event_images j WHERE j.event_id = i.event_id)", list(event_ids)).fetchall()
        return {r["event_id"]: dict(r) for r in found}

    @staticmethod
    def _renumber(c, event_id: str, ids: list[str]) -> None:
        """Give the images the positions 1..n in the order of `ids` (two steps: the unique index never sees a clash)."""
        c.execute("UPDATE event_images SET position = position + 1000 WHERE event_id = ?", (event_id,))
        for pos, image_id in enumerate(ids, 1):
            c.execute("UPDATE event_images SET position = ? WHERE id = ? AND event_id = ?", (pos, image_id, event_id))

    def _now_iso(self) -> str:
        return self.app.now().strftime("%Y-%m-%dT%H:%M:%SZ")

    # ------------------------------------------------------------------ JSON
    @staticmethod
    def url(event_id: str, image_id: str, token: str | None = None) -> str:
        base = f"/media/e/{event_id}/{image_id}"
        return base + (f"?t={quote(token, safe='')}" if token else "")

    def image_json(self, r: dict) -> dict:
        return {"id": r["id"], "event_id": r["event_id"], "position": r["position"], "poster": r["position"] == 1,
                "mime": r["mime"], "width": r["width"], "height": r["height"], "bytes": r["bytes"],
                "alt": {"ro": r["alt_ro"], "en": r["alt_en"]}, "url": self.url(r["event_id"], r["id"]),
                "created_at": r["created_at"]}

    def list_json(self, event_id: str, rows: list[dict] | None = None) -> dict:
        rows = self.rows(event_id) if rows is None else rows
        return {"event_id": event_id, "images": [self.image_json(r) for r in rows],
                "limits": {"max_images": MAX_IMAGES, "min_side": MIN_SIDE, "max_side": MAX_SIDE,
                           "max_bytes": MAX_BYTES, "types": list(ALLOWED_TYPES)}}

    # ------------------------------------------------------------------ access
    def _limit(self, name: str, venue_id: str) -> None:
        self.rl[name].check(venue_id)
        self.rl[name].add(venue_id)

    def _owner_event(self, req, event_id: str) -> dict | None:
        """The event when the request carries the key of the venue that owns it, else None. These are public GET routes,
        so a wrong key or the key of another venue just means 'not the owner' (a wrong key counts against the IP)."""
        key = req.headers.get("x-venue-key")
        if not key:
            return None
        self.app.rl["auth_fail"].check(req.ip)
        vid = self.engine.authenticate_venue(key)
        if not vid:
            self.app.rl["auth_fail"].add(req.ip)
            return None
        try:
            return self.app.owned_event(vid, event_id)
        except ApiError:
            return None

    def _own(self, req, event_id: str) -> tuple[str, dict]:
        """Venue id and event for a write: 401 without a valid key, 404 for an event of another venue."""
        vid = self.app.venue_id(req)
        return vid, self.app.owned_event(vid, event_id)

    @staticmethod
    def _json_body(req):
        if not req.headers.get("content-type", "").lower().startswith("application/json"):
            raise ApiError(415, "unsupported_media_type", "api.unsupported")
        try:
            return json.loads(req.body().decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise ApiError(400, "bad_json", "api.bad_json") from None

    # ------------------------------------------------------------------ venue API
    def _alt_header(self, req, name: str) -> str | None:
        raw = req.headers.get(name)
        if raw is None:
            return None
        if len(raw) > ALT_MAX * 12:
            raise ApiError(400, "bad_input", "poster.v_alt", n=ALT_MAX)
        try:
            text = unquote(raw, encoding="utf-8", errors="strict")
        except UnicodeDecodeError:
            raise ApiError(400, "bad_input", "poster.v_alt", n=ALT_MAX) from None
        return clean_alt(text)

    def api_upload(self, req, event_id):
        vid, ev = self._own(req, event_id)
        if ev["status"] not in ("draft", "published"):
            raise ApiError(409, "not_active", "poster.e_status")
        self._limit("upload", vid)
        ctype = req.headers.get("content-type", "").split(";")[0].strip().lower()
        if ctype not in ALLOWED_TYPES:
            raise ApiError(415, "unsupported_media_type", "poster.v_ctype")
        alt_ro, alt_en = self._alt_header(req, "x-alt-ro"), self._alt_header(req, "x-alt-en")
        if len(self.rows(event_id)) >= MAX_IMAGES:              # a cheap early answer; the real check is below
            raise ApiError(409, "image_limit", "poster.e_limit", n=MAX_IMAGES)
        try:
            body = req.body(limit=MAX_BYTES)                    # this route only: the rest of the API stays at 64 KiB
        except ApiError as e:
            if e.code == "too_large":
                raise ApiError(413, "too_large", "poster.v_big", mb=MAX_BYTES // (1024 * 1024)) from None
            raise
        if not body:
            raise ApiError(400, "bad_input", "poster.v_empty")
        try:
            parsed = parse_image(body)
        except ImageError as e:
            raise ApiError(400, "bad_image", e.key, **e.params) from None
        if parsed.mime != ctype:
            raise ApiError(400, "bad_image", "poster.v_mismatch")
        image_id = secrets.token_hex(16)
        path = self.file_path(image_id, parsed.mime)
        self._write_file(path, parsed.data)
        try:
            with self._tx() as c:
                taken = c.execute("SELECT COUNT(*) FROM event_images WHERE event_id = ?", (event_id,)).fetchone()[0]
                if taken >= MAX_IMAGES:
                    raise ApiError(409, "image_limit", "poster.e_limit", n=MAX_IMAGES)
                nxt = c.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM event_images WHERE event_id = ?",
                                (event_id,)).fetchone()[0]
                c.execute("INSERT INTO event_images (id, event_id, position, mime, width, height, bytes, alt_ro, alt_en, "
                          "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                          (image_id, event_id, nxt, parsed.mime, parsed.width, parsed.height, len(parsed.data),
                           alt_ro, alt_en, self._now_iso()))
        except BaseException:
            self._remove_file(path)                             # no row, so no file
            raise
        return json_response(self.image_json(self.row(image_id, event_id)), 201)

    def _write_file(self, path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{secrets.token_hex(4)}.tmp")
        try:
            with open(tmp, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            with contextlib.suppress(OSError):
                tmp.unlink()

    @staticmethod
    def _remove_file(path: Path) -> None:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError as e:
            log.error("could not remove an image file: %s", type(e).__name__)

    def api_delete(self, req, event_id, image_id):
        vid, _ev = self._own(req, event_id)
        self._limit("write", vid)
        with self._tx() as c:
            r = c.execute("SELECT * FROM event_images WHERE id = ? AND event_id = ?", (image_id, event_id)).fetchone()
            if r is None:
                raise ApiError(404, "not_found", "poster.nf_image")
            c.execute("DELETE FROM event_images WHERE id = ?", (image_id,))
            left = [x["id"] for x in c.execute("SELECT id FROM event_images WHERE event_id = ? ORDER BY position",
                                               (event_id,)).fetchall()]
            self._renumber(c, event_id, left)
        self._remove_file(self.file_path(r["id"], r["mime"]))
        out = self.list_json(event_id)
        out["deleted"] = image_id
        return json_response(out)

    def api_order(self, req, event_id):
        vid, _ev = self._own(req, event_id)
        self._limit("write", vid)
        body = self._json_body(req)
        wanted = body.get("order", body.get("ids")) if isinstance(body, dict) else body
        if not isinstance(wanted, list) or not all(isinstance(x, str) and IMAGE_ID_RE.fullmatch(x) for x in wanted):
            raise ApiError(400, "bad_input", "poster.v_order")
        with self._tx() as c:
            have = [x["id"] for x in c.execute("SELECT id FROM event_images WHERE event_id = ?", (event_id,)).fetchall()]
            if len(wanted) != len(set(wanted)) or sorted(wanted) != sorted(have):
                raise ApiError(400, "bad_input", "poster.v_order")
            self._renumber(c, event_id, wanted)
        return json_response(self.list_json(event_id))

    def api_alt(self, req, event_id, image_id):
        vid, _ev = self._own(req, event_id)
        self._limit("write", vid)
        body = self._json_body(req)
        if not isinstance(body, dict):
            raise ApiError(400, "bad_input", "poster.v_body")
        new: dict = {}
        for key, val in body.items():
            if key in ("alt_ro", "alt_en"):
                new[key] = val
            elif key == "alt" and isinstance(val, dict) and set(val) <= {"ro", "en"}:
                new.update({f"alt_{k}": v for k, v in val.items()})
            else:
                raise ApiError(400, "bad_input", "poster.v_unknown", name=re.sub(r"[^A-Za-z0-9_]", "?", str(key)[:40]))
        if not new:
            raise ApiError(400, "bad_input", "poster.v_body")
        cleaned = {k: clean_alt(v) for k, v in new.items()}
        with self._tx() as c:
            r = c.execute("SELECT id FROM event_images WHERE id = ? AND event_id = ?", (image_id, event_id)).fetchone()
            if r is None:
                raise ApiError(404, "not_found", "poster.nf_image")
            for key, val in cleaned.items():                    # the column names come from the fixed list above
                c.execute(f"UPDATE event_images SET {key} = ? WHERE id = ?", (val, image_id))
        return json_response(self.image_json(self.row(image_id, event_id)))

    # ------------------------------------------------------------------ public API
    def api_list(self, req, event_id):
        if self._owner_event(req, event_id) is None:
            self.app._public_event(req, event_id, None)         # 404 for private, draft and unknown events
        return json_response(self.list_json(event_id))

    # ------------------------------------------------------------------ serving
    def media(self, req, event_id, image_id):
        app = self.app
        r = self.row(image_id, event_id)
        if r is None:
            raise _not_found()
        public = False
        owned = self._owner_event(req, event_id)
        if owned is not None:
            public = owned["visibility"] == "public" and owned["status"] == "published"
        else:
            try:
                ev = app._public_event(req, event_id, req.query.get("t"))
            except ApiError as e:
                if e.status == 429:
                    raise
                raise _not_found() from None                    # private without its token, draft, cancelled: one answer
            public = ev["visibility"] == "public"
        etag = f'"{r["id"]}"'
        headers = [("ETag", etag), ("Cache-Control", ("public, " if public else "private, ") + IMMUTABLE),
                   ("X-Content-Type-Options", "nosniff"), ("Content-Security-Policy", MEDIA_CSP),
                   ("Vary", "X-Venue-Key"), ("Content-Disposition", "inline")]
        if not public:
            headers.append(("X-Robots-Tag", "noindex, nofollow"))
        if _etag_matches(req.headers.get("if-none-match", ""), etag):
            return Response(304, b"", r["mime"], headers)
        try:
            data = self.file_path(r["id"], r["mime"]).read_bytes()
        except OSError as e:
            log.error("image file missing: %s", type(e).__name__)
            raise _not_found() from None
        return Response(200, data, r["mime"], headers)

    # ------------------------------------------------------------------ pages
    @staticmethod
    def _alt(r: dict, lang: str, title: str, n: int, total: int) -> str:
        """The alternative text in the page language, else in the other one, else a generated sentence."""
        other = "en" if lang == "ro" else "ro"
        text = r.get(f"alt_{lang}") or r.get(f"alt_{other}")
        if text:
            return text
        return i18n.tr(lang, "poster.alt_default" if n == 1 else "poster.alt_n", title=title, n=n, total=total)

    @staticmethod
    def _shape(r: dict) -> str:
        ratio = r["width"] / r["height"]
        return "poster-wide" if ratio >= 1.15 else "poster-tall" if ratio <= 0.87 else "poster-sq"

    def event_media(self, req, ev: dict) -> dict | None:
        """Fragments for the event page: {'top': poster and thumbnails, 'head': Open Graph tags, 'scripts': (...)}.
        Never raises: a problem here must not take the event page down."""
        try:
            return self._event_media(req, ev)
        except Exception as e:
            log.error("event media failed: %s", type(e).__name__)
            return None

    def _event_media(self, req, ev: dict) -> dict:
        lang, esc = req.lang, pages.esc
        public = ev["visibility"] == "public" and ev["status"] == "published"
        rows = self.rows(ev["id"])
        token = None
        if ev["visibility"] == "private":
            token = req.query.get("invite")                     # the visitor's own invite, already checked by the page
            if not isinstance(token, str) or not token or len(token) > 128:
                token = None
        out: dict = {}
        title = ev["title"]
        if rows:
            total = len(rows)
            items = []
            for n, r in enumerate(rows, 1):
                url = self.url(ev["id"], r["id"], token)
                alt = self._alt(r, lang, title, n, total)
                items.append((r, n, url, alt))
            r, n, url, alt = items[0]
            figure = (f'<figure class="poster {self._shape(r)}"><a href="{esc(url)}" data-gallery data-w="{r["width"]}" '
                      f'data-h="{r["height"]}" aria-haspopup="dialog">'
                      f'<img src="{esc(url)}" width="{r["width"]}" height="{r["height"]}" alt="{esc(alt)}" '
                      f'loading="eager" decoding="async" fetchpriority="high"></a></figure>')
            strip = ""
            if total > 1:
                lis = "".join(
                    f'<li><a class="thumb" href="{esc(u)}" data-gallery data-w="{r["width"]}" data-h="{r["height"]}" '
                    f'aria-haspopup="dialog"><img src="{esc(u)}" width="{r["width"]}" height="{r["height"]}" '
                    f'alt="{esc(a)}" loading="lazy" decoding="async"></a></li>' for r, _n, u, a in items[1:])
                strip = f'<ul class="thumbs" aria-label="{pages.L(lang, "poster.gallery_label")}">{lis}</ul>'
            out["top"] = f'<div class="media">{figure}{strip}</div>'
            out["scripts"] = ("gallery.js",)
        if public:
            out["head"] = self._open_graph(req, ev, rows)
        return out

    def _open_graph(self, req, ev: dict, rows: list[dict]) -> str:
        """Open Graph tags. Only for public published events, never for private or draft ones."""
        esc, lang, base = pages.esc, req.lang, self.app.base_url
        v = ev.get("venue") or {}
        place = ", ".join(x for x in (v.get("name"), v.get("city")) if x)
        desc = " - ".join(x for x in (pages.fmt_when(ev["starts_at"], lang), place) if x)
        tags = [("og:type", "website"), ("og:site_name", "KronVenue"), ("og:title", ev["title"]),
                ("og:url", f"{base}/e/{ev['id']}"), ("og:locale", "ro_RO" if lang == "ro" else "en_GB")]
        if desc:
            tags.append(("og:description", desc))
        if rows:
            r = rows[0]
            tags += [("og:image", f"{base}{self.url(ev['id'], r['id'])}"), ("og:image:type", r["mime"]),
                     ("og:image:width", str(r["width"])), ("og:image:height", str(r["height"])),
                     ("og:image:alt", self._alt(r, lang, ev["title"], 1, len(rows)))]
        meta = "\n".join(f'<meta property="{k}" content="{esc(val)}">' for k, val in tags)
        if rows:
            meta += '\n<meta name="twitter:card" content="summary_large_image">'
        return meta

    def attach_posters(self, views: list[dict]) -> None:
        """Add `poster` ({'url', 'width', 'height'}) to the event views that have an image (cards on the home page).
        Only public events are passed in; failures leave the views as they were."""
        try:
            found = self.posters([v["id"] for v in views])
            for v in views:
                r = found.get(v["id"])
                if r:
                    v["poster"] = {"url": self.url(v["id"], r["id"]), "width": r["width"], "height": r["height"]}
        except Exception as e:
            log.error("poster lookup failed: %s", type(e).__name__)


# =============================================================================== extension entry point

def routes(app):
    svc = Posters(app)
    app.ext_posters = svc
    app.event_media_hooks.append(svc.event_media)   # poster, thumbnails and Open Graph tags on the event page
    app.card_hooks.append(svc.attach_posters)       # the poster on the cards of the home page
    i = r"([A-Za-z0-9-]{1,64})"
    img = r"([0-9a-f]{32})"
    return [
        ("POST", rf"/api/events/{i}/images", svc.api_upload),
        ("PUT", rf"/api/events/{i}/images/order", svc.api_order),
        ("PUT", rf"/api/events/{i}/images/{img}", svc.api_alt),
        ("DELETE", rf"/api/events/{i}/images/{img}", svc.api_delete),
        ("GET", rf"/api/public/events/{i}/images", svc.api_list),
        ("GET", rf"/media/e/{i}/{img}", svc.media),
    ]
