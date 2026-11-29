"""Shared round LCD preview widget."""

import io
import logging

from PyQt6.QtCore import QSize, Qt
from PyQt6.QtGui import QColor, QFont, QImage, QPainter, QPainterPath, QPixmap
from PyQt6.QtWidgets import QLabel, QWidget

_LOGGER = logging.getLogger(__name__)


class RoundPreview(QLabel):
    """A QLabel that displays a pixmap clipped to an inscribed circle."""

    def __init__(self, size_px: int = 320, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._size_px = size_px
        self.setFixedSize(QSize(size_px, size_px))
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._source: QPixmap | None = None
        self._placeholder_text = "LCD"

    def sizeHint(self) -> QSize:  # noqa: D102 - trivial
        return QSize(self._size_px, self._size_px)

    def set_image(self, pixmap: QPixmap | None) -> None:
        self._source = pixmap
        self.update()

    def set_placeholder(self, text: str) -> None:
        self._source = None
        self._placeholder_text = text
        self.update()

    def paintEvent(self, event) -> None:  # noqa: D102 - Qt override
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = self.rect()
        path = QPainterPath()
        path.addEllipse(rect.adjusted(1, 1, -1, -1).toRectF())
        painter.setClipPath(path)

        # Backdrop matching the device's near-black face.
        painter.fillRect(rect, QColor("#0d0e12"))

        if self._source is not None and not self._source.isNull():
            scaled = self._source.scaled(
                self._size_px,
                self._size_px,
                Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation,
            )
            x = (self._size_px - scaled.width()) // 2
            y = (self._size_px - scaled.height()) // 2
            painter.drawPixmap(x, y, scaled)
        else:
            painter.setPen(QColor("#8b8e98"))
            font = QFont()
            font.setPointSize(16)
            painter.setFont(font)
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, self._placeholder_text)

        # Subtle purple rim.
        painter.setClipping(False)
        pen = painter.pen()
        pen.setColor(QColor("#2a2d39"))
        pen.setWidth(2)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(rect.adjusted(1, 1, -1, -1))
        painter.end()


def pil_to_qpixmap(image) -> QPixmap | None:
    """Convert a PIL image to a QPixmap via an in-memory PNG."""
    try:
        buf = io.BytesIO()
        image.convert("RGB").save(buf, format="PNG")
        qimg = QImage.fromData(buf.getvalue(), "PNG")
        if qimg.isNull():
            return None
        return QPixmap.fromImage(qimg)
    except Exception:  # pragma: no cover - defensive
        _LOGGER.debug("PIL -> QPixmap conversion failed", exc_info=True)
        return None
