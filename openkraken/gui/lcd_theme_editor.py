"""Layout editor for standalone LCD theme files."""

from copy import deepcopy
import json
from pathlib import Path

from PyQt6.QtCore import QIODevice, QRectF, QSaveFile, QSignalBlocker, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QKeySequence, QPainter, QPen, QShortcut
from PyQt6.QtWidgets import (
    QColorDialog, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
    QHBoxLayout, QLabel, QLineEdit, QListWidget, QMenu, QPushButton, QScrollArea,
    QSpinBox, QToolButton, QVBoxLayout, QWidget,
)

from openkraken.backend import lcd_render, lcd_styles
from openkraken.gui.edit_history import EditHistory
from openkraken.gui.widgets.lcd_preview import RoundPreview, pil_to_qpixmap

_KINDS = {
    "text": "Text", "metric": "Sensor value", "bar": "Progress bar",
    "arc": "Arc", "rect": "Rectangle", "ellipse": "Ellipse", "trace": "History graph",
}
_SOURCES = {
    "cpu_temp": "CPU temperature", "gpu_temp": "GPU temperature", "liquid_temp": "Liquid temperature",
    "cpu_load": "CPU usage", "gpu_load": "GPU usage", "pump_rpm": "Pump RPM", "fan_rpm": "Fan RPM",
    "pump_duty": "Pump duty", "fan_duty": "Fan duty", "cpu_freq_mhz": "CPU frequency (MHz)",
    "gpu_power_w": "GPU power (W)", "ram_used_gb": "RAM used (GiB)", "ram_total_gb": "RAM total (GiB)",
    "gpu_vram_used_mb": "VRAM used (MiB)", "gpu_vram_total_mb": "VRAM total (MiB)",
}
_DEFAULTS = {
    "text": {"text": "Text", "size": 36, "anchor": "mm"},
    "metric": {"source": "cpu_temp", "size": 58, "anchor": "mm", "decimals": 0},
    "bar": {"source": "cpu_load", "width": 200, "height": 12, "min": 0, "max": 100, "segments": 1,
            "track": "#2a2d39"},
    "arc": {"source": "", "radius": 210, "height": 10, "start": 140, "sweep": 260, "min": 0, "max": 100,
            "track": "#2a2d39"},
    "rect": {"width": 160, "height": 70},
    "ellipse": {"width": 100, "height": 100},
    "trace": {"source": "cpu_temp", "width": 260, "height": 140, "min": 20, "max": 100, "seconds": 60, "stroke": 3},
}
_NUMERIC = {
    "x": (0, 639), "y": (0, 639), "width": (1, 640), "height": (1, 640), "radius": (1, 320),
    "size": (8, 240), "min": (-1000, 99999), "max": (-999, 100000), "segments": (1, 40),
    "start": (-360, 360), "sweep": (1, 360), "decimals": (0, 2), "seconds": (5, 600), "stroke": (1, 32),
}
_LABELS = {
    "x": "X", "y": "Y", "size": "Font size", "source": "Sensor", "anchor": "Alignment",
    "start": "Start angle", "sweep": "Sweep angle", "min": "Scale start", "max": "Scale end",
    "seconds": "History (s)", "height": "Height / thickness", "stroke": "Line width",
    "track": "Track colour", "color": "Colour",
}


class _ThemePreview(RoundPreview):
    picked = pyqtSignal(int)
    moved = pyqtSignal(int, int)
    committed = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.items = []
        self.selected = -1
        self._drag_origin = None

    def _bounds(self, row):
        x, y, kind = row["x"], row["y"], row["kind"]
        if kind == "arc":
            radius = row["radius"]
            rect = QRectF(x - radius, y - radius, radius * 2, radius * 2)
        elif kind in ("text", "metric"):
            size = row["size"]
            text = row.get("text", "00°" + row.get("suffix", ""))
            width = lcd_render._font(size).getlength(text)
            offset = {"lm": 0, "mm": width / 2, "rm": width}[row.get("anchor", "mm")]
            rect = QRectF(x - offset, y - size / 2, width, size)
        else:
            rect = QRectF(x, y, row["width"], row["height"])
        scale = self.width() / lcd_render.CANVAS
        return QRectF(rect.x() * scale, rect.y() * scale, rect.width() * scale, rect.height() * scale)

    def paintEvent(self, event):
        super().paintEvent(event)
        if 0 <= self.selected < len(self.items):
            painter = QPainter(self)
            painter.setPen(QPen(QColor("#b7a2ef"), 1, Qt.PenStyle.DashLine))
            bounds = self._bounds(self.items[self.selected]).adjusted(-3, -3, 3, 3)
            painter.drawRect(bounds)
            painter.end()

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return
        for index in reversed(range(len(self.items))):
            if self._bounds(self.items[index]).adjusted(-3, -3, 3, 3).contains(event.position()):
                self.picked.emit(index)
                row = self.items[index]
                self._drag_origin = event.position(), row["x"], row["y"]
                event.accept()
                return

    def mouseMoveEvent(self, event):
        if self._drag_origin is not None:
            origin, x, y = self._drag_origin
            delta = event.position() - origin
            scale = lcd_render.CANVAS / self.width()
            self.moved.emit(x + round(delta.x() * scale), y + round(delta.y() * scale))

    def mouseReleaseEvent(self, event):
        if self._drag_origin is not None and event.button() == Qt.MouseButton.LeftButton:
            self._drag_origin = None
            self.committed.emit()


class LcdThemeEditor(QDialog):
    """Create and modify a portable theme and preview it before saving."""

    def __init__(self, data_source, history_source, document=None, path=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("LCD theme editor")
        self.resize(925, 615)
        self._data_source = data_source
        self._history_source = history_source
        self._path = path
        self._doc = deepcopy(document) if document is not None else {
            "version": 1, "name": "Custom theme", "background": "#0d0e12", "elements": [],
        }

        root = QVBoxLayout(self)
        metadata = QFormLayout()
        self._name = QLineEdit(self._doc["name"])
        self._name.setMaxLength(60)
        self._name.editingFinished.connect(lambda: self._edit_metadata("name", self._name.text()))
        metadata.addRow("Theme name", self._name)
        self._background = QPushButton()
        self._background.clicked.connect(self._choose_background)
        metadata.addRow("Background", self._background)
        root.addLayout(metadata)

        body = QHBoxLayout()
        layers = QVBoxLayout()
        self._items = QListWidget()
        self._items.currentRowChanged.connect(self._select)
        layers.addWidget(self._items)
        tools = QHBoxLayout()
        add = QToolButton()
        add.setText("Add")
        menu = QMenu(add)
        for kind, label in _KINDS.items():
            menu.addAction(label, lambda _checked=False, key=kind: self._add(key))
        add.setMenu(menu)
        add.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        tools.addWidget(add)
        for label, action in (
            ("Copy", self._duplicate), ("↑", lambda: self._reorder(-1)),
            ("↓", lambda: self._reorder(1)), ("Remove", self._remove),
        ):
            button = QPushButton(label)
            button.clicked.connect(action)
            tools.addWidget(button)
        layers.addLayout(tools)
        body.addLayout(layers, 1)

        self.preview = _ThemePreview()
        self.preview.picked.connect(self._items.setCurrentRow)
        self.preview.moved.connect(self._drag)
        body.addWidget(self.preview)

        self._property_panel = QScrollArea()
        self._property_panel.setWidgetResizable(True)
        self._property_panel.setMinimumWidth(240)
        body.addWidget(self._property_panel, 1)
        root.addLayout(body, 1)

        self._status = QLabel()
        self._status.setWordWrap(True)
        root.addWidget(self._status)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        self._history = EditHistory(lambda: deepcopy(self._doc), self._restore)
        self._undo = QShortcut(QKeySequence("Ctrl+Z"), self)
        self._undo.activated.connect(self._history.undo)
        self._redo = QShortcut(QKeySequence("Ctrl+Shift+Z"), self)
        self._redo.activated.connect(self._history.redo)
        self.preview.committed.connect(self._history.record)
        self._timer = QTimer(self, interval=2000)
        self._timer.timeout.connect(self._refresh_preview)
        self._timer.start()
        self._refresh_list(0)

    @property
    def _element(self):
        row = self._items.currentRow()
        return self._doc["elements"][row] if 0 <= row < len(self._doc["elements"]) else None

    @staticmethod
    def _label(element):
        text = element.get("text") or _SOURCES.get(element.get("source", ""), "")
        kind = _KINDS[element["kind"]]
        return f"{kind} · {text}" if text else kind

    def _refresh_list(self, selected):
        with QSignalBlocker(self._items):
            self._items.clear()
            self._items.addItems([self._label(row) for row in self._doc["elements"]])
            self._items.setCurrentRow(min(selected, self._items.count() - 1))
        self._name.setText(self._doc["name"])
        self._background.setText(self._doc.get("background", "#0d0e12"))
        self._select(self._items.currentRow())

    def _select(self, index):
        panel = QWidget()
        form = QFormLayout(panel)
        self._fields = {}
        if (element := self._element) is not None:
            kind = element["kind"]
            fields = ("x", "y", "color", *_DEFAULTS[kind])
            if kind == "metric":
                fields += ("suffix",)
            if kind in ("rect", "ellipse"):
                fields += ("outline", "stroke")
            for field in fields:
                control = self._property_control(field, element)
                form.addRow(_LABELS.get(field, field.capitalize()), control)
                self._fields[field] = control
        self._property_panel.setWidget(panel)
        self.preview.selected = index
        self._refresh_preview()

    def _property_control(self, field, element):
        default = _DEFAULTS[element["kind"]].get(field, 1 if field == "stroke" else "")
        value = element.get(field, default)
        if field in ("color", "track", "outline"):
            button = QPushButton(value or "Choose colour")
            button.clicked.connect(lambda: self._pick_color(field, button))
            return button
        if field in _NUMERIC:
            widget = QSpinBox()
            low, high = _NUMERIC[field]
            if field == "stroke" and element["kind"] == "trace":
                high = 24
            widget.setRange(low, high)
            widget.setValue(value)
            widget.setKeyboardTracking(False)
            widget.valueChanged.connect(lambda current: self._set_field(element, field, current))
            self._history.watch_spin_shortcuts(widget)
            return widget
        if field in ("source", "anchor"):
            combo = QComboBox()
            choices = _SOURCES if field == "source" else {"lm": "Left", "mm": "Centre", "rm": "Right"}
            if field == "source" and element["kind"] == "arc":
                combo.addItem("Fixed arc", "")
            for key, label in choices.items():
                combo.addItem(label, key)
            combo.setCurrentIndex(combo.findData(value))
            combo.currentIndexChanged.connect(lambda: self._set_field(element, field, combo.currentData()))
            return combo
        text = QLineEdit(value)
        text.setMaxLength(80 if field == "text" else 12)
        text.setPlaceholderText("Automatic" if field == "suffix" else "")
        text.editingFinished.connect(lambda: self._set_field(element, field, text.text()))
        return text

    def _pick_color(self, field, button):
        color = QColorDialog.getColor(QColor(self._element.get(field, "#ecedf1")), self)
        if color.isValid():
            button.setText(color.name())
            self._set_field(self._element, field, color.name())

    def _choose_background(self):
        color = QColorDialog.getColor(QColor(self._doc.get("background", "#0d0e12")), self)
        if color.isValid():
            self._background.setText(color.name())
            self._edit_metadata("background", color.name())

    def _edit_metadata(self, field, value):
        self._doc[field] = value
        self._changed()

    def _set_field(self, element, field, value):
        index = next((i for i, row in enumerate(self._doc["elements"]) if row is element), None)
        if index is None:
            return
        if field == "suffix" and not value:
            element.pop(field, None)
        else:
            element[field] = value
        self._items.item(index).setText(self._label(element))
        self._changed()

    def _drag(self, x, y):
        element = self._element
        if element is None:
            return
        kind = element["kind"]
        width = element.get("width", 1)
        height = element.get("height", 1) if kind != "arc" else 1
        x, y = max(0, min(640 - width, x)), max(0, min(640 - height, y))
        element.update(x=x, y=y)
        for field, value in (("x", x), ("y", y)):
            widget = self._fields[field]
            with QSignalBlocker(widget):
                widget.setValue(value)
        self._refresh_preview()

    def _restore(self, doc):
        selected = self._items.currentRow()
        self._doc = deepcopy(doc)
        self._refresh_list(selected)

    def _changed(self):
        self._history.record()
        self._refresh_preview()

    def _add(self, kind):
        if len(self._doc["elements"]) >= 64:
            return
        origin = 320 if kind in ("text", "metric", "arc") else 140
        self._doc["elements"].append(
            {"kind": kind, "x": origin, "y": origin, "color": "#80dec7", **_DEFAULTS[kind]}
        )
        self._refresh_list(len(self._doc["elements"]) - 1)
        self._history.record()

    def _duplicate(self):
        if self._element is None or len(self._doc["elements"]) >= 64:
            return
        index = self._items.currentRow() + 1
        self._doc["elements"].insert(index, dict(self._element))
        self._refresh_list(index)
        self._history.record()

    def _remove(self):
        if self._element is not None:
            index = self._items.currentRow()
            del self._doc["elements"][index]
            self._refresh_list(index)
            self._history.record()

    def _reorder(self, offset):
        index = self._items.currentRow()
        target = index + offset
        elements = self._doc["elements"]
        if index >= 0 and 0 <= target < len(elements):
            elements[index], elements[target] = elements[target], elements[index]
            self._refresh_list(target)
            self._history.record()

    def _refresh_preview(self):
        try:
            _, background, elements = preset = lcd_styles.compile_style(self._doc)
            metrics, seconds = lcd_styles.trace_requirements(preset)
            data = self._data_source()
            data.metric_history = self._history_source(metrics, seconds)
            image = lcd_render._render_shared_style(background, elements, data)
        except (TypeError, ValueError) as exc:
            self._status.setText(str(exc))
            return
        self._status.clear()
        self.preview.items = self._doc["elements"]
        self.preview.set_image(pil_to_qpixmap(image))

    def accept(self):
        try:
            lcd_styles.compile_style(self._doc)
            if self._path is None:
                lcd_styles.STYLES_DIR.mkdir(parents=True, exist_ok=True)
                path, _ = QFileDialog.getSaveFileName(
                    self, "Save theme", str(lcd_styles.STYLES_DIR / "custom-theme.json"), "LCD theme (*.json)"
                )
                if not path:
                    return
                self._path = Path(path) if path.lower().endswith(".json") else Path(path + ".json")
            file = QSaveFile(str(self._path))
            if not file.open(QIODevice.OpenModeFlag.WriteOnly):
                raise OSError(file.errorString())
            data = (json.dumps(self._doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
            if file.write(data) != len(data) or not file.commit():
                raise OSError(file.errorString())
        except (OSError, ValueError, TypeError) as exc:
            self._status.setText(str(exc))
            return
        super().accept()
