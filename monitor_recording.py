"""Physical-channel snapshots shared by Derived and Analysis."""
from dataclasses import dataclass, field
import hashlib

import numpy as np


@dataclass
class Channel:
    name: str
    time: np.ndarray  # seconds on the explicit dataset time base
    values: np.ndarray
    sessions: np.ndarray = field(default_factory=lambda: np.array([], dtype=int))
    unit: str = ''
    domain: str = 'recording'
    metadata: dict = field(default_factory=dict)

    def __post_init__(self):
        self.time = np.asarray(self.time, dtype=float).copy()
        self.values = np.asarray(self.values, dtype=float).copy()
        if not len(self.sessions):
            self.sessions = np.ones(len(self.time), dtype=int)
        else:
            self.sessions = np.asarray(self.sessions, dtype=int).copy()
        if not (len(self.time) == len(self.values) == len(self.sessions)):
            raise ValueError('Channel arrays differ in length: ' + self.name)


@dataclass
class Recording:
    label: str
    channels: dict
    metadata: dict = field(default_factory=dict)
    source: str = ''
    source_hash: str = ''


def recording_from_series(label, series, metadata=None, source='', source_hash=''):
    """Monitor uses ms. Convert all aligned timestamps using one shared origin.

    A channel with any unmapped timestamp uses its *complete* native time axis;
    never mix mapped and native values into one trajectory.
    """
    metadata = dict(metadata or {})
    origin = float(metadata.get('time_origin_unix_us', 0) or 0) / 1e6
    if not origin:
        finite = [np.asarray(d.get('timestamps', []), float) for d in series.values()]
        finite = [a[np.isfinite(a)] for a in finite if len(a)]
        finite = [a for a in finite if len(a)]
        origin = min(a.min() for a in finite)/1000 if finite else 0.
    channels = {}
    for name, d in series.items():
        aligned = np.asarray(d.get('timestamps', []), float)/1000-origin
        raw = np.asarray(d.get('raw_timestamps', []), float)/1000
        unmapped = bool(d.get('unmapped_sessions', ()))
        use_raw = len(raw) == len(aligned) and unmapped
        time = raw if use_raw else aligned
        domain = ('native:' + d.get('clock_domain', 'unknown')) if use_raw else 'aligned'
        cm = {k: v for k, v in d.items() if k not in ['timestamps', 'values', 'raw_timestamps', 'sessions']}
        cm['time_basis'] = 'native source seconds (unmapped)' if use_raw else 'aligned seconds minus recording origin'
        channels[name] = Channel(name, time, d['values'], d.get('sessions', []), d.get('unit', ''), domain, cm)
    metadata['analysis_time_origin_s'] = origin
    if not source_hash:
        fingerprint=hashlib.sha256()
        for name,c in sorted(channels.items()):
            fingerprint.update(name.encode())
            for values in [c.time,c.values,c.sessions]:fingerprint.update(values.tobytes())
        source_hash=fingerprint.hexdigest()
    return Recording(label, channels, metadata, source, source_hash)
