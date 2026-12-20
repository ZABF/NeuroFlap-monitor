"""Offline Derived calls. Each physical input group produces several scalar curves."""
from dataclasses import dataclass

import numpy as np


SERVO = {
    "servo_angle": "angle_deg",
    "servo_velocity": "velocity_deg_s",
    "servo_acceleration": "acceleration_deg_s2",
}
VQF = {
    **{f"vqf_{axis}": ("euler_xyz", i) for i, axis in enumerate(("roll", "pitch", "yaw"))},
    **{f"vqf_bias_{axis}": ("bias", i) for i, axis in enumerate("xyz")},
    **{f"vqf_q{axis}": ("quat", i) for i, axis in enumerate("wxyz")},
    "vqf_rest": ("restDetected", None),
}
FUNCTIONS = set(SERVO) | set(VQF)


@dataclass(frozen=True)
class Request:
    names: tuple
    parameters: tuple = ()

    @property
    def servo(self):
        return len(self.names) == 1

    @property
    def label(self):
        return self.names[0] if self.servo else f"VQF {len(self.names)}D · {self.names[0]}"


def request_for(node):
    name, args = node[1].lower(), node[2]
    if name in SERVO:
        if len(args) not in (1, 4) or args[0][0] != "ref" or any(a[0] != "num" for a in args[1:]):
            raise ValueError(f"{name}() expects [angle] and optional gap_ms, smoothing_ms, rate_hz")
        options = tuple(a[1] for a in args[1:]) or (60., 12., 100.)
        gap, smooth, rate = options
        if not (1 <= gap <= 65 and 1 <= smooth <= 100 and 1 <= rate <= 1000):
            raise ValueError("Use 1–65 ms gap, 1–100 ms smoothing and 1–1000 Hz")
        return Request((args[0][1],), options)
    options = (10. if len(args) == 9 else 2., 32)
    if len(args) in (8, 11) and all(arg[0] == "num" for arg in args[-2:]):
        gap, size = (arg[1] for arg in args[-2:])
        if not (0 <= gap <= 10000 and 8 <= size <= 100000 and size == int(size)):
            raise ValueError("Use a match tolerance in ms and an integer block size of at least 8")
        options = (gap, int(size))
        args = args[:-2]
    if len(args) not in (6, 9) or any(a[0] != "ref" for a in args):
        raise ValueError(f"{name}() expects gyro XYZ, accel XYZ and optional mag XYZ references")
    inputs = tuple(a[1] for a in args)
    if len(set(inputs)) != len(inputs):
        raise ValueError("Use a distinct physical channel for each VQF axis")
    return Request(inputs, options)


def requests_in(node):
    if not node:
        return
    if node[0] == "call":
        if node[1].lower() in FUNCTIONS:
            yield request_for(node)
        else:
            for arg in node[2]:
                yield from requests_in(arg)
    elif node[0] in ("unary", "bin"):
        for arg in node[2:]:
            yield from requests_in(arg)


@dataclass
class Result:
    timestamps: np.ndarray
    columns: dict
    blocks: np.ndarray
    sessions: np.ndarray

    def between(self, name, start, end):
        ts = self.timestamps
        lo = 0 if start is None else max(0, ts.searchsorted(start) - 2)
        hi = len(ts) if end is None else ts.searchsorted(end, side="right") + 2
        block = self.blocks[lo:hi]
        t, v = ts[lo:hi], self.columns[name][lo:hi]
        gaps = np.flatnonzero(np.diff(block)) + 1
        if len(gaps):
            # Preserve disconnects in the main plot and reset unwrap across gaps.
            t = np.insert(t, gaps, (t[gaps-1] + t[gaps]) * .5)
            v = np.insert(v, gaps, np.nan)
        return t.tolist(), v.tolist()

    def export(self, path):
        names = ["timestamp_ms", "session", "block", *self.columns]
        data = np.column_stack([self.timestamps, self.sessions, self.blocks, *self.columns.values()])
        np.savetxt(path, data, delimiter=",", header=",".join(names), comments="", fmt="%.17g")


def calculate(request, recording, fits):
    names = request.names
    channels = [recording.channels[n] for n in names]
    native = any(c.domain.startswith("native:") for c in channels)
    if native and not recording.metadata.get("device_time_replay"):
        raise ValueError("Align device clocks before plotting offline curves")
    if request.servo:
        gap, smoothing, rate = request.parameters
        data = fits.get(channels[0], maximum_support_gap_s=gap/1000,
                        smoothing_time_s=smoothing/1000, sample_rate_hz=rate)
        columns = {name: data[key] for name, key in SERVO.items()}
    else:
        from .vqf import offline_vqf
        data = offline_vqf(recording, names[:3], names[3:6], names[6:] or None,
                           max_match_gap_s=(.002 if len(names) == 9 else request.parameters[0]/1000),
                           mag_match_gap_s=request.parameters[0]/1000,
                           min_block_samples=request.parameters[1])
        data["quat"] = data["quat9D" if len(names) == 9 else "quat6D"]
        data["euler_xyz"] = np.rad2deg(data["euler_xyz"])
        columns = {name: data[k][:, i] if i is not None else data[k].astype(float)
                   for name, (k, i) in VQF.items()}
    origin = 0. if native else recording.metadata.get("analysis_time_origin_s", 0.)
    t = (data["time_s"] + origin) * 1000.
    if np.any(np.diff(t) < 0):
        raise ValueError("Overlapping device sessions need an aligned plot clock")
    return Result(t, columns, data["block"], data["session"])
