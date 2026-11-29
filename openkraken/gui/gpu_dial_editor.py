"""Interactive editor for the GPU dial shown on the Kraken LCD."""

from dataclasses import replace

from PyQt6.QtCore import QPointF, QRectF, QSignalBlocker, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QKeySequence, QPainter, QPainterPath, QPen, QShortcut
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from openkraken.backend import lcd_render
from openkraken.gui.edit_history import EditHistory
from openkraken.gui.widgets.lcd_preview import RoundPreview, pil_to_qpixmap

_SENSOR_LABELS = {"gpu": "GPU", "cpu": "CPU", "liquid": "Liquid"}
_DETAIL_LABELS = {"gpu": "GPU usage", "cpu": "CPU usage", "liquid": "Pump RPM"}
_SNAP_DISTANCE = 6


def _snap_axis(delta: float, pairs: list[tuple[float, float]]) -> tuple[float, float | None]:
    """Align the nearest feature inside the snap radius."""
    source, centre = pairs[0]
    if abs(centre - source - delta) <= _SNAP_DISTANCE:
        return centre - source, centre
    distance, guide = min(
        ((target - source - delta, target) for source, target in pairs),
        key=lambda pair: abs(pair[0]),
    )
    if abs(distance) <= _SNAP_DISTANCE:
        return delta + distance, guide
    return delta, None


def _position_key(sensor: str, part: str) -> str:
    if part == "detail":
        return lcd_render.GPU_DIAL_DETAILS[sensor]
    return f"{sensor}_{'temp' if part == 'group' else part}"


def _element_keys(sensor: str, part: str) -> tuple[str, ...]:
    if part == "group":
        return tuple(_position_key(sensor, key) for key in ("label", "temp", "detail"))
    return (_position_key(sensor, part),)


class _LayoutPreview(RoundPreview):
    picked = pyqtSignal(str, str)
    started = pyqtSignal()
    moved = pyqtSignal(int, int)
    resized = pyqtSignal(int)
    released = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.selection = ("gpu", "temp")
        self.dial_layout = None
        self._boxes = {}
        self._drag_point = None
        self._resize = None
        self._snap_pairs = ([], [])
        self._guides = (None, None)

    def set_dial(self, data, layout):
        self.dial_layout = layout
        self._boxes = {}
        for key, text in lcd_render.gpu_dial_text(data, layout).items():
            x, y, size = layout.positions[key]
            left, top, right, bottom = lcd_render.gpu_dial_text_size(key, text, size)
            scale = self.width() / lcd_render.CANVAS
            self._boxes[key] = QRectF(
                (x + left) * scale, (y + top) * scale,
                (right - left) * scale, (bottom - top) * scale,
            )
        self.set_image(pil_to_qpixmap(lcd_render.render_gpu_dial(data, layout)))

    def _bounds(self, sensor: str, part: str) -> QRectF:
        rect = QRectF()
        for key in _element_keys(sensor, part):
            rect = rect.united(self._boxes.get(key, QRectF()))
        return rect

    def _alignment_pairs(self, sensor: str, part: str):
        scale = self.width() / lcd_render.CANVAS
        positions = self.dial_layout.positions
        x, y, _ = positions[_position_key(sensor, part)]
        rect = self._bounds(sensor, part)
        horizontal = [(x * scale, self.width() / 2)]
        vertical = [(y * scale, self.height() / 2)]
        moving = _element_keys(sensor, part)
        for key, target in self._boxes.items():
            if key in moving:
                continue
            other_x, other_y, _ = positions[key]
            horizontal.extend((
                (x * scale, other_x * scale),
                (rect.left(), target.left()),
                (rect.right(), target.right()),
            ))
            vertical.extend((
                (y * scale, other_y * scale),
                (rect.top(), target.top()),
                (rect.bottom(), target.bottom()),
            ))
        return horizontal, vertical

    def _handles(self):
        sensor, part = self.selection
        rect = self._bounds(sensor, part)
        if rect.isEmpty() or part == "group":
            return []
        rect = rect.adjusted(-5, -5, 5, 5)
        cx, cy = rect.center().x(), rect.center().y()
        return [
            (QPointF(rect.left(), cy), "x", -1, rect.width()),
            (QPointF(rect.right(), cy), "x", 1, rect.width()),
            (QPointF(cx, rect.top()), "y", -1, rect.height()),
            (QPointF(cx, rect.bottom()), "y", 1, rect.height()),
        ]

    def paintEvent(self, event):
        super().paintEvent(event)
        rect = self._bounds(*self.selection)
        if rect.isEmpty():
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self._drag_point is not None and self._resize is None:
            clip = QPainterPath()
            clip.addEllipse(QRectF(self.rect()).adjusted(2, 2, -2, -2))
            painter.setClipPath(clip)
            painter.setPen(QPen(QColor("#63567d"), 1, Qt.PenStyle.DashLine))
            cx, cy = self.width() / 2, self.height() / 2
            painter.drawLine(QPointF(cx, 0), QPointF(cx, self.height()))
            painter.drawLine(QPointF(0, cy), QPointF(self.width(), cy))
            painter.setPen(QPen(QColor("#62ded0"), 1.5))
            x, y = self._guides
            if x is not None:
                painter.drawLine(QPointF(x, 0), QPointF(x, self.height()))
            if y is not None:
                painter.drawLine(QPointF(0, y), QPointF(self.width(), y))
            painter.setClipping(False)
        painter.setPen(QPen(QColor("#9f78ea"), 1, Qt.PenStyle.DashLine))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(rect.adjusted(-5, -5, 5, 5), 3, 3)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#c5a7ff"))
        for point, *_ in self._handles():
            painter.drawRect(QRectF(point.x() - 3, point.y() - 3, 6, 6))
        painter.end()

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        point = event.position()
        for handle, axis, direction, extent in self._handles():
            if (handle - point).manhattanLength() <= 8:
                size = self.dial_layout.positions[_position_key(*self.selection)][2]
                self._resize = (axis, direction, extent, size)
                self._drag_point = point
                cursor = Qt.CursorShape.SizeHorCursor if axis == "x" else Qt.CursorShape.SizeVerCursor
                self.setCursor(cursor)
                self.started.emit()
                event.accept()
                return

        candidates = [
            (sensor, part)
            for sensor in _SENSOR_LABELS
            for part in ("label", "temp", "detail")
            if (bounds := self._bounds(sensor, part)).isValid()
            and bounds.adjusted(-3, -3, 3, 3).contains(point)
        ]
        if not candidates:
            return
        sensor, part = min(candidates, key=lambda key: (self._bounds(*key).center() - point).manhattanLength())
        if event.modifiers() & Qt.KeyboardModifier.ShiftModifier or self.selection == (sensor, "group"):
            part = "group"
        self.picked.emit(sensor, part)
        self._drag_point = point
        self._snap_pairs = self._alignment_pairs(sensor, part)
        self._guides = (None, None)
        self.started.emit()
        self.setCursor(Qt.CursorShape.ClosedHandCursor)
        self.update()
        event.accept()

    def mouseMoveEvent(self, event):
        if self._drag_point is None:
            return
        delta = event.position() - self._drag_point
        dx, dy = delta.x(), delta.y()
        if self._resize is not None:
            axis, direction, extent, initial_size = self._resize
            distance = dx if axis == "x" else dy
            self.resized.emit(round(initial_size * (1 + 2 * distance * direction / extent)))
        else:
            scale = lcd_render.CANVAS / self.width()
            if event.modifiers() & Qt.KeyboardModifier.AltModifier:
                self._guides = (None, None)
            else:
                dx, x = _snap_axis(dx, self._snap_pairs[0])
                dy, y = _snap_axis(dy, self._snap_pairs[1])
                self._guides = (x, y)
            self.moved.emit(round(dx * scale), round(dy * scale))
        self.update()
        event.accept()

    def mouseReleaseEvent(self, event):
        if self._drag_point is not None and event.button() == Qt.MouseButton.LeftButton:
            self._drag_point = None
            self._resize = None
            self._guides = (None, None)
            self.unsetCursor()
            self.released.emit()
            self.update()
            event.accept()


class GpuDialEditor(QDialog):
    """Preview and save a custom arrangement of the three temperature groups."""

    def __init__(self, data_source, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Edit GPU dial")
        self._data_source = data_source
        self._layout = lcd_render.load_gpu_dial_layout()
        self._drag_layout = None

        root = QVBoxLayout(self)
        content = QHBoxLayout()
        self.preview = _LayoutPreview()
        self.preview.picked.connect(self._pick_element)
        self.preview.started.connect(self._begin_drag)
        self.preview.moved.connect(self._drag_sensor)
        self.preview.resized.connect(self._resize_element)
        self.preview.released.connect(self._end_drag)
        content.addWidget(self.preview)

        panel = QWidget()
        form = QFormLayout(panel)
        self.sensor = QComboBox()
        for key, label in _SENSOR_LABELS.items():
            self.sensor.addItem(label, key)
        form.addRow("Sensor", self.sensor)
        self._name_edit = QLineEdit()
        self._name_edit.setMaxLength(lcd_render.GPU_DIAL_NAME_LIMIT)
        self._name_edit.setToolTip("Name used only on this LCD layout. Leave empty for the original name.")
        form.addRow("Display name", self._name_edit)
        self.element = QComboBox()
        for key, label in (("temp", "Temperature"), ("label", "Name"), ("detail", "Extra reading"),
                           ("group", "Whole sensor")):
            self.element.addItem(label, key)
        form.addRow("Element", self.element)
        self.visible = QCheckBox("Show sensor")
        self.detail = QCheckBox()
        form.addRow(self.visible)
        form.addRow(self.detail)
        self._x_spin = self._spin(0, lcd_render.CANVAS - 1)
        self._y_spin = self._spin(0, lcd_render.CANVAS - 1)
        self._size_spin = self._spin(10, 240)
        form.addRow("Horizontal position", self._x_spin)
        form.addRow("Vertical position", self._y_spin)
        self._size_spin.setSuffix(" px")
        self._size_spin.setToolTip("Font size in pixels on the 640 × 640 layout canvas.")
        form.addRow("Font size", self._size_spin)
        hint = QLabel(
            "Select an element to move it or resize it with a side handle. "
            "Shift: move together. Alt: free placement."
        )
        hint.setWordWrap(True)
        hint.setProperty("hint", True)
        form.addRow(hint)
        reset = QPushButton("Restore original layout")
        reset.clicked.connect(self._reset)
        form.addRow(reset)
        content.addWidget(panel)
        root.addLayout(content)

        self._error = QLabel()
        self._error.setWordWrap(True)
        self._error.hide()
        root.addWidget(self._error)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        self._history = EditHistory(lambda: self._layout, self._restore)
        self._undo = QShortcut(QKeySequence("Ctrl+Z"), self)
        self._undo.activated.connect(self._history.undo)
        self._redo = QShortcut(QKeySequence("Ctrl+Shift+Z"), self)
        self._redo.activated.connect(self._history.redo)
        self.sensor.currentIndexChanged.connect(self._refresh)
        self.element.currentIndexChanged.connect(self._refresh)
        self._name_edit.textEdited.connect(self._set_display_name)
        self._name_edit.editingFinished.connect(self._history.record)
        self.visible.toggled.connect(self._set_visible)
        self.detail.toggled.connect(self._set_detail)
        self._x_spin.valueChanged.connect(self._set_position)
        self._y_spin.valueChanged.connect(self._set_position)
        self._size_spin.valueChanged.connect(self._set_size)
        for spin in (self._x_spin, self._y_spin, self._size_spin):
            self._history.watch_spin_shortcuts(spin)
        self._timer = QTimer(self, interval=2000)
        self._timer.timeout.connect(self._render)
        self._timer.start()
        self._refresh()

    @staticmethod
    def _spin(minimum, maximum):
        spin = QSpinBox()
        spin.setRange(minimum, maximum)
        spin.setKeyboardTracking(False)
        return spin

    @property
    def _sensor(self):
        return self.sensor.currentData()

    @property
    def _part(self):
        return self.element.currentData()

    def _pick_sensor(self, sensor):
        self.sensor.setCurrentIndex(self.sensor.findData(sensor))

    def _pick_element(self, sensor, part):
        with QSignalBlocker(self.sensor), QSignalBlocker(self.element):
            self._pick_sensor(sensor)
            self.element.setCurrentIndex(self.element.findData(part))
        self._refresh()

    def _refresh(self):
        sensor = self._sensor
        shown = sensor not in self._layout.hidden_sensors
        part = self._part
        detail = self._layout.shows_detail(sensor)
        self.element.model().item(self.element.findData("detail")).setEnabled(detail)
        if part == "detail" and not detail:
            with QSignalBlocker(self.element):
                self.element.setCurrentIndex(self.element.findData("temp"))
            part = "temp"
        x, y, size = self._layout.positions[_position_key(sensor, part)]
        self.detail.setText(_DETAIL_LABELS[sensor])
        self._name_edit.setPlaceholderText(lcd_render.GPU_DIAL_NAMES[sensor])
        self._name_edit.setText(self._layout.display_names.get(sensor, ""))
        for control, value in (
            (self.visible, shown), (self.detail, detail),
            (self._x_spin, x), (self._y_spin, y), (self._size_spin, size),
        ):
            with QSignalBlocker(control):
                if isinstance(control, QCheckBox):
                    control.setChecked(value)
                else:
                    control.setValue(value)
        for control in (self._x_spin, self._y_spin, self.detail, self._name_edit):
            control.setEnabled(shown)
        self._size_spin.setEnabled(shown and part != "group")
        self.preview.selection = (sensor, part)
        self._render()

    def _render(self):
        self.preview.set_dial(self._data_source(), self._layout)

    def _set_display_name(self, text):
        names = dict(self._layout.display_names)
        name = "".join(char for char in text if char.isprintable()).strip()
        if name:
            names[self._sensor] = name
        else:
            names.pop(self._sensor, None)
        self._layout = replace(self._layout, display_names=names)
        lcd_render.preview_gpu_dial_layout(self._layout)
        self._render()

    def _restore(self, layout):
        self._layout = layout
        lcd_render.preview_gpu_dial_layout(layout)
        self._refresh()

    def _change(self, layout, *, record=True):
        self._restore(layout)
        if record:
            self._history.record()

    def _reset(self):
        self._change(lcd_render.GpuDialLayout(dict(lcd_render.GPU_DIAL_LAYOUT)))

    def _set_visible(self, shown):
        hidden = self._layout.hidden_sensors
        sensor = {self._sensor}
        self._change(replace(self._layout, hidden_sensors=hidden - sensor if shown else hidden | sensor))

    def _set_detail(self, shown):
        sensor = self._sensor
        key = lcd_render.GPU_DIAL_DETAILS[sensor]
        positions = self._layout.positions
        hidden = self._layout.hidden_details
        if shown and positions[key] is None:
            position = lcd_render.gpu_dial_detail_position(positions[f"{sensor}_temp"])
            positions = {**positions, key: position}
        hidden = hidden - {sensor} if shown else hidden | {sensor}
        self._change(replace(self._layout, positions=positions, hidden_details=hidden))

    def _set_size(self, size, *, record=True):
        key = _position_key(self._sensor, self._part)
        x, y, _ = self._layout.positions[key]
        size = max(10, min(240, size))
        self._change(replace(self._layout, positions={**self._layout.positions, key: (x, y, size)}),
                     record=record)

    def _resize_element(self, size):
        self._set_size(size, record=False)

    def _set_position(self):
        x, y, _ = self._layout.positions[_position_key(self._sensor, self._part)]
        self._move_sensor(self._x_spin.value() - x, self._y_spin.value() - y, record=True)

    def _begin_drag(self):
        self._drag_layout = self._layout

    def _drag_sensor(self, dx, dy):
        if self._drag_layout is not None:
            self._move_sensor(dx, dy, base=self._drag_layout, record=False)

    def _end_drag(self):
        self._drag_layout = None
        self._history.record()

    def _move_sensor(self, dx, dy, *, base=None, record):
        sensor = self._sensor
        base = base or self._layout
        positions = dict(base.positions)
        keys = _element_keys(sensor, self._part)
        moving = {key: positions[key] for key in keys if positions[key] is not None}
        max_coordinate = lcd_render.CANVAS - 1
        xs, ys, _ = zip(*moving.values())
        dx = max(-min(xs), min(dx, max_coordinate - max(xs)))
        dy = max(-min(ys), min(dy, max_coordinate - max(ys)))
        for key, (x, y, size) in moving.items():
            positions[key] = (x + dx, y + dy, size)
        if positions != self._layout.positions:
            self._change(replace(base, positions=positions), record=record)
        elif record:
            self._refresh()

    def accept(self):
        try:
            lcd_render.save_gpu_dial_layout(self._layout)
        except OSError as exc:
            self._error.setText(f"Could not save layout. {exc}")
            self._error.show()
            return
        super().accept()

    def done(self, result):
        self._timer.stop()
        lcd_render.preview_gpu_dial_layout(None)
        super().done(result)
