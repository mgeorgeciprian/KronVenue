"""Event posters and galleries (kronvenue/ext_posters.py): the image parser on hand-built files, the upload API, who may
see which image, the files on disk, and the pages that show them. Every image here is built byte by byte in this file
(no fixtures on disk, no image library)."""
import json
import os
import re
import sqlite3
import struct
import sys
import time
import unittest
import zlib
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_support import ApiCase, call  # noqa: E402
from kronvenue import api, i18n  # noqa: E402
from kronvenue import ext_posters as P  # noqa: E402

STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "kronvenue", "web", "static")


# =============================================================================== byte-level builders

def chunk(kind: bytes, body: bytes = b"") -> bytes:
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def png(w=400, h=400, *, color=2, depth=8, interlace=0, extra_before=b"", after_iend=b"", idat_cut=0, anim=False,
        raw_size=None) -> bytes:
    channels = {0: 1, 2: 3, 4: 2, 6: 4}[color]
    if raw_size is None:
        raw_size = h * (1 + (w * channels * depth + 7) // 8)
    idat = zlib.compress(b"\x00" * raw_size)
    if idat_cut:
        idat = idat[:-idat_cut]
    out = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, depth, color, 0, 0, interlace))
    if anim:
        out += chunk(b"acTL", struct.pack(">II", 2, 0))
    return out + extra_before + chunk(b"IDAT", idat) + chunk(b"IEND") + after_iend


def seg(marker: int, payload: bytes) -> bytes:
    return bytes([0xFF, marker]) + struct.pack(">H", len(payload) + 2) + payload


def exif(orientation=None, secret=b"") -> bytes:
    """A real little-endian EXIF block: IFD0 with the orientation and a GPS pointer, GPS IFD, and `secret` as data."""
    entries, extra = [], b""
    count = 2 if orientation is not None else 1
    gps_ifd_offset = 8 + 2 + 12 * count + 4
    if orientation is not None:
        entries.append(struct.pack("<HHIHH", 0x0112, 3, 1, orientation, 0))
    entries.append(struct.pack("<HHII", 0x8825, 4, 1, gps_ifd_offset))
    ifd0 = struct.pack("<H", count) + b"".join(entries) + struct.pack("<I", 0)
    gps = struct.pack("<H", 1) + struct.pack("<HHI", 0x0002, 2, len(secret) + 1) + struct.pack("<I", gps_ifd_offset + 18) + struct.pack("<I", 0)
    tiff = b"II*\x00" + struct.pack("<I", 8) + ifd0 + gps + secret + b"\x00"
    return seg(0xE1, b"Exif\x00\x00" + tiff)


def jpeg(w=400, h=400, *, app=b"", trailing=b"", sof=0xC0, scans=1, entropy=None, comps=1, after_sof=b"") -> bytes:
    """A baseline grey JPEG that real decoders accept: both Huffman tables hold one code, so each 8x8 block is two zero bits."""
    blocks = ((w + 7) // 8) * ((h + 7) // 8)
    body = entropy if entropy is not None else b"\x00" * ((blocks * 2 + 7) // 8)
    comp_table = b"".join(bytes([i + 1, 0x11, 0]) for i in range(comps))
    sos = bytes([comps]) + b"".join(bytes([i + 1, 0x00]) for i in range(comps)) + b"\x00\x3f\x00"
    out = b"\xff\xd8" + app + seg(0xDB, b"\x00" + b"\x01" * 64)
    out += seg(sof, struct.pack(">BHHB", 8, h, w, comps) + comp_table) + after_sof
    out += seg(0xC4, b"\x00" + bytes([1] + [0] * 15) + b"\x00") + seg(0xC4, b"\x10" + bytes([1] + [0] * 15) + b"\x00")
    for _ in range(scans):
        out += seg(0xDA, sos) + body
    return out + b"\xff\xd9" + trailing


class Bits:
    """Little-endian bit writer, the way WebP lossless packs its fields."""

    def __init__(self):
        self.v = self.n = 0

    def put(self, value, bits):
        self.v |= value << self.n
        self.n += bits

    def data(self):
        return self.v.to_bytes((self.n + 7) // 8, "little")


def riff(*chunks: bytes) -> bytes:
    body = b"WEBP" + b"".join(chunks)
    return b"RIFF" + struct.pack("<I", len(body)) + body


def rchunk(kind: bytes, body: bytes) -> bytes:
    return kind + struct.pack("<I", len(body)) + body + (b"\x00" if len(body) & 1 else b"")


def vp8l_bits(w, h, rgb=(200, 30, 60), alpha=False) -> bytes:
    """A real, decodable lossless WebP bitstream of one solid colour: every prefix code has a single symbol."""
    b = Bits()
    b.put(0x2F, 8)
    b.put(w - 1, 14)
    b.put(h - 1, 14)
    b.put(1 if alpha else 0, 1)
    b.put(0, 3)
    b.put(0, 3)                      # no transform, no colour cache, no meta prefix image
    for symbol in (rgb[1], rgb[0], rgb[2], 255):     # green, red, blue, alpha
        b.put(1, 1), b.put(0, 1), b.put(1, 1), b.put(symbol, 8)
    b.put(1, 1), b.put(0, 1), b.put(0, 1), b.put(0, 1)   # distance: one symbol, 0
    return b.data()


def webp(w=400, h=400) -> bytes:
    return riff(rchunk(b"VP8L", vp8l_bits(w, h)))


def vp8_body(w, h) -> bytes:
    """The header of a lossy key frame (frame tag, start code, 14-bit sizes) followed by filler: enough for the parser."""
    return b"\x10\x02\x00" + b"\x9d\x01\x2a" + struct.pack("<HH", w, h) + b"\x00" * 12


def vp8x(w, h, flags=0) -> bytes:
    return rchunk(b"VP8X", bytes([flags]) + b"\x00\x00\x00" + (w - 1).to_bytes(3, "little") + (h - 1).to_bytes(3, "little"))


def parse_err(testcase, data):
    with testcase.assertRaises(P.ImageError) as cm:
        P.parse_image(data)
    return cm.exception.key


# =============================================================================== the parser

class ParsePng(unittest.TestCase):
    def test_header_gives_the_real_size_and_the_file_is_kept(self):
        for kwargs, want in ((dict(), (400, 400)), (dict(w=640, h=480), (640, 480)), (dict(w=4000, h=400), (4000, 400)),
                             (dict(color=6, w=500, h=420), (500, 420)), (dict(color=0, w=410, h=900), (410, 900)),
                             (dict(color=2, depth=16, w=450, h=450), (450, 450))):
            data = png(**kwargs)
            got = P.parse_image(data)
            self.assertEqual((got.mime, got.width, got.height), ("image/png", *want), kwargs)
            self.assertEqual(got.data, data, "a clean PNG is stored byte for byte")

    def test_interlaced_png_checks_the_seven_passes(self):
        # 400 x 400 grey, 8 bit: 2550 + 2550 + 5050 + 10100 + 20100 + 40200 + 80200 bytes of filtered rows
        good = png(color=0, interlace=1, raw_size=160750)
        self.assertEqual(P.parse_image(good).width, 400)
        self.assertEqual(parse_err(self, png(color=0, interlace=1, raw_size=160750 - 1)), "poster.v_corrupt")
        self.assertEqual(parse_err(self, png(color=0, interlace=0, raw_size=160750)), "poster.v_corrupt")

    def test_text_exif_time_and_unknown_chunks_are_dropped_colour_data_stays(self):
        secret = b"<script>alert(document.cookie)</script> GPS 45.64N 25.58E"
        extras = (chunk(b"tEXt", b"Comment\x00" + secret) + chunk(b"eXIf", b"MM\x00*" + secret) + chunk(b"tIME", b"\x07\xe9\x01\x01\x00\x00\x00")
                  + chunk(b"zTXt", b"k\x00\x00" + zlib.compress(secret)) + chunk(b"prVt", secret)
                  + chunk(b"gAMA", struct.pack(">I", 45455)) + chunk(b"sRGB", b"\x00") + chunk(b"pHYs", struct.pack(">IIB", 2835, 2835, 1)))
        got = P.parse_image(png(extra_before=extras)).data
        self.assertNotIn(b"script", got)
        self.assertNotIn(b"GPS", got)
        for kept in (b"IHDR", b"IDAT", b"IEND", b"gAMA", b"sRGB", b"pHYs"):
            self.assertIn(kept, got)
        for dropped in (b"tEXt", b"eXIf", b"tIME", b"zTXt", b"prVt"):
            self.assertNotIn(dropped, got)
        self.assertEqual(P.parse_image(got).data, got, "cleaning twice changes nothing")

    def test_data_after_iend_is_cut_off(self):
        clean = png()
        for tail in (b"PK\x03\x04" + b"\x00" * 50, b"<html><script>alert(1)</script></html>", b"\x00", b"GIF89a" + b"\x00" * 20):
            self.assertEqual(P.parse_image(clean + tail).data, clean)

    def test_truncated_and_damaged_files_are_refused(self):
        good = png()
        self.assertEqual(parse_err(self, good[:-12]), "poster.v_corrupt")                  # no IEND
        self.assertEqual(parse_err(self, good[:60]), "poster.v_corrupt")                   # cut inside IDAT
        self.assertEqual(parse_err(self, good[:20]), "poster.v_corrupt")                   # cut inside IHDR
        self.assertEqual(parse_err(self, good[:8]), "poster.v_corrupt")                    # signature only
        flipped = bytearray(good)
        flipped[40] ^= 0xFF                                                                 # a byte inside IHDR/IDAT: CRC fails
        self.assertEqual(parse_err(self, bytes(flipped)), "poster.v_corrupt")
        self.assertEqual(parse_err(self, png(idat_cut=6)), "poster.v_corrupt")             # chunk intact, zlib stream cut short
        self.assertEqual(parse_err(self, png(raw_size=400 * 1201 - 1)), "poster.v_corrupt")  # fewer rows than the header says
        self.assertEqual(parse_err(self, png(raw_size=400 * 1201 + 1)), "poster.v_corrupt")  # more data than the header says
        self.assertEqual(parse_err(self, good.replace(b"IHDR", b"IHDX", 1)), "poster.v_corrupt")

    def test_size_limits_are_checked_before_anything_is_decompressed(self):
        self.assertEqual(parse_err(self, png(399, 400)), "poster.v_small")
        self.assertEqual(parse_err(self, png(400, 399)), "poster.v_small")
        self.assertEqual(parse_err(self, png(4001, 400, raw_size=1)), "poster.v_large")
        self.assertEqual(parse_err(self, png(400, 4001, raw_size=1)), "poster.v_large")
        with self.assertRaises(P.ImageError) as cm:
            P.parse_image(png(100, 50))
        self.assertEqual(cm.exception.params, {"w": 100, "h": 50, "min": 400})
        bomb = png(4000, 4000, raw_size=1)                                                  # a 16 MP header with 1 byte of data
        self.assertEqual(parse_err(self, bomb), "poster.v_corrupt")

    def test_animated_png_is_refused(self):
        self.assertEqual(parse_err(self, png(anim=True)), "poster.v_animated")

    def test_unknown_critical_chunk_is_refused(self):
        self.assertEqual(parse_err(self, png(extra_before=chunk(b"QUUX", b"x"))), "poster.v_unsupported")


class ParseJpeg(unittest.TestCase):
    def test_size_comes_from_the_start_of_frame_marker(self):
        for kwargs, want in ((dict(), (400, 400)), (dict(w=640, h=480), (640, 480)), (dict(w=4000, h=401), (4000, 401)),
                             (dict(sof=0xC1, w=500, h=500), (500, 500)), (dict(sof=0xC2, w=700, h=420, scans=3), (700, 420)),
                             (dict(comps=3, w=480, h=640), (480, 640))):
            data = jpeg(**kwargs)
            got = P.parse_image(data)
            self.assertEqual((got.mime, got.width, got.height), ("image/jpeg", *want), kwargs)
            self.assertEqual(got.data, data, "a JPEG without metadata is stored byte for byte")

    def test_entropy_data_may_hold_stuffed_bytes_restart_markers_and_fill(self):
        tricky = b"\x12\xff\x00\x34\xff\xd0\x56\xff\x00\xff\xd7\x78\xff\xff\x00"
        self.assertEqual(P.parse_image(jpeg(entropy=tricky)).width, 400)

    def test_a_long_run_of_ff_bytes_does_not_hang(self):
        started = time.monotonic()
        P.parse_image(jpeg(entropy=b"\xff" * (2 * 1024 * 1024 - 400)))            # fill bytes, then the end of image: valid
        P.parse_image(jpeg(entropy=b"\xff\x00" * 500_000))                        # a million stuffed bytes
        parse_err(self, jpeg(entropy=b"\xff" * 1_000_000)[:-2])                   # no end marker: refused, not slow
        self.assertLess(time.monotonic() - started, 3.0)

    def test_metadata_is_dropped_but_the_colour_profile_stays(self):
        gps = b"SECRET-GPS-45.6427N-25.5887E"
        icc = seg(0xE2, b"ICC_PROFILE\x00\x01\x01" + b"profile-data" * 10)
        app = (seg(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00") + exif(secret=gps) + icc
               + seg(0xE1, b"http://ns.adobe.com/xap/1.0/\x00<x:xmpmeta>SECRET-XMP</x:xmpmeta>")
               + seg(0xED, b"Photoshop 3.0\x008BIMSECRET-IPTC") + seg(0xFE, b"SECRET-COMMENT <script>")
               + seg(0xE5, b"maker note SECRET-MAKER") + seg(0xEE, b"Adobe\x00\x64\x00\x00\x00\x00\x01"))
        data = jpeg(app=app)
        got = P.parse_image(data).data
        for secret in (b"SECRET", b"GPS", b"Exif", b"xmpmeta", b"Photoshop", b"<script>"):
            self.assertNotIn(secret, got, secret)
        self.assertIn(b"ICC_PROFILE\x00", got)
        self.assertIn(b"JFIF\x00", got)
        self.assertIn(b"Adobe", got)
        self.assertLess(len(got), len(data))
        self.assertEqual(P.parse_image(got).data, got, "cleaning twice changes nothing")

    def test_exif_orientation_is_kept_alone_and_the_size_is_the_displayed_one(self):
        for orientation, swapped in ((1, False), (2, False), (3, False), (4, False), (5, True), (6, True), (7, True), (8, True)):
            got = P.parse_image(jpeg(w=600, h=450, app=exif(orientation, secret=b"SECRET-GPS")))
            self.assertEqual((got.width, got.height), (450, 600) if swapped else (600, 450), orientation)
            self.assertNotIn(b"SECRET", got.data)
            if orientation == 1:
                self.assertNotIn(b"Exif", got.data, "orientation 1 needs no EXIF at all")
            else:
                self.assertIn(b"Exif\x00\x00MM", got.data)
                self.assertEqual(P._exif_orientation(re.search(rb"Exif\x00\x00.*?\x00\x00\x00\x00", got.data, re.S).group(0)), orientation)
                again = P.parse_image(got.data)                    # stable: the kept orientation is read back, size does not flip twice
                self.assertEqual((again.width, again.height, again.data), (got.width, got.height, got.data))

    def test_a_broken_exif_block_is_simply_dropped(self):
        for bad in (b"Exif\x00\x00", b"Exif\x00\x00II*\x00\xff\xff\xff\xff", b"Exif\x00\x00XX*\x00", b"Exif\x00\x00II*\x00\x08\x00\x00\x00\xff\xff"):
            got = P.parse_image(jpeg(app=seg(0xE1, bad)))
            self.assertEqual((got.width, got.height), (400, 400))
            self.assertNotIn(b"Exif", got.data)

    def test_data_after_the_end_of_image_is_cut_off(self):
        clean = jpeg()
        for tail in (b"PK\x03\x04" + b"\x00" * 64, b"<script>alert(1)</script>", b"\xff\xd8\xff\xe0" + b"x" * 40 + b"\xff\xd9", b"\x00\x00"):
            self.assertEqual(P.parse_image(jpeg(trailing=tail)).data, clean)

    def test_truncated_and_damaged_files_are_refused(self):
        good = jpeg()
        for cut in (len(good) - 2, len(good) - 40, 300, 100, 10, 3):
            self.assertEqual(parse_err(self, good[:cut]), "poster.v_corrupt", cut)
        self.assertEqual(parse_err(self, good[:-2] + b"\xff\xd8"), "poster.v_corrupt")      # not an EOI at the end
        no_scan = b"\xff\xd8" + seg(0xDB, b"\x00" + b"\x01" * 64) + seg(0xC0, struct.pack(">BHHB", 8, 400, 400, 1) + b"\x01\x11\x00") + b"\xff\xd9"
        self.assertEqual(parse_err(self, no_scan), "poster.v_corrupt")
        no_frame = b"\xff\xd8" + seg(0xDB, b"\x00" + b"\x01" * 64) + seg(0xDA, b"\x01\x01\x00\x00\x3f\x00") + b"\x00" + b"\xff\xd9"
        self.assertEqual(parse_err(self, no_frame), "poster.v_corrupt")
        after_first_segment = 2 + 2 + 67
        self.assertEqual(parse_err(self, good[:after_first_segment] + b"\x12\x34" + good[after_first_segment:]), "poster.v_corrupt")   # garbage between segments
        self.assertEqual(parse_err(self, jpeg(sof=0xC0, after_sof=seg(0xC0, struct.pack(">BHHB", 8, 400, 400, 1) + b"\x01\x11\x00"))),
                         "poster.v_corrupt")                                                # two frame headers
        self.assertEqual(parse_err(self, good[:2] + b"\xff\xe1\xff\xff" + good[2:]), "poster.v_corrupt")   # segment longer than the file

    def test_unsupported_variants_and_sizes(self):
        for sof in (0xC3, 0xC5, 0xC9, 0xCA, 0xCB):                 # lossless, differential, arithmetic
            self.assertEqual(parse_err(self, jpeg(sof=sof)), "poster.v_unsupported", hex(sof))
        self.assertEqual(parse_err(self, jpeg(399, 400)), "poster.v_small")
        self.assertEqual(parse_err(self, jpeg(4001, 400, entropy=b"\x00")), "poster.v_large")
        zero = jpeg()
        zero = zero.replace(struct.pack(">BHHB", 8, 400, 400, 1), struct.pack(">BHHB", 8, 0, 400, 1))
        self.assertEqual(parse_err(self, zero), "poster.v_corrupt")


class ParseWebp(unittest.TestCase):
    def test_lossless_lossy_and_extended_headers(self):
        lossless = webp(640, 480)
        got = P.parse_image(lossless)
        self.assertEqual((got.mime, got.width, got.height, got.data), ("image/webp", 640, 480, lossless))
        lossy = riff(rchunk(b"VP8 ", vp8_body(800, 600)))
        got = P.parse_image(lossy)
        self.assertEqual((got.width, got.height, got.data), (800, 600, lossy))
        alpha = riff(vp8x(500, 420, 0x10), rchunk(b"ALPH", b"\x00" * 9), rchunk(b"VP8 ", vp8_body(500, 420)))
        got = P.parse_image(alpha)
        self.assertEqual((got.width, got.height, got.data), (500, 420, alpha), "alpha is kept")
        big = P.parse_image(riff(rchunk(b"VP8L", vp8l_bits(4000, 4000))))
        self.assertEqual((big.width, big.height), (4000, 4000))

    def test_exif_xmp_and_unknown_chunks_are_dropped_icc_stays(self):
        icc = rchunk(b"ICCP", b"icc-profile!" * 5)
        dirty = riff(vp8x(500, 420, 0x20 | 0x10 | 0x08 | 0x04), icc, rchunk(b"ALPH", b"\x00" * 9),
                     rchunk(b"VP8 ", vp8_body(500, 420)), rchunk(b"EXIF", b"Exif\x00\x00SECRET-GPS-45N"),
                     rchunk(b"XMP ", b"<x:xmpmeta>SECRET-XMP</x:xmpmeta>"), rchunk(b"JUNK", b"SECRET-JUNK"))
        got = P.parse_image(dirty).data
        for secret in (b"SECRET", b"EXIF", b"XMP ", b"JUNK"):
            self.assertNotIn(secret, got)
        self.assertIn(b"ICCP", got)
        self.assertIn(b"ALPH", got)
        flags = got[20]                                             # RIFF(4) size(4) WEBP(4) VP8X(4) size(4) flags
        self.assertEqual(flags & (0x08 | 0x04), 0, "the EXIF and XMP flags are cleared")
        self.assertEqual(flags & (0x20 | 0x10), 0x30)
        self.assertEqual(struct.unpack("<I", got[4:8])[0] + 8, len(got), "the RIFF size is right")
        self.assertEqual(P.parse_image(got).data, got)

    def test_data_after_the_riff_is_cut_off(self):
        clean = webp()
        for tail in (b"PK\x03\x04" + b"\x00" * 40, b"<script>alert(1)</script>"):
            self.assertEqual(P.parse_image(clean + tail).data, clean)

    def test_animation_is_refused(self):
        frame = rchunk(b"ANMF", b"\x00" * 16 + rchunk(b"VP8L", vp8l_bits(500, 500)))
        self.assertEqual(parse_err(self, riff(vp8x(500, 500, 0x02), rchunk(b"ANIM", b"\x00" * 6), frame)), "poster.v_animated")
        self.assertEqual(parse_err(self, riff(vp8x(500, 500, 0x02), rchunk(b"VP8L", vp8l_bits(500, 500)))), "poster.v_animated")
        self.assertEqual(parse_err(self, riff(rchunk(b"ANIM", b"\x00" * 6), rchunk(b"VP8L", vp8l_bits(500, 500)))), "poster.v_animated")

    def test_truncated_and_damaged_files_are_refused(self):
        good = webp()
        for cut in (len(good) - 1, len(good) - 10, 30, 20, 12):
            self.assertEqual(parse_err(self, good[:cut]), "poster.v_corrupt", cut)
        self.assertEqual(parse_err(self, riff(rchunk(b"VP8L", b"\x2f"))), "poster.v_corrupt")
        self.assertEqual(parse_err(self, riff(rchunk(b"VP8 ", b"\x11" + vp8_body(500, 500)[1:]))), "poster.v_corrupt")   # not a key frame
        self.assertEqual(parse_err(self, riff(rchunk(b"VP8 ", b"\x10\x02\x00\x00\x00\x00" + b"\x00" * 8))), "poster.v_corrupt")   # no start code
        self.assertEqual(parse_err(self, riff(vp8x(500, 500), rchunk(b"VP8L", vp8l_bits(501, 500)))), "poster.v_corrupt")   # canvas differs
        self.assertEqual(parse_err(self, riff(vp8x(500, 500))), "poster.v_corrupt")                                       # no image data
        self.assertEqual(parse_err(self, riff(rchunk(b"VP8L", vp8l_bits(500, 500)), rchunk(b"VP8 ", vp8_body(500, 500)))), "poster.v_corrupt")

    def test_size_limits(self):
        self.assertEqual(parse_err(self, webp(399, 500)), "poster.v_small")
        self.assertEqual(parse_err(self, riff(rchunk(b"VP8 ", vp8_body(500, 399)))), "poster.v_small")
        self.assertEqual(parse_err(self, riff(rchunk(b"VP8 ", vp8_body(4001, 500)))), "poster.v_large")
        self.assertEqual(parse_err(self, webp(500, 4001)), "poster.v_large")
        self.assertEqual(parse_err(self, riff(vp8x(4001, 500), rchunk(b"VP8L", vp8l_bits(4001, 500)))), "poster.v_large")
        self.assertEqual(P.parse_image(webp(4000, 4000)).height, 4000)


class Sniffing(unittest.TestCase):
    def test_only_the_three_formats_pass_and_the_header_is_not_trusted(self):
        svg = b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg" width="500" height="500"><script>alert(1)</script></svg>'
        gif = b"GIF89a" + struct.pack("<HH", 500, 500) + b"\x00" * 30
        for name, data in (("svg", svg), ("gif87", b"GIF87a" + gif[6:]), ("gif89", gif), ("html", b"<!doctype html><html></html>"),
                           ("empty", b""), ("one byte", b"\xff"), ("bmp", b"BM" + b"\x00" * 100), ("riff wave", b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 30),
                           ("zip", b"PK\x03\x04" + b"\x00" * 30), ("pdf", b"%PDF-1.4 " + b"\x00" * 30), ("tiff", b"II*\x00" + b"\x00" * 30),
                           ("jpeg2000", b"\x00\x00\x00\x0cjP  \r\n\x87\n"), ("svg with png name", b"\x89PNG-not-really" + svg)):
            self.assertEqual(parse_err(self, data), "poster.v_type", name)
        self.assertEqual(P.sniff(png()), "image/png")
        self.assertEqual(P.sniff(jpeg()), "image/jpeg")
        self.assertEqual(P.sniff(webp()), "image/webp")

    def test_a_png_with_a_gif_or_svg_after_it_is_still_just_the_png(self):
        out = P.parse_image(png() + b"GIF89a<svg onload=alert(1)>").data
        self.assertEqual(out, png())

    def test_alt_text_cleaning(self):
        self.assertEqual(P.clean_alt("  Public   la\tconcert \n"), "Public la concert")
        self.assertIsNone(P.clean_alt(""))
        self.assertIsNone(P.clean_alt("   "))
        self.assertIsNone(P.clean_alt(None))
        self.assertEqual(P.clean_alt("Afiș: Șezătoarea în Brașov"), "Afiș: Șezătoarea în Brașov")
        self.assertEqual(P.clean_alt("a" * 200), "a" * 200)
        for bad in ("a" * 201, "x\x00y", "x\x1by", "x‮y", "x​y", "﻿x", 5, ["a"], "x\ud800y"):
            with self.assertRaises(api.ApiError, msg=repr(bad)):
                P.clean_alt(bad)


# =============================================================================== the API

class PosterCase(ApiCase):
    def setUp(self):
        super().setUp()
        self.media = os.path.join(self._tmp.name, "media")
        self.app = api.create_app(self.engine, env={"KRONVENUE_ENV": "test", "KRONVENUE_MEDIA_DIR": self.media},
                                  provider=self.provider, outbox_dir=self.outbox, base_url="http://test.local",
                                  limits=self.limits)
        self.key = self.venue()
        self.other = self.venue()

    def up(self, key, event_id, data, ctype="image/png", **headers):
        h = {"X-Venue-Key": key} if key else {}
        h.update(headers)
        return self.req("POST", f"/api/events/{event_id}/images", raw=data, ctype=ctype, headers=h)

    def add(self, ev, data=None, ctype="image/png", key=None, **headers):
        r = self.up(key or self.key, ev["id"], data if data is not None else png(), ctype, **headers)
        self.assertEqual(r.status, 201, r.text)
        return r.json()

    def listing(self, ev, key=None, query=""):
        h = {"X-Venue-Key": key} if key else {}
        return self.req("GET", f"/api/public/events/{ev['id']}/images{query}", headers=h)

    def media_get(self, ev, image, key=None, query="", headers=None):
        h = dict(headers or {})
        if key:
            h["X-Venue-Key"] = key
        return self.req("GET", f"/media/e/{ev['id']}/{image['id']}{query}", headers=h)

    def files(self):
        out = []
        for root, _dirs, names in os.walk(self.media):
            out += [os.path.join(root, n) for n in names]
        return sorted(out)

    def rows(self):
        c = sqlite3.connect(self.engine.db_path)
        try:
            return c.execute("SELECT id, event_id, position, mime, width, height, bytes, alt_ro, alt_en FROM event_images "
                             "ORDER BY event_id, position").fetchall()
        except sqlite3.OperationalError:       # nothing was ever uploaded: the table is created by the first use
            return []
        finally:
            c.close()

    def stored(self, image_id):
        (path,) = [f for f in self.files() if image_id in f]
        with open(path, "rb") as f:
            return f.read()

    def put(self, path, body, key=None):
        return self.req("PUT", path, body=body, headers={"X-Venue-Key": key or self.key})


class Upload(PosterCase):
    def test_a_venue_uploads_to_a_draft_and_to_a_published_event(self):
        for publish in (False, True):
            ev = self.event(self.key, publish=publish)
            before = len(self.files())
            r = self.up(self.key, ev["id"], png(640, 480))
            self.assertEqual(r.status, 201, r.text)
            j = r.json()
            self.assertEqual((j["event_id"], j["position"], j["poster"], j["mime"], j["width"], j["height"]),
                             (ev["id"], 1, True, "image/png", 640, 480))
            self.assertRegex(j["id"], r"^[0-9a-f]{32}$")
            self.assertEqual(j["url"], f"/media/e/{ev['id']}/{j['id']}")
            self.assertEqual(j["bytes"], len(png(640, 480)))
            self.assertEqual(j["alt"], {"ro": None, "en": None})
            self.assertEqual(len(self.files()), before + 1)
            self.assertEqual(r.headers["cache-control"], "no-store")

    def test_the_file_name_is_the_random_id_never_the_clients(self):
        ev = self.event(self.key)
        r = self.up(self.key, ev["id"], png(), **{"Content-Disposition": 'attachment; filename="../../evil.php.png"',
                                                  "X-File-Name": "evil.png", "X-Filename": "../../etc/passwd"})
        j = r.json()
        (path,) = self.files()
        rel = os.path.relpath(path, self.media).replace("\\", "/")
        self.assertEqual(rel, f"{j['id'][:2]}/{j['id']}.png")
        self.assertNotIn("evil", rel)
        with open(path, "rb") as f:
            self.assertEqual(f.read(), png())
        self.assertEqual(os.listdir(self.media), [j["id"][:2]])

    def test_the_key_is_needed_and_the_event_must_exist(self):
        ev = self.event(self.key)
        self.assertEqual(self.up(None, ev["id"], png()).status, 401)
        self.assertEqual(self.up("not-a-key", ev["id"], png()).status, 401)
        self.assertEqual(self.up(self.key, "no-such-event", png()).status, 404)
        self.assertEqual(self.up(self.key, "../etc", png()).status, 404)
        self.assertEqual(self.files(), [])
        self.assertEqual(self.rows(), [])

    def test_content_type_must_be_one_of_the_three(self):
        ev = self.event(self.key)
        for ctype in ("image/gif", "image/svg+xml", "text/html", "application/octet-stream", "application/json", "image/jpg", "image/avif", ""):
            r = self.up(self.key, ev["id"], png(), ctype or None)
            self.assertEqual(r.status, 415, ctype)
            self.assertEqual(r.json()["error"], "unsupported_media_type")
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/images", raw=png(), headers={"X-Venue-Key": self.key}).status, 415)
        self.assertEqual(self.up(self.key, ev["id"], png(), "IMAGE/PNG; charset=binary").status, 201)

    def test_the_bytes_decide_not_the_header(self):
        ev = self.event(self.key)
        svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="500" height="500"><script>alert(1)</script></svg>'
        gif = b"GIF89a" + struct.pack("<HH", 500, 500) + b"\x00" * 30
        for name, data in (("svg", svg), ("gif", gif), ("html", b"<html><script>alert(1)</script></html>"), ("empty-ish", b"\x00" * 10)):
            for ctype in ("image/png", "image/jpeg", "image/webp"):
                r = self.up(self.key, ev["id"], data, ctype)
                self.assertEqual((r.status, r.json()["error"]), (400, "bad_image"), (name, ctype))
        self.assertEqual(self.up(self.key, ev["id"], b"", "image/png").status, 400)
        # a real PNG that claims to be a JPEG (or the other way round) is refused as inconsistent
        for data, ctype in ((png(), "image/jpeg"), (jpeg(), "image/png"), (webp(), "image/png"), (png(), "image/webp")):
            r = self.up(self.key, ev["id"], data, ctype)
            self.assertEqual((r.status, r.json()["message"]), (400, i18n.RO["poster.v_mismatch"]), ctype)
        self.assertEqual(self.files(), [])
        self.assertEqual(self.rows(), [])

    def test_every_format_is_accepted_and_served_with_its_own_type(self):
        ev = self.event(self.key)
        for data, mime, ext in ((png(), "image/png", "png"), (jpeg(), "image/jpeg", "jpg"), (webp(), "image/webp", "webp")):
            j = self.add(ev, data, mime)
            self.assertEqual(j["mime"], mime)
            got = self.media_get(ev, j, key=self.key)
            self.assertEqual((got.status, got.headers["content-type"]), (200, mime))
            self.assertEqual(got.body, data)
            self.assertTrue(any(f.endswith(f"{j['id']}.{ext}") for f in self.files()))

    def test_the_body_limit_is_two_mib_for_this_route_only(self):
        ev = self.event(self.key)
        clean = png()
        exactly = clean + b"\x00" * (P.MAX_BYTES - len(clean))
        self.assertEqual(len(exactly), 2 * 1024 * 1024)
        r = self.up(self.key, ev["id"], exactly)
        self.assertEqual(r.status, 201, r.text)
        self.assertEqual(r.json()["bytes"], len(clean), "the padding after the image was cut off")
        over = clean + b"\x00" * (P.MAX_BYTES - len(clean) + 1)
        r = self.up(self.key, ev["id"], over)
        self.assertEqual((r.status, r.json()["error"]), (413, "too_large"))
        self.assertIn("2 MiB", r.json()["message"])
        self.assertEqual(self.up(self.key, ev["id"], b"x" * (20 * 1024 * 1024)).status, 413)
        self.assertEqual(len(self.files()), 1)
        # the rest of the API still stops at 64 KiB
        self.assertEqual(api.MAX_BODY, 64 * 1024)
        pad = b'{"owner_email":"a@example.ro","x":"' + b"a" * (api.MAX_BODY + 10) + b'"}'
        self.assertEqual(self.req("POST", "/api/venues", raw=pad, ctype="application/json").status, 413)
        self.assertGreater(len(pad), api.MAX_BODY)
        self.assertLess(len(pad), P.MAX_BYTES)
        self.assertEqual(self.req("PUT", "/api/venues/me/profile", raw=b"{" + b" " * (70 * 1024) + b"}", ctype="application/json",
                                  headers={"X-Venue-Key": self.key}).status, 413)
        alt = self.put(f"/api/events/{ev['id']}/images/{'0' * 32}", {"alt_ro": "x" * 70000})
        self.assertEqual(alt.status, 413, "alt text updates are JSON calls with the normal limit")

    def test_size_limits_in_pixels(self):
        ev = self.event(self.key)
        for data, ctype, key in ((png(399, 400), "image/png", "poster.v_small"), (jpeg(400, 399), "image/jpeg", "poster.v_small"),
                                 (webp(500, 399), "image/webp", "poster.v_small"), (png(4001, 500, raw_size=1), "image/png", "poster.v_large"),
                                 (jpeg(500, 4001, entropy=b"\x00"), "image/jpeg", "poster.v_large")):
            r = self.up(self.key, ev["id"], data, ctype)
            self.assertEqual((r.status, r.json()["error"]), (400, "bad_image"))
            self.assertEqual(r.json()["message"].split("(")[0], i18n.RO[key].split("(")[0], key)
        r = self.up(self.key, ev["id"], png(300, 200), "image/png", **{"Accept-Language": "en"})
        self.assertEqual(r.json()["message"], "The image is too small (300 × 200 px). Each side must be at least 400 px.")
        self.assertEqual(self.add(ev, png(400, 400))["width"], 400)
        self.assertEqual(self.add(ev, png(4000, 500))["width"], 4000)
        self.assertEqual(self.add(ev, webp(500, 4000), "image/webp")["height"], 4000)

    def test_truncated_animated_and_polyglot_uploads(self):
        ev = self.event(self.key)
        for name, data, ctype, err in (
                ("truncated png", png()[:-30], "image/png", "poster.v_corrupt"),
                ("truncated jpeg", jpeg()[:-100], "image/jpeg", "poster.v_corrupt"),
                ("truncated webp", webp()[:-5], "image/webp", "poster.v_corrupt"),
                ("apng", png(anim=True), "image/png", "poster.v_animated"),
                ("animated webp", riff(vp8x(500, 500, 0x02), rchunk(b"VP8L", vp8l_bits(500, 500))), "image/webp", "poster.v_animated")):
            r = self.up(self.key, ev["id"], data, ctype)
            self.assertEqual(r.status, 400, name)
            self.assertEqual(r.json()["message"], i18n.RO[err], name)
        self.assertEqual(self.files(), [])
        for name, data, ctype in (("png+zip", png() + b"PK\x03\x04" + b"\x00" * 99 + b"<script>alert(1)</script>", "image/png"),
                                  ("jpeg+zip", jpeg(trailing=b"PK\x03\x04<?php system($_GET[0]); ?>"), "image/jpeg"),
                                  ("webp+html", webp() + b"<html><script>alert(1)</script>", "image/webp")):
            j = self.add(ev, data, ctype)
            with open([f for f in self.files() if j["id"] in f][0], "rb") as f:
                stored = f.read()
            for bad in (b"PK\x03\x04", b"<script", b"<?php", b"<html"):
                self.assertNotIn(bad, stored, name)
            self.assertEqual(j["bytes"], len(stored))
            self.assertLess(len(stored), len(data), name)

    def test_gps_never_reaches_the_disk(self):
        ev = self.event(self.key)
        gps = b"GPS-45.6427N-25.5887E-SECRET"
        j = self.add(ev, jpeg(w=800, h=600, app=exif(orientation=6, secret=gps)), "image/jpeg")
        self.assertEqual((j["width"], j["height"]), (600, 800), "the displayed size: the photo is turned by its orientation")
        stored = self.media_get(ev, j, key=self.key).body
        self.assertNotIn(b"GPS", stored)
        self.assertNotIn(b"SECRET", stored)
        self.assertEqual(stored, self.stored(j["id"]))

    def test_alt_text_headers(self):
        ev = self.event(self.key)
        r = self.up(self.key, ev["id"], png(), **{"X-Alt-Ro": "Afi%C8%99ul%20concertului%20%E2%80%93%20Bra%C8%99ov", "X-Alt-En": "Concert%20poster"})
        self.assertEqual(r.status, 201, r.text)
        self.assertEqual(r.json()["alt"], {"ro": "Afișul concertului – Brașov", "en": "Concert poster"})
        r = self.up(self.key, ev["id"], png(), **{"X-Alt-En": "Only%20English"})
        self.assertEqual(r.json()["alt"], {"ro": None, "en": "Only English"})
        r = self.up(self.key, ev["id"], png(), **{"X-Alt-Ro": "line%0D%0Abreak%20%20and%09tab"})
        self.assertEqual(r.json()["alt"]["ro"], "line break and tab", "line breaks and tabs become single spaces")
        n = len(self.rows())
        for bad in ("%FF%FE", "a%00b", "%E2%80%AEevil", "%E2%80%8Bzero", "a" * 201, "%C3%28"):
            r = self.up(self.key, ev["id"], png(), **{"X-Alt-Ro": bad})
            self.assertEqual((r.status, r.json()["message"]), (400, i18n.RO["poster.v_alt"].format(n=200)), bad)
        self.assertEqual(len(self.rows()), n, "a refused alt text stores nothing")

    def test_at_most_six_images_and_a_free_slot_after_a_delete(self):
        ev = self.event(self.key)
        added = [self.add(ev, png(400 + i, 400)) for i in range(6)]
        self.assertEqual([a["position"] for a in added], [1, 2, 3, 4, 5, 6])
        self.assertEqual([a["poster"] for a in added], [True] + [False] * 5)
        files = self.files()
        r = self.up(self.key, ev["id"], png(500, 500))
        self.assertEqual((r.status, r.json()["error"]), (409, "image_limit"))
        self.assertIn("6", r.json()["message"])
        self.assertEqual(self.files(), files, "the refused image left no file behind")
        self.assertEqual(len(self.rows()), 6)
        other_ev = self.event(self.key)
        self.assertEqual(self.up(self.key, other_ev["id"], png()).status, 201, "the limit is per event")
        gone = self.req("DELETE", f"/api/events/{ev['id']}/images/{added[2]['id']}", headers={"X-Venue-Key": self.key})
        self.assertEqual(gone.status, 200)
        self.assertEqual(self.add(ev, png(450, 450))["position"], 6)

    def test_parallel_uploads_never_exceed_six(self):
        ev = self.event(self.key)

        def go(i):
            return self.up(self.key, ev["id"], png(400 + i, 400)).status

        with ThreadPoolExecutor(8) as pool:
            codes = list(pool.map(go, range(10)))
        self.assertEqual(sorted(codes), [201] * 6 + [409] * 4)
        self.assertEqual(sorted(r[2] for r in self.rows()), [1, 2, 3, 4, 5, 6])
        self.assertEqual(len(self.files()), 6, "the four refused uploads removed their files")

    def test_a_cancelled_event_takes_no_images(self):
        ev = self.event(self.key)
        c = sqlite3.connect(self.engine.db_path)
        c.execute("UPDATE events SET status = 'cancelled' WHERE id = ?", (ev["id"],))
        c.commit()
        c.close()
        r = self.up(self.key, ev["id"], png())
        self.assertEqual((r.status, r.json()["error"]), (409, "not_active"))

    def test_upload_rate_limit_is_per_venue(self):
        ev = self.event(self.key)
        self.app.ext_posters.rl["upload"] = api.RateLimiter(3, 3600)
        codes = [self.up(self.key, ev["id"], b"nope").status for _ in range(5)]
        self.assertEqual(codes, [400, 400, 400, 429, 429])


class Manage(PosterCase):
    def three(self, **kw):
        ev = self.event(self.key, **kw)
        return ev, [self.add(ev, png(400 + i, 400 + i)) for i in range(3)]

    def ids(self, ev, key=None):
        return [i["id"] for i in self.listing(ev, key or self.key).json()["images"]]

    def test_order_decides_the_poster(self):
        ev, (a, b, c) = self.three()
        self.assertEqual(self.ids(ev), [a["id"], b["id"], c["id"]])
        r = self.put(f"/api/events/{ev['id']}/images/order", {"order": [c["id"], a["id"], b["id"]]})
        self.assertEqual(r.status, 200, r.text)
        out = r.json()["images"]
        self.assertEqual([i["id"] for i in out], [c["id"], a["id"], b["id"]])
        self.assertEqual([i["position"] for i in out], [1, 2, 3])
        self.assertEqual([i["poster"] for i in out], [True, False, False])
        self.assertEqual(self.ids(ev), [c["id"], a["id"], b["id"]])
        r = self.req("PUT", f"/api/events/{ev['id']}/images/order", body=[b["id"], c["id"], a["id"]], headers={"X-Venue-Key": self.key})
        self.assertEqual(r.status, 200, "a bare JSON list is accepted too")
        self.assertEqual(self.ids(ev), [b["id"], c["id"], a["id"]])
        self.assertEqual(sorted(r[2] for r in self.rows()), [1, 2, 3])

    def test_a_bad_order_changes_nothing(self):
        ev, (a, b, c) = self.three()
        foreign = self.add(self.event(self.key), png())
        for name, body in (("missing one", {"order": [a["id"], b["id"]]}), ("one too many", {"order": [a["id"], b["id"], c["id"], foreign["id"]]}),
                           ("duplicate", {"order": [a["id"], a["id"], b["id"]]}), ("another event's image", {"order": [a["id"], b["id"], foreign["id"]]}),
                           ("not hex", {"order": [a["id"], b["id"], "../" + "0" * 29]}), ("upper case", {"order": [a["id"].upper(), b["id"], c["id"]]}),
                           ("numbers", {"order": [1, 2, 3]}), ("not a list", {"order": a["id"]}), ("empty", {"order": []}), ("no key", {}),
                           ("null", {"order": None})):
            r = self.put(f"/api/events/{ev['id']}/images/order", body)
            self.assertEqual((r.status, r.json()["message"]), (400, i18n.RO["poster.v_order"]), name)
        self.assertEqual(self.ids(ev), [a["id"], b["id"], c["id"]])
        r = self.req("PUT", f"/api/events/{ev['id']}/images/order", raw=b"{nope", ctype="application/json", headers={"X-Venue-Key": self.key})
        self.assertEqual((r.status, r.json()["error"]), (400, "bad_json"))
        r = self.req("PUT", f"/api/events/{ev['id']}/images/order", raw=b"[]", ctype="text/plain", headers={"X-Venue-Key": self.key})
        self.assertEqual(r.status, 415)

    def test_alt_texts_can_be_set_changed_and_cleared(self):
        ev, (a, b, c) = self.three()
        path = f"/api/events/{ev['id']}/images/{a['id']}"
        r = self.put(path, {"alt_ro": "  Trupa   pe scenă ", "alt_en": "The band on stage"})
        self.assertEqual((r.status, r.json()["alt"]), (200, {"ro": "Trupa pe scenă", "en": "The band on stage"}))
        r = self.put(path, {"alt_ro": ""})
        self.assertEqual(r.json()["alt"], {"ro": None, "en": "The band on stage"}, "an omitted key keeps its value")
        r = self.put(path, {"alt": {"en": None, "ro": "Din nou"}})
        self.assertEqual(r.json()["alt"], {"ro": "Din nou", "en": None})
        self.assertEqual(self.put(f"/api/events/{ev['id']}/images/{b['id']}", {"alt_ro": "x"}).json()["alt"]["ro"], "x")
        self.assertEqual(self.listing(ev, self.key).json()["images"][0]["alt"]["ro"], "Din nou")
        for body in ({}, {"alt_ro": 5}, {"alt_en": ["a"]}, {"alt_ro": "a" * 201}, {"alt_ro": "a\x00"}, {"nope": "x"}, {"alt": {"fr": "x"}},
                     {"alt": "x"}, {"url": "/x"}, {"id": "x"}):
            r = self.put(path, body)
            self.assertEqual(r.status, 400, body)
        self.assertEqual(self.put(path, ["a"]).status, 400)
        self.assertEqual(self.put(f"/api/events/{ev['id']}/images/{'0' * 32}", {"alt_ro": "x"}).status, 404)

    def test_delete_removes_the_row_and_the_file_and_closes_the_gap(self):
        ev, (a, b, c) = self.three()
        by_id = {f: os.path.basename(f) for f in self.files()}
        self.assertEqual(len(by_id), 3)
        r = self.req("DELETE", f"/api/events/{ev['id']}/images/{a['id']}", headers={"X-Venue-Key": self.key})
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual(r.json()["deleted"], a["id"])
        self.assertEqual([i["id"] for i in r.json()["images"]], [b["id"], c["id"]])
        self.assertEqual([i["position"] for i in r.json()["images"]], [1, 2])
        self.assertTrue(r.json()["images"][0]["poster"], "the next image became the poster")
        left = [os.path.basename(f) for f in self.files()]
        self.assertEqual(len(left), 2)
        self.assertFalse(any(n.startswith(a["id"]) for n in left), "the file is gone from the disk")
        self.assertEqual(self.media_get(ev, a, key=self.key).status, 404)
        self.assertEqual(self.req("GET", f"/media/e/{ev['id']}/{a['id']}").status, 404)
        self.assertEqual(self.req("DELETE", f"/api/events/{ev['id']}/images/{a['id']}", headers={"X-Venue-Key": self.key}).status, 404)
        self.assertEqual([r[2] for r in self.rows()], [1, 2])
        for img in (b, c):
            self.req("DELETE", f"/api/events/{ev['id']}/images/{img['id']}", headers={"X-Venue-Key": self.key})
        self.assertEqual(self.files(), [])
        self.assertEqual(self.listing(ev, self.key).json()["images"], [])

    def test_a_delete_still_works_when_the_file_is_already_gone(self):
        ev, (a, _b, _c) = self.three()
        for f in self.files():
            if a["id"] in f:
                os.remove(f)
        self.assertEqual(self.req("DELETE", f"/api/events/{ev['id']}/images/{a['id']}", headers={"X-Venue-Key": self.key}).status, 200)

    def test_images_go_with_the_right_event(self):
        ev, (a, _b, _c) = self.three()
        other = self.event(self.key)
        self.assertEqual(self.req("DELETE", f"/api/events/{other['id']}/images/{a['id']}", headers={"X-Venue-Key": self.key}).status, 404)
        self.assertEqual(self.put(f"/api/events/{other['id']}/images/{a['id']}", {"alt_ro": "x"}).status, 404)
        self.assertEqual(self.req("GET", f"/media/e/{other['id']}/{a['id']}", headers={"X-Venue-Key": self.key}).status, 404)
        self.assertEqual(len(self.ids(ev)), 3)

    def test_the_list_describes_limits_and_urls(self):
        ev, (a, _b, _c) = self.three()
        j = self.listing(ev).json()
        self.assertEqual(j["event_id"], ev["id"])
        self.assertEqual(j["limits"], {"max_images": 6, "min_side": 400, "max_side": 4000, "max_bytes": 2097152,
                                       "types": ["image/jpeg", "image/png", "image/webp"]})
        self.assertEqual(j["images"][0]["url"], f"/media/e/{ev['id']}/{a['id']}")
        self.assertEqual(self.listing(self.event(self.key)).json()["images"], [])


class Ownership(PosterCase):
    """Venue B can neither change nor, for hidden events, see anything of venue A."""

    def test_another_venue_cannot_touch_the_images_of_an_event(self):
        ev = self.event(self.key)
        a = self.add(ev, png(400, 400))
        b = self.add(ev, png(401, 400))
        before_rows, before_files = self.rows(), self.files()
        k = self.other
        H = {"X-Venue-Key": k}
        self.assertEqual(self.up(k, ev["id"], png(450, 450)).status, 404)
        self.assertEqual(self.req("DELETE", f"/api/events/{ev['id']}/images/{a['id']}", headers=H).status, 404)
        self.assertEqual(self.put(f"/api/events/{ev['id']}/images/{a['id']}", {"alt_ro": "hijacked"}, key=k).status, 404)
        self.assertEqual(self.put(f"/api/events/{ev['id']}/images/order", {"order": [b["id"], a["id"]]}, key=k).status, 404)
        self.assertEqual(self.rows(), before_rows)
        self.assertEqual(self.files(), before_files)
        # the same answer as for an event that does not exist: nothing tells B that the event is there
        ghost = self.up(k, "0" * 8 + "-dead-beef", png(450, 450))
        self.assertEqual(self.up(k, ev["id"], png(450, 450)).text, ghost.text)

    def test_another_venue_sees_a_draft_event_no_better_than_the_public(self):
        draft = self.event(self.key, publish=False)
        img = self.add(draft, png())
        for k in (None, self.other, "wrong-key"):
            self.assertEqual(self.listing(draft, k).status, 404, k)
            self.assertEqual(self.media_get(draft, img, key=k).status, 404, k)
        self.assertEqual(self.listing(draft, self.key).status, 200)
        self.assertEqual(self.media_get(draft, img, key=self.key).status, 200)

    def test_another_venue_sees_the_public_images_of_a_published_event(self):
        ev = self.event(self.key)
        img = self.add(ev, png())
        self.assertEqual(self.listing(ev, self.other).status, 200)
        self.assertEqual(self.media_get(ev, img, key=self.other).status, 200)
        self.assertEqual(self.media_get(ev, img, key="wrong-key").status, 200, "a stale key never breaks a public image")

    def test_another_venue_cannot_read_private_images_with_its_own_key(self):
        ev = self.event(self.key, vis="private")
        img = self.add(ev, png())
        self.assertEqual(self.listing(ev, self.other).status, 404)
        self.assertEqual(self.media_get(ev, img, key=self.other).status, 404)
        self.assertEqual(self.media_get(ev, img, key=self.key).status, 200)

    def test_a_wrong_key_is_counted_against_the_ip(self):
        ev = self.event(self.key)
        img = self.add(ev, png())
        codes = [self.media_get(ev, img, key=f"bad-{i}").status for i in range(30)]
        self.assertEqual(codes[0], 200)
        self.assertEqual(codes[-1], 429, "after 20 wrong keys the address is rate limited, like everywhere else")


class Visibility(PosterCase):
    def setUp(self):
        super().setUp()
        self.pub = self.event(self.key)
        self.draft = self.event(self.key, publish=False)
        self.priv = self.event(self.key, vis="private")
        self.imgs = {n: self.add(ev, png(400 + k, 400)) for k, (n, ev) in enumerate((("pub", self.pub), ("draft", self.draft), ("priv", self.priv)))}
        self.token = self.priv["invite_token"]
        self.assertTrue(self.token)
        self.evs = {"pub": self.pub, "draft": self.draft, "priv": self.priv}

    def get(self, name, **kw):
        return self.media_get(self.evs[name], self.imgs[name], **kw)

    def test_public_images_are_for_everybody(self):
        r = self.get("pub")
        self.assertEqual((r.status, r.body), (200, png(400, 400)))
        self.assertEqual(self.listing(self.pub).status, 200)

    def test_draft_images_are_for_the_owner_only(self):
        self.assertEqual(self.get("draft").status, 404)
        self.assertEqual(self.get("draft", query=f"?t={self.token}").status, 404)
        self.assertEqual(self.get("draft", key=self.key).status, 200)
        self.assertEqual(self.listing(self.draft).status, 404)
        self.assertEqual(self.listing(self.draft, query="?invite=x").status, 404)
        self.assertEqual(self.listing(self.draft, self.key).json()["images"][0]["id"], self.imgs["draft"]["id"])

    def test_private_images_need_the_invite_token_or_the_owner_key(self):
        self.assertEqual(self.get("priv").status, 404, "no token")
        self.assertEqual(self.get("priv", query="?t=").status, 404, "empty token")
        for wrong in ("wrong", self.token[:-1] + ("A" if self.token[-1] != "A" else "B"), self.token.upper(), "x" * 200, self.token + "x"):
            self.assertEqual(self.get("priv", query=f"?t={wrong}").status, 404, wrong)
        self.assertEqual(self.get("priv", query=f"?invite={self.token}").status, 404, "only `t` is the image parameter")
        ok = self.get("priv", query=f"?t={self.token}")
        self.assertEqual((ok.status, ok.body), (200, png(402, 400)))
        self.assertEqual(self.get("priv", key=self.key).status, 200)
        self.assertEqual(self.get("priv", headers={"X-Invite-Token": self.token}).status, 404)

    def test_the_invite_token_of_another_event_does_not_open_this_one(self):
        other = self.event(self.key, vis="private")
        self.assertEqual(self.get("priv", query=f"?t={other['invite_token']}").status, 404)

    def test_private_and_draft_lists_are_closed_even_with_the_invite(self):
        self.assertEqual(self.listing(self.priv).status, 404)
        self.assertEqual(self.listing(self.priv, query=f"?invite={self.token}").status, 404)
        self.assertEqual(self.listing(self.priv, query=f"?t={self.token}").status, 404)
        r = self.req("GET", f"/api/public/events/{self.priv['id']}/images", headers={"X-Invite-Token": self.token})
        self.assertEqual(r.status, 404)
        self.assertEqual(self.listing(self.priv, self.key).status, 200)

    def test_every_refusal_looks_the_same_and_tells_nothing(self):
        ev, img = self.evs["priv"], self.imgs["priv"]
        answers = {
            "unknown image": self.req("GET", f"/media/e/{ev['id']}/{'0' * 32}"),
            "unknown event": self.req("GET", f"/media/e/no-such-event/{img['id']}"),
            "no token": self.media_get(ev, img),
            "wrong token": self.media_get(ev, img, query="?t=nope"),
            "draft": self.get("draft"),
            "other event's image id": self.req("GET", f"/media/e/{self.pub['id']}/{img['id']}"),
        }
        shapes = {(r.status, r.text, r.headers.get("content-type"), r.headers.get("cache-control"), r.headers.get("etag"))
                  for r in answers.values()}
        self.assertEqual(len(shapes), 1, {k: (r.status, len(r.body)) for k, r in answers.items()})
        self.assertEqual(next(iter(shapes))[0], 404)
        for r in answers.values():
            self.assertNotIn(self.token, r.text)
            self.assertNotIn(img["id"], r.text)

    def test_wrong_tokens_are_rate_limited(self):
        codes = [self.get("priv", query=f"?t=guess{i}").status for i in range(15)]
        self.assertEqual(codes[0], 404)
        self.assertEqual(codes[-1], 429)
        self.assertEqual(self.get("pub").status, 200, "public images do not care")

    def test_path_tricks_find_nothing(self):
        ev, img = self.pub, self.imgs["pub"]
        for path in (f"/media/e/{ev['id']}/..%2f{img['id']}", f"/media/e/../{ev['id']}/{img['id']}", f"/media/e/{ev['id']}/../{img['id']}",
                     f"/media/e/{ev['id']}/{img['id']}/", f"/media/e/{ev['id']}/{img['id']}.png", f"/media/e/{ev['id']}/{img['id']}%00",
                     f"/media/e/{ev['id']}/{img['id'].upper()}", f"/media/e/{ev['id']}/{img['id'][:31]}", f"/media/e/{ev['id']}/{img['id']}0",
                     f"/media/e/{ev['id']}/..", f"/media/e/{ev['id']}/.", f"/media/e/{ev['id']}//{img['id']}", f"/media/e//{img['id']}",
                     f"/media/e/{ev['id']}\\{img['id']}", f"/media/e/%2e%2e/{img['id']}", f"/media/../kronvenue/api.py",
                     f"/media/e/{ev['id']}/{img['id'][:2]}/{img['id']}", "/media/", "/media/e/",
                     f"/media/e/{'a' * 65}/{img['id']}", f"/media/e/{ev['id']}/{'g' * 32}"):
            r = self.req("GET", path)
            self.assertIn(r.status, (404, 301), path)
            self.assertNotEqual(r.body[:4], b"\x89PNG", path)
        # the id in the API routes too
        for bad in ("../" + "0" * 29, "..%2f", ".." + "0" * 30, "0" * 31, "0" * 33, "G" * 32, img["id"].upper(), "a/b", "%00" + "0" * 29):
            for method in ("DELETE", "PUT"):
                r = self.req(method, f"/api/events/{ev['id']}/images/{bad}", body={"alt_ro": "x"}, headers={"X-Venue-Key": self.key})
                self.assertIn(r.status, (404, 405), (method, bad))
        self.assertEqual(self.req("POST", f"/api/events/..%2f{ev['id']}/images", raw=png(), ctype="image/png", headers={"X-Venue-Key": self.key}).status, 404)
        self.assertEqual(len(self.rows()), 3)
        self.assertEqual(len(self.files()), 3)

    def test_the_database_refuses_a_type_that_is_not_an_image(self):
        c = sqlite3.connect(self.engine.db_path)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                c.execute("UPDATE event_images SET mime = 'text/html' WHERE id = ?", (self.imgs["pub"]["id"],))
            with self.assertRaises(sqlite3.IntegrityError):    # one position per event, so a second poster cannot exist
                c.execute("UPDATE event_images SET position = 2 WHERE id = ?", (self.imgs["pub"]["id"],))
                c.execute("INSERT INTO event_images VALUES ('%s', ?, 2, 'image/png', 400, 400, 1, NULL, NULL, 'x')" % ("a" * 32), (self.pub["id"],))
        finally:
            c.close()
        r = self.get("pub")
        self.assertEqual((r.status, r.headers["content-type"]), (200, "image/png"))


class Serving(PosterCase):
    def setUp(self):
        super().setUp()
        self.ev = self.event(self.key)
        self.img = self.add(self.ev, png(500, 400))

    def test_headers_of_a_public_image(self):
        r = self.media_get(self.ev, self.img)
        h = r.headers
        self.assertEqual(r.status, 200)
        self.assertEqual(h["content-type"], "image/png")
        self.assertEqual(h["x-content-type-options"], "nosniff")
        self.assertEqual(h["content-security-policy"], "default-src 'none'; sandbox")
        self.assertEqual(h["cache-control"], "public, max-age=31536000, immutable")
        self.assertEqual(h["etag"], f'"{self.img["id"]}"')
        self.assertEqual(h["content-length"], str(len(png(500, 400))))
        self.assertEqual(h["referrer-policy"], "no-referrer")
        self.assertNotIn("set-cookie", h)
        self.assertNotIn("x-robots-tag", h)
        self.assertNotIn("content-range", h)
        self.assertNotIn("accept-ranges", h)

    def test_the_url_has_no_extension_and_the_type_comes_from_the_stored_mime(self):
        j = self.add(self.ev, jpeg(), "image/jpeg")
        self.assertNotIn(".", j["url"].rsplit("/", 1)[1])
        r = self.media_get(self.ev, j)
        self.assertEqual(r.headers["content-type"], "image/jpeg")
        r = self.req("GET", j["url"] + ".png")
        self.assertEqual(r.status, 404)

    def test_etag_gives_304_to_anyone_who_may_see_the_image(self):
        etag = f'"{self.img["id"]}"'
        r = self.media_get(self.ev, self.img, headers={"If-None-Match": etag})
        self.assertEqual((r.status, r.body), (304, b""))
        self.assertEqual(r.headers["etag"], etag)
        self.assertEqual(r.headers["cache-control"], "public, max-age=31536000, immutable")
        for ok in (f"W/{etag}", f'"x", {etag}', "*"):
            self.assertEqual(self.media_get(self.ev, self.img, headers={"If-None-Match": ok}).status, 304, ok)
        self.assertEqual(self.media_get(self.ev, self.img, headers={"If-None-Match": '"other"'}).status, 200)

    def test_a_304_never_reveals_a_hidden_image(self):
        priv = self.event(self.key, vis="private")
        draft = self.event(self.key, publish=False)
        for ev in (priv, draft):
            img = self.add(ev, png())
            r = self.media_get(ev, img, headers={"If-None-Match": f'"{img["id"]}"'})
            self.assertEqual(r.status, 404)

    def test_head_works_and_sends_no_body(self):
        r = self.req("HEAD", self.img["url"])
        self.assertEqual((r.status, r.body, r.headers["content-type"]), (200, b"", "image/png"))
        self.assertEqual(r.headers["content-length"], str(len(png(500, 400))))
        self.assertEqual(self.req("HEAD", f"/media/e/{self.ev['id']}/{'0' * 32}").status, 404)

    def test_other_methods_are_refused(self):
        for method in ("POST", "PUT", "DELETE"):
            self.assertEqual(self.req(method, self.img["url"], headers={"X-Venue-Key": self.key}).status, 405, method)

    def test_hidden_images_are_private_and_not_indexed(self):
        priv = self.event(self.key, vis="private")
        img = self.add(priv, png())
        r = self.media_get(priv, img, query=f"?t={priv['invite_token']}")
        self.assertEqual(r.status, 200)
        self.assertEqual(r.headers["cache-control"], "private, max-age=31536000, immutable")
        self.assertEqual(r.headers["x-robots-tag"], "noindex, nofollow")
        self.assertEqual(r.headers["content-security-policy"], "default-src 'none'; sandbox")
        self.assertEqual(r.headers["x-content-type-options"], "nosniff")
        draft = self.event(self.key, publish=False)
        img = self.add(draft, png())
        r = self.media_get(draft, img, key=self.key)
        self.assertTrue(r.headers["cache-control"].startswith("private"))
        self.assertEqual(self.media_get(self.ev, self.img, key=self.key).headers["cache-control"].split(",")[0], "public")

    def test_404_is_the_normal_error_page_with_the_normal_policy(self):
        r = self.req("GET", f"/media/e/{self.ev['id']}/{'0' * 32}")
        self.assertEqual(r.status, 404)
        self.assertIn("default-src 'self'", r.headers["content-security-policy"])
        self.assertEqual(r.headers["cache-control"], "no-store")

    def test_other_pages_keep_their_own_policy(self):
        for path in ("/", "/dashboard", f"/e/{self.ev['id']}", "/api/public/events", "/static/app.css"):
            r = self.req("GET", path)
            self.assertIn("script-src 'self'", r.headers["content-security-policy"], path)
            self.assertIn("img-src 'self'", r.headers["content-security-policy"], path)

    def test_a_missing_file_is_a_plain_404(self):
        for f in self.files():
            os.remove(f)
        with self.assertLogs("kronvenue.posters", level="ERROR"):
            r = self.media_get(self.ev, self.img)
        self.assertEqual(r.status, 404)
        self.assertNotIn(self.media, r.text)

    def test_media_requests_do_not_trigger_the_hold_sweep(self):
        calls = []
        self.app.engine.expire_holds = lambda: calls.append(1) or 0
        self.app._last_sweep = None
        self.media_get(self.ev, self.img)
        self.assertEqual(calls, [])
        self.req("GET", "/healthz")
        self.assertEqual(calls, [1])


class Pages(PosterCase):
    def page(self, ev, query="", headers=None):
        return self.req("GET", f"/e/{ev['id']}{query}", headers=headers or {})

    def img_tags(self, text):
        return re.findall(r"<img [^>]*>", text)

    def scripts(self, text):
        return re.findall(r'<script src="([^"]+)"', text)

    def test_an_event_without_images_renders_as_before(self):
        ev = self.event(self.key)
        text = self.page(ev).text
        self.assertEqual(text.count("<script"), len(self.scripts(text)), "no inline scripts")
        self.assertNotIn("/static/gallery.js", self.scripts(text), "an event without images loads no extra script")
        self.assertNotIn("gallery.js", text)
        self.assertNotIn('class="media"', text)
        self.assertNotIn("og:image", text)
        self.assertNotIn("<img", text)
        self.assertIn('<article class="event" id="event"', text)

    def test_the_poster_is_at_the_top_with_a_reserved_box(self):
        ev = self.event(self.key, title="Concert de vară")
        plain_scripts = self.scripts(self.page(self.event(self.key)).text)
        a = self.add(ev, png(800, 1200))
        b = self.add(ev, png(1200, 800))
        c = self.add(ev, png(600, 600))
        text = self.page(ev).text
        self.assertLess(text.index('class="media"'), text.index("<h1>"))
        tags = self.img_tags(text)
        self.assertEqual(len(tags), 3)
        poster = tags[0]
        for part in (f'src="/media/e/{ev["id"]}/{a["id"]}"', 'width="800"', 'height="1200"', 'loading="eager"', 'decoding="async"', "alt="):
            self.assertIn(part, poster)
        self.assertIn("poster-tall", text)
        for tag, img in zip(tags[1:], (b, c)):
            self.assertIn(f'src="/media/e/{ev["id"]}/{img["id"]}"', tag)
            self.assertIn('loading="lazy"', tag)
            self.assertIn('decoding="async"', tag)
            self.assertRegex(tag, r'width="\d+" height="\d+"')
        self.assertEqual(self.scripts(text), plain_scripts + ["/static/gallery.js"], "exactly one script more, and it comes last")
        self.assertEqual(text.count("<script"), len(plain_scripts) + 1)
        self.assertEqual(text.count('data-gallery'), 3, "the poster and the two thumbnails open the lightbox")
        self.assertIn('class="thumbs"', text)
        self.assertNotIn("style=", text)
        self.assertEqual(text.count('rel="stylesheet"'), 1)

    def test_one_image_has_no_thumbnail_strip(self):
        ev = self.event(self.key)
        self.add(ev, png())
        text = self.page(ev).text
        self.assertNotIn('class="thumbs"', text)
        self.assertEqual(len(self.img_tags(text)), 1)

    def test_alt_text_is_in_the_page_language_with_fallbacks(self):
        ev = self.event(self.key, title="Seară de stand-up")
        a = self.add(ev, png(), **{"X-Alt-Ro": "Afișul%20serii", "X-Alt-En": "The%20night%20poster"})
        b = self.add(ev, png(401, 400), **{"X-Alt-En": "Only%20English%20text"})
        c = self.add(ev, png(402, 400))
        for lang, first, second, third in (("ro", "Afișul serii", "Only English text", "Imaginea 3 din 3: Seară de stand-up"),
                                           ("en", "The night poster", "Only English text", "Image 3 of 3: Seară de stand-up")):
            tags = self.img_tags(self.req("GET", f"/e/{ev['id']}?lang={lang}").text)
            self.assertIn(f'alt="{first}"', tags[0], lang)
            self.assertIn(f'alt="{second}"', tags[1], lang)
            self.assertIn(f'alt="{third}"', tags[2], lang)
        self.put(f"/api/events/{ev['id']}/images/{a['id']}", {"alt_ro": None, "alt_en": None})
        self.assertIn('alt="Afișul evenimentului Seară de stand-up"', self.img_tags(self.page(ev).text)[0])
        self.assertIn('alt="Poster of Seară de stand-up"', self.img_tags(self.req("GET", f"/e/{ev['id']}?lang=en").text)[0])
        self.assertIsNotNone(b and c)

    def test_text_that_looks_like_markup_stays_text(self):
        ev = self.event(self.key, title='"><b>x</b>')
        self.add(ev, png(), **{"X-Alt-Ro": "%22%3E%3Cscript%3Ealert(1)%3C%2Fscript%3E%20%26%20%27q%27"})
        text = self.page(ev).text
        self.assertNotIn("<script>alert", text)
        self.assertNotIn("<b>x</b>", text)
        self.assertIn("&quot;&gt;&lt;script&gt;alert(1)&lt;/script&gt; &amp; &#x27;q&#x27;", text)

    def test_open_graph_on_public_pages_only(self):
        ev = self.event(self.key, title="Concert & Co")
        a = self.add(ev, png(640, 480))
        text = self.page(ev).text
        head = text.split("</head>")[0]
        for part in ('<meta property="og:title" content="Concert &amp; Co">', f'<meta property="og:image" content="http://test.local/media/e/{ev["id"]}/{a["id"]}">',
                     '<meta property="og:image:width" content="640">', '<meta property="og:image:height" content="480">',
                     '<meta property="og:image:type" content="image/png">', f'<meta property="og:url" content="http://test.local/e/{ev["id"]}">',
                     '<meta property="og:type" content="website">', '<meta name="twitter:card" content="summary_large_image">'):
            self.assertIn(part, head)
        self.assertEqual(head.count('property="og:image"'), 1)
        self.assertIn('<meta property="og:image:alt" content="Afișul evenimentului Concert &amp; Co">', head)
        no_img = self.event(self.key)
        head = self.page(no_img).text.split("</head>")[0]
        self.assertIn('property="og:title"', head)
        self.assertNotIn("og:image", head)
        self.assertNotIn("twitter:card", head)
        # the Open Graph image is an absolute URL that a crawler can fetch without any key or token
        url = re.search(r'og:image" content="([^"]+)"', self.page(ev).text).group(1)
        self.assertTrue(url.startswith("http://test.local/media/e/"))
        self.assertEqual(self.req("GET", url[len("http://test.local"):]).status, 200)

    def test_no_open_graph_for_private_events_and_the_poster_carries_the_invite(self):
        ev = self.event(self.key, vis="private", title="Doar pentru invitați")
        a = self.add(ev, png(640, 480))
        token = ev["invite_token"]
        self.assertEqual(self.page(ev).status, 404)
        r = self.page(ev, f"?invite={token}")
        self.assertEqual(r.status, 200)
        self.assertNotIn("og:", r.text)
        self.assertNotIn("twitter:", r.text)
        self.assertIn('content="noindex, nofollow"', r.text)
        self.assertEqual(r.headers["cache-control"], "no-store")
        src = re.search(r'<img src="([^"]+)"', r.text).group(1).replace("&amp;", "&")
        self.assertEqual(src, f"/media/e/{ev['id']}/{a['id']}?t={token}")
        got = self.req("GET", src)
        self.assertEqual((got.status, got.body), (200, png(640, 480)))
        self.assertEqual(self.req("GET", src.split("?")[0]).status, 404, "the plain URL does not open it")

    def test_a_private_page_never_prints_a_token_that_is_not_the_visitors(self):
        ev = self.event(self.key, vis="private")
        self.add(ev, png())
        r = self.page(ev, "?invite=wrong-token")
        self.assertEqual(r.status, 404)
        self.assertNotIn("wrong-token", r.text)

    def test_a_draft_page_does_not_exist_so_nothing_leaks(self):
        ev = self.event(self.key, publish=False)
        self.add(ev, png())
        r = self.page(ev)
        self.assertEqual(r.status, 404)
        self.assertNotIn("<img", r.text)
        self.assertNotIn("og:", r.text)

    def test_the_gallery_script_is_served_and_the_page_is_allowed_to_load_it(self):
        r = self.req("GET", "/static/gallery.js")
        self.assertEqual((r.status, r.headers["content-type"]), (200, "text/javascript; charset=utf-8"))
        self.assertEqual(self.req("GET", "/static/imagemgr.js").status, 200)
        dash = self.req("GET", "/dashboard").text
        self.assertIn('src="/static/imagemgr.js"', dash)
        self.assertLess(dash.index("dashboard.js"), dash.index("imagemgr.js"))

    def test_home_cards_show_the_poster_and_keep_their_stub(self):
        shown = self.event(self.key, title="Cu afiș")
        plain = self.event(self.key, title="Fără afiș")
        hidden = self.event(self.key, vis="private", title="Privat")
        draft = self.event(self.key, publish=False, title="Ciornă")
        for ev in (shown, hidden, draft):
            self.add(ev, png(600, 400))
        text = self.req("GET", "/").text
        self.assertNotIn("Privat", text)
        self.assertNotIn("Ciornă", text)
        cards = re.findall(r'<li class="card ev[^"]*">.*?</li>', text, re.S)
        self.assertEqual(len(cards), 2)
        with_img = [c for c in cards if "Cu afiș" in c][0]
        without = [c for c in cards if "Fără afiș" in c][0]
        poster = self.listing(shown).json()["images"][0]
        self.assertTrue(with_img.startswith('<li class="card ev has-img"><img class="ev-img"'))
        for part in (f'src="/media/e/{shown["id"]}/{poster["id"]}"', 'width="600"', 'height="400"', 'alt=""', 'loading="lazy"', 'decoding="async"'):
            self.assertIn(part, with_img)
        for part in ('class="date-block"', 'class="ev-title"', f'href="/e/{shown["id"]}"', "<strong>"):
            self.assertIn(part, with_img)
        self.assertEqual(without, re.sub(r'<img class="ev-img"[^>]*>', "", with_img).replace("has-img", "").replace("Cu afiș", "Fără afiș")
                         .replace(shown["id"], plain["id"]).replace('class="card ev "', 'class="card ev"'))
        self.assertTrue(without.startswith('<li class="card ev"><time'))
        self.assertNotIn(self.listing(hidden, self.key).json()["images"][0]["id"], text)

    def test_the_card_uses_the_first_image_after_a_reorder(self):
        ev = self.event(self.key)
        a, b = self.add(ev, png(500, 500)), self.add(ev, png(501, 500))
        self.put(f"/api/events/{ev['id']}/images/order", {"order": [b["id"], a["id"]]})
        text = self.req("GET", "/").text
        self.assertIn(b["id"], text)
        self.assertNotIn(a["id"], text)

    def test_seated_events_show_the_poster_too(self):
        ev = self.event(self.key, capacity=40, publish=False)
        r = self.req("POST", f"/api/events/{ev['id']}/layout", body={"kind": "straight", "rows": 4, "seats_first_row": 10},
                     headers={"X-Venue-Key": self.key})
        self.assertEqual(r.status, 200, r.text)
        self.add(ev, png(640, 480))
        self.assertEqual(self.req("POST", f"/api/events/{ev['id']}/publish", headers={"X-Venue-Key": self.key}).status, 200)
        text = self.page(ev).text
        self.assertIn("seatpicker", text)
        self.assertIn('class="media"', text)
        self.assertIn('property="og:image"', text)
        self.assertIn("gallery.js", text)

    def test_a_failing_extension_cannot_break_the_page(self):
        ev = self.event(self.key)
        self.add(ev, png())
        self.app.ext_posters.rows = lambda event_id: 1 / 0
        with self.assertLogs("kronvenue.posters", level="ERROR"):
            r = self.page(ev)
        self.assertEqual(r.status, 200)
        self.assertNotIn("<img", r.text)
        self.app.ext_posters.posters = lambda ids: 1 / 0
        with self.assertLogs("kronvenue.posters", level="ERROR"):
            self.assertEqual(self.req("GET", "/").status, 200)


class Texts(unittest.TestCase):
    def test_romanian_and_english_have_the_same_keys_and_placeholders(self):
        ro = {k: v for k, v in i18n.RO.items() if k.startswith("poster.")}
        en = {k: v for k, v in i18n.EN.items() if k.startswith("poster.")}
        self.assertGreater(len(ro), 50)
        self.assertEqual(set(ro), set(en))
        self.assertEqual(i18n.missing_keys(), {"ro_only": [], "en_only": []})
        field = re.compile(r"\{(\w+)\}")
        for k in ro:
            self.assertEqual(sorted(field.findall(ro[k])), sorted(field.findall(en[k])), k)
            self.assertTrue(ro[k].strip() and en[k].strip(), k)
            self.assertNotEqual(ro[k], en[k] if len(ro[k]) > 24 else None, f"{k} looks untranslated")

    def test_every_key_the_code_uses_exists(self):
        used = set()
        for name in ("gallery.js", "imagemgr.js"):
            with open(os.path.join(STATIC, name), encoding="utf-8") as f:
                used |= set(re.findall(r"""['"](poster\.[a-z_0-9]+)['"]""", f.read()))
        with open(os.path.join(os.path.dirname(STATIC), "..", "ext_posters.py"), encoding="utf-8") as f:
            used |= set(re.findall(r"""["'](poster\.[a-z_0-9]+)["']""", f.read()))
        used -= {"poster."}
        self.assertGreater(len(used), 40)
        self.assertEqual(sorted(k for k in used if k not in i18n.RO), [])
        self.assertEqual(sorted(k for k in used if k not in i18n.EN), [])

    def test_the_browser_gets_the_texts(self):
        js = i18n.script_js()
        for key in ("poster.js_close", "poster.js_manage", "poster.gallery_label", "poster.js_counter"):
            self.assertIn(key, js)

    def test_the_media_directory_defaults_to_a_folder_next_to_the_server(self):
        class Fake:
            env = {}
            engine = None
        svc = P.Posters(Fake())
        self.assertEqual(svc.media_dir.name, "kronvenue-media")
        Fake.env = {"KRONVENUE_MEDIA_DIR": os.path.join("some", "other")}
        self.assertEqual(P.Posters(Fake()).media_dir.name, "other")
        with self.assertRaises(ValueError):
            svc.file_path("../../etc/passwd" + "0" * 16, "image/png")
        with self.assertRaises(ValueError):
            svc.file_path("0" * 32, "text/html")
        self.assertEqual(svc.file_path("ab" + "0" * 30, "image/webp").parts[-2:], ("ab", "ab" + "0" * 30 + ".webp"))


class Browser(unittest.TestCase):
    """The scripts are not run here (no browser in the test run); these checks catch the mistakes a review would."""

    def read(self, name):
        with open(os.path.join(STATIC, name), encoding="utf-8") as f:
            return f.read()

    def test_scripts_follow_the_page_rules(self):
        for name in ("gallery.js", "imagemgr.js"):
            src = self.read(name)
            self.assertNotIn("innerHTML", src, name)
            self.assertNotIn("insertAdjacentHTML", src, name)
            self.assertNotIn("eval(", src, name)
            self.assertNotIn("document.write", src, name)
            self.assertNotIn("createObjectURL", src, "the page's CSP allows data: images, not blob:")
            self.assertTrue(src.startswith("/*"), name)
            self.assertIn("'use strict'", src)

    def test_the_lightbox_has_the_pieces_of_an_accessible_dialog(self):
        src = self.read("gallery.js")
        for needle in ("role: 'dialog'", "'aria-modal': 'true'", "Escape", "ArrowLeft", "ArrowRight", "Tab", "shiftKey", "inert", "focus()"):
            self.assertIn(needle, src, needle)

    def test_the_manager_resizes_in_the_browser_and_offers_buttons_for_order(self):
        src = self.read("imagemgr.js")
        for needle in ("canvas", "toBlob", "image/jpeg", "1600", "0.85", "upload.onprogress", "aria-label", "poster.js_up_n", "poster.js_down_n",
                       "confirm(", "X-Venue-Key", "multiple", "createImageBitmap"):
            self.assertIn(needle, src, needle)
        self.assertNotIn("draggable", src)
        self.assertNotIn("dragstart", src)
        self.assertIn("KV.images.mount", self.read("dashboard.js"))

    def test_the_stylesheet_ends_with_the_gallery_rules_and_uses_tokens_only(self):
        css = self.read("app.css")
        tail = css[css.index("posters and gallery (ext_posters"):]
        tail = re.split(r"\n/\* -{20,} ", tail, maxsplit=1)[0]          # up to the next section, if someone added one after it
        for needle in (".poster", ".thumbs", ".lb", ".ev.has-img", ".ev-img", ".imgmgr", ".imgs-item"):
            self.assertIn(needle, tail, needle)
        self.assertEqual(re.findall(r"#[0-9a-fA-F]{3,8}\b", tail), ["#fff"], "colours come from tokens (one #fff on the dark lightbox)")
        self.assertNotIn("@import", tail)
        self.assertNotIn("url(", tail)


if __name__ == "__main__":
    unittest.main()
