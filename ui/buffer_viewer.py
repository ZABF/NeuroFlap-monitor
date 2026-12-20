"""On-demand Buffer subscription. Only an explicit Save writes a frame."""
import struct
import time
from pathlib import Path

from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtGui import QImage, QPixmap
from PyQt5.QtNetwork import QTcpSocket
from PyQt5.QtWidgets import (QComboBox, QDialog, QFileDialog, QHBoxLayout,
                             QLabel, QMessageBox, QPushButton, QSizePolicy,
                             QSpinBox, QVBoxLayout)
import buffer_protocol as wire
from ui.theme import PLOT_BG_HEX, set_semantic_state


def image_from_payload(fmt, data):
    if fmt == "image/jpeg":
        image = QImage.fromData(data, "JPEG")
        if image.isNull():
            raise ValueError("Invalid JPEG")
        return image
    if fmt == "nf/gray8":
        if len(data) < 16:
            raise ValueError("Incomplete gray header")
        w, h = struct.unpack_from("<HH", data)
        if not w or not h or len(data) != 16 + w * h:
            raise ValueError("Invalid gray dimensions")
        return QImage(data[16:], w, h, w, QImage.Format_Grayscale8).copy()
    return QImage()


class BufferViewer(QDialog):
    def __init__(self, host, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowTitle(f"Buffer viewer  ·  {host}")
        self.resize(840, 600)
        self.host = host
        self.socket = None
        self.image = QImage()
        self.payload = b""
        self.refresh = QPushButton("Refresh")
        self.sources = QComboBox()
        self.encoding = QComboBox()
        self.encoding.addItems(["Original", "JPEG"])
        self.quality_label = QLabel("Quality")
        self.quality = QSpinBox()
        self.quality.setRange(1, 100)
        self.quality.setValue(75)
        self.fps = QSpinBox()
        self.fps.setRange(0, 240)
        self.fps.setSpecialValueText("Native")
        self.fps.setValue(10)
        self.stream = QPushButton("Preview")
        self.snap = QPushButton("Snapshot")
        self.save = QPushButton("Save frame…")
        self.status = QLabel()
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        self.status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.sources.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.sources.setMinimumContentsLength(20)
        self.encoding.setToolTip("Original keeps the source payload. JPEG compresses gray frames on the board.")
        self.fps.setToolTip("Maximum preview rate. Native requests every available frame.")
        self.preview = QLabel("Select a source")
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setMinimumSize(320, 200)
        self.preview.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.preview.setStyleSheet(f"background:{PLOT_BG_HEX}; border-radius:6px;")
        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        top.addWidget(self.sources, 1)
        top.addWidget(self.refresh)
        layout.addLayout(top)
        bar = QHBoxLayout()
        bar.addWidget(self.encoding)
        bar.addSpacing(8)
        bar.addWidget(self.quality_label)
        bar.addWidget(self.quality)
        bar.addSpacing(8)
        bar.addWidget(QLabel("Max FPS"))
        bar.addWidget(self.fps)
        bar.addStretch(1)
        bar.addWidget(self.stream)
        bar.addWidget(self.snap)
        bar.addWidget(self.save)
        layout.addLayout(bar)
        layout.addWidget(self.preview, 1)
        layout.addWidget(self.status)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(lambda: self.stop("Connection timed out"))
        self.stream.clicked.connect(self.toggle)
        self.refresh.clicked.connect(lambda: self.start(wire.CATALOG))
        self.snap.clicked.connect(lambda: self.start(wire.SNAPSHOT))
        self.save.clicked.connect(self.save_payload)
        self.sources.currentIndexChanged.connect(self.clear_frame)
        self.encoding.currentIndexChanged.connect(self.clear_frame)
        self.finished.connect(lambda _: self.stop("Closed"))
        self.start(wire.CATALOG)

    def clear_frame(self):
        self.payload = b""
        self.image = QImage()
        self.preview.setText("Choose Preview or Snapshot" if self.sources.count() else "No source")
        self.status.clear()
        self.update_controls()

    def update_controls(self):
        source = self.sources.currentData()
        idle = self.socket is None
        can_encode = source is not None and source.format == "nf/gray8"
        if not can_encode:
            self.encoding.setCurrentIndex(0)
        self.sources.setEnabled(idle)
        self.refresh.setEnabled(idle)
        self.encoding.setEnabled(idle and can_encode)
        use_quality = self.encoding.currentIndex() == wire.JPEG
        self.quality_label.setVisible(use_quality)
        self.quality.setVisible(use_quality)
        self.quality.setEnabled(idle and use_quality)
        self.fps.setEnabled(idle)
        self.stream.setText("Preview" if idle else "Stop")
        set_semantic_state(self.stream, "accent" if idle else "warning")
        self.snap.setEnabled(idle and source is not None)
        self.save.setEnabled(idle and bool(self.payload))
        self.stream.setEnabled(not idle or source is not None)

    def toggle(self):
        if self.socket is None:
            self.start(wire.LATEST)
        else:
            self.stop("Stopped")

    def start(self, op):
        if op == wire.CATALOG:
            self.sources.clear()
        command = wire.request(op, self.sources.currentData(), self.encoding.currentIndex(),
                               self.quality.value(), self.fps.value())
        self.op = op
        self.reader = wire.Reader()
        self.frames = 0
        self.started = None
        self.socket = sock = QTcpSocket(self)
        self.clear_frame()
        self.status.setText("Connecting…")
        sock.connected.connect(lambda: sock.write(command))
        sock.readyRead.connect(self.receive)
        sock.errorOccurred.connect(lambda _: self.stop(sock.errorString())
                                  if sock is self.socket else None)
        sock.disconnected.connect(lambda: self.stop("Connection closed")
                                  if sock is self.socket else None)
        self.timer.start(6000)
        sock.connectToHost(self.host, wire.PORT)

    def stop(self, message):
        sock, self.socket = self.socket, None
        if sock:
            sock.abort()
            sock.deleteLater()
        self.timer.stop()
        self.status.setText(message)
        self.update_controls()

    def receive(self):
        if self.sender() != self.socket:
            return
        self.timer.start(6000)
        try:
            for msg in self.reader.feed(bytes(self.socket.readAll())):
                if msg.kind == wire.ERROR:
                    self.stop(msg.payload.decode("utf8", "replace"))
                    return
                if self.op == wire.CATALOG:
                    if msg.kind == wire.END:
                        self.stop(f"{self.sources.count()} sources")
                        return
                    if msg.kind != wire.SOURCE:
                        raise ValueError("Expected source description")
                    port = wire.Source.parse(msg.payload)
                    self.sources.addItem(f"{port.name} / {port.semantic}   ·   {port.format}"
                                         f"   ·   capacity {port.capacity:,} B", port)
                    continue
                if msg.kind != wire.FRAME or msg.encoding != self.encoding.currentIndex():
                    raise ValueError("Unexpected frame type")
                self.format = ("image/jpeg" if msg.encoding == wire.JPEG
                               else self.sources.currentData().format)
                self.image = image_from_payload(self.format, msg.payload)
                self.payload = msg.payload
                self.draw()
                self.frames += 1
                size = "" if self.image.isNull() else f"{self.image.width()} × {self.image.height()}     "
                info = (f"{size}{self.format}     {len(msg.payload):,} B     "
                        f"#{msg.sequence}     {msg.timestamp_us:,} µs")
                if self.op == wire.SNAPSHOT:
                    self.stop(info)
                    return
                now = time.monotonic()
                if self.started is None:
                    self.started = now
                elapsed = now - self.started
                rate = f"     {(self.frames - 1) / elapsed:.1f} FPS" if elapsed >= .5 else ""
                self.status.setText(info + rate)
        except ValueError as exc:
            self.stop(str(exc))

    def draw(self):
        if self.image.isNull():
            self.preview.setText("Binary payload  ·  Stop preview to save")
        else:
            self.preview.setPixmap(QPixmap.fromImage(self.image).scaled(
                self.preview.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.payload:
            self.draw()

    def save_payload(self):
        extension = "jpg" if self.format == "image/jpeg" else "bin"
        filename, _ = QFileDialog.getSaveFileName(self, "Save original payload",
                                                   "frame." + extension)
        if filename:
            try:
                Path(filename).write_bytes(self.payload)
            except OSError as exc:
                QMessageBox.warning(self, "Save failed", str(exc))
