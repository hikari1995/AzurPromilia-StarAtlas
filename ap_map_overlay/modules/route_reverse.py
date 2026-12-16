"""Reverse the active local copy, leaving preset and workshop sources intact."""
from __future__ import annotations

from typing import TYPE_CHECKING, Sequence

from ..feature_modules import is_enabled

if TYPE_CHECKING:
    from ..gps_router import GpsNavigator, GpsSnapshot, GpsWaypoint


def reverse_waypoints(
    waypoints: Sequence[GpsWaypoint], active_idx: int,
) -> tuple[tuple[GpsWaypoint, ...], int]:
    """Reversing the entire sequence reverses both runs and their contents."""
    if len(waypoints) < 2:
        raise ValueError("路线至少需要两站才能反向")
    if type(active_idx) is not int or not 0 <= active_idx <= len(waypoints):
        raise ValueError("当前站点无效")
    return tuple(reversed(waypoints)), 0


def reverse_route_state(gps: GpsNavigator) -> GpsSnapshot:
    if not is_enabled("route_reverse"):
        raise ValueError("路线反向模块未启用")
    with gps._lock:
        state = gps.get_snapshot()
        points, cursor = reverse_waypoints(state.waypoints, state.active_idx)
        updated = gps._publish(points, cursor, route_reversed=not state.route_reversed)
        # The old target can coincide with the new first station.
        gps._reset_approach()
        gps._reset_lane()
        return updated
