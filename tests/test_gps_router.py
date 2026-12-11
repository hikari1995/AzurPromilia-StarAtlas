"""GPS regression tests. All route and progress files are inside a TemporaryDirectory."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
import json
import math
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ap_map_overlay.database import MapDatabase, MapProjection
from ap_map_overlay.gps_router import GpsNavigator


class TestGpsNavigator(unittest.TestCase):
    def setUp(self):
        self.sandbox = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="ap_gps_")))
        self.path = self.sandbox / "state" / "gps_route.json"
        self.proj = MapProjection(1000, 1000, 500.0, 500.0, 0, 0, 0)
        self.rotated = MapProjection(800, 800, 200.0, 200.0, -30, 7, 180)
        self.done = {"finished"}
        self.db = SimpleNamespace(
            areas={1: SimpleNamespace(projection=self.proj), 2: SimpleNamespace(projection=self.rotated)},
            pois_by_area={}, is_done=self.done.__contains__,
        )
        self.nav = GpsNavigator(self.db, self.path)

    def add(self, x, z=0.0, **kwargs):
        return self.nav.add_waypoint_world(1, x, z, **kwargs)

    def report(self, x, z=0.0, **kwargs):
        return self.nav.update_player_position(1, x, z, **kwargs)

    def test_nearest_unfinished_native_poi_and_radius(self):
        def poi(pid, x, y):
            return SimpleNamespace(id=pid, name=pid + "宝箱", native_px=x, native_py=y)

        self.db.pois_by_area[1] = [poi("far", 124, 100), poi("finished", 100, 100), poi("near", 103, 104)]
        self.db.pois_by_area[2] = [poi("other", 100, 100)]
        for radius, expected in [(26, "near"), (5, "near"), (4.99, None), (0, None), (-1, None)]:
            with self.subTest(radius=radius):
                point = self.nav.add_waypoint_native(1, 100, 100, snap_poi_radius_px=radius, label="手动")
                self.assertEqual(point.poi_id, expected)
                self.assertEqual(point.label, "near宝箱" if expected else "手动")
                native = (103, 104) if expected else (100, 100)
                self.assertEqual((point.native_px, point.native_py), native)
                self.assertEqual((point.world_x, point.world_z), self.proj.pixel_to_world(*native))
        point = self.nav.add_waypoint_world(2, -18, 6, label="另一区域", poi_id="manual")
        self.assertEqual((point.native_px, point.native_py), self.rotated.world_to_pixel(-18, 6))
        state = self.nav.get_snapshot()
        self.assertEqual((state.active_idx, state.active_area_id, state.waypoints), (0, 2, (point,)))
        point = self.nav.add_waypoint_native(1, 103, 104)
        self.assertEqual(self.nav.get_snapshot().waypoints, (point,))

    def test_direct_arrival_and_completed_route(self):
        first, second = self.add(0), self.add(100)
        self.assertIsNone(self.nav.update_player_position(2, 0, 0))
        self.assertIsNone(self.report(-10.5001))
        self.assertEqual(self.nav.gps_version, 2)
        event = self.report(-10.5)
        self.assertEqual((event["event"], event["reached_index"], event["next_index"]), ("waypoint_reached", 0, 1))
        self.assertEqual(event["waypoint"]["uid"], first.uid)
        self.assertEqual(self.nav.compute_minimap_overlay(1, 0, 0, 1920, 1080)["active_index"], 2)
        event = self.report(100)
        self.assertEqual((event["event"], event["reached_index"], event["next_index"]), ("route_completed", 1, None))
        self.assertEqual(event["waypoint"]["uid"], second.uid)
        self.assertTrue(self.nav.get_snapshot().completed)
        self.assertIsNone(self.report(100))
        self.assertEqual(self.nav.gps_version, 4)
        self.assertIsNone(self.nav.compute_minimap_overlay(1, 100, 0, 1920, 1080))
        third = self.add(200)
        self.assertEqual(self.nav.get_snapshot().target, third)

    def test_done_poi_requires_current_binding_and_proximity(self):
        self.add(0, poi_id="first")
        self.add(30, poi_id="second")
        self.assertIsNone(self.report(30, done_poi_ids={"second"}))
        self.assertIsNone(self.report(48.001, done_poi_ids={"first"}))
        self.assertIsNone(self.report(48))
        event = self.report(48, done_poi_ids={"first", "second"})
        self.assertEqual(event["reached_index"], 0)
        self.assertFalse(self.nav.get_snapshot().completed)
        self.assertEqual(self.report(48, done_poi_ids={"second"})["event"], "route_completed")

    def test_flyby_thresholds_and_forward_projection(self):
        # 18 m lateral clearance is outside the arrival circle. Both samples miss the target.
        self.add(0)
        self.add(100)
        self.assertIsNone(self.report(0, 18))
        self.assertIsNone(self.report(11, 18))  # receding by only 3.095 m
        event = self.report(20, 18)
        self.assertEqual((event["reached_index"], event["next_index"]), (0, 1))
        self.assertIsNone(self.report(123, 18))  # no successor at the final point

    def test_flyby_rejects_wrong_direction_and_stale_history(self):
        cases = [
            ((0, 18.01), (26, 18.01)),  # never close enough
            ((0, 16), (-25, 16)),       # wrong side of checkpoint
            ((0, 16), (0, 35)),         # perpendicular
            ((2, 16), (1, 40)),         # still over the segment but moving backwards
            ((0, 16), (5, 60)),         # increased projected x but moving away from next target
            ((0, 16), (101, 16)),       # beyond the next endpoint
        ]
        for samples in cases:
            with self.subTest(samples=samples):
                self.nav.clear_route()
                self.add(0)
                self.add(100)
                for x, z in samples:
                    self.assertIsNone(self.report(x, z))
        self.nav.clear_route()
        self.add(0)
        self.add(100)
        self.report(0, 16)
        self.nav.update_player_position(2, 0, 0)
        self.assertIsNone(self.report(25, 16))
        self.report(0, 16)
        self.nav.pop_last_waypoint()
        self.add(0)
        self.assertIsNone(self.report(25, 16))  # coincident successor has no direction

    def test_close_checkpoints_share_one_fix_without_skipping_events(self):
        self.add(0)
        self.add(16)
        self.add(120)
        self.assertEqual(self.report(0)["reached_index"], 0)
        self.assertEqual(self.nav.get_snapshot().active_idx, 1)
        # The previous fix was 16 m from the newly active checkpoint.
        self.assertEqual(self.report(40, 2)["reached_index"], 1)
        self.assertEqual(self.nav.get_snapshot().active_idx, 2)
        self.assertIsNone(self.report(40, 2))

    def test_edit_indices_and_snapshot_isolation(self):
        a, b, c = self.add(1), self.add(2), self.add(3)
        initial = self.nav.get_snapshot()
        self.assertTrue(self.nav.set_active_index(1))
        self.assertTrue(self.nav.set_active_index(1))
        self.assertFalse(self.nav.set_active_index(3))
        self.assertIsNone(self.nav.remove_waypoint(-1))
        self.assertIsNone(self.nav.remove_waypoint("unknown"))
        self.assertEqual(self.nav.gps_version, 4)
        self.assertEqual(self.nav.remove_waypoint(a.uid), a)
        self.assertEqual(self.nav.get_snapshot().target, b)
        self.assertEqual(self.nav.remove_waypoint(0), b)
        self.assertEqual(self.nav.get_snapshot().target, c)
        wire = self.nav.to_api_dict()
        wire["waypoints"][0]["label"] = "changed"
        self.assertEqual(self.nav.get_snapshot().target.label, "")
        self.assertEqual(self.nav.pop_last_waypoint(), c)
        self.assertIsNone(self.nav.pop_last_waypoint())
        self.assertEqual(self.nav.get_snapshot().active_area_id, None)
        self.assertEqual(initial.waypoints, (a, b, c))
        with self.assertRaises(FrozenInstanceError):
            initial.waypoints[0].world_x = 999
        self.assertIsNone(self.report(0))

    def test_minimap_default_scale_and_live_override(self):
        self.nav.add_waypoint_world(2, -24, 15, label="转弯")
        # At 180 degrees (6,8) world metres maps to (-24,+32) native pixels.
        for w, h in [(1920, 1080), (2560, 1440), (2560, 1080)]:
            with self.subTest(w=w, h=h):
                g = self.nav.compute_minimap_overlay(2, -30, 7, w, h)
                scale = (h / 1080) / (0.58 * 4)
                self.assertAlmostEqual(g["cx"], 145.5 * w / 1920)
                self.assertAlmostEqual(g["cy"], 123.5 * h / 1080)
                self.assertAlmostEqual(g["r_clip"], 85 * h / 1080)
                self.assertAlmostEqual(g["tx_raw"], -24 * scale)
                self.assertAlmostEqual(g["ty_raw"], 32 * scale)
                self.assertTrue(g["in_disc"])
                self.assertAlmostEqual(g["tx_clip"], g["cx"] - 24 * scale)
                self.assertAlmostEqual(g["ty_clip"], g["cy"] + 32 * scale)
                self.assertEqual((g["active_index"], g["total_count"], g["label"]), (1, 1, "转弯"))
                self.assertAlmostEqual(g["dist_m"], 10)
                self.assertAlmostEqual(g["dir_x"], -0.6)
                self.assertAlmostEqual(g["dir_y"], 0.8)
                self.assertIsNone(g["next_segment"])
                g = self.nav.compute_minimap_overlay(2, -30, 7, w, h, mm_px_per_native=5.0)
                self.assertFalse(g["in_disc"])
                self.assertAlmostEqual(g["tx_clip"], g["cx"] - 0.6 * g["r_clip"])
                self.assertAlmostEqual(g["ty_clip"], g["cy"] + 0.8 * g["r_clip"])
        g = self.nav.compute_minimap_overlay(2, -24, 15, 1920, 1080)
        self.assertEqual((g["dir_x"], g["dir_y"], g["dist_m"]), (0, 0, 0))
        self.assertEqual((g["tx_clip"], g["ty_clip"]), (g["cx"], g["cy"]))
        self.assertIsNone(self.nav.compute_minimap_overlay(1, 0, 0, 1920, 1080))

    def test_analytic_segment_intersections(self):
        # Rotate a line with perpendicular distance 51 and half-chord 68 about the origin.
        def on_line(t):
            return (0.6 * t - 0.8 * 51, 0.8 * t + 0.6 * 51)

        cases = [
            (on_line(-200), on_line(200), (on_line(-68), on_line(68))),
            (on_line(200), on_line(-200), (on_line(68), on_line(-68))),
            (on_line(0), on_line(1), (on_line(0), on_line(1))),
            (on_line(-200), on_line(9), (on_line(-68), on_line(9))),
            (on_line(9), on_line(200), (on_line(9), on_line(68))),
            ((-120, 85), (120, 85), ((0, 85), (0, 85))),
            ((85, 0), (90, 0), ((85, 0), (85, 0))),
            ((3, 4), (3, 4), ((3, 4), (3, 4))),
            ((86, 0), (86, 0), None),
            (on_line(90), on_line(150), None),
            ((-120, 85.001), (120, 85.001), None),
        ]
        for start, end, expected in cases:
            with self.subTest(start=start, end=end):
                self.nav.clear_route()
                for x, y in (start, end):
                    self.nav.add_waypoint_native(1, 500 + x, 500 + y, snap_poi_radius_px=0)
                g = self.nav.compute_minimap_overlay(1, 0, 0, 1920, 1080, mm_px_per_native=1)
                if expected is None:
                    self.assertIsNone(g["next_segment"])
                else:
                    ax, ay, bx, by = g["next_segment"]
                    for actual, relative in zip(((ax, ay), (bx, by)), expected):
                        self.assertAlmostEqual(actual[0] - g["cx"], relative[0], places=9)
                        self.assertAlmostEqual(actual[1] - g["cy"], relative[1], places=9)
                    self.assertLessEqual(math.hypot(ax - g["cx"], ay - g["cy"]), 85 + 1e-9)
                    self.assertLessEqual(math.hypot(bx - g["cx"], by - g["cy"]), 85 + 1e-9)

    def test_preset_preserves_turns_and_stroke_boundaries(self):
        route = {"name": "巡航", "strokes": [
            {"label": "转弯", "points_native": [(0, 0), (1, 0), (2, 0), (2, 0), (2, 1), (2, 2)]},
            {"points_native": [(200, 20), (201, 20), (202, 20)]},
        ]}
        state = self.nav.load_from_preset_route(1, route, max_points=5)
        expected = [(0, 0), (2, 0), (2, 2), (200, 20), (202, 20)]
        self.assertEqual([(p.native_px, p.native_py) for p in state.waypoints], expected)
        self.assertEqual([p.label for p in state.waypoints], ["转弯"] * 3 + ["巡航"] * 2)
        self.assertEqual((state.gps_version, state.active_idx), (1, 0))
        for limit in [1, 2, 3]:
            state = self.nav.load_from_preset_route(2, route, max_points=limit)
            self.assertEqual(len(state.waypoints), limit)
            self.assertEqual(state.waypoints[0].native_px, 0)
            if limit > 1:
                self.assertEqual(state.waypoints[-1].native_px, 202)
        self.assertFalse(self.nav.load_from_preset_route(1, {"strokes": []}).waypoints)

    def test_import_only_selected_stroke_and_shorten_real_preset_names(self):
        db = MapDatabase(state_file=self.sandbox / "progress.json")
        nav = GpsNavigator(db, self.path)
        tested = 0
        for aid, routes in db.routes_by_area.items():
            for route in routes:
                for i, stroke in enumerate(route["strokes"]):
                    with self.subTest(route=route["name"], i=i):
                        snap = nav.load_from_preset_route(aid, route, stroke_index=i)
                        raw = [tuple(xy) for xy in stroke["points_native"]]
                        pts = [(wp.npx, wp.npy) for wp in snap.waypoints]
                        self.assertEqual((pts[0], pts[-1]), (raw[0], raw[-1]))
                        self.assertLessEqual(len(pts), 60)
                        source = iter(raw)
                        self.assertTrue(all(any(xy == vertex for xy in source) for vertex in pts))
                        label = str(stroke["label"])
                        self.assertEqual({wp.label for wp in snap.waypoints}, {label})
                        suffix = f"第 {label} 条" if label.isdecimal() else label
                        self.assertTrue(snap.route_name.endswith(f" · {suffix}"))
                        self.assertNotIn("（", snap.route_name)
                        if route["name"] == "新芽山谷 · 可选 Boss 路线（2 条）":
                            self.assertEqual(snap.route_name, f"预设·新芽山谷·可选 Boss · {label}")
                        if route["name"] == "新芽山谷 · 完整扫图（3 条）":
                            self.assertEqual(snap.route_name, f"预设·新芽山谷·完整扫图 · 第 {label} 条")
                        tested += 1
        self.assertEqual(tested, 43)  # 40 stored strokes plus the three daily runs

    def test_reimport_reuses_active_and_saved_stroke_atomically_after_reload(self):
        route = {"name": "巡航", "strokes": [
            {"points_native": [(0, 0), (15, 10)]},
            {"label": "B2", "points_native": [(800, 900), (900, 900)]},
        ]}
        first = self.nav.load_from_preset_route(1, route, stroke_index=0)
        self.assertEqual(first.route_name, "预设·巡航 · 第 1 条")
        self.nav.set_active_index(1)
        again = self.nav.load_from_preset_route(1, route, stroke_index=0)
        self.assertEqual((again.route_id, again.active_idx, again.saved_routes), (first.route_id, 0, ()))
        self.assertEqual(again.waypoints, first.waypoints)
        self.nav.set_active_index(1)
        other = self.nav.load_from_preset_route(1, route, stroke_index=1)
        self.nav.set_active_index(1)
        nav = GpsNavigator(self.db, self.path)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: nav.load_from_preset_route(1, route, stroke_index=0), range(12)))
        for result in results:
            self.assertEqual((result.route_id, result.active_idx, result.waypoints), (first.route_id, 0, first.waypoints))
            self.assertEqual([(r.route_id, r.active_idx) for r in result.saved_routes], [(other.route_id, 1)])
        self.assertEqual(GpsNavigator(self.db, self.path).get_snapshot(), results[-1])
        different_area = nav.load_from_preset_route(2, route, stroke_index=0)
        self.assertNotEqual(different_area.route_id, first.route_id)
        self.assertEqual(different_area.route_name, first.route_name)

    def test_out_of_range_stroke_preserves_live_and_persisted_state(self):
        self.add(1)
        before = self.nav.get_snapshot()
        original = self.path.read_bytes()
        route = {"name": "巡航", "strokes": [{"points_native": [(3, 4)]}]}
        for index in (-1, 1, 300):
            with self.subTest(index=index), self.assertRaises(IndexError):
                self.nav.load_from_preset_route(1, route, stroke_index=index)
        self.assertEqual(self.nav.get_snapshot(), before)
        self.assertEqual(self.path.read_bytes(), original)

    def test_offline_database_and_all_built_in_routes(self):
        progress = self.sandbox / "progress.json"
        progress.write_text('{"done_map":{}}', encoding="utf-8")
        db = MapDatabase(state_file=progress)
        initial_progress = progress.read_bytes()
        self.assertEqual(json.loads(initial_progress)["done_map"], {})
        nav = GpsNavigator(db, self.path)
        routes = [(aid, r) for aid, group in db.routes_by_area.items() for r in group]
        self.assertEqual(len(routes), 10)
        for aid, route in routes:
            with self.subTest(route=route["name"]):
                state = nav.load_from_preset_route(aid, route)
                self.assertLessEqual(len(state.waypoints), 60)
                self.assertEqual(state.waypoints[0].native_px, route["strokes"][0]["points_native"][0][0])
                self.assertEqual(state.waypoints[-1].native_py, route["strokes"][-1]["points_native"][-1][1])
                for p in state.waypoints:
                    px, py = db.areas[aid].projection.world_to_pixel(p.world_x, p.world_z)
                    self.assertAlmostEqual(px, p.native_px)
                    self.assertAlmostEqual(py, p.native_py)
        poi = db.pois_by_area[200000][0]
        hit = nav.add_waypoint_native(200000, poi.native_px, poi.native_py)
        self.assertEqual((hit.poi_id, hit.label), (poi.id, poi.name))
        self.assertEqual(progress.read_bytes(), initial_progress)

    def test_shared_preset_endpoint_is_a_single_checkpoint(self):
        route = {"strokes": [
            {"points_native": []},
            {"points_native": [(10, 10), (20, 10)]},
            {"points_native": [(20, 10), (20, 10)]},
            {"points_native": []},
            {"points_native": [(20, 10), (20, 20)]},
        ]}
        state = self.nav.load_from_preset_route(1, route)
        self.assertEqual([(p.native_px, p.native_py) for p in state.waypoints], [(10, 10), (20, 10), (20, 20)])

    def test_disk_round_trip_and_write_failure(self):
        a, b = self.add(1, label="桥"), self.add(2)
        self.nav.set_active_index(1)
        before = self.nav.get_snapshot()
        self.assertEqual(GpsNavigator(self.db, self.path).get_snapshot(), before)
        with patch("ap_map_overlay.gps_router.os.replace", side_effect=OSError("write failed")):
            with self.assertRaises(OSError):
                self.report(2)
        self.assertEqual(self.nav.get_snapshot(), before)
        self.assertEqual(GpsNavigator(self.db, self.path).get_snapshot(), before)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.report(2)
        restored = GpsNavigator(self.db, self.path)
        self.assertTrue(restored.get_snapshot().completed)
        self.assertIsNone(restored.update_player_position(1, 2, 0))
        restored.set_active_index(0)
        self.assertEqual(restored.get_snapshot().target, a)
        restored.remove_waypoint(b.uid)
        restored.clear_route()
        self.assertEqual(restored.to_api_dict(), json.loads(self.path.read_text(encoding="utf-8")))
        self.assertEqual(GpsNavigator(self.db, self.path).get_snapshot(), restored.get_snapshot())

    def test_invalid_inputs_preserve_route(self):
        self.add(0)
        initial = self.nav.get_snapshot()
        with self.assertRaises(KeyError):
            self.nav.add_waypoint_native(404, 0, 0)
        with self.assertRaises(ValueError):
            self.add(float("nan"))
        with self.assertRaises(ValueError):
            self.nav.load_from_preset_route(1, {"strokes": []}, max_points=0)
        with self.assertRaises(ValueError):
            self.nav.load_from_preset_route(1, {"strokes": [{"points_native": [(0, 0), (0, math.inf)]}]})
        self.assertIsNone(self.report(math.nan))
        with self.assertRaises(ValueError):
            self.report(0, arrive_radius_m=-1)
        for invalid in (0, -1, math.inf, math.nan):
            with self.assertRaises(ValueError):
                self.nav.compute_minimap_overlay(1, 0, 0, 100, 100, mm_px_per_native=invalid)
        self.assertIsNone(self.nav.compute_minimap_overlay(1, 0, 0, 0, 1080))
        self.assertEqual(self.nav.get_snapshot(), initial)
        for content in ("{", json.dumps({**self.nav.to_api_dict(), "active_idx": 99})):
            self.path.write_text(content, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Invalid GPS state"):
                GpsNavigator(self.db, self.path)
            self.assertEqual(self.path.read_text(encoding="utf-8"), content)

    def test_memory_only_and_concurrent_snapshots(self):
        memory = GpsNavigator(self.db, None)
        memory.add_waypoint_world(1, 1, 2)
        self.assertFalse(self.path.exists())

        def insert(i):
            w = self.add(i)
            snap = self.nav.get_snapshot()
            self.assertIn(w, snap.waypoints)
            self.assertEqual(snap.gps_version, len(snap.waypoints))
            return w.uid

        with ThreadPoolExecutor(max_workers=6) as pool:
            ids = set(pool.map(insert, range(24)))
        self.assertEqual(len(ids), 24)
        self.assertEqual(self.nav.gps_version, 24)
        self.assertEqual(GpsNavigator(self.db, self.path).get_snapshot(), self.nav.get_snapshot())

    def test_restart_and_independent_multi_routes(self):
        # 1. Build Route 1 (2 checkpoints) and complete it
        w1 = self.nav.add_waypoint_world(1, 0.0, 0.0, label="矿点A", fork_if_completed=True)
        w2 = self.nav.add_waypoint_world(1, 50.0, 0.0, label="矿点B", fork_if_completed=True)
        self.report(0.0, 0.0)
        ev_done = self.report(50.0, 0.0)
        self.assertEqual(ev_done["event"], "route_completed")
        self.assertTrue(self.nav.get_snapshot().completed)
        r1_id = self.nav.get_snapshot().route_id

        # 2. One-click restart_route() resets active_idx -> 0 while preserving all waypoints!
        self.assertTrue(self.nav.restart_route())
        s_restarted = self.nav.get_snapshot()
        self.assertFalse(s_restarted.completed)
        self.assertEqual((s_restarted.active_idx, s_restarted.target), (0, w1))

        # Complete Route 1 again, then verify fork_if_completed=True automatically archives Route 1 & starts independent Route 2!
        self.report(0.0, 0.0)
        self.report(50.0, 0.0)
        self.assertTrue(self.nav.get_snapshot().completed)

        w_new1 = self.nav.add_waypoint_world(1, 200.0, 120.0, label="新线起点", fork_if_completed=True)
        w_new2 = self.nav.add_waypoint_world(1, 260.0, 140.0, label="新线第2站", fork_if_completed=True)
        s_r2 = self.nav.get_snapshot()
        self.assertNotEqual(s_r2.route_id, r1_id)
        self.assertEqual(s_r2.waypoints, (w_new1, w_new2))
        self.assertEqual(s_r2.active_idx, 0)
        self.assertEqual(len(s_r2.saved_routes), 1)
        self.assertEqual(s_r2.saved_routes[0].waypoints, (w1, w2))
        r2_api = s_r2.to_api_dict()
        self.assertEqual((r2_api["route_slot_index"], r2_api["route_slot_count"]), (2, 2))
        self.assertEqual([r["name"] for r in r2_api["routes"]], ["路线 1", "路线 2"])

        # 3. Manual start_new_route() mid-run archives Route 2 cleanly and opens empty Route 3
        s_r3_empty = self.nav.start_new_route("刷蝶专线")
        self.assertEqual((s_r3_empty.waypoints, s_r3_empty.route_name, len(s_r3_empty.saved_routes)), ((), "刷蝶专线", 2))
        w_r3 = self.nav.add_waypoint_world(2, -10.0, 5.0, label="蝶谷")
        self.assertEqual(self.nav.get_snapshot().waypoints, (w_r3,))

        # 4. Switch back to Route 1 with restart_if_completed=True -> instant replay of Route 1, while Route 2 & 3 stay intact!
        self.assertTrue(self.nav.switch_route(r1_id, restart_if_completed=True))
        s_back1 = self.nav.get_snapshot()
        self.assertEqual((s_back1.route_id, s_back1.active_idx, s_back1.waypoints), (r1_id, 0, (w1, w2)))
        self.assertEqual(len(s_back1.saved_routes), 2)
        b1_api = s_back1.to_api_dict()
        self.assertEqual((b1_api["route_slot_index"], b1_api["route_slot_count"]), (1, 3))

        # 5. Disk round-trip preserves all 3 independent routes losslessly; delete_current_route falls back to remaining route
        reloaded = GpsNavigator(self.db, self.path)
        self.assertEqual(reloaded.get_snapshot(), s_back1)
        after_del = reloaded.delete_current_route()
        self.assertEqual(len(after_del.saved_routes), 1)
        self.assertTrue(len(after_del.waypoints) >= 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
