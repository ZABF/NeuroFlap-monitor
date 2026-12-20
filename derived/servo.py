"""Offline measured servo angle fitting, independent of commands and NN models.

The vendored servo_trajectory recipe comes from NeuroFlap_Modeling's
workbench/preprocessing/_core/steps/servo_trajectory.py. See docs/Offline_Analysis.md.
"""
from dataclasses import asdict

import numpy as np


def _native(time, values, agreement):
    unique, starts, counts = np.unique(time, return_index=True, return_counts=True)
    raw = np.full(len(unique), np.nan)
    conflict = np.zeros(len(unique), bool)
    for i, (start, count) in enumerate(zip(starts, counts)):
        group = values[start:start + count]
        if np.isfinite(group).all() and np.ptp(group) <= agreement:
            raw[i] = group.mean()
        else:
            conflict[i] = count > 1
    return dict(time=unique, raw=raw, conflict=conflict, duplicate_count=counts - 1)


def fit_servo_angle(channel, *, input_unit='auto', sample_rate_hz=100.,
                    maximum_support_gap_s=.06, smoothing_time_s=.012):
    """Fit native measurements; split at sessions, invalid clocks and reversals.

    Angles/derivatives are returned in degrees, deg/s, deg/s². Sampling is only
    for viewing/export: fitting uses native timestamps. Output blocks never
    extrapolate. A spline is a same-source estimate, not independent ground truth.
    """
    from .servo_trajectory import Config, detect, fit
    if not np.isfinite(sample_rate_hz) or not 1 <= sample_rate_hz <= 1000:
        raise ValueError('Output sample rate must be between 1 and 1000 Hz')
    if not np.isfinite([maximum_support_gap_s, smoothing_time_s]).all():
        raise ValueError('Servo fitting parameters must be finite')
    cfg = Config(maximum_support_gap_s=maximum_support_gap_s, smoothing_time_s=smoothing_time_s)
    unit = (channel.unit if input_unit == 'auto' else input_unit).strip().lower()
    if unit in ('deg', 'degree', 'degrees', '°'):
        scale = 1.
    elif unit in ('rad', 'radian', 'radians'):
        scale = 180 / np.pi
    elif unit == '' and input_unit == 'auto' and channel.name in (
            'PwmServoTask.output.left_deg', 'PwmServoTask.output.right_deg'):
        scale = 1.
    else:
        raise ValueError('请选择角度单位 deg 或 rad；输入必须是实测舵角，不是命令或角速度。')
    t, y, sessions = channel.time, channel.values * scale, channel.sessions
    # Input order matters: sorting an entire capture can mix two clock epochs.
    groups, current = [], []
    for i in range(len(t)):
        if not np.isfinite(t[i]):
            if current: groups.append(current)
            current = []
            continue
        if current and (sessions[i] != sessions[current[-1]] or t[i] < t[current[-1]]):
            groups.append(current)
            current = []
        current.append(i)
    if current: groups.append(current)
    native_results, blocks, decisions, repairs = [], [], [], []
    sampled = {key: [] for key in ('time_s', 'angle_deg', 'velocity_deg_s',
               'acceleration_deg_s2', 'session', 'run', 'block', 'sample_kind')}
    spline_arrays = {}
    for run, ids in enumerate(groups):
        sid = int(sessions[ids[0]])
        native = _native(t[ids], y[ids], cfg.duplicate_agreement_deg)
        detected = detect(native, cfg)
        model = fit(detected, cfg)
        values = model.evaluate(native['time'])
        native_results.append(dict(**detected, session=sid, run=run,
            fitted_angle_deg=values[0], fitted_velocity_deg_s=values[1], fitted_acceleration_deg_s2=values[2]))
        decisions.extend(dict(**d, session=sid, run=run) for d in model.support_decisions)
        repairs.extend(dict(**d, session=sid, run=run) for d in model.repaired_intervals)
        dt = np.diff(native['time'])
        regular = dt[(dt >= cfg.short_interval_s) & (dt <= cfg.maximum_detection_gap_s)]
        cadence = float(np.median(regular)) if len(regular) else cfg.maximum_support_gap_s
        for start, end, spline in model.blocks:
            block = len(blocks)
            prefix = f'block{block}'
            spline_arrays[prefix + '_knots'] = spline.t
            spline_arrays[prefix + '_coefficients'] = spline.c
            blocks.append(dict(start_s=start, end_s=end, session=sid, run=run, degree=spline.k, prefix=prefix))
            q = np.arange(start, end, 1 / sample_rate_hz)
            q = np.r_[q[q < end - 1e-9], end]
            good = np.flatnonzero(~detected['rejected'] & (native['time'] >= start) & (native['time'] <= end))
            gt = native['time'][good]
            j = np.clip(np.searchsorted(gt, q), 1, len(gt) - 1)
            left, right = good[j - 1], good[j]
            exact = np.minimum(abs(q - gt[j-1]), abs(q - gt[j])) < 1e-9
            repair = (~exact) & ((right - left > 1) | (gt[j] - gt[j-1] > 1.5 * cadence))
            # 0: accepted native timestamp, 1: ordinary interpolation, 2: repaired support.
            kind = np.where(exact, 0, np.where(repair, 2, 1))
            for key, value in [('time_s', q), ('angle_deg', spline(q)),
                    ('velocity_deg_s', spline(q, 1)), ('acceleration_deg_s2', spline(q, 2)),
                    ('session', np.full(len(q), sid)), ('run', np.full(len(q), run)),
                    ('block', np.full(len(q), block)), ('sample_kind', kind)]:
                sampled[key].append(value)
    if not blocks:
        raise ValueError('没有至少包含6个合格测量点的连续舵角片段。请检查通道、单位和数据质量。')
    result = {key: np.concatenate(value) for key, value in sampled.items()}
    errors = np.concatenate([n['fitted_angle_deg'][~n['rejected']] - n['raw'][~n['rejected']] for n in native_results])
    errors = errors[np.isfinite(errors)]
    result.update(channel=channel.name, domain=channel.domain, input_unit=unit, input_unit_requested=input_unit,input_scale=scale,
        recipe=dict(name='nankou_native_clock_robust_bounded_cubic_bspline',
            source='NeuroFlap_Modeling/workbench/preprocessing/_core/steps/servo_trajectory.py',
            source_sha256='5c9bafb7c7bda4210dd5f7a30a1d653d71b2aa15ec904ab6efd66ff8109f6d1c'),
        config=dict(**asdict(cfg), sample_rate_hz=sample_rate_hz), native=native_results,
        blocks=blocks, support_decisions=decisions, repaired_intervals=repairs, spline_arrays=spline_arrays,
        summary=dict(input_rows=len(t), invalid_time_rows=int((~np.isfinite(t)).sum()),
            native_points=sum(len(n['time']) for n in native_results),
            rejected_points=sum(int(n['rejected'].sum()) for n in native_results),
            duplicate_rows=sum(int(n['duplicate_count'].sum()) for n in native_results),
            runs=len(groups), blocks=len(blocks),
            supported_duration_s=sum(b['end_s'] - b['start_s'] for b in blocks),
            fit_rmse_deg=float(np.sqrt(np.mean(errors**2))) if len(errors) else None),
        sample_kind_legend={'0': 'accepted_measurement_timestamp', '1': 'ordinary_interpolation', '2': 'repaired_support'},
        limitations=['Offline same-source robust fit; uses future measurements.',
                     'No extrapolation or connection across sessions/clock reversals/unsupported gaps.',
                     'Fit RMSE measures agreement with retained measurements, not absolute accuracy.',
                     'Spline derivatives depend on smoothing and are least reliable near block boundaries.'])
    return result


class ServoFits:
    """Share recent fits between the plot, fit diagnostics and dynamics workers."""

    def __init__(self):
        from threading import Lock
        self._lock = Lock()
        self._recent = {}

    def get(self, channel, *, input_unit='auto', sample_rate_hz=100.,
            maximum_support_gap_s=.06, smoothing_time_s=.012):
        import hashlib
        key = (channel.name, channel.unit, channel.domain, input_unit, sample_rate_hz,
               maximum_support_gap_s, smoothing_time_s)
        digest = hashlib.sha256()
        for array in (channel.time, channel.values, channel.sessions):
            digest.update(array)
        key += (digest.digest(),)
        with self._lock:
            if key not in self._recent:
                result = fit_servo_angle(channel, input_unit=input_unit, sample_rate_hz=sample_rate_hz,
                                         maximum_support_gap_s=maximum_support_gap_s,
                                         smoothing_time_s=smoothing_time_s)
                if len(self._recent) >= 4:
                    self._recent.pop(next(iter(self._recent)))
                self._recent[key] = result
            return self._recent[key]
