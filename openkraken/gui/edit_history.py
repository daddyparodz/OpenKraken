"""In-memory undo/redo for editable page settings."""

from __future__ import annotations

from typing import Callable, TypeVar

from PyQt6.QtCore import QEvent, QObject, Qt
from PyQt6.QtWidgets import QAbstractSpinBox, QLineEdit, QSlider

State = TypeVar("State")


class EditHistory(QObject):
    def __init__(self, snapshot: Callable[[], State], restore: Callable[[State], None]):
        super().__init__()
        self._snapshot = snapshot
        self._restore = restore
        self._restoring = False
        self.reset()

    def reset(self) -> None:
        self._states = [self._snapshot()]
        self._index = 0

    def record(self, *_signal_args) -> None:
        if self._restoring:
            return
        current = self._snapshot()
        if current != self._states[self._index]:
            del self._states[self._index + 1 :]
            self._states.append(current)
            if len(self._states) > 100:
                del self._states[0]
            self._index = len(self._states) - 1

    def watch_slider(self, slider: QSlider) -> None:
        def record_step(_value: int) -> None:
            if not slider.isSliderDown():
                self.record()

        slider.valueChanged.connect(record_step)
        slider.sliderReleased.connect(self.record)

    def watch_spin_shortcuts(self, spin: QAbstractSpinBox) -> None:
        spin.installEventFilter(self)
        spin.lineEdit().installEventFilter(self)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() != QEvent.Type.KeyPress or event.key() != Qt.Key.Key_Z:
            return False
        control = Qt.KeyboardModifier.ControlModifier
        redo = control | Qt.KeyboardModifier.ShiftModifier
        if event.modifiers() not in (control, redo):
            return False
        field = watched if isinstance(watched, QLineEdit) else watched.lineEdit()
        if field.isModified():
            return False
        if event.modifiers() == redo:
            self.redo()
        else:
            self.undo()
        event.accept()
        return True

    def undo(self) -> None:
        self._move(-1)

    def redo(self) -> None:
        self._move(1)

    def _move(self, offset: int) -> None:
        target = self._index + offset
        if not 0 <= target < len(self._states):
            return
        self._restoring = True
        try:
            self._restore(self._states[target])
            self._index = target
        finally:
            self._restoring = False
