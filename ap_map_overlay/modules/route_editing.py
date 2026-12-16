"""Local point edits and drawing sessions, serialized by the navigator lock."""
from __future__ import annotations

from dataclasses import replace
import time
import unicodedata
from typing import TYPE_CHECKING

from ..feature_modules import is_enabled
from ..gps_router import native_point_in_bounds

if TYPE_CHECKING:
    from ..gps_router import GpsNavigator, GpsSnapshot


class DrawingSession:
    """Keep F6 and browser tabs independent. Lost tabs expire without a disk write."""

    def __init__(self):
        self.sources: dict[str, float] = {}
        self.first_uid = None
        self.first_until = 0.0

    def set(self, source: str, enabled: bool) -> None:
        now = time.monotonic()
        self.sources = {k: v for k, v in self.sources.items() if v > now}
        if enabled:
            self.sources[source] = now + 30 if source.startswith("web:") else float("inf")
        else:
            self.sources.pop(source, None)
        self.first_uid = None

    def active(self) -> bool:
        now = time.monotonic()
        return any(end > now for end in self.sources.values())

    def first_added(self, uid: str) -> None:
        # A click can beat the browser's editing request. Only guard fresh drawing
        # clicks, never a loaded one-stop preset, replay or ordinary GPS target.
        self.first_uid = uid
        self.first_until = time.monotonic() + 4

    def pause_arrival(self, state: GpsSnapshot) -> bool:
        return self.active() or (
            len(state.waypoints) == 1 and state.waypoints[0].uid == self.first_uid
            and time.monotonic() < self.first_until
        )


def checked_name(name: str) -> str:
    if (not isinstance(name, str) or not 1 <= len(name.strip()) <= 30
            or any(unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for c in name)):
        raise ValueError("路线名须为 1–30 个字符，不能包含控制字符")
    return name.strip()


def _check(gps: GpsNavigator, gps_version: int | None) -> GpsSnapshot:
    if not is_enabled("route_editing"):
        raise ValueError("路线编辑模块未启用")
    state = gps.get_snapshot()
    if gps_version is not None and gps_version != state.gps_version:
        raise ValueError("路线已更新，请重新操作")
    return state


def rename_route(gps: GpsNavigator, name: str, *, gps_version=None) -> GpsSnapshot:
    with gps._lock:
        _check(gps, gps_version)
        if not gps.rename_current_route(name):
            raise ValueError("路线名须为 1–30 个字符，不能包含控制字符")
        return gps.get_snapshot()


def _station(gps, index, gps_version):
    state = _check(gps, gps_version)
    if type(index) is not int or not 0 <= index < len(state.waypoints):
        raise ValueError("站点编号超出范围")
    return state, state.waypoints[index]


def _point(gps, anchor, npx, npy, snap, *, moving=False):
    area = gps._db.areas[anchor.area_id]
    if not native_point_in_bounds(area, npx, npy):
        raise ValueError("检查点超出地图边界")
    point = gps._native_waypoint(anchor.area_id, npx, npy, snap_poi_radius_px=28 if snap else 0, visible_only=True)
    if point.poi_id is not None and not native_point_in_bounds(area, point.npx, point.npy):
        raise ValueError("吸附点超出地图边界")
    # Inherit structural metadata without depending on any other feature module.
    # Only a move retains the station identity and any manual label.
    return replace(anchor, uid=anchor.uid if moving else point.uid, native_px=point.npx, native_py=point.npy,
                   world_x=point.wx, world_z=point.wz, poi_id=point.poi_id,
                   label=point.label or (anchor.label if moving and anchor.poi_id is None else ""))


def move_waypoint(gps: GpsNavigator, index: int, npx: float, npy: float, snap=False, *, gps_version=None):
    with gps._lock:
        state, old = _station(gps, index, gps_version)
        moved = _point(gps, old, npx, npy, snap, moving=True)
        points = state.waypoints
        return gps._publish(points[:index] + (moved,) + points[index + 1:], state.active_idx)


def delete_waypoint(gps: GpsNavigator, index: int, *, gps_version=None):
    with gps._lock:
        _station(gps, index, gps_version)
        gps.remove_waypoint(index)
        return gps.get_snapshot()


def insert_waypoint(gps: GpsNavigator, after_index: int, npx: float, npy: float, snap=False, *, gps_version=None):
    with gps._lock:
        state, anchor = _station(gps, after_index, gps_version)
        point = _point(gps, anchor, npx, npy, snap)
        at = after_index + 1
        points = state.waypoints
        # Preserve the target when inserting before it. Appending to a finished
        # route makes the newly appended point the target.
        idx = state.active_idx + int(at <= state.active_idx and at < len(points))
        return gps._publish(points[:at] + (point,) + points[at:], idx)
