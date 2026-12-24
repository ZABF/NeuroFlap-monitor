"""A single pixel layout for the Buffer preview, pointer and recorded frames."""
from PyQt5.QtCore import QPointF, QRect, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QImage, QPainter, QPen, QPixmap, QPolygonF, QTransform
from PyQt5.QtWidgets import QLabel, QSizePolicy

from ui.theme import PLOT_BG_HEX


class ImageLayout:
    """A signed permutation of source axes, translated into the visible rectangle."""

    def __init__(self, size, transform, axes):
        w, h = size.width(), size.height()
        self.source = size
        self.axes = axes
        self.transform = QImage.trueMatrix(transform, w, h)
        self.inverse = self.transform.inverted()[0]
        self.view = self.transform.mapRect(QRect(0, 0, w, h)).size()
        self.x = transform.map(1, 0)
        self.y = transform.map(0, 1)
        self.margin = max(14, min(w, h) // 32) if axes else 0

    def source_at(self, u, v):
        """Map a pixel of the full frame back to the source, excluding the border."""
        p = self.inverse.map(QPointF(u - self.margin + .5, v - self.margin + .5))
        if 0 <= p.x() < self.source.width() and 0 <= p.y() < self.source.height():
            return int(p.x()), int(p.y())
        return None

    def render(self, image):
        m = self.margin
        w, h = self.view.width(), self.view.height()
        # H.264 4:2:0 needs even dimensions. Pad on the right/bottom, never crop.
        frame = QImage(w + 2*m + w % 2, h + 2*m + h % 2, QImage.Format_RGBA8888)
        if frame.isNull():
            raise ValueError("Cannot allocate image for preview")
        frame.fill(QColor(PLOT_BG_HEX))
        painter = QPainter(frame)
        painter.translate(m, m)
        painter.setTransform(self.transform, True)
        painter.drawImage(0, 0, image)
        if self.axes:
            painter.resetTransform()
            self._draw_axes(painter)
        painter.end()
        return frame

    def _draw_axes(self, painter):
        # The two edges meeting at source (0, 0) carry the original scan axes.
        m = self.margin
        ox, oy = self.transform.map(0, 0)
        origin = QPointF(ox + m * (1.5 if ox else .5), oy + m * (1.5 if oy else .5))
        painter.setRenderHint(QPainter.Antialiasing)
        font = painter.font()
        font.setBold(True)
        font.setPixelSize(m - 3)
        painter.setFont(font)
        for label, vector, color in (("X", self.x, "#ff8277"), ("Y", self.y, "#65e6b4")):
            if label == "Y" and self.axes == 1:
                break
            direction = QPointF(*vector)
            normal = QPointF(-vector[1], vector[0])
            length = min(2.35*m, self.source.width() if label == "X" else self.source.height())
            tip = origin + direction * length
            base = tip - direction * min(.43*m, length*.5)
            painter.setPen(QPen(QColor(color), m*.14))
            painter.drawLine(origin, base)
            painter.setBrush(QColor(color))
            painter.setPen(Qt.NoPen)
            painter.drawPolygon(QPolygonF([tip, base + normal*(.23*m), base - normal*(.23*m)]))
            if length >= m:
                center = tip + direction * (.48*m)
                painter.setPen(QColor(color))
                painter.drawText(QRect(round(center.x()-m/2), round(center.y()-m/2), m, m),
                                 Qt.AlignCenter, label)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#ffd174"))
        painter.drawEllipse(origin, m*.21, m*.21)


class ImagePreview(QLabel):
    inspected = pyqtSignal(str)

    def __init__(self):
        super().__init__("Select a source")
        self.setAlignment(Qt.AlignCenter)
        self.setMinimumSize(320, 200)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.setStyleSheet(f"background:{PLOT_BG_HEX}; border-radius:6px;")
        self.setMouseTracking(True)
        self.transform = QTransform()
        self.frame = QImage()
        self.layout_info = None

    def show_image(self, image, axes):
        self.layout_info = ImageLayout(image.size(), self.transform, axes)
        self.frame = self.layout_info.render(image)
        self._fit()

    def setText(self, text):
        self.frame = QImage()
        self.layout_info = None
        self.inspected.emit("")
        super().setText(text)

    def _fit(self):
        if not self.frame.isNull():
            self.setPixmap(QPixmap.fromImage(self.frame).scaled(
                self.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def inspect(self, pos):
        layout = self.layout_info
        if not layout:
            return ""
        size = self.pixmap().size()
        rect = QRect((self.width()-size.width())//2, (self.height()-size.height())//2,
                     size.width(), size.height())
        if not rect.contains(pos):
            return ""
        u = int((pos.x()-rect.x()+.5) * self.frame.width() / rect.width())
        v = int((pos.y()-rect.y()+.5) * self.frame.height() / rect.height())
        xy = layout.source_at(u, v)
        if xy is None:
            return ""
        x, y = xy
        return f"Source ({x}, {y})   ·   Index {y * layout.source.width() + x:,}"

    def mouseMoveEvent(self, event):
        self.inspected.emit(self.inspect(event.pos()))

    def leaveEvent(self, event):
        self.inspected.emit("")
        super().leaveEvent(event)
