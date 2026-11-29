from unittest.mock import Mock

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from openkraken.backend.device import KrakenDevice
from openkraken.backend.engine import ControlEngine
from openkraken.config import AppConfig
from openkraken.gui.main_window import MainWindow, _NAV_ITEMS


@pytest.fixture
def window(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    config = AppConfig(check_updates_on_start=False, apply_on_start=False)
    engine = ControlEngine(KrakenDevice(), Mock(), config)
    window = MainWindow(engine, config)
    window.show()
    app.processEvents()
    yield window
    window.hide()


@pytest.mark.parametrize("page_name, control", [
    ("_lcd", lambda page: page._bright_spin),
    ("_cooling", lambda page: page._pump_panel.profile_combo),
    ("_lighting", lambda page: page._enable_check),
    ("_settings", lambda page: page._apply_start),
])
def test_undo_and_redo_keyboard_shortcuts(window, page_name, control):
    index = next(i for i, (_, attr) in enumerate(_NAV_ITEMS) if attr == page_name)
    window._nav_buttons[index].click()
    page = getattr(window, page_name)
    widget = control(page)
    if hasattr(widget, "value"):
        read, write = widget.value, widget.setValue
    elif hasattr(widget, "currentIndex"):
        read, write = widget.currentIndex, widget.setCurrentIndex
    else:
        read, write = widget.isChecked, widget.setChecked
    before = read()
    after = not before if isinstance(before, bool) else before + 1
    write(after)
    widget.setFocus()
    QApplication.processEvents()

    QTest.keyClick(widget, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert read() == before

    QTest.keyClick(
        widget, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier
    )
    assert read() == after


def test_new_edit_discards_redo(window):
    page = window._lcd
    spin = page._bright_spin
    initial = spin.value()
    spin.setValue(initial + 1)
    page.edit_history.undo()
    spin.setValue(initial + 2)

    page.edit_history.redo()

    assert spin.value() == initial + 2
    assert window._config.lcd.brightness == initial


def test_lcd_styles_apply_live_without_applying_pending_controls(window, monkeypatch):
    page = window._lcd
    cfg = window._config
    cfg.lcd.mode = "sensors"
    page._engine._lcd_cfg = cfg.lcd
    page._load_config(cfg.lcd)
    page.edit_history.reset()
    monkeypatch.setattr(cfg, "save", Mock())

    original = cfg.lcd.sensor_style
    page._bright_spin.setValue(cfg.lcd.brightness + 1)
    page._style_combo.setCurrentIndex(page._style_keys.index("gpu_dial"))
    page._engine._drain_requests()
    assert page._engine._lcd_cfg.sensor_style == "gpu_dial"
    assert cfg.lcd.brightness + 1 == page._bright_spin.value()

    page.edit_history.undo()
    page._engine._drain_requests()
    assert page._engine._lcd_cfg.sensor_style == original
    assert cfg.lcd.sensor_style == original
    cfg.save.assert_called()


def test_gpu_dial_editor_drags_saves_and_cancels(window, tmp_path, monkeypatch):
    from PyQt6.QtCore import QPoint
    from openkraken.backend import lcd_render
    from openkraken.gui.gpu_dial_editor import GpuDialEditor

    path = tmp_path / "gpu-dial-layout.json"
    monkeypatch.setattr(lcd_render, "GPU_DIAL_LAYOUT_PATH", path)
    page = window._lcd
    original = lcd_render.load_gpu_dial_layout()
    x, y, size = original.positions["gpu_temp"]
    editor = GpuDialEditor(page._build_lcd_data, window)
    editor.show()
    QApplication.processEvents()

    point = editor.preview._bounds("gpu", "temp").center().toPoint()
    delta = QPoint(24, 16)
    QTest.mousePress(editor.preview, Qt.MouseButton.LeftButton, pos=point)
    QTest.mouseMove(editor.preview, point + delta)
    QTest.mouseRelease(editor.preview, Qt.MouseButton.LeftButton, pos=point + delta)
    assert editor._layout.positions["gpu_temp"] == (x + 48, y + 32, size)
    editor._history.undo()
    assert editor._layout == original
    editor._history.redo()

    editor._pick_sensor("cpu")
    editor.visible.setChecked(False)
    assert not path.exists()
    editor.accept()

    saved = lcd_render.load_gpu_dial_layout()
    assert saved.positions["gpu_temp"] == (x + 48, y + 32, size)
    assert saved.hidden_sensors == {"cpu"}
    assert lcd_render._gpu_dial_preview is None

    editor = GpuDialEditor(page._build_lcd_data, window)
    editor.detail.setChecked(True)
    assert lcd_render._gpu_dial_preview != saved
    editor.reject()
    assert lcd_render._gpu_dial_preview is None
    assert lcd_render.load_gpu_dial_layout() == saved


def test_gpu_dial_editor_snaps_to_dial_and_other_sensors(window, tmp_path, monkeypatch):
    from PyQt6.QtCore import QPoint
    from openkraken.backend import lcd_render
    from openkraken.gui.gpu_dial_editor import GpuDialEditor

    monkeypatch.setattr(lcd_render, "GPU_DIAL_LAYOUT_PATH", tmp_path / "layout.json")
    editor = GpuDialEditor(window._lcd._build_lcd_data, window)
    editor.show()
    QApplication.processEvents()

    start = editor.preview._bounds("cpu", "temp").center().toPoint()
    QTest.mousePress(editor.preview, Qt.MouseButton.LeftButton, pos=start)
    centre = start + QPoint(49, -57)
    QTest.mouseMove(editor.preview, centre)
    assert editor._layout.positions["cpu_temp"][:2] == (320, 320)
    assert editor.preview._guides == (160, 160)

    near_liquid_row = start + QPoint(20, 5)
    QTest.mouseMove(editor.preview, near_liquid_row)
    assert editor._layout.positions["cpu_temp"][:2] == (259, 437)
    assert editor.preview._guides[1] == 218.5
    QTest.mouseRelease(editor.preview, Qt.MouseButton.LeftButton, pos=near_liquid_row)
    assert editor.preview._guides == (None, None)
    editor._history.undo()
    assert editor._layout.positions["cpu_temp"][:2] == (219, 437)
    editor.reject()


def test_gpu_dial_editor_renames_moves_and_resizes_only_the_name(window, tmp_path, monkeypatch):
    from PyQt6.QtCore import QPoint
    from openkraken.backend import lcd_render
    from openkraken.gui.gpu_dial_editor import GpuDialEditor

    monkeypatch.setattr(lcd_render, "GPU_DIAL_LAYOUT_PATH", tmp_path / "layout.json")
    data = lcd_render.LcdData(29, 54, 16, 51, 42, 2214, None)
    editor = GpuDialEditor(lambda: data, window)
    editor.show()
    QApplication.processEvents()
    original = editor._layout

    editor._name_edit.setFocus()
    QTest.keyClicks(editor._name_edit, "Custom GPU")
    assert lcd_render.gpu_dial_text(data, editor._layout)["gpu_label"] == "Custom GPU"
    original_label = editor._layout.positions["gpu_label"]
    point = editor.preview._bounds("gpu", "label").center().toPoint()
    QTest.mousePress(editor.preview, Qt.MouseButton.LeftButton, pos=point)
    QTest.mouseMove(editor.preview, point + QPoint(35, -15))
    QTest.mouseRelease(editor.preview, Qt.MouseButton.LeftButton, pos=point + QPoint(35, -15))

    assert editor._part == "label"
    assert editor._layout.positions["gpu_label"][:2] != original_label[:2]
    assert editor._layout.positions["gpu_temp"] == original.positions["gpu_temp"]

    right_handle = editor.preview._handles()[1][0].toPoint()
    QTest.mousePress(editor.preview, Qt.MouseButton.LeftButton, pos=right_handle)
    QTest.mouseMove(editor.preview, right_handle + QPoint(15, 0))
    QTest.mouseRelease(editor.preview, Qt.MouseButton.LeftButton, pos=right_handle + QPoint(15, 0))
    assert editor._layout.positions["gpu_label"][2] > original_label[2]
    assert editor._layout.positions["gpu_temp"] == original.positions["gpu_temp"]

    editor._size_spin.setValue(37)
    editor.accept()

    saved = lcd_render.load_gpu_dial_layout()
    assert saved.name("gpu") == "Custom GPU"
    assert saved.positions["gpu_label"][2] == 37
    assert saved.positions["gpu_temp"] == original.positions["gpu_temp"]
    assert lcd_render._gpu_dial_preview is None


def test_gpu_dial_editor_keeps_extra_reading_geometry_when_hidden(window, tmp_path, monkeypatch):
    from openkraken.backend import lcd_render
    from openkraken.gui.gpu_dial_editor import GpuDialEditor

    monkeypatch.setattr(lcd_render, "GPU_DIAL_LAYOUT_PATH", tmp_path / "layout.json")
    data = lcd_render.LcdData(28, 46, 17, 61, 42, 2214, None)
    editor = GpuDialEditor(lambda: data, window)
    editor._pick_sensor("liquid")
    editor.detail.setChecked(True)
    editor._pick_element("liquid", "detail")
    editor._size_spin.setValue(36)
    editor._x_spin.setValue(400)
    position = editor._layout.positions["pump"]
    assert lcd_render.gpu_dial_text(data, editor._layout)["pump"] == "2214"

    editor.detail.setChecked(False)
    assert "pump" not in lcd_render.gpu_dial_text(data, editor._layout)
    editor.accept()

    editor = GpuDialEditor(lambda: data, window)
    editor._pick_sensor("liquid")
    assert not editor.detail.isChecked()
    editor.detail.setChecked(True)
    assert editor._layout.positions["pump"] == position
    editor.reject()


def test_lcd_folder_discovers_shared_styles_and_exports_builtin(window, tmp_path, monkeypatch):
    from PyQt6.QtGui import QDesktopServices
    from PyQt6.QtWidgets import QFileDialog
    from openkraken.backend import lcd_styles

    monkeypatch.setattr(lcd_styles, "STYLES_DIR", tmp_path / "styles")
    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toLocalFile()) or True)
    page = window._lcd
    page._styles_folder_button.click()
    assert opened == [str(lcd_styles.STYLES_DIR)]
    assert "file:thermal-bars" in page._style_keys
    assert not page._styles_folder_button.icon().isNull()

    target = lcd_styles.STYLES_DIR / "shared.json"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: (str(target), ""))
    page._populate_style_choices("gpu_dial")
    page._export_style()
    assert target.is_file()
    assert "file:shared" in page._style_keys
    assert lcd_styles.get_style("file:shared")[1] == "gpu_dial"


def test_custom_lcd_theme_editor_saves_elements_without_selecting_them(window, tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QFileDialog
    from openkraken.backend import lcd_render, lcd_styles
    from openkraken.gui.lcd_theme_editor import LcdThemeEditor

    monkeypatch.setattr(lcd_styles, "STYLES_DIR", tmp_path)
    path = tmp_path / "made-in-editor.json"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: (str(path), ""))
    page = window._lcd
    selected = page._current_style()
    dialog = LcdThemeEditor(page._build_lcd_data, page._engine.history.metrics_snapshot)
    for kind in ("text", "metric", "arc", "ellipse", "rect", "bar", "trace"):
        dialog._add(kind)
    dialog._fields["source"].setCurrentIndex(dialog._fields["source"].findData("gpu_power_w"))
    dialog._fields["seconds"].setValue(30)
    dialog._drag(190, 220)
    dialog.accept()

    assert path.is_file()
    assert page._current_style() == selected
    preset = lcd_styles.read_style(path)
    assert lcd_styles.trace_requirements(preset) == (("gpu_power_w",), 30)
    frame = lcd_render.render("file:made-in-editor", page._build_lcd_data())
    assert frame.size == (640, 640)



def test_lcd_theme_actions_are_direct_buttons(window, monkeypatch):
    page = window._lcd
    actions = []
    monkeypatch.setattr(page, "_open_theme_editor", lambda *_: actions.append("edit"))
    monkeypatch.setattr(page, "_edit_sensor_layout", lambda: actions.append("gpu"))
    window._stack.setCurrentWidget(page)
    page._mode_buttons["sensors"].setChecked(True)
    page._populate_style_choices("liquid_ring")
    page._update_theme_actions()
    QApplication.processEvents()

    assert not page._edit_theme_button.isEnabled()
    assert page._styles_folder_button.menu() is None
    assert all(button.menu() is None for button in (
        page._new_theme_button, page._edit_theme_button, page._export_theme_button,
    ))
    QTest.mouseClick(page._new_theme_button, Qt.MouseButton.LeftButton)
    page._style_combo.setCurrentIndex(page._style_keys.index("gpu_dial"))
    assert page._edit_theme_button.isEnabled()
    QTest.mouseClick(page._edit_theme_button, Qt.MouseButton.LeftButton)

    assert actions == ["edit", "gpu"]
