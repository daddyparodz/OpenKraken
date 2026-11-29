"""LCD page: configure the round 640x640 display.

Left column selects the LCD mode (Liquid temp / Sensor screen / Static image /
Animated GIF / Screen off) with per-mode sub-options. The right column shows a
round, circularly-clipped preview. For sensor mode the preview renders
:func:`openkraken.backend.lcd_render.render` with the latest sample data via a 2 s
:class:`~PyQt6.QtCore.QTimer` (only while the page is visible). For static/GIF the
chosen file's first frame is shown circularly cropped; liquid/off get a drawn
placeholder.

*Apply* builds a :class:`~openkraken.config.LcdConfig`, calls ``engine.apply_lcd``
and persists via ``config.save()``.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from pathlib import Path
from shutil import copyfile
from typing import TYPE_CHECKING

from PyQt6.QtCore import QSignalBlocker, Qt, QTimer, QUrl
from PyQt6.QtGui import QColor, QDesktopServices, QIcon, QPixmap
from PyQt6.QtWidgets import (
    QBoxLayout,
    QButtonGroup,
    QColorDialog,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QStyle,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from openkraken.backend import lcd_render, lcd_styles
from openkraken.config import LcdConfig
from openkraken.gui.edit_history import EditHistory
from openkraken.gui.gpu_dial_editor import GpuDialEditor
from openkraken.gui.lcd_theme_editor import LcdThemeEditor
from openkraken.gui.widgets.lcd_preview import RoundPreview, pil_to_qpixmap

if TYPE_CHECKING:  # pragma: no cover - typing only
    from openkraken.backend.device import DeviceStatus
    from openkraken.backend.engine import ControlEngine
    from openkraken.backend.sensors import SystemSnapshot
    from openkraken.config import AppConfig

_LOGGER = logging.getLogger(__name__)

# Mode radio entries: stored value -> human label.
_MODES: list[tuple[str, str]] = [
    ("liquid", "Liquid temp (firmware)"),
    ("sensors", "Sensor screen (rendered)"),
    ("static", "Static image"),
    ("gif", "Animated GIF"),
    ("off", "Screen off"),
]

_IMAGE_FILTER = "Images (*.png *.jpg *.jpeg *.bmp *.webp)"
_GIF_FILTER = "Animated GIF (*.gif)"

_PREVIEW_PX = 320
_PREVIEW_REFRESH_MS = 2000

# Orientation combo entries: degrees.
_ORIENTATIONS = [0, 90, 180, 270]

#: Default liquid-ring colour (NZXT purple #7c3aed) used by the Reset button.
_DEFAULT_RING_COLOR: tuple[int, int, int] = (124, 58, 237)

#: LCD "Streaming" choices: (LcdConfig.sensor_stream value, label).
_STREAM_MODES = (
    ("auto", "Auto (recommended)"),
    ("ring", "Bucket ring (2024 Elite)"),
    ("static", "Full upload per frame"),
)


class LcdPage(QWidget):
    """Page for configuring the round LCD."""

    def __init__(
        self,
        engine: "ControlEngine",
        config: "AppConfig",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._engine = engine
        self._config = config
        # Work on a private copy, not the shared config.lcd the engine reads on its
        # own thread: _pick_file mutates image_path/gif_path before Apply, and the
        # engine snapshots through apply_lcd, so the only field changes that cross
        # the thread boundary go via that snapshot rather than a live shared object.
        self._lcd_cfg = dataclasses.replace(config.lcd)

        # Latest sample data, kept for the sensor-preview render.
        self._last_status: "DeviceStatus | None" = None
        self._last_snap: "SystemSnapshot | None" = None

        # Static hardware-vendor tags for the preview badges (from the engine's
        # sensors), read defensively so the page never hard-depends on them.
        _sensors = getattr(engine, "_sensors", None)
        self._cpu_vendor: str | None = getattr(_sensors, "cpu_vendor", None)
        self._gpu_vendor: str | None = getattr(_sensors, "gpu_vendor", None)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        self._panels = QBoxLayout(QBoxLayout.Direction.LeftToRight, content)
        self._panels.setContentsMargins(16, 16, 16, 16)
        self._panels.setSpacing(18)
        self._controls = self._build_left()
        self._preview_panel = self._build_right()
        self._panels.addWidget(self._controls, stretch=1)
        self._panels.addWidget(self._preview_panel)
        scroll.setWidget(content)
        root.addWidget(scroll)

        # Preview refresh timer: only renders sensor mode while the page shows.
        self._timer = QTimer(self)
        self._timer.setInterval(_PREVIEW_REFRESH_MS)
        self._timer.timeout.connect(self._refresh_preview)

        try:
            self._engine.sample_ready.connect(self._on_sample)
        except Exception:  # pragma: no cover - defensive against stub engines
            _LOGGER.exception("could not connect sample_ready signal")

        self._load_config(self._lcd_cfg)
        self.edit_history = EditHistory(self._build_config, self._restore_edits)
        self._mode_group.buttonToggled.connect(self._record_mode_edit)
        self._style_combo.currentIndexChanged.connect(self._apply_live_style)
        for combo in (self._style_combo, self._stream_combo, self._orient_combo):
            combo.currentIndexChanged.connect(self.edit_history.record)
        self._interval_spin.valueChanged.connect(self.edit_history.record)
        self.edit_history.watch_slider(self._bright_slider)
        self.edit_history.watch_spin_shortcuts(self._bright_spin)
        self.edit_history.watch_spin_shortcuts(self._interval_spin)

    # ------------------------------------------------------------------ build
    def _build_left(self) -> QWidget:
        box = QGroupBox("Display mode")
        layout = QVBoxLayout(box)
        layout.setContentsMargins(12, 14, 12, 12)
        layout.setSpacing(8)

        self._mode_group = QButtonGroup(self)
        self._mode_buttons: dict[str, QRadioButton] = {}
        for value, label in _MODES:
            rb = QRadioButton(label)
            self._mode_group.addButton(rb)
            self._mode_buttons[value] = rb
            layout.addWidget(rb)
        self._mode_group.buttonToggled.connect(self._on_mode_toggled)

        # --- sensor sub-options ----------------------------------------------
        self._sensor_box = QGroupBox("Sensor screen")
        sform = QFormLayout(self._sensor_box)
        self._style_combo = QComboBox()
        self._style_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._style_combo.setMinimumContentsLength(14)
        self._style_combo.setToolTip("Switches live when a sensor screen is already active.")
        self._style_keys: list[str] = []
        self._populate_style_choices()
        self._style_combo.currentIndexChanged.connect(self._refresh_preview)
        self._style_combo.currentIndexChanged.connect(self._sync_ring_color_visibility)

        self._styles_folder_button = QToolButton()
        folder_icon = self.style().standardIcon(QStyle.StandardPixmap.SP_DirOpenIcon)
        self._styles_folder_button.setIcon(QIcon.fromTheme("folder-open", folder_icon))
        self._styles_folder_button.setMinimumSize(36, 34)
        self._styles_folder_button.setAccessibleName("Open styles folder")
        self._styles_folder_button.setToolTip("Open styles folder")
        self._styles_folder_button.clicked.connect(self._open_styles_folder)
        style_row = QHBoxLayout()
        style_row.addWidget(self._style_combo, 1)
        style_row.addWidget(self._styles_folder_button)
        sform.addRow("Style", style_row)

        theme_actions = QHBoxLayout()
        self._new_theme_button = QPushButton("New theme…")
        self._new_theme_button.clicked.connect(self._new_theme)
        self._edit_theme_button = QPushButton("Edit…")
        self._edit_theme_button.setToolTip("Edit the selected theme or sensor layout")
        self._edit_theme_button.clicked.connect(self._edit_style)
        self._export_theme_button = QPushButton("Export…")
        self._export_theme_button.setToolTip("Export the selected theme as a JSON file")
        self._export_theme_button.clicked.connect(self._export_style)
        for button in (self._new_theme_button, self._edit_theme_button, self._export_theme_button):
            theme_actions.addWidget(button, 1)
        sform.addRow("", theme_actions)
        self._sensor_form = sform

        self._interval_spin = QDoubleSpinBox()
        self._interval_spin.setRange(0.5, 10.0)
        self._interval_spin.setSingleStep(0.5)
        self._interval_spin.setDecimals(1)
        self._interval_spin.setKeyboardTracking(False)
        self._interval_spin.setSuffix(" s")
        sform.addRow("Refresh", self._interval_spin)

        # Upload path for streamed frames (issues #8/#9: the bucket ring that
        # is flicker-free on the 2024 Elite wedges the Z53/Z63/Z73).
        self._stream_combo = QComboBox()
        self._stream_keys: list[str] = []
        for key, label in _STREAM_MODES:
            self._stream_keys.append(key)
            self._stream_combo.addItem(label)
        self._stream_combo.setToolTip(
            "How each sensor frame is sent to the panel.\n"
            "Auto: bucket ring on the Kraken 2024 Elite, full upload on other "
            "models, and full upload if the ring misbehaves.\n"
            "Bucket ring: flicker-free double-buffering (2024 Elite).\n"
            "Full upload: the driver's complete per-frame upload; slower but "
            "the stable choice on the Z53/Z63/Z73 and 2023 models."
        )
        sform.addRow("Streaming", self._stream_combo)

        # Liquid-ring colour (tints the rim arc on the ring/all-sensors styles).
        self._ring_color: tuple[int, int, int] = _DEFAULT_RING_COLOR
        self._ring_color_btn = QPushButton()
        self._ring_color_btn.setFixedSize(48, 24)
        self._ring_color_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ring_color_btn.setToolTip("Liquid-ring colour (warn/crit still show amber/red)")
        self._ring_color_btn.clicked.connect(self._pick_ring_color)
        self._ring_reset_btn = QPushButton("Reset")
        self._ring_reset_btn.setToolTip("Reset the ring colour to the default purple")
        self._ring_reset_btn.clicked.connect(self._reset_ring_color)
        self._ring_color_row = QWidget()
        self._ring_color_row.setObjectName("ringColorRow")
        # Transparent so the wrapper doesn't paint a panel-coloured box behind
        # the swatch/Reset (scoped by id so the child buttons keep their style).
        self._ring_color_row.setStyleSheet("QWidget#ringColorRow { background: transparent; }")
        ring_row = QHBoxLayout(self._ring_color_row)
        ring_row.setContentsMargins(0, 0, 0, 0)
        ring_row.setSpacing(8)
        ring_row.addWidget(self._ring_color_btn)
        ring_row.addWidget(self._ring_reset_btn)
        ring_row.addStretch(1)
        sform.addRow("Ring color", self._ring_color_row)
        layout.addWidget(self._sensor_box)

        # --- static / gif sub-options ----------------------------------------
        self._file_box = QGroupBox("Media file")
        fbox = QVBoxLayout(self._file_box)
        pick_row = QHBoxLayout()
        self._pick_button = QPushButton("Choose file…")
        self._pick_button.clicked.connect(self._pick_file)
        pick_row.addWidget(self._pick_button)
        pick_row.addStretch(1)
        fbox.addLayout(pick_row)
        self._path_label = QLabel("(none)")
        self._path_label.setWordWrap(True)
        self._path_label.setProperty("hint", True)
        fbox.addWidget(self._path_label)
        layout.addWidget(self._file_box)

        layout.addStretch(1)

        # --- brightness + orientation ----------------------------------------
        common = QFormLayout()
        bright_row = QHBoxLayout()
        self._bright_slider = QSlider(Qt.Orientation.Horizontal)
        self._bright_slider.setRange(0, 100)
        self._bright_spin = QSpinBox()
        self._bright_spin.setRange(0, 100)
        self._bright_spin.setSuffix(" %")
        self._bright_spin.setKeyboardTracking(False)
        self._bright_slider.valueChanged.connect(self._bright_spin.setValue)
        self._bright_spin.valueChanged.connect(self._bright_slider.setValue)
        bright_row.addWidget(self._bright_slider, stretch=1)
        bright_row.addWidget(self._bright_spin)
        common.addRow("Brightness", bright_row)

        self._orient_combo = QComboBox()
        for deg in _ORIENTATIONS:
            self._orient_combo.addItem(f"{deg}°")
        common.addRow("Orientation", self._orient_combo)
        layout.addLayout(common)

        # --- apply + spec caption --------------------------------------------
        apply_row = QHBoxLayout()
        self._clear_media_button = QPushButton("Clear stored media")
        self._clear_media_button.setToolTip(
            "Erase images/GIFs stored in the cooler's onboard memory.\n"
            "The cooler replays the last uploaded media on its own during\n"
            "boot (before OpenKraken starts); clearing restores the firmware\n"
            "default boot screen. Your configured mode is re-applied after."
        )
        self._clear_media_button.clicked.connect(self._clear_stored_media)
        apply_row.addWidget(self._clear_media_button)
        apply_row.addStretch(1)
        self._apply_button = QPushButton("Apply")
        self._apply_button.clicked.connect(self._apply)
        apply_row.addWidget(self._apply_button)
        layout.addLayout(apply_row)

        caption = QLabel("640×640 · GIF ≤ 24 MB")
        caption.setProperty("hint", True)
        caption.setAlignment(Qt.AlignmentFlag.AlignRight)
        layout.addWidget(caption)

        return box

    def _build_right(self) -> QWidget:
        wrap = QWidget()
        layout = QVBoxLayout(wrap)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title = QLabel("Preview")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title.setProperty("hint", True)
        layout.addWidget(title)
        self._preview = RoundPreview(_PREVIEW_PX)
        layout.addWidget(self._preview, alignment=Qt.AlignmentFlag.AlignCenter)
        layout.addStretch(1)
        return wrap

    # ------------------------------------------------------------------ config
    def _load_config(self, cfg: LcdConfig) -> None:
        self._lcd_cfg = dataclasses.replace(cfg)
        rb = self._mode_buttons.get(cfg.mode) or self._mode_buttons["liquid"]
        rb.blockSignals(True)
        rb.setChecked(True)
        rb.blockSignals(False)

        self._populate_style_choices(cfg.sensor_style)

        self._interval_spin.setValue(
            min(10.0, max(0.5, float(cfg.sensor_interval)))
        )
        if cfg.sensor_stream in self._stream_keys:
            self._stream_combo.setCurrentIndex(self._stream_keys.index(cfg.sensor_stream))
        self._ring_color = tuple(int(c) for c in cfg.ring_color)
        self._update_ring_color_swatch()
        self._sync_ring_color_visibility()

        self._bright_slider.setValue(int(cfg.brightness))
        self._bright_spin.setValue(int(cfg.brightness))

        if cfg.orientation in _ORIENTATIONS:
            self._orient_combo.setCurrentIndex(_ORIENTATIONS.index(cfg.orientation))

        # File path label reflects whichever path matches the current mode.
        self._update_path_label()
        self._sync_mode_widgets()

    def _restore_edits(self, cfg: LcdConfig) -> None:
        self._load_config(cfg)
        self._apply_live_style()

    def _current_mode(self) -> str:
        for value, button in self._mode_buttons.items():
            if button.isChecked():
                return value
        return "liquid"

    def _current_style(self) -> str:
        idx = self._style_combo.currentIndex()
        if 0 <= idx < len(self._style_keys):
            return self._style_keys[idx]
        return next(iter(lcd_render.STYLES), "liquid_ring")

    def _populate_style_choices(self, selected: str | None = None) -> None:
        if selected is None:
            selected = self._current_style()
        choices = lcd_render.style_choices()
        if selected not in choices:
            if selected.startswith(lcd_styles.CUSTOM_PREFIX):
                choices[selected] = f"Unavailable: {selected.removeprefix(lcd_styles.CUSTOM_PREFIX)}"
            else:
                selected = "liquid_ring"
        current = [(key, self._style_combo.itemText(i)) for i, key in enumerate(self._style_keys)]
        with QSignalBlocker(self._style_combo):
            if list(choices.items()) != current:
                self._style_combo.clear()
                self._style_keys = list(choices)
                self._style_combo.addItems(list(choices.values()))
            self._style_combo.setCurrentIndex(self._style_keys.index(selected))

    def _open_styles_folder(self) -> None:
        try:
            lcd_styles.STYLES_DIR.mkdir(parents=True, exist_ok=True)
            template = Path(__file__).resolve().parents[2] / "resources" / "thermal-bars.json"
            example = lcd_styles.STYLES_DIR / template.name
            if not any(lcd_styles.STYLES_DIR.iterdir()) and template.is_file():
                copyfile(template, example)
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(lcd_styles.STYLES_DIR))):
                raise OSError("Could not open the file manager.")
        except OSError as exc:
            QMessageBox.warning(self, "Styles folder", str(exc))
        self._populate_style_choices()

    def _update_theme_actions(self) -> None:
        selected = self._current_style()
        style = lcd_styles.get_style(selected)
        self._edit_theme_button.setEnabled(
            selected == "gpu_dial" or (style is not None and style[1].startswith("#"))
        )
        self._export_theme_button.setEnabled(selected in lcd_render.STYLES or style is not None)

    def _edit_style(self) -> None:
        if self._current_style() == "gpu_dial":
            self._edit_sensor_layout()
        else:
            self._edit_custom_theme()

    def _new_theme(self) -> None:
        self._open_theme_editor()

    def _edit_custom_theme(self) -> None:
        style = self._current_style()
        try:
            document = lcd_render.style_export(style)
            if "elements" not in document:
                return
            filename = style.removeprefix(lcd_styles.CUSTOM_PREFIX) + ".json"
            self._open_theme_editor(document, lcd_styles.STYLES_DIR / filename)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Edit theme", str(exc))

    def _open_theme_editor(self, document=None, path=None) -> None:
        editor = LcdThemeEditor(
            self._build_lcd_data, self._engine.history.metrics_snapshot, document, path, self
        )
        editor.exec()
        editor.deleteLater()
        self._populate_style_choices()
        self._refresh_preview()

    def _export_style(self) -> None:
        style = self._current_style()
        try:
            payload = lcd_render.style_export(style, self._ring_color)
            lcd_styles.STYLES_DIR.mkdir(parents=True, exist_ok=True)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Export style", str(exc))
            return
        filename = style.removeprefix(lcd_styles.CUSTOM_PREFIX).replace("_", "-")
        path, _ = QFileDialog.getSaveFileName(
            self, "Export current style", str(lcd_styles.STYLES_DIR / f"{filename}-copy.json"),
            "OpenKraken style (*.json)",
        )
        if not path:
            return
        destination = Path(path)
        if not destination.suffix:
            destination = destination.with_suffix(".json")
        try:
            destination.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except OSError as exc:
            QMessageBox.warning(self, "Export style", str(exc))
        self._populate_style_choices()

    def _sync_mode_widgets(self) -> None:
        mode = self._current_mode()
        self._sensor_box.setVisible(mode == "sensors")
        self._file_box.setVisible(mode in ("static", "gif"))
        self._update_path_label()
        self._refresh_preview()

    def _update_path_label(self) -> None:
        mode = self._current_mode()
        if mode == "static":
            path = self._lcd_cfg.image_path
        elif mode == "gif":
            path = self._lcd_cfg.gif_path
        else:
            path = ""
        self._path_label.setText(path or "(none)")

    #: Sensor styles that draw the liquid ring (so the ring-colour row applies).
    _RING_STYLES = ("liquid_ring", "triple")

    def _sync_ring_color_visibility(self) -> None:
        """Show the ring-colour row only for styles that draw a ring."""
        visible = self._current_style() in self._RING_STYLES
        self._sensor_form.setRowVisible(self._ring_color_row, visible)
        self._update_theme_actions()

    def _edit_sensor_layout(self) -> None:
        dialog = GpuDialEditor(self._build_lcd_data, self)
        try:
            dialog.exec()
        finally:
            lcd_render.preview_gpu_dial_layout(None)
            dialog.deleteLater()
        self._refresh_preview()

    def _reset_ring_color(self) -> None:
        """Reset the liquid-ring colour to the default purple."""
        self._ring_color = _DEFAULT_RING_COLOR
        self._update_ring_color_swatch()
        self._refresh_preview()
        self.edit_history.record()
        self._apply_live_style()

    def _update_ring_color_swatch(self) -> None:
        r, g, b = self._ring_color
        self._ring_color_btn.setStyleSheet(
            f"background-color: rgb({r},{g},{b}); border: 1px solid #2a2d39; border-radius: 6px;"
        )

    def _pick_ring_color(self) -> None:
        r, g, b = self._ring_color
        chosen = QColorDialog.getColor(QColor(r, g, b), self, "Liquid-ring colour")
        if chosen.isValid():
            self._ring_color = (chosen.red(), chosen.green(), chosen.blue())
            self._update_ring_color_swatch()
            self._refresh_preview()
            self.edit_history.record()
            self._apply_live_style()

    # ------------------------------------------------------------------ slots
    def _on_mode_toggled(self, _button, checked: bool) -> None:
        if checked:
            self._sync_mode_widgets()

    def _record_mode_edit(self, _button, checked: bool) -> None:
        if checked:
            self.edit_history.record()

    def _pick_file(self) -> None:
        mode = self._current_mode()
        if mode == "gif":
            filt = _GIF_FILTER
            start = self._lcd_cfg.gif_path
        else:
            filt = _IMAGE_FILTER
            start = self._lcd_cfg.image_path
        path, _selected = QFileDialog.getOpenFileName(
            self, "Choose media file", start, filt
        )
        if not path:
            return
        if mode == "gif":
            self._lcd_cfg.gif_path = path
        else:
            self._lcd_cfg.image_path = path
        self._update_path_label()
        self._refresh_preview()
        self.edit_history.record()

    def _on_sample(self, status: "DeviceStatus", snap: "SystemSnapshot") -> None:
        self._last_status = status
        self._last_snap = snap
        # Live preview is driven by the timer; no per-sample repaint here.

    # ------------------------------------------------------------------ preview
    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        controls_width = self._controls.minimumSizeHint().width()
        preview_width = self._preview_panel.minimumSizeHint().width()
        required = controls_width + preview_width + 50
        direction = (
            QBoxLayout.Direction.LeftToRight if event.size().width() >= required
            else QBoxLayout.Direction.TopToBottom
        )
        self._panels.setDirection(direction)

    def showEvent(self, event) -> None:  # noqa: D102 - Qt override
        super().showEvent(event)
        self._timer.start()
        self._refresh_preview()

    def hideEvent(self, event) -> None:  # noqa: D102 - Qt override
        super().hideEvent(event)
        self._timer.stop()

    def _refresh_preview(self) -> None:
        if not self.isVisible():
            return
        mode = self._current_mode()
        if mode == "sensors":
            self._populate_style_choices()
            self._update_theme_actions()
            self._render_sensor_preview()
        elif mode == "static":
            self._render_file_preview(self._lcd_cfg.image_path)
        elif mode == "gif":
            self._render_file_preview(self._lcd_cfg.gif_path)
        elif mode == "off":
            self._preview.set_placeholder("Screen off")
        else:  # liquid
            self._render_liquid_placeholder()

    def _render_sensor_preview(self) -> None:
        data = self._build_lcd_data()
        try:
            image = lcd_render.render(self._current_style(), data)
        except Exception:
            _LOGGER.exception("lcd_render.render failed")
            self._preview.set_placeholder("render error")
            return
        pixmap = pil_to_qpixmap(image)
        if pixmap is None:
            self._preview.set_placeholder("render error")
        else:
            self._preview.set_image(pixmap)

    def _render_file_preview(self, path: str) -> None:
        if not path:
            self._preview.set_placeholder("No file selected")
            return
        pixmap = QPixmap(path)
        if pixmap.isNull():
            # Fall back to PIL (handles webp / animated gif first frame).
            try:
                from PIL import Image  # local import; Pillow is a backend dep

                with Image.open(path) as img:
                    img.seek(0)
                    pixmap = pil_to_qpixmap(img) or QPixmap()
            except Exception:
                _LOGGER.debug("file preview load failed for %s", path, exc_info=True)
                pixmap = QPixmap()
        if pixmap.isNull():
            self._preview.set_placeholder("Cannot preview")
        else:
            self._preview.set_image(pixmap)

    def _render_liquid_placeholder(self) -> None:
        liquid = (
            getattr(self._last_status, "liquid_temp", None)
            if self._last_status is not None
            else None
        )
        if liquid is None:
            self._preview.set_placeholder("Liquid temp\n(firmware)")
        else:
            self._preview.set_placeholder(f"{liquid:.0f}°C\nLiquid (firmware)")

    def _build_lcd_data(self) -> "lcd_render.LcdData":
        status = self._last_status
        snap = self._last_snap
        return lcd_render.LcdData(
            liquid_temp=getattr(status, "liquid_temp", None) if status else None,
            cpu_temp=getattr(snap, "cpu_temp", None) if snap else None,
            cpu_load=getattr(snap, "cpu_load", None) if snap else None,
            gpu_temp=getattr(snap, "gpu_temp", None) if snap else None,
            gpu_load=getattr(snap, "gpu_load", None) if snap else None,
            pump_rpm=getattr(status, "pump_rpm", None) if status else None,
            fan_rpm=getattr(status, "fan_rpm", None) if status else None,
            cpu_vendor=self._cpu_vendor,
            gpu_vendor=self._gpu_vendor,
            ring_color=tuple(self._ring_color),
            metric_history=self._engine.history.lcd_snapshot(self._current_style()),
            pump_duty=getattr(status, "pump_duty", None),
            fan_duty=getattr(status, "fan_duty", None),
            cpu_freq_mhz=getattr(snap, "cpu_freq_mhz", None),
            gpu_power_w=getattr(snap, "gpu_power_w", None),
            ram_used_gb=getattr(snap, "ram_used_gb", None),
            ram_total_gb=getattr(snap, "ram_total_gb", None),
            gpu_vram_used_mb=getattr(snap, "gpu_vram_used_mb", None),
            gpu_vram_total_mb=getattr(snap, "gpu_vram_total_mb", None),
        )

    # ------------------------------------------------------------------ apply
    def _build_config(self) -> LcdConfig:
        orient_idx = self._orient_combo.currentIndex()
        orientation = _ORIENTATIONS[orient_idx] if 0 <= orient_idx < len(_ORIENTATIONS) else 0
        return LcdConfig(
            mode=self._current_mode(),
            brightness=int(self._bright_spin.value()),
            orientation=orientation,
            image_path=self._lcd_cfg.image_path,
            gif_path=self._lcd_cfg.gif_path,
            sensor_style=self._current_style(),
            sensor_interval=float(self._interval_spin.value()),
            sensor_stream=self._current_stream(),
            ring_color=tuple(self._ring_color),
        )

    def _current_stream(self) -> str:
        i = self._stream_combo.currentIndex()
        return self._stream_keys[i] if 0 <= i < len(self._stream_keys) else "auto"

    def _apply_live_style(self, *_signal_args) -> None:
        current = self._config.lcd
        if current.mode != "sensors" or self._current_mode() != "sensors":
            return
        style, color = self._current_style(), self._ring_color
        if (current.sensor_style, current.ring_color) == (style, color):
            return
        self._engine.apply_lcd_style(style, color)
        self._config.lcd = dataclasses.replace(current, sensor_style=style, ring_color=color)
        self._config.save()

    def _apply(self) -> None:
        cfg = self._build_config()
        self._lcd_cfg = dataclasses.replace(cfg)
        try:
            self._engine.apply_lcd(cfg)
        except Exception:
            _LOGGER.exception("apply_lcd failed")
            return
        self._config.lcd = cfg
        try:
            self._config.save()
        except Exception:
            _LOGGER.exception("config.save() failed after applying LCD config")

    def _clear_stored_media(self) -> None:
        """Ask the engine to erase the cooler's onboard media buckets."""
        try:
            self._engine.clear_lcd_media()
        except Exception:
            _LOGGER.exception("clear_lcd_media request failed")
