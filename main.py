#!/usr/bin/env python3
"""
Markdown-to-PDF Converter

A generic markdown-to-PDF converter that produces a clean, textbook-style PDF.
The visual system:

- US Letter pages: 612 x 792 pt
- Helvetica / Helvetica-Bold / Helvetica-Oblique
- Chapter title: #1F4E79, 22 pt, bold
- Section headings: #2E75B6, 14 pt, bold
- Body text: #000000, 10.5 pt, 16.5 pt leading
- Left/right margins: 62.2 pt
- Top margin: 56.3 pt
- Document title in the bottom-left footer; page numbers as 'page of total' on longer documents
- Emoji glyphs render through a monochrome Noto Emoji TTF (cached under
  ~/.cache/markdown-to-pdf/), downloaded on first use; Apple Symbols is a
  partial fallback if the download fails.

Usage:
    python main.py chapter.md
    python main.py chapter.md --out chapter.pdf
    python main.py chapter.md chapter.pdf
    python main.py chapter.md --black-text

If the output path already exists, the script prompts to overwrite or to
append a version (-v2, -v3, ...). Non-interactive runs default to appending
a version.
"""

from __future__ import annotations

# Tool version (semver). Single source of truth. Bump on every commit that is
# pushed to main, per AGENTS.md: patch for fixes, minor for features, major for
# breaking CLI changes. Surfaced via `--version` / `-v`.
__version__ = "0.21.1"

import argparse
import hashlib
import math
import html
import io
import os
import contextlib
import datetime
import copy
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from functools import lru_cache, partial
from typing import Callable, Iterable, Iterator, Sequence
from html import unescape
from html.parser import HTMLParser
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import (
    Flowable,
    KeepTogether,
    Image,
    ListFlowable,
    ListItem,
    PageBreak,
    PageBreakIfNotEmpty,
    Paragraph,
    Preformatted,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
    XPreformatted,
)

try:
    from pygments import lex as _pygments_lex
    from pygments.lexers import get_lexer_by_name
    from pygments.styles import get_style_by_name
    from pygments.util import ClassNotFound
    _PYGMENTS_AVAILABLE = True
except ImportError:
    _pygments_lex = None
    get_lexer_by_name = None
    get_style_by_name = None
    ClassNotFound = Exception
    _PYGMENTS_AVAILABLE = False


# Text families, as candidate ladders. Each candidate maps a style to a file
# and a subfont index: a `.ttc` collection uses one path with several indices,
# while platforms that ship one file per style use several paths at index 0. A
# candidate wins only if its normal face loads, and any style it lacks falls
# back to that normal face, so a family is never half registered.
#
# Helvetica is deliberately not the first choice for text. It is a 1957 signage
# grotesque with closed apertures, and `I`, `l` and `1` are near-identical
# shapes, which is expensive in a document full of identifiers. It stays as the
# last-resort fallback because it needs no file at all.
SERIF_CANDIDATES = [
    {
        # Charter was drawn by Matthew Carter for low-resolution printing,
        # which is this document's medium exactly.
        "normal": ("/System/Library/Fonts/Supplemental/Charter.ttc", 0),
        "bold": ("/System/Library/Fonts/Supplemental/Charter.ttc", 3),
        "italic": ("/System/Library/Fonts/Supplemental/Charter.ttc", 1),
        "boldItalic": ("/System/Library/Fonts/Supplemental/Charter.ttc", 2),
    },
    {
        "normal": ("/System/Library/Fonts/Supplemental/Iowan Old Style.ttc", 0),
        "bold": ("/System/Library/Fonts/Supplemental/Iowan Old Style.ttc", 1),
        "italic": ("/System/Library/Fonts/Supplemental/Iowan Old Style.ttc", 2),
        "boldItalic": ("/System/Library/Fonts/Supplemental/Iowan Old Style.ttc", 3),
    },
    {
        "normal": ("/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf", 0),
        "bold": ("/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf", 0),
    },
    {
        "normal": ("/usr/share/fonts/truetype/liberation/LiberationSerif-Regular.ttf", 0),
        "bold": ("/usr/share/fonts/truetype/liberation/LiberationSerif-Bold.ttf", 0),
        "italic": ("/usr/share/fonts/truetype/liberation/LiberationSerif-Italic.ttf", 0),
        "boldItalic": ("/usr/share/fonts/truetype/liberation/LiberationSerif-BoldItalic.ttf", 0),
    },
    {
        "normal": ("C:\\Windows\\Fonts\\constan.ttf", 0),
        "bold": ("C:\\Windows\\Fonts\\constanb.ttf", 0),
        "italic": ("C:\\Windows\\Fonts\\constani.ttf", 0),
        "boldItalic": ("C:\\Windows\\Fonts\\constanz.ttf", 0),
    },
]

SANS_CANDIDATES = [
    {
        "normal": ("/System/Library/Fonts/Avenir Next.ttc", 7),
        "bold": ("/System/Library/Fonts/Avenir Next.ttc", 0),
        "italic": ("/System/Library/Fonts/Avenir Next.ttc", 4),
        "boldItalic": ("/System/Library/Fonts/Avenir Next.ttc", 1),
    },
    {
        "normal": ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 0),
        "bold": ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 0),
    },
    {
        "normal": ("C:\\Windows\\Fonts\\segoeui.ttf", 0),
        "bold": ("C:\\Windows\\Fonts\\segoeuib.ttf", 0),
        "italic": ("C:\\Windows\\Fonts\\segoeuii.ttf", 0),
        "boldItalic": ("C:\\Windows\\Fonts\\segoeuiz.ttf", 0),
    },
]

# Menlo, not SF Mono: `/System/Library/Fonts/SFNSMono.ttf` is the *Light*
# weight, the only one macOS ships there, and light mono prints anaemic. Menlo
# carries all four faces at regular weight and slashes its zero.
MONO_CANDIDATES = [
    {
        "normal": ("/System/Library/Fonts/Menlo.ttc", 0),
        "bold": ("/System/Library/Fonts/Menlo.ttc", 1),
        "italic": ("/System/Library/Fonts/Menlo.ttc", 2),
        "boldItalic": ("/System/Library/Fonts/Menlo.ttc", 3),
    },
    {
        "normal": ("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf", 0),
        "bold": ("/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf", 0),
    },
    {
        "normal": ("/usr/share/fonts/dejavu/DejaVuSansMono.ttf", 0),
    },
    {
        "normal": ("C:\\Windows\\Fonts\\consola.ttf", 0),
        "bold": ("C:\\Windows\\Fonts\\consolab.ttf", 0),
    },
]

_STYLE_SUFFIX = {"normal": "", "bold": "-Bold", "italic": "-Italic", "boldItalic": "-BoldItalic"}


def register_font_family(candidates: Sequence[dict], fallback: str) -> str:
    """Register the first usable candidate family and return its base name.

    Returns `fallback` (a base-14 name, which needs no file) when no candidate
    has a loadable normal face. Registers the family mapping too, so `<b>` and
    `<i>` inside a paragraph resolve to real faces instead of silently
    rendering as regular.
    """
    for candidate in candidates:
        normal = candidate.get("normal")
        if normal is None or not Path(normal[0]).exists():
            continue
        base = Path(normal[0]).stem.replace(" ", "") + "MD"
        registered: dict[str, str] = {}
        try:
            for style, suffix in _STYLE_SUFFIX.items():
                spec = candidate.get(style)
                if spec is None or not Path(spec[0]).exists():
                    continue
                name = base + suffix
                pdfmetrics.registerFont(TTFont(name, spec[0], subfontIndex=spec[1]))
                registered[style] = name
        except Exception:
            continue
        if "normal" not in registered:
            continue
        pdfmetrics.registerFontFamily(
            base,
            normal=registered["normal"],
            bold=registered.get("bold", registered["normal"]),
            italic=registered.get("italic", registered["normal"]),
            boldItalic=registered.get(
                "boldItalic", registered.get("bold", registered["normal"])
            ),
        )
        return base
    return fallback


def _family_style(base: str, style: str, fallback: str) -> str:
    """The concrete face name for one style of a registered family."""
    if base == fallback:
        return {
            "bold": f"{fallback}-Bold",
            "italic": "Times-Italic" if fallback == "Times-Roman" else f"{fallback}-Oblique",
        }.get(style, fallback)
    name = base + _STYLE_SUFFIX[style]
    try:
        pdfmetrics.getFont(name)
        return name
    except Exception:
        return base


BODY_FONT = register_font_family(SERIF_CANDIDATES, "Times-Roman")
BODY_FONT_BOLD = _family_style(BODY_FONT, "bold", "Times-Roman")
BODY_FONT_ITALIC = _family_style(BODY_FONT, "italic", "Times-Roman")

HEADING_FONT = register_font_family(SANS_CANDIDATES, "Helvetica")
HEADING_FONT_BOLD = _family_style(HEADING_FONT, "bold", "Helvetica")

CODE_FONT = register_font_family(MONO_CANDIDATES, "Courier")


def _face_name(font_name: str) -> str:
    """The font's own internal name, used to catch an unintended weight."""
    try:
        face = pdfmetrics.getFont(font_name).face
    except Exception:
        return font_name
    name = getattr(face, "name", None) or font_name
    return name.decode("latin-1", "replace") if isinstance(name, bytes) else str(name)


CODE_FONT_FACE_NAME = _face_name(CODE_FONT)

# WinAnsi codes that Adobe (and so ReportLab) aliases to `bullet` purely because
# they are otherwise unused. Strict decoder tables leave them undefined, so a
# bullet written at one of these comes back as `(cid:127)` or disappears. 149 is
# the single code both the loose and the strict tables call `bullet`.
_BULLET_ALIAS_CODES = (127, 129, 141, 143, 144, 157)
_BULLET_CODE = 149


def _register_bullet_font() -> str:
    """Register a Helvetica that encodes U+2022 at a code every reader knows.

    ReportLab encodes `•` at the lowest WinAnsi code named `bullet`, which is
    127 — a code the strict WinAnsi table does not define. The glyph draws
    correctly, but pdfminer, pypdf and poppler all fail to recover it, so list
    bullets are lost to copy/paste, search and screen readers. Clone WinAnsi
    with the ambiguous aliases dropped and `•` pinned to 149.

    Falls back to plain Helvetica if ReportLab's codec internals move; that
    restores the unextractable bullet rather than breaking rendering, and the
    test suite fails loudly when it happens.
    """
    try:
        from reportlab.pdfbase.rl_codecs import RL_Codecs

        # Derive the tables from the stock WinAnsi codec rather than hardcoding
        # them, so this stays correct if ReportLab revises the encoding. Codes
        # 0-31 are undefined in WinAnsi and simply drop out.
        decoded: dict[int, int] = {}
        for code in range(256):
            try:
                decoded[code] = ord(bytes([code]).decode("WinAnsiEncoding"))
            except Exception:
                continue
        decoding_map = {code: char for code, char in decoded.items() if code not in _BULLET_ALIAS_CODES}
        # Highest code first, so the lowest (canonical) code wins each character
        # — e.g. a space encodes to 32, not to the 160 that also decodes to it.
        encoding_map = {decoded[code]: code for code in sorted(decoded, reverse=True) if code not in _BULLET_ALIAS_CODES}
        encoding_map[ord("•")] = _BULLET_CODE
        # Dynamic codecs take (encoding_map, decoding_map) in that order.
        RL_Codecs.add_dynamic_codec("bulletsafewinansi", encoding_map, decoding_map)
        RL_Codecs.register()

        encoding = pdfmetrics.Encoding("BulletSafeWinAnsi", base="WinAnsiEncoding")
        for code in _BULLET_ALIAS_CODES:
            encoding[code] = None
        pdfmetrics.registerEncoding(encoding)
        pdfmetrics.registerFont(pdfmetrics.Font("Helvetica-BulletSafe", "Helvetica", "BulletSafeWinAnsi"))
        if "•".encode("BulletSafeWinAnsi") != bytes([_BULLET_CODE]):
            return "Helvetica"
        return "Helvetica-BulletSafe"
    except Exception:
        return "Helvetica"


BULLET_FONT = _register_bullet_font()


class _Color:
    """ANSI color codes for terminal output.

    Bright variants (9x) are chosen so colored text stays legible on a black
    terminal background. Dark blue (34) and dark magenta (35) are intentionally
    omitted because they wash out on dark backgrounds.
    """

    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RED = "\033[91m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    CYAN = "\033[96m"
    WHITE = "\033[97m"


def _supports_color(stream=None) -> bool:
    """Return True if ANSI color codes should be emitted on `stream`.

    Honors the standard NO_COLOR convention (https://no-color.org). Defaults
    to checking stdout when no stream is given.
    """
    s = stream if stream is not None else sys.stdout
    if os.environ.get("NO_COLOR"):
        return False
    try:
        return bool(s.isatty())
    except (AttributeError, ValueError):
        return False


def _color(text: str, *codes: str, stream=None) -> str:
    """Wrap `text` in ANSI escape codes when the target stream supports color."""
    if not _supports_color(stream):
        return text
    return "".join(codes) + text + _Color.RESET


# Emoji-rendering support.
#
# ReportLab can only render fonts whose outlines it can extract. macOS's Apple
# Color Emoji is sbix (bitmap-based), so we can't use it — emojis come out as
# tofu in the default Helvetica run. The fix is to register a monochrome
# emoji-capable TTF, then wrap emoji codepoints in <font name="..."> spans so
# they pick up that font.
#
# Preferred font is Noto Emoji (monochrome) — full Unicode emoji coverage,
# permissive license, ~430 KB. Cached at ~/.cache/markdown-to-pdf/ and
# downloaded on first run where the source markdown actually contains emoji.
# Apple Symbols is registered alongside it, not merely as a whole-font
# fallback: Noto covers 1F4xx pictographs Apple Symbols misses, but Apple
# Symbols covers plain arrows (→ ⚙ ⌛ ⚠) and technical symbols Noto doesn't
# ship. `_wrap_emojis` picks per-character, via `_font_covers`, whichever
# registered font actually has the glyph.

_NOTO_EMOJI_URL = (
    # Monochrome Noto Emoji variable font, served from the google/fonts repo.
    # The googlefonts/noto-emoji repo only ships the color (CBDT/COLR) builds,
    # which ReportLab cannot rasterize — so we point at the OFL variable font
    # in google/fonts instead.
    "https://raw.githubusercontent.com/google/fonts/main/ofl/notoemoji/NotoEmoji%5Bwght%5D.ttf"
)
_EMOJI_CACHE_DIR = Path.home() / ".cache" / "markdown-to-pdf"
_EMOJI_CACHE_PATH = _EMOJI_CACHE_DIR / "NotoEmoji-Variable.ttf"

EMOJI_RE = re.compile(
    "[←-⇿"            # Arrows (→ ← ⇒ ⇔ ...) — plain "A → B" flow arrows
    "⌀-⏿"            # Misc Technical (⌛ ⌨ ⏰ ⏳ ...)
    "①-⓿"             # Enclosed Alphanumerics
    "■-➿"             # Misc Symbols, Dingbats (★ ☀ ☎ ✂ ✅ ✈ ✨ ...)
    "⬀-⯿"             # Misc Symbols and Arrows (⬇ ⭐ ...)
    "〰〽㊗㊙"  # Stray CJK symbols used as emoji
    "\U0001F000-\U0001FAFF"     # All SMP emoji ranges (😀 💡 📝 🎉 🚀 🔥 🌍 ...)
    "]️?"                  # Optional variation selector
)


_emoji_fonts: list[str] = []
_emoji_fonts_tried: bool = False


def _try_register_emoji_font(path: Path, registered_name: str) -> bool:
    """Register `path` as `registered_name`. Returns True on success."""
    try:
        pdfmetrics.registerFont(TTFont(registered_name, str(path)))
    except Exception:
        return False
    _tighten_emoji_advances(registered_name)
    return True


def _emoji_ink_box(font_name: str, codepoint: int) -> tuple[float, float] | None:
    """Return `(left_side_bearing, ink_width)` in em units for `codepoint` in
    the registered font `font_name`, or None if the font has no outline for it.

    Read straight from `hmtx` (advance, lsb) and the `glyf` entry's bounding
    box, so it reflects where the ink actually sits inside the glyph cell
    rather than assuming the advance is snug around it. A glyph with no
    contours (a variation selector, say) reports a zero-width box.
    """
    try:
        face = pdfmetrics.getFont(font_name).face
        glyph = face.charToGlyph.get(codepoint)
        if glyph is None or glyph >= len(face.hmetrics):
            return None
        upem = float(face.unitsPerEm)
        _advance, lsb = face.hmetrics[glyph]

        start, end = face.glyphPos[glyph], face.glyphPos[glyph + 1]
        if end - start < 10:
            # Empty glyph: no contours, no ink, no box.
            return (0.0, 0.0)
        # glyf entry header: numberOfContours, xMin, yMin, xMax, yMax (int16).
        glyf = face.get_table("glyf")
        x_min = struct.unpack(">h", glyf[start + 2 : start + 4])[0]
        x_max = struct.unpack(">h", glyf[start + 6 : start + 8])[0]
        return (lsb / upem, max(0.0, (x_max - x_min) / upem))
    except Exception:
        return None


def _tighten_emoji_advances(font_name: str) -> None:
    """Shrink each emoji glyph's advance so it ends where its ink ends.

    Noto Emoji is monospaced at 1.27em (2600/2048 units) for every glyph while
    drawing only ~1.0em of ink, and narrow glyphs draw far less than that — the
    ink of `❗` is barely a fifth of an em. Left verbatim, that surplus prints
    as dead space between an emoji and the text after it: nearly a full em for
    `❗`, which is what made emoji-led headings look broken. Retiming the
    advance to `lsb + ink_width` leaves exactly the source markdown's own space
    as separation. `charWidths` is in /1000-em units, and ReportLab builds the
    embedded font's /W array from it, so layout and PDF stay consistent.
    """
    try:
        face = pdfmetrics.getFont(font_name).face
    except Exception:
        return
    for codepoint, width in list(face.charWidths.items()):
        if not width:
            continue  # Already zero-width (variation selectors); leave alone.
        box = _emoji_ink_box(font_name, codepoint)
        if box is None:
            continue
        lsb, ink = box
        tightened = 1000.0 * (lsb + ink)
        if 0 < tightened < width:
            face.charWidths[codepoint] = tightened


def _download_noto_emoji() -> bool:
    """Fetch Noto Emoji to the cache. Returns True on success.

    Prints a yellow status line to stderr so the user knows why the first run
    is slower than subsequent ones.
    """
    import urllib.request

    print(
        _color(
            f"Downloading Noto Emoji (one-time, ~2 MB) → {_EMOJI_CACHE_PATH}",
            _Color.YELLOW,
            stream=sys.stderr,
        ),
        file=sys.stderr,
    )
    try:
        _EMOJI_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(_NOTO_EMOJI_URL, timeout=30) as resp:
            data = resp.read()
        # Sanity check: a real TTF starts with 0x00010000 or "OTTO"/"true"/"typ1"
        # and is at least ~50 KB. Reject anything obviously wrong (e.g. an HTML
        # error page returned by a proxy).
        if len(data) < 50_000 or data[:4] not in (b"\x00\x01\x00\x00", b"OTTO", b"true", b"typ1"):
            print(
                _color(
                    "warning: Noto Emoji download returned unexpected data; skipping.",
                    _Color.YELLOW,
                    stream=sys.stderr,
                ),
                file=sys.stderr,
            )
            return False
        _EMOJI_CACHE_PATH.write_bytes(data)
        print(
            _color("Emoji font ready.", _Color.GREEN, stream=sys.stderr),
            file=sys.stderr,
        )
        return True
    except Exception as e:
        print(
            _color(
                f"warning: emoji font download failed ({e}); emojis may render as tofu.",
                _Color.YELLOW,
                stream=sys.stderr,
            ),
            file=sys.stderr,
        )
        return False


def _get_emoji_fonts() -> list[str]:
    """Return the names of the registered emoji-ish fonts, most-preferred
    first: Noto Emoji (broad pictograph coverage) then Apple Symbols (a
    narrower fallback that covers plain arrows and technical symbols Noto
    doesn't ship, per the module note above).

    Lazy and memoized: fonts are only registered (or downloaded) on the
    first call. Subsequent calls return the cached result. Both are
    registered independently — neither is a fallback for the other's
    *failure* to load, since a glyph missing from one may still be present
    in the other (see `_font_covers`).
    """
    global _emoji_fonts, _emoji_fonts_tried
    if _emoji_fonts_tried:
        return _emoji_fonts
    _emoji_fonts_tried = True

    fonts: list[str] = []

    have_noto = _EMOJI_CACHE_PATH.exists() or _download_noto_emoji()
    if have_noto and _try_register_emoji_font(_EMOJI_CACHE_PATH, "MDEmoji"):
        fonts.append("MDEmoji")

    apple_symbols = Path("/System/Library/Fonts/Apple Symbols.ttf")
    if apple_symbols.exists() and _try_register_emoji_font(apple_symbols, "MDEmojiSymbols"):
        fonts.append("MDEmojiSymbols")

    _emoji_fonts = fonts
    return _emoji_fonts


def _font_covers(font_name: str, codepoint: int) -> bool:
    """Return True if the registered font `font_name` has a glyph for
    `codepoint`, so callers don't wrap a character in a font that can't
    render it either (which just moves the tofu box rather than fixing it).
    """
    try:
        face = pdfmetrics.getFont(font_name).face
    except Exception:
        return False
    return codepoint in face.charWidths


def _font_for(codepoint: int) -> str | None:
    """Return the first registered emoji-ish font that has a glyph for
    `codepoint`, or None if none of them do.
    """
    for font in _get_emoji_fonts():
        if _font_covers(font, codepoint):
            return font
    return None


def _wrap_emojis(text: str) -> str:
    """Wrap each emoji codepoint in a <font name="...">...</font> span,
    picking the first registered emoji-ish font that actually has a glyph
    for it. A character none of them cover is left unwrapped — falling
    through to the body font, the same as before any emoji handling existed
    — rather than wrapped in a font equally unable to render it.

    Must be called after `escape()` so the inserted XML tags survive into the
    Paragraph renderer. Bails out cheaply when there are no emoji characters
    in the text, which avoids ever loading the emoji fonts for plain content.
    """
    if not EMOJI_RE.search(text):
        return text
    fonts = _get_emoji_fonts()
    if not fonts:
        return text

    def _repl(match: re.Match) -> str:
        font = _font_for(ord(match.group(0)[0]))
        if font is None:
            return match.group(0)
        return f'<font name="{font}">{match.group(0)}</font>'

    return EMOJI_RE.sub(_repl, text)


CHAPTER_BLUE = colors.HexColor("#1F4E79")
SECTION_BLUE = colors.HexColor("#2E75B6")
BODY_COLOR = colors.HexColor("#000000")
BLACK = colors.HexColor("#000000")
CALLOUT_FILL = colors.HexColor("#EAF4FB")
CALLOUT_BORDER = SECTION_BLUE
CODE_FILL = colors.HexColor("#F3F4F6")
TABLE_HEADER_FILL = colors.HexColor("#F3F4F6")
TABLE_BORDER = colors.HexColor("#D1D5DB")
LINK_COLOR = colors.HexColor("#1155CC")
_BLACK_TEXT = False

# Base directory used to resolve relative file links and images from the input
# Markdown file. Set by convert_markdown_to_pdf() to the input file's parent.
# Helpers read it only as a fallback when no explicit base_dir is passed.
_LINK_BASE_DIR: str | None = None

# Known in-document heading anchor slugs for the conversion in progress. When
# None (standalone `inline_markup()` calls), `#anchor` links pass through
# unchanged; when set by `parse_markdown()`, unresolved internal destinations
# warn on stderr and render as plain text instead of failing ReportLab's save.
_KNOWN_ANCHORS: set[str] | None = None
_WARNED_ANCHORS: set[str] | None = None

PAGE_WIDTH, PAGE_HEIGHT = letter
LEFT_MARGIN = 56.2  # ReportLab frame padding adds 6 pt, yielding sample x=62.2
RIGHT_MARGIN = 56.2
TOP_MARGIN = 51.8   # ReportLab frame padding plus title metrics yield sample y=56.3
BOTTOM_MARGIN = 42.0
FRAME_PADDING = 6.0  # ReportLab Frame default on every side

# The area a flowable actually gets. ReportLab's Frame pads 6pt on every side
# INSIDE the margins, so the raw margin box is 12pt wider and taller than the
# space available. Sizing a figure or a table to the margin box overflows the
# frame, and ReportLab answers that with a LayoutError rather than by shrinking
# what it was given.
CONTENT_WIDTH = PAGE_WIDTH - LEFT_MARGIN - RIGHT_MARGIN - (2 * FRAME_PADDING)
CONTENT_HEIGHT = PAGE_HEIGHT - TOP_MARGIN - BOTTOM_MARGIN - (2 * FRAME_PADDING)

# How far the blocks being built sit inside the frame. A list item's own code,
# quotes and tables are built while this holds the item's indent, so their
# fixed widths stay inside the item instead of running past the right margin.
_BLOCK_INDENT = 0.0


def block_width() -> float:
    """Width available to the block being built: the frame minus any indent."""
    return CONTENT_WIDTH - _BLOCK_INDENT


@contextlib.contextmanager
def indented_blocks(points: float) -> Iterator[None]:
    """Build blocks `points` further in, as the content of a list item."""
    global _BLOCK_INDENT
    _BLOCK_INDENT += points
    try:
        yield
    finally:
        _BLOCK_INDENT -= points

# Room a table cell keeps for its content once its padding is paid for. Below
# roughly this, a cell cannot seat a single glyph and ReportLab raises rather
# than clipping, so it is a floor on column width and not a style choice.
MIN_CELL_CONTENT_WIDTH = 6.0
MIN_TABLE_FONT_SIZE = 8.0
TABLE_FONT_STEP = 0.5
TABLE_WORDS_PER_LINE = 2.0

# The page-number footer is drawn into the bottom margin, under the frame, so
# it costs no content height and no existing pagination changes because of it.
# Its baseline must therefore clear the frame: FOOTER_BASELINE plus the type's
# height stays below BOTTOM_MARGIN, or the number would print over the last
# line of body text, which ReportLab lays out with no knowledge of what a page
# callback draws afterwards.
FOOTER_FONT_SIZE = 8.5
FOOTER_BASELINE = 24.0
FOOTER_COLOR = colors.HexColor("#6B7280")


@dataclass(frozen=True)
class Density:
    """How much room the layout gives text: type, leading, spacing, margins.

    `RELAXED` is the original look and stays the default. `COMPACT` sets body
    type 1 pt smaller, scales headings and their leading by the same ratio, and
    tightens body and table leading, the space between blocks, table padding
    and the top and bottom margins, so a long document takes fewer pages. Side
    margins stay: smaller type already lengthens the line, and body leading
    keeps the 1.5 ratio a long measure needs.
    """

    name: str
    body_size: float
    body_leading: float
    table_leading: float
    code_size: float
    code_leading: float
    space_scale: float  # multiplies the vertical space around blocks
    table_padding: tuple[float, float]  # (vertical, horizontal) per cell
    top_margin: float
    bottom_margin: float

    @property
    def type_scale(self) -> float:
        """Headings and their leading scale with the body size."""
        return self.body_size / RELAXED.body_size


RELAXED = Density("relaxed", 10.5, 16.5, 16.5, 8.5, 11.5, 1.0, (6.0, 8.0), TOP_MARGIN, BOTTOM_MARGIN)
COMPACT = Density("compact", 9.5, 14.25, 13.0, 7.5, 10.0, 0.7, (3.5, 6.0), 44.0, 38.0)
DENSITIES = {density.name: density for density in (RELAXED, COMPACT)}

# The density of the conversion in progress; `_conversion_layout` scopes it.
_DENSITY = RELAXED


def density_margins(density: Density) -> list[float]:
    """Default [left, right, top, bottom] margins for `density`."""
    return [LEFT_MARGIN, RIGHT_MARGIN, density.top_margin, density.bottom_margin]


def _space(points: float) -> float:
    """Vertical space around a block, scaled for the current density."""
    return points * _DENSITY.space_scale


def versioned_path(path: Path) -> Path:
    if not path.exists():
        return path
    parent = path.parent
    stem = path.stem
    suffix = path.suffix
    match = re.match(r"^(.*)-v(\d+)$", stem)
    if match:
        root = match.group(1)
        version = int(match.group(2)) + 1
    else:
        root = stem
        version = 2
    while True:
        candidate = parent / f"{root}-v{version}{suffix}"
        if not candidate.exists():
            return candidate
        version += 1


# Markdown has exactly two hard-break spellings: two or more trailing spaces,
# and a trailing backslash. Every other newline is a *soft* break, which exists
# so the source can be wrapped at a sane column and folds into a single space.
# Treating a soft break as a real break is what turns one wrapped bullet into a
# one-item list plus an orphaned paragraph.
#
# The break travels through the inline-markup pipeline as a control character
# for the same reason code spans and links do: `escape()` would turn a literal
# `<br/>` into `&lt;br/&gt;`. `inline_markup` swaps it for the real tag last.
HARD_BREAK = "\x03"

_TRAILING_SPACES_RE = re.compile(r"  +$")


def split_hard_break(raw_line: str) -> tuple[str, bool]:
    """Split a source line into its content and whether it ends in a hard break."""
    if _TRAILING_SPACES_RE.search(raw_line):
        return raw_line.rstrip(), True
    content = raw_line.rstrip()
    if content.endswith("\\") and not content.endswith("\\\\"):
        return content[:-1].rstrip(), True
    return content, False


def append_soft_line(accumulated: str, line: str) -> str:
    """Fold one more source line onto an accumulating block of text."""
    if not accumulated:
        return line
    if accumulated.endswith(HARD_BREAK):
        return accumulated + line
    return accumulated + " " + line


def join_soft_lines(lines: Iterable[str]) -> str:
    """Join the source lines of one block into a single paragraph string.

    A marker on the final line is dropped: there is nothing after it to break
    away from, so it would render as a blank line at the end of the block.
    """
    joined = ""
    for line in lines:
        joined = append_soft_line(joined, line)
    return joined.removesuffix(HARD_BREAK)


def normalize_text(text: str) -> str:
    replacements = {
        "‑": "-",
        "‒": "-",
        "–": "-",
        "—": "-",
        "−": "-",
        "‘": "'",
        "’": "'",
        "“": '"',
        "”": '"',
        "…": "...",
        " ": " ",
    }
    for old, new in replacements.items():
        text = text.replace(old, new)
    return text


def _extract_code_spans(text: str) -> tuple[str, list[str]]:
    # CommonMark code spans: an opening run of N backticks is closed by the
    # next run of EXACTLY N backticks (so ``` ... ``` works inline, and a
    # double-tick span can contain a single tick). We extract spans up-front,
    # stash their content, and leave a placeholder behind so the bold/italic
    # passes can't see backticks/asterisks inside code.
    spans: list[str] = []
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] != "`":
            out.append(text[i])
            i += 1
            continue
        j = i
        while j < n and text[j] == "`":
            j += 1
        opening_len = j - i
        k = j
        close_start = -1
        while k < n:
            if text[k] != "`":
                k += 1
                continue
            m = k
            while m < n and text[m] == "`":
                m += 1
            if m - k == opening_len:
                close_start = k
                break
            k = m
        if close_start == -1:
            out.append(text[i:j])
            i = j
            continue
        content = text[j:close_start]
        if len(content) >= 2 and content.startswith(" ") and content.endswith(" ") and content.strip():
            content = content[1:-1]
        spans.append(content)
        out.append(f"\x01CODE{len(spans) - 1}\x01")
        i = close_start + opening_len
    return "".join(out), spans


def _emphasis(text: str) -> str:
    """Apply bold/italic (`**`,`*`,`__`,`_`) markdown emphasis to escaped text."""
    # Match delimiter runs before emitting tags. Independent substitutions can
    # turn **outer *inner*** into crossed tags that ReportLab cannot parse.
    parts: list[str] = []
    openers: list[dict] = []
    end = 0
    for match in re.finditer(r"\*+|_+", text):
        parts.append(text[end:match.start()])
        marker = match.group()[0]
        remaining = len(match.group())
        before = text[match.start() - 1] if match.start() else " "
        after = text[match.end()] if match.end() < len(text) else " "
        can_open = not after.isspace()
        can_close = not before.isspace()
        # Keep intraword underscores (snake_case, file_name.py) literal.
        if marker == "_":
            can_open = can_open and not before.isalnum()
            can_close = can_close and not after.isalnum()
        closing = ""
        while can_close and remaining:
            index = next((i for i in range(len(openers) - 1, -1, -1)
                          if openers[i]["marker"] == marker), None)
            if index is None:
                break
            opener = openers[index]
            # Unmatched intervening openers must stay literal; letting them
            # match later would create crossing emphasis spans.
            del openers[index + 1:]
            count = 2 if min(opener["remaining"], remaining) >= 2 else 1
            tag = "b" if count == 2 else "i"
            opener["remaining"] -= count
            remaining -= count
            opener["tags"] = f"<{tag}>" + opener["tags"]
            parts[opener["part"]] = (
                opener["closing"] + marker * opener["remaining"] + opener["tags"]
            )
            closing += f"</{tag}>"
            if not opener["remaining"]:
                openers.pop()
        if can_open and remaining:
            openers.append({"marker": marker, "remaining": remaining,
                            "part": len(parts), "tags": "", "closing": closing})
        parts.append(closing + marker * remaining)
        end = match.end()
    parts.append(text[end:])
    return "".join(parts)


# Raw HTML `<sup>` and inline `<small>` reach this point already escaped, since
# code spans were pulled out first and stay literal. Only a matched pair is
# rendered; a stray open or close tag keeps printing as text. Sizes and rise are
# relative, so a marker stays in proportion in headings and in shrunken table
# type. An inline `<small>` sits on the baseline, for a reference such as
# `[ABC-123]` that should read quieter than its sentence without being raised.
_INLINE_HTML_RE = re.compile(r"&lt;(sup|small)&gt;(.*?)&lt;/\1&gt;", re.IGNORECASE | re.S)
SUPERSCRIPT_OPEN = '<super size="70%" rise="40%">'
INLINE_SMALL_OPEN = '<font size="-2">'
_INLINE_HTML_TAGS = {"sup": (SUPERSCRIPT_OPEN, "</super>"), "small": (INLINE_SMALL_OPEN, "</font>")}


def _emphasis_and_superscripts(text: str) -> str:
    """Apply emphasis to escaped text and render matched `<sup>` and `<small>` pairs.

    Each pair gets its own emphasis pass behind a placeholder, so a delimiter
    can never pair across its boundary and emit crossing tags. A pair's content
    takes the same pass, so a `<sup>` nests inside a `<small>`.
    """
    spans: list[str] = []

    def stash(match: re.Match) -> str:
        opening, closing = _INLINE_HTML_TAGS[match.group(1).lower()]
        spans.append(f"{opening}{_emphasis_and_superscripts(match.group(2))}{closing}")
        return f"\x04SUP{len(spans) - 1}\x04"

    text = _emphasis(_INLINE_HTML_RE.sub(stash, text))
    return re.sub(r"\x04SUP(\d+)\x04", lambda match: spans[int(match.group(1))], text)


# Markdown inline link: [text](target). Not preceded by ! (that's an image).
# Target is any run without whitespace or a closing paren.
_LINK_RE = re.compile(r"(?<!!)\[([^\]]+)\]\(([^)\s]+)\)")
_IMAGE_BLOCK_RE = re.compile(r"^!\[([^\]]*)\]\(([^)]+)\)$")
# A raw HTML table starts at a line opening with `<table` and runs to the line
# that closes it, which may be the same line.
_HTML_TABLE_OPEN_RE = re.compile(r"<table\b", re.I)
# `<table border="0">` asks for a table that only lays its cells out: no grid
# and no header fill.
_BORDERLESS_HTML_TABLE_RE = re.compile(r"<table\b[^>]*\bborder\s*=\s*[\"']?0[\"'\s>]", re.I)
_URI_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]*:", re.IGNORECASE)
_EXTERNAL_HREF_RE = re.compile(r"^(?:https?|mailto|tel|ftp|file):", re.IGNORECASE)


def _extract_links(text: str) -> tuple[str, list[tuple[str, str]]]:
    """Replace `[text](target)` with sentinels, returning (text, [(text, target)])."""
    links: list[tuple[str, str]] = []

    def repl(match: re.Match) -> str:
        links.append((match.group(1), match.group(2)))
        return f"\x02LINK{len(links) - 1}\x02"

    return _LINK_RE.sub(repl, text), links


def _resolve_href(href: str, base_dir: str | None) -> str:
    """Resolve a link target for the PDF.

    External schemes (http/https/mailto/tel/ftp/file) and in-doc anchors (`#…`)
    pass through unchanged — a URL annotation opens them in the default browser.
    A *relative file path* is resolved against `base_dir` and returned as an
    absolute `file://` URI so clicking it opens the file with the OS default
    handler (macOS: same as `open`). Without a base dir the path is left as-is.
    """
    h = href.strip()
    if not h or h.startswith("#") or h.lower().startswith("document:") or _EXTERNAL_HREF_RE.match(h):
        return h
    if base_dir:
        try:
            return (Path(base_dir) / h).resolve().as_uri()
        except (ValueError, OSError):
            return h
    return h


_HEADING_PREFIX_RE = re.compile(r"^(#{1,6})\s+(.*)$")


def heading_slug(text: str) -> str:
    """Return the GitHub-style anchor slug for a Markdown heading."""
    cleaned = _LINK_RE.sub(r"\1", text)
    cleaned = re.sub(r"<[^>]+>", "", cleaned)
    cleaned = re.sub(r"[`*_~]", "", cleaned)
    cleaned = cleaned.strip().lower()
    cleaned = re.sub(r"[^\w\s-]", "", cleaned)
    return re.sub(r" ", "-", cleaned)


def _collect_heading_anchors(raw_lines: Sequence[str]) -> dict[int, str]:
    """Map each ATX heading's 0-based line index to its deduplicated slug."""
    anchors: dict[int, str] = {}
    counts: dict[str, int] = {}
    in_code_block = False
    for idx, raw_line in enumerate(raw_lines):
        stripped = raw_line.strip()
        if stripped.startswith("```"):
            in_code_block = not in_code_block
            continue
        if in_code_block:
            continue
        match = _HEADING_PREFIX_RE.match(stripped)
        if not match:
            continue
        base = heading_slug(match.group(2).strip())
        if not base:
            continue
        seen = counts.get(base, 0)
        counts[base] = seen + 1
        anchors[idx] = base if seen == 0 else f"{base}-{seen}"
    return anchors


def _internal_anchor_target(href: str) -> str | None:
    """Return the destination name if ReportLab treats `href` as an internal
    PDF destination (`#target` or `document:target`), else None."""
    if href.startswith("#"):
        return href[1:]
    parts = href.split(":", 1)
    if len(parts) == 2 and parts[0].lower() == "document":
        return parts[1]
    return None


def _warn_unresolved_anchor(href: str) -> None:
    """Warn once per unresolved internal link target on stderr."""
    if _WARNED_ANCHORS is not None:
        if href in _WARNED_ANCHORS:
            return
        _WARNED_ANCHORS.add(href)
    print(
        _color(
            f"warning: unresolved link target {href!r}; rendering as plain text.",
            _Color.YELLOW,
            stream=sys.stderr,
        ),
        file=sys.stderr,
    )


def inline_markup(
    text: str,
    base_dir: str | None = None,
    known_anchors: set[str] | None = None,
) -> str:
    if base_dir is None:
        base_dir = _LINK_BASE_DIR
    if known_anchors is None:
        known_anchors = _KNOWN_ANCHORS
    text = normalize_text(text)
    text, code_spans = _extract_code_spans(text)
    # Pull links out before escaping so hrefs stay raw and their text/targets
    # are not mangled by emphasis passes; they are rebuilt as <a> tags last.
    text, links = _extract_links(text)
    text = escape(text)
    text = _emphasis_and_superscripts(text)

    def _restore(match: re.Match) -> str:
        idx = int(match.group(1))
        body = escape(code_spans[idx])
        # Monospace looks larger than the serif at equal point sizes. A
        # relative size keeps code in headings and shrunken text in proportion.
        return f'<font name="{CODE_FONT}" size="-2" backColor="{CODE_FILL.hexval()}">{body}</font>'

    text = re.sub(r"\x01CODE(\d+)\x01", _restore, text)

    if links:

        def _restore_link(match: re.Match) -> str:
            label, target = links[int(match.group(1))]
            inner = _emphasis_and_superscripts(escape(label))
            # Labels were stashed before the outer code-restoration pass, so
            # restore their code spans too, after escaping and emphasis.
            inner = re.sub(r"\x01CODE(\d+)\x01", _restore, inner)
            href = _resolve_href(target, base_dir)
            anchor = _internal_anchor_target(href)
            if anchor is not None and known_anchors is not None:
                if not anchor or anchor not in known_anchors:
                    _warn_unresolved_anchor(href)
                    return inner
            href_attr = escape(href, {'"': "&quot;"})
            link_color = BLACK if _BLACK_TEXT else LINK_COLOR
            return (
                f'<a href="{href_attr}" color="{link_color.hexval()}" '
                f'underline="0">{inner}</a>'
            )

        text = re.sub(r"\x02LINK(\d+)\x02", _restore_link, text)

    text = _wrap_emojis(text)
    # Last, so the tag is never re-escaped by the passes above.
    return text.replace(HARD_BREAK, "<br/>")


# Monospace is unreadable in print below this size, however the type around it
# shrinks.
MIN_CODE_FONT_SIZE = 7.0


def make_styles(
    font_shrink: float = 0.0, *, black_text: bool = False, density: Density | None = None,
) -> dict[str, ParagraphStyle]:
    """Build the paragraph style sheet for `density` (the current one by default).

    Heading sizes and leading scale with the body size, so a denser layout
    keeps the same hierarchy. `font_shrink` (points) is then subtracted from
    every style's fontSize and leading. Used by the agenda flow as a last-resort
    fit to keep the printed PDF inside 2 pages without touching the default
    look for every other markdown-to-pdf invocation.
    """
    d = density or _DENSITY
    s = float(font_shrink)
    k = d.type_scale
    chapter_color = BLACK if black_text else CHAPTER_BLUE
    section_color = BLACK if black_text else SECTION_BLUE
    body_color = BLACK if black_text else BODY_COLOR
    base = getSampleStyleSheet()

    def heading(name, parent, size, leading, before, after, color):
        return ParagraphStyle(
            name,
            parent=base[parent],
            fontName=HEADING_FONT_BOLD,
            fontSize=size * k - s,
            leading=leading * k - s,
            textColor=color,
            alignment=TA_LEFT,
            leftIndent=0,
            firstLineIndent=0,
            spaceBefore=before * d.space_scale,
            spaceAfter=after * d.space_scale,
            keepWithNext=True,
        )

    def text(name, font, color, *, leading=None, after=0.0, indent=0):
        return ParagraphStyle(
            name,
            parent=base["BodyText"],
            fontName=font,
            fontSize=d.body_size - s,
            leading=(d.body_leading if leading is None else leading) - s,
            textColor=color,
            alignment=TA_LEFT,
            leftIndent=indent,
            firstLineIndent=0,
            spaceBefore=0,
            spaceAfter=after * d.space_scale,
        )

    return {
        "title": heading("MDChapterTitle", "Heading1", 21, 25, 0, 20, chapter_color),
        "h2": heading("MDSectionHeading", "Heading2", 15, 18, 15, 7, section_color),
        "h3": heading("MDSubsectionHeading", "Heading3", 12.5, 15.5, 14, 8, section_color),
        "h4": heading("MDMinorHeading", "Heading4", 11.5, 14.5, 12, 6, chapter_color),
        "h5": heading("MDDeepHeading", "Heading5", 10.5, 13.5, 10, 5, chapter_color),
        "h6": heading("MDDeepestHeading", "Heading6", 10, 13, 9, 4, BODY_COLOR),
        "body": text("MDBody", BODY_FONT, body_color, after=12),
        "table_cell": text("MDTableCell", BODY_FONT, body_color, leading=d.table_leading),
        "table_header": text("MDTableHeader", BODY_FONT_BOLD, body_color, leading=d.table_leading),
        "quote_plain": text("MDQuotePlain", BODY_FONT_ITALIC, chapter_color),
        "callout": text("MDCallout", BODY_FONT_ITALIC, chapter_color),
        "bullet": text("MDBullet", BODY_FONT, body_color, after=4),
        # Used for "scheduled anchor" lines in an ordered checkbox list — items
        # the user can't tick off (e.g. "12:00 PM | Walk Luna"). Lives between
        # numbered list items, indented so the time column aligns with the time
        # column of the numbered rows above and below, with tight spacing so
        # the visual reads as "still in the list".
        "scheduled": text("MDScheduled", BODY_FONT, body_color, after=4, indent=40),
        "code": ParagraphStyle(
            "MDCode",
            parent=base["Code"],
            fontName=CODE_FONT,
            fontSize=max(MIN_CODE_FONT_SIZE, d.code_size - s),
            leading=max(9.5, d.code_leading - s),
            textColor=BODY_COLOR,
            alignment=TA_LEFT,
            leftIndent=0,
            firstLineIndent=0,
            spaceBefore=0,
            spaceAfter=0,
        ),
    }


# A `<small>` ... `</small>` region on lines of their own (a glossary table,
# or steps a reader follows rather than studies) reads smaller but stays
# readable. Prose and tables both drop 1.5 pt, so the two match; a table still
# stops its fitting search at MIN_TABLE_FONT_SIZE. Code shrinks by the same
# factor as prose, so a command keeps its size beside the step that runs it.
# The space between blocks shrinks by SMALL_SPACING_SCALE, never to nothing,
# so blocks stay distinct.
SMALL_TEXT_SHRINK = 1.5
SMALL_TABLE_SHRINK = 1.5
SMALL_SPACING_SCALE = 0.5
_SMALL_TEXT_STYLES = ("body", "bullet", "quote_plain", "callout", "scheduled")
_SMALL_TABLE_STYLES = ("table_cell", "table_header")


def small_styles(styles: dict[str, ParagraphStyle]) -> dict[str, ParagraphStyle]:
    """Copies of the prose and table styles for a `<small>` region.

    Headings keep their size. Copies keep their names, so a caption inside
    the region is still recognized as one.
    """
    shrunk = dict(styles)
    for keys, points, leading_points in (
        (_SMALL_TEXT_STYLES, SMALL_TEXT_SHRINK, 1.5 * SMALL_TEXT_SHRINK),
        (_SMALL_TABLE_STYLES, SMALL_TABLE_SHRINK, 2 * SMALL_TABLE_SHRINK),
    ):
        for key in keys:
            style = copy.copy(styles[key])
            style.fontSize = styles[key].fontSize - points
            style.leading = styles[key].leading - leading_points
            shrunk[key] = style
    shrunk["body"].spaceAfter = styles["body"].spaceAfter * SMALL_SPACING_SCALE
    code = copy.copy(styles["code"])
    factor = shrunk["body"].fontSize / styles["body"].fontSize
    code.fontSize = max(MIN_CODE_FONT_SIZE, styles["code"].fontSize * factor)
    code.leading = styles["code"].leading * (code.fontSize / styles["code"].fontSize)
    shrunk["code"] = code
    return shrunk


def _tighten_spacing(flowables: Iterable[Flowable]) -> None:
    """Scale the space around each block of a `<small>` region, nested blocks
    included. Paragraphs are skipped: their spacing comes from the region's
    styles, which `small_styles` already tightened."""
    for flowable in flowables:
        if not isinstance(flowable, Paragraph):
            for attribute in ("spaceBefore", "spaceAfter"):
                value = getattr(flowable, attribute, 0)
                if isinstance(value, (int, float)) and value > 0:
                    setattr(flowable, attribute, value * SMALL_SPACING_SCALE)
        _tighten_spacing(_stored_children(flowable))


def _stored_children(flowable: Flowable) -> list[Flowable]:
    """The flowables a container holds, read from its attributes.

    `ListFlowable._content` is a property that builds the list's bullets and
    deletes its items, so it is never touched before the document is built.
    A list keeps its items in `_flowables`, a list item likewise, and
    `KeepTogether` its children in `_content`.
    """
    stored = vars(flowable)
    return stored.get("_flowables") or stored.get("_content") or []


def _hang_leading_emoji(text: str, style: ParagraphStyle) -> ParagraphStyle:
    """Return `style` with the first line pulled left by a leading emoji's
    left side bearing, so the glyph's ink lands flush on the margin.

    Emoji glyphs are drawn centred in an oversized cell, so putting the glyph
    origin on the margin leaves the ink sitting well inside it — 6.75pt for
    `❗` at 15pt, which reads as a stray indent next to the plain headings
    above and below it. Hanging the bearing into the margin is the same
    treatment quotation marks get in book typography.

    Returns `style` itself when there is nothing to correct, so plain text
    keeps sharing one style object.
    """
    match = EMOJI_RE.match(text)
    if not match:
        return style
    font = _font_for(ord(match.group(0)[0]))
    if font is None:
        return style
    box = _emoji_ink_box(font, ord(match.group(0)[0]))
    if box is None:
        return style
    lsb = box[0]
    if lsb <= 0:
        return style
    return style.clone(
        f"{style.name}-EmojiHang",
        firstLineIndent=style.firstLineIndent - lsb * style.fontSize,
    )


def paragraph(text: str, style: ParagraphStyle, *, anchor: str | None = None) -> Paragraph:
    p = Paragraph(inline_markup(text), _hang_leading_emoji(text, style))
    if anchor:
        orig_draw = p.draw

        def _draw_with_anchor() -> None:
            p.canv.bookmarkHorizontal(anchor, 0, p.height)
            orig_draw()

        p.draw = _draw_with_anchor
    return p


CALLOUT_PADDING = 12.0


def _opens_quoted_table(line: str) -> bool:
    return line.startswith("|") or _HTML_TABLE_OPEN_RE.match(line) is not None


def callout_blocks_box(lines: list[str], styles: dict[str, ParagraphStyle]) -> Table:
    """A callout that holds a table: the quote's lines, `>` prefixes removed,
    parsed as blocks of their own, inside the callout's shaded box. Its table
    takes compact rows, since a callout is a note beside the prose."""
    with indented_blocks(2 * CALLOUT_PADDING):
        content = parse_markdown("\n".join(lines), compact_tables=True, _styles=styles)
    if content:
        content[-1].spaceAfter = 0
    return _callout_frame(content)


def _callout_frame(content: Flowable | list[Flowable]) -> Table:
    table = Table([[content]], colWidths=[PAGE_WIDTH - LEFT_MARGIN - RIGHT_MARGIN - _BLOCK_INDENT])
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), CALLOUT_FILL),
                ("BOX", (0, 0), (-1, -1), 1.0, CALLOUT_BORDER),
                ("LEFTPADDING", (0, 0), (-1, -1), CALLOUT_PADDING),
                ("RIGHTPADDING", (0, 0), (-1, -1), CALLOUT_PADDING),
                ("TOPPADDING", (0, 0), (-1, -1), _space(9)),
                ("BOTTOMPADDING", (0, 0), (-1, -1), _space(9)),
            ]
        )
    )
    table.hAlign = "LEFT"
    table.spaceBefore = 0
    table.spaceAfter = _space(12)
    return table


def callout_box(lines: Iterable[str], style: ParagraphStyle) -> Table:
    text = " ".join(line.strip() for line in lines if line.strip())
    return _callout_frame(Paragraph(inline_markup(text), style))


# A blockquote straight after a diagram or an image is that figure's caption.
# Its blocks print a size smaller, as in a `<small>` region, inside a shaded
# box, so the caption and any key table under it read as part of the figure
# rather than as the next paragraph of prose.
CAPTION_BOX_FILL = colors.HexColor("#F3F5F8")
CAPTION_BOX_BORDER = colors.HexColor("#D3DAE2")
CAPTION_BOX_PADDING = 9.0
# A table inside a caption box is a key: a reference list read against the
# drawing. It is laid out as a table but drawn without lines or fills, set
# tighter than a body table, with its first column flush with the caption.
CAPTION_TABLE_PADDING = 1.5
CAPTION_COLUMN_GAP = 10.0
# Space under each paragraph inside a caption box, tighter than body text.
CAPTION_PARAGRAPH_SPACE = 5.0
# A paragraph that is wholly bold, such as "Diagram key", labels the block
# under it, so it prints as a small capitals heading in the heading face.
CAPTION_LABEL_SHRINK = 2.0
CAPTION_LABEL_MIN_SIZE = 6.5
CAPTION_LABEL_COLOR = colors.HexColor("#5B6573")
_CAPTION_LABEL_RE = re.compile(r"<b>((?:(?!</?b>).)*)</b>", re.S)


def _scaled_styles(styles: dict[str, ParagraphStyle], scale: float) -> dict[str, ParagraphStyle]:
    """Copies of the prose and table styles with their type scaled by `scale`,
    never below MIN_CAPTION_FONT_SIZE. A scale of 1 returns `styles` itself."""
    if scale >= 1.0:
        return styles
    scaled = dict(styles)
    for key in (*_SMALL_TEXT_STYLES, *_SMALL_TABLE_STYLES):
        style = copy.copy(styles[key])
        size = max(MIN_CAPTION_FONT_SIZE, style.fontSize * scale)
        style.leading = style.leading * (size / style.fontSize)
        style.fontSize = size
        scaled[key] = style
    return scaled


def figure_caption_box(
    lines: list[str],
    styles: dict[str, ParagraphStyle],
    *,
    scale: float = 1.0,
    **parse_options,
) -> Table:
    """A figure's caption: the quote's own blocks, smaller, in a shaded box.

    `lines` are the quote's lines with their `>` prefixes removed, so the
    caption can hold several paragraphs and a table. `scale` shrinks the type
    further when the figure needs the room; `group_diagram_figures` rebuilds
    the box from `_figure_caption_source` to do that.
    """
    inner_styles = _scaled_styles(small_styles(styles), scale)
    inner_styles["body"] = inner_styles["body"].clone(
        f"{inner_styles['body'].name}Caption", spaceAfter=CAPTION_PARAGRAPH_SPACE
    )
    with indented_blocks(2 * CAPTION_BOX_PADDING):
        content = parse_markdown(
            "\n".join(lines),
            _styles=inner_styles,
            **dict(parse_options, table_borders=False),
        )
    label_style = _caption_label_style(inner_styles["body"])
    for index, flowable in enumerate(content):
        label = _CAPTION_LABEL_RE.fullmatch(str(getattr(flowable, "text", "")).strip())
        if isinstance(flowable, Paragraph) and label:
            content[index] = Paragraph(label.group(1), label_style)
        elif isinstance(flowable, _ReadableTable):
            flowable.setStyle(
                TableStyle(
                    [
                        ("TOPPADDING", (0, 0), (-1, -1), CAPTION_TABLE_PADDING),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), CAPTION_TABLE_PADDING),
                        ("LEFTPADDING", (0, 0), (0, -1), 0),
                        ("RIGHTPADDING", (0, 0), (0, -1), CAPTION_COLUMN_GAP),
                    ]
                )
            )
            flowable.spaceBefore = 0
    if content:
        content[-1] = _without_space_after(content[-1])
    box = Table([[content]], colWidths=[block_width()])
    box.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), CAPTION_BOX_FILL),
                ("BOX", (0, 0), (-1, -1), 0.75, CAPTION_BOX_BORDER),
                ("LEFTPADDING", (0, 0), (-1, -1), CAPTION_BOX_PADDING),
                ("RIGHTPADDING", (0, 0), (-1, -1), CAPTION_BOX_PADDING),
                ("TOPPADDING", (0, 0), (-1, -1), CAPTION_BOX_PADDING),
                ("BOTTOMPADDING", (0, 0), (-1, -1), CAPTION_BOX_PADDING),
            ]
        )
    )
    box.hAlign = "LEFT"
    box.spaceBefore = 0
    box.spaceAfter = _space(14)
    box._figure_caption_source = (list(lines), styles, parse_options)
    return box


def _caption_label_style(caption: ParagraphStyle) -> ParagraphStyle:
    """Small capitals in the heading face, tight to the block it labels."""
    size = max(CAPTION_LABEL_MIN_SIZE, caption.fontSize - CAPTION_LABEL_SHRINK)
    return caption.clone(
        f"{caption.name}Label",
        fontName=HEADING_FONT_BOLD,
        fontSize=size,
        leading=size * 1.3,
        textColor=CAPTION_LABEL_COLOR,
        textTransform="uppercase",
        spaceBefore=0,
        spaceAfter=2,
    )


def _without_space_after(flowable: Flowable) -> Flowable:
    """The flowable with no space after it, so a box's padding is even.

    A Paragraph reads its spacing from its style, which is shared, so it is
    rebuilt on a copy rather than changed in place.
    """
    if isinstance(flowable, Paragraph):
        style = copy.copy(flowable.style)
        style.spaceAfter = 0
        return Paragraph(flowable.text, style)
    flowable.spaceAfter = 0
    return flowable


def is_figure_caption_box(flowable: Flowable) -> bool:
    """Whether a flowable is a figure's caption box."""
    return hasattr(flowable, "_figure_caption_source")


# Pygments style whose token colors are read for highlighting. `default` is
# built for a light background, which is what CODE_FILL is.
HIGHLIGHT_STYLE = "default"


def highlight_to_xpre(source: str, language: str) -> str:
    """Convert source into ReportLab intra-paragraph markup, one span per token.

    Written here rather than calling `reportlab.lib.pygments2xpre`, which
    post-processes Pygments' HTML output with the greedy pattern
    `<span class=".*">`. On any line carrying two or more spans that pattern
    matches from the first span to the last and replaces the lot with a single
    tag, silently deleting the code between them: `const x: number = 1;`
    comes back as `const ;`.

    Raises `ClassNotFound` when the language tag has no lexer, so the caller
    can fall back to plain rendering.
    """
    lexer = get_lexer_by_name(language)
    style = get_style_by_name(HIGHLIGHT_STYLE)
    # Pygments guarantees the token stream ends in a newline, and that newline
    # is often inside a colored whitespace token rather than loose at the end,
    # so it has to come off the tokens and not off the joined markup.
    tokens = [(t, v) for t, v in _pygments_lex(source, lexer) if v]
    while tokens and not tokens[-1][1].strip("\n"):
        tokens.pop()
    if tokens:
        tokens[-1] = (tokens[-1][0], tokens[-1][1].rstrip("\n"))

    parts: list[str] = []
    for token_type, value in tokens:
        body = escape(value)
        color = style.style_for_token(token_type).get("color")
        parts.append(f'<font color="#{color}">{body}</font>' if color else body)
    return "".join(parts)


# Background for a line called out by the fence's highlight spec. Distinct
# from CODE_FILL so the called-out line reads as emphasis rather than as the
# block's own chrome.
CODE_HIGHLIGHT_FILL = colors.HexColor("#FDF0C4")

# The fence meta convention Docusaurus, Shiki and rehype-pretty-code share:
# ```ts {2,4-6}. Only the meta string is read; MDX proper (JSX inside Markdown)
# is a different feature and is not supported.
# Deliberately permissive: any brace group is taken as the spec so that a typo
# inside it costs only the highlighting, not the language tag and with it the
# syntax colouring.
_FENCE_HIGHLIGHT_RE = re.compile(r"\{([^}]*)\}")


def parse_fence_info(info: str) -> tuple[str, frozenset[int]]:
    """Split a fence's info string into its language and highlighted lines.

    Line numbers are 1-based, matching what a reader counts. A spec that does
    not parse is dropped rather than raised on: the fence is still readable
    content, and losing it to a typo in the highlight list is a bad trade.
    """
    match = _FENCE_HIGHLIGHT_RE.search(info)
    if match is None:
        return info.strip(), frozenset()
    language = info[: match.start()].strip()
    lines: set[int] = set()
    for part in match.group(1).split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            first, _, last = part.partition("-")
            try:
                lines.update(range(int(first.strip()), int(last.strip()) + 1))
            except ValueError:
                continue
        else:
            try:
                lines.add(int(part))
            except ValueError:
                continue
    return language, frozenset(lines)


def highlight_to_xpre_lines(source: str, language: str) -> list[str]:
    """Per-line ReportLab markup for `source`, one entry per source line.

    Tokenizing is done once over the whole source so multi-line constructs
    (block comments, template literals) are still recognized, and each token's
    value is then split on newlines. Splitting the *markup* instead would leave
    an unclosed `<font>` on one line and a stray closing tag on the next, which
    ReportLab renders as literal text.
    """
    lexer = get_lexer_by_name(language)
    style = get_style_by_name(HIGHLIGHT_STYLE)
    rendered: list[str] = [""]
    for token_type, value in _pygments_lex(source, lexer):
        if not value:
            continue
        color = style.style_for_token(token_type).get("color")
        pieces = value.split("\n")
        for index, piece in enumerate(pieces):
            if index:
                rendered.append("")
            if not piece:
                continue
            body = escape(piece)
            rendered[-1] += f'<font color="#{color}">{body}</font>' if color else body
    # The lexer appends a trailing newline, which shows up as one empty line.
    while len(rendered) > 1 and rendered[-1] == "":
        rendered.pop()
    return rendered


# ReportLab's Preformatted and XPreformatted do not wrap: they lay a line out
# at its natural width and let it overflow the frame. A long function signature
# therefore printed past the right margin and its tail was lost off the page,
# with nothing in the output to say so. Code is wrapped here instead, before it
# reaches a flowable.
#
# A continuation is marked rather than merely indented, because an unmarked
# wrap is indistinguishable from the source's own formatting and a reader with
# a printout has no way to check. U+21B3 is present in the mono families this
# tool registers.
CODE_WRAP_MARKER = "\u21b3 "

# Break after one of these rather than mid-identifier when there is a choice.
_CODE_BREAK_AFTER = " \t,;:)]}>"

# A tag is zero-width, an entity is one glyph, anything else is one character.
_CODE_MARKUP_TOKEN_RE = re.compile(r"<[^>]*>|&[A-Za-z][A-Za-z0-9]*;|&#[0-9]+;|.", re.S)


def code_columns(style: ParagraphStyle) -> int:
    """How many monospace characters fit across a code block's text area."""
    available = block_width() - 20
    per_character = pdfmetrics.stringWidth("M", style.fontName, style.fontSize)
    if per_character <= 0:
        return 80
    return max(1, int(available // per_character))


def _code_break_point(text: str, budget: int) -> int:
    """Where to cut `text` so the piece is at most `budget` characters."""
    limit = min(budget, len(text))
    for index in range(limit, 0, -1):
        if text[index - 1] in _CODE_BREAK_AFTER:
            return index
    return limit


def _segment_code_line(
    line: str, max_chars: int
) -> tuple[str, list[tuple[int, int]]] | None:
    """Indent plus visible-index ranges for one wrapped line, or None if it fits.

    Shared by the plain and the syntax-highlighted paths so both break at
    exactly the same places; only the rendering of each range differs.
    """
    if max_chars <= 0 or len(line) <= max_chars:
        return None
    indent = line[: len(line) - len(line.lstrip())]
    first_budget = max_chars - len(indent)
    rest_budget = max_chars - len(indent) - len(CODE_WRAP_MARKER)
    if first_budget <= 0 or rest_budget <= 0:
        return None
    ranges: list[tuple[int, int]] = []
    cursor = len(indent)
    budget = first_budget
    while cursor < len(line):
        remaining = line[cursor:]
        if len(remaining) <= budget:
            ranges.append((cursor, len(line)))
            break
        cut = _code_break_point(remaining, budget)
        ranges.append((cursor, cursor + cut))
        cursor += cut
        # Whitespace at a break belongs to the break, not to the next line.
        while cursor < len(line) and line[cursor] in " \t":
            cursor += 1
        budget = rest_budget
    return indent, ranges


def wrap_code_line(line: str, max_chars: int) -> list[str]:
    """One source line as the physical lines that fit the page."""
    segmented = _segment_code_line(line, max_chars)
    if segmented is None:
        return [line]
    indent, ranges = segmented
    return [
        (indent if index == 0 else indent + CODE_WRAP_MARKER) + line[start:end]
        for index, (start, end) in enumerate(ranges)
    ]


def _code_markup_items(markup: str) -> list[tuple[str, str]]:
    """(source, visible) pairs, where a tag contributes no visible text."""
    items: list[tuple[str, str]] = []
    for match in _CODE_MARKUP_TOKEN_RE.finditer(markup):
        token = match.group(0)
        if token.startswith("<"):
            items.append((token, ""))
        elif token.startswith("&"):
            items.append((token, unescape(token) or "?"))
        else:
            items.append((token, token))
    return items


def wrap_code_markup(markup: str, max_chars: int) -> list[str]:
    """One line of highlighted markup as the physical lines that fit the page.

    Counting is done on visible characters, so a `<font>` span costs nothing
    and `&lt;` costs one. A span left open at a break is closed and reopened,
    so every emitted line is independently well formed.
    """
    items = _code_markup_items(markup)
    visible = "".join(piece for _source, piece in items)
    segmented = _segment_code_line(visible, max_chars)
    if segmented is None:
        return [markup]
    indent, ranges = segmented

    pieces: list[str] = []
    open_tags: list[str] = []
    position = 0
    index = 0
    for range_index, (start, end) in enumerate(ranges):
        prefix = indent if range_index == 0 else indent + CODE_WRAP_MARKER
        body = "".join(open_tags)
        while index < len(items):
            source, seen = items[index]
            if not seen:
                # A tag: it belongs to whichever line is open when it appears.
                if source.startswith("</"):
                    if open_tags:
                        open_tags.pop()
                else:
                    open_tags.append(source)
                body += source
                index += 1
                continue
            if position >= end:
                break
            if position >= start:
                body += source
            position += len(seen)
            index += 1
        body += "".join("</font>" for _tag in open_tags)
        pieces.append(prefix + body)
    return pieces


# The space above a code block's first line and below its last, in ems of the
# block's own type, so a block set smaller is not padded as if it were not.
# At the default 8.5 pt it comes to 8 pt.
CODE_VERTICAL_PADDING_EM = 8 / 8.5


def _highlighted_code_table(
    lines: list[str],
    language: str,
    style: ParagraphStyle,
    black_text: bool,
    highlight_lines: frozenset[int],
    width: float,
) -> Table:
    """One table row per source line, so highlighted lines can be shaded."""
    markup: list[str] | None = None
    if language and _PYGMENTS_AVAILABLE and not black_text:
        try:
            markup = highlight_to_xpre_lines("\n".join(lines), language)
        except Exception:
            markup = None

    columns = code_columns(style)
    rows: list[list[Flowable]] = []
    # Source line number -> the physical rows it occupies, so a highlight still
    # covers the whole of a line that had to wrap.
    row_span: dict[int, tuple[int, int]] = {}
    for index, line in enumerate(lines):
        start_row = len(rows)
        if markup is not None and index < len(markup):
            for piece in wrap_code_markup(markup[index], columns):
                rows.append([XPreformatted(piece or " ", style)])
        else:
            for piece in wrap_code_line(line, columns):
                rows.append([Preformatted(piece or " ", style)])
        if len(rows) == start_row:
            rows.append([Preformatted(" ", style)])
        row_span[index + 1] = (start_row, len(rows) - 1)

    commands = [
        ("BACKGROUND", (0, 0), (-1, -1), CODE_FILL),
        ("LEFTPADDING", (0, 0), (-1, -1), 10),
        ("RIGHTPADDING", (0, 0), (-1, -1), 10),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]
    for number in sorted(highlight_lines):
        span = row_span.get(number)
        if span is not None:
            first, last = span
            commands.append(
                ("BACKGROUND", (0, first), (-1, last), CODE_HIGHLIGHT_FILL)
            )
    # Breathing room at the block's edges only, so the lines stay on the
    # monospace grid in between.
    padding = style.fontSize * CODE_VERTICAL_PADDING_EM
    commands.append(("TOPPADDING", (0, 0), (-1, 0), padding))
    commands.append(("BOTTOMPADDING", (0, len(rows) - 1), (-1, len(rows) - 1), padding))
    table = Table(rows, colWidths=[width])
    table.setStyle(TableStyle(commands))
    return table


def code_block(
    lines: list[str],
    language: str,
    style: ParagraphStyle,
    *,
    black_text: bool = False,
    highlight_lines: frozenset[int] = frozenset(),
) -> Table:
    # Preserve whitespace and line breaks exactly. With no language tag, use a
    # plain Preformatted (mono font, no colors). With a language tag, run the
    # source through Pygments to produce XPreformatted markup with per-token
    # <font color="..."> spans. Unknown languages fall back to plain rendering.
    text = "\n".join(lines)
    columns = code_columns(style)

    def _plain_cell() -> Flowable:
        wrapped = [piece for line in lines for piece in wrap_code_line(line, columns)]
        return Preformatted("\n".join(wrapped), style)

    cell: Flowable
    if language and _PYGMENTS_AVAILABLE and not black_text:
        try:
            # Lex the ORIGINAL text, then wrap the resulting markup. Wrapping
            # first would hand the lexer broken strings and identifiers.
            wrapped = [
                piece
                for line_markup in highlight_to_xpre_lines(text, language)
                for piece in wrap_code_markup(line_markup, columns)
            ]
            cell = XPreformatted("\n".join(wrapped), style)
        except ClassNotFound:
            # No lexer for this tag: render it as plain code rather than
            # failing, since the fence is still readable content.
            cell = _plain_cell()
        except Exception:
            # A lexer that chokes on its input must not cost the whole
            # document. Same fallback, deliberately broad.
            cell = _plain_cell()
    else:
        cell = _plain_cell()
    width = block_width()
    if highlight_lines:
        # One row per line, so a called-out line can carry its own background
        # across the full block width. A single cell cannot: `backColor` on a
        # font tag stops at the end of the glyphs.
        table = _highlighted_code_table(lines, language, style, black_text, highlight_lines, width)
    else:
        # The block is one row for its background and padding. Allow splitting
        # inside that row so Preformatted/XPreformatted can paginate long code.
        table = Table([[cell]], colWidths=[width], splitInRow=1)
        padding = style.fontSize * CODE_VERTICAL_PADDING_EM
        table.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, -1), CODE_FILL),
                    ("LEFTPADDING", (0, 0), (-1, -1), 10),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 10),
                    ("TOPPADDING", (0, 0), (-1, -1), padding),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), padding),
                ]
            )
        )
    table.hAlign = "LEFT"
    table.spaceBefore = _space(6)
    table.spaceAfter = _space(12)
    return table


# A ```mermaid fence is a diagram, not code. Rendering needs a headless
# browser, so it goes out to mermaid-cli; when that is unavailable the fence
# degrades to its own source rather than disappearing.
MERMAID_FENCE_LANGUAGES = ("mermaid",)

# Render at 3x and scale down in the PDF, so the diagram stays sharp in print
# instead of resampling a screen-resolution bitmap.
MERMAID_SCALE = 3

# mermaid lays a diagram out inside a viewport and shrinks the whole drawing,
# type included, when it does not fit. At the 800px default a diagram with
# descriptive labels is squashed before this tool ever sees it, and that shrink
# then compounds with the fit-to-page scaling below. A wide viewport lets the
# natural layout happen, so exactly one scaling decides the printed size.
MERMAID_VIEWPORT_WIDTH = 2000
MERMAID_TIMEOUT_SECONDS = 120


def find_mermaid_renderer() -> list[str] | None:
    """The argv prefix that renders a `.mmd` file, or None when none is usable.

    Prefers the copy `install.sh` puts in the clone, so a rendered document
    does not depend on what happens to be on `$PATH`.
    """
    local = Path(__file__).resolve().parent / "node_modules" / ".bin" / "mmdc"
    if local.is_file() and os.access(local, os.X_OK):
        return [str(local)]
    on_path = shutil.which("mmdc")
    if on_path:
        return [on_path]
    npx = shutil.which("npx")
    if npx:
        return [npx, "-y", "@mermaid-js/mermaid-cli"]
    return None


def render_mermaid(source: str) -> ImageReader | None:
    """Render mermaid source to an in-memory PNG, or None when that fails.

    The bytes are read back and the scratch directory deleted before returning,
    because ReportLab opens an image lazily at build time and would otherwise
    depend on a temp file outliving this call.
    """
    renderer = find_mermaid_renderer()
    if renderer is None:
        return None
    scratch = Path(tempfile.mkdtemp(prefix="markdown-to-pdf-mermaid-"))
    try:
        diagram = scratch / "diagram.mmd"
        png = scratch / "diagram.png"
        diagram.write_text(source, encoding="utf-8")
        try:
            subprocess.run(
                [
                    *renderer,
                    "-i", str(diagram),
                    "-o", str(png),
                    "-b", "white",
                    "-s", str(MERMAID_SCALE),
                    "-w", str(MERMAID_VIEWPORT_WIDTH),
                ],
                check=True,
                capture_output=True,
                timeout=MERMAID_TIMEOUT_SECONDS,
            )
        except (subprocess.SubprocessError, OSError):
            return None
        if not png.is_file():
            return None
        return ImageReader(io.BytesIO(png.read_bytes()))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def mermaid_fit(width: float, height: float, reserved_height: float = 0.0) -> float:
    """Scale that makes a diagram as large as the page allows.

    Deliberately NOT capped at 1.0. A diagram is a figure, not a screenshot:
    printing one at whatever pixel size mermaid happened to emit is what made
    labels smaller than body text on one page and larger on the next. Filling
    the text block makes the printed size a property of the diagram's aspect
    ratio alone, which is the thing an author can actually control, and it is
    what lets a diagram carry descriptive labels and take a whole page.

    `reserved_height` is the space its caption and glossary need. A figure is
    the drawing plus whatever explains it, so the drawing gets the page minus
    that, never the whole page.
    """
    if width <= 0 or height <= 0:
        return 1.0
    available = max(CONTENT_HEIGHT - reserved_height, 1.0)
    return min(CONTENT_WIDTH / width, available / height)


def mermaid_block(
    lines: list[str], style: ParagraphStyle, *, black_text: bool = False
) -> Flowable:
    """A rendered mermaid diagram, or its source when rendering is impossible."""
    source = "\n".join(lines)
    reader = render_mermaid(source)
    if reader is None:
        print(
            _color(
                "warning: could not render a mermaid diagram; printing its "
                "source instead. Run ./install.sh to provision the renderer.",
                _Color.YELLOW,
                stream=sys.stderr,
            ),
            file=sys.stderr,
        )
        return code_block(lines, "", style, black_text=black_text)

    native_width, native_height = reader.getSize()
    # The PNG is MERMAID_SCALE times its natural size, so undo that before
    # fitting, or every diagram renders three times too large.
    width = native_width / MERMAID_SCALE
    height = native_height / MERMAID_SCALE
    fit = mermaid_fit(width, height)
    # `reader.fileName` is the in-memory buffer the reader wrapped; Image
    # takes any object with `.read`, and seeks it itself.
    diagram = Image(reader.fileName, width=width * fit, height=height * fit)
    diagram.hAlign = "LEFT"
    diagram.spaceBefore = _space(6)
    diagram.spaceAfter = _space(12)
    # `group_diagram_figures` re-fits this once it knows how much room the
    # caption and glossary need, which is not knowable here.
    diagram._mermaid_natural_size = (width, height)
    return diagram


# A figure is the diagram plus whatever explains it: the caption, and the
# glossary a diagram with abbreviated labels has to carry. Splitting those
# across a page break makes the reader hold labels in their head while they
# turn the page to find the definitions, which is exactly what the glossary
# exists to avoid.
#
# The drawing therefore gets the page MINUS its explanation, and the whole
# group is kept on one page. Past a floor the explanation is shrunk instead of
# the drawing, because a diagram scaled below roughly a third of the page stops
# being readable and a caption at 8pt does not.
MIN_DIAGRAM_HEIGHT_FRACTION = 0.34
MIN_CAPTION_FONT_SIZE = 7.0

# Room left below a figure. A group that needs the entire content height can
# only be placed on a completely empty page, and ReportLab's KeepTogether
# answers that by giving up and splitting rather than by emitting a blank page
# first. The slack also absorbs the small amount `_measure` cannot see, such as
# a paragraph's last-line leading.
FIGURE_SLACK = 18.0

# How far past the diagram to look for its explanation. Long enough for a
# "Where:" lead-in, a glossary list, and the caption; short enough that a
# diagram with no caption cannot swallow the section that follows it.
_FIGURE_LOOKAHEAD = 4

_CAPTION_RE = re.compile(r"^<i>.*</i>$", re.S)


def is_diagram_caption(flowable: Flowable) -> bool:
    """Whether a flowable is a figure caption: one wholly italic body line."""
    if not isinstance(flowable, Paragraph):
        return False
    if getattr(flowable.style, "name", "") != "MDBody":
        return False
    return bool(_CAPTION_RE.match(str(getattr(flowable, "text", "")).strip()))


def _may_explain_a_diagram(flowable: Flowable) -> bool:
    """Whether a flowable could be part of a figure's explanation."""
    if isinstance(flowable, ListFlowable):
        return True
    if isinstance(flowable, Paragraph):
        return getattr(flowable.style, "name", "") == "MDBody"
    return False


# What to assume a flowable costs when it cannot be measured. Deliberately not
# zero: under-reserving overflows the page and splits the figure, which is the
# defect this whole pass exists to prevent, while over-reserving only makes the
# drawing a little smaller.
_UNMEASURABLE_HEIGHT = 60.0


def _flowable_height(flowable: Flowable, width: float) -> float:
    """Height one flowable needs at `width`, without a canvas.

    A `ListFlowable` is summed from its items rather than wrapped: its own
    `wrap` reaches for `self.canv`, which does not exist until the document is
    building, and swallowing that made a glossary cost nothing.
    """
    if isinstance(flowable, ListFlowable):
        indent = getattr(flowable, "_leftIndent", None) or 18.0
        inner = max(width - indent, 1.0)
        total = 0.0
        for item in getattr(flowable, "_content", []):
            for child in getattr(item, "_flowables", None) or [item]:
                total += _flowable_height(child, inner)
        return total
    try:
        _width, height = flowable.wrap(width, CONTENT_HEIGHT)
        return height
    except Exception:
        return _UNMEASURABLE_HEIGHT


def _measure(flowables: list[Flowable]) -> float:
    """Total height these flowables need at the full content width."""
    return sum(
        _flowable_height(flowable, CONTENT_WIDTH)
        + getattr(flowable, "spaceBefore", 0)
        + getattr(flowable, "spaceAfter", 0)
        for flowable in flowables
    )


def _shrink_caption(flowables: list[Flowable], scale: float) -> list[Flowable]:
    """The explanation with its type scaled down, bounded by legibility.

    Returns new flowables rather than mutating. Two reasons, both of which bit:
    `MDBody` is a single shared ParagraphStyle object, so squeezing one caption
    in place would shrink every paragraph in the document; and a Paragraph
    parses its text against its style at construction, so swapping `.style`
    afterwards changes the reported size without changing the layout.

    Anything that is not a Paragraph is returned untouched. The caller's floor
    then simply is not reached, which costs a page break rather than
    correctness.
    """
    rebuilt: list[Flowable] = []
    for flowable in flowables:
        if is_figure_caption_box(flowable):
            lines, styles, parse_options = flowable._figure_caption_source
            rebuilt.append(
                figure_caption_box(lines, styles, scale=scale, **parse_options)
            )
            continue
        style = getattr(flowable, "style", None)
        if not isinstance(flowable, Paragraph) or style is None:
            rebuilt.append(flowable)
            continue
        size = max(MIN_CAPTION_FONT_SIZE, style.fontSize * scale)
        shrunk = copy.deepcopy(style)
        shrunk.name = f"{style.name}Figure"
        shrunk.leading = style.leading * (size / style.fontSize)
        shrunk.fontSize = size
        rebuilt.append(Paragraph(flowable.text, shrunk))
    return rebuilt


def group_diagram_figures(
    story: list[Flowable], styles: dict[str, ParagraphStyle]
) -> list[Flowable]:
    """Bind every mermaid diagram to its explanation and keep the two together.

    Runs over the finished story rather than inside the parser, because the
    height a caption needs can only be measured once it is a flowable.
    """
    grouped: list[Flowable] = []
    heading_names = {styles[key].name for key in ("title", "h2", "h3", "h4", "h5", "h6")}
    index = 0
    while index < len(story):
        flowable = story[index]
        natural = getattr(flowable, "_mermaid_natural_size", None)
        boxed = index + 1 < len(story) and is_figure_caption_box(story[index + 1])
        if natural is None:
            # An image is not re-fitted, but it keeps its caption box.
            if boxed and isinstance(flowable, Image):
                grouped.append(KeepTogether([flowable, story[index + 1]]))
                index += 2
                continue
            grouped.append(flowable)
            index += 1
            continue

        # Collect forward to the caption. A heading, a table, or another
        # diagram ends the search, and so does running out of lookahead.
        explanation: list[Flowable] = []
        cursor = index + 1
        if boxed:
            explanation = [story[index + 1]]
            cursor = index + 2
        while not boxed and cursor < len(story) and len(explanation) < _FIGURE_LOOKAHEAD:
            candidate = story[cursor]
            if not _may_explain_a_diagram(candidate):
                explanation = []
                break
            explanation.append(candidate)
            cursor += 1
            if is_diagram_caption(candidate):
                break
        else:
            if not boxed:
                explanation = []
        if explanation and not boxed and not is_diagram_caption(explanation[-1]):
            explanation = []

        # keepWithNext alone cannot fit a heading plus a full-page diagram.
        # Reserve the heading's height as part of the figure, even without a
        # caption, instead of leaving a page containing only the heading.
        headings = []
        while (grouped and isinstance(grouped[-1], Paragraph)
               and grouped[-1].style.name in heading_names):
            headings.insert(0, grouped.pop())
        if not explanation:
            cursor = index + 1
        if not explanation and not headings:
            grouped.append(flowable)
            index += 1
            continue

        width, height = natural
        # The drawing's own spacing is part of what the figure costs the page.
        own_spacing = getattr(flowable, "spaceBefore", 0) + getattr(
            flowable, "spaceAfter", 0
        )
        heading_height = _measure(headings)
        reserved = heading_height + _measure(explanation) + own_spacing + FIGURE_SLACK
        floor = MIN_DIAGRAM_HEIGHT_FRACTION * CONTENT_HEIGHT
        if CONTENT_HEIGHT - reserved < floor:
            # The explanation is what has to give. Shrink it enough to leave
            # the drawing its floor, then re-measure.
            room = max(CONTENT_HEIGHT - floor - heading_height - own_spacing - FIGURE_SLACK, 1.0)
            explanation = _shrink_caption(explanation, room / max(reserved, 1.0))
            reserved = heading_height + _measure(explanation) + own_spacing + FIGURE_SLACK
        fit = mermaid_fit(width, height, reserved_height=reserved)
        # An explanation too long to shrink into the room left over must not
        # crush the drawing it explains. The drawing keeps its floor, and the
        # group, now taller than a page, lets the explanation run on.
        fit = max(fit, min(floor / height, CONTENT_WIDTH / width))
        flowable.drawWidth = width * fit
        flowable.drawHeight = height * fit

        grouped.append(KeepTogether([*headings, flowable, *explanation]))
        index = cursor
    return grouped


def _resolve_local_image_path(target: str, base_dir: str | None) -> Path:
    """Resolve one local image target without initiating network access."""
    cleaned_target = target.strip()
    if cleaned_target.startswith("<") and cleaned_target.endswith(">"):
        cleaned_target = cleaned_target[1:-1].strip()
    if _URI_SCHEME_RE.match(cleaned_target):
        raise ValueError(
            f"Image target must be a local image path: {cleaned_target}"
        )
    image_path = Path(cleaned_target)
    if not image_path.is_absolute() and base_dir is not None:
        image_path = Path(base_dir) / image_path
    return image_path.resolve()


def local_image_block(target: str, base_dir: str | None = None) -> Image:
    """Build a fitted image flowable from a local Markdown image target."""
    if base_dir is None:
        base_dir = _LINK_BASE_DIR
    image_path = _resolve_local_image_path(target, base_dir)
    if not image_path.is_file():
        raise FileNotFoundError(f"Image file not found: {image_path}")
    try:
        reader = ImageReader(str(image_path))
        native_width, native_height = reader.getSize()
    except (OSError, ValueError) as error:
        raise ValueError(f"Could not read image file: {image_path}") from error
    fit = min(
        block_width() / native_width,
        CONTENT_HEIGHT / native_height,
        1.0,
    )
    image = Image(
        str(image_path),
        width=native_width * fit,
        height=native_height * fit,
    )
    image.hAlign = "LEFT"
    image.spaceBefore = _space(6)
    image.spaceAfter = _space(12)
    return image


def blockquote(text: str, style: ParagraphStyle) -> Table:
    cell = Paragraph(inline_markup(text), style)
    table = Table([[cell]], colWidths=[PAGE_WIDTH - LEFT_MARGIN - RIGHT_MARGIN - _BLOCK_INDENT])
    table.setStyle(
        TableStyle(
            [
                ("LINEBEFORE", (0, 0), (0, -1), 3.0, SECTION_BLUE),
                ("LEFTPADDING", (0, 0), (-1, -1), 14),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    table.hAlign = "LEFT"
    table.spaceBefore = _space(4)
    table.spaceAfter = _space(12)
    return table


_TABLE_SEPARATOR_CELL_RE = re.compile(r":?-+:?")


def _is_table_separator(line: str) -> bool:
    """True if `line` is a GFM table separator row like `|---|:--:|---:|`.

    Requires a leading pipe to keep the rule unambiguous; a bare `---` is
    still rendered as a horizontal rule by the existing parser.
    """
    stripped = line.strip()
    if not stripped.startswith("|"):
        return False
    cells = _parse_table_row(stripped)
    if not cells:
        return False
    for cell in cells:
        if not cell or not _TABLE_SEPARATOR_CELL_RE.fullmatch(cell):
            return False
    return True


def _split_table_cells(line: str) -> list[str]:
    """Split a GFM table row on *unescaped* pipes, keeping the escapes.

    A backslash escapes the next character, so `\\|` is a literal pipe inside a
    cell and `\\\\` is a literal backslash whose trailing pipe still separates.
    Splitting naively on `|` is what lets a title like `Opinion \\| Three
    minutes on Sudan` shift every later cell one column to the right and invent
    a phantom column at the end of the table.
    """
    cells: list[str] = []
    current: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == "\\" and i + 1 < n:
            current.append(ch)
            current.append(line[i + 1])
            i += 2
            continue
        if ch == "|":
            cells.append("".join(current))
            current = []
            i += 1
            continue
        current.append(ch)
        i += 1
    cells.append("".join(current))
    return cells


def _unescape_table_cell(cell: str) -> str:
    """Resolve the two escapes table splitting depends on: `\\|` and `\\\\`.

    Every other backslash escape is left for the inline-markup pass, which
    treats them literally — this only undoes what row splitting had to read.
    """
    return re.sub(r"\\([\\|])", r"\1", cell)


def _parse_table_row(line: str) -> list[str]:
    """Split a GFM table row into cell strings. Outer pipes are stripped."""
    cells = _split_table_cells(line.strip())
    # Drop the empty cells produced by the optional leading/trailing pipes.
    if cells and not cells[0].strip():
        cells = cells[1:]
    if cells and not cells[-1].strip():
        cells = cells[:-1]
    return [_unescape_table_cell(cell.strip()) for cell in cells]


def _parse_table_alignments(separator_line: str) -> list[str]:
    """Return a list of `LEFT` / `RIGHT` / `CENTER` per column."""
    cells = _parse_table_row(separator_line)
    alignments = []
    for cell in cells:
        left = cell.startswith(":")
        right = cell.endswith(":")
        if left and right:
            alignments.append("CENTER")
        elif right:
            alignments.append("RIGHT")
        else:
            alignments.append("LEFT")
    return alignments


def _apply_width_floor(
    widths: Sequence[float],
    available: float,
    floor: float,
) -> list[float]:
    """Raise every column to `floor`, paying for it from columns that have room.

    A column narrower than its own cell padding leaves negative room for the
    cell's content, and ReportLab raises rather than clipping ("flowable given
    negative availWidth"). The floor is therefore a hard layout requirement, not
    a preference.

    Water-filling: share `available` out in proportion to the incoming widths,
    pin any column that lands under `floor`, and redistribute what is left among
    the rest. Each pass pins at least one more column, so it settles in at most
    one pass per column, and the result always sums to `available`.

    When even `floor` per column does not fit, every column gets `floor` and the
    table overflows the text block. That is visible and recoverable; a crash is
    neither.
    """
    n_cols = len(widths)
    if n_cols == 0 or floor <= 0:
        return [float(w) for w in widths]
    if n_cols * floor >= available:
        return [floor] * n_cols

    base = [max(0.0, float(w)) for w in widths]
    pinned = [False] * n_cols
    for _ in range(n_cols):
        free = [i for i in range(n_cols) if not pinned[i]]
        if not free:
            return [floor] * n_cols
        budget = available - floor * (n_cols - len(free))
        total_free = sum(base[i] for i in free)
        if total_free <= 0:
            share = budget / len(free)
            out = [floor if pinned[i] else share for i in range(n_cols)]
        else:
            out = [
                floor if pinned[i] else budget * (base[i] / total_free)
                for i in range(n_cols)
            ]
        starved = [i for i in free if out[i] < floor]
        if not starved:
            return out
        for i in starved:
            pinned[i] = True
    return [floor] * n_cols


def fit_column_widths(
    min_widths: Sequence[float],
    max_widths: Sequence[float],
    available: float,
    *,
    floor: float = 0.0,
) -> list[float]:
    """Distribute `available` points across columns from their content widths.

    `max_widths[i]` is the width column *i* needs to render its widest cell on
    one line; `min_widths[i]` is the width of its longest unbreakable word (the
    narrowest it can get without clipping). Pure arithmetic, no ReportLab;
    measuring lives in `_fit_table`.

    Three cases:

    - **Everything fits** — each column gets its natural width and the leftover
      slack is shared out in proportion to those widths, so the table still
      spans the text block instead of ending raggedly mid-page.
    - **Too wide** — the shortfall is charged to each column in proportion to
      how much slack it has (`max - min`), so a one-digit `#` column keeps its
      width and a prose column absorbs the wrapping.
    - **Even the minimums don't fit** — split in proportion to the minimums and
      let the cells wrap; there is no width that avoids it.

    `floor` is the narrowest a column may end up. Pass the cell's padding plus a
    little room for content: proportional splitting can otherwise hand a
    one-character column less width than its own padding, which makes ReportLab
    raise. It defaults to 0, leaving the three cases above untouched.

    The returned widths always sum to `available`.
    """
    n_cols = len(max_widths)
    if n_cols == 0:
        return []
    even = [available / n_cols] * n_cols
    mins = [max(0.0, min(float(lo), float(hi))) for lo, hi in zip(min_widths, max_widths)]
    maxs = [max(0.0, float(hi)) for hi in max_widths]

    total_max = sum(maxs)
    if total_max <= 0:
        return _apply_width_floor(even, available, floor)

    if total_max <= available:
        slack = available - total_max
        widths = [w + slack * (w / total_max) for w in maxs]
        return _apply_width_floor(widths, available, floor)

    total_min = sum(mins)
    if total_min >= available:
        widths = even if total_min <= 0 else [available * (w / total_min) for w in mins]
        return _apply_width_floor(widths, available, floor)

    flex = total_max - total_min
    shortfall = total_max - available
    widths = [hi - shortfall * ((hi - lo) / flex) for lo, hi in zip(mins, maxs)]
    return _apply_width_floor(widths, available, floor)


_TAG_RE = re.compile(r"<[^>]+>")


def _visible_cell_text(cell: str) -> str:
    """The text a cell actually shows: markdown resolved, markup tags removed.

    Runs the same `inline_markup` the cell will be rendered with, so a link
    measures as its label (not its URL) and emphasis markers don't count.
    """
    return html.unescape(_TAG_RE.sub("", inline_markup(cell)))


# A bare URL in a table cell. Inside one, a break may also follow a hyphen,
# dot, underscore, question mark or equals sign, because a long slug between
# two slashes would otherwise run off the page or starve its neighbours.
_TABLE_URL_RE = re.compile(r"(?:https?://|www\.)[^\s<]+")
_TABLE_URL_BREAK_RE = re.compile(r"([-._?=/])(?=\S)")
# Only where text follows: a zero-size space beside a real one merges with it,
# which turned "BIPA / CUBI" into "BIPA /CUBI".
_TABLE_SLASH_BREAK_RE = re.compile(r"/(?=\S)")
_ZERO_SIZE_BREAK = '<font size="0"> </font>'


def _table_text_breaks(text: str) -> str:
    """Add break opportunities to one text node of a table cell."""
    pieces = []
    last = 0
    for match in _TABLE_URL_RE.finditer(text):
        pieces.append(_TABLE_SLASH_BREAK_RE.sub("/" + _ZERO_SIZE_BREAK, text[last:match.start()]))
        pieces.append(_TABLE_URL_BREAK_RE.sub(r"\1" + _ZERO_SIZE_BREAK, match.group(0)))
        last = match.end()
    pieces.append(_TABLE_SLASH_BREAK_RE.sub("/" + _ZERO_SIZE_BREAK, text[last:]))
    return "".join(pieces)


def _table_markup(cell: str, font_size: float) -> str:
    """Allow breaks at slashes, and inside URLs, without a visible gap or hyphen.

    ReportLab does not recognize zero-width spaces as word boundaries. A
    zero-size space provides that boundary, including inside styled links and
    code, without changing their appearance. Only text nodes are transformed.
    Keep inline code at the same readable floor as the surrounding table.
    """
    markup = inline_markup(cell)
    code_size = f'size="{max(MIN_TABLE_FONT_SIZE, font_size - 2):g}"'
    return "".join(
        part.replace('size="-2"', code_size) if part.startswith("<")
        else _table_text_breaks(part)
        for part in re.split(r"(<[^>]+>)", markup)
    )


def _fit_table(
    header: list[str], rows: list[list[str]], styles: dict[str, ParagraphStyle],
    padding: float,
) -> tuple[list[list[Paragraph]], list[float]]:
    """Find widths from actual line breaks, then retry at smaller type sizes.

    Each multiword body cell targets at least two source words per rendered
    line, including its final line. Single-word labels, numbers, and empty
    cells are exempt; headers must fit whole words. Binary searches find each
    column's required width before any font reduction. At the readable floor,
    bounded pairwise width transfers minimize density deficits and row height.
    Measuring fresh paragraphs is essential: ReportLab mutates wrapped frags.
    """
    has_header = any(cell.strip() for cell in header)
    source = ([header] if has_header else []) + rows
    if not source:
        source = [[""] * len(header)]
    word_counts = [[len(_visible_cell_text(cell).split()) for cell in row] for row in source]
    size = max(MIN_TABLE_FONT_SIZE, styles["table_cell"].fontSize)
    n_cols = len(header)
    available = block_width()

    while True:
        cell_styles = {}
        for key in ("table_cell", "table_header"):
            style = copy.copy(styles[key])
            style.fontSize = size
            # Reduce both the glyph size and the interline gap, retaining a
            # readable 4pt gap. Unchanged-size tables retain their leading.
            style.leading = max(size + 4, styles[key].leading - 2 * (styles[key].fontSize - size))
            # Never use ReportLab's character-by-character emergency wrapping.
            style.splitLongWords = 0
            style.spaceShrinkage = 0
            style.hyphenationLang = ""
            style.uriWasteReduce = 0
            # Existing hyphens are safe body breakpoints. Header words remain
            # intact, even where the source contains discretionary hyphens.
            style.embeddedHyphenation = 1 if key == "table_cell" else 0
            cell_styles[key] = style
        data = [
            [Paragraph(_table_markup(cell.replace("\u00ad", "") if has_header and r == 0 else cell, size),
                       cell_styles["table_header" if has_header and r == 0 else "table_cell"])
             for cell in row]
            for r, row in enumerate(source)
        ]

        @lru_cache(maxsize=8192)
        def measure(col: int, width: float) -> tuple[float, float, tuple[float, ...]]:
            overflow = deficit = 0.0
            heights = []
            for r, row in enumerate(data):
                cell = row[col]
                p = Paragraph(cell.text, cell.style)
                _, height = p.wrap(max(MIN_CELL_CONTENT_WIDTH, width - padding), CONTENT_HEIGHT)
                lines = p.blPara.lines
                overflow += sum(max(0.0, -(line[0] if p.blPara.kind == 0 else line.extraSpace))
                                for line in lines)
                words = word_counts[r][col]
                if words >= 2 and not (has_header and r == 0):
                    allowed = max(1, int(words / TABLE_WORDS_PER_LINE))
                    deficit += max(0.0, len(lines) / allowed - 1) ** 2
                heights.append(height)
            return overflow, deficit, tuple(heights)

        floor = padding + MIN_CELL_CONTENT_WIDTH
        # Unwrapped widths use the actual bold/code/emoji fonts, not a plain
        # text approximation. All search bounds include cell padding.
        natural = []
        for col in range(n_cols):
            width = floor
            for row in data:
                p = Paragraph(row[col].text, row[col].style)
                p.wrap(1e6, CONTENT_HEIGHT)
                for line in p.blPara.lines:
                    extra = line[0] if p.blPara.kind == 0 else line.extraSpace
                    width = max(width, 1e6 - extra + padding + 0.02)
            natural.append(width)

        def required(col: int, density: bool) -> float:
            low, high = floor, natural[col]
            if density and measure(col, high)[1] > 0:
                # Explicit hard breaks cannot be fixed by widening a column.
                return max(high, available + 1)
            while high - low > 0.1:
                mid = (low + high) / 2
                overflow, deficit, _ = measure(col, mid)
                if overflow <= 0.001 and (not density or deficit == 0):
                    high = mid
                else:
                    low = mid
            return high

        targets = [required(col, True) for col in range(n_cols)]
        feasible = sum(targets) <= available
        if not feasible and size > MIN_TABLE_FONT_SIZE:
            size = max(MIN_TABLE_FONT_SIZE, size - TABLE_FONT_STEP)
            continue

        minimums = targets if feasible else [required(col, False) for col in range(n_cols)]
        widths = fit_column_widths(minimums, natural if feasible else targets, available, floor=floor)
        # If even intact words cannot fit, preserve them and choose the least
        # overflow rather than silently slicing them into arbitrary fragments.
        lower = minimums if sum(minimums) <= available else [floor] * n_cols

        def score(candidate: list[float]) -> tuple[float, float, float]:
            metrics = [measure(c, round(w, 5)) for c, w in enumerate(candidate)]
            height = sum(max(m[2][r] for m in metrics) for r in range(len(data)))
            density = sum(m[1] for m in metrics)
            return (round(sum(m[0] for m in metrics), 4),
                    round(density + 0.03 * height / cell_styles["table_cell"].leading, 6), height)

        best = score(widths)
        # Transfer spare width toward columns that shorten the tallest cells.
        # Several step sizes escape coarse allocations while bounding work.
        for step in (8.0, 4.0, 2.0, 0.5):
            for _ in range(2 * n_cols):
                winner, winner_score = None, best
                for donor in range(n_cols):
                    if widths[donor] - step < lower[donor]:
                        continue
                    for recipient in range(n_cols):
                        if donor == recipient:
                            continue
                        candidate = widths[:]
                        candidate[donor] -= step
                        candidate[recipient] += step
                        candidate_score = score(candidate)
                        if candidate_score < winner_score:
                            winner, winner_score = candidate, candidate_score
                if winner is None:
                    break
                widths, best = winner, winner_score
        return data, widths


class _ReadableTable(Table):
    """Keep ordinary rows whole; split only rows taller than a fresh page."""

    def split(self, availWidth, availHeight):
        self.splitInRow = 0
        parts = super().split(availWidth, availHeight)
        if parts:
            return parts
        header_rows = self.repeatRows
        frame_height = getattr(getattr(self, "_frame", None), "_aH", CONTENT_HEIGHT)
        if (len(self._rowHeights) > header_rows
                and sum(self._rowHeights[:header_rows + 1]) > frame_height):
            self.splitInRow = 1
            return super().split(availWidth, availHeight)
        return []


# Agenda tables are layout grids a reader scans, not studies, so their type
# drops below body size. `_fit_table` lowers the leading with the size, down to
# its readable floor, and never sets type below MIN_TABLE_FONT_SIZE.
AGENDA_TABLE_SHRINK = 1.5


def _agenda_table_styles(styles: dict[str, ParagraphStyle]) -> dict[str, ParagraphStyle]:
    """Copies of the table styles set AGENDA_TABLE_SHRINK points smaller."""
    shrunk = dict(styles)
    for key in _SMALL_TABLE_STYLES:
        style = copy.copy(styles[key])
        style.fontSize = max(MIN_TABLE_FONT_SIZE, styles[key].fontSize - AGENDA_TABLE_SHRINK)
        style.leading = styles[key].leading - 2 * (styles[key].fontSize - style.fontSize)
        shrunk[key] = style
    return shrunk


def render_table(
    header: list[str],
    rows: list[list[str]],
    alignments: list[str],
    styles: dict[str, ParagraphStyle],
    *,
    borders: bool = True,
    compact: bool = False,
    agenda_tables: bool = False,
) -> Table:
    """Render a GFM table as a ReportLab Table with content-fitted columns.

    Column widths and font size are fitted to measured paragraph line breaks
    by `_fit_table`. Small labels stay narrow while prose receives enough room
    to read naturally. The table spans the usable frame width.

    If every header cell is empty (a common pattern when the user wants a
    pure-grid layout — GFM requires a header row but the user has nothing
    to put in it), the header row is omitted entirely so the table reads
    as a clean grid of body cells.

    With `borders=False`, the cell grid is suppressed for a frameless
    layout. Padding and header-fill (if any) still apply.

    With `compact=True`, the per-cell top/bottom padding is tightened so
    multi-row reference tables (e.g. the agenda's "Today's habits" grid)
    take less vertical space. The trade-off is a more constrained look,
    which is acceptable for reference grids but not for body tables; the
    flag is opt-in per render.

    With `agenda_tables=True`, the table's left padding goes to zero so
    cells in the dense Today's habits / Completed today grids align with
    the page-left margin, its type drops AGENDA_TABLE_SHRINK points, and
    cells lose their vertical padding, so an agenda's layout grids stay
    short. Agenda-only by construction (wired exclusively from `--agenda`);
    other callers' tables are untouched.
    """
    n_cols = max(len(header), max((len(r) for r in rows), default=0), 1)
    header = header + [""] * (n_cols - len(header))
    rows = [r + [""] * (n_cols - len(r)) for r in rows]
    alignments = alignments + ["LEFT"] * (n_cols - len(alignments))

    header_is_empty = all(not cell.strip() for cell in header)
    vertical_pad, horizontal_pad = _DENSITY.table_padding
    top_pad, bot_pad = (0, 0) if agenda_tables else (1, 1) if compact else (vertical_pad, vertical_pad)
    if agenda_tables:
        styles = _agenda_table_styles(styles)
    left_pad = 0 if agenda_tables else horizontal_pad
    right_pad = horizontal_pad
    data, col_widths = _fit_table(header, rows, styles, left_pad + right_pad)
    table_style: list = [
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), left_pad),
        ("RIGHTPADDING", (0, 0), (-1, -1), right_pad),
        ("TOPPADDING", (0, 0), (-1, -1), top_pad),
        ("BOTTOMPADDING", (0, 0), (-1, -1), bot_pad),
    ]
    if borders:
        table_style.append(("GRID", (0, 0), (-1, -1), 0.5, TABLE_BORDER))
    if not header_is_empty and borders:
        table_style.append(("BACKGROUND", (0, 0), (-1, 0), TABLE_HEADER_FILL))
    align_map = {"LEFT": "LEFT", "RIGHT": "RIGHT", "CENTER": "CENTER"}
    for col_idx, align in enumerate(alignments):
        table_style.append(("ALIGN", (col_idx, 0), (col_idx, -1), align_map[align]))

    table = _ReadableTable(data, colWidths=col_widths, repeatRows=0 if header_is_empty else 1)
    table.setStyle(TableStyle(table_style))
    table.hAlign = "LEFT"
    table.spaceBefore = 2 if compact else _space(6)
    table.spaceAfter = 4 if compact else _space(12)
    return table


class HtmlTableCell:
    """One `<th>` or `<td>` of a raw HTML table: its text, how many columns it
    spans, and whether it is a header cell."""

    def __init__(self, text: str, colspan: int, header: bool) -> None:
        self.text = text
        self.colspan = colspan
        self.header = header

    def __eq__(self, other: object) -> bool:
        return isinstance(other, HtmlTableCell) and (
            (self.text, self.colspan, self.header) == (other.text, other.colspan, other.header)
        )


class _HtmlTableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[HtmlTableCell]] = []
        self._cell: HtmlTableCell | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self.rows.append([])
        elif tag in ("th", "td"):
            if not self.rows:
                self.rows.append([])
            span = dict(attrs).get("colspan") or "1"
            colspan = max(1, int(span)) if span.isdigit() else 1
            self._cell = HtmlTableCell("", colspan, tag == "th")
            self.rows[-1].append(self._cell)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("th", "td") and self._cell is not None:
            self._cell.text = " ".join(self._cell.text.split())
            self._cell = None

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.text += data


def parse_html_table(markup: str) -> list[list[HtmlTableCell]]:
    """The rows of a raw HTML `<table>`. Cell text keeps its inline Markdown,
    and a `colspan` is the only attribute read."""
    parser = _HtmlTableParser()
    parser.feed(markup)
    parser.close()
    return [row for row in parser.rows if row]


def render_html_table(
    rows: list[list[HtmlTableCell]],
    styles: dict[str, ParagraphStyle],
    *,
    borders: bool = True,
    compact: bool = False,
    agenda_tables: bool = False,
) -> Table:
    """Render a raw HTML table like a GFM one, merging each spanned cell.

    A leading row of `<th>` cells is the header row. A spanned cell's text
    sits in its first column and the columns it covers are merged with it.
    """
    n_cols = max(sum(cell.colspan for cell in row) for row in rows)
    grid: list[list[str]] = []
    spans: list[tuple[int, int, int]] = []
    for r, row in enumerate(rows):
        cells: list[str] = []
        for cell in row:
            if cell.colspan > 1:
                spans.append((r, len(cells), min(n_cols, len(cells) + cell.colspan) - 1))
            cells.extend([cell.text] + [""] * (cell.colspan - 1))
        grid.append(cells[:n_cols])
    has_header = all(cell.header for cell in rows[0])
    header, body = (grid[0], grid[1:]) if has_header else ([""] * n_cols, grid)
    table = render_table(header, body, ["LEFT"] * n_cols, styles, borders=borders, compact=compact,
                         agenda_tables=agenda_tables)
    table.setStyle(TableStyle([("SPAN", (start, r), (end, r)) for r, start, end in spans]))
    return table


def flush_paragraph(buffer: list[str], story: list[Flowable], styles: dict[str, ParagraphStyle]) -> None:
    if buffer:
        story.append(paragraph(join_soft_lines(buffer).strip(), styles["body"]))
        buffer.clear()


# Task-list (GFM checkbox) glyphs. Picked to be a matching same-size pair that
# both exist in the monochrome Noto Emoji TTF we ship — the obvious choice
# (U+2610 BALLOT BOX) is missing from that font and renders as a blank glyph,
# so the pair below was chosen instead after inspecting the font's cmap.
# Both codepoints sit in the EMOJI_RE range, so whichever path renders them
# (inline-text via _wrap_emojis, or per-item bullet override via bulletFontName)
# ends up in the emoji font and prints as a real square checkbox.
CHECKBOX_UNCHECKED = "◻"  # U+25FB WHITE MEDIUM SQUARE
CHECKBOX_CHECKED = "☑"    # U+2611 BALLOT BOX WITH CHECK

# Scheduled-anchor line: clock-time prefix followed by " | " and a name. Used
# inside an agenda's Suggested order for items the user can't tick (Zoom,
# walks, lunch, power-down). Matches "7:15 AM | foo", "~12:00 PM | foo",
# "9:00 PM | foo" — leading "~" is optional, AM/PM is required.
SCHEDULED_LINE_RE = re.compile(
    r"^~?\d{1,2}(?::\d{2})?\s*(?:AM|PM|am|pm)\s*\|\s+\S",
)


def flush_bullets(
    buffer: list[tuple[str, str, str | None, int | None]],
    story: list[Flowable],
    styles: dict[str, ParagraphStyle],
    children: Sequence[list[str]] | None = None,
    render_blocks: Callable[[list[str], float], list[Flowable]] | None = None,
) -> None:
    """Emit the buffered items as one list.

    `children` holds, per item, the source lines indented under it (already
    dedented to the item's text column). `render_blocks` turns them into the
    item's own blocks, built `indent` points in, after the item's text.
    """
    if not buffer:
        return

    def item_content(index: int, first: Paragraph, indent: float) -> Flowable | list[Flowable]:
        lines = children[index] if children and index < len(children) else []
        if not lines or render_blocks is None:
            return first
        return [first, *render_blocks(lines, indent)]

    # An item whose last source line carried a hard break has nothing after it
    # to break away from, so the marker would render as a trailing blank line.
    buffer[:] = [
        (kind, text.removesuffix(HARD_BREAK), state, number)
        for kind, text, state, number in buffer
    ]
    ordered = all(kind == "ordered" for kind, _, _, _ in buffer)
    has_checkbox = any(state is not None for _, _, state, _ in buffer)
    all_checkbox = has_checkbox and all(state is not None for _, _, state, _ in buffer)
    # Force-register the emoji font when we have any checkbox items rendered
    # as bullets — the bullet text bypasses _wrap_emojis (which only runs on
    # paragraph body text), so we need to set bulletFontName explicitly.
    checkbox_bullet_font = (
        (_font_for(ord(CHECKBOX_UNCHECKED)) or "Helvetica") if has_checkbox else "Helvetica"
    )

    # Honor the explicit number on the first ordered-list item when present.
    # Lets agendas split an ordered list around plain-text "scheduled" lines
    # while keeping numbering continuous (e.g. items 5, 6, 7 → blank line →
    # plain anchor → 8, 9, 10 instead of restarting at 1).
    start_number = 1
    if ordered and buffer and buffer[0][3] is not None:
        start_number = buffer[0][3]

    # Numbered checkbox lists put the checkbox FIRST and the number INSIDE the
    # text ("☑ 1. foo"), not the auto-numbered bullet ("1. ☑ foo"). The user
    # wants the box on the left so it lines up with the unordered MIT callout
    # above; the number is informational, not the primary handle. We achieve
    # this by switching to bulletType="bullet" and rendering the number as part
    # of the text. Trade-off: ReportLab no longer right-aligns the periods (so
    # "9." and "10." don't form a perfect column), but the visual hierarchy of
    # "checkbox first" matters more than period alignment for a printable plan.
    if ordered and all_checkbox:
        items: list[ListItem] = []
        for index, (_, text, state, _) in enumerate(buffer):
            glyph = CHECKBOX_CHECKED if state == "checked" else CHECKBOX_UNCHECKED
            number = start_number + index
            items.append(
                ListItem(
                    item_content(index, paragraph(f"{number}. {text}", styles["bullet"]), 22),
                    leftIndent=22,
                    bulletFontName=checkbox_bullet_font,
                    bulletFontSize=styles["bullet"].fontSize,
                    bulletColor=BODY_COLOR,
                    value=glyph,
                )
            )
        story.append(
            ListFlowable(
                items,
                bulletType="bullet",  # per-item `value=` provides the actual bullet
                leftIndent=22,
                bulletFontName="Helvetica",
                bulletFontSize=styles["bullet"].fontSize,
                bulletColor=BODY_COLOR,
                spaceBefore=0,
                spaceAfter=_space(4),
            )
        )
        buffer.clear()
        return

    items = []
    for index, (kind, text, state, _) in enumerate(buffer):
        glyph: str | None
        if state == "checked":
            glyph = CHECKBOX_CHECKED
        elif state == "unchecked":
            glyph = CHECKBOX_UNCHECKED
        else:
            glyph = None

        item_kwargs: dict = {
            "leftIndent": 18,
            "bulletFontName": "Helvetica" if ordered else BULLET_FONT,
            "bulletFontSize": styles["bullet"].fontSize,
            "bulletColor": BODY_COLOR,
        }
        display_text = text
        if glyph is not None and ordered:
            # Ordered list with a mix of checkbox and non-checkbox items: keep
            # the auto-number, prepend the checkbox glyph to the text. (The
            # uniform-checkbox case is handled above.) `_wrap_emojis` will
            # wrap the glyph in the emoji font.
            display_text = f"{glyph} {text}"
        elif glyph is not None and not ordered:
            # Unordered + checkbox: replace the bullet point with the checkbox
            # glyph entirely. `value=` on ListItem overrides the bullet text for
            # that single item; bulletFontName must point at the emoji font or
            # Helvetica will render tofu for the ballot-box codepoint.
            item_kwargs["value"] = glyph
            item_kwargs["bulletFontName"] = checkbox_bullet_font

        first = paragraph(display_text, styles["bullet"])
        items.append(ListItem(item_content(index, first, item_kwargs["leftIndent"]), **item_kwargs))

    list_kwargs = {
        "bulletType": "1" if ordered else "bullet",
        "leftIndent": 18,
        # Unordered lists draw `•` from this font, so it must be the one that
        # encodes the bullet at a code every extractor can decode.
        "bulletFontName": "Helvetica" if ordered else BULLET_FONT,
        "bulletFontSize": styles["bullet"].fontSize,
        "bulletColor": BODY_COLOR,
        "spaceBefore": 0,
        "spaceAfter": _space(12),
    }
    if ordered:
        # `start` controls the first number for ordered lists. When passed to an
        # unordered list, ReportLab uses it as the bullet glyph itself, which
        # renders every bullet as the literal "1".
        list_kwargs["start"] = str(start_number)
    story.append(ListFlowable(items, **list_kwargs))
    buffer.clear()


def flush_quotes(buffer: list[str], story: list[Flowable], styles: dict[str, ParagraphStyle]) -> None:
    if buffer:
        # A quote holding a table renders as a filled callout box of blocks.
        # Otherwise a single-line quote renders with a left blue bar and italic
        # blue text, and a multi-line quote as a filled callout paragraph.
        if any(_opens_quoted_table(line) for line in buffer):
            story.append(callout_blocks_box(buffer, styles))
        elif len(buffer) == 1:
            story.append(blockquote(buffer[0].strip(), styles["quote_plain"]))
        else:
            story.append(callout_box(buffer, styles["callout"]))
        buffer.clear()


# The only block openers that can still appear once fences, tables, quotes,
# blank lines and list markers have been ruled out. A line matching one of
# these ends the list above it instead of continuing its last item.
_BLOCK_STARTERS = ("# ", "## ", "### ", "#### ")


def _starts_a_block(stripped: str) -> bool:
    """True when this line opens a block that cannot continue a list item."""
    return (
        stripped == "---"
        or stripped.startswith(_BLOCK_STARTERS)
        or _IMAGE_BLOCK_RE.fullmatch(stripped) is not None
    )


# A list marker and the spaces after it. Its end is the item's text column.
_LIST_MARKER_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")


def _indent_of(line: str) -> int:
    expanded = line.expandtabs(4)
    return len(expanded) - len(expanded.lstrip())


def list_content_column(raw_line: str) -> int:
    """The column a list item's text starts at, which its own blocks indent to."""
    match = _LIST_MARKER_RE.match(raw_line.expandtabs(4))
    return match.end() if match else _indent_of(raw_line)


def _dedent(line: str, column: int) -> str:
    expanded = line.expandtabs(4)
    return expanded[min(column, _indent_of(expanded)):]


def _opens_item_block(text: str) -> bool:
    """Whether a line under a list item opens a block rather than continuing its text."""
    return (
        _LIST_MARKER_RE.match(text) is not None
        or text.startswith((">", "```", "|"))
        or _starts_a_block(text)
    )


def _fence_is_open(lines: Iterable[str]) -> bool:
    return sum(1 for line in lines if line.lstrip().startswith("```")) % 2 == 1


def _belongs_to_item(raw_lines: Sequence[str], index: int, column: int, children: list[str]) -> bool:
    """Whether `raw_lines[index]` is part of the open list item's own blocks.

    A line indented to the item's text column belongs to it, as does a blank
    line followed by one, and everything inside a fence the item opened. Until
    the item has a block of its own, plain indented text instead continues the
    item's first paragraph, which the lazy-continuation rule already folds in.
    """
    line = raw_lines[index]
    if _fence_is_open(children):
        return True
    if not line.strip():
        following = next((later for later in raw_lines[index + 1:] if later.strip()), None)
        return following is not None and _indent_of(following) >= column
    if _indent_of(line) < column:
        return False
    return bool(children) or _opens_item_block(_dedent(line, column).strip())


def _next_item_continues_list(raw_lines: Sequence[str], index: int, kind: str) -> bool:
    """Whether the next non-blank line is another item of the same kind of list.

    Blank lines between items make a loose list, not two lists, so numbering
    and spacing carry on across them.
    """
    following = next((later for later in raw_lines[index + 1:] if later.strip()), None)
    if following is None:
        return False
    stripped = following.strip()
    if kind == "ordered":
        return re.match(r"^\d+[.)]\s+\S", stripped) is not None
    return re.match(r"^[-*+]\s+\S", stripped) is not None


_QUOTE_PREFIX_RE = re.compile(r"^\s*> ?")

# The CSS page-break idiom on an empty div, alone on its line. Markdown has no
# page break of its own; HTML-based converters honor this div and GitHub
# strips its style, so it is the portable way for a document to ask for one.
_CSS_PAGE_BREAK_RE = re.compile(
    r"""<div\s+style\s*=\s*(["'])\s*"""
    r"(?:page-break-(?:before|after)\s*:\s*always|break-(?:before|after)\s*:\s*page)"
    r"""\s*;?\s*\1\s*(?:/>|>\s*</div>)""",
    re.IGNORECASE,
)


def parse_markdown(
    markdown: str,
    *,
    table_borders: bool = True,
    compact_tables: bool = False,
    font_shrink: float = 0.0,
    agenda_tables: bool = False,
    black_text: bool = False,
    _styles: dict[str, ParagraphStyle] | None = None,
) -> list[Flowable]:
    """Parse Markdown into a story. `_styles` replaces the built styles when
    a list item's own blocks are parsed with the list's styles."""
    global _KNOWN_ANCHORS, _WARNED_ANCHORS
    raw_lines = markdown.splitlines()
    if _styles is not None:
        return _parse_markdown_lines(
            raw_lines,
            table_borders=table_borders,
            compact_tables=compact_tables,
            font_shrink=font_shrink,
            agenda_tables=agenda_tables,
            black_text=black_text,
            _styles=_styles,
            heading_anchors={},
        )
    prev_known = _KNOWN_ANCHORS
    prev_warned = _WARNED_ANCHORS
    heading_anchors = _collect_heading_anchors(raw_lines)
    _KNOWN_ANCHORS = set(heading_anchors.values())
    _WARNED_ANCHORS = set()
    try:
        return _parse_markdown_lines(
            raw_lines,
            table_borders=table_borders,
            compact_tables=compact_tables,
            font_shrink=font_shrink,
            agenda_tables=agenda_tables,
            black_text=black_text,
            _styles=None,
            heading_anchors=heading_anchors,
        )
    finally:
        _KNOWN_ANCHORS = prev_known
        _WARNED_ANCHORS = prev_warned


def _parse_markdown_lines(
    raw_lines: list[str],
    *,
    table_borders: bool = True,
    compact_tables: bool = False,
    font_shrink: float = 0.0,
    agenda_tables: bool = False,
    black_text: bool = False,
    _styles: dict[str, ParagraphStyle] | None = None,
    heading_anchors: dict[int, str] | None = None,
) -> list[Flowable]:
    global _BLACK_TEXT
    _BLACK_TEXT = black_text
    if heading_anchors is None:
        heading_anchors = {}
    base_styles = _styles or make_styles(font_shrink=font_shrink, black_text=black_text)
    styles = base_styles
    story: list[Flowable] = []
    paragraph_buffer: list[str] = []
    bullet_buffer: list[tuple[str, str, str | None, int | None]] = []
    # Per buffered item, the lines indented under it, dedented to its text
    # column, and the text column of the item being filled.
    bullet_children: list[list[str]] = []
    item_column = 0
    quote_buffer: list[str] = []
    code_buffer: list[str] = []
    code_language: str = ""
    code_highlight: frozenset[int] = frozenset()
    in_code_block = False
    # Story length just after a diagram or an image, so a quote that follows
    # it with nothing in between is read as that figure's caption.
    figure_ends_at = -1
    # Story length where an open `<small>` region began.
    small_from: int | None = None

    def render_item_blocks(lines: list[str], indent: float) -> list[Flowable]:
        # An item's paragraphs keep the list's tight spacing.
        with indented_blocks(indent):
            return parse_markdown(
                "\n".join(lines),
                table_borders=table_borders,
                compact_tables=compact_tables,
                agenda_tables=agenda_tables,
                black_text=black_text,
                _styles=dict(styles, body=styles["bullet"]),
            )

    def flush_list() -> None:
        flush_bullets(bullet_buffer, story, styles, bullet_children, render_item_blocks)
        bullet_children.clear()

    def flush_all() -> None:
        flush_paragraph(paragraph_buffer, story, styles)
        flush_list()
        flush_quotes(quote_buffer, story, styles)

    i = 0
    while i < len(raw_lines):
        raw_line = raw_lines[i]

        # Lines indented to the open item's text column are that item's own
        # blocks: a further paragraph, a quote, a fence, a nested list. They
        # are parsed as a document of their own when the list is flushed.
        if bullet_buffer and _belongs_to_item(raw_lines, i, item_column, bullet_children[-1]):
            bullet_children[-1].append(_dedent(raw_line, item_column))
            i += 1
            continue

        # Fenced code blocks: ``` opens, ``` closes. Optional language tag on
        # the opening fence (```rust, ```gdscript, ```json, ...) enables
        # Pygments syntax highlighting. Content lines are emitted verbatim (no
        # stripping, no inline markup) so that indentation is preserved and
        # backticks/asterisks in code do not become formatting.
        if raw_line.lstrip().startswith("```"):
            if in_code_block:
                if code_language.lower() in MERMAID_FENCE_LANGUAGES:
                    story.append(
                        mermaid_block(
                            code_buffer, styles["code"], black_text=black_text
                        )
                    )
                    figure_ends_at = len(story)
                else:
                    story.append(
                        code_block(
                            code_buffer,
                            code_language,
                            styles["code"],
                            black_text=black_text,
                            highlight_lines=code_highlight,
                        )
                    )
                code_buffer = []
                code_language = ""
                code_highlight = frozenset()
                in_code_block = False
            else:
                flush_all()
                code_language, code_highlight = parse_fence_info(
                    raw_line.lstrip()[3:]
                )
                in_code_block = True
            i += 1
            continue
        if in_code_block:
            code_buffer.append(raw_line.rstrip())
            i += 1
            continue

        line, hard_break = split_hard_break(raw_line)
        stripped = line.strip()
        image_match = _IMAGE_BLOCK_RE.fullmatch(stripped)
        # Buffered text carries the marker; block-recognition checks below run
        # against the clean `stripped` so a trailing break cannot hide a
        # heading or a horizontal rule.
        buffered = stripped + HARD_BREAK if hard_break else stripped

        if not stripped:
            if not (bullet_buffer and _next_item_continues_list(raw_lines, i, bullet_buffer[-1][0])):
                flush_all()
            i += 1
            continue

        # A page break never leaves a blank page: at the top of a page it does
        # nothing, so two in a row, or one after a full page, cost no paper.
        if _CSS_PAGE_BREAK_RE.fullmatch(stripped):
            flush_all()
            story.append(PageBreakIfNotEmpty())
            i += 1
            continue

        # `<small>` and `</small>` on lines of their own bound a region set in
        # smaller type. The tag lines never print, and an unclosed region runs
        # to the end of the document.
        if stripped.lower() in ("<small>", "</small>"):
            flush_all()
            if stripped.startswith("</"):
                styles = base_styles
                if small_from is not None:
                    _tighten_spacing(story[small_from:])
                small_from = None
            else:
                styles = small_styles(base_styles)
                small_from = len(story) if small_from is None else small_from
            i += 1
            continue

        if stripped.startswith(">") and not quote_buffer and figure_ends_at == len(story):
            caption_lines: list[str] = []
            while i < len(raw_lines) and raw_lines[i].strip().startswith(">"):
                caption_lines.append(_QUOTE_PREFIX_RE.sub("", raw_lines[i], count=1))
                i += 1
            story.append(
                figure_caption_box(
                    caption_lines,
                    styles,
                    table_borders=table_borders,
                    compact_tables=compact_tables,
                    agenda_tables=agenda_tables,
                    black_text=black_text,
                )
            )
            continue

        if stripped.startswith(">"):
            flush_paragraph(paragraph_buffer, story, styles)
            flush_list()
            quote_buffer.append(buffered.lstrip("> ").strip())
            i += 1
            continue

        flush_quotes(quote_buffer, story, styles)

        if _HTML_TABLE_OPEN_RE.match(stripped):
            flush_paragraph(paragraph_buffer, story, styles)
            flush_list()
            j = i
            while j < len(raw_lines) and "</table>" not in raw_lines[j].lower():
                j += 1
            markup = "\n".join(raw_lines[i:j + 1])
            rows = parse_html_table(markup)
            if rows:
                borders = table_borders and not _BORDERLESS_HTML_TABLE_RE.match(markup)
                story.append(render_html_table(rows, styles, borders=borders, compact=compact_tables,
                                               agenda_tables=agenda_tables))
            i = j + 1
            continue

        # GFM tables: a row of pipe-separated cells followed by a separator
        # row of `|---|---|`. The separator is the load-bearing signal — a
        # bare line that happens to start with `|` is treated as a paragraph
        # unless the next line confirms it's a table.
        if (
            stripped.startswith("|")
            and i + 1 < len(raw_lines)
            and _is_table_separator(raw_lines[i + 1])
        ):
            flush_paragraph(paragraph_buffer, story, styles)
            flush_list()
            alignments = _parse_table_alignments(raw_lines[i + 1])
            header = _parse_table_row(stripped)
            body_rows: list[list[str]] = []
            j = i + 2
            while j < len(raw_lines):
                row_line = raw_lines[j].strip()
                if not row_line.startswith("|"):
                    break
                body_rows.append(_parse_table_row(row_line))
                j += 1
            story.append(render_table(header, body_rows, alignments, styles, borders=table_borders, compact=compact_tables, agenda_tables=agenda_tables))
            i = j
            continue

        # GFM task-list syntax: `- [ ] foo`, `- [x] foo`, `1. [ ] foo`, `1. [X] foo`.
        # The optional `\[([ xX])\]\s+` group captures the marker after the
        # bullet/number; nothing else inside `[...]` matches (so `- [link](url)`
        # passes through as plain text without being misread as a checkbox).
        unordered = re.match(r"^[-*+]\s+(?:\[([ xX])\]\s+)?(.+)$", stripped)
        ordered = re.match(r"^(\d+)[.)]\s+(?:\[([ xX])\]\s+)?(.+)$", stripped)
        if unordered or ordered:
            flush_paragraph(paragraph_buffer, story, styles)
            kind = "ordered" if ordered else "unordered"
            if ordered:
                explicit_number: int | None = int(ordered.group(1))
                marker = ordered.group(2)
                text = ordered.group(3).strip()
            else:
                explicit_number = None
                marker = unordered.group(1)
                text = unordered.group(2).strip()
            if hard_break:
                text += HARD_BREAK
            if marker is None:
                state: str | None = None
            elif marker.lower() == "x":
                state = "checked"
            else:
                state = "unchecked"
            bullet_buffer.append((kind, text, state, explicit_number))
            bullet_children.append([])
            item_column = list_content_column(raw_line)
            i += 1
            continue

        # Scheduled-anchor line in an agenda's Suggested order: a clock-time
        # prefix followed by " | " and a name, e.g. "7:15 AM | Zoom" or
        # "~12:00 PM | Walk Luna (15m)". Rendered with tight spacing and an
        # indent that aligns the time column with the surrounding numbered
        # items, so it reads as "list item, just without the checkbox/number".
        if SCHEDULED_LINE_RE.match(stripped):
            flush_paragraph(paragraph_buffer, story, styles)
            flush_list()
            story.append(paragraph(stripped, styles["scheduled"]))
            i += 1
            continue

        # CommonMark lazy continuation: a line that is neither a new item nor
        # the start of another block belongs to the item above it. Without
        # this, every wrapped bullet ends its own list and the continuation
        # lands as a body paragraph at the wrong indent.
        if bullet_buffer and not _starts_a_block(stripped):
            if bullet_children[-1]:
                # Lazy continuation of the item's last block, not its text.
                bullet_children[-1].append(raw_line.lstrip())
                i += 1
                continue
            kind, text, state, number = bullet_buffer[-1]
            bullet_buffer[-1] = (kind, append_soft_line(text, buffered), state, number)
            i += 1
            continue

        flush_list()

        if stripped == "---":
            flush_paragraph(paragraph_buffer, story, styles)
            story.append(Spacer(1, _space(8)))
        elif image_match:
            flush_paragraph(paragraph_buffer, story, styles)
            story.append(local_image_block(image_match.group(2), _LINK_BASE_DIR))
            figure_ends_at = len(story)
        elif stripped.startswith("###### "):
            flush_paragraph(paragraph_buffer, story, styles)
            story.append(paragraph(stripped[7:].strip(), styles["h6"], anchor=heading_anchors.get(i)))
        elif stripped.startswith("##### "):
            flush_paragraph(paragraph_buffer, story, styles)
            story.append(paragraph(stripped[6:].strip(), styles["h5"], anchor=heading_anchors.get(i)))
        elif stripped.startswith("#### "):
            flush_paragraph(paragraph_buffer, story, styles)
            story.append(paragraph(stripped[5:].strip(), styles["h4"], anchor=heading_anchors.get(i)))
        elif stripped.startswith("### "):
            flush_paragraph(paragraph_buffer, story, styles)
            story.append(paragraph(stripped[4:].strip(), styles["h3"], anchor=heading_anchors.get(i)))
        elif stripped.startswith("## "):
            flush_paragraph(paragraph_buffer, story, styles)
            story.append(paragraph(stripped[3:].strip(), styles["h2"], anchor=heading_anchors.get(i)))
        elif stripped.startswith("# "):
            flush_paragraph(paragraph_buffer, story, styles)
            story.append(paragraph(stripped[2:].strip(), styles["title"], anchor=heading_anchors.get(i)))
        else:
            paragraph_buffer.append(buffered)

        i += 1

    flush_all()
    if small_from is not None:
        _tighten_spacing(story[small_from:])
    return story


def _prompt_overwrite(path: Path) -> bool:
    """Ask whether to overwrite `path`. Returns True for overwrite, False for version.

    Non-interactive runs (stdin not a TTY) default to False so piped/scripted
    invocations never silently destroy an existing PDF. EOF (Ctrl-D) and any
    answer other than y/yes also default to False.
    """
    if not sys.stdin.isatty():
        return False
    versioned = versioned_path(path)
    prompt = (
        f"{_color(str(path), _Color.YELLOW, _Color.BOLD)} already exists.\n"
        f"Overwrite? [{_color('y', _Color.GREEN, _Color.BOLD)}/"
        f"{_color('N', _Color.WHITE, _Color.BOLD)}] "
        f"{_color(f'(no = write to {versioned.name})', _Color.DIM)}: "
    )
    try:
        answer = input(prompt).strip().lower()
    except EOFError:
        print()
        return False
    return answer in ("y", "yes")


def resolve_output_path(markdown_path: Path, output_path: Path | None) -> Path:
    """Resolve a file or directory output argument to the destination PDF."""
    if output_path is None:
        return markdown_path.with_suffix(".pdf")
    if output_path.is_dir():
        return output_path / markdown_path.with_suffix(".pdf").name
    return output_path


def page_number_text(page: int, total: int) -> str:
    """The footer's wording, kept pure so it is testable without a canvas.

    A one-page document gets an empty string: a bare "1" with nothing to
    follow it places the reader in a sequence that does not exist.
    """
    if total < 2:
        return ""
    return f"{page} of {total}"


def draw_page_footer(canvas: Canvas, page: int, total: int) -> None:
    """Stamp one page's number into the bottom margin, centred.

    Draws nothing when there is no number to print, so a one-page document
    keeps a clean bottom margin.
    """
    text = page_number_text(page, total)
    if not text:
        return
    canvas.saveState()
    canvas.setFont(HEADING_FONT, FOOTER_FONT_SIZE)
    canvas.setFillColor(FOOTER_COLOR)
    canvas.drawCentredString(PAGE_WIDTH / 2.0, FOOTER_BASELINE, text)
    # The footer's font and colour must not leak into the next page's content.
    canvas.restoreState()


# --- Footer templates -------------------------------------------------------
# A footer is a three-column template. ${left}, ${center} (or ${middle}) and
# ${right} switch columns; text before the first marker is the left column.
# Every other ${name} token interpolates a document value (see
# FOOTER_VARIABLES), and each column then goes through the same inline
# Markdown / safe-HTML rendering as decoration text, so **bold**, *italic*
# and `code` all work inside a footer. The older %{name} spelling is accepted
# as an alias, and $${name} renders a literal ${name}. Unknown or unclosed
# tokens are rejected, never printed as plaintext.
DEFAULT_FOOTER_TEMPLATE = "${left}${title}${right}${pageNum} of ${totalPages}"

_FOOTER_COLUMN_TOKENS = {"left": "left", "center": "center", "middle": "center", "right": "right"}
FOOTER_COLUMNS = ("left", "center", "right")
_FOOTER_VARIABLE_ALIASES = {
    "page": "pageNum",
    "pages": "totalPages",
    "total": "totalPages",
    "pageCount": "totalPages",
    "filename": "fileName",
    "file": "fileName",
    "inputFile": "fileName",
    "output": "outputFile",
    "outputName": "outputFile",
}
FOOTER_VARIABLES = (
    "pageNum", "totalPages", "title", "author", "date", "year", "month", "day",
    "fileName", "fileStem", "outputFile", "outputStem", "version",
)
_FOOTER_SUPPORTED = ", ".join("${" + n + "}" for n in (*_FOOTER_COLUMN_TOKENS, *FOOTER_VARIABLES))


def _scan_footer_template(template: str) -> list[tuple[str, str]]:
    """Split `template` into ("text" | "column" | "var", value) tokens."""
    tokens: list[tuple[str, str]] = []
    text: list[str] = []
    i = 0
    while i < len(template):
        if template.startswith("$${", i):
            # Sentinel keeps the literal token out of the variable pass in
            # render_footer_columns; it becomes "${" again afterwards.
            text.append("\x05{")
            i += 3
        elif template.startswith("${", i) or template.startswith("%{", i):
            end = template.find("}", i + 2)
            if end == -1:
                raise ValueError(f"Unclosed footer token at position {i}: expected '}}'")
            name = template[i + 2:end].strip()
            if not name:
                raise ValueError("Empty footer token ${} is not supported")
            if text:
                tokens.append(("text", "".join(text)))
                text = []
            if name in _FOOTER_COLUMN_TOKENS:
                tokens.append(("column", _FOOTER_COLUMN_TOKENS[name]))
            elif name in FOOTER_VARIABLES:
                tokens.append(("var", name))
            elif name in _FOOTER_VARIABLE_ALIASES:
                tokens.append(("var", _FOOTER_VARIABLE_ALIASES[name]))
            else:
                raise ValueError(f"Unknown footer token ${{{name}}}; supported tokens: {_FOOTER_SUPPORTED}")
            i = end + 1
        else:
            text.append(template[i])
            i += 1
    if text:
        tokens.append(("text", "".join(text)))
    return tokens


def parse_footer_template(template: str) -> dict[str, str]:
    """Split a footer template into raw left/center/right column strings.

    Variables stay as canonical ${name} markers in the returned strings;
    only the column markers are consumed. Raises ValueError for unknown,
    empty, or unclosed tokens.
    """
    columns: dict[str, list[str]] = {name: [] for name in FOOTER_COLUMNS}
    current = "left"
    for kind, value in _scan_footer_template(template):
        if kind == "column":
            current = value
        elif kind == "var":
            columns[current].append("${" + value + "}")
        else:
            columns[current].append(value)
    return {name: "".join(parts) for name, parts in columns.items()}


def footer_context(*, title: str, markdown_path: Path, output_path: Path | None = None,
                   page: int, total: int, author: str = "markdown-to-pdf",
                   on: datetime.date | None = None) -> dict[str, str]:
    """Document values available to footer ${...} variables for one page."""
    day = on or datetime.date.today()
    return {
        "pageNum": str(page),
        "totalPages": str(total),
        "title": title,
        "author": author,
        "date": day.isoformat(),
        "year": f"{day.year:04d}",
        "month": f"{day.month:02d}",
        "day": f"{day.day:02d}",
        "fileName": Path(markdown_path).name,
        "fileStem": Path(markdown_path).stem,
        "outputFile": Path(output_path).name if output_path is not None else "",
        "outputStem": Path(output_path).stem if output_path is not None else "",
        "version": __version__,
    }


_FOOTER_VAR_MARKER_RE = re.compile(r"\$\{(" + "|".join(FOOTER_VARIABLES) + r")\}")


def render_footer_columns(template: str, context: dict[str, str]) -> dict[str, str]:
    """Interpolate `template` and render each column to Paragraph markup.

    Tokens are extracted before Markdown runs, so a token can never print
    as plaintext, and interpolated values are escaped after rendering, so
    Markdown characters inside a title or filename stay literal while
    markup the author wrote (for example **${title}**) still applies.
    """
    columns = parse_footer_template(template)
    rendered: dict[str, str] = {}
    for name, raw in columns.items():
        values: list[str] = []

        def protect(match: re.Match) -> str:
            values.append(str(context.get(match.group(1), "")))
            return f"\x04{len(values) - 1}\x04"

        markup = decoration_markup(_FOOTER_VAR_MARKER_RE.sub(protect, raw)) if raw.strip() else ""
        for index, value in enumerate(values):
            markup = markup.replace(f"\x04{index}\x04", escape(value, {'"': "&quot;"}))
        rendered[name] = markup.replace("\x05{", "${")
    return rendered


def _footer_column_span(name: str, width: float) -> tuple[float, float]:
    """Return the column's x offset and the width it may occupy.

    Left and right each get half of the footer, so a right-aligned title can
    reach the midpoint and no further. The centre column stays in the middle
    third. Every column is one line. Text that does not fit is ellipsized.
    """
    half = width / 2
    if name == "left":
        return 0.0, half
    if name == "right":
        return half, half
    third = width / len(FOOTER_COLUMNS)
    return third, third


def _visible_footer_text(markup: str) -> str:
    """The characters a footer column paints, without its tags."""
    return unescape(re.sub(r"<[^>]+>", "", markup))


def _fit_footer_line(markup: str, max_width: float) -> str:
    """Keep one footer column on a single line, ellipsizing past `max_width`."""
    plain = _visible_footer_text(markup)
    if pdfmetrics.stringWidth(plain, BODY_FONT, 9) <= max_width:
        return markup
    ellipsis = "..."
    low, high = 0, len(plain)
    while low < high:
        middle = (low + high + 1) // 2
        candidate = plain[:middle].rstrip() + ellipsis
        if pdfmetrics.stringWidth(candidate, BODY_FONT, 9) <= max_width:
            low = middle
        else:
            high = middle - 1
    fitted = escape(plain[:low].rstrip() + ellipsis, {'"': "&quot;"})
    wrapped = re.fullmatch(r"(<(?:font color=\"#[0-9A-Fa-f]{6}\"|[biu])>)(.*?)(</(?:font|[biu])>)", markup)
    if wrapped is not None and "<" not in wrapped.group(2):
        return wrapped.group(1) + fitted + wrapped.group(3)
    return fitted


def _footer_paragraphs(template: str, context: dict[str, str], width: float, opacity: float):
    """Build the (paragraph, x offset, box width, height) rows for one page."""
    columns = render_footer_columns(template, context)
    column_width = width / len(FOOTER_COLUMNS)
    if column_width < MIN_CELL_CONTENT_WIDTH:
        raise ValueError(
            f"footer width {width:g} is too narrow: each of the three columns needs at least {MIN_CELL_CONTENT_WIDTH:g} points")
    alignments = {"left": TA_LEFT, "center": TA_CENTER, "right": TA_RIGHT}
    rows = []
    for name in FOOTER_COLUMNS:
        markup = columns[name]
        if not markup.strip():
            continue
        offset, box_width = _footer_column_span(name, width)
        markup = _fit_footer_line(markup, box_width)
        style = ParagraphStyle(
            f"MDDecorationFooter-{name}", fontName=BODY_FONT, fontSize=9, leading=11,
            textColor=FOOTER_COLOR, alignment=alignments[name])
        paragraph = Paragraph(markup, style)
        _apply_footer_opacity(paragraph, opacity)
        _, height = paragraph.wrap(box_width, PAGE_HEIGHT)
        rows.append((paragraph, offset, box_width, height))
    return rows


def _apply_footer_opacity(paragraph: Paragraph, opacity: float) -> None:
    """Carry the footer alpha on the paragraph fragments, as Paragraph
    restates each fragment's colour while drawing."""
    for fragment in paragraph.frags:
        for attribute in ("textColor", "backColor"):
            color = getattr(fragment, attribute, None)
            if color is not None:
                color = copy.copy(color)
                color.alpha = opacity
                setattr(fragment, attribute, color)


def footer_columns_height(template: str, context: dict[str, str], width: float) -> float:
    """Height the tallest footer column needs at `width` (0 when empty)."""
    rows = _footer_paragraphs(template, context, width, 1)
    return max((height for _, _, _, height in rows), default=0.0)


def draw_footer_columns(canvas: Canvas, template: str, context: dict[str, str], *,
                        x: float, y: float, width: float, opacity: float) -> None:
    """Draw one page's templated footer: left, centre, and right columns."""
    rows = _footer_paragraphs(template, context, width, opacity)
    if not rows:
        return
    canvas.saveState()
    canvas.setFillAlpha(opacity)
    canvas.setStrokeAlpha(opacity)
    for paragraph, offset, box_width, height in rows:
        paragraph.wrap(box_width, height)
        paragraph.drawOn(canvas, x + offset, y)
    canvas.restoreState()


def draw_title_footer(canvas: Canvas, title: str, y: float) -> None:
    """Draw a single-line title, shortening it to leave room for page numbers."""
    width = PAGE_WIDTH - LEFT_MARGIN - RIGHT_MARGIN - 45
    size = FOOTER_FONT_SIZE
    if pdfmetrics.stringWidth(title, BODY_FONT, size) > width:
        low, high = 0, len(title)
        while low < high:
            middle = (low + high + 1) // 2
            if pdfmetrics.stringWidth(title[:middle] + "...", BODY_FONT, size) <= width:
                low = middle
            else:
                high = middle - 1
        title = title[:low].rstrip() + "..."
    canvas.saveState()
    canvas.setFont(BODY_FONT, size)
    canvas.setFillColor(FOOTER_COLOR)
    canvas.drawString(LEFT_MARGIN, y, title)
    canvas.restoreState()


class _SafeDecorationHTML(HTMLParser):
    """Translate a small text-only subset, never loading external resources."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.stack: list[str] = []

    def handle_starttag(self, tag, attrs):
        aliases = {"strong": "b", "em": "i"}
        tag = aliases.get(tag, tag)
        if tag not in {"b", "i", "u", "br", "p", "font"}:
            raise ValueError(f"Unsupported decoration HTML tag: {tag}")
        if tag == "font":
            if len(attrs) != 1 or attrs[0][0] != "color" or not re.fullmatch(r"#[0-9A-Fa-f]{6}", attrs[0][1] or ""):
                raise ValueError("Decoration font tags accept only color=\"#RRGGBB\"")
            self.parts.append(f'<font color="{attrs[0][1]}">')
        elif attrs:
            raise ValueError(f"Attributes are not supported on decoration {tag} tags")
        elif tag in {"br", "p"}:
            self.parts.append("<br/>")
        else:
            self.parts.append(f"<{tag}>")
        if tag != "br":
            self.stack.append(tag)

    def handle_endtag(self, tag):
        tag = {"strong": "b", "em": "i"}.get(tag, tag)
        if not self.stack or self.stack.pop() != tag:
            raise ValueError(f"Unbalanced decoration HTML tag: {tag}")
        self.parts.append("<br/>" if tag == "p" else f"</{tag}>")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag != "br":
            self.handle_endtag(tag)

    def handle_data(self, text):
        # Decoration text deliberately excludes links and images, including
        # Markdown's link syntax. Nothing here may fetch or execute a resource.
        if re.search(r"!?\[[^\]]*\]\(", text):
            raise ValueError("Links and images are not supported in decoration text")
        self.parts.append(inline_markup(text.replace("\n\n", HARD_BREAK).replace("\n", " ")))

    def handle_comment(self, data):
        raise ValueError("Comments are not supported in decoration text")

    def unknown_decl(self, data):
        raise ValueError("Declarations are not supported in decoration text")

    def handle_decl(self, decl):
        raise ValueError("Declarations are not supported in decoration text")


def decoration_markup(text: str) -> str:
    """Render inline Markdown or the documented safe HTML subset."""
    parser = _SafeDecorationHTML()
    parser.feed(normalize_text(text))
    parser.close()
    if parser.stack:
        raise ValueError("Unbalanced decoration HTML tags")
    markup = "".join(parser.parts)
    return re.sub(r"^(?:<br/>)+|(?:<br/>)+$", "", markup)


def _point(value: float | None, default: float, name: str, *, positive=False) -> float:
    number = default if value is None else float(value)
    if not math.isfinite(number) or number < 0 or (positive and number == 0):
        raise ValueError(f"{name} must be a finite {'positive' if positive else 'nonnegative'} number")
    return number


def _opacity(value: float | None, name: str) -> float:
    number = _point(value, 1, name)
    if number > 1:
        raise ValueError(f"{name} must be between 0 and 1")
    return number


def _decoration_image(path, x, y, width, opacity, name):
    if path is None:
        if any(v is not None for v in (x, y, width, opacity)):
            raise ValueError(f"{name} controls require --{name}")
        return None
    path = Path(path).expanduser()
    if path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff"} or not path.is_file():
        raise ValueError(f"{name} must be an existing local raster image")
    try:
        reader = ImageReader(str(path))
        original_width, original_height = reader.getSize()
        reader.getRGBData()  # Decode before choosing or opening an output file.
    except Exception as err:
        raise ValueError(f"Cannot read {name} image: {path}") from err
    width = _point(width, 120 if name == "header" else 300, f"{name} width", positive=True)
    height = width * original_height / original_width
    x = _point(x, LEFT_MARGIN if name == "header" else (PAGE_WIDTH - width) / 2, f"{name} x")
    y = _point(y, PAGE_HEIGHT - 24 - height if name == "header" else (PAGE_HEIGHT - height) / 2, f"{name} y")
    if x + width > PAGE_WIDTH or y + height > PAGE_HEIGHT:
        raise ValueError(f"{name} must fit inside the page")
    return reader, x, y, width, height, _opacity(opacity, f"{name} opacity")


def _custom_font_family(regular, bold, italic, bold_italic):
    paths = [regular, bold, italic, bold_italic]
    if not any(p is not None for p in paths):
        return None
    if regular is None:
        raise ValueError("--font-regular is required when supplying custom font styles")
    faces = []
    for path in paths:
        if path is None:
            faces.append(None)
            continue
        path = Path(path).expanduser()
        if path.suffix.lower() != ".ttf" or not path.is_file():
            raise ValueError("Custom fonts must be existing local TTF files")
        faces.append(path)
    # Content-derived names avoid reusing the wrong face across conversions.
    digest = hashlib.sha256(b"|".join(hashlib.sha256(p.read_bytes()).digest() if p else b"missing" for p in faces)).hexdigest()[:16]
    base = f"MDCustom{digest}"
    faces[1] = faces[1] or faces[0]
    faces[2] = faces[2] or faces[0]
    faces[3] = faces[3] or faces[1]
    try:
        for (style, suffix), path in zip(_STYLE_SUFFIX.items(), faces):
            pdfmetrics.registerFont(TTFont(base + suffix, str(path)))
        pdfmetrics.registerFontFamily(base, normal=base, bold=base + "-Bold", italic=base + "-Italic", boldItalic=base + "-BoldItalic")
    except Exception as err:
        raise ValueError("Cannot read custom TTF font") from err
    return base


@contextlib.contextmanager
def _conversion_layout(*, margins, fonts, density: Density | None = None):
    """Scope legacy parser geometry, typography and density to this conversion."""
    names = ("LEFT_MARGIN", "RIGHT_MARGIN", "TOP_MARGIN", "BOTTOM_MARGIN", "CONTENT_WIDTH", "CONTENT_HEIGHT", "BODY_FONT", "BODY_FONT_BOLD", "BODY_FONT_ITALIC", "HEADING_FONT", "HEADING_FONT_BOLD", "_LINK_BASE_DIR", "_KNOWN_ANCHORS", "_WARNED_ANCHORS", "_BLACK_TEXT", "_DENSITY")
    saved = {name: globals()[name] for name in names}
    try:
        if density is not None:
            globals()["_DENSITY"] = density
        for name, value in zip(names[:4], margins):
            globals()[name] = value
        globals()["CONTENT_WIDTH"] = PAGE_WIDTH - margins[0] - margins[1] - 2 * FRAME_PADDING
        globals()["CONTENT_HEIGHT"] = PAGE_HEIGHT - margins[2] - margins[3] - 2 * FRAME_PADDING
        if fonts:
            for name in ("BODY_FONT", "HEADING_FONT"):
                globals()[name] = fonts
            for name in ("BODY_FONT_BOLD", "HEADING_FONT_BOLD"):
                globals()[name] = fonts + "-Bold"
            globals()["BODY_FONT_ITALIC"] = fonts + "-Italic"
        yield
    finally:
        globals().update(saved)


def _draw_decorations(canvas, doc, *, header, watermark):
    for image in (watermark, header):
        if image:
            reader, x, y, width, height, opacity = image
            canvas.saveState()
            canvas.setFillAlpha(opacity)
            canvas.setStrokeAlpha(opacity)
            canvas.drawImage(reader, x, y, width, height, mask="auto")
            canvas.restoreState()


class NumberedCanvas(Canvas):
    """A canvas that stamps its number on every page of a multi-page document.

    The number itself needs no second pass, but the decision to print it does:
    whether the document has more than one page is only known once the whole
    story has been laid out, which is after page one has already been drawn.
    So every finished page is held as saved canvas state, and `save()` replays
    them, adding the footer now that the count is known. This is ReportLab's
    own recipe for the problem; the cost is holding the pages in memory until
    the document is written.
    """

    def __init__(self, *args, **kwargs):
        self._title_footer = kwargs.pop("title_footer", None)
        self._footer_template = kwargs.pop("footer_template", None)
        self._footer_context = kwargs.pop("footer_context", None)
        self._footer_geometry = kwargs.pop("footer_geometry", None)
        self._header_text_template = kwargs.pop("header_text_template", None)
        self._header_text_geometry = kwargs.pop("header_text_geometry", None)
        super().__init__(*args, **kwargs)
        self._saved_pages: list[dict] = []
        self._saved_page_bookmarks: list[list[tuple]] = []
        self._current_page_bookmarks: list[tuple] = []

    def bookmarkPage(
        self,
        key,
        fit="Fit",
        left=None,
        top=None,
        bottom=None,
        right=None,
        zoom=None,
    ):
        # Defer binding until `save()`, when `super().showPage()` advances
        # `_doc.thisPageRef()` to each real page instead of binding every
        # bookmark to page 1.
        self._current_page_bookmarks.append((key, fit, left, top, bottom, right, zoom))
        return self._bookmarkReference(key)

    def showPage(self):
        # Hold the page instead of emitting it: it has no footer yet.
        self._saved_pages.append(dict(self.__dict__))
        self._saved_page_bookmarks.append(self._current_page_bookmarks)
        self._current_page_bookmarks = []
        self._startPage()

    def save(self):
        total = len(self._saved_pages)
        for number, (state, bookmarks) in enumerate(
            zip(self._saved_pages, self._saved_page_bookmarks), start=1
        ):
            self.__dict__.update(state)
            for key, fit, left, top, bottom, right, zoom in bookmarks:
                super().bookmarkPage(
                    key, fit=fit, left=left, top=top, bottom=bottom, right=right, zoom=zoom
                )
            if self._footer_template is not None:
                context = dict(self._footer_context or {})
                context.update({"pageNum": str(number), "totalPages": str(total)})
                x, y, width, opacity = self._footer_geometry
                draw_footer_columns(self, self._footer_template, context,
                                    x=x, y=y, width=width, opacity=opacity)
            elif self._title_footer:
                title, y = self._title_footer
                draw_title_footer(self, title, y)
            if self._footer_template is None and self._title_footer:
                text = page_number_text(number, total)
                if text:
                    self.saveState()
                    self.setFont(HEADING_FONT, FOOTER_FONT_SIZE)
                    self.setFillColor(FOOTER_COLOR)
                    self.drawRightString(PAGE_WIDTH - RIGHT_MARGIN - FRAME_PADDING,
                        self._title_footer[1], text)
                    self.restoreState()
            elif self._footer_template is None and not self._title_footer:
                draw_page_footer(self, number, total)
            if self._header_text_template is not None:
                context = dict(self._footer_context or {})
                context.update({"pageNum": str(number), "totalPages": str(total)})
                x, y, width, opacity = self._header_text_geometry
                draw_footer_columns(self, self._header_text_template, context,
                                    x=x, y=y, width=width, opacity=opacity)
            super().showPage()
        super().save()


def _chapter_title(story, fallback: str) -> str:
    """Return the first nonempty H1, or `fallback` when the story has none."""
    title = next((item.getPlainText() for item in story
        if isinstance(item, Paragraph) and item.style.name == "MDChapterTitle"
        and item.getPlainText().strip()), fallback)
    return " ".join(title.split())


def _probe_chapter_title(markdown_path: Path, **parse_kwargs) -> str:
    """Parse the source once so a decoration can reserve space for its real title."""
    global _LINK_BASE_DIR
    saved = _LINK_BASE_DIR
    _LINK_BASE_DIR = str(markdown_path.resolve().parent)
    try:
        markdown = normalize_text(markdown_path.read_text(encoding="utf-8"))
        story = parse_markdown(markdown, **parse_kwargs)
    finally:
        _LINK_BASE_DIR = saved
    return _chapter_title(story, markdown_path.stem)


def _text_band(template, x, y, width, opacity, *, default_x, default_y, default_width, flag, markdown_path, title):
    """Validate one templated text band. None means that band is not used.

    `flag` is the CLI name, `footer` or `header-text`. Placement controls
    without a template are rejected. The returned height is what the band
    needs for `title` and a five-digit page count.
    """
    if template is None:
        if any(value is not None for value in (x, y, width, opacity)):
            raise ValueError(f"{flag} controls require --{flag}")
        return None
    resolved_x = _point(x, default_x, f"{flag} x")
    resolved_y = _point(y, default_y, f"{flag} y")
    resolved_width = _point(width, default_width, f"{flag} width", positive=True)
    resolved_opacity = _opacity(opacity, f"{flag} opacity")
    sample = footer_context(title=title, markdown_path=markdown_path, page=99999, total=99999)
    height = footer_columns_height(template, sample, resolved_width)
    if resolved_x + resolved_width > PAGE_WIDTH or resolved_y + height > PAGE_HEIGHT:
        raise ValueError(f"{flag} must fit inside the page")
    return (resolved_x, resolved_y, resolved_width, resolved_opacity), height


def convert_markdown_to_pdf(
    markdown_path: Path,
    output_path: Path | None = None,
    *,
    table_borders: bool = True,
    compact_tables: bool = False,
    font_shrink: float = 0.0,
    agenda_tables: bool = False,
    black_text: bool = False,
    header: Path | None = None,
    header_x: float | None = None,
    header_y: float | None = None,
    header_width: float | None = None,
    header_opacity: float | None = None,
    header_text: str | None = None,
    header_text_x: float | None = None,
    header_text_y: float | None = None,
    header_text_width: float | None = None,
    header_text_opacity: float | None = None,
    watermark: Path | None = None,
    watermark_x: float | None = None,
    watermark_y: float | None = None,
    watermark_width: float | None = None,
    watermark_opacity: float | None = None,
    title_footer: bool = True,
    footer: str | None = None,
    footer_x: float | None = None,
    footer_y: float | None = None,
    footer_width: float | None = None,
    footer_opacity: float | None = None,
    copyright_callout: str | None = None,
    font_regular: Path | None = None,
    font_bold: Path | None = None,
    font_italic: Path | None = None,
    font_bold_italic: Path | None = None,
    margin_left: float | None = None,
    margin_right: float | None = None,
    margin_top: float | None = None,
    margin_bottom: float | None = None,
    deterministic: bool = False,
    density: str = "relaxed",
) -> Path:
    if density not in DENSITIES:
        raise ValueError(f"Unknown density {density!r}; choose one of: {', '.join(DENSITIES)}")
    layout = DENSITIES[density]
    if markdown_path.suffix.lower() != ".md":
        raise ValueError(f"Input file must have a .md extension, got: {markdown_path.name}")
    if not markdown_path.exists():
        raise FileNotFoundError(f"Markdown file not found: {markdown_path}")
    margins = [_point(value, default, f"{side} margin") for value, default, side in zip(
        (margin_left, margin_right, margin_top, margin_bottom),
        density_margins(layout),
        ("left", "right", "top", "bottom"))]
    fonts = _custom_font_family(font_regular, font_bold, font_italic, font_bold_italic)
    # All decoration validation precedes output resolution and overwrite prompts.
    with _conversion_layout(margins=margins, fonts=fonts, density=layout):
        header_image = _decoration_image(header, header_x, header_y, header_width, header_opacity, "header")
        watermark_image = _decoration_image(watermark, watermark_x, watermark_y, watermark_width, watermark_opacity, "watermark")
        # A supplied --footer is a three-column template (see
        # DEFAULT_FOOTER_TEMPLATE) and replaces the whole default footer,
        # so it is drawn in NumberedCanvas.save() where the page total is
        # known, not as a fixed paragraph in the page callback. Validate it
        # and reserve its space now, before any output is chosen.
        measure_title = "W" * 120
        templates = (footer or "", header_text or "")
        if any("${title}" in template for template in templates):
            measure_title = _probe_chapter_title(
                markdown_path, table_borders=table_borders, compact_tables=compact_tables,
                font_shrink=font_shrink, agenda_tables=agenda_tables, black_text=black_text,
            ) if title_footer else ""
        footer_band = _text_band(
            footer, footer_x, footer_y, footer_width, footer_opacity,
            default_x=LEFT_MARGIN, default_y=20,
            default_width=PAGE_WIDTH - LEFT_MARGIN - RIGHT_MARGIN - 45,
            flag="footer", markdown_path=markdown_path, title=measure_title)
        footer_geometry = None
        if footer_band is not None:
            footer_geometry, footer_height = footer_band
            margins[3] = max(margins[3], footer_geometry[1] + footer_height + 10)
        header_text_band = _text_band(
            header_text, header_text_x, header_text_y, header_text_width, header_text_opacity,
            default_x=LEFT_MARGIN, default_y=PAGE_HEIGHT - 40,
            default_width=PAGE_WIDTH - LEFT_MARGIN - RIGHT_MARGIN,
            flag="header-text", markdown_path=markdown_path, title=measure_title)
        header_text_geometry = None
        if header_text_band is not None:
            header_text_geometry, _header_text_height = header_text_band
            # `y` is the band's bottom. Keep body text below it.
            margins[2] = max(margins[2], PAGE_HEIGHT - header_text_geometry[1] + 10)
        if title_footer and footer is None:
            margins[3] = max(margins[3], FOOTER_BASELINE + FOOTER_FONT_SIZE + FRAME_PADDING)
        callout_markup = decoration_markup(copyright_callout) if copyright_callout is not None else None
        if header_image:
            margins[2] = max(margins[2], PAGE_HEIGHT - header_image[2] + 10)
        if PAGE_WIDTH - margins[0] - margins[1] - 2 * FRAME_PADDING < 48 or PAGE_HEIGHT - margins[2] - margins[3] - 2 * FRAME_PADDING < 48:
            raise ValueError("Margins and decorations must leave at least 48 points of content width and height")
        with _conversion_layout(margins=margins, fonts=fonts, density=layout):
            global _LINK_BASE_DIR
            _LINK_BASE_DIR = str(markdown_path.resolve().parent)
            markdown = normalize_text(markdown_path.read_text(encoding="utf-8"))
            story = parse_markdown(markdown, table_borders=table_borders, compact_tables=compact_tables,
                font_shrink=font_shrink, agenda_tables=agenda_tables, black_text=black_text)
            title = _chapter_title(story, markdown_path.stem)
            story = group_diagram_figures(story, make_styles(font_shrink=font_shrink))
            if callout_markup is not None:
                callout = Table([[Paragraph(callout_markup, ParagraphStyle("MDRightsCallout",
                    fontName=BODY_FONT, fontSize=9, leading=13, textColor=BLACK))]], colWidths=[CONTENT_WIDTH])
                callout.setStyle(TableStyle([
                    ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F1F5F9")),
                    ("BOX", (0, 0), (-1, -1), .5, colors.HexColor("#CBD5E1")),
                    ("LEFTPADDING", (0, 0), (-1, -1), 12), ("RIGHTPADDING", (0, 0), (-1, -1), 12),
                    ("TOPPADDING", (0, 0), (-1, -1), 10), ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
                ]))
                if callout.wrap(CONTENT_WIDTH, CONTENT_HEIGHT)[1] > CONTENT_HEIGHT:
                    raise ValueError("Copyright callout must fit on the first page")
                story = [callout, Spacer(1, 14), *story]
            output_path = resolve_output_path(markdown_path, output_path)
            if output_path.exists() and not _prompt_overwrite(output_path):
                output_path = versioned_path(output_path)
            doc = SimpleDocTemplate(str(output_path), pagesize=letter,
                leftMargin=LEFT_MARGIN, rightMargin=RIGHT_MARGIN, topMargin=TOP_MARGIN, bottomMargin=BOTTOM_MARGIN,
                title=title, author="markdown-to-pdf", invariant=deterministic)
            callback = partial(_draw_decorations, header=header_image, watermark=watermark_image)
            if footer is not None or header_text is not None:
                context = footer_context(
                    title=title if title_footer else "", markdown_path=markdown_path,
                    output_path=output_path, page=1, total=1)
                canvasmaker = partial(NumberedCanvas, footer_template=footer,
                    footer_context=context, footer_geometry=footer_geometry,
                    header_text_template=header_text, header_text_geometry=header_text_geometry)
            else:
                canvasmaker = partial(NumberedCanvas,
                    title_footer=(title, FOOTER_BASELINE) if title_footer else None)
            doc.build(story, onFirstPage=callback, onLaterPages=callback, canvasmaker=canvasmaker)
    return output_path


def main() -> None:
    # `prog` is pinned to the command name so `--help` and the missing-argument
    # usage error name the installed executable, not this file, however it was
    # invoked (installed launcher, run.sh, or `python3 main.py`).
    parser = argparse.ArgumentParser(
        prog="markdown-to-pdf",
        description="Convert a markdown file to a styled PDF.",
        epilog="Examples: markdown-to-pdf guide.md --out guide.pdf; "
        "markdown-to-pdf report.md --compact; "
        "markdown-to-pdf guide.md --header logo.png --footer '${left}Confidential "
        "${right}${pageNum} of ${totalPages}' "
        "--copyright-callout '**All rights reserved.**' --deterministic. "
        "Coordinates and margins use PDF points from the bottom-left. "
        "Decoration text accepts inline Markdown or safe HTML: b/strong, i/em, u, br, p, "
        'and font color="#RRGGBB". Other tags, attributes, links, and images are rejected.',
    )
    parser.add_argument(
        "--version",
        "-v",
        action="version",
        version=f"markdown-to-pdf {__version__}",
        help="Print the tool version and exit.",
    )
    parser.add_argument("markdown", type=Path, help="Markdown file path, e.g. chapter.md")
    parser.add_argument(
        "output",
        type=Path,
        nargs="?",
        help="Optional PDF file or output directory (shorthand for --out).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Optional PDF file or output directory, e.g. chapter.pdf or exports/",
    )
    density = parser.add_mutually_exclusive_group()
    density.add_argument(
        "--relaxed",
        dest="density",
        action="store_const",
        const="relaxed",
        help="Spacious layout (default): 10.5 pt body text, open line spacing, generous padding and margins.",
    )
    density.add_argument(
        "--compact",
        dest="density",
        action="store_const",
        const="compact",
        help="Denser layout for long documents: 9.5 pt body text with headings scaled to match, "
        "tighter line spacing, padding and top/bottom margins. Uses noticeably fewer pages and "
        "keeps room to breathe. Combines with the table and font options below.",
    )
    parser.set_defaults(density="relaxed")
    parser.add_argument(
        "--no-table-borders",
        dest="table_borders",
        action="store_false",
        help="Render tables without cell borders or header fill (clean grid layout).",
    )
    parser.add_argument(
        "--compact-tables",
        dest="compact_tables",
        action="store_true",
        help="Tighten cell top/bottom padding for all tables in this document — useful for reference grids (e.g. the /todo agenda's habits snapshot).",
    )
    parser.add_argument(
        "--font-shrink",
        dest="font_shrink",
        type=float,
        default=0.0,
        help="Subtract N points from every text style's fontSize and leading. Use sparingly (e.g. 1.0) as a last-resort fit; defaults preserve the standard look.",
    )
    parser.add_argument(
        "--black-text",
        dest="black_text",
        action="store_true",
        help="Render all PDF text, including headings and links, as pure black (#000000).",
    )
    parser.add_argument(
        "--agenda",
        dest="agenda",
        action="store_true",
        help="Agenda mode. Bundles --no-table-borders + --compact-tables, zeroes table cell left and vertical padding, and sets table type 1.5pt smaller — the styling the /todo agenda PDF requires. Use this for any agenda regeneration so the styling can't be forgotten by individual callers.",
    )
    parser.add_argument("--no-title-footer", dest="title_footer", action="store_false",
        help="Omit the document title from the footer: it removes ${title} from a "
             "--footer template and drops the default bottom-left title. Page numbers remain enabled.")
    parser.add_argument("--footer", type=str, default=None, metavar="TEMPLATE",
        help="Footer template repeated on every page, replacing the whole footer "
             "(9pt type, 11pt leading). Three columns: ${left}, ${center} (or ${middle}) "
             "and ${right} switch columns, and text before the first marker is the left "
             "column. Variables: ${pageNum}, ${totalPages}, ${title}, ${author}, ${date} "
             "(YYYY-MM-DD), ${year}, ${month}, ${day}, ${fileName}, ${fileStem}, "
             "${outputFile}, ${outputStem} and ${version}; ${page}, ${pages}, ${total} "
             "and ${pageCount} are aliases. Column text accepts inline Markdown and the "
             "safe HTML subset, so '**Hello**' prints bold, and $${name} prints a literal "
             "token. Unknown tokens are rejected. (default: the default footer, "
             "\"" + DEFAULT_FOOTER_TEMPLATE + "\", title on the left and "
             "'pageNum of totalPages' on the right; one-page documents stay unnumbered)")
    for control, description in (
        ("x", "Footer lower-left x coordinate in PDF points (default: left margin)."),
        ("y", "Footer lower-left y coordinate in PDF points (default: 20)."),
        ("width", "Footer width in PDF points (default: content width less 45), split into three columns."),
        ("opacity", "Footer opacity from 0 (invisible) to 1 (opaque); default 1."),
    ):
        parser.add_argument(f"--footer-{control}", type=float, help=description)
    parser.add_argument("--header-text", dest="header_text", type=str, default=None, metavar="TEMPLATE",
        help="Header template repeated on every page in the top band (9pt type, 11pt "
             "leading). Same columns and variables as --footer. ${right} places text "
             "at the top right. Does not replace the footer.")
    for control, description in (
        ("x", "Header-text lower-left x coordinate in PDF points (default: left margin)."),
        ("y", "Header-text lower-left y coordinate in PDF points (default: 40 points below the page top)."),
        ("width", "Header-text width in PDF points (default: the margin box), split into three columns."),
        ("opacity", "Header-text opacity from 0 (invisible) to 1 (opaque); default 1."),
    ):
        parser.add_argument(f"--header-text-{control}", dest=f"header_text_{control}", type=float, help=description)
    for element in ("header", "watermark"):
        parser.add_argument(f"--{element}", type=Path,
            help=f"Local raster image repeated as a {element}; aspect ratio is preserved.")
        for control in ("x", "y", "width", "opacity"):
            descriptions = {
                "x": "Lower-left x coordinate in PDF points (default: left margin; watermark: centered).",
                "y": "Lower-left y coordinate in PDF points (default: header 24pt below page top; watermark: centered).",
                "width": "Width in PDF points (default: header 120; watermark 300).",
                "opacity": "Opacity from 0 (invisible) to 1 (opaque); default 1.",
            }
            parser.add_argument(f"--{element}-{control}", type=float, help=descriptions[control])
    parser.add_argument("--copyright-callout", help="Inline Markdown or safe HTML notice in a shaded box once, before document content.")
    for face in ("regular", "bold", "italic", "bold-italic"):
        parser.add_argument(f"--font-{face}", type=Path,
            help=f"Local {face} TTF. Custom styles require --font-regular; missing styles use regular (bold-italic uses bold). Code font stays unchanged.")
    for side, relaxed, compact in zip(("left", "right", "top", "bottom"), density_margins(RELAXED), density_margins(COMPACT)):
        default = f"{relaxed}" if relaxed == compact else f"{relaxed}, or {compact} with --compact"
        parser.add_argument(f"--margin-{side}", type=float, help=f"{side.capitalize()} margin in PDF points (default {default}); header/footer reserve extra space as needed.")
    parser.add_argument("--deterministic", action="store_true", help="Produce stable PDF bytes for unchanged input, options, assets, and output filename.")
    args = parser.parse_args()
    if args.output is not None and args.out is not None:
        parser.error("cannot use output together with --out; specify only one output destination")
    output_path = args.output if args.output is not None else args.out
    # --agenda forces all four agenda-flavor table tweaks on regardless of
    # what the caller passed. Single, hard-to-forget switch for the agenda
    # flow; never fires for non-agenda documents.
    table_borders = args.table_borders and not args.agenda
    compact_tables = args.compact_tables or args.agenda
    agenda_tables = args.agenda
    try:
        output = convert_markdown_to_pdf(
            args.markdown,
            output_path,
            table_borders=table_borders,
            compact_tables=compact_tables,
            font_shrink=args.font_shrink,
            agenda_tables=agenda_tables,
            black_text=args.black_text,
            **{key: value for key, value in vars(args).items() if key.startswith(("header", "watermark", "footer", "margin_", "font_")) and key != "font_shrink"},
            title_footer=args.title_footer,
            copyright_callout=args.copyright_callout,
            deterministic=args.deterministic,
            density=args.density,
        )
    except (ValueError, FileNotFoundError) as err:
        print(_color(f"error: {err}", _Color.RED, _Color.BOLD, stream=sys.stderr), file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print()
        print(_color("aborted", _Color.YELLOW, stream=sys.stderr), file=sys.stderr)
        sys.exit(130)
    print(_color("Wrote", _Color.GREEN) + " " + _color(str(output), _Color.GREEN, _Color.BOLD))


if __name__ == "__main__":
    main()
