import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import socket
import struct
import threading
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import av
from PyQt5.QtWidgets import QApplication
from PyQt5.QtTest import QTest

import buffer_protocol as wire
from ui.buffer_viewer import BufferViewer, PreviewRate, image_from_payload


def message(kind, payload=b"", stamp=0):
    return wire.HEADER.pack(b"NFB1", kind, 0, len(payload), 2, stamp) + payload


class BufferTests(unittest.TestCase):
    def test_fragmentation(self):
        raw = message(wire.FRAME, b"abc", 2**44) + message(wire.END)
        for split in range(len(raw) + 1):
            r = wire.Reader()
            frames = list(r.feed(raw[:split])) + list(r.feed(raw[split:]))
            self.assertEqual(frames[0].timestamp_us, 2**44)
            self.assertEqual(frames[0].payload, b"abc")
            self.assertEqual(frames[1].kind, wire.END)
        for invalid in (b"bad!", b"NFB1"):
            with self.assertRaises(ValueError):
                list(wire.Reader().feed(wire.HEADER.pack(invalid, 2, 0, 2**31, 0, 0)))

    def test_dimensions_and_format(self):
        payload = struct.pack("<HH12x", 3, 2) + bytes(range(6))
        image = image_from_payload("nf/gray8", payload)
        self.assertEqual(image.pixelColor(2, 1).red(), 5)
        with self.assertRaises(ValueError):
            image_from_payload("nf/gray8", payload[:-1])
        self.assertTrue(image_from_payload("custom", payload).isNull())
        with self.assertRaises(ValueError):
            wire.request(wire.LATEST, wire.Source(1, 1, 10, "t", "p", "image/jpeg"), wire.JPEG)

    def test_dialog_snapshot(self):
        app = QApplication.instance() or QApplication([])
        requests = []
        desc = wire.SOURCE_HEADER.pack(0x3015, 0, 76816) + b"Decode\0gray8\0nf/gray8\0"
        payload = struct.pack("<HH12x", 8, 8) + bytes(range(64))
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen()
            server.settimeout(4)
            def peer():
                for reply in (message(wire.SOURCE, desc) + message(wire.END),
                              message(wire.FRAME, payload, 1234)):
                    conn, _ = server.accept()
                    with conn:
                        requests.append(conn.recv(12, socket.MSG_WAITALL))
                        conn.sendall(reply)
            t = threading.Thread(target=peer, daemon=True)
            t.start()
            with patch.object(wire, "PORT", server.getsockname()[1]):
                dialog = BufferViewer("127.0.0.1")
                dialog.show()
                for step in range(2):
                    deadline = time.monotonic() + 3
                    while dialog.socket and time.monotonic() < deadline:
                        QTest.qWait(10)
                    self.assertIsNone(dialog.socket)
                    self.assertEqual(dialog.sources.count(), 1)
                    if step == 0:
                        dialog.snap.click()
                self.assertEqual(dialog.image.width(), 8)
                self.assertEqual(dialog.payload, payload)
                self.assertIn("8 × 8", dialog.status.text())
                self.assertTrue(dialog.quality.isHidden())
                self.assertTrue(dialog.save.isEnabled())
                dialog.encoding.setCurrentIndex(wire.JPEG)
                self.assertTrue(dialog.quality.isVisible())
                self.assertTrue(dialog.quality.isEnabled())
                self.assertFalse(dialog.payload)
                self.assertFalse(dialog.save.isEnabled())
                self.assertFalse(dialog.status.text())
                dialog.close()
                app.processEvents()
            t.join(1)
        self.assertEqual(requests[0], wire.request(wire.CATALOG))
        self.assertEqual(requests[1], b"NFB1\x02\x00\x15\x30\x00K\x0a\x00")


class PreviewTests(unittest.TestCase):
    def test_recent_rate_counts_gaps_and_forgets_old_bursts(self):
        rate = PreviewRate()
        self.assertIsNone(rate.fps(1))
        rate.add(1)
        self.assertIsNone(rate.fps(1.25))
        for i in range(1, 91):
            rate.add(1 + i / 30)
        self.assertEqual(rate.fps(4), 30)
        self.assertEqual(rate.fps(6), 10)
        self.assertEqual(rate.fps(7), 0)
        for i in range(1, 31):
            rate.add(7 + i / 10)
        self.assertEqual(rate.fps(10), 10)

    def wait_for(self, predicate):
        deadline = time.monotonic() + 2
        while not predicate() and time.monotonic() < deadline:
            QTest.qWait(5)
        self.assertTrue(predicate(), self.viewer.status.text())

    def setUp(self):
        from PyQt5.QtNetwork import QHostAddress, QTcpServer
        self.app = QApplication.instance() or QApplication([])
        self.server = QTcpServer()
        self.assertTrue(self.server.listen(QHostAddress.LocalHost, 0))
        self.addCleanup(self.server.close)
        port = patch.object(wire, "PORT", self.server.serverPort())
        port.start()
        self.addCleanup(port.stop)
        self.viewer = BufferViewer("127.0.0.1")
        self.viewer.boot_url.setPort(self.server.serverPort())
        self.viewer.show()
        self.addCleanup(lambda: self.viewer.close() if self.viewer is not None else None)
        self.catalog(0)
        self.wait_for(lambda: self.viewer.socket is None)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "recording.mp4"
        self.viewer.fps.setValue(27)
        self.viewer.quality.setValue(64)

    def accept(self, op, slot=0):
        self.wait_for(self.server.hasPendingConnections)
        sock = self.server.nextPendingConnection()
        self.wait_for(lambda: sock.bytesAvailable() >= wire.REQUEST.size)
        source = wire.Source(42, slot, 4096, "Decode", "gray8", "nf/gray8")
        self.assertEqual(bytes(sock.readAll()), wire.request(op, source, quality=64, fps=27))
        return sock

    def catalog(self, slot):
        sock = self.accept(wire.CATALOG)
        data = b""
        if slot is not None:
            desc = wire.SOURCE_HEADER.pack(42, slot, 4096) + b"Decode\0gray8\0nf/gray8\0"
            data = message(wire.SOURCE, desc)
        sock.write(data + message(wire.END))

    def test_disconnect_resume_same_source_after_slot_change(self):
        v = self.viewer
        v.stream.click()
        sock = self.accept(wire.LATEST)
        payload = struct.pack("<HH12x", 2, 1) + b"ab"
        sock.write(message(wire.FRAME, payload) + message(wire.FRAME, payload)[:-1])
        self.wait_for(lambda: v.payload == payload)
        sock.disconnectFromHost()
        self.wait_for(v.retry.isActive)
        self.assertFalse(v.payload)
        self.assertEqual(v.stream.text(), "Stop preview")
        self.assertFalse(v.sources.isEnabled())
        self.catalog(None)
        self.wait_for(lambda: "Source unavailable" in v.status.text())
        v.retry.start(1)
        self.catalog(3)
        sock = self.accept(wire.LATEST, 3)
        sock.write(message(wire.FRAME, payload, 1234))
        self.wait_for(lambda: v.payload == payload)
        self.assertEqual(v.frames, 1)
        self.assertEqual(v.sources.currentData().slot, 3)
        v.stream.click()
        self.assertFalse(v.retry.isActive())
        self.assertTrue(v.save.isEnabled())

    def test_stop_while_waiting(self):
        v = self.viewer
        v.stream.click()
        self.accept(wire.LATEST).write(message(wire.ERROR, b"no new frame"))
        self.wait_for(v.retry.isActive)
        v.stream.click()
        self.assertEqual(v.stream.text(), "Preview")
        self.assertFalse(v.retry.isActive())
        QTest.qWait(550)
        self.assertFalse(self.server.hasPendingConnections())

    def test_snapshot_does_not_retry(self):
        v = self.viewer
        v.snap.click()
        self.accept(wire.SNAPSHOT).write(message(wire.ERROR, b"task stopped"))
        self.wait_for(lambda: v.socket is None)
        self.assertFalse(v.retry.isActive())
        self.assertEqual(v.status.text(), "task stopped")

    def test_timeout_and_close_cancel_retry(self):
        v = self.viewer
        v.stream.click()
        self.accept(wire.LATEST)
        v.timer.start(1)
        self.wait_for(v.retry.isActive)
        v.close()
        self.viewer = None
        self.assertFalse(v.retry.isActive())
        QTest.qWait(550)
        self.assertFalse(self.server.hasPendingConnections())

    def test_protocol_error_stops_preview(self):
        v = self.viewer
        v.stream.click()
        self.accept(wire.LATEST).write(message(wire.ERROR, b"bad request"))
        self.wait_for(lambda: v.socket is None)
        self.assertFalse(v.retry.isActive())
        self.assertEqual(v.stream.text(), "Preview")

    def boot_reply(self, sequence):
        self.wait_for(self.server.hasPendingConnections)
        sock = self.server.nextPendingConnection()
        self.wait_for(sock.canReadLine)
        self.assertTrue(bytes(sock.readAll()).startswith(b"GET /api/boot/state "))
        body = json.dumps({"ok": True, "sequence": sequence}).encode()
        sock.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: "
                   + str(len(body)).encode() + b"\r\n\r\n" + body)
        sock.disconnectFromHost()

    def record(self):
        v = self.viewer
        v.stream.click()
        self.assertFalse(v.record.isEnabled())
        sock = self.accept(wire.LATEST)
        self.payload = struct.pack("<HH12x", 64, 48) + bytes(range(64)) * 48
        sock.write(message(wire.FRAME, self.payload, 5000000))
        self.wait_for(v.record.isEnabled)
        v.rotate_right.click()
        self.assertEqual(v.preview.layout_info.x, (0, 1))
        self.assertEqual(v.preview.layout_info.y, (-1, 0))
        v.flip_h.click()
        self.assertEqual(v.preview.layout_info.y, (1, 0))
        v.flip_v.click()
        self.assertEqual(v.preview.layout_info.x, (0, -1))
        v.reset.click()
        self.assertEqual(v.preview.layout_info.x, (1, 0))
        v.rotate_right.click()
        with patch("ui.buffer_viewer.QFileDialog") as dialog:
            dialog.return_value.selectedFiles.return_value = [str(self.path)]
            v.record.click()
        self.assertFalse(v.rotate_left.isEnabled())
        self.assertFalse(v.axes.isEnabled())
        self.boot_reply(9)
        self.wait_for(lambda: v.movie_boot == 9)
        return sock

    def reconnect(self, sock, boot):
        v = self.viewer
        sock.disconnectFromHost()
        self.wait_for(v.retry.isActive)
        self.assertFalse(v.payload)
        self.assertTrue(v.record.isEnabled())
        v.retry.start(1)
        self.catalog(3)
        self.boot_reply(boot)
        return self.accept(wire.LATEST, 3)

    def test_record_across_reconnect_with_duplicate_preserves_gap_and_payload(self):
        v = self.viewer
        sock = self.reconnect(self.record(), 9)
        sock.write(message(wire.FRAME, self.payload, 5000000)
                   + message(wire.FRAME, self.payload, 5723456))
        self.wait_for(lambda: v.frames == 2)
        v.record.click()
        self.wait_for(lambda: v.movie is None)
        self.assertTrue(v.rotate_left.isEnabled())
        self.assertIsNotNone(v.subscription)
        with av.open(str(self.path)) as video:
            meta = json.loads(video.metadata["comment"])
            self.assertEqual((meta["x"], meta["y"]), ([0, 1], [-1, 0]))
            self.assertEqual((meta["width"], meta["height"]), (64, 48))
            frames = list(video.decode(video=0))
            self.assertEqual([round(f.time * 1e6) for f in frames], [0, 723456])
            frame = frames[0].to_ndarray(format="rgb24")
            self.assertEqual(frame.shape, (92, 76, 3))
            # A source horizontal gradient now increases downwards.
            self.assertGreater(int(frame[70, 30, 0])-int(frame[20, 30, 0]), 35)
            self.assertGreater(int(frame[17, 69, 0]), 150)  # red X arrow
        v.stream.click()
        raw = self.path.with_suffix(".bin")
        with patch("ui.buffer_viewer.QFileDialog.getSaveFileName", return_value=(str(raw), "")):
            v.save.click()
        self.assertEqual(raw.read_bytes(), self.payload)

    def test_reboot_ends_movie_even_if_timestamp_caught_up(self):
        v = self.viewer
        sock = self.reconnect(self.record(), 10)
        sock.write(message(wire.FRAME, self.payload, 6000000))
        self.wait_for(lambda: v.movie is None and v.payload)
        self.assertIn("Board restarted", v.movie_status.text())
        self.assertTrue(v.record.isEnabled())
        with av.open(str(self.path)) as video:
            self.assertEqual(len(list(video.decode(video=0))), 1)

    def test_size_change_even_with_same_padded_size_ends_movie(self):
        v = self.viewer
        sock = self.record()
        changed = struct.pack("<HH12x", 63, 48) + bytes(63*48)
        sock.write(message(wire.FRAME, changed, 5100000))
        self.wait_for(lambda: v.movie is None)
        self.assertIn("resolution changed", v.movie_status.text())
        self.assertEqual(v.payload, changed)

    def test_closing_dialog_finalizes_recording_while_waiting(self):
        sock = self.record()
        sock.disconnectFromHost()
        self.wait_for(self.viewer.retry.isActive)
        self.viewer.close()
        self.viewer = None
        with av.open(str(self.path)) as video:
            self.assertEqual(len(list(video.decode(video=0))), 1)

    def test_stop_during_boot_check_does_not_restart_stream(self):
        v = self.viewer
        sock = self.record()
        sock.disconnectFromHost()
        self.wait_for(v.retry.isActive)
        v.retry.start(1)
        self.catalog(3)
        self.wait_for(self.server.hasPendingConnections)
        v.stream.click()
        self.boot_reply(9)
        self.wait_for(lambda: v.movie is None)
        QTest.qWait(80)
        self.assertIsNone(v.subscription)
        self.assertIsNone(v.socket)
        self.assertFalse(self.server.hasPendingConnections())

    def test_cancel_record_dialog_writes_nothing(self):
        v = self.viewer
        v.stream.click()
        sock = self.accept(wire.LATEST)
        sock.write(message(wire.FRAME, struct.pack("<HH12x", 3, 1) + b"abc", 123))
        self.wait_for(v.record.isEnabled)
        with patch("ui.buffer_viewer.QFileDialog") as dialog:
            dialog.return_value.exec_.return_value = 0
            v.record.click()
        self.assertIsNone(v.movie)
        self.assertFalse(self.server.hasPendingConnections())
        self.assertEqual(list(self.path.parent.iterdir()), [])
