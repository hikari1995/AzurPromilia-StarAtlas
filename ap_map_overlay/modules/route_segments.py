"""Teleport breaks are boundaries between adjacent runs of local checkpoints."""
from __future__ import annotations

from typing import TYPE_CHECKING

from ..feature_modules import is_enabled

if TYPE_CHECKING:
    from ..gps_router import GpsNavigator, GpsSnapshot, GpsWaypoint


COLORS = ("#64DCC1", "#F5C674", "#83BFFF", "#E6A4D5", "#ACD984", "#B8A6F5")
RGB = tuple(tuple(int(c[k:k + 2], 16) / 255 for k in (1, 3, 5)) for c in COLORS)


def segment_summaries(points: tuple[GpsWaypoint, ...]) -> list[dict]:
    sections = []
    for i, point in enumerate(points):
        sid = point.segment_id
        if not sections or sid != sections[-1]["segment_id"]:
            sections.append({"segment_id": sid, "start_index": i, "count": 0, "color": COLORS[sid % len(COLORS)]})
        sections[-1]["count"] += 1
    return sections


def lane_range(state: GpsSnapshot) -> tuple[int, int]:
    """Only the current run, through at most two future stops."""
    points, i = state.waypoints, state.active_idx
    start, end = i, i + 1
    while start and points[start - 1].segment_id == points[i].segment_id:
        start -= 1
    while end < min(i + 3, len(points)) and points[end].segment_id == points[i].segment_id:
        end += 1
    return start, end


def _check(gps, gps_version):
    if not is_enabled("route_segments"):
        raise ValueError("路线分段模块未启用")
    state = gps.get_snapshot()
    if gps_version is not None and gps_version != state.gps_version:
        raise ValueError("路线已更新，请重新选择分段")
    if not state.waypoints:
        raise ValueError("请先添加起点")
    return state


def break_segment(gps: GpsNavigator, enabled: bool = True, *, gps_version=None) -> GpsSnapshot:
    """Arm the next successful add. Repeated requests never create empty segments."""
    with gps._lock:
        state = _check(gps, gps_version)
        if state.segment_break_pending == enabled:
            return state
        return gps._publish(state.waypoints, state.active_idx, segment_break_pending=enabled)


def select_segment(gps: GpsNavigator, segment_id: int, *, gps_version=None) -> GpsSnapshot:
    with gps._lock:
        state = _check(gps, gps_version)
        if type(segment_id) is not int or segment_id < 0:
            raise ValueError("分段编号无效")
        start = next((i for i, p in enumerate(state.waypoints) if p.segment_id == segment_id), None)
        if start is None:
            raise ValueError("没有这个分段")
        if state.active_idx != start or state.segment_break_pending:
            state = gps._publish(state.waypoints, start, segment_break_pending=False)
        gps._reset_approach()
        gps._reset_lane()
        return state
