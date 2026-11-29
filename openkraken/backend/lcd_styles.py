"""Portable, data-only LCD layouts loaded from the user's styles folder."""

from __future__ import annotations

import json
import logging
import re
from functools import lru_cache
from pathlib import Path

from openkraken.config import DEFAULT_CONFIG_DIR

STYLES_DIR = DEFAULT_CONFIG_DIR / "styles"
CUSTOM_PREFIX = "file:"
METRICS = {
    "cpu_temp", "gpu_temp", "liquid_temp", "cpu_load", "gpu_load",
    "pump_rpm", "fan_rpm", "pump_duty", "fan_duty", "cpu_freq_mhz",
    "gpu_power_w", "ram_used_gb", "ram_total_gb", "gpu_vram_used_mb", "gpu_vram_total_mb",
}
BUILTINS = {"gpu_dial", "thermal_overview", "liquid_ring", "cpu_gpu", "triple"}
_LOGGER = logging.getLogger(__name__)
_FILE_SIZE_LIMIT = 128 * 1024


def _integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"expected an integer from {low} to {high}")
    return value


def _color(value):
    if not isinstance(value, str) or re.fullmatch(r"#[\da-fA-F]{6}", value, re.ASCII) is None:
        raise ValueError("expected a #RRGGBB colour")
    return value


def _element(raw):
    if not isinstance(raw, dict):
        raise ValueError("expected a style element")
    kind = raw.get("kind")
    x, y = (_integer(raw.get(axis), 0, 639) for axis in ("x", "y"))
    color = _color(raw.get("color", "#ecedf1"))
    if kind in ("rect", "ellipse", "trace"):
        width = _integer(raw.get("width"), 1, 640 - x)
        height = _integer(raw.get("height"), 1, 640 - y)
        if kind in ("rect", "ellipse"):
            outline = raw.get("outline")
            if outline is not None:
                _color(outline)
            stroke = _integer(raw.get("stroke", 1), 1, 32)
            return kind, (x, y, width, height, color, outline, stroke)
        source = raw.get("source")
        if source not in METRICS:
            raise ValueError("unknown trace metric")
        seconds = _integer(raw.get("seconds", 60), 5, 600)
        low = _integer(raw.get("min"), -1000, 99999)
        high = _integer(raw.get("max"), low + 1, 100000)
        stroke = _integer(raw.get("stroke", 3), 1, 24)
        return kind, (x, y, width, height, source, seconds, low, high, color, stroke)
    if kind == "arc":
        source = raw.get("source") or None
        if source is not None and source not in METRICS:
            raise ValueError("unknown arc metric")
        radius = _integer(raw.get("radius"), 1, 320)
        thickness = _integer(raw.get("height", 8), 1, radius)
        start = _integer(raw.get("start", 0), -360, 360)
        degrees = _integer(raw.get("sweep", 270), 1, 360)
        low = _integer(raw.get("min", 0), -1000, 99999)
        high = _integer(raw.get("max", 100), low + 1, 100000)
        track = _color(raw.get("track", "#2a2d39"))
        return kind, (x, y, radius, thickness, start, degrees, source, low, high, color, track)
    if kind == "bar":
        source = raw.get("source")
        if source not in METRICS:
            raise ValueError("unknown bar metric")
        width = _integer(raw.get("width"), 1, 640 - x)
        height = _integer(raw.get("height"), 1, 640 - y)
        segments = _integer(raw.get("segments", 1), 1, min(40, width))
        low = _integer(raw.get("min"), -1000, 99999)
        high = _integer(raw.get("max"), low + 1, 100000)
        track = _color(raw.get("track", "#2a2d39"))
        return kind, (x, y, width, height, segments, source, low, high, color, track)
    if kind not in ("text", "metric"):
        raise ValueError("unknown style element kind")
    text = raw.get("text") if kind == "text" else raw.get("source")
    if kind == "metric":
        if text not in METRICS:
            raise ValueError("unknown text metric")
    elif not isinstance(text, str) or not 0 < len(text) <= 80 or not text.isprintable():
        raise ValueError("invalid text element")
    anchor = raw.get("anchor", "mm")
    if anchor not in ("lm", "mm", "rm"):
        raise ValueError("invalid text anchor")
    size = _integer(raw.get("size"), 8, 240)
    suffix = raw.get("suffix")
    if suffix is not None and (
        kind != "metric" or not isinstance(suffix, str) or len(suffix) > 12
        or (suffix and not suffix.isprintable())
    ):
        raise ValueError("invalid metric suffix")
    decimals = _integer(raw.get("decimals", 0), 0, 2)
    return kind, (x, y, text, anchor, size, color, suffix, decimals)


def compile_style(raw):
    """Validate a theme and prepare its draw commands."""
    if not isinstance(raw, dict) or raw.get("version") != 1:
        raise ValueError("expected a version 1 style file")
    name = raw.get("name")
    if not isinstance(name, str) or not 0 < len(name.strip()) <= 60 or not name.isprintable():
        raise ValueError("invalid style name")
    if "base" in raw:
        base = raw["base"]
        if base not in BUILTINS:
            raise ValueError("unknown base style")
        layout = raw.get("layout")
        if layout is not None and (base != "gpu_dial" or not isinstance(layout, dict)):
            raise ValueError("a custom layout requires the GPU dial")
        color = raw.get("ring_color")
        if color is not None:
            if base not in ("liquid_ring", "triple"):
                raise ValueError("a custom ring colour requires a liquid ring")
            _color(color)
        return name, base, {"layout": layout, "ring_color": color}
    elements = raw.get("elements")
    if not isinstance(elements, list) or len(elements) > 64:
        raise ValueError("expected a list of style elements")
    background = _color(raw.get("background", "#0d0e12"))
    return name, background, tuple(_element(item) for item in elements)


@lru_cache(maxsize=64)
def _read_style(path, stamp, size):
    try:
        if size > _FILE_SIZE_LIMIT:
            raise ValueError("style file too large")
        return compile_style(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError) as exc:
        _LOGGER.warning("Invalid LCD style %s: %s", path, exc)
        return None


def read_style(path: Path):
    try:
        metadata = path.stat()
        if path.is_file():
            return _read_style(path, metadata.st_mtime_ns, metadata.st_size)
    except OSError:
        pass
    return None


def get_style(key: str):
    if not key.startswith(CUSTOM_PREFIX):
        return None
    filename = key.removeprefix(CUSTOM_PREFIX)
    if not filename or Path(filename).name != filename or filename in (".", ".."):
        return None
    return read_style(STYLES_DIR / f"{filename}.json")


def style_choices():
    return {
        f"{CUSTOM_PREFIX}{path.stem}": style[0]
        for path in sorted(STYLES_DIR.glob("*.json"))
        if (style := read_style(path)) is not None
    }


def trace_requirements(preset) -> tuple[tuple[str, ...], int]:
    if not preset or not preset[1].startswith("#"):
        return (), 0
    traces = [payload for kind, payload in preset[2] if kind == "trace"]
    return tuple(dict.fromkeys(payload[4] for payload in traces)), max(
        (payload[5] for payload in traces), default=0
    )
