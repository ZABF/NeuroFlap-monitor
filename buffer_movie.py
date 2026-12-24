"""Silent, source-timed MP4 recording of displayed Buffer frames."""
import json
import os
from fractions import Fraction
from pathlib import Path
from queue import Empty, Full, Queue
from tempfile import TemporaryDirectory
from threading import Event

import numpy as np
from PyQt5.QtCore import QThread


TIME_BASE = Fraction(1, 1_000_000)


class BufferMovie(QThread):
    """Only the worker touches the encoder. Preview never waits for queue space."""

    def __init__(self, path, metadata):
        super().__init__()
        self.path = Path(path)
        self.metadata = metadata
        self.pending = Queue(maxsize=8)
        self.closing = Event()
        self.first_us = None
        self.last_us = None
        self.dropped = 0
        self.encoded = 0
        self.error = ""
        self.reason = ""

    def submit(self, image, stamp):
        if self.closing.is_set():
            return
        if self.first_us is None:
            self.first_us = stamp
            self.size = image.size()
        elif image.size() != self.size:
            self.finish("Image size changed")
            return
        elif stamp < self.last_us:
            self.finish("Source clock reset")
            return
        elif stamp == self.last_us:
            return  # A resubscription can repeat the previous frame.
        try:
            self.pending.put_nowait((image, stamp - self.first_us))
            self.last_us = stamp
        except Full:
            self.dropped += 1

    def finish(self, reason=""):
        if not self.closing.is_set():
            self.reason = reason
            self.closing.set()

    def run(self):
        try:
            # A failed encode must leave an existing destination untouched.
            with TemporaryDirectory(dir=self.path.parent) as folder:
                temp = Path(folder) / "video.mp4"
                self._encode(temp)
                os.replace(temp, self.path)
        except ImportError:
            self.error = "Install PyAV from requirements.txt to record video"
        except Exception as exc:
            self.error = str(exc) or type(exc).__name__
        finally:
            self.closing.set()

    def _encode(self, temp):
        # The rest of Monitor also works on installations without the codec.
        import av
        with av.open(str(temp), "w", format="mp4") as movie:
            movie.metadata["comment"] = json.dumps(dict(self.metadata, first_us=self.first_us))
            # Nominal rate only. Per-frame PTS preserve unequal capture intervals.
            stream = movie.add_stream("libx264", rate=30)
            stream.width, stream.height = self.size.width(), self.size.height()
            stream.pix_fmt = "yuv420p"
            stream.time_base = stream.codec_context.time_base = TIME_BASE
            stream.options = {"preset": "veryfast", "crf": "16", "tune": "zerolatency"}
            while not self.closing.is_set() or not self.pending.empty():
                try:
                    image, pts = self.pending.get(timeout=.05)
                except Empty:
                    continue
                # ImageLayout always supplies tightly packed RGBA8888.
                bits = image.constBits()
                bits.setsize(image.sizeInBytes())
                pixels = np.frombuffer(bits, np.uint8).reshape(image.height(), image.width(), 4)
                frame = av.VideoFrame.from_ndarray(pixels, format="rgba")
                frame.pts, frame.time_base = pts, TIME_BASE
                movie.mux(stream.encode(frame))
                self.encoded += 1
            movie.mux(stream.encode())
