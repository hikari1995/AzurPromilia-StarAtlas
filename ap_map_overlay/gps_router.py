"""Thread-safe, single-area GPS routes and viewport-local minimap geometry."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import heapq
import json
import math
import os
from pathlib import Path
import re
import tempfile
import threading
from typing import Any
from uuid import uuid4

from .database import MapDatabase, PROJECT_ROOT


def _route_sort_key(route_id: str) -> tuple[int, int, str]:
    if route_id.startswith("route_"):
        tail = route_id[6:]
        if tail.isdigit():
            return (0, int(tail), route_id)
    return (1, 0, route_id)


@dataclass(frozen=True, slots=True)
class GpsWaypoint:
    uid: str
    area_id: int
    world_x: float
    world_z: float
    native_px: float
    native_py: float
    label: str = ""
    poi_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.uid, str) or not self.uid or type(self.area_id) is not int:
            raise ValueError("Invalid waypoint identity")
        if not isinstance(self.label, str) or not isinstance(self.poi_id, (str, type(None))):
            raise ValueError("Invalid waypoint label or POI ID")
        if not all(math.isfinite(v) for v in (self.world_x, self.world_z, self.native_px, self.native_py)):
            raise ValueError("Waypoint coordinates must be finite")

    @property
    def wx(self) -> float:
        return self.world_x

    @property
    def wz(self) -> float:
        return self.world_z

    @property
    def npx(self) -> float:
        return self.native_px

    @property
    def npy(self) -> float:
        return self.native_py


@dataclass(frozen=True, slots=True)
class GpsSavedRoute:
    route_id: str
    name: str
    area_id: int
    active_idx: int
    waypoints: tuple[GpsWaypoint, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.route_id, str) or not self.route_id or not isinstance(self.name, str):
            raise ValueError("Invalid saved route identity")
        if type(self.area_id) is not int or type(self.active_idx) is not int:
            raise ValueError("Invalid saved route area or cursor")
        if not self.waypoints or not 0 <= self.active_idx <= len(self.waypoints):
            raise ValueError("Invalid saved route waypoints or cursor")
        if len({p.uid for p in self.waypoints}) != len(self.waypoints) or any(p.area_id != self.area_id for p in self.waypoints):
            raise ValueError("Inconsistent saved route waypoint identities")

    @property
    def completed(self) -> bool:
        return bool(self.waypoints) and self.active_idx == len(self.waypoints)

    def to_dict(self) -> dict[str, Any]:
        wp_list = []
        for w in self.waypoints:
            d = asdict(w)
            d["wx"] = round(w.world_x, 2)
            d["wz"] = round(w.world_z, 2)
            d["npx"] = round(w.native_px, 2)
            d["npy"] = round(w.native_py, 2)
            wp_list.append(d)
        return {
            "route_id": self.route_id,
            "name": self.name,
            "area_id": self.area_id,
            "active_idx": self.active_idx,
            "completed": self.completed,
            "total_count": len(self.waypoints),
            "waypoints": wp_list,
        }


@dataclass(frozen=True, slots=True)
class GpsSnapshot:
    gps_version: int = 0
    active_area_id: int | None = None
    active_idx: int = 0  # Zero-based, len(waypoints) after completion.
    waypoints: tuple[GpsWaypoint, ...] = ()
    route_id: str = "route_1"
    route_name: str = "路线 1"
    saved_routes: tuple[GpsSavedRoute, ...] = ()

    @property
    def area_id(self) -> int | None:
        return self.active_area_id

    @property
    def active(self) -> bool:
        return bool(self.waypoints) and not self.completed

    @property
    def completed(self) -> bool:
        return bool(self.waypoints) and self.active_idx == len(self.waypoints)

    @property
    def target(self) -> GpsWaypoint | None:
        return self.waypoints[self.active_idx] if self.active_idx < len(self.waypoints) else None

    @property
    def remaining_m(self) -> float:
        if self.completed or len(self.waypoints) <= 1:
            return 0.0
        start = max(0, min(self.active_idx, len(self.waypoints) - 1))
        return sum(
            math.hypot(
                self.waypoints[i + 1].world_x - self.waypoints[i].world_x,
                self.waypoints[i + 1].world_z - self.waypoints[i].world_z,
            )
            for i in range(start, len(self.waypoints) - 1)
        )

    def to_api_dict(self) -> dict[str, Any]:
        wp_list = []
        for w in self.waypoints:
            d = asdict(w)
            d["wx"] = round(w.world_x, 2)
            d["wz"] = round(w.world_z, 2)
            d["npx"] = round(w.native_px, 2)
            d["npy"] = round(w.native_py, 2)
            wp_list.append(d)
        all_routes_summary: list[dict[str, Any]] = []
        if self.waypoints and self.active_area_id is not None:
            all_routes_summary.append({
                "route_id": self.route_id,
                "name": self.route_name,
                "area_id": self.active_area_id,
                "active_idx": self.active_idx,
                "completed": self.completed,
                "total_count": len(self.waypoints),
                "is_current": True,
            })
        for sr in self.saved_routes:
            all_routes_summary.append({
                "route_id": sr.route_id,
                "name": sr.name,
                "area_id": sr.area_id,
                "active_idx": sr.active_idx,
                "completed": sr.completed,
                "total_count": len(sr.waypoints),
                "is_current": False,
            })
        all_routes_summary.sort(key=lambda r: _route_sort_key(r["route_id"]))
        cur_slot = next((i + 1 for i, r in enumerate(all_routes_summary) if r["is_current"]), len(all_routes_summary) + 1)

        return {
            "gps_version": self.gps_version,
            "active_area_id": self.active_area_id,
            "area_id": self.active_area_id,
            "active": self.active,
            "active_idx": self.active_idx,
            "completed": self.completed,
            "remaining_m": round(self.remaining_m, 1),
            "total_count": len(self.waypoints),
            "waypoints": wp_list,
            "route_id": self.route_id,
            "route_name": self.route_name,
            "route_slot_index": cur_slot if (self.waypoints or all_routes_summary) else 1,
            "route_slot_count": len(all_routes_summary) + (1 if (not self.waypoints and all_routes_summary) else 0),
            "saved_routes": [sr.to_dict() for sr in self.saved_routes],
            "routes": all_routes_summary,
        }


def _preset_vertices(route: dict, limit: int) -> list[tuple[float, float, str]]:
    """Budgeted Douglas-Peucker. Never interpolate across a stroke boundary."""
    vertices: list[tuple[float, float, str]] = []
    spans: list[tuple[int, int]] = []
    for stroke in route["strokes"]:
        start = len(vertices)
        label = stroke.get("label") or route.get("name", "")
        for local_idx, (x, y) in enumerate(stroke["points_native"]):
            x, y = float(x), float(y)
            if not (math.isfinite(x) and math.isfinite(y)):
                raise ValueError("Preset coordinates must be finite")
            if vertices and (x, y) == vertices[-1][:2]:
                if local_idx == 0:
                    start -= 1  # Both strokes share this checkpoint.
            else:
                vertices.append((x, y, label))
        if len(vertices) > start:
            spans.append((start, len(vertices) - 1))
    if len(vertices) <= limit:
        return vertices
    endpoints = sorted({i for span in spans for i in span})
    if len(endpoints) > limit:
        if limit == 1:
            return [vertices[0]]
        return [vertices[endpoints[round(i * (len(endpoints) - 1) / (limit - 1))]] for i in range(limit)]

    selected = set(endpoints)
    splits: list[tuple[float, int, int, int]] = []

    def queue_split(lo: int, hi: int) -> None:
        if hi - lo < 2:
            return
        ax, ay, _ = vertices[lo]
        bx, by, _ = vertices[hi]
        dx, dy = bx - ax, by - ay
        length_sq = dx * dx + dy * dy
        best_error, pivot = -1.0, lo
        for i in range(lo + 1, hi):
            px, py = vertices[i][0] - ax, vertices[i][1] - ay
            t = min(1.0, max(0.0, (px * dx + py * dy) / length_sq)) if length_sq else 0.0
            error = math.hypot(px - t * dx, py - t * dy)
            if error > best_error:
                best_error, pivot = error, i
        if best_error > 1e-8:
            heapq.heappush(splits, (-best_error, lo, hi, pivot))

    for start, end in spans:
        queue_split(start, end)
    while len(selected) < limit and splits:
        _, lo, hi, pivot = heapq.heappop(splits)
        selected.add(pivot)
        queue_split(lo, pivot)
        queue_split(pivot, hi)
    return [vertices[i] for i in sorted(selected)]


def _clip_segment(
    ax: float, ay: float, bx: float, by: float, radius: float
) -> tuple[float, float, float, float] | None:
    """Intersect a directed finite segment with a disc centered at the origin."""
    inside_a = math.hypot(ax, ay) <= radius
    inside_b = math.hypot(bx, by) <= radius
    if inside_a and inside_b:
        return ax, ay, bx, by
    dx, dy = bx - ax, by - ay
    length = math.hypot(dx, dy)
    if length == 0.0:
        return None
    ux, uy = dx / length, dy / length
    foot = -(ax * ux + ay * uy)  # signed distance along the line to its closest point
    normal_dist = abs(ax * uy - ay * ux)
    if normal_dist > radius + 4 * math.ulp(radius):
        return None
    half_chord = math.sqrt(max(0.0, (radius - normal_dist) * (radius + normal_dist)))
    enter = 0.0 if inside_a else max(0.0, foot - half_chord)
    leave = length if inside_b else min(length, foot + half_chord)
    if enter > leave:
        return None
    return ax + enter * ux, ay + enter * uy, ax + leave * ux, ay + leave * uy


class GpsNavigator:
    """Publish immutable revisions. Only a successful route change increments gps_version."""

    def __init__(self, db: MapDatabase, gps_state_file: Path | None = PROJECT_ROOT / "state" / "gps_route.json"):
        self._db = db
        self._path = Path(gps_state_file) if gps_state_file is not None else None
        self._lock = threading.RLock()
        self._state = self._load()
        self._min_seen_dist_m = math.inf
        self._last_player: tuple[float, float] | None = None

    def _load(self) -> GpsSnapshot:
        if self._path is None:
            return GpsSnapshot()
        try:
            raw = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return GpsSnapshot()
        try:
            data = json.loads(raw)
            area, idx, version = data["active_area_id"], data["active_idx"], data["gps_version"]
            if not isinstance(data["waypoints"], list):
                raise ValueError("Expected a list of waypoints")
            allowed_keys = {"uid", "area_id", "world_x", "world_z", "native_px", "native_py", "label", "poi_id"}
            points = tuple(
                GpsWaypoint(**{k: v for k, v in row.items() if k in allowed_keys})
                if isinstance(row, dict)
                else GpsWaypoint(**row)
                for row in data["waypoints"]
            )
            if type(idx) is not int or not 0 <= idx <= len(points) or type(version) is not int or version < 0:
                raise ValueError("Invalid route cursor or version")
            if (points and (type(area) is not int or area not in self._db.areas)) or (not points and area is not None):
                raise ValueError("Invalid route area")
            if len({p.uid for p in points}) != len(points) or any(p.area_id != area for p in points):
                raise ValueError("Inconsistent waypoint identities")
            route_id = data.get("route_id", "route_1")
            route_name = data.get("route_name", "路线 1")
            if not isinstance(route_id, str) or not route_id or not isinstance(route_name, str):
                raise ValueError("Invalid route metadata")
            raw_saved = data.get("saved_routes", [])
            if not isinstance(raw_saved, list):
                raise ValueError("Invalid saved_routes list")
            saved_list: list[GpsSavedRoute] = []
            seen_rids = {route_id}
            for sr_raw in raw_saved:
                if not isinstance(sr_raw, dict):
                    raise ValueError("Invalid saved route entry")
                sr_id = sr_raw["route_id"]
                sr_name = sr_raw.get("name", sr_id)
                sr_area = sr_raw["area_id"]
                sr_idx = sr_raw["active_idx"]
                if sr_id in seen_rids or sr_area not in self._db.areas:
                    raise ValueError("Duplicate or invalid saved route")
                seen_rids.add(sr_id)
                sr_pts = tuple(
                    GpsWaypoint(**{k: v for k, v in row.items() if k in allowed_keys})
                    for row in sr_raw["waypoints"]
                )
                saved_list.append(GpsSavedRoute(sr_id, sr_name, sr_area, sr_idx, sr_pts))
            return GpsSnapshot(version, area, idx, points, route_id, route_name, tuple(saved_list))
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"Invalid GPS state file {self._path}: {exc}") from exc

    def _next_route_identity(self, state: GpsSnapshot, custom_name: str = "") -> tuple[str, str]:
        used_ids = {sr.route_id for sr in state.saved_routes}
        if state.waypoints:
            used_ids.add(state.route_id)
        used_names = {sr.name for sr in state.saved_routes}
        if state.waypoints:
            used_names.add(state.route_name)
        n = 1
        while f"route_{n:02d}" in used_ids or f"route_{n}" in used_ids or (not custom_name and f"路线 {n}" in used_names):
            n += 1
        rid = f"route_{n:02d}"
        rname = custom_name.strip() if custom_name.strip() else f"路线 {n}"
        return rid, rname

    def _publish(
        self,
        points: tuple[GpsWaypoint, ...],
        idx: int,
        *,
        route_id: str | None = None,
        route_name: str | None = None,
        saved_routes: tuple[GpsSavedRoute, ...] | None = None,
    ) -> GpsSnapshot:
        # Caller holds the lock. A failed write leaves both the published revision and cursor intact.
        old = self._state
        new = GpsSnapshot(
            old.gps_version + 1,
            points[0].area_id if points else None,
            idx,
            points,
            old.route_id if route_id is None else route_id,
            old.route_name if route_name is None else route_name,
            old.saved_routes if saved_routes is None else saved_routes,
        )
        if self._path is not None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self._path.parent,
                prefix=self._path.name + ".", suffix=".tmp", delete=False,
            )
            try:
                with tmp:
                    json.dump(new.to_api_dict(), tmp, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
                os.replace(tmp.name, self._path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
        self._state = new
        if old.target != new.target:
            self._reset_approach()
        return new

    def _reset_approach(self) -> None:
        self._min_seen_dist_m = math.inf
        self._last_player = None

    def get_snapshot(self) -> GpsSnapshot:
        with self._lock:
            return self._state

    @property
    def gps_version(self) -> int:
        return self.get_snapshot().gps_version

    def to_api_dict(self) -> dict[str, Any]:
        return self.get_snapshot().to_api_dict()

    def _append(self, waypoint: GpsWaypoint, *, fork_if_completed: bool = False) -> GpsWaypoint:
        with self._lock:
            state = self._state
            if fork_if_completed and state.completed and state.waypoints and state.active_area_id is not None:
                # Automatically archive the finished route cleanly and start an independent route at #1!
                archived = GpsSavedRoute(
                    state.route_id, state.route_name, state.active_area_id, state.active_idx, state.waypoints
                )
                kept = tuple(sr for sr in state.saved_routes if sr.route_id != state.route_id) + (archived,)
                new_id, new_name = self._next_route_identity(
                    GpsSnapshot(state.gps_version, None, 0, (), state.route_id, state.route_name, kept)
                )
                self._publish((waypoint,), 0, route_id=new_id, route_name=new_name, saved_routes=kept)
                return waypoint
            if state.active_area_id == waypoint.area_id:
                self._publish((*state.waypoints, waypoint), state.active_idx)
            else:
                self._publish((waypoint,), 0)
            return waypoint

    def add_waypoint_native(
        self,
        area_id: int,
        native_px: float,
        native_py: float,
        *,
        snap_poi_radius_px: float = 26.0,
        label: str = "",
        visible_only: bool = False,
        fork_if_completed: bool = False,
    ) -> GpsWaypoint:
        proj = self._db.areas[area_id].projection
        poi_id = None
        if not math.isfinite(snap_poi_radius_px):
            raise ValueError("Snap radius must be finite")
        if snap_poi_radius_px > 0:
            nearest = None
            best = snap_poi_radius_px
            act_groups = getattr(self._db, "active_groups", None) if visible_only else None
            for poi in self._db.pois_by_area.get(area_id, ()):
                if act_groups is not None and hasattr(poi, "group_id") and poi.group_id not in act_groups:
                    continue
                distance = math.hypot(poi.native_px - native_px, poi.native_py - native_py)
                if distance <= best and (nearest is None or distance < best) and not self._db.is_done(poi.id):
                    nearest, best = poi, distance
            if nearest is not None:
                native_px, native_py, label, poi_id = nearest.native_px, nearest.native_py, nearest.name, nearest.id
        wx, wz = proj.pixel_to_world(native_px, native_py)
        return self._append(
            GpsWaypoint(uuid4().hex, area_id, wx, wz, native_px, native_py, label, poi_id),
            fork_if_completed=fork_if_completed,
        )

    def add_waypoint_world(
        self,
        area_id: int,
        world_x: float,
        world_z: float,
        *,
        label: str = "",
        poi_id: str | None = None,
        fork_if_completed: bool = False,
    ) -> GpsWaypoint:
        px, py = self._db.areas[area_id].projection.world_to_pixel(world_x, world_z)
        return self._append(
            GpsWaypoint(uuid4().hex, area_id, world_x, world_z, px, py, label, poi_id),
            fork_if_completed=fork_if_completed,
        )

    def pop_last_waypoint(self) -> GpsWaypoint | None:
        with self._lock:
            return self.remove_waypoint(len(self._state.waypoints) - 1)

    def remove_waypoint(self, uid_or_idx: str | int) -> GpsWaypoint | None:
        with self._lock:
            state = self._state
            points = state.waypoints
            index = uid_or_idx
            if isinstance(index, str):
                index = next((i for i, p in enumerate(points) if p.uid == uid_or_idx), -1)
            if type(index) is not int or not 0 <= index < len(points):
                return None
            self._publish(points[:index] + points[index + 1:], state.active_idx - int(index < state.active_idx))
            return points[index]

    def clear_route(self) -> None:
        with self._lock:
            if self._state.waypoints:
                self._publish((), 0)

    def clear(self) -> None:
        self.clear_route()

    def restart_route(self) -> bool:
        """Reset current route back to Checkpoint #1 (`active_idx = 0`) so a completed or mid-run route replays cleanly."""
        with self._lock:
            state = self._state
            if not state.waypoints:
                return False
            if state.active_idx != 0:
                self._publish(state.waypoints, 0)
            else:
                self._reset_approach()
            return True

    def start_new_route(self, name: str = "") -> GpsSnapshot:
        """Archive current non-empty route as an independent slot and open a fresh empty route slot."""
        with self._lock:
            state = self._state
            kept = state.saved_routes
            if state.waypoints and state.active_area_id is not None:
                archived = GpsSavedRoute(
                    state.route_id, state.route_name, state.active_area_id, state.active_idx, state.waypoints
                )
                kept = tuple(sr for sr in kept if sr.route_id != state.route_id) + (archived,)
            elif not name.strip():
                return state
            temp_state = GpsSnapshot(state.gps_version, None, 0, (), state.route_id, state.route_name, kept)
            new_id, new_name = self._next_route_identity(temp_state, name)
            return self._publish((), 0, route_id=new_id, route_name=new_name, saved_routes=kept)

    def switch_route(self, target_id_or_step: str | int = 1, *, restart_if_completed: bool = False) -> bool:
        """Switch between independent saved routes (by exact `route_id` string or integer cycle offset like `+1`)."""
        with self._lock:
            state = self._state
            if not state.saved_routes:
                return False

            pool: list[GpsSavedRoute] = list(state.saved_routes)
            if state.waypoints and state.active_area_id is not None:
                pool.append(
                    GpsSavedRoute(state.route_id, state.route_name, state.active_area_id, state.active_idx, state.waypoints)
                )
            pool.sort(key=lambda r: _route_sort_key(r.route_id))

            chosen: GpsSavedRoute | None = None
            if isinstance(target_id_or_step, str):
                if target_id_or_step == state.route_id and state.waypoints:
                    return True
                chosen = next((r for r in pool if r.route_id == target_id_or_step), None)
            elif type(target_id_or_step) is int:
                cur_pos = next((i for i, r in enumerate(pool) if r.route_id == state.route_id), -1)
                nxt_pos = (0 if cur_pos < 0 else (cur_pos + target_id_or_step)) % len(pool)
                cand = pool[nxt_pos]
                if cand.route_id == state.route_id and len(pool) > 1:
                    cand = pool[(nxt_pos + 1) % len(pool)]
                chosen = cand

            if chosen is None:
                return False

            others = tuple(r for r in pool if r.route_id != chosen.route_id)
            next_idx = 0 if (restart_if_completed and chosen.completed) else chosen.active_idx
            self._publish(
                chosen.waypoints,
                next_idx,
                route_id=chosen.route_id,
                route_name=chosen.name,
                saved_routes=others,
            )
            return True

    def delete_current_route(self) -> GpsSnapshot:
        """Delete the active route slot; if other independent routes exist, switch cleanly to the most recent one."""
        with self._lock:
            state = self._state
            if not state.saved_routes:
                if state.waypoints:
                    return self._publish((), 0, route_id="route_1", route_name="路线 1", saved_routes=())
                return state
            ordered = sorted(state.saved_routes, key=lambda r: _route_sort_key(r.route_id))
            nxt = ordered[-1]
            rem = tuple(r for r in ordered[:-1])
            return self._publish(
                nxt.waypoints,
                nxt.active_idx,
                route_id=nxt.route_id,
                route_name=nxt.name,
                saved_routes=rem,
            )

    def rename_current_route(self, new_name: str) -> bool:
        clean = new_name.strip()
        if not clean:
            return False
        with self._lock:
            state = self._state
            if clean == state.route_name:
                return True
            self._publish(state.waypoints, state.active_idx, route_name=clean)
            return True

    def set_active_index(self, idx: int) -> bool:
        """Select a zero-based waypoint, including a previously reached waypoint."""
        with self._lock:
            state = self._state
            if type(idx) is not int or not 0 <= idx < len(state.waypoints):
                return False
            if idx != state.active_idx:
                self._publish(state.waypoints, idx)
            return True

    def load_from_preset_route(
        self, area_id: int, route_dict: dict, max_points: int = 60, *, stroke_index: int | None = None
    ) -> GpsSnapshot:
        if type(max_points) is not int or max_points < 1:
            raise ValueError("max_points must be a positive integer")
        title = str(route_dict.get("name") or "").strip()
        name = f"预设·{title}" if title else ""
        if stroke_index is not None:
            strokes = route_dict["strokes"]
            if type(stroke_index) is not int or not 0 <= stroke_index < len(strokes):
                raise IndexError("预设路径编号超出范围")
            stroke = strokes[stroke_index]
            label = str(stroke.get("label") or stroke_index + 1).strip() or str(stroke_index + 1)
            short_title = re.sub(r"[（(]\s*\d+\s*条(?:短线)?\s*[）)]$", "", title).strip()
            short_title = re.sub(r"\s*·\s*", "·", short_title).removesuffix("定向路线").removesuffix("路线").strip()
            suffix = f"第 {label} 条" if label.isdecimal() else label
            name = f"预设·{short_title or '扫图'} · {suffix}"
            route_dict = {**route_dict, "strokes": [{**stroke, "label": label}]}

        proj = self._db.areas[area_id].projection
        with self._lock:
            state = self._state
            existing = state if name and state.active_area_id == area_id and state.route_name == name else next(
                (r for r in state.saved_routes if r.area_id == area_id and r.name == name), None
            )
            points = existing.waypoints if existing else ()
            # Legacy whole-route callers can explicitly request a different sampling budget.
            if existing is None or (stroke_index is None and max_points != 60):
                vertices = _preset_vertices(route_dict, max_points)
                if vertices != [(p.npx, p.npy, p.label) for p in points]:
                    points = tuple(GpsWaypoint(uuid4().hex, area_id, *proj.pixel_to_world(x, y), x, y, label)
                                   for x, y, label in vertices)
            if existing is state:
                if points is not state.waypoints:
                    return self._publish(points, 0)
                self.restart_route()
                return self._state
            if not points and not state.waypoints:
                return state
            kept = state.saved_routes
            if state.waypoints and state.active_area_id is not None:
                archived = GpsSavedRoute(
                    state.route_id, state.route_name, state.active_area_id, state.active_idx, state.waypoints
                )
                kept = tuple(sr for sr in kept if sr.route_id != state.route_id) + (archived,)
            if existing:
                return self._publish(points, 0, route_id=existing.route_id, route_name=name,
                                     saved_routes=tuple(r for r in kept if r.route_id != existing.route_id))
            temp_state = GpsSnapshot(state.gps_version, None, 0, (), state.route_id, state.route_name, kept)
            new_id, new_name = self._next_route_identity(temp_state, name)
            return self._publish(points, 0, route_id=new_id, route_name=new_name, saved_routes=kept)

    def update_player_position(
        self, area_id: int, player_wx: float, player_wz: float, *,
        done_poi_ids: set[str] | None = None, arrive_radius_m: float = 10.5,
    ) -> dict | None:
        with self._lock:
            state = self._state
            wp = state.target
            if wp is None or area_id != state.active_area_id:
                self._reset_approach()
                return None
            if not (math.isfinite(player_wx) and math.isfinite(player_wz)):
                self._reset_approach()
                return None
            if not math.isfinite(arrive_radius_m) or arrive_radius_m < 0:
                raise ValueError("Arrival radius must be finite and non-negative")
            dx, dz = player_wx - wp.world_x, player_wz - wp.world_z
            distance = math.hypot(dx, dz)
            reached = distance <= arrive_radius_m or (
                distance <= 48.0 and wp.poi_id is not None and done_poi_ids is not None and wp.poi_id in done_poi_ids
            )
            idx = state.active_idx
            if (not reached and self._last_player is not None and idx + 1 < len(state.waypoints)
                    and self._min_seen_dist_m <= 18.0 and distance > self._min_seen_dist_m + 3.5):
                nxt = state.waypoints[idx + 1]
                sx, sz = nxt.world_x - wp.world_x, nxt.world_z - wp.world_z
                last_x, last_z = self._last_player
                along = dx * sx + dz * sz
                previous_distance = math.hypot(last_x - wp.world_x, last_z - wp.world_z)
                next_distance = math.hypot(player_wx - nxt.world_x, player_wz - nxt.world_z)
                previous_next_distance = math.hypot(last_x - nxt.world_x, last_z - nxt.world_z)
                reached = (
                    0 < along <= sx * sx + sz * sz
                    and (player_wx - last_x) * sx + (player_wz - last_z) * sz > 0
                    and distance > previous_distance and next_distance < previous_next_distance
                )
            if not reached:
                self._min_seen_dist_m = min(distance, self._min_seen_dist_m)
                self._last_player = player_wx, player_wz
                return None
            new = self._publish(state.waypoints, idx + 1)
            if new.target is not None:
                # Closely spaced checkpoints can share an approach sample. Emit just one event per fix.
                self._min_seen_dist_m = math.hypot(player_wx - new.target.world_x, player_wz - new.target.world_z)
                self._last_player = player_wx, player_wz
            return {
                "event": "route_completed" if new.completed else "waypoint_reached",
                "reached_index": idx,
                "next_index": None if new.completed else idx + 1,
                "total_waypoints": len(new.waypoints),
                "next_label": (new.target.label or f"检查点 {idx + 2}") if new.target is not None else "",
                "next_dist_m": (
                    math.hypot(player_wx - new.target.world_x, player_wz - new.target.world_z)
                    if new.target is not None
                    else None
                ),
                "waypoint": asdict(wp),
                "gps_version": new.gps_version,
            }

    def compute_minimap_overlay(
        self, area_id: int, player_wx: float, player_wz: float, vw: int, vh: int, *,
        mm_px_per_native: float | None = None,
        minimap_center: tuple[float, float] | None = None,
        minimap_scale: float | None = None,
    ) -> dict | None:
        """Raw target is a center-relative offset. Clipped target and segment are viewport coordinates."""
        state = self.get_snapshot()
        wp = state.target
        if (wp is None or state.active_area_id != area_id or vw <= 0 or vh <= 0
                or not all(math.isfinite(v) for v in (vw, vh, player_wx, player_wz))):
            return None
        proj = self._db.areas[area_id].projection
        height_scale = float(minimap_scale) if (minimap_scale is not None and minimap_scale > 0) else (vh / 1080.0)
        scale = (height_scale / (0.58 * proj.scale)) if mm_px_per_native is None else mm_px_per_native
        if not math.isfinite(scale) or scale <= 0:
            raise ValueError("mm_px_per_native must be finite and positive")
        if minimap_center is not None and minimap_center[0] > 0 and minimap_center[1] > 0:
            cx, cy = float(minimap_center[0]), float(minimap_center[1])
        else:
            cx, cy = 145.5 * vw / 1920.0, 123.5 * height_scale
        radius = 85.0 * height_scale
        px, py = proj.world_to_pixel(player_wx, player_wz)
        tx, ty = (wp.native_px - px) * scale, (wp.native_py - py) * scale
        length = math.hypot(tx, ty)
        ux, uy = (tx / length, ty / length) if length else (0.0, 0.0)
        segment = None
        if state.active_idx + 1 < len(state.waypoints):
            nxt = state.waypoints[state.active_idx + 1]
            clipped = _clip_segment(tx, ty, (nxt.native_px - px) * scale, (nxt.native_py - py) * scale, radius)
            if clipped is not None:
                ax, ay, bx, by = clipped
                segment = cx + ax, cy + ay, cx + bx, cy + by
        return {
            "cx": cx, "cy": cy, "r_clip": radius, "tx_raw": tx, "ty_raw": ty,
            "tx_clip": cx + ux * min(length, radius), "ty_clip": cy + uy * min(length, radius),
            "in_disc": length <= radius, "dir_x": ux, "dir_y": uy,
            "dist_m": math.hypot(wp.world_x - player_wx, wp.world_z - player_wz),
            "active_index": state.active_idx + 1, "total_count": len(state.waypoints),
            "label": wp.label, "next_segment": segment,
        }
