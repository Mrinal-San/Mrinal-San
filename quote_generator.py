#!/usr/bin/env python3
"""Dynamic Multilingual Editorial Quote Generator for GitHub Profile READMEs.

Selects a random language and quote from ``quotes.json`` and renders a clean,
transparent, typography-focused SVG quote display (``quote.svg``) with
subsetted Google Fonts embedded directly as base64 WOFF2 data URIs so custom
typography renders reliably inside GitHub READMEs.

Font licensing:
    All configured Google Fonts (Lora, Tiro Devanagari Hindi, Yuji Boku,
    Noto Serif Gujarati) are published under the SIL Open Font License 1.1
    (OFL-1.1), which permits subsetting and embedding inside documents/SVGs.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import logging
import os
import random
import re
import sys
import tempfile
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple
from xml.sax.saxutils import escape as xml_escape

try:
    from fontTools import subset as ft_subset
    from fontTools.ttLib import TTFont

    FONTTOOLS_AVAILABLE = True
except ImportError:
    ft_subset = None  # type: ignore[assignment]
    TTFont = None  # type: ignore[assignment]
    FONTTOOLS_AVAILABLE = False

logger = logging.getLogger("quote_generator")

# ---------------------------------------------------------------------------
# Configuration & Typography Registry
# ---------------------------------------------------------------------------

DEFAULT_QUOTES_PATH = Path("quotes.json")
DEFAULT_OUTPUT_PATH = Path("quote.svg")
DEFAULT_FONT_CACHE_DIR = Path(".font_cache")
DEFAULT_QUOTE_COUNT = 6
DEFAULT_INTERVAL_SECONDS = 70.0
DEFAULT_FADE_SECONDS = 1.2

SVG_WIDTH = 900
PADDING_X = 48
PADDING_TOP = 38
PADDING_BOTTOM = 34
CONTENT_WIDTH = SVG_WIDTH - (PADDING_X * 2)  # 804px usable measure

# Characters that must not start or dangle at the end of wrapped CJK lines.
CJK_NO_START = set("、。，．！？；：」』）】〉》〕］｝・ー〜…‥っゃゅょぁぃぅぇぉッャュョァィゥェォ")
CJK_NO_END = set("「『（【〈《〔［｛")


@dataclass(frozen=True)
class FontSpec:
    """Google Font metadata and cache configuration (OFL-1.1)."""

    key: str
    family: str
    style: str
    weight: int
    css_query: str
    fallback_url: str
    cache_filename: str
    license_name: str = "OFL-1.1"


FONT_REGISTRY: Dict[str, FontSpec] = {
    "lora_regular": FontSpec(
        key="lora_regular",
        family="Lora",
        style="normal",
        weight=400,
        css_query="Lora:wght@400",
        fallback_url="https://fonts.gstatic.com/s/lora/v37/0QI6MX1D_JOuGQbT0gvTJPa787weuyJG.ttf",
        cache_filename="Lora-Regular.ttf",
    ),
    "lora_italic": FontSpec(
        key="lora_italic",
        family="Lora",
        style="italic",
        weight=400,
        css_query="Lora:ital,wght@1,400",
        fallback_url="https://fonts.gstatic.com/s/lora/v37/0QI8MX1D_JOuMw_hLdO6T2wV9KnW-MoFkqg.ttf",
        cache_filename="Lora-Italic.ttf",
    ),
    "tiro_hindi": FontSpec(
        key="tiro_hindi",
        family="Tiro Devanagari Hindi",
        style="normal",
        weight=400,
        css_query="Tiro+Devanagari+Hindi",
        fallback_url="https://fonts.gstatic.com/s/tirodevanagarihindi/v7/55xyezN7P8T4e0_CfIJrwdodg9HoYw0i-M9fSA.ttf",
        cache_filename="TiroDevanagariHindi-Regular.ttf",
    ),
    "yuji_boku": FontSpec(
        key="yuji_boku",
        family="Yuji Boku",
        style="normal",
        weight=400,
        css_query="Yuji+Boku",
        fallback_url="https://fonts.gstatic.com/s/yujiboku/v9/P5sAzZybeNzXsA9xj1FkjQ.ttf",
        cache_filename="YujiBoku-Regular.ttf",
    ),
    "noto_serif_gujarati": FontSpec(
        key="noto_serif_gujarati",
        family="Noto Serif Gujarati",
        style="normal",
        weight=400,
        css_query="Noto+Serif+Gujarati:wght@400",
        fallback_url="https://fonts.gstatic.com/s/notoserifgujarati/v29/hESa6WBlOixO-3OJ1FTmTsmqlBRUJBVkcgNLpdsspzP2HuYycIzu.ttf",
        cache_filename="NotoSerifGujarati-Regular.ttf",
    ),
}

SERIF_FALLBACK = "Georgia, 'Times New Roman', serif"


@dataclass(frozen=True)
class LanguageTypography:
    """Typographic sizing, spacing, and font pairing per language."""

    font_key: str
    font_stack: str
    size_steps: Tuple[float, ...]
    line_height_ratio: float
    ascent_ratio: float = 0.80
    width_factor: float = 1.0
    is_cjk: bool = False
    is_indic: bool = False


LANGUAGE_TYPOGRAPHY: Dict[str, LanguageTypography] = {
    "English": LanguageTypography(
        font_key="lora_regular",
        font_stack=f"'Lora', {SERIF_FALLBACK}",
        size_steps=(30.0, 27.0, 24.0),
        line_height_ratio=1.46,
        ascent_ratio=0.80,
        width_factor=1.0,
    ),
    "Hindi": LanguageTypography(
        font_key="tiro_hindi",
        font_stack=(
            "'Tiro Devanagari Hindi', 'Noto Serif Devanagari', 'Nirmala UI', "
            "'Kohinoor Devanagari', 'Mangal', serif"
        ),
        size_steps=(32.0, 29.0, 26.0),
        line_height_ratio=1.64,
        ascent_ratio=0.86,
        width_factor=1.04,
        is_indic=True,
    ),
    "Japanese": LanguageTypography(
        font_key="yuji_boku",
        font_stack=(
            "'Yuji Boku', 'Noto Serif JP', 'Hiragino Mincho ProN', "
            "'Yu Mincho', 'MS PMincho', serif"
        ),
        size_steps=(34.0, 30.0, 27.0),
        line_height_ratio=1.62,
        ascent_ratio=0.84,
        width_factor=1.02,
        is_cjk=True,
    ),
    "Gujarati": LanguageTypography(
        font_key="noto_serif_gujarati",
        font_stack=(
            "'Noto Serif Gujarati', 'Rasa', 'Nirmala UI', "
            "'Kohinoor Gujarati', 'Shruti', serif"
        ),
        size_steps=(30.0, 27.0, 24.0),
        line_height_ratio=1.64,
        ascent_ratio=0.86,
        width_factor=1.05,
        is_indic=True,
    ),
    "French": LanguageTypography(
        font_key="lora_regular",
        font_stack=f"'Lora', {SERIF_FALLBACK}",
        size_steps=(29.0, 26.0, 23.0),
        line_height_ratio=1.46,
        ascent_ratio=0.80,
        width_factor=1.0,
    ),
    "Spanish": LanguageTypography(
        font_key="lora_regular",
        font_stack=f"'Lora', {SERIF_FALLBACK}",
        size_steps=(29.0, 26.0, 23.0),
        line_height_ratio=1.46,
        ascent_ratio=0.80,
        width_factor=1.0,
    ),
}

DEFAULT_TYPOGRAPHY = LanguageTypography(
    font_key="lora_regular",
    font_stack=f"'Lora', {SERIF_FALLBACK}",
    size_steps=(29.0, 26.0, 23.0),
    line_height_ratio=1.50,
    ascent_ratio=0.82,
    width_factor=1.04,
)

TRANSLATION_FONT_KEY = "lora_italic"
TRANSLATION_FONT_STACK = f"'Lora', {SERIF_FALLBACK}"
TRANSLATION_FONT_SIZE = 17.0
TRANSLATION_LINE_HEIGHT = 26.0

AUTHOR_FONT_KEY = "lora_italic"
AUTHOR_FONT_STACK = f"'Lora', {SERIF_FALLBACK}"
AUTHOR_FONT_SIZE = 14.5


@dataclass(frozen=True)
class Quote:
    """Immutable representation of a multilingual quote entry."""

    language: str
    quote: str
    author: str = "Unknown"
    translation: str = ""

    @property
    def display_translation(self) -> str:
        """Return translation text only for non-English quotes when non-empty."""
        if self.language.casefold() == "english":
            return ""
        return self.translation.strip()

    @property
    def display_author(self) -> str:
        """Return a readable author label, falling back to 'Unknown'."""
        cleaned = self.author.strip()
        return cleaned if cleaned else "Unknown"


# ---------------------------------------------------------------------------
# Google Font Downloading, Caching & Subsetting
# ---------------------------------------------------------------------------


def _resolve_google_font_ttf_url(spec: FontSpec, timeout: int = 15) -> str:
    """Resolve the current static TTF download URL from Google Fonts CSS2 API."""
    css_url = f"https://fonts.googleapis.com/css2?family={spec.css_query}&display=swap"
    req = urllib.request.Request(css_url, headers={"User-Agent": "curl/7.68.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            css_text = resp.read().decode("utf-8", errors="ignore")
        match = re.search(r"url\((https://fonts\.gstatic\.com/[^)]+\.ttf)\)", css_text)
        if match:
            return match.group(1)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        logger.debug("CSS2 lookup failed for %s (%s); using pinned URL.", spec.family, exc)
    return spec.fallback_url


def ensure_font_file(
    font_key: str,
    cache_dir: Path = DEFAULT_FONT_CACHE_DIR,
    allow_download: bool = True,
) -> Optional[Path]:
    """Return local path to a cached Google Font TTF, downloading if needed."""
    spec = FONT_REGISTRY.get(font_key)
    if spec is None:
        return None

    cached_path = cache_dir / spec.cache_filename
    if cached_path.exists() and cached_path.stat().st_size > 10_000:
        return cached_path

    if not allow_download:
        logger.warning("Font %s not cached and downloads disabled.", spec.family)
        return None

    cache_dir.mkdir(parents=True, exist_ok=True)
    ttf_url = _resolve_google_font_ttf_url(spec)
    logger.info("Downloading Google Font '%s' (%s) from %s", spec.family, spec.license_name, ttf_url)

    urls_to_try = [ttf_url]
    if spec.fallback_url != ttf_url:
        urls_to_try.append(spec.fallback_url)

    for url in urls_to_try:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "curl/7.68.0"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read()
            if len(data) < 10_000:
                raise ValueError(f"Unexpectedly small font payload ({len(data)} bytes)")

            fd, tmp_name = tempfile.mkstemp(prefix=".font_", suffix=".tmp", dir=str(cache_dir))
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                os.replace(tmp_name, cached_path)
            except Exception:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
                raise

            logger.info("Cached %s (%d KB)", cached_path.name, len(data) // 1024)
            return cached_path
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed downloading %s from %s: %s", spec.family, url, exc)

    return None


def subset_font_to_woff2_data_uri(font_path: Path, text: str) -> Optional[str]:
    """Subset a TTF font to the glyphs required by ``text`` and encode as WOFF2."""
    if not FONTTOOLS_AVAILABLE:
        logger.warning("fontTools not installed; cannot embed subsetted font.")
        return None

    unique_chars = "".join(sorted(set(text)))
    if not unique_chars.strip():
        return None

    try:
        font = TTFont(str(font_path))
        options = ft_subset.Options()
        options.flavor = "woff2"
        # Preserve all OpenType shaping features (crucial for Hindi/Gujarati conjuncts).
        options.layout_features = ["*"]
        options.hinting = False
        options.desubroutinize = True
        options.ignore_missing_glyphs = True
        options.ignore_missing_unicodes = True
        options.notdef_outline = True
        options.name_IDs = [0, 1, 2, 4, 6]
        options.name_legacy = False

        subsetter = ft_subset.Subsetter(options=options)
        subsetter.populate(text=unique_chars)
        subsetter.subset(font)

        buffer = io.BytesIO()
        font.flavor = "woff2"
        font.save(buffer)
        woff2_bytes = buffer.getvalue()
        encoded = base64.b64encode(woff2_bytes).decode("ascii")
        logger.debug(
            "Subsetted %s -> %d bytes WOFF2 (%d unique chars)",
            font_path.name,
            len(woff2_bytes),
            len(unique_chars),
        )
        return f"data:font/woff2;base64,{encoded}"
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed subsetting %s: %s", font_path.name, exc)
        return None


def _build_font_metrics(font_path: Optional[Path]) -> Optional[Tuple[int, Dict[int, str], Dict[str, Tuple[int, int]]]]:
    """Load lightweight advance-width metrics from a TTF for accurate wrapping."""
    if not FONTTOOLS_AVAILABLE or font_path is None or not font_path.exists():
        return None
    try:
        font = TTFont(str(font_path), lazy=True)
        upem = int(font["head"].unitsPerEm)
        cmap = dict(font.getBestCmap() or {})
        hmtx = dict(font["hmtx"].metrics)
        font.close()
        return upem, cmap, hmtx
    except Exception as exc:  # noqa: BLE001
        logger.debug("Could not load metrics from %s: %s", font_path, exc)
        return None


def build_embedded_font_faces_for_quotes(
    quotes: Sequence[Quote],
    cache_dir: Path = DEFAULT_FONT_CACHE_DIR,
    embed_fonts: bool = True,
    allow_download: bool = True,
) -> Tuple[str, Dict[str, Optional[Path]]]:
    """Prepare one deduplicated ``@font-face`` per font across ``quotes``.

    Grouping characters across all slides keeps the embedded WOFF2 payload
    small when rendering a multi-quote rotating SVG.
    """
    chars_by_font: Dict[str, List[str]] = {}

    for q in quotes:
        typo = get_typography(q.language)
        chars_by_font.setdefault(typo.font_key, []).append(q.quote)

        italic_parts = [f"— {q.display_author}"]
        if q.display_translation:
            italic_parts.append(q.display_translation)
        chars_by_font.setdefault(TRANSLATION_FONT_KEY, []).append(" ".join(italic_parts))

    font_paths: Dict[str, Optional[Path]] = {}
    font_face_blocks: List[str] = []

    for font_key, chunks in chars_by_font.items():
        path = ensure_font_file(
            font_key,
            cache_dir=cache_dir,
            allow_download=allow_download if embed_fonts else False,
        )
        font_paths[font_key] = path

        if not embed_fonts or not FONTTOOLS_AVAILABLE or path is None:
            continue

        spec = FONT_REGISTRY[font_key]
        combined_text = "".join(chunks)
        data_uri = subset_font_to_woff2_data_uri(path, combined_text)
        if data_uri:
            font_face_blocks.append(
                f"      @font-face {{\n"
                f"        font-family: '{spec.family}';\n"
                f"        font-style: {spec.style};\n"
                f"        font-weight: {spec.weight};\n"
                f"        font-display: block;\n"
                f"        src: url('{data_uri}') format('woff2');\n"
                f"      }}"
            )

    return "\n".join(font_face_blocks), font_paths


def build_embedded_font_faces(
    quote: Quote,
    typography: LanguageTypography,
    cache_dir: Path = DEFAULT_FONT_CACHE_DIR,
    embed_fonts: bool = True,
    allow_download: bool = True,
) -> Tuple[str, Optional[Path], Optional[Path]]:
    """Backward-compatible single-quote wrapper around font embedding."""
    css, paths = build_embedded_font_faces_for_quotes(
        [quote],
        cache_dir=cache_dir,
        embed_fonts=embed_fonts,
        allow_download=allow_download,
    )
    return css, paths.get(typography.font_key), paths.get(TRANSLATION_FONT_KEY)


# ---------------------------------------------------------------------------
# XML, Unicode & Metric-Aware Wrapping
# ---------------------------------------------------------------------------


def escape_xml(value: str) -> str:
    """Escape text safely for inclusion inside XML/SVG elements and attributes."""
    return xml_escape(value, entities={'"': "&quot;", "'": "&apos;"})


def get_typography(language: str) -> LanguageTypography:
    """Return typography settings for ``language`` with a graceful serif fallback."""
    return LANGUAGE_TYPOGRAPHY.get(language, DEFAULT_TYPOGRAPHY)


def _split_grapheme_units(text: str) -> List[str]:
    """Group combining marks with their base character so matras never split."""
    units: List[str] = []
    for ch in text:
        category = unicodedata.category(ch)
        if units and (category in ("Mn", "Mc", "Me") or ch == "\u200d"):
            units[-1] += ch
        elif units and units[-1].endswith("\u200d"):
            units[-1] += ch
        else:
            units.append(ch)
    return units


def _heuristic_char_width(unit: str, font_size: float, width_factor: float = 1.0) -> float:
    """Fallback visual width estimator when font metrics are unavailable."""
    if not unit:
        return 0.0

    base = unit[0]
    if unicodedata.category(base) in ("Cf", "Mn", "Me"):
        return 0.0

    if unicodedata.east_asian_width(base) in ("W", "F"):
        return font_size * 1.02 * width_factor

    codepoint = ord(base)
    if 0x0900 <= codepoint <= 0x0DFF:
        extra_marks = sum(1 for c in unit[1:] if unicodedata.category(c) == "Mc")
        return font_size * (0.58 + 0.24 * extra_marks) * width_factor

    if base.isspace():
        return font_size * 0.26
    if base in "ijlI1.,;:'!|()[]`’‘":
        return font_size * 0.28 * width_factor
    if base in "mwMW@%#&—–":
        return font_size * 0.80 * width_factor
    if base.isupper():
        return font_size * 0.66 * width_factor

    return font_size * 0.52 * width_factor


def measure_text_width(
    text: str,
    font_size: float,
    width_factor: float = 1.0,
    metrics: Optional[Tuple[int, Dict[int, str], Dict[str, Tuple[int, int]]]] = None,
    is_indic: bool = False,
) -> float:
    """Measure string width in pixels using real TTF glyph advances when available."""
    if metrics is None:
        return sum(
            _heuristic_char_width(unit, font_size, width_factor)
            for unit in _split_grapheme_units(text)
        )

    upem, cmap, hmtx = metrics
    scale = font_size / upem
    # Small safety cushion for Indic shaping where ligatures/matras adjust slightly.
    safety = 1.04 if is_indic else 1.01
    total = 0.0

    for ch in text:
        glyph_name = cmap.get(ord(ch))
        if glyph_name is not None and glyph_name in hmtx:
            total += hmtx[glyph_name][0] * scale
        else:
            total += _heuristic_char_width(ch, font_size, width_factor)

    return total * safety


def _break_long_token(
    token: str,
    max_width: float,
    font_size: float,
    width_factor: float,
    metrics: Optional[Tuple[int, Dict[int, str], Dict[str, Tuple[int, int]]]] = None,
    is_indic: bool = False,
) -> List[str]:
    """Break a single oversized token cleanly along grapheme boundaries."""
    parts: List[str] = []
    current = ""
    current_width = 0.0

    for unit in _split_grapheme_units(token):
        unit_width = measure_text_width(unit, font_size, width_factor, metrics, is_indic)
        if current and current_width + unit_width > max_width:
            parts.append(current)
            current = unit
            current_width = unit_width
        else:
            current += unit
            current_width += unit_width

    if current:
        parts.append(current)
    return parts


def _wrap_cjk(
    text: str,
    max_width: float,
    font_size: float,
    width_factor: float,
    metrics: Optional[Tuple[int, Dict[int, str], Dict[str, Tuple[int, int]]]] = None,
) -> List[str]:
    """Wrap spaceless CJK text while respecting basic kinsoku shori rules."""
    units = _split_grapheme_units(text.strip())
    if not units:
        return []

    lines: List[str] = []
    current_units: List[str] = []
    current_width = 0.0

    for unit in units:
        unit_width = measure_text_width(unit, font_size, width_factor, metrics, False)
        if current_units and current_width + unit_width > max_width:
            if unit in CJK_NO_START and len(current_units) > 1:
                # Oidashi rule: pull the previous unit down so closing punctuation never orphans or overflows.
                carried = current_units.pop()
                lines.append("".join(current_units))
                current_units = [carried, unit]
                current_width = (
                    measure_text_width(carried, font_size, width_factor, metrics, False)
                    + unit_width
                )
            elif len(current_units) > 1 and current_units[-1] in CJK_NO_END:
                dangling = current_units.pop()
                lines.append("".join(current_units))
                current_units = [dangling, unit]
                current_width = (
                    measure_text_width(dangling, font_size, width_factor, metrics, False)
                    + unit_width
                )
            else:
                lines.append("".join(current_units))
                current_units = [unit]
                current_width = unit_width
        else:
            current_units.append(unit)
            current_width += unit_width

    if current_units:
        lines.append("".join(current_units))
    return lines


def wrap_text(
    text: str,
    max_width: float,
    font_size: float,
    language: str = "English",
    metrics: Optional[Tuple[int, Dict[int, str], Dict[str, Tuple[int, int]]]] = None,
) -> List[str]:
    """Wrap ``text`` into lines fitting within ``max_width`` pixels."""
    typo = get_typography(language)
    normalized = " ".join(text.split()) if "\n" not in text else text.strip()
    if not normalized:
        return []

    paragraphs = [p.strip() for p in normalized.splitlines() if p.strip()]
    all_lines: List[str] = []

    for paragraph in paragraphs:
        has_cjk = any(unicodedata.east_asian_width(c) in ("W", "F") for c in paragraph)
        if typo.is_cjk and has_cjk:
            all_lines.extend(
                _wrap_cjk(paragraph, max_width, font_size, typo.width_factor, metrics)
            )
            continue

        words = paragraph.split(" ")
        current = ""
        current_width = 0.0
        space_width = measure_text_width(" ", font_size, typo.width_factor, metrics, False)

        for word in words:
            word_width = measure_text_width(word, font_size, typo.width_factor, metrics, typo.is_indic)

            if word_width > max_width:
                if current:
                    all_lines.append(current)
                    current = ""
                    current_width = 0.0
                chunks = _break_long_token(
                    word, max_width, font_size, typo.width_factor, metrics, typo.is_indic
                )
                all_lines.extend(chunks[:-1])
                current = chunks[-1]
                current_width = measure_text_width(
                    current, font_size, typo.width_factor, metrics, typo.is_indic
                )
                continue

            if not current:
                current = word
                current_width = word_width
            elif current_width + space_width + word_width <= max_width:
                current = f"{current} {word}"
                current_width += space_width + word_width
            else:
                all_lines.append(current)
                current = word
                current_width = word_width

        if current:
            all_lines.append(current)

    return all_lines


# ---------------------------------------------------------------------------
# Data Loading & Selection (Selection Logic Preserved)
# ---------------------------------------------------------------------------


def _parse_quote_entry(entry: object, default_language: str, index: int) -> Quote:
    """Validate and convert a raw JSON object into a ``Quote``."""
    if not isinstance(entry, dict):
        raise ValueError(f"Quote #{index + 1} in '{default_language}' must be a JSON object.")

    raw_quote = entry.get("quote", entry.get("text"))
    if not isinstance(raw_quote, str) or not raw_quote.strip():
        raise ValueError(f"Quote #{index + 1} in '{default_language}' is missing non-empty 'quote'.")

    raw_language = entry.get("language", default_language)
    if not isinstance(raw_language, str) or not raw_language.strip():
        raise ValueError(f"Quote #{index + 1} in '{default_language}' has invalid 'language'.")

    raw_author = entry.get("author", "Unknown")
    if raw_author is None:
        author = "Unknown"
    elif isinstance(raw_author, str):
        author = raw_author.strip() or "Unknown"
    else:
        raise ValueError(f"Quote #{index + 1} in '{default_language}' has invalid 'author'.")

    raw_translation = entry.get("translation", "")
    if raw_translation is None:
        translation = ""
    elif isinstance(raw_translation, str):
        translation = raw_translation.strip()
    else:
        raise ValueError(f"Quote #{index + 1} in '{default_language}' has invalid 'translation'.")

    language = raw_language.strip()
    # Never carry a translation for English quotes.
    if language.casefold() == "english":
        translation = ""

    return Quote(
        language=language,
        quote=raw_quote.strip(),
        author=author,
        translation=translation,
    )


def load_quotes(quotes_path: Path = DEFAULT_QUOTES_PATH) -> Dict[str, List[Quote]]:
    """Load and validate multilingual quotes from JSON.

    Supports both:
      - A dictionary mapping language names to lists of quote objects.
      - A flat list of quote objects (automatically grouped by ``language``).
    """
    if not quotes_path.exists():
        raise FileNotFoundError(f"Quotes file not found: {quotes_path}")

    try:
        data = json.loads(quotes_path.read_text(encoding="utf-8"))
    except UnicodeDecodeError as exc:
        raise ValueError(f"Quotes file must be valid UTF-8: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {quotes_path}: {exc}") from exc

    quotes_by_language: Dict[str, List[Quote]] = {}

    if isinstance(data, dict):
        if not data:
            raise ValueError("Quotes JSON object cannot be empty.")
        for lang_key, entries in data.items():
            if not isinstance(lang_key, str) or not lang_key.strip():
                raise ValueError(f"Invalid language key: {lang_key!r}")
            if not isinstance(entries, list) or not entries:
                raise ValueError(f"Language '{lang_key}' must map to a non-empty list.")
            quotes_by_language[lang_key.strip()] = [
                _parse_quote_entry(entry, lang_key.strip(), idx)
                for idx, entry in enumerate(entries)
            ]
        return quotes_by_language

    if isinstance(data, list):
        if not data:
            raise ValueError("Quotes JSON list cannot be empty.")
        for idx, entry in enumerate(data):
            if not isinstance(entry, dict) or not isinstance(entry.get("language"), str):
                raise ValueError(f"Quote #{idx + 1} must be an object with a 'language' field.")
            parsed = _parse_quote_entry(entry, entry["language"].strip(), idx)
            quotes_by_language.setdefault(parsed.language, []).append(parsed)
        return quotes_by_language

    raise ValueError("Quotes JSON must be either an object grouped by language or a list of quotes.")


def select_quote(
    quotes_by_language: Mapping[str, Sequence[Quote]],
    language: Optional[str] = None,
    rng: Optional[random.Random] = None,
) -> Quote:
    """Select a random language and then a random quote from that language."""
    if not quotes_by_language:
        raise ValueError("Cannot select a quote from an empty database.")

    chooser = rng if rng is not None else random.SystemRandom()

    if language is not None:
        lookup = {k.casefold(): k for k in quotes_by_language}
        resolved = lookup.get(language.strip().casefold())
        if resolved is None:
            available = ", ".join(sorted(quotes_by_language))
            raise ValueError(f"Unknown language '{language}'. Available: {available}")
        chosen_language = resolved
    else:
        chosen_language = chooser.choice(list(quotes_by_language.keys()))

    candidates = quotes_by_language[chosen_language]
    if not candidates:
        raise ValueError(f"No quotes found for language '{chosen_language}'.")

    return chooser.choice(candidates)


def select_all_quotes(
    quotes_by_language: Mapping[str, Sequence[Quote]],
    language: Optional[str] = None,
) -> List[Quote]:
    """Return every quote in the database, optionally restricted by language."""
    if not quotes_by_language:
        raise ValueError("Cannot select quotes from an empty database.")

    if language is not None:
        lookup = {k.casefold(): k for k in quotes_by_language}
        resolved = lookup.get(language.strip().casefold())
        if resolved is None:
            available = ", ".join(sorted(quotes_by_language))
            raise ValueError(f"Unknown language '{language}'. Available: {available}")
        return list(quotes_by_language[resolved])

    return [
        quote
        for candidates in quotes_by_language.values()
        for quote in candidates
    ]


def select_quotes_batch(
    quotes_by_language: Mapping[str, Sequence[Quote]],
    count: int = DEFAULT_QUOTE_COUNT,
    language: Optional[str] = None,
    rng: Optional[random.Random] = None,
) -> List[Quote]:
    """Select ``count`` quotes balanced across languages for cycling display.

    When ``language`` is omitted, picks one random quote per shuffled language
    before repeating any language, ensuring multilingual variety across each
    70-second rotation cycle.
    """
    if count < 1:
        raise ValueError("Quote count must be at least 1.")
    if not quotes_by_language:
        raise ValueError("Cannot select quotes from an empty database.")

    chooser = rng if rng is not None else random.SystemRandom()

    if language is not None:
        lookup = {k.casefold(): k for k in quotes_by_language}
        resolved = lookup.get(language.strip().casefold())
        if resolved is None:
            available = ", ".join(sorted(quotes_by_language))
            raise ValueError(f"Unknown language '{language}'. Available: {available}")
        pool = list(quotes_by_language[resolved])
        chooser.shuffle(pool)
        if count <= len(pool):
            return pool[:count]
        return [pool[i % len(pool)] for i in range(count)]

    selected: List[Quote] = []
    languages = list(quotes_by_language.keys())
    used_per_lang: Dict[str, set[int]] = {lang: set() for lang in languages}

    while len(selected) < count:
        chooser.shuffle(languages)
        for lang in languages:
            if len(selected) >= count:
                break
            candidates = quotes_by_language[lang]
            available_indices = [i for i in range(len(candidates)) if i not in used_per_lang[lang]]
            if not available_indices:
                used_per_lang[lang].clear()
                available_indices = list(range(len(candidates)))
            idx = chooser.choice(available_indices)
            used_per_lang[lang].add(idx)
            selected.append(candidates[idx])

    return selected


# ---------------------------------------------------------------------------
# Editorial Transparent SVG Rendering
# ---------------------------------------------------------------------------


def _choose_quote_layout(
    quote: Quote,
    typography: LanguageTypography,
    main_metrics: Optional[Tuple[int, Dict[int, str], Dict[str, Tuple[int, int]]]],
) -> Tuple[float, float, List[str]]:
    """Select balanced editorial font size, line height, and wrapped lines."""
    chosen_size = typography.size_steps[-1]
    chosen_lines: List[str] = []

    for idx, font_size in enumerate(typography.size_steps):
        lines = wrap_text(quote.quote, CONTENT_WIDTH, font_size, quote.language, main_metrics)
        chosen_size = font_size
        chosen_lines = lines
        # Avoid leaving a tiny widow fragment on the last CJK line when a slightly smaller size balances cleanly.
        has_short_cjk_widow = typography.is_cjk and len(lines) >= 2 and len(lines[-1]) <= 3
        if idx == 0 and len(lines) <= 2 and not has_short_cjk_widow:
            break
        if idx == 1 and len(lines) <= 3 and not has_short_cjk_widow:
            break

    line_height = round(chosen_size * typography.line_height_ratio, 1)
    return chosen_size, line_height, chosen_lines


def _layout_single_slide(
    quote: Quote,
    main_metrics: Optional[Tuple[int, Dict[int, str], Dict[str, Tuple[int, int]]]],
    italic_metrics: Optional[Tuple[int, Dict[int, str], Dict[str, Tuple[int, int]]]],
) -> Tuple[LanguageTypography, float, float, List[str], List[str], float, float, int]:
    """Compute vertical baselines and required height for a single quote slide."""
    typography = get_typography(quote.language)
    quote_size, quote_line_height, quote_lines = _choose_quote_layout(
        quote, typography, main_metrics
    )

    translation_text = quote.display_translation
    translation_lines: List[str] = []
    if translation_text:
        translation_lines = wrap_text(
            translation_text,
            CONTENT_WIDTH,
            TRANSLATION_FONT_SIZE,
            language="English",
            metrics=italic_metrics,
        )

    quote_start_y = PADDING_TOP + (quote_size * typography.ascent_ratio)
    last_quote_baseline = quote_start_y + ((len(quote_lines) - 1) * quote_line_height)
    quote_visual_bottom = last_quote_baseline + (quote_size * (1.0 - typography.ascent_ratio + 0.14))

    translation_start_y = 0.0
    if translation_lines:
        translation_gap = 20.0
        translation_start_y = quote_visual_bottom + translation_gap + (TRANSLATION_FONT_SIZE * 0.80)
        last_trans_baseline = translation_start_y + ((len(translation_lines) - 1) * TRANSLATION_LINE_HEIGHT)
        content_bottom = last_trans_baseline + (TRANSLATION_FONT_SIZE * 0.28)
        author_gap = 28.0
    else:
        content_bottom = quote_visual_bottom
        author_gap = 30.0

    author_y = content_bottom + author_gap + (AUTHOR_FONT_SIZE * 0.80)
    slide_height = int(round(author_y + (AUTHOR_FONT_SIZE * 0.30) + PADDING_BOTTOM))
    return (
        typography,
        quote_size,
        quote_line_height,
        quote_lines,
        translation_lines,
        quote_start_y,
        translation_start_y,
        slide_height,
    )


def _render_slide_markup(
    quote: Quote,
    lang_class: str,
    quote_size: float,
    quote_line_height: float,
    quote_lines: Sequence[str],
    translation_lines: Sequence[str],
    quote_start_y: float,
    translation_start_y: float,
    author_y: float,
    indent: str = "  ",
) -> str:
    """Render SVG text elements for one quote slide."""
    quote_tspans = "\n".join(
        f'{indent}  <tspan x="{PADDING_X}" dy="{"0" if i == 0 else f"{quote_line_height:.1f}"}">{escape_xml(line)}</tspan>'
        for i, line in enumerate(quote_lines)
    )
    parts = [
        f'{indent}<text class="quote-text {lang_class}" x="{PADDING_X}" y="{quote_start_y:.1f}" font-size="{quote_size:.1f}">',
        quote_tspans,
        f"{indent}</text>",
    ]
    if translation_lines:
        trans_tspans = "\n".join(
            f'{indent}  <tspan x="{PADDING_X}" dy="{"0" if i == 0 else f"{TRANSLATION_LINE_HEIGHT:.1f}"}">{escape_xml(line)}</tspan>'
            for i, line in enumerate(translation_lines)
        )
        parts.extend(
            [
                f'{indent}<text class="translation-text" x="{PADDING_X}" y="{translation_start_y:.1f}" font-size="{TRANSLATION_FONT_SIZE:.1f}">',
                trans_tspans,
                f"{indent}</text>",
            ]
        )

    author_label = escape_xml(f"— {quote.display_author}")
    author_x = SVG_WIDTH - PADDING_X
    parts.append(
        f'{indent}<text class="author-text" x="{author_x}" y="{author_y:.1f}" font-size="{AUTHOR_FONT_SIZE:.1f}" text-anchor="end">{author_label}</text>'
    )
    return "\n".join(parts)


def render_svg(
    quote: Quote,
    cache_dir: Path = DEFAULT_FONT_CACHE_DIR,
    embed_fonts: bool = True,
    allow_download: bool = True,
) -> str:
    """Render a transparent, editorial typography SVG for a single ``Quote``."""
    return render_rotating_svg(
        [quote],
        interval_seconds=DEFAULT_INTERVAL_SECONDS,
        cache_dir=cache_dir,
        embed_fonts=embed_fonts,
        allow_download=allow_download,
    )


def render_rotating_svg(
    quotes: Sequence[Quote],
    interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
    fade_seconds: float = DEFAULT_FADE_SECONDS,
    cache_dir: Path = DEFAULT_FONT_CACHE_DIR,
    embed_fonts: bool = True,
    allow_download: bool = True,
) -> str:
    """Render a transparent editorial SVG cycling one quote every ``interval_seconds``.

    When ``len(quotes) == 1``, renders a static single-quote SVG.
    When ``len(quotes) > 1``, uses pure CSS ``@keyframes`` opacity transitions
    (no JavaScript, no external API) so each quote displays cleanly for
    ``interval_seconds`` (e.g., 70 seconds) inside GitHub READMEs.
    """
    if not quotes:
        raise ValueError("Cannot render an SVG without at least one quote.")
    if interval_seconds <= 0:
        raise ValueError("interval_seconds must be positive.")

    font_face_css, font_paths = build_embedded_font_faces_for_quotes(
        quotes=quotes,
        cache_dir=cache_dir,
        embed_fonts=embed_fonts,
        allow_download=allow_download,
    )

    metrics_cache: Dict[str, Optional[Tuple[int, Dict[int, str], Dict[str, Tuple[int, int]]]]] = {
        key: _build_font_metrics(path) for key, path in font_paths.items()
    }
    italic_metrics = metrics_cache.get(TRANSLATION_FONT_KEY)

    layouts = []
    lang_class_rules: Dict[str, str] = {}
    for q in quotes:
        typo = get_typography(q.language)
        safe_slug = re.sub(r"[^a-z0-9]+", "-", q.language.casefold()).strip("-") or "default"
        lang_class = f"lang-{safe_slug}"
        lang_class_rules[lang_class] = typo.font_stack
        layout = _layout_single_slide(q, metrics_cache.get(typo.font_key), italic_metrics)
        layouts.append((q, lang_class, layout))

    svg_height = max(item[2][7] for item in layouts)
    is_rotating = len(quotes) > 1

    # Language-specific font-family rules.
    lang_css = "\n".join(
        f"    .{cls} {{\n      font-family: {stack};\n    }}"
        for cls, stack in lang_class_rules.items()
    )

    animation_css = ""
    if is_rotating:
        count = len(quotes)
        total_duration = count * interval_seconds
        fade = min(fade_seconds, interval_seconds * 0.15)
        hold_end = interval_seconds - fade
        p_fade_in = (fade / total_duration) * 100.0
        p_hold_end = (hold_end / total_duration) * 100.0
        p_slot_end = (interval_seconds / total_duration) * 100.0

        # Use negative animation-delay so slide 0 starts fully visible at t=0s
        # and every subsequent slide enters cleanly on its exact 70s boundary.
        slide_delays = []
        for idx in range(count):
            offset = (idx * interval_seconds) - fade
            if idx == 0:
                delay = -fade
            else:
                delay = -(total_duration - offset)
            slide_delays.append(
                f"    .slide-{idx} {{\n"
                f"      opacity: {'1' if idx == 0 else '0'};\n"
                f"      animation-delay: {delay:.2f}s;\n"
                f"    }}"
            )
        delays_css = "\n".join(slide_delays)

        animation_css = f"""
    .slide {{
      opacity: 0;
      animation: quote-cycle {total_duration:.2f}s ease-in-out infinite;
    }}
    @keyframes quote-cycle {{
      0% {{ opacity: 0; }}
      {p_fade_in:.4f}% {{ opacity: 1; }}
      {p_hold_end:.4f}% {{ opacity: 1; }}
      {p_slot_end:.4f}% {{ opacity: 0; }}
      100% {{ opacity: 0; }}
    }}
{delays_css}
    @media (prefers-reduced-motion: reduce) {{
      .slide {{
        animation: none;
        opacity: 0;
      }}
      .slide-0 {{
        opacity: 1;
      }}
    }}"""

    body_blocks: List[str] = []
    for idx, (q, lang_class, layout) in enumerate(layouts):
        (
            _typo,
            quote_size,
            quote_line_height,
            quote_lines,
            translation_lines,
            quote_start_y,
            _translation_start_y,
            slide_height,
        ) = layout
        # Vertically center shorter slides within the shared viewBox so transitions stay calm.
        offset_y = (svg_height - slide_height) / 2.0 if is_rotating else 0.0
        adj_quote_y = quote_start_y + offset_y
        adj_trans_y = _translation_start_y + offset_y
        # Recalculate author baseline using the same offset.
        base_author_y = slide_height - PADDING_BOTTOM - (AUTHOR_FONT_SIZE * 0.30)
        adj_author_y = base_author_y + offset_y

        if is_rotating:
            inner = _render_slide_markup(
                q,
                lang_class,
                quote_size,
                quote_line_height,
                quote_lines,
                translation_lines,
                adj_quote_y,
                adj_trans_y,
                adj_author_y,
                indent="    ",
            )
            body_blocks.append(f'  <g class="slide slide-{idx}">\n{inner}\n  </g>')
        else:
            body_blocks.append(
                _render_slide_markup(
                    q,
                    lang_class,
                    quote_size,
                    quote_line_height,
                    quote_lines,
                    translation_lines,
                    adj_quote_y,
                    adj_trans_y,
                    adj_author_y,
                    indent="  ",
                )
            )

    first_q = quotes[0]
    title_parts = [first_q.quote]
    if first_q.display_translation:
        title_parts.append(f"({first_q.display_translation})")
    title_parts.append(f"— {first_q.display_author}")
    if is_rotating:
        escaped_title = escape_xml(
            f"Rotating multilingual quotes (changes every {interval_seconds:g}s) — " + " ".join(title_parts)
        )
        aria_label = escape_xml(
            f"Rotating multilingual inspirational quotes changing every {interval_seconds:g} seconds"
        )
    else:
        escaped_title = escape_xml(" ".join(title_parts))
        aria_label = escape_xml(f"Quote in {first_q.language}: {' '.join(title_parts)}")

    embedded_block = f"\n{font_face_css}\n" if font_face_css else "\n"
    body_markup = "\n\n".join(body_blocks)

    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="{SVG_WIDTH}" height="{svg_height}" viewBox="0 0 {SVG_WIDTH} {svg_height}" role="img" aria-label="{aria_label}">
  <title>{escaped_title}</title>
  <style><![CDATA[
    /* Google Fonts embedded as subsetted WOFF2 under SIL OFL-1.1 */{embedded_block}
    .quote-text {{
      font-weight: 400;
      font-style: normal;
      fill: #1F2328;
    }}
{lang_css}
    .translation-text {{
      font-family: {TRANSLATION_FONT_STACK};
      font-weight: 400;
      font-style: italic;
      fill: #57606A;
    }}
    .author-text {{
      font-family: {AUTHOR_FONT_STACK};
      font-weight: 400;
      font-style: italic;
      fill: #6E7781;
      letter-spacing: 0.02em;
    }}
    @media (prefers-color-scheme: dark) {{
      .quote-text {{
        fill: #E6EDF3;
      }}
      .translation-text {{
        fill: #9DA7B3;
      }}
      .author-text {{
        fill: #8B949E;
      }}
    }}{animation_css}
  ]]></style>

{body_markup}
</svg>
"""
    return svg


def write_svg_atomic(svg_content: str, output_path: Path) -> None:
    """Write SVG content atomically using UTF-8 and LF line endings."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{output_path.stem}_",
        suffix=".tmp",
        dir=str(output_path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(svg_content)
        os.replace(tmp_name, output_path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def generate_quote_svg(
    quotes_path: Path = DEFAULT_QUOTES_PATH,
    output_path: Path = DEFAULT_OUTPUT_PATH,
    language: Optional[str] = None,
    seed: Optional[int] = None,
    font_cache_dir: Path = DEFAULT_FONT_CACHE_DIR,
    embed_fonts: bool = True,
    count: Optional[int] = None,
    interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
) -> List[Quote]:
    """End-to-end helper: load quotes, select batch, render SVG, and save."""
    quotes_by_language = load_quotes(quotes_path)
    total_quotes = sum(len(items) for items in quotes_by_language.values())
    logger.info(
        "Loaded %d quotes across %d languages from %s",
        total_quotes,
        len(quotes_by_language),
        quotes_path,
    )

    rng = random.Random(seed) if seed is not None else None
    if count is None:
        selected = select_all_quotes(quotes_by_language, language=language)
    elif count < 1:
        raise ValueError("Quote count must be at least 1.")
    elif count == 1:
        selected = [select_quote(quotes_by_language, language=language, rng=rng)]
    else:
        selected = select_quotes_batch(quotes_by_language, count=count, language=language, rng=rng)

    summary = ", ".join(f"{q.language} ({q.display_author})" for q in selected)
    logger.info("Selected %d quote(s): %s", len(selected), summary)

    svg_content = render_rotating_svg(
        selected,
        interval_seconds=interval_seconds,
        cache_dir=font_cache_dir,
        embed_fonts=embed_fonts,
    )
    write_svg_atomic(svg_content, output_path)
    logger.info(
        "Saved transparent SVG to %s (%.1f KB, %d slide(s), %.0fs interval)",
        output_path,
        len(svg_content.encode("utf-8")) / 1024.0,
        len(selected),
        interval_seconds,
    )
    return selected


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description="Generate a transparent, editorial multilingual quote SVG."
    )
    parser.add_argument(
        "--quotes",
        type=Path,
        default=DEFAULT_QUOTES_PATH,
        help="Path to the JSON quotes database (default: quotes.json).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_PATH,
        help="Destination path for the generated SVG file (default: quote.svg).",
    )
    parser.add_argument(
        "--language",
        type=str,
        default=None,
        help="Optional language name to restrict selection.",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Optional random seed for deterministic output.",
    )
    parser.add_argument(
        "--font-cache",
        type=Path,
        default=DEFAULT_FONT_CACHE_DIR,
        help="Directory for caching downloaded Google Font TTF files.",
    )
    parser.add_argument(
        "--no-embed-fonts",
        action="store_true",
        help="Skip embedding subsetted WOFF2 fonts (uses fallback font stacks).",
    )
    parser.add_argument(
        "--count",
        type=int,
        default=None,
        help="Number of quotes to cycle; omit to use every quote in the JSON (use 1 for static).",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_INTERVAL_SECONDS,
        help=f"Seconds each quote stays visible before crossfading (default: {DEFAULT_INTERVAL_SECONDS:g}).",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Run the quote generator CLI."""
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    if not args.verbose:
        logging.getLogger("fontTools").setLevel(logging.WARNING)

    try:
        selected = generate_quote_svg(
            quotes_path=args.quotes,
            output_path=args.output,
            language=args.language,
            seed=args.seed,
            font_cache_dir=args.font_cache,
            embed_fonts=not args.no_embed_fonts,
            count=args.count,
            interval_seconds=args.interval,
        )
        for idx, q in enumerate(selected, start=1):
            logger.debug("[%d] (%s) %s", idx, q.language, q.quote)
        return 0
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to generate quote SVG: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
