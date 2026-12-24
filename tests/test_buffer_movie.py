"""Exercise the actual Qt pixel transforms and source-timed video writer."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import av
import numpy as np
from PyQt5.QtCore import QPoint, QSize
from PyQt5.QtGui import QColor, QImage, QTransform
from PyQt5.QtWidgets import QApplication

from buffer_movie import BufferMovie
from ui.buffer_image import ImageLayout, ImagePreview


def numbered_image():
    return QImage(bytes(range(12)), 4, 3, 4, QImage.Format_Grayscale8).copy()


class ImageLayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_all_eight_views_and_inverse(self):
        source = numbered_image()
        for turns in range(4):
            for flip in (False, True):
                transform = QTransform().rotate(90 * turns)
                expected = np.rot90(np.arange(12).reshape(3, 4), -turns)
                if flip:
                    transform *= QTransform().scale(-1, 1)
                    expected = np.fliplr(expected)
                layout = ImageLayout(source.size(), transform, 2)
                rendered = layout.render(source)
                m = layout.margin
                self.assertIsNone(layout.source_at(m-1, m))
                self.assertIsNone(layout.source_at(m + expected.shape[1], m))
                self.assertEqual(layout.view, QSize(*expected.shape[::-1]))
                for (v, u), index in np.ndenumerate(expected):
                    self.assertEqual(rendered.pixelColor(m+u, m+v).red(), index)
                    self.assertEqual(layout.source_at(m+u, m+v), (index % 4, index // 4))
                y, x = np.argwhere(expected == 0)[0]
                self.assertEqual(expected[y+layout.x[1], x+layout.x[0]], 1)
                self.assertEqual(expected[y+layout.y[1], x+layout.y[0]], 4)

    def test_scaled_pointer_skips_letterbox_and_padding(self):
        viewer = ImagePreview()
        viewer.resize(600, 400)
        viewer.transform = QTransform().rotate(90)
        viewer.show_image(numbered_image(), 0)
        self.assertEqual(viewer.frame.size(), QSize(4, 4))
        self.assertIn("Source (0, 0)", viewer.inspect(QPoint(350, 50)))
        self.assertIn("Index 11", viewer.inspect(QPoint(150, 350)))
        self.assertEqual(viewer.inspect(QPoint(450, 50)), "")
        self.assertEqual(viewer.inspect(QPoint(50, 50)), "")

    def test_marker_tracks_source_and_leaves_pixels_intact(self):
        source = QImage(120, 80, QImage.Format_RGB32)
        source.fill(QColor("white"))
        for angle in (0, 90, 180, 270):
            for axes in (0, 1, 2):
                t = QTransform().rotate(angle)
                layout = ImageLayout(source.size(), t, axes)
                frame = layout.render(source)
                m = layout.margin
                self.assertEqual(frame.pixelColor(m, m), QColor("white"))
                if not axes:
                    self.assertEqual(frame.size(), layout.view)
                    continue
                ox, oy = layout.transform.map(0, 0)
                origin = (ox + (m*3//2 if ox else m//2), oy + (m*3//2 if oy else m//2))
                def along(axis):
                    return frame.pixelColor(origin[0]+10*axis[0], origin[1]+10*axis[1])
                self.assertGreater(along(layout.x).red(), 200)
                self.assertEqual(along(layout.y).green() > 170, axes == 2)


class MovieTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "video.mp4"
        self.movie = BufferMovie(self.path, {"source": "Camera/mjpeg"})
        self.image = QImage(64, 48, QImage.Format_RGBA8888)
        self.image.fill(QColor("red"))

    def write(self):
        self.movie.start()
        self.movie.finish()
        self.assertTrue(self.movie.wait(5000))

    def test_video_timestamps_and_reset(self):
        start = 2**44
        for dt in [0, 30000, 30000, 652345, 700010, -1, 800000]:
            self.movie.submit(self.image, start+dt)
        self.write()
        self.assertFalse(self.movie.error, self.movie.error)
        self.assertIn("reset", self.movie.reason)
        with av.open(str(self.path)) as video:
            self.assertEqual(json.loads(video.metadata["comment"])["first_us"], start)
            frames = list(video.decode(video=0))
            self.assertEqual([round(f.time*1e6) for f in frames], [0, 30000, 652345, 700010])
            self.assertGreater(frames[0].to_ndarray(format="rgb24")[0, 0, 0], 240)

    def test_backlog_is_bounded(self):
        for index in range(30):
            self.movie.submit(self.image, index*33000)
        self.assertEqual(self.movie.pending.qsize(), self.movie.pending.maxsize)
        self.assertGreater(self.movie.dropped, 0)
        self.write()
        self.assertEqual(self.movie.encoded + self.movie.dropped, 30)

    def test_destination_error_leaves_no_partial_video(self):
        self.path.mkdir()
        self.movie.submit(self.image, 10000)
        self.write()
        self.assertTrue(self.movie.error)
        self.assertTrue(self.path.is_dir())
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
