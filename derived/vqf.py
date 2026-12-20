"""Bidirectional VQF on recorded physical channels, isolated by clock session."""
import numpy as np


def euler_xyz(quat):
    """Roll, pitch and yaw in radians from scalar-first body-to-world quaternions."""
    w, x, y, z = np.asarray(quat).T
    return np.column_stack((
        np.arctan2(2*(w*x+y*z), 1-2*(x*x+y*y)),
        np.arcsin(np.clip(2*(w*y-z*x), -1., 1.)),
        np.arctan2(2*(w*z+x*y), 1-2*(y*y+z*z)),
    ))


def _scale(channels, kind, explicit):
    if explicit is not None:
        return float(explicit)
    units = {c.unit.strip().lower().replace('²', '^2') for c in channels}
    factors = {
        'gyro': {'rad/s': 1., 'rads': 1., 'dps': np.pi/180, 'deg/s': np.pi/180, '°/s': np.pi/180},
        'acc': {'g': 9.80665, 'm/s^2': 1., 'm/s2': 1.},
        'mag': {'ut': 1., 'µt': 1., 'μt': 1., 'mt': 1000., 't': 1e6},
    }[kind]
    if not units.issubset(factors) or len({factors[u] for u in units}) != 1:
        raise ValueError(f'Check {kind} XYZ units ({", ".join(sorted(units)) or "missing"})')
    return factors[next(iter(units))]


def _runs(channel):
    """Index original clock runs before any timestamp search, including resets."""
    t, sid = channel.time, channel.sessions
    cuts = np.flatnonzero((sid[1:] != sid[:-1]) | (np.diff(t) < 0)) + 1
    counts = {}
    runs = {}
    for ids in np.split(np.arange(len(t)), cuts):
        if not len(ids):
            continue
        session = int(sid[ids[0]])
        n = counts.get(session, 0)
        counts[session] = n + 1
        runs[session, n] = ids[np.isfinite(t[ids])]
    return runs


def _match(channel, ids, t, tolerance):
    """Nearest sample on the same clock run. Never interpolate across a gap."""
    times = channel.time[ids]
    right = np.searchsorted(times, t)
    left = np.maximum(right - 1, 0)
    right = np.minimum(right, len(times) - 1)
    idx = np.where(abs(times[left] - t) <= abs(times[right] - t), left, right)
    return np.where(abs(times[idx] - t) <= tolerance, channel.values[ids[idx]], np.nan)


def offline_vqf(recording, gyro_names, acc_names, mag_names=None, *, max_match_gap_s=.002,
                min_block_samples=32, params=None, gyro_scale=None, acc_scale=None,
                mag_scale=None, mag_match_gap_s=None):
    import vqf

    groups = [gyro_names, acc_names] + ([mag_names] if mag_names else [])
    names = [name for group in groups for name in group]
    if any(len(g) != 3 for g in groups) or len(set(names)) != len(names):
        raise ValueError('VQF needs distinct XYZ channels for each sensor')
    channels = [recording.channels[n] for n in names]
    if len({c.domain for c in channels}) != 1:
        raise ValueError('VQF inputs use different clock domains')
    gyro = _scale(channels[:3], 'gyro', gyro_scale)
    acc = _scale(channels[3:6], 'acc', acc_scale)
    mag = _scale(channels[6:], 'mag', mag_scale) if mag_names else None
    if mag_match_gap_s is None:
        mag_match_gap_s = max_match_gap_s
    runs = [_runs(c) for c in channels]
    parts, blocks, periods = [], [], []
    count = 0
    for key, ids in runs[0].items():
        if len(ids) < min_block_samples or any(not len(r.get(key, ())) for r in runs):
            continue
        t = channels[0].time[ids]
        delta = np.diff(t)
        if not np.any(delta > 0):
            continue
        typical = float(np.median(delta[delta > 0]))
        # IMU axes must belong to this sample, not a previous IMU sample.
        axes = [channels[0].values[ids]]
        for i, c in enumerate(channels[1:], 1):
            tolerance = mag_match_gap_s if i >= 6 else min(max_match_gap_s, typical * .5)
            axes.append(_match(c, runs[i][key], t, tolerance))
        samples = np.column_stack(axes)
        valid = np.isfinite(samples).all(axis=1)
        cuts = np.flatnonzero((delta <= 0) | (delta > 1.5*typical) |
                              (np.diff(ids) != 1) | ~valid[:-1] | ~valid[1:]) + 1
        for idx in np.split(np.arange(len(t)), cuts):
            if len(idx) < min_block_samples or not valid[idx[0]]:
                continue
            dt = float(np.median(np.diff(t[idx])))
            values = samples[idx]
            m = np.ascontiguousarray(values[:, 6:] * mag) if mag_names else None
            result = vqf.offlineVQF(np.ascontiguousarray(values[:, :3] * gyro),
                                    np.ascontiguousarray(values[:, 3:6] * acc), m, dt, params)
            q = result['quat9D' if mag_names else 'quat6D']
            parts.append(dict(result, time_s=t[idx], session=np.full(len(idx), key[0]),
                              euler_xyz=euler_xyz(q), block=np.full(len(idx), len(blocks))))
            blocks.append((count, count + len(idx)))
            periods.append(dt)
            count += len(idx)
    if not parts:
        raise ValueError(f'No contiguous VQF block has {min_block_samples} aligned samples. '
                         'Check timestamps and magnetometer coverage for 9D.')
    fields = {k: np.concatenate([p[k] for p in parts]) for k in parts[0]}
    return dict(fields, Ts=float(np.median(periods)), block_periods_s=periods,
                blocks=np.asarray(blocks), sample_count=count, mode='offline_acausal_bidirectional',
                future_samples_used=True, magnetometer_used=bool(mag_names),
                gyro_channels=list(gyro_names), acc_channels=list(acc_names),
                mag_channels=list(mag_names or []), gyro_scale=gyro, acc_scale=acc,
                mag_scale=mag, max_match_gap_s=max_match_gap_s, mag_match_gap_s=mag_match_gap_s,
                min_block_samples=min_block_samples)
