"""NFB1 frames use a dedicated TCP connection, independent of NFv4 telemetry."""
from dataclasses import dataclass
from struct import Struct


PORT = 8091
CATALOG, LATEST, SNAPSHOT = range(3)
END, SOURCE, FRAME, ERROR = range(4)
IDENTITY, JPEG = range(2)
REQUEST = Struct("<4sBBHBBH")
HEADER = Struct("<4sBB2xIIQ")
SOURCE_HEADER = Struct("<HBxI")
MAX_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True)
class Source:
    task: int
    slot: int
    capacity: int
    name: str
    semantic: str
    format: str

    @classmethod
    def parse(cls, data):
        if len(data) < SOURCE_HEADER.size:
            raise ValueError("Incomplete source")
        values = SOURCE_HEADER.unpack_from(data)
        labels = data[SOURCE_HEADER.size:].decode("utf-8").split("\0")
        if len(labels) != 4 or labels[-1] or not all(labels[:3]):
            raise ValueError("Invalid source description")
        return cls(*values, *labels[:3])


def request(operation, source=None, encoding=IDENTITY, quality=75, fps=0):
    if operation == CATALOG:
        return REQUEST.pack(b"NFB1", CATALOG, 0, 0, 0, 0, 0)
    if operation not in (LATEST, SNAPSHOT) or not source:
        raise ValueError("Select a source")
    if encoding not in (IDENTITY, JPEG) or (encoding == JPEG and source.format != "nf/gray8"):
        raise ValueError("JPEG encoding requires nf/gray8")
    return REQUEST.pack(b"NFB1", operation, encoding, source.task, source.slot, quality, fps)


@dataclass(frozen=True)
class Message:
    kind: int
    encoding: int
    sequence: int
    timestamp_us: int
    payload: bytes


class Reader:
    def __init__(self):
        self.pending = bytearray()

    def feed(self, data):
        self.pending.extend(data)
        while len(self.pending) >= HEADER.size:
            magic, kind, encoding, length, seq, stamp = HEADER.unpack_from(self.pending)
            if (magic != b"NFB1" or kind > ERROR or encoding > JPEG or
                    length > MAX_BYTES or (kind == END) != (length == 0)):
                raise ValueError("Invalid NFB1 frame")
            end = HEADER.size + length
            if len(self.pending) < end:
                return
            payload = bytes(self.pending[HEADER.size:end])
            del self.pending[:end]
            yield Message(kind, encoding, seq, stamp, payload)
