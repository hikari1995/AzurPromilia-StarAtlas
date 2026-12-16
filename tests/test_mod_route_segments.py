import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ap_map_overlay.feature_modules import override_modules
from ap_map_overlay.gps_router import GpsNavigator
from ap_map_overlay.gpu_overlay_controller import D3D11FrameLockedOverlay
from ap_map_overlay.modules.route_segments import select_segment
from ap_map_overlay.qt_overlay import MoonlightTransparentOverlay
from ap_map_overlay.vision_engine import VisionSnapshot
from tests.route_module_support import RouteTestCase
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QImage, QPainter


class SegmentTests(RouteTestCase):
    def build_route(self):
        self.add(100)
        self.add(200)
        self.post("segment/break")
        self.add(800)
        self.add(900)
        return self.gps.get_snapshot()

    def test_break_select_round_trip_and_old_json(self):
        self.post("segment/break", status=400)
        self.add(100)
        old = json.loads(self.path.read_text(encoding="utf-8"))
        for key in ("segments", "segment_break_pending", "at_transfer"):
            old.pop(key, None)
        old["waypoints"][0].pop("segment_id", None)
        self.path.write_text(json.dumps(old), encoding="utf-8")
        self.assertEqual(GpsNavigator(self.db, self.path).get_snapshot().target.segment_id, 0)
        self.add(200)
        armed = self.post("segment/break")["gps"]
        self.assertTrue(armed["segment_break_pending"])
        self.assertEqual(armed, self.post("segment/break")["gps"])
        self.assertTrue(GpsNavigator(self.db, self.path).get_snapshot().segment_break_pending)
        self.post("add", dict(area_id=1, npx=800, npy=500, snap=False))
        self.add(900)
        data = self.gps.to_api_dict()
        self.assertFalse(data["segment_break_pending"])
        self.assertEqual([p["segment_id"] for p in data["waypoints"]], [0, 0, 1, 1])
        self.assertEqual([(s["start_index"], s["count"]) for s in data["segments"]], [(0, 2), (2, 2)])
        self.assertEqual(data["remaining_m"], 100)
        selected = self.post("segment/select", {"segment_id": 1})["gps"]
        self.assertEqual((selected["active_idx"], selected["remaining_m"]), (2, 50))
        self.assertTrue(selected["at_transfer"])
        self.assertEqual(self.gps.get_snapshot(), GpsNavigator(self.db, self.path).get_snapshot())
        self.gps.start_new_route()
        restored = GpsNavigator(self.db, self.path)
        self.assertTrue(restored.switch_route(data["route_id"]))
        self.assertEqual(restored.get_snapshot().target.segment_id, 1)
        self.assertEqual(restored.get_snapshot().active_idx, 2)

    def test_cancel_failed_save_invalid_selection_and_finished_split(self):
        self.add(100)
        self.post("segment/break")
        self.post("segment/break", {"enabled": False})
        self.add(200)
        self.assertEqual(self.gps.get_snapshot().waypoints[1].segment_id, 0)
        before = self.gps.get_snapshot()
        for sid in (-1, 1, 999):
            self.post("segment/select", {"segment_id": sid}, 400)
        self.post("segment/select", {"segment_id": True}, 422)
        with patch("ap_map_overlay.gps_router.os.replace", side_effect=OSError):
            self.post("segment/break", status=500)
        self.assertIs(self.gps.get_snapshot(), before)
        self.gps.skip_current_waypoint()
        self.gps.skip_current_waypoint()
        self.post("add", dict(area_id=1, npx=800, npy=500, snap=False, new_segment=True))
        state = self.gps.get_snapshot()
        self.assertEqual((state.route_id, state.saved_routes, state.target.segment_id), (before.route_id, (), 1))

    def test_minimap_no_bridge_lane_flyby_or_stale_marker_and_resume(self):
        self.build_route()
        self.gps.set_active_index(1)
        # A fly-by towards the far end of a teleport cannot complete the run.
        self.assertIsNone(self.gps.update_player_position(1, -150, 16))
        self.assertIsNone(self.gps.update_player_position(1, -125, 16))
        gap = self.gps.compute_minimap_overlay(1, 0, 0, 1920, 1080)
        self.assertIsNone(gap["next_segment"])
        self.assertFalse(gap["lane_dashes"])
        self.assertNotIn(3, [i for i, *_ in gap["minimap_upcoming"]])
        event = self.gps.update_player_position(1, -150, 0)
        self.assertEqual(event["next_index"], 2)
        self.assertIn("传送", event["next_label"])
        self.assertIsNone(event["next_dist_m"])
        self.assertIsNone(self.gps.lane_exit_marker)
        waiting = self.gps.compute_minimap_overlay(1, -150, 0, 1920, 1080)
        self.assertTrue(waiting["transferring"])
        self.assertIsNone(waiting["next_segment"])
        self.assertFalse(waiting["lane_dashes"])
        self.assertIsNone(self.gps.update_player_position(1, -150, 0))
        arrived = self.gps.compute_minimap_overlay(1, 125, 0, 1920, 1080)
        self.assertFalse(arrived["transferring"])
        self.assertTrue(arrived["lane_dashes"])
        self.assertIsNotNone(arrived["next_segment"])
        self.assertEqual(self.gps.update_player_position(1, 150, 0)["next_index"], 3)
        self.assertEqual(self.gps.update_player_position(1, 200, 0)["event"], "route_completed")
        self.assertEqual(select_segment(self.gps, 0).active_idx, 0)

    def test_d3d11_instances_and_qt_pixels_skip_transfer(self):
        self.build_route()
        state = select_segment(self.gps, 1)
        view = SimpleNamespace(area_id=1, is_moving=False)
        baker = Mock()
        baker.get_gps_waypoint_badge.return_value = (0, 0, 1, 1, 20, 20, 10)
        baker.get_minimap_marker.return_value = (0, 0, 1, 1, 12, 12)
        baker.get_label.return_value = (0, 0, 1, 1, 64, 18)
        snap = VisionSnapshot(player_known=True, active_area_id=1, player_wx=-150, player_wz=0,
                              player_npx=200, player_npy=500)
        ctrl = D3D11FrameLockedOverlay(self.db, self.engine, gps=self.gps)

        def lines():
            rows = []
            ctrl._append_bigmap_gps_instances(baker, snap, view, 0, 0, 1, 1000, 1000, 1, 1000, rows)
            return [r for r in rows if r[10] == 1.0]

        def render():
            img = QImage(1000, 1000, QImage.Format.Format_ARGB32_Premultiplied)
            img.fill(Qt.GlobalColor.transparent)
            painter = QPainter(img)
            MoonlightTransparentOverlay._paint_gps_segments(painter, state, 0, 0, 1, 1)
            painter.end()
            return img

        edges = lines()
        self.assertEqual([r[:4] for r in edges], [[100, 500, 200, 500], [800, 500, 900, 500]])
        self.assertNotEqual(edges[0][4:7], edges[1][4:7])
        img = render()
        self.assertTrue(img.pixelColor(150, 500).alpha() and img.pixelColor(850, 500).alpha())
        self.assertNotEqual(img.pixelColor(150, 500), img.pixelColor(850, 500))
        self.assertEqual(img.pixelColor(500, 500).alpha(), 0)
        rows = []
        ctrl._append_overworld_minimap_gps_instances(baker, snap, 1920, 1080, 1, rows)
        self.assertFalse(any(r[10] == 1.0 for r in rows))
        self.assertIn("传送", baker.get_label.call_args.args[0])
        with override_modules(route_segments=False):
            self.assertIn([200, 500, 800, 500], [r[:4] for r in lines()])
            self.assertFalse(render().pixelColor(150, 500).alpha())

    def test_multi_stroke_preset_reversal_and_editing_contiguous_runs(self):
        route = {"name": "合集", "strokes": [
            {"points_native": [(100, 500), (200, 500)]},
            {"points_native": [(200, 500), (300, 500)]},
            {"points_native": [(700, 500), (800, 500)]},
        ]}
        original = self.gps.load_from_preset_route(1, route)
        self.assertEqual([p.segment_id for p in original.waypoints], [0, 0, 0, 1, 1])
        flipped = self.post("reverse")["gps"]
        self.assertEqual([p["npx"] for p in flipped["waypoints"]], [800, 700, 300, 200, 100])
        self.assertEqual([p["segment_id"] for p in flipped["waypoints"]], [0, 0, 1, 1, 1])
        self.post("reverse")
        self.assertEqual(self.gps.get_snapshot().waypoints, original.waypoints)
        self.post("waypoint/insert", {"after_index": 3, "npx": 750, "npy": 500})
        self.post("waypoint/move", {"index": 4, "npx": 751, "npy": 500})
        self.assertEqual(self.gps.get_snapshot().waypoints[4].segment_id, 1)
        for _ in range(3):
            self.post("waypoint/delete", {"index": 0})
        self.assertEqual([p.segment_id for p in self.gps.get_snapshot().waypoints], [0, 0, 0])

    def test_only_segments_enabled_hub_and_api(self):
        with override_modules(route_reverse=False, route_editing=False):
            self.build_route()
            self.post("segment/select", {"segment_id": 1})
            hub, buttons = self.hub()
            self.assertNotIn("改名", buttons)
            self.assertNotIn("反向", buttons)
            self.assertFalse(hub.segment_select.isVisible())
            hub.gps.add_waypoint_world(100000, 0, 0)
            hub.gps.add_waypoint_world(100000, 20, 0, new_segment=True)
            hub.refresh()
            self.app.processEvents()
            self.assertTrue(hub.segment_select.isVisible())
            self.assertEqual(hub.segment_select.count(), 2)
            hub.segment_select.activated[int].emit(1)
            self.assertEqual(hub.gps.get_snapshot().active_idx, 1)
            self.assertFalse(hub.segment_select.geometry().intersects(hub.current_route.geometry()))

    def test_disabled_keeps_disk_metadata_but_single_line_behavior(self):
        self.build_route()
        self.gps.set_active_index(1)
        with override_modules(route_segments=False):
            for action in ("segment/break", "segment/select"):
                self.post(action, {}, 404)
            self.post("add", dict(area_id=1, npx=400, npy=400, new_segment=True), 404)
            self.assertFalse(hasattr(self.hub()[0], "segment_select"))
            nav = GpsNavigator(self.db, self.path)
            wire = nav.to_api_dict()
            self.assertNotIn("segments", wire)
            self.assertTrue(all("segment_id" not in p for p in wire["waypoints"]))
            self.assertEqual(wire["remaining_m"], 350)
            overlay = nav.compute_minimap_overlay(1, 0, 0, 1920, 1080)
            self.assertIsNotNone(overlay["next_segment"])
            self.assertTrue(overlay["lane_dashes"])
            nav.skip_current_waypoint()
        self.assertEqual(GpsNavigator(self.db, self.path).get_snapshot().target.segment_id, 1)

    def test_reverse_and_edit_with_segment_plugin_absent_then_reenable(self):
        self.build_route()
        with override_modules(route_segments=False), patch.dict(sys.modules, {
            "ap_map_overlay.modules.route_segments": None,
        }):
            self.post("reverse")
            self.post("waypoint/insert", {"after_index": 2, "npx": 150, "npy": 500})
            self.assertNotIn("segments", self.gps.to_api_dict())
            event = self.gps.update_player_position(1, 200, 0)
            self.assertNotIn("segment_id", event["waypoint"])
        self.assertTrue(self.gps.get_snapshot().segmented)
        self.assertEqual([s["count"] for s in self.gps.to_api_dict()["segments"]], [2, 3])
        self.assertIsNone(self.gps.compute_minimap_overlay(1, 0, 0, 1920, 1080)["next_segment"])
        self.assertEqual(GpsNavigator(self.db, self.path).get_snapshot(), self.gps.get_snapshot())


if __name__ == "__main__":
    unittest.main()
