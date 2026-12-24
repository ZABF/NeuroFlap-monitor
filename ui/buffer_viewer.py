"""On-demand Buffer subscription. Saving frames and recording video are opt-in."""
from collections import deque
import json
import struct
import time
from pathlib import Path

from PyQt5.QtCore import QSignalBlocker, Qt, QTimer, QUrl
from PyQt5.QtGui import QImage, QTransform
from PyQt5.QtNetwork import QNetworkAccessManager, QNetworkRequest, QTcpSocket
from PyQt5.QtWidgets import (QComboBox, QDialog, QFileDialog, QHBoxLayout,
                             QLabel, QMessageBox, QPushButton, QSizePolicy,
                             QSpinBox, QVBoxLayout)
import buffer_protocol as wire
from buffer_movie import BufferMovie
from ui.buffer_image import ImagePreview
from ui.theme import set_semantic_state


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


class PreviewRate:
    """Complete frames received per second, including gaps in the last 3 s."""
    WINDOW = 3.0

    def __init__(self):
        self.start = None
        self.arrivals = deque()

    def add(self, now):
        if self.start is None:
            self.start = now
        else:
            self.arrivals.append(now)

    def fps(self, now):
        if self.start is None or now - self.start < 0.5:
            return None
        while self.arrivals and self.arrivals[0] <= now - self.WINDOW:
            self.arrivals.popleft()
        return len(self.arrivals) / min(now - self.start, self.WINDOW)


class BufferViewer(QDialog):
    INITIAL_RETRY_MS = 500
    MAX_RETRY_MS = 5000

    def __init__(self, host, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowTitle(f"Buffer viewer  ·  {host}")
        self.resize(900, 680)
        self.host = host
        self.socket = None
        self.http = QNetworkAccessManager(self)
        self.http.finished.connect(self.boot_checked)
        self.boot_request = None
        self.boot_url = QUrl()
        self.boot_url.setScheme("http")
        self.boot_url.setHost(host)
        self.boot_url.setPath("/api/boot/state")
        self.subscription = None
        self.retry_ms = self.INITIAL_RETRY_MS
        self.retry = QTimer(self)
        self.retry.setSingleShot(True)
        self.retry.timeout.connect(lambda: self.start(wire.CATALOG))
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
        self.stream.setToolTip("Stopping the preview also finishes the recording")
        self.status = QLabel()
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        self.status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.sources.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.sources.setMinimumContentsLength(20)
        self.encoding.setToolTip("Original keeps the source payload. JPEG compresses gray frames on the board.")
        self.fps.setToolTip("Maximum preview rate. Native requests every available frame.")
        self.preview = ImagePreview()
        self.probe = QLabel()
        self.preview.inspected.connect(self.probe.setText)
        self.movie = None
        self.record = QPushButton("Record…")
        self.record.setToolTip("Record the current view in MP4. Choose orientation and axes before recording.")
        self.record.clicked.connect(self.toggle_movie)
        self.probe.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.probe.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.movie_status = QLabel()
        self.movie_status.setTextFormat(Qt.PlainText)
        self.movie_status.setWordWrap(True)
        self.movie_status.hide()
        self.save.setToolTip("Save the exact received payload, without rotation or axes")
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
        bar.addWidget(self.record)
        layout.addLayout(bar)
        view = QHBoxLayout()
        self.rotate_left = QPushButton("↶ 90°")
        self.rotate_right = QPushButton("↷ 90°")
        self.flip_h = QPushButton("Flip H")
        self.flip_v = QPushButton("Flip V")
        self.reset = QPushButton("Reset")
        self.axes = QComboBox()
        self.axes.addItem("X + Y", 2)
        self.axes.addItem("X only", 1)
        self.axes.addItem("Off", 0)
        self.axes.setToolTip("Gold dot = source origin. X follows the first row, Y the first column.")
        self.axes.currentIndexChanged.connect(lambda: self.orient(QTransform()))
        self.view_controls = [self.axes]
        for button, transform, tip in (
            (self.rotate_left, QTransform().rotate(-90), "Rotate left"),
            (self.rotate_right, QTransform().rotate(90), "Rotate right"),
            (self.flip_h, QTransform().scale(-1, 1), "Flip left/right"),
            (self.flip_v, QTransform().scale(1, -1), "Flip top/bottom"),
            (self.reset, None, "Reset orientation"),
        ):
            self.view_controls.append(button)
            button.setToolTip(tip)
            button.clicked.connect(lambda _, t=transform: self.orient(t))
            view.addWidget(button)
        view.addSpacing(8)
        view.addWidget(QLabel("Axes"))
        view.addWidget(self.axes)
        view.addWidget(self.probe, 1)
        layout.addLayout(view)
        layout.addWidget(self.preview, 1)
        layout.addWidget(self.status)
        layout.addWidget(self.movie_status)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(lambda: self.interrupted("Connection timed out"))
        self.rate_timer = QTimer(self)
        self.rate_timer.setInterval(500)
        self.rate_timer.timeout.connect(self.update_preview_status)
        self.stream.clicked.connect(self.toggle)
        self.refresh.clicked.connect(lambda: self.start(wire.CATALOG))
        self.snap.clicked.connect(lambda: self.start(wire.SNAPSHOT))
        self.save.clicked.connect(self.save_payload)
        self.sources.currentIndexChanged.connect(self.clear_frame)
        self.encoding.currentIndexChanged.connect(self.clear_frame)
        self.finished.connect(self.shutdown)
        self.start(wire.CATALOG)

    def clear_frame(self):
        self.payload = b""
        self.image = QImage()
        self.preview.setText("Choose Preview or Snapshot" if self.sources.count() else "No source")
        self.status.clear()
        self.update_controls()

    def update_controls(self):
        source = self.sources.currentData()
        idle = self.socket is None and self.subscription is None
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
        self.stream.setText("Preview" if idle else "Stop preview")
        set_semantic_state(self.stream, "accent" if idle else "warning")
        self.snap.setEnabled(idle and source is not None)
        self.save.setEnabled(idle and bool(self.payload))
        self.stream.setEnabled(not idle or source is not None)
        self.update_image_controls()

    def update_image_controls(self):
        active = self.movie is not None
        stopping = active and self.movie.closing.is_set()
        visible = not self.image.isNull()
        for control in self.view_controls:
            control.setEnabled(visible and not active)
        live = visible and self.socket is not None and self.op == wire.LATEST
        self.record.setEnabled(not stopping and (active or live))
        self.record.setText("Finalizing…" if stopping else "Stop recording" if active else "Record…")
        set_semantic_state(self.record, "warning" if active else "")

    def toggle(self):
        if self.subscription is None and self.socket is None:
            self.start(wire.LATEST)
        else:
            self.stop("Stopped")

    def start(self, op):
        if op == wire.CATALOG:
            self.catalog = []
            if self.subscription is None:
                self.sources.clear()
        elif op == wire.LATEST:
            self.subscription = self.sources.currentData()
        command = wire.request(op, self.sources.currentData(), self.encoding.currentIndex(),
                               self.quality.value(), self.fps.value())
        self.op = op
        self.reader = wire.Reader()
        self.frames = 0
        self.rate = PreviewRate()
        self.socket = sock = QTcpSocket(self)
        self.clear_frame()
        reconnecting = self.retry_ms > self.INITIAL_RETRY_MS
        self.status.setText("Reconnecting…" if reconnecting else "Connecting…")
        if self.subscription is not None:
            self.preview.setText("Waiting for stream…")
        sock.connected.connect(lambda: sock.write(command))
        sock.readyRead.connect(self.receive)
        sock.errorOccurred.connect(lambda _: self.interrupted(sock.errorString())
                                  if sock is self.socket else None)
        sock.disconnected.connect(lambda: self.interrupted("Connection closed")
                                  if sock is self.socket else None)
        self.timer.start(6000)
        sock.connectToHost(self.host, wire.PORT)

    def drop_socket(self):
        self.boot_request = None
        sock, self.socket = self.socket, None
        if sock:
            sock.abort()
            sock.deleteLater()
        self.timer.stop()
        self.rate_timer.stop()

    def interrupted(self, message):
        if self.subscription is None:
            self.stop(message)
            return
        self.drop_socket()
        self.clear_frame()
        self.preview.setText("Waiting for stream…")
        if self.movie:
            self.movie_status.setText("● REC  ·  Waiting for stream…")
        self.status.setText(f"{message}  ·  Retrying in {self.retry_ms / 1000:g} s")
        self.retry.start(self.retry_ms)
        self.retry_ms = min(self.retry_ms * 2, self.MAX_RETRY_MS)

    def stop(self, message):
        if self.movie:
            self.movie.finish()
        self.retry.stop()
        self.subscription = None
        self.retry_ms = self.INITIAL_RETRY_MS
        self.drop_socket()
        self.status.setText(message)
        self.update_controls()

    def catalog_ready(self):
        # Slots can change after a reboot. Resume only the same logical port.
        selected = 0
        if self.subscription is not None:
            target = self.subscription
            selected = next((i for i, p in enumerate(self.catalog)
                             if (p.task, p.semantic, p.format) ==
                             (target.task, target.semantic, target.format)), -1)
            if selected < 0:
                self.interrupted("Source unavailable")
                return
        with QSignalBlocker(self.sources):
            self.sources.clear()
            for port in self.catalog:
                self.sources.addItem(f"{port.name} / {port.semantic}   ·   {port.format}"
                                     f"   ·   capacity {port.capacity:,} B", port)
            self.sources.setCurrentIndex(selected)
        if self.subscription is None:
            self.clear_frame()
            self.stop(f"{self.sources.count()} sources")
        else:
            self.drop_socket()
            if self.movie and self.movie_boot is not None:
                self.check_movie_boot(resume=True)
            else:
                self.start(wire.LATEST)

    def check_movie_boot(self, resume=False):
        # NFB1 has a source clock but no boot ID. Check once at recording start
        # and before resuming, even if the new clock has caught up after a gap.
        request = QNetworkRequest(self.boot_url)
        request.setTransferTimeout(1000)
        self.boot_request = self.http.get(request)
        self.resume_after_check = resume

    def boot_checked(self, reply):
        reply.deleteLater()
        if reply is not self.boot_request:
            return
        self.boot_request = None
        try:
            state = json.loads(bytes(reply.readAll()))
        except ValueError:
            state = None
        if self.movie and isinstance(state, dict) and state.get("ok") and "sequence" in state:
            if self.resume_after_check and state["sequence"] != self.movie_boot:
                self.movie.finish("Board restarted")
            self.movie_boot = state["sequence"]
        if self.resume_after_check:
            self.start(wire.LATEST)

    def receive(self):
        if self.sender() != self.socket:
            return
        self.timer.start(6000)
        try:
            for msg in self.reader.feed(bytes(self.socket.readAll())):
                if msg.kind == wire.ERROR:
                    reason = msg.payload.decode("utf8", "replace")
                    if reason in ("task stopped", "no new frame", "unknown task", "unknown port",
                                  "PSRAM unavailable"):
                        self.interrupted(reason)
                    else:
                        self.stop(reason)
                    return
                if self.op == wire.CATALOG:
                    if msg.kind == wire.END:
                        self.catalog_ready()
                        return
                    if msg.kind != wire.SOURCE:
                        raise ValueError("Expected source description")
                    self.catalog.append(wire.Source.parse(msg.payload))
                    continue
                if msg.kind != wire.FRAME or msg.encoding != self.encoding.currentIndex():
                    raise ValueError("Unexpected frame type")
                self.format = ("image/jpeg" if msg.encoding == wire.JPEG
                               else self.sources.currentData().format)
                self.image = image_from_payload(self.format, msg.payload)
                self.payload = msg.payload
                self.stamp = msg.timestamp_us
                self.draw()
                if self.movie and not self.movie.closing.is_set():
                    if self.image.size() != self.movie_source_size:
                        self.movie.finish("Source resolution changed")
                    else:
                        self.movie.submit(self.preview.frame, self.stamp)
                    self.update_movie_status()
                if self.frames == 0:
                    self.update_image_controls()
                self.retry_ms = self.INITIAL_RETRY_MS
                self.frames += 1
                size = "" if self.image.isNull() else f"{self.image.width()} × {self.image.height()}     "
                info = (f"{size}{self.format}     {len(msg.payload):,} B     "
                        f"#{msg.sequence}     {msg.timestamp_us:,} µs")
                if self.op == wire.SNAPSHOT:
                    self.stop(info)
                    return
                self.rate.add(time.monotonic())
                self.frame_info = info
                if not self.rate_timer.isActive():
                    self.update_preview_status()
                    self.rate_timer.start()
        except ValueError as exc:
            self.stop(str(exc))

    def update_preview_status(self):
        fps = self.rate.fps(time.monotonic())
        rate = f"     {fps:.1f} FPS (3 s)" if fps is not None else ""
        self.status.setText(self.frame_info + rate)

    def orient(self, transform):
        # Compose on the right so flips always operate in screen coordinates.
        self.preview.transform = (QTransform() if transform is None
                                  else self.preview.transform * transform)
        self.probe.clear()
        if not self.image.isNull():
            self.draw()

    def draw(self):
        if self.image.isNull():
            self.preview.setText("Binary payload  ·  Stop preview to save")
        else:
            self.preview.show_image(self.image, self.axes.currentData())

    def toggle_movie(self):
        if self.movie:
            self.movie.finish()
            self.update_image_controls()
            return
        dialog = QFileDialog(self, "Record displayed video")
        dialog.setAcceptMode(QFileDialog.AcceptSave)
        dialog.setNameFilter("MPEG-4 video (*.mp4)")
        dialog.setDefaultSuffix("mp4")
        dialog.selectFile(time.strftime("buffer_%Y%m%d_%H%M%S.mp4"))
        if dialog.exec_() and self.record.isEnabled():
            path = Path(dialog.selectedFiles()[0])
            if path.suffix.lower() == ".mp4":
                self.start_movie(path)
            else:
                QMessageBox.warning(self, "Record video", "Select a file ending in .mp4.")
        dialog.deleteLater()

    def start_movie(self, path):
        port = self.sources.currentData()
        layout = self.preview.layout_info
        self.movie_source_size = self.image.size()
        metadata = dict(source=f"{port.name}/{port.semantic}", format=self.format,
                        width=self.image.width(), height=self.image.height(),
                        x=layout.x, y=layout.y, border=layout.margin, axes=layout.axes)
        self.movie = BufferMovie(path, metadata)
        self.movie.finished.connect(self.movie_done)
        self.movie.submit(self.preview.frame, self.stamp)
        self.movie.start()
        self.movie_boot = None
        self.check_movie_boot()
        self.update_image_controls()
        set_semantic_state(self.movie_status, "warning")
        self.movie_status.setToolTip(str(self.movie.path))
        self.movie_status.show()
        self.update_movie_status()

    def update_movie_status(self):
        movie = self.movie
        seconds = (movie.last_us - movie.first_us) // 1_000_000
        dropped = f"   ·   {movie.dropped} encoder drops" if movie.dropped else ""
        self.movie_status.setText(f"● REC  {seconds//60:02d}:{seconds%60:02d}   ·   {movie.path.name}{dropped}")

    def movie_done(self):
        movie, self.movie = self.movie, None
        if movie.error:
            text = f"Recording failed  ·  {movie.error}"
        else:
            text = f"Saved {movie.encoded:,} frames  ·  {movie.path.name}"
            if movie.dropped:
                text += f"  ·  {movie.dropped} encoder drops"
            if movie.reason:
                text += f"  ·  {movie.reason}"
        self.movie_status.setText(text)
        self.movie_status.setToolTip(str(movie.path))
        set_semantic_state(self.movie_status, "error" if movie.error else "success")
        self.update_image_controls()

    def shutdown(self):
        self.stop("Closed")
        if self.movie:
            self.movie.wait()  # Finish the MP4 trailer before Qt destroys this window.

    def save_payload(self):
        extension = "jpg" if self.format == "image/jpeg" else "bin"
        filename, _ = QFileDialog.getSaveFileName(self, "Save original payload",
                                                   "frame." + extension)
        if filename:
            try:
                Path(filename).write_bytes(self.payload)
            except OSError as exc:
                QMessageBox.warning(self, "Save failed", str(exc))
