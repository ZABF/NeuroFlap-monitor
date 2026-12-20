"""Offline measured-angle reconstruction; no commands, PWM, or fixed-rate grid.

This is the reviewed native-clock recipe with the redundant fixed-value branch
and inactive speed/acceleration fit penalties removed. The speed threshold is
an outlier review rule, not a certified mechanical speed limit.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json

import numpy as np
from scipy import sparse
from scipy.interpolate import BSpline
from scipy.optimize import minimize
from scipy.sparse.linalg import spsolve


@dataclass(frozen=True)
class Config:
    angle_limit_deg: float = 90.
    duplicate_agreement_deg: float = .001
    short_interval_s: float = .005
    hampel_window_s: float = .1
    hampel_minimum_neighbors: int = 5
    hampel_floor_deg: float = 1.
    maximum_detection_gap_s: float = .035
    return_floor_deg: float = 3.
    return_sigma: float = 6.
    neighbor_tolerance_deg: float = 2.
    neighbor_relative_tolerance: float = .25
    speed_review_deg_s: float = 2500.
    return_deviation_deg: float = 10.
    trend_window_s: float = .12
    trend_neighbors: int = 5
    trend_sigma_floor_deg: float = .5
    strong_outlier_floor_deg: float = 8.
    strong_outlier_sigmas: float = 6.
    maximum_support_gap_s: float = .04
    maximum_outlier_bridge_s: float = .065
    maximum_rejected_bridge_rows: int = 2
    bridge_context_s: float = .12
    bridge_minimum_context_points: int = 3
    knot_spacing_s: float = .01
    smoothing_time_s: float = .012
    huber_deg: float = 2.
    fit_iterations: int = 10

    def __post_init__(self):
        if any(value <= 0 for value in asdict(self).values()):
            raise ValueError("All reconstruction parameters must be positive")
        if self.maximum_support_gap_s > self.maximum_outlier_bridge_s:
            raise ValueError("Outlier bridge span must cover the ordinary support limit")
        if self.maximum_outlier_bridge_s > .1:
            raise ValueError("This recipe does not support bridges over 100 ms")


def time_quality(time, cfg):
    if not len(time):
        return np.empty(0), np.empty(0, dtype=bool)
    starts = np.r_[0, np.flatnonzero(np.diff(time) >= cfg.short_interval_s) + 1]
    stops = np.r_[starts[1:], len(time)]
    weight, flags = np.ones(len(time)), np.zeros(len(time), bool)
    for lo, hi in zip(starts, stops):
        weight[lo:hi], flags[lo:hi] = 1 / (hi - lo), hi - lo > 1
    return weight, flags


def initial_impulses(t, y, cfg):
    n = len(t)
    median, sigma = np.full(n, np.nan), np.full(n, np.nan)
    boundaries = np.r_[0, np.flatnonzero(np.diff(t) > cfg.maximum_detection_gap_s) + 1, n]
    for a, b in zip(boundaries[:-1], boundaries[1:]):
        tt, yy = t[a:b], y[a:b]
        left = np.searchsorted(tt, tt - cfg.hampel_window_s / 2)
        right = np.searchsorted(tt, tt + cfg.hampel_window_s / 2, side="right")
        for j, (lo, hi) in enumerate(zip(left, right)):
            values = yy[lo:hi]
            values = values[np.isfinite(values)]
            if len(values) >= cfg.hampel_minimum_neighbors:
                median[a+j] = np.median(values)
                sigma[a+j] = 1.4826 * np.median(abs(values - median[a+j]))
    hampel, fast_return = np.zeros(n, bool), np.zeros(n, bool)
    if n >= 3:
        dl, dr = np.diff(t)[:-1], np.diff(t)[1:]
        span = dl + dr
        guide = (dr * y[:-2] + dl * y[2:]) / span
        amplitude = abs(y[1:-1] - guide)
        opposite = (y[1:-1] - y[:-2]) * (y[2:] - y[1:-1]) < 0
        supported = ((dl <= cfg.maximum_detection_gap_s + 1e-9)
                     & (dr <= cfg.maximum_detection_gap_s + 1e-9)
                     & (span <= 2 * cfg.maximum_detection_gap_s + 1e-9))
        near_neighbors = abs(y[2:] - y[:-2]) <= np.maximum(
            cfg.neighbor_tolerance_deg, cfg.neighbor_relative_tolerance * amplitude)
        hampel3 = abs(y - median) > np.maximum(cfg.hampel_floor_deg, 3 * sigma)
        hampel[1:-1] = (supported & opposite & near_neighbors & hampel3[1:-1]
                        & (amplitude > np.maximum(cfg.return_floor_deg,
                                                   cfg.return_sigma * sigma[1:-1])))
        vin, vout = np.diff(y)[:-1] / dl, np.diff(y)[1:] / dr
        finite = np.isfinite(y) & (abs(y) <= cfg.angle_limit_deg)
        speed_support = (supported & (dl >= cfg.short_interval_s) & (dr >= cfg.short_interval_s)
                         & finite[:-2] & finite[1:-1] & finite[2:])
        fast_return[1:-1] = (speed_support & (vin * vout < 0)
            & (abs(vin) > cfg.speed_review_deg_s) & (abs(vout) > cfg.speed_review_deg_s)
            & (abs((y[2:] - y[:-2]) / span) <= cfg.speed_review_deg_s)
            & (amplitude > cfg.return_deviation_deg))
    return hampel, fast_return


def local_trend(t, y, good, quality, cfg):
    predicted, sigma = np.full(len(t), np.nan), np.full(len(t), np.nan)
    half = cfg.trend_window_s / 2
    left = np.searchsorted(t, t - half)
    right = np.searchsorted(t, t + half, side="right")
    for i, (lo, hi) in enumerate(zip(left, right)):
        ids = np.arange(lo, hi)
        ids = ids[good[ids] & (ids != i)]
        if (len(ids) < cfg.trend_neighbors or (t[ids] < t[i]).sum() < 2
                or (t[ids] > t[i]).sum() < 2):
            continue
        u = (t[ids] - t[i]) / half
        design = np.column_stack((np.ones(len(ids)), u, u * u))
        base = quality[ids] * np.maximum(1 - abs(u)**3, 0)**3
        weight, beta = base.copy(), None
        for _ in range(5):
            if (weight > 1e-6).sum() < 3:
                break
            a = design * np.sqrt(weight)[:, None]
            if np.linalg.cond(a) > 1e5:
                break
            beta = np.linalg.lstsq(a, y[ids] * np.sqrt(weight), rcond=None)[0]
            residual = y[ids] - design @ beta
            scale = max(cfg.trend_sigma_floor_deg,
                        1.4826 * np.median(abs(residual - np.median(residual))))
            weight = base * np.minimum(1, 1.5 * scale / np.maximum(abs(residual), 1e-12))
        if beta is not None:
            predicted[i], sigma[i] = beta[0], scale
    return predicted, sigma


def detect(native, cfg=Config()):
    t, y = np.asarray(native["time"], float), np.asarray(native["raw"], float)
    if t.ndim != 1 or y.shape != t.shape or not np.isfinite(t).all() or (np.diff(t) <= 0).any():
        raise ValueError("Need strictly increasing finite native timestamps")
    weight, cluster = time_quality(t, cfg)
    hard = ~np.isfinite(y) | native["conflict"] | (abs(y) > cfg.angle_limit_deg)
    hampel, fast = initial_impulses(t, y, cfg)
    rejected, trend_bad = hard | hampel | fast, np.zeros(len(t), bool)
    for _ in range(2):
        trend, sigma = local_trend(t, y, ~rejected, weight, cfg)
        strong = (~rejected & np.isfinite(trend)
                  & (abs(y - trend) > np.maximum(cfg.strong_outlier_floor_deg,
                                                  cfg.strong_outlier_sigmas * sigma)))
        rejected |= strong
        trend_bad |= strong
    return dict(**native, hard_rejected=hard, hampel_rejected=hampel & ~hard,
                speed_return_rejected=fast & ~hard, trend_rejected=trend_bad,
                rejected=rejected, time_weight=weight, time_cluster=cluster,
                stage1=np.where(hard, np.nan, y), stage2=np.where(rejected, np.nan, y))


def basis(knots, degree, query, derivative=0):
    n = len(knots) - degree - 1
    transform = sparse.eye(n, format="csr")
    t, p = knots.copy(), degree
    for _ in range(derivative):
        count = len(t) - p - 1
        denominator = t[p+1:p+count] - t[1:count]
        transform = sparse.diags((-p / denominator, p / denominator), (0, 1),
                                  shape=(count-1, count), format="csr") @ transform
        t, p = t[1:-1], p - 1
    return (BSpline.design_matrix(query, t, p, extrapolate=False) @ transform).tocsr()


def bounded_quadratic(hessian, rhs, limit):
    result = np.asarray(spsolve(hessian.tocsc(), rhs))
    if abs(result).max() <= limit:
        return result

    def objective(c):
        hc = hessian @ c
        return .5 * float(c @ hc) - float(rhs @ c), hc - rhs

    fit = minimize(objective, np.clip(result, -limit, limit), jac=True, method="L-BFGS-B",
                   bounds=[(-limit, limit)] * len(result),
                   options=dict(maxiter=500, ftol=1e-12, gtol=1e-7))
    if not fit.success and np.max(abs(fit.jac)) > 1e-3:
        raise RuntimeError("Bounded servo spline did not converge: " + fit.message)
    return fit.x


def fit_block(t, y, quality, cfg):
    inner = np.arange(t[0] + cfg.knot_spacing_s, t[-1] - 1e-9, cfg.knot_spacing_s)
    knots = np.r_[np.repeat(t[0], 4), inner, np.repeat(t[-1], 4)]
    b = basis(knots, 3, t)
    distinct = np.unique(knots)
    middle, duration = (distinct[1:] + distinct[:-1]) / 2, np.diff(distinct)
    d3 = basis(knots, 3, middle, 3)
    jerk = cfg.smoothing_time_s**6 * (d3.T @ sparse.diags(duration) @ d3)
    cell = np.r_[np.diff(t)[0], (t[2:] - t[:-2]) / 2, np.diff(t)[-1]]
    base, robust, coefficient = quality * np.clip(cell, .001, .03), np.ones(len(t)), None
    for _ in range(cfg.fit_iterations):
        weight = base * robust
        h = b.T @ sparse.diags(weight) @ b + jerk + sparse.eye(b.shape[1]) * 1e-10
        rhs = np.asarray(b.T @ (weight * y)).ravel()
        updated = bounded_quadratic(h, rhs, cfg.angle_limit_deg)
        change = np.inf if coefficient is None else np.max(abs(updated - coefficient))
        coefficient = updated
        residual = np.asarray(b @ coefficient).ravel() - y
        robust = np.minimum(1, cfg.huber_deg / np.maximum(abs(residual), 1e-12))
        if change < 1e-5:
            break
    return BSpline(knots, coefficient, 3, extrapolate=False)


@dataclass
class Trajectory:
    blocks: list = field(default_factory=list)
    repaired_intervals: list = field(default_factory=list)
    support_decisions: list = field(default_factory=list)

    def evaluate(self, query):
        q = np.asarray(query, float)
        if q.ndim != 1 or not np.isfinite(q).all():
            raise ValueError("Query times must be a finite one-dimensional array")
        result = [np.full(q.shape, np.nan) for _ in range(3)]
        for start, end, spline in self.blocks:
            use = (q >= start - 1e-10) & (q <= end + 1e-10)
            x = np.clip(q[use], start, end)
            if len(x):
                for derivative in range(3):
                    result[derivative][use] = spline(x, derivative)
        return tuple(result)


def fit(detected, cfg=Config()):
    original_t, original_y = detected["time"], detected["raw"]
    ids = np.flatnonzero(~detected["rejected"])
    if not len(ids):
        return Trajectory()
    t, y, quality = (detected[k][ids] for k in ("time", "raw", "time_weight"))
    cuts, repaired, decisions = [0], [], []
    for j in np.flatnonzero(np.diff(t) > cfg.maximum_support_gap_s + 1e-9):
        left, right = ids[j:j+2]
        span, missing = float(t[j+1] - t[j]), int(right - left - 1)
        native_dt = np.diff(original_t[left:right+1])
        local_dt = np.diff(original_t[max(0, left-10):min(len(original_t), right+11)])
        normal = local_dt[(local_dt >= cfg.short_interval_s) & (local_dt <= cfg.maximum_detection_gap_s)]
        before = ids[(ids <= left) & (original_t[ids] >= original_t[left] - cfg.bridge_context_s)]
        after = ids[(ids >= right) & (original_t[ids] <= original_t[right] + cfg.bridge_context_s)]
        reason = "accepted_short_outlier_bridge"
        if missing == 0:
            reason = "source_timestamp_gap"
        elif not np.isfinite(original_y[left:right+1]).all():
            reason = "nonfinite_or_conflicting_measurement"
        elif np.any(native_dt > cfg.maximum_detection_gap_s):
            reason = "source_timestamp_gap"
        elif np.any(native_dt < cfg.short_interval_s):
            reason = "short_time_cluster"
        elif missing > cfg.maximum_rejected_bridge_rows:
            reason = "too_many_rejected_readings"
        elif span > cfg.maximum_outlier_bridge_s:
            reason = "span_exceeds_outlier_bridge_limit"
        elif len(normal) < 5:
            reason = "insufficient_cadence_support"
        elif span > (missing + 1) * 1.35 * max(np.median(normal), np.median(native_dt)):
            reason = "inconsistent_local_cadence"
        elif len(before) < cfg.bridge_minimum_context_points or len(after) < cfg.bridge_minimum_context_points:
            reason = "insufficient_two_sided_context"
        decision = dict(start_s=float(t[j]), end_s=float(t[j+1]), span_ms=span*1000,
                        rejected_rows=missing, reason=reason)
        decisions.append(decision)
        if reason == "accepted_short_outlier_bridge":
            repaired.append(decision)
        else:
            cuts.append(int(j+1))
    cuts.append(len(t))
    blocks = []
    for lo, hi in zip(cuts[:-1], cuts[1:]):
        if hi - lo >= 6:
            blocks.append((float(t[lo]), float(t[hi-1]), fit_block(t[lo:hi], y[lo:hi], quality[lo:hi], cfg)))
    return Trajectory(blocks, repaired, decisions)
