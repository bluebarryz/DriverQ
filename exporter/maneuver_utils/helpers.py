"""Map and geometry helpers for intersection traversal detection."""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
from shapely.geometry import Point
from shapely.prepared import prep

from nuscenes.map_expansion.arcline_path_utils import discretize_lane
from nuscenes.map_expansion.map_api import NuScenesMap

HEADING_WEIGHT = 5.0  # metres of score per radian of mean heading error
DISTANCE_SPACING = 0.5  # metres between path points for the mean nearest-point distance

# Lane width: twice the median distance from the middle half of the centerline
# to the lane polygon's boundary, clamped. A connector's own polygon covers much
# of the intersection, so a connector takes the width of a lane it joins.
DEFAULT_LANE_WIDTH = 3.5  # metres
MIN_LANE_WIDTH = 2.5
MAX_LANE_WIDTH = 6.0

_centerline_cache: dict[tuple, np.ndarray] = {}
_lane_points_cache: dict[tuple, list[tuple[float, float, float]]] = {}
_lane_width_cache: dict[tuple, float | None] = {}
_lane_tokens_cache: dict[int, set[str]] = {}


def connector_centerline(nusc_map: NuScenesMap, token: str) -> np.ndarray:
    key = (id(nusc_map), token)
    if key not in _centerline_cache:
        arcline = nusc_map.arcline_path_3.get(token, [])
        assert arcline, f"no arcline data for connector {token}"
        _centerline_cache[key] = np.array(
            [(p[0], p[1]) for p in discretize_lane(arcline, 0.5)]
        )
    return _centerline_cache[key]


def lane_direction_at(
    nusc_map: NuScenesMap, lane_token: str, x: float, y: float
) -> float | None:
    """Direction of travel of a lane at the centerline point closest to (x, y)."""
    key = (id(nusc_map), lane_token)
    if key not in _lane_points_cache:
        arcline = nusc_map.arcline_path_3.get(lane_token)
        _lane_points_cache[key] = (
            [(p[0], p[1], p[2]) for p in discretize_lane(arcline, 1.0)]
            if arcline
            else []
        )
    pts = _lane_points_cache[key]
    if not pts:
        return None
    return min(pts, key=lambda p: (p[0] - x) ** 2 + (p[1] - y) ** 2)[2]


def project_onto_polyline(polyline: np.ndarray, point: np.ndarray) -> float:
    segs = np.diff(polyline, axis=0)
    seg_len_sq = (segs**2).sum(axis=1)
    mask = seg_len_sq > 1e-24
    t = np.zeros_like(seg_len_sq)
    np.divide(
        ((point - polyline[:-1]) * segs).sum(axis=1), seg_len_sq, out=t, where=mask
    )
    np.clip(t, 0.0, 1.0, out=t)
    projs = polyline[:-1] + t[:, None] * segs
    best = int(np.argmin(np.linalg.norm(point - projs, axis=1)))
    seg_lens = np.sqrt(seg_len_sq)
    cum = np.concatenate(([0.0], np.cumsum(seg_lens)))
    return float(cum[best] + t[best] * seg_lens[best])


def cross_track(
    polyline: np.ndarray, points: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Distance from each point to the nearest point of the polyline, and the
    polyline's direction there. Unlike arc-length alignment, this does not
    drift when a path turns more tightly or widely than the polyline."""
    segs = np.diff(polyline, axis=0)
    seg_len_sq = (segs**2).sum(axis=1)
    rel = points[:, None, :] - polyline[None, :-1, :]  # (n points, m segments, 2)
    t = np.zeros(rel.shape[:2])
    np.divide((rel * segs).sum(axis=2), seg_len_sq, out=t, where=seg_len_sq > 1e-24)
    np.clip(t, 0.0, 1.0, out=t)
    dist = np.linalg.norm(rel - t[..., None] * segs, axis=2)
    if (seg_len_sq > 1e-24).any():
        dist[:, seg_len_sq <= 1e-24] = np.inf  # duplicate points have no direction
    nearest = dist.argmin(axis=1)
    rows = np.arange(len(points))
    return dist[rows, nearest], np.arctan2(segs[nearest, 1], segs[nearest, 0])


def _heading_errors(yaws: np.ndarray, directions: np.ndarray) -> np.ndarray:
    return np.abs((yaws - directions + math.pi) % (2 * math.pi) - math.pi)


def _lane_width(nusc_map: NuScenesMap, lane_token: str) -> float | None:
    key = (id(nusc_map), lane_token)
    if key not in _lane_width_cache:
        width = None
        arcline = nusc_map.arcline_path_3.get(lane_token)
        if arcline:
            rec = nusc_map.get("lane", lane_token)
            poly = nusc_map.extract_polygon(rec["polygon_token"])
            pts = [p[:2] for p in discretize_lane(arcline, 0.5)]
            n = len(pts)
            middle = pts[n // 4 : 3 * n // 4 + 1]
            d = float(np.median([poly.exterior.distance(Point(p)) for p in middle]))
            width = min(max(2.0 * d, MIN_LANE_WIDTH), MAX_LANE_WIDTH)
        _lane_width_cache[key] = width
    return _lane_width_cache[key]


def connector_width(nusc_map: NuScenesMap, token: str) -> float:
    """Width of the lane the connector comes from, else of the lane it leads
    to, else DEFAULT_LANE_WIDTH."""
    if id(nusc_map) not in _lane_tokens_cache:
        _lane_tokens_cache[id(nusc_map)] = {r["token"] for r in nusc_map.lane}
    lanes = _lane_tokens_cache[id(nusc_map)]
    conn = nusc_map.connectivity.get(token, {})
    for neighbour in conn.get("incoming", []) + conn.get("outgoing", []):
        if neighbour in lanes:
            width = _lane_width(nusc_map, neighbour)
            if width is not None:
                return width
    return DEFAULT_LANE_WIDTH


def _resample_polyline(polyline: np.ndarray, arc_lengths: np.ndarray) -> np.ndarray:
    segs = np.diff(polyline, axis=0)
    seg_lens = np.linalg.norm(segs, axis=1)
    cum = np.concatenate(([0.0], np.cumsum(seg_lens)))
    s = np.clip(arc_lengths, 0.0, cum[-1])
    idx = np.clip(np.searchsorted(cum, s, side="right") - 1, 0, len(segs) - 1)
    frac = np.where(seg_lens[idx] > 1e-12, (s - cum[idx]) / seg_lens[idx], 0.0)
    return polyline[idx] + frac[:, None] * segs[idx]


@dataclass
class ScoredConnector:
    token: str
    score: float  # mean aligned position error + HEADING_WEIGHT * mean heading error
    observed_fraction: float  # fraction of the connector the trajectory covers
    distance: float  # mean distance along the path to the nearest centerline point


def score_connectors(
    nusc_map: NuScenesMap,
    trajectory: list[tuple[float, float, float]],  # (x, y, yaw) per frame
    candidate_tokens: list[str],
) -> list[ScoredConnector]:
    """Score each candidate connector against the observed trajectory:
    align by arc length from the projection of the first point, then compare
    positions and per-point headings. Lower is better; sorted ascending.
    The returned distance is measured to the nearest centerline point instead,
    as a test of whether the vehicle was in the connector's lane."""
    assert len(trajectory) >= 2
    traj = np.asarray([(x, y) for x, y, _ in trajectory])
    yaws = np.asarray([yaw for _, _, yaw in trajectory])
    traj_cum = np.concatenate(
        ([0.0], np.cumsum(np.linalg.norm(np.diff(traj, axis=0), axis=1)))
    )
    # Evenly spaced along the path, so that frames of a slow or stopped
    # vehicle do not dominate the mean distance.
    even = _resample_polyline(
        traj, np.append(np.arange(0.0, traj_cum[-1], DISTANCE_SPACING), traj_cum[-1])
    )

    scored: list[ScoredConnector] = []
    for ct in candidate_tokens:
        cl = connector_centerline(nusc_map, ct)
        if cl.shape[0] < 2:
            continue
        clen = float(np.linalg.norm(np.diff(cl, axis=0), axis=1).sum())
        s0 = project_onto_polyline(cl, traj[0])
        matched = _resample_polyline(cl, s0 + traj_cum)
        pos_err = float(np.linalg.norm(traj - matched, axis=1).mean())

        # Tangent per matched point; clamped duplicate points at the connector
        # end reuse the last real direction.
        diffs = np.diff(matched, axis=0)
        lens = np.linalg.norm(diffs, axis=1)
        dirs, last_dir, heading_errs = [], None, []
        for i in range(len(matched)):
            j = min(i, len(diffs) - 1)
            if lens[j] > 1e-9:
                last_dir = math.atan2(diffs[j][1], diffs[j][0])
            dirs.append(last_dir)
        for yaw, d in zip(yaws, dirs):
            if d is not None:
                heading_errs.append(abs((yaw - d + math.pi) % (2 * math.pi) - math.pi))
        heading_err = sum(heading_errs) / len(heading_errs) if heading_errs else 0.0

        covered = max(0.0, min(s0 + traj_cum[-1], clen) - min(s0, clen))
        scored.append(
            ScoredConnector(
                token=ct,
                score=pos_err + HEADING_WEIGHT * heading_err,
                observed_fraction=covered / clen if clen > 0 else 0.0,
                distance=float(cross_track(cl, even)[0].mean()),
            )
        )

    scored.sort(key=lambda s: s.score)
    return scored


@dataclass
class LaneChange:
    first: str  # connector before the split
    second: str  # connector from the split on
    split: int  # index of the first trajectory point on the second connector


def find_lane_change(
    nusc_map: NuScenesMap,
    trajectory: list[tuple[float, float, float]],  # (x, y, yaw) per frame
    candidate_tokens: list[str],
    max_heading_error: float,
) -> LaneChange | None:
    """A lane change inside the intersection: every point before the split is
    within half the width of the first connector, every point from it within
    half the width of the second, and each part has a mean heading error below
    max_heading_error. Picks the split with the smallest worst distance
    relative to the half widths; None when no split qualifies."""
    n = len(trajectory)
    if n < 4:
        return None
    traj = np.asarray([(x, y) for x, y, _ in trajectory])
    yaws = np.asarray([yaw for _, _, yaw in trajectory])

    fits = {}  # token -> (distance / half width, heading error) per point
    for ct in candidate_tokens:
        cl = connector_centerline(nusc_map, ct)
        if cl.shape[0] < 2:
            continue
        dist, dirs = cross_track(cl, traj)
        fits[ct] = (dist / (connector_width(nusc_map, ct) / 2.0), _heading_errors(yaws, dirs))

    # Each part has at least two points: splits 2 .. n-2.
    splits = np.arange(2, n - 1)
    firsts = [t for t, (rel, _) in fits.items() if rel[0] <= 1.0]
    seconds = [t for t, (rel, _) in fits.items() if rel[-1] <= 1.0]
    best: tuple[float, LaneChange] | None = None
    for a in firsts:
        rel_a, err_a = fits[a]
        worst_before = np.maximum.accumulate(rel_a)[splits - 1]
        mean_err_before = np.cumsum(err_a)[splits - 1] / splits
        for b in seconds:
            if a == b:
                continue
            rel_b, err_b = fits[b]
            worst_after = np.maximum.accumulate(rel_b[::-1])[::-1][splits]
            mean_err_after = np.cumsum(err_b[::-1])[::-1][splits] / (n - splits)
            worst = np.maximum(worst_before, worst_after)
            ok = (
                (worst <= 1.0)
                & (mean_err_before < max_heading_error)
                & (mean_err_after < max_heading_error)
            )
            if not ok.any():
                continue
            i = int(np.argmin(np.where(ok, worst, np.inf)))
            if best is None or worst[i] < best[0]:
                best = (float(worst[i]), LaneChange(a, b, int(splits[i])))
    return None if best is None else best[1]


def connectors_in_intersection(
    nusc_map: NuScenesMap, intersection_token: str
) -> list[str]:
    rec = nusc_map.get("road_segment", intersection_token)
    poly = nusc_map.extract_polygon(rec["polygon_token"])
    if not poly.is_valid:
        poly = poly.buffer(0)
    prepared = prep(poly)
    candidates = nusc_map.explorer.get_records_in_patch(
        poly.bounds, ["lane_connector"], mode="intersect"
    )

    result = []
    for tok in candidates.get("lane_connector", []):
        if not nusc_map.arcline_path_3.get(tok):
            continue
        xy = connector_centerline(nusc_map, tok)
        if any(prepared.contains(Point(x, y)) for x, y in xy):
            result.append(tok)
    return result


def build_intersection_index(
    nusc_map: NuScenesMap, tokens: list[str]
) -> list[tuple[str, object]]:
    index = []
    for token in tokens:
        rec = nusc_map.get("road_segment", token)
        poly = nusc_map.extract_polygon(rec["polygon_token"])
        if not poly.is_valid:
            poly = poly.buffer(0)
        index.append((token, prep(poly)))
    return index


def point_to_intersection(
    x: float, y: float, index: list[tuple[str, object]]
) -> str | None:
    pt = Point(x, y)
    for token, prepared in index:
        if prepared.contains(pt):
            return token
    return None
