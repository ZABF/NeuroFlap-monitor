import os
import socket
import struct
import threading
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt5.QtWidgets import QApplication
from PyQt5.QtTest import QTest

import buffer_protocol as wire
from ui.buffer_viewer import BufferViewer, image_from_payload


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
