"""Pillow rendering of 640x640 sensor screens for the Kraken's round LCD.

This module is pure :mod:`PIL` (Pillow) with **no Qt dependency** so it can run
inside the engine thread without touching the GUI toolkit.  It produces 640x640
RGB images designed for a *round* display: only the circle inscribed in the
square is physically visible, so every piece of content is kept inside a circle
of radius 320 (centred on the canvas) with an additional safe margin.

Available styles (see :data:`STYLES`):

``liquid_ring``
    CAM-classic look: a thin gray full ring with a thick purple arc whose sweep
    is proportional to the liquid temperature, a huge centred temperature
    number, and pump/fan RPM in the footer.

``cpu_gpu``
    A horizontally split screen: CPU (cyan accent) on top, GPU (green accent) on
    the bottom, each showing a big temperature plus a horizontal load bar.

``triple``
    Everything at a glance: the liquid temperature large in the centre, CPU on
    the left and GPU on the right at medium size, with pump and fan RPM along
    the bottom.

``gpu_dial``
    GPU, CPU and liquid temperatures with a colour-gradient GPU dial.

The rendered frame is written as a PNG (typically to ``/dev/shm`` so the engine
can push it to the device via ``set_lcd_static`` without SSD wear at ~0.5 Hz).
"""

from __future__ import annotations

import json
import logging
import math
import tempfile
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from openkraken.backend import lcd_styles
from openkraken.config import DEFAULT_CONFIG_DIR

_LOGGER = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# Public style registry
# --------------------------------------------------------------------------- #

STYLES: dict[str, str] = {
    "liquid_ring": "Liquid ring",      # huge liquid temp, purple arc gauge around rim
    "cpu_gpu": "CPU / GPU split",      # two half-dials: CPU temp+load top, GPU temp+load bottom
    "gpu_dial": "GPU dial + CPU / liquid",
    "thermal_overview": "Thermal overview",
    "triple": "All sensors",           # liquid center-big, cpu left, gpu right, pump/fan footer
}

# --------------------------------------------------------------------------- #
# Geometry and palette
# --------------------------------------------------------------------------- #

CANVAS = 640
CENTER = (CANVAS / 2.0, CANVAS / 2.0)
RADIUS = 320.0          # inscribed-circle radius (corners are not visible)
SAFE_MARGIN = 24.0      # keep content this far inside the visible circle
SAFE_RADIUS = RADIUS - SAFE_MARGIN

# Design language (mirrors gui/theme.py COLORS where relevant).
_BG = (13, 14, 18)            # #0d0e12 near-black background
_ACCENT = (124, 58, 237)      # #7c3aed NZXT purple
_TEXT = (236, 237, 241)       # #ecedf1 primary numbers
_TEXT_DIM = (139, 142, 152)   # #8b8e98 labels
_RING_BG = (42, 45, 57)       # #2a2d39 unfilled ring / track
_OK = (52, 211, 153)          # #34d399 green
_WARN = (251, 191, 36)        # #fbbf24 amber
_CRIT = (239, 68, 68)         # #ef4444 red
_CPU = (56, 189, 248)         # #38bdf8 cyan
_GPU = (52, 211, 153)         # #34d399 green

# Vendor badges: wordmark text + brand colour (stylised, not the trademarked
# logos). Drawn next to the CPU/GPU readouts; vendor is auto-detected.
_VENDOR_BADGES: dict[str, tuple[str, tuple[int, int, int]]] = {
    "amd": ("AMD", (237, 28, 36)),       # AMD red
    "intel": ("INTEL", (0, 113, 197)),   # Intel blue
    "nvidia": ("NVIDIA", (118, 185, 0)), # NVIDIA green
}

# Per-metric warning / critical thresholds (°C).
_THRESHOLDS: dict[str, tuple[float, float]] = {
    "cpu": (75.0, 88.0),
    "gpu": (85.0, 100.0),
    "liquid": (42.0, 50.0),
}

# Gauge sweep: 270° arc, the classic open-bottom dial (135° .. 405°).
_ARC_START = 135.0
_ARC_SWEEP = 270.0

# Liquid temperature range mapped onto the ring sweep.
_LIQUID_MIN = 20.0
_LIQUID_MAX = 60.0

_PLACEHOLDER = "--"

# Font candidate chain. DejaVu Sans Bold is the design font, but it is not
# universally installed: Debian/Ubuntu ship it in fonts-dejavu-core (hence the
# truetype/dejavu path), while on Arch it is the optional ttf-dejavu package and
# lives in a differently named directory. So the chain widens to the other
# metric-generous bold sans families that a desktop is likely to already have
# (ttf-liberation, noto-fonts — both satisfy Arch's virtual "ttf-font"). Bare
# file names are resolved by Pillow, which walks the standard font directories;
# the absolute paths are there to make the common cases deterministic.
#
# Anything here beats the fallback: PIL's built-in font is a bitmap face that
# looks badly aliased scaled up to the 210 px temperature readout.
_FONT_CANDIDATES = (
    # DejaVu Sans Bold — the intended face.
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",  # Debian/Ubuntu
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",              # Arch
    "DejaVuSans-Bold.ttf",
    # Liberation Sans Bold — metric-compatible with Arial, on most desktops.
    "/usr/share/fonts/liberation/LiberationSans-Bold.ttf",   # Arch
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",  # Debian
    "LiberationSans-Bold.ttf",
    # Noto Sans Bold — the last broad fallback.
    "/usr/share/fonts/noto/NotoSans-Bold.ttf",               # Arch
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",      # Debian
    "NotoSans-Bold.ttf",
)

# --------------------------------------------------------------------------- #
# Data container
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class LcdMetricHistory:
    end: float
    sample_interval: float
    series: dict[str, list[tuple[float, float]]]


@dataclass
class LcdData:
    """Snapshot of the values a sensor screen can display.

    Any field may be ``None`` (sensor missing / device disconnected); those are
    rendered as ``"--"``.
    """

    liquid_temp: float | None
    cpu_temp: float | None
    cpu_load: float | None
    gpu_temp: float | None
    gpu_load: float | None
    pump_rpm: int | None
    fan_rpm: int | None
    #: Hardware vendor tags ("amd"/"intel"/"nvidia"/None) for the CPU/GPU badges.
    cpu_vendor: str | None = None
    gpu_vendor: str | None = None
    #: Colour of the liquid arc when below the warn threshold (RGB 0-255).
    ring_color: tuple[int, int, int] = _ACCENT
    metric_history: LcdMetricHistory | None = None
    pump_duty: float | None = None
    fan_duty: float | None = None
    cpu_freq_mhz: float | None = None
    gpu_power_w: float | None = None
    ram_used_gb: float | None = None
    ram_total_gb: float | None = None
    gpu_vram_used_mb: float | None = None
    gpu_vram_total_mb: float | None = None


# --------------------------------------------------------------------------- #
# Font caching
# --------------------------------------------------------------------------- #

_FONT_CACHE: dict[int, ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}


def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Return a bold font of *size* px, cached at module level by size.

    Tries the DejaVuSans-Bold candidate chain, then falls back to the bundled
    PIL default font (which still honours ``size`` on Pillow >= 10).
    """
    cached = _FONT_CACHE.get(size)
    if cached is not None:
        return cached

    font: ImageFont.FreeTypeFont | ImageFont.ImageFont | None = None
    for candidate in _FONT_CANDIDATES:
        try:
            font = ImageFont.truetype(candidate, size)
            break
        except OSError:
            continue

    if font is None:
        _LOGGER.warning(
            "no bold TrueType face found (tried DejaVu/Liberation/Noto); "
            "falling back to PIL's bitmap font at %d px. Install a font "
            "package (Arch: ttf-dejavu; Debian: fonts-dejavu-core) for "
            "legible LCD sensor screens.",
            size,
        )
        try:
            font = ImageFont.load_default(size=size)
        except TypeError:
            # Very old Pillow without the size kwarg.
            font = ImageFont.load_default()

    _FONT_CACHE[size] = font
    return font


# --------------------------------------------------------------------------- #
# Small drawing helpers
# --------------------------------------------------------------------------- #


def _temp_color(value: float | None, kind: str) -> tuple[int, int, int]:
    """Pick text color for a temperature *value* given its metric *kind*."""
    if value is None:
        return _TEXT_DIM
    warn, crit = _THRESHOLDS.get(kind, (float("inf"), float("inf")))
    if value >= crit:
        return _CRIT
    if value >= warn:
        return _WARN
    return _TEXT


def _measure(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
) -> tuple[float, float]:
    """Return (width, height) of *text* using the font's tight bounding box."""
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    return (right - left, bottom - top)


def _draw_text_anchored(
    draw: ImageDraw.ImageDraw,
    xy: tuple[float, float],
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: tuple[int, int, int],
    anchor: str = "mm",
) -> None:
    """Draw *text* with a PIL anchor, tolerating fonts that lack anchor support."""
    try:
        draw.text(xy, text, font=font, fill=fill, anchor=anchor)
    except (ValueError, AttributeError):
        # Bitmap default font: emulate centre/middle anchoring manually.
        w, h = _measure(draw, text, font)
        x, y = xy
        if anchor and anchor[0] == "m":
            x -= w / 2.0
        elif anchor and anchor[0] == "r":
            x -= w
        if len(anchor) > 1 and anchor[1] == "m":
            y -= h / 2.0
        elif len(anchor) > 1 and anchor[1] in ("s", "b"):
            y -= h
        draw.text((x, y), text, font=font, fill=fill)


def _fmt_temp(value: float | None) -> str:
    """Integer-rounded temperature string, or the placeholder."""
    if value is None:
        return _PLACEHOLDER
    return f"{round(value):d}"


def _fmt_load(value: float | None) -> str:
    """Integer load-percentage string with ``%``, or the placeholder."""
    if value is None:
        return _PLACEHOLDER
    return f"{round(value):d}%"


def _fmt_rpm(value: int | None) -> str:
    """RPM string, or the placeholder."""
    if value is None:
        return _PLACEHOLDER
    return f"{int(value)}"


def _new_canvas() -> tuple[Image.Image, ImageDraw.ImageDraw]:
    """Create a fresh background image and an anti-aliased draw context."""
    img = Image.new("RGB", (CANVAS, CANVAS), _BG)
    draw = ImageDraw.Draw(img)
    return img, draw


def _arc_bbox(radius: float) -> tuple[float, float, float, float]:
    """Bounding box (x0, y0, x1, y1) for a circle of *radius* about CENTER."""
    cx, cy = CENTER
    return (cx - radius, cy - radius, cx + radius, cy + radius)


def _draw_load_bar(
    draw: ImageDraw.ImageDraw,
    x0: float,
    y: float,
    x1: float,
    height: float,
    fraction: float | None,
    color: tuple[int, int, int],
) -> None:
    """Draw a rounded horizontal load bar from *x0* to *x1* centred on *y*.

    *fraction* is 0..1; ``None`` leaves the track empty (dimmed).
    """
    radius = height / 2.0
    top = y - radius
    bottom = y + radius
    # Track.
    draw.rounded_rectangle((x0, top, x1, bottom), radius=radius, fill=_RING_BG)
    if not fraction:
        return
    frac = max(0.0, min(1.0, fraction))
    fill_w = (x1 - x0) * frac
    if fill_w < height:
        fill_w = height  # keep the rounded cap visible for tiny values
    draw.rounded_rectangle(
        (x0, top, x0 + fill_w, bottom), radius=radius, fill=color
    )


#: Where users may drop their own official vendor logo PNGs (RGBA, any size);
#: e.g. ``~/.config/openkraken/logos/nvidia.png``. Used in preference to the
#: built-in stylised wordmark so the project ships no trademarked artwork.
LOGO_DIR = Path.home() / ".config" / "openkraken" / "logos"

#: Cache of loaded+scaled logo images, keyed by (vendor, target_height).
_LOGO_CACHE: dict[tuple[str, int], Image.Image | None] = {}

#: Bundled OpenKraken droplet mark (used as the "Liquid" logo on sensor screens).
_APP_MARK_PATH = Path(__file__).resolve().parent.parent / "resources" / "openkraken-mark.png"
_APP_MARK_CACHE: dict[int, Image.Image | None] = {}


def _load_app_mark(target_h: int) -> Image.Image | None:
    """Load and scale the bundled OpenKraken droplet mark to *target_h* px."""
    if target_h in _APP_MARK_CACHE:
        return _APP_MARK_CACHE[target_h]
    mark: Image.Image | None = None
    try:
        if _APP_MARK_PATH.is_file():
            src = Image.open(_APP_MARK_PATH).convert("RGBA")
            scale = target_h / max(1, src.height)
            mark = src.resize((max(1, round(src.width * scale)), target_h))
    except (OSError, ValueError) as exc:
        _LOGGER.warning("could not load app mark %s: %s", _APP_MARK_PATH, exc)
    _APP_MARK_CACHE[target_h] = mark
    return mark


def _load_vendor_logo(vendor: str, target_h: int) -> Image.Image | None:
    """Load and scale a user-supplied ``<vendor>.png`` to *target_h* px, or None."""
    key = (vendor, target_h)
    if key in _LOGO_CACHE:
        return _LOGO_CACHE[key]
    logo: Image.Image | None = None
    path = LOGO_DIR / f"{vendor}.png"
    try:
        if path.is_file():
            src = Image.open(path).convert("RGBA")
            scale = target_h / max(1, src.height)
            logo = src.resize((max(1, round(src.width * scale)), target_h))
    except (OSError, ValueError) as exc:  # unreadable / not an image
        _LOGGER.warning("could not load vendor logo %s: %s", path, exc)
        logo = None
    _LOGO_CACHE[key] = logo
    return logo


def _draw_vendor_badge(
    img: Image.Image,
    draw: ImageDraw.ImageDraw,
    center: tuple[float, float],
    vendor: str | None,
    size: int = 22,
    anchor: str = "center",
    max_width: float | None = None,
) -> None:
    """Draw the vendor mark at *center* (no-op if vendor unknown).

    Prefers a user-supplied ``LOGO_DIR/<vendor>.png`` (official artwork the user
    is entitled to); otherwise falls back to a stylised wordmark badge so the
    project itself bundles no trademarked logos.  *anchor* is ``"center"`` or
    ``"left"`` (``center[0]`` is then the mark's left edge); *max_width* scales a
    wide logo down so it still fits its slot (logos vary a lot in aspect ratio).
    """
    key = (vendor or "").lower()
    entry = _VENDOR_BADGES.get(key)
    if entry is None:
        return
    cx, cy = center

    logo = _load_vendor_logo(key, target_h=int(size * 1.6))
    if logo is not None:
        if max_width is not None and logo.width > max_width:
            scale = max_width / logo.width
            logo = logo.resize((int(max_width), max(1, int(logo.height * scale))))
        x = int(cx) if anchor == "left" else int(cx - logo.width / 2)
        img.paste(logo, (x, int(cy - logo.height / 2)), logo)
        return

    text, color = entry
    font = _font(size)
    pad_x, pad_y = 9.0, 4.0
    w, h = _measure(draw, text, font)
    bx = cx + w / 2.0 + pad_x if anchor == "left" else cx
    x0, y0 = bx - w / 2.0 - pad_x, cy - h / 2.0 - pad_y
    x1, y1 = bx + w / 2.0 + pad_x, cy + h / 2.0 + pad_y
    draw.rounded_rectangle((x0, y0, x1, y1), radius=(y1 - y0) / 2.0, outline=color, width=2)
    _draw_text_anchored(draw, (bx, cy), text, font, color, anchor="mm")


def _draw_liquid_arc(
    draw: ImageDraw.ImageDraw,
    liquid_temp: float | None,
    ring_radius: float,
    track_w: int = 14,
    arc_w: int = 26,
    ring_color: tuple[int, int, int] = _ACCENT,
) -> None:
    """Draw the full track ring + the liquid-temperature value arc (shared).

    *ring_color* tints the arc while the temperature is below the warn
    threshold; warn/crit still override it amber/red so the safety cue survives.
    """
    arc_box = _arc_bbox(ring_radius)
    draw.arc(arc_box, start=_ARC_START, end=_ARC_START + _ARC_SWEEP, fill=_RING_BG, width=track_w)
    if liquid_temp is None:
        return
    frac = max(0.0, min(1.0, (liquid_temp - _LIQUID_MIN) / (_LIQUID_MAX - _LIQUID_MIN)))
    sweep = _ARC_SWEEP * frac
    if sweep <= 0.5:
        return
    arc_color = _temp_color(liquid_temp, "liquid")
    if arc_color == _TEXT:  # below warn -> user-chosen ring colour
        arc_color = ring_color
    draw.arc(arc_box, start=_ARC_START, end=_ARC_START + sweep, fill=arc_color, width=arc_w)


# --------------------------------------------------------------------------- #
# Style: liquid_ring
# --------------------------------------------------------------------------- #


def _render_liquid_ring(data: LcdData) -> Image.Image:
    """Render the CAM-classic liquid-temperature ring style."""
    img, draw = _new_canvas()
    cx, cy = CENTER

    ring_radius = SAFE_RADIUS - 14.0
    _draw_liquid_arc(draw, data.liquid_temp, ring_radius, ring_color=data.ring_color)
    value_color = _temp_color(data.liquid_temp, "liquid") if data.liquid_temp is not None else _TEXT_DIM

    # "LIQUID" label above the big number.
    label_font = _font(46)
    _draw_text_anchored(
        draw, (cx, cy - 150), "LIQUID", label_font, _TEXT_DIM, anchor="mm"
    )

    # Huge centred temperature number (~200 px digits) with a small "°C" suffix.
    big_font = _font(210)
    temp_text = _fmt_temp(data.liquid_temp)
    tw, th = _measure(draw, temp_text, big_font)
    suffix_font = _font(58)
    suffix = "°C"
    sw, _sh = _measure(draw, suffix, suffix_font)
    gap = 14.0
    # Centre the (number + suffix) group as a unit on cx.
    group_w = tw + gap + sw
    num_cx = cx - group_w / 2.0 + tw / 2.0
    _draw_text_anchored(
        draw, (num_cx, cy + 2), temp_text, big_font, value_color, anchor="mm"
    )
    suffix_x = num_cx + tw / 2.0 + gap + sw / 2.0
    _draw_text_anchored(
        draw, (suffix_x, cy - th / 2.0 + 36), suffix, suffix_font, _TEXT_DIM, anchor="mm"
    )

    # Pump / fan RPM small at the bottom, inside the dial opening.
    foot_font = _font(34)
    foot_label_font = _font(26)
    foot_y = cy + 150
    pump_x = cx - 96
    fan_x = cx + 96
    _draw_text_anchored(
        draw, (pump_x, foot_y), "PUMP", foot_label_font, _TEXT_DIM, anchor="mm"
    )
    _draw_text_anchored(
        draw,
        (pump_x, foot_y + 34),
        _fmt_rpm(data.pump_rpm),
        foot_font,
        _TEXT if data.pump_rpm is not None else _TEXT_DIM,
        anchor="mm",
    )
    _draw_text_anchored(
        draw, (fan_x, foot_y), "FAN", foot_label_font, _TEXT_DIM, anchor="mm"
    )
    _draw_text_anchored(
        draw,
        (fan_x, foot_y + 34),
        _fmt_rpm(data.fan_rpm),
        foot_font,
        _TEXT if data.fan_rpm is not None else _TEXT_DIM,
        anchor="mm",
    )

    return img


# --------------------------------------------------------------------------- #
# Style: cpu_gpu
# --------------------------------------------------------------------------- #


def _render_half(
    img: Image.Image,
    draw: ImageDraw.ImageDraw,
    band_center_y: float,
    label: str,
    accent: tuple[int, int, int],
    kind: str,
    temp: float | None,
    load: float | None,
    vendor: str | None = None,
) -> None:
    """Render one half (CPU or GPU) of the split screen.

    The half is laid out around *band_center_y*: a small accent label and a big
    temperature on a line, with a horizontal load bar beneath.
    """
    cx, cy = CENTER

    label_font = _font(40)
    big_font = _font(132)
    unit_font = _font(40)
    load_font = _font(34)

    temp_y = band_center_y - 34
    bar_y = band_center_y + 70

    # Horizontal extent of the load bar, clipped to the inscribed safe circle at
    # the bar's own y-offset (the widest, outermost element of the band) and
    # pulled in a little so the rounded caps never kiss the rim.
    bar_dy = abs(bar_y - cy)
    half_w = math.sqrt(max(0.0, SAFE_RADIUS**2 - bar_dy**2)) - 16.0
    half_w = max(60.0, half_w)
    bar_x0 = cx - half_w
    bar_x1 = cx + half_w
    # Accent label (e.g. "CPU") above the number, with the vendor badge beside it.
    label_y = band_center_y - 116
    _draw_text_anchored(draw, (cx, label_y), label, label_font, accent, anchor="mm")
    if vendor:
        lw, _lh = _measure(draw, label, label_font)
        # Left-anchored just right of the label, width-capped so a wide wordmark
        # (e.g. AMD) clears the label and stays inside the round bezel.
        _draw_vendor_badge(
            img, draw, (cx + lw / 2.0 + 14, label_y), vendor,
            size=18, anchor="left", max_width=70,
        )

    temp_text = _fmt_temp(temp)
    color = _temp_color(temp, kind)
    tw, th = _measure(draw, temp_text, big_font)
    unit = "°"
    uw, _uh = _measure(draw, unit, unit_font)
    gap = 8.0
    group_w = tw + gap + uw
    num_cx = cx - group_w / 2.0 + tw / 2.0
    _draw_text_anchored(
        draw, (num_cx, temp_y), temp_text, big_font, color, anchor="mm"
    )
    _draw_text_anchored(
        draw,
        (num_cx + tw / 2.0 + gap + uw / 2.0, temp_y - th / 2.0 + 30),
        unit,
        unit_font,
        _TEXT_DIM,
        anchor="mm",
    )

    # Load bar beneath the temperature.
    frac = None if load is None else load / 100.0
    _draw_load_bar(draw, bar_x0, bar_y, bar_x1, 18.0, frac, accent)
    _draw_text_anchored(
        draw,
        (cx, bar_y + 34),
        _fmt_load(load),
        load_font,
        _TEXT if load is not None else _TEXT_DIM,
        anchor="mm",
    )


def _render_cpu_gpu(data: LcdData) -> Image.Image:
    """Render the CPU (top) / GPU (bottom) split style."""
    img, draw = _new_canvas()
    cx, cy = CENTER

    # Horizontal divider across the visible circle.
    div_half = math.sqrt(max(0.0, SAFE_RADIUS**2 - 0.0))  # widest chord, at center
    draw.line(
        (cx - div_half + 30, cy, cx + div_half - 30, cy),
        fill=_RING_BG,
        width=3,
    )

    _render_half(
        img,
        draw,
        band_center_y=cy - 156,
        label="CPU",
        accent=_CPU,
        kind="cpu",
        temp=data.cpu_temp,
        load=data.cpu_load,
        vendor=data.cpu_vendor,
    )
    _render_half(
        img,
        draw,
        band_center_y=cy + 156,
        label="GPU",
        accent=_GPU,
        kind="gpu",
        temp=data.gpu_temp,
        load=data.gpu_load,
        vendor=data.gpu_vendor,
    )

    return img


# --------------------------------------------------------------------------- #
# Style: triple
# --------------------------------------------------------------------------- #


def _render_triple(data: LcdData) -> Image.Image:
    """Render the all-sensors screen: rim ring + liquid centre, CPU/GPU sides,
    vendor badges, and a pump/fan footer (visuals lifted to clear the footer)."""
    img, draw = _new_canvas()
    cx, cy = CENTER

    # Liquid-temperature arc around the rim (shared with the liquid_ring style).
    _draw_liquid_arc(
        draw, data.liquid_temp, SAFE_RADIUS - 14.0, track_w=12, arc_w=20, ring_color=data.ring_color
    )

    # --- Liquid, large, centred and lifted up. ---
    liquid_y = cy - 92
    # The OpenKraken droplet mark stands in for the "LIQUID" label.
    mark = _load_app_mark(target_h=46)
    if mark is not None:
        img.paste(mark, (int(cx - mark.width / 2), int(liquid_y - 92 - mark.height / 2)), mark)
    else:
        _draw_text_anchored(
            draw, (cx, liquid_y - 92), "LIQUID", _font(32), _TEXT_DIM, anchor="mm"
        )
    liquid_text = _fmt_temp(data.liquid_temp)
    liquid_color = _temp_color(data.liquid_temp, "liquid")
    liquid_font = _font(138)
    liquid_unit_font = _font(42)
    lw, lh = _measure(draw, liquid_text, liquid_font)
    unit = "°C"
    uw, _uh = _measure(draw, unit, liquid_unit_font)
    gap = 10.0
    num_cx = cx - (lw + gap + uw) / 2.0 + lw / 2.0
    _draw_text_anchored(
        draw, (num_cx, liquid_y), liquid_text, liquid_font, liquid_color, anchor="mm"
    )
    _draw_text_anchored(
        draw,
        (num_cx + lw / 2.0 + gap + uw / 2.0, liquid_y - lh / 2.0 + 28),
        unit,
        liquid_unit_font,
        _TEXT_DIM,
        anchor="mm",
    )

    # --- CPU (left) and GPU (right), medium, with vendor badges. ---
    side_label_font = _font(28)
    side_temp_font = _font(60)
    side_load_font = _font(28)
    side_y = cy + 72
    cpu_x = cx - 118
    gpu_x = cx + 118

    def _side(x: float, label: str, accent: tuple[int, int, int], kind: str,
              temp: float | None, load: float | None, vendor: str | None) -> None:
        # Vendor logo replaces the CPU/GPU text label; fall back to the label
        # (or wordmark badge) when no logo image is installed for this vendor.
        logo = _load_vendor_logo((vendor or "").lower(), target_h=34) if vendor else None
        if logo is not None:
            max_w = 150.0
            if logo.width > max_w:
                s = max_w / logo.width
                logo = logo.resize((int(max_w), max(1, int(logo.height * s))))
            img.paste(logo, (int(x - logo.width / 2), int(side_y - 50 - logo.height / 2)), logo)
        elif vendor and (vendor or "").lower() in _VENDOR_BADGES:
            _draw_vendor_badge(img, draw, (x, side_y - 50), vendor, size=20)
        else:
            _draw_text_anchored(draw, (x, side_y - 48), label, side_label_font, accent, anchor="mm")
        temp_text = _fmt_temp(temp)
        if temp is not None:
            temp_text += "°"
        _draw_text_anchored(
            draw, (x, side_y), temp_text, side_temp_font, _temp_color(temp, kind), anchor="mm"
        )
        _draw_text_anchored(
            draw,
            (x, side_y + 44),
            _fmt_load(load),
            side_load_font,
            _TEXT_DIM if load is None else _TEXT,
            anchor="mm",
        )

    _side(cpu_x, "CPU", _CPU, "cpu", data.cpu_temp, data.cpu_load, data.cpu_vendor)
    _side(gpu_x, "GPU", _GPU, "gpu", data.gpu_temp, data.gpu_load, data.gpu_vendor)

    # Thin vertical divider between the two side columns.
    draw.line((cx, side_y - 36, cx, side_y + 52), fill=_RING_BG, width=2)

    # --- Pump + fan RPM footer row, well clear of the side block. ---
    foot_label_font = _font(22)
    foot_font = _font(28)
    foot_y = cy + 178
    pump_x = cx - 108
    fan_x = cx + 108
    _draw_text_anchored(draw, (pump_x, foot_y), "PUMP", foot_label_font, _TEXT_DIM, anchor="mm")
    _draw_text_anchored(
        draw,
        (pump_x, foot_y + 28),
        _fmt_rpm(data.pump_rpm),
        foot_font,
        _TEXT if data.pump_rpm is not None else _TEXT_DIM,
        anchor="mm",
    )
    _draw_text_anchored(draw, (fan_x, foot_y), "FAN", foot_label_font, _TEXT_DIM, anchor="mm")
    _draw_text_anchored(
        draw,
        (fan_x, foot_y + 28),
        _fmt_rpm(data.fan_rpm),
        foot_font,
        _TEXT if data.fan_rpm is not None else _TEXT_DIM,
        anchor="mm",
    )

    return img


# --------------------------------------------------------------------------- #
# Style: gpu_dial
# --------------------------------------------------------------------------- #

_GPU_DIAL_MIN = 20
_GPU_DIAL_MAX = 100
_GPU_DIAL_START = 144
_GPU_DIAL_SWEEP = 252
_GPU_DIAL_COLORS = ((47, 235, 168), (252, 221, 78), (255, 79, 85))


DialPosition = tuple[int, int, int]
GPU_DIAL_SENSORS = ("gpu", "cpu", "liquid")
GPU_DIAL_DETAILS = {"gpu": "gpu_load", "cpu": "cpu_load", "liquid": "pump"}
GPU_DIAL_NAMES = {"gpu": "GPU", "cpu": "CPU", "liquid": "LIQUID"}
GPU_DIAL_NAME_LIMIT = 40

# The user's layout file can override text positions and sizes while streaming.
GPU_DIAL_LAYOUT_PATH = DEFAULT_CONFIG_DIR / "gpu-dial-layout.json"
GPU_DIAL_LAYOUT: dict[str, DialPosition | None] = {
    "gpu_label": (320, 150, 29),
    "gpu_temp": (320, 245, 144),
    "gpu_load": None,
    "cpu_label": (219, 380, 29),
    "cpu_temp": (219, 437, 69),
    "cpu_load": None,
    "liquid_label": (421, 380, 29),
    "liquid_temp": (421, 437, 69),
    "pump": None,
}


@dataclass(frozen=True)
class GpuDialLayout:
    positions: dict[str, DialPosition | None]
    hidden_sensors: frozenset[str] = frozenset()
    display_names: dict[str, str] = field(default_factory=dict)
    hidden_details: frozenset[str] = frozenset()

    def name(self, sensor: str) -> str:
        return self.display_names.get(sensor, GPU_DIAL_NAMES[sensor])

    def shows_detail(self, sensor: str) -> bool:
        return sensor not in self.hidden_details and self.positions[GPU_DIAL_DETAILS[sensor]] is not None


def gpu_dial_detail_position(temperature: DialPosition) -> DialPosition:
    """Place a new secondary reading below the current temperature."""
    x, y, size = temperature
    offset = round(size * 0.39) + 23
    return x, min(CANVAS - 1, y + offset), 31


_gpu_dial_preview: GpuDialLayout | None = None


def preview_gpu_dial_layout(layout: GpuDialLayout | None) -> None:
    """Use a temporary layout in this process until the editor closes."""
    global _gpu_dial_preview
    _gpu_dial_preview = layout


def _gpu_dial_layout_from_json(overrides) -> GpuDialLayout:
    if not isinstance(overrides, dict):
        raise ValueError("expected an object")
    overrides = dict(overrides)
    hidden = overrides.pop("hidden_sensors", [])
    if not isinstance(hidden, list) or any(key not in GPU_DIAL_SENSORS for key in hidden):
        raise ValueError("hidden_sensors must list GPU dial sensor names")
    hidden_details = overrides.pop("hidden_details", [])
    if not isinstance(hidden_details, list) or any(key not in GPU_DIAL_SENSORS for key in hidden_details):
        raise ValueError("hidden_details must list GPU dial sensor names")
    names = overrides.pop("display_names", {})
    if not isinstance(names, dict) or any(
        key not in GPU_DIAL_SENSORS or not isinstance(name, str)
        or not 0 < len(name.strip()) <= GPU_DIAL_NAME_LIMIT or not name.isprintable()
        for key, name in names.items()
    ):
        raise ValueError("display_names must contain printable sensor names")
    layout = dict(GPU_DIAL_LAYOUT)
    for key, value in overrides.items():
        if value is None and key in GPU_DIAL_LAYOUT and GPU_DIAL_LAYOUT[key] is None:
            layout[key] = None
            continue
        if key not in layout or not isinstance(value, list) or len(value) != 3:
            raise ValueError(f"expected a known element and [x, y, size] for {key}")
        if any(type(item) is not int for item in value):
            raise ValueError(f"expected integer coordinates and size for {key}")
        x, y, size = value
        if not (0 <= x < CANVAS and 0 <= y < CANVAS and 10 <= size <= 240):
            raise ValueError(f"coordinates or font size out of range for {key}")
        layout[key] = (x, y, size)
    return GpuDialLayout(layout, frozenset(hidden), names, frozenset(hidden_details))


@lru_cache(maxsize=1)
def _read_gpu_dial_layout(path: Path, stamp: int) -> GpuDialLayout:
    try:
        return _gpu_dial_layout_from_json(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        _LOGGER.warning("Invalid GPU dial layout at %s: %s", path, exc)
        return GpuDialLayout(dict(GPU_DIAL_LAYOUT))


def load_gpu_dial_layout() -> GpuDialLayout:
    try:
        stamp = GPU_DIAL_LAYOUT_PATH.stat().st_mtime_ns
    except OSError:
        return GpuDialLayout(dict(GPU_DIAL_LAYOUT))
    return _read_gpu_dial_layout(GPU_DIAL_LAYOUT_PATH, stamp)


def _gpu_dial_layout_payload(layout: GpuDialLayout) -> dict:
    return {
        **layout.positions,
        "hidden_sensors": sorted(layout.hidden_sensors),
        "display_names": layout.display_names,
        "hidden_details": sorted(layout.hidden_details),
    }


def save_gpu_dial_layout(layout: GpuDialLayout) -> None:
    path = GPU_DIAL_LAYOUT_PATH
    payload = _gpu_dial_layout_payload(layout)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            json.dump(payload, file, indent=2)
            file.write("\n")
            file.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    _read_gpu_dial_layout.cache_clear()


def _gpu_dial_color(fraction: float) -> tuple[int, int, int]:
    index = min(int(fraction * 2), 1)
    blend = fraction * 2 - index
    cold, hot = _GPU_DIAL_COLORS[index : index + 2]
    return tuple(round(start + (end - start) * blend) for start, end in zip(cold, hot))


def gpu_dial_text(data: LcdData, layout: GpuDialLayout) -> dict[str, str]:
    def temperature(value):
        return f"{_fmt_temp(value)}°" if value is not None and math.isfinite(value) else _PLACEHOLDER

    def load(value):
        return _fmt_load(value) if value is not None and math.isfinite(value) else _PLACEHOLDER

    pump = _fmt_rpm(data.pump_rpm)
    elements = {}
    for sensor, value, detail in (
        ("gpu", data.gpu_temp, load(data.gpu_load)),
        ("cpu", data.cpu_temp, load(data.cpu_load)),
        ("liquid", data.liquid_temp, pump),
    ):
        if sensor in layout.hidden_sensors:
            continue
        elements[f"{sensor}_label"] = layout.name(sensor)
        elements[f"{sensor}_temp"] = temperature(value)
        if layout.shows_detail(sensor):
            elements[GPU_DIAL_DETAILS[sensor]] = detail
    return elements


def _gpu_dial_glyph_bounds(text: str, size: int) -> tuple[int, int, int, int]:
    """Return the rendered text extent relative to its centre anchor."""
    font = _font(size)
    try:
        return font.getbbox(text, anchor="mm")
    except (ValueError, TypeError):
        left, top, right, bottom = font.getbbox(text)
        width, height = right - left, bottom - top
        return (-width // 2, -height // 2, width // 2, height // 2)


def _gpu_dial_text_runs(
    key: str, text: str, size: int
) -> tuple[tuple[str, float, int, int], ...]:
    if not key.endswith("_temp") or not text.endswith("°"):
        return ((text, 0, 0, size),)
    digits = text.removesuffix("°")
    left, top, right, _ = _gpu_dial_glyph_bounds(digits, size)
    digits_x = -(left + right) / 2

    degree_size = max(8, round(size * 0.48))
    degree_left, degree_top, _, _ = _gpu_dial_glyph_bounds("°", degree_size)
    degree_x = digits_x + right + max(1, round(size * 0.025)) - degree_left
    degree_y = top - degree_top
    return ((digits, digits_x, 0, size), ("°", degree_x, degree_y, degree_size))


def gpu_dial_text_size(key: str, text: str, size: int) -> tuple[float, int, float, int]:
    bounds = []
    for label, dx, dy, font_size in _gpu_dial_text_runs(key, text, size):
        left, top, right, bottom = _gpu_dial_glyph_bounds(label, font_size)
        bounds.append((left + dx, top + dy, right + dx, bottom + dy))
    lefts, tops, rights, bottoms = zip(*bounds)
    return min(lefts), min(tops), max(rights), max(bottoms)


def render_gpu_dial(data: LcdData, layout: GpuDialLayout | None = None) -> Image.Image:
    """Render three temperatures with optional secondary readings."""
    img, draw = _new_canvas()
    cx, cy = CENTER
    radius = SAFE_RADIUS - 12
    arc_box = _arc_bbox(radius)

    for degree in range(_GPU_DIAL_SWEEP):
        color = _gpu_dial_color(degree / (_GPU_DIAL_SWEEP - 1))
        start = _GPU_DIAL_START + degree
        draw.arc(arc_box, start, start + 2, fill=color, width=12)

    gpu_temp = data.gpu_temp
    layout = layout or _gpu_dial_preview or load_gpu_dial_layout()
    if gpu_temp is not None and math.isfinite(gpu_temp) and "gpu" not in layout.hidden_sensors:
        fraction = max(0.0, min(1.0, (gpu_temp - _GPU_DIAL_MIN) / (_GPU_DIAL_MAX - _GPU_DIAL_MIN)))
        angle = math.radians(_GPU_DIAL_START + fraction * _GPU_DIAL_SWEEP)
        x = cx + (radius - 5) * math.cos(angle)
        y = cy + (radius - 5) * math.sin(angle)
        draw.ellipse((x - 13, y - 13, x + 13, y + 13), fill=_gpu_dial_color(fraction))
        draw.ellipse((x - 7, y - 7, x + 7, y + 7), fill=_TEXT)

    for key, text in gpu_dial_text(data, layout).items():
        x, y, size = layout.positions[key]
        is_detail = key in GPU_DIAL_DETAILS.values()
        subtle = (177, 184, 195)
        if key.endswith("_label") or (is_detail and text == _PLACEHOLDER):
            color = _TEXT_DIM
        else:
            color = subtle if is_detail else _TEXT
        for label, dx, dy, font_size in _gpu_dial_text_runs(key, text, size):
            ink = subtle if label == "°" and key.endswith("_temp") else color
            _draw_text_anchored(draw, (x + dx, y + dy), label, _font(font_size), ink)

    return img


def _render_thermal_overview(data: LcdData) -> Image.Image:
    """Show liquid temperature in the centre and matched CPU/GPU readings below."""
    background = (10, 16, 20)
    text = (239, 244, 245)
    secondary = (162, 181, 188)
    track = (33, 49, 57)
    accent = (91, 219, 192)
    image = Image.new("RGB", (CANVAS, CANVAS), background)
    draw = ImageDraw.Draw(image)

    # Open at the bottom. The fill grows outwards from twelve o'clock so the
    # liquid's visual weight stays centred as the temperature changes.
    radius = 280
    width = 12
    start, end = 136, 404
    box = _arc_bbox(radius)
    draw.arc(box, start, end, fill=track, width=width)
    liquid = data.liquid_temp
    if liquid is not None and math.isfinite(liquid):
        fraction = max(0.0, min(1.0, (liquid - 20) / 35))
        if liquid >= _THRESHOLDS["liquid"][1]:
            accent = (250, 103, 105)
        elif liquid >= _THRESHOLDS["liquid"][0]:
            accent = (251, 191, 104)
        half_sweep = (end - start) * fraction / 2
        angle_start, angle_end = 270 - half_sweep, 270 + half_sweep
        draw.arc(box, angle_start, angle_end, fill=accent, width=width)
        for angle in (angle_start, angle_end):
            radians = math.radians(angle)
            x = CENTER[0] + (radius - width / 2) * math.cos(radians)
            y = CENTER[1] + (radius - width / 2) * math.sin(radians)
            cap = width / 2
            draw.ellipse((x - cap, y - cap, x + cap, y + cap), fill=accent)

    def temperature(x: int, y: int, value: float | None, size: int, color: tuple[int, int, int]):
        label = f"{_fmt_temp(value)}°" if value is not None and math.isfinite(value) else _PLACEHOLDER
        for glyphs, dx, dy, font_size in _gpu_dial_text_runs("thermal_temp", label, size):
            ink = secondary if glyphs in ("°", _PLACEHOLDER) else color
            _draw_text_anchored(draw, (x + dx, y + dy), glyphs, _font(font_size), ink)

    _draw_text_anchored(draw, (320, 148), "LIQUID", _font(32), secondary)
    temperature(320, 238, liquid, 158, text)
    draw.line((215, 331, 425, 331), fill=track, width=2)

    for x, label, value, load in (
        (215, "CPU", data.cpu_temp, data.cpu_load),
        (425, "GPU", data.gpu_temp, data.gpu_load),
    ):
        _draw_text_anchored(draw, (x, 374), label, _font(29), secondary)
        temperature(x, 428, value, 76, text)
        usage = _fmt_load(load) if load is not None and math.isfinite(load) else _PLACEHOLDER
        _draw_text_anchored(draw, (x, 483), usage, _font(30), secondary)

    return image


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #

_RENDERERS = {
    "liquid_ring": _render_liquid_ring,
    "cpu_gpu": _render_cpu_gpu,
    "triple": _render_triple,
    "gpu_dial": render_gpu_dial,
    "thermal_overview": _render_thermal_overview,
}


def style_choices() -> dict[str, str]:
    custom = lcd_styles.style_choices()
    names = list(STYLES.values()) + list(custom.values())
    return {
        **STYLES,
        **{
            key: f"{name} ({key.removeprefix(lcd_styles.CUSTOM_PREFIX)})" if names.count(name) > 1 else name
            for key, name in custom.items()
        },
    }


def style_export(style: str, ring_color: tuple[int, int, int] | None = None) -> dict:
    """Return a standalone file for the selected style and its layout."""
    if style in STYLES:
        preset = {"version": 1, "name": STYLES[style], "base": style}
        if style == "gpu_dial":
            preset["layout"] = _gpu_dial_layout_payload(load_gpu_dial_layout())
        if style in ("liquid_ring", "triple") and ring_color is not None:
            preset["ring_color"] = "#{:02x}{:02x}{:02x}".format(*ring_color)
        return preset
    if lcd_styles.get_style(style) is None:
        raise ValueError("The style file is missing or invalid.")
    name = style.removeprefix(lcd_styles.CUSTOM_PREFIX)
    return json.loads((lcd_styles.STYLES_DIR / f"{name}.json").read_text(encoding="utf-8"))


def _style_fraction(data, source, low, high):
    value = getattr(data, source)
    if value is None or not math.isfinite(value):
        return 0.0
    return max(0, min(1, (value - low) / (high - low)))


def _draw_style_trace(draw, payload, history):
    if history is None:
        return
    x, y, width, height, source, seconds, low, high, color, stroke = payload
    start = history.end - seconds
    previous = None
    for stamp, value in history.series.get(source, ()):
        if not start <= stamp <= history.end or not math.isfinite(value):
            continue
        px = x + (stamp - start) * (width - 1) / seconds
        py = y + (height - 1) * (1 - max(0, min(1, (value - low) / (high - low))))
        if previous is not None and 0 <= stamp - previous[0] <= max(4, 3 * history.sample_interval):
            draw.line((previous[1], previous[2], px, py), fill=color, width=stroke)
        else:
            draw.point((px, py), fill=color)
        previous = stamp, px, py


def _render_shared_style(background, elements, data: LcdData) -> Image.Image:
    image = Image.new("RGB", (CANVAS, CANVAS), background)
    draw = ImageDraw.Draw(image)
    for kind, payload in elements:
        if kind in ("rect", "ellipse"):
            x, y, width, height, color, outline, stroke = payload
            shape = draw.rectangle if kind == "rect" else draw.ellipse
            shape((x, y, x + width - 1, y + height - 1), fill=color, outline=outline, width=stroke)
            continue
        if kind == "arc":
            x, y, radius, thickness, start, degrees, source, low, high, color, track = payload
            box = (x - radius, y - radius, x + radius, y + radius)
            if source is None:
                draw.arc(box, start, start + degrees, fill=color, width=thickness)
            else:
                draw.arc(box, start, start + degrees, fill=track, width=thickness)
                fraction = _style_fraction(data, source, low, high)
                if fraction:
                    draw.arc(box, start, start + degrees * fraction, fill=color, width=thickness)
            continue
        if kind == "trace":
            _draw_style_trace(draw, payload, data.metric_history)
            continue
        if kind == "bar":
            x, y, width, height, segments, source, low, high, color, track = payload
            fraction = _style_fraction(data, source, low, high)
            if segments == 1:
                radius = min(width, height) / 2
                draw.rounded_rectangle(
                    (x, y, x + width - 1, y + height - 1), radius=radius, fill=track
                )
                fill_width = round(width * fraction)
                if fill_width:
                    draw.rounded_rectangle(
                        (x, y, x + fill_width - 1, y + height - 1),
                        radius=min(fill_width, height) / 2, fill=color,
                    )
                continue
            filled = round(segments * fraction)
            gap = min(5, width // segments - 1)
            for index in range(segments):
                left = x + index * width // segments
                right = x + (index + 1) * width // segments - gap - 1
                draw.rectangle((left, y, right, y + height - 1), fill=color if index < filled else track)
            continue
        x, y, value, anchor, font_size, color, suffix, decimals = payload
        if kind == "metric":
            metric = getattr(data, value)
            if suffix is None:
                suffix = "°" if value.endswith("_temp") else "%" if value.endswith(("_load", "_duty")) else ""
            value = _PLACEHOLDER if metric is None or not math.isfinite(metric) else f"{metric:.{decimals}f}{suffix}"
        _draw_text_anchored(draw, (x, y), value, _font(font_size), color, anchor)
    return image


def render(style: str, data: LcdData) -> Image.Image:
    """Render a 640x640 RGB sensor screen for the given *style*.

    Unknown styles fall back to ``"liquid_ring"`` (logged), so a stale config
    value can never crash the engine's render loop.
    """
    if style.startswith(lcd_styles.CUSTOM_PREFIX):
        preset = lcd_styles.get_style(style)
        if preset is not None:
            _, kind, content = preset
            if kind.startswith("#"):
                return _render_shared_style(kind, content, data)
            if content["layout"] is not None:
                try:
                    layout = _gpu_dial_layout_from_json(content["layout"])
                except ValueError:
                    return _render_liquid_ring(data)
                return render_gpu_dial(data, layout)
            if content["ring_color"] is not None:
                data = replace(data, ring_color=tuple(bytes.fromhex(content["ring_color"][1:])))
            return _RENDERERS[kind](data)
        return _render_liquid_ring(data)

    renderer = _RENDERERS.get(style)
    if renderer is None:
        _LOGGER.warning("unknown LCD style %r; falling back to 'liquid_ring'", style)
        renderer = _render_liquid_ring
    return renderer(data)


def render_to_file(
    style: str,
    data: LcdData,
    path: str = "/dev/shm/openkraken_lcd.png",
) -> str:
    """Render *style*/*data* and write it as a PNG to *path*; return *path*.

    Defaults to ``/dev/shm`` (tmpfs) so the engine can write a fresh frame at
    ~0.5 Hz without wearing the SSD.
    """
    img = render(style, data)
    img.save(path, format="PNG")
    _LOGGER.debug("rendered LCD style %r to %s", style, path)
    return path
