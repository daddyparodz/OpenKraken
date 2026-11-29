import math
from dataclasses import replace

import pytest

from openkraken.backend import lcd_render


@pytest.mark.parametrize(("temperature", "marker_angle"), [(20, 144), (60, 270), (100, 396)])
def test_gpu_dial_marker_tracks_temperature(temperature, marker_angle):
    data = lcd_render.LcdData(29, 54, None, None, None, None, None)
    radius = lcd_render.SAFE_RADIUS - 17
    angle = math.radians(marker_angle)
    x = round(lcd_render.CENTER[0] + radius * math.cos(angle))
    y = round(lcd_render.CENTER[1] + radius * math.sin(angle))

    frame = lcd_render.render("gpu_dial", replace(data, gpu_temp=temperature))
    missing = lcd_render.render("gpu_dial", data)

    assert frame.getpixel((x, y)) == lcd_render._TEXT
    assert missing.getpixel((x, y)) != lcd_render._TEXT


def test_gpu_dial_layout_is_reread_while_rendering(tmp_path, monkeypatch):
    path = tmp_path / "gpu-dial-layout.json"
    monkeypatch.setattr(lcd_render, "GPU_DIAL_LAYOUT_PATH", path)
    data = lcd_render.LcdData(29, 54, 16, 51, 42, 2214, None)
    original = lcd_render.render("gpu_dial", data)
    without_details = replace(data, cpu_load=None, gpu_load=None, pump_rpm=None)
    assert original.tobytes() == lcd_render.render("gpu_dial", without_details).tobytes()
    path.write_text('{"pump": [320, 552, 30]}')

    changed = lcd_render.render("gpu_dial", data)

    assert original.crop((200, 510, 440, 575)).tobytes() != changed.crop((200, 510, 440, 575)).tobytes()
    assert original.crop((0, 0, 640, 445)).tobytes() == changed.crop((0, 0, 640, 445)).tobytes()


@pytest.mark.parametrize(("key", "temperature", "size"), [
    ("gpu_temp", "47°", 144),
    ("cpu_temp", "100°", 69),
    ("liquid_temp", "9°", 69),
])
def test_gpu_dial_centres_digits_under_the_label(key, temperature, size):
    (digits, dx, _, digit_size), (degree, suffix_dx, suffix_dy, suffix_size) = (
        lcd_render._gpu_dial_text_runs(key, temperature, size)
    )
    left, top, right, _ = lcd_render._gpu_dial_glyph_bounds(digits, digit_size)
    suffix_left, suffix_top, _, _ = lcd_render._gpu_dial_glyph_bounds(degree, suffix_size)
    assert left + dx == -(right + dx)
    assert 0 < suffix_left + suffix_dx - (right + dx) <= 4
    assert suffix_top + suffix_dy == top
    assert suffix_size < digit_size


def test_shared_lcd_style_renders_after_copy_and_live_edit(tmp_path, monkeypatch):
    import json
    from openkraken.backend import lcd_styles

    monkeypatch.setattr(lcd_styles, "STYLES_DIR", tmp_path)
    path = tmp_path / "test.json"
    preset = {
        "version": 1,
        "name": "Bench temperatures",
        "background": "#010203",
        "elements": [
            {"kind": "metric", "source": "gpu_temp", "x": 200, "y": 230, "size": 45},
            {
                "kind": "bar", "source": "gpu_temp", "x": 180, "y": 300,
                "width": 280, "height": 15, "segments": 20, "min": 20, "max": 100,
                "color": "#336677", "track": "#090807",
            },
        ],
    }
    path.write_text(json.dumps(preset))
    data = lcd_render.LcdData(29, 54, 16, 60, 42, 2214, None)
    assert lcd_render.style_choices()["file:test"] == "Bench temperatures"
    assert lcd_styles.get_style("file:../test") is None
    first = lcd_render.render("file:test", data)
    assert first.getpixel((180, 300)) == (51, 102, 119)
    assert first.getpixel((446, 300)) == (9, 8, 7)

    preset["background"] = "#223344"
    path.write_text(json.dumps(preset))
    assert lcd_render.render("file:test", data).getpixel((0, 0)) == (34, 51, 68)


@pytest.mark.parametrize("load", [0, 1, 37, 100])
def test_shared_lcd_continuous_bar_fills_proportionally(load):
    data = lcd_render.LcdData(29, 54, load, 60, 42, None, None)
    elements = [("bar", (100, 100, 100, 12, 1, "cpu_load", 0, 100, "#ffffff", "#223344"))]

    frame = lcd_render._render_shared_style("#010203", elements, data)

    fill = [x for x in range(100, 200) if frame.getpixel((x, 105)) == (255, 255, 255)]
    assert fill == list(range(100, 100 + load))
