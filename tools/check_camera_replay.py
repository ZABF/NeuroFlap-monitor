"""Read-only Camera Replay (Mode 24) test. Never writes image payloads to disk."""
import argparse
from io import BytesIO
from pathlib import Path
import socket
import struct
import sys
import time

from PIL import Image, ImageChops, ImageStat

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import buffer_protocol as wire


def receive(host, command, count=1):
    result = []
    reader = wire.Reader()
    with socket.create_connection((host, wire.PORT), timeout=6) as sock:
        sock.sendall(command)
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                raise RuntimeError("Unexpected EOF")
            for msg in reader.feed(chunk):
                if msg.kind == wire.ERROR:
                    raise RuntimeError(msg.payload.decode())
                if msg.kind == wire.END:
                    return result
                result.append((time.monotonic(), msg))
                if len(result) == count:
                    return result


def sources(host):
    entries = receive(host, wire.request(wire.CATALOG), count=None)
    ports = [wire.Source.parse(m.payload) for _, m in entries]
    for port in ports:
        print(port)
    return (next(p for p in ports if p.name == "CameraTask"),
            next(p for p in ports if p.name == "JpegDecodeTask"))


def stream(host, port, encoding, fps, count):
    samples = receive(host, wire.request(wire.LATEST, port, encoding, fps=fps), count)
    frames = [msg for _, msg in samples]
    assert all(m.kind == wire.FRAME and m.encoding == encoding and
               m.timestamp_us > 0 and m.sequence > 0 for m in frames)
    assert all(a.timestamp_us < b.timestamp_us and a.sequence < b.sequence
               for a, b in zip(frames, frames[1:]))
    elapsed = samples[-1][0] - samples[0][0]
    rate = (len(samples) - 1) / elapsed
    sample_rate = (len(samples)-1)*1e6/(frames[-1].timestamp_us-frames[0].timestamp_us)
    print(port.semantic, "JPEG" if encoding else "identity", len(frames),
          f"frames, {sample_rate:.2f} sample FPS, {rate:.2f} arrival FPS, {len(frames[0].payload)} bytes,",
          f"source seq {frames[0].sequence}..{frames[-1].sequence}", flush=True)
    return frames


def check(host):
    camera, gray = sources(host)
    assert camera.format == "image/jpeg" and gray.format == "nf/gray8"
    def snap(port, encoding=wire.IDENTITY):
        return receive(host, wire.request(wire.SNAPSHOT, port, encoding))[0][1]
    jpeg = snap(camera)
    raw = snap(gray)
    encoded = snap(gray, wire.JPEG)
    dims = struct.unpack_from("<HH", raw.payload)
    assert dims == (320, 240) and len(raw.payload) == 16 + dims[0]*dims[1]
    ref = Image.open(BytesIO(jpeg.payload)).convert("L")
    pixels = Image.frombytes("L", dims, raw.payload[16:])
    compressed = Image.open(BytesIO(encoded.payload))
    assert ref.size == dims == compressed.size and compressed.mode == "L"
    for image in [ref, compressed]:
        error = ImageStat.Stat(ImageChops.difference(pixels, image)).mean[0]
        print("Mean absolute luma error:", round(error, 3))
        assert error < 8
    assert all(m.payload == jpeg.payload for m in stream(host, camera, 0, 0, 40))
    assert all(m.payload == raw.payload for m in stream(host, gray, 0, 5, 10))
    limited = stream(host, gray, 1, 10, 25)
    assert limited[-1].timestamp_us - limited[0].timestamp_us > 2200000
    assert all(m.payload == encoded.payload for m in limited)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host")
    check(parser.parse_args().host)
