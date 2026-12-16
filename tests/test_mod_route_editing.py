from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ap_map_overlay.feature_modules import override_modules
from ap_map_overlay.gps_router import GpsNavigator
from ap_map_overlay.gpu_overlay_controller import D3D11FrameLockedOverlay
from ap_map_overlay.modules.route_editing import move_waypoint
from tests.route_module_support import RouteTestCase


class EditingTests(RouteTestCase):
    def test_rename_validation_and_persistence(self):
        self.add(200)
        self.post("rename", {"name": "   林间采集  "})
        self.assertEqual(GpsNavigator(self.db, self.path).get_snapshot().route_name, "林间采集")
        self.assertTrue(self.gps.rename_current_route("星" * 30))
        before = self.gps.get_snapshot()
        for bad in ("", "   ", "星" * 31, "A\nB", "\t开头", "A\x7f", "A\u202eB", "\u200b"):
            with self.subTest(name=bad):
                self.assertFalse(self.gps.rename_current_route(bad))
                self.post("rename", {"name": bad}, 400)
                self.assertIs(self.gps.get_snapshot(), before)
        self.post("rename", {"name": 10}, 422)

    def test_move_snap_unbind_insert_delete_and_cursor(self):
        a, b, c = (self.add(x) for x in (200, 400, 600))
        self.gps.set_active_index(1)
        self.db.pois_by_area[1] = [SimpleNamespace(native_px=450, native_py=510, name="山顶", id="A")]
        self.post("waypoint/move", {"index": 1, "npx": 440, "npy": 500, "snap": True})
        p = self.gps.get_snapshot().target
        self.assertEqual((p.uid, p.label, p.poi_id, p.wx, p.wz), (b.uid, "山顶", "A", -25, -5))
        self.post("waypoint/move", {"index": 1, "npx": 440, "npy": 500, "snap": False})
        moved = self.gps.get_snapshot().target
        self.assertEqual((moved.uid, moved.label, moved.poi_id, moved.npx), (b.uid, "", None, 440))
        self.post("waypoint/insert", {"after_index": 0, "npx": 451, "npy": 510, "snap": True})
        s = self.gps.get_snapshot()
        self.assertEqual((s.active_idx, s.target, s.waypoints[1].poi_id), (2, moved, "A"))
        self.post("waypoint/delete", {"index": 1})
        self.assertEqual(self.gps.get_snapshot().waypoints, (a, moved, c))
        self.assertEqual(self.gps.get_snapshot().target, moved)
        self.post("waypoint/delete", {"index": 1})
        self.assertEqual(self.gps.get_snapshot().target, c)
        self.assertEqual(GpsNavigator(self.db, self.path).get_snapshot(), self.gps.get_snapshot())
        self.post("waypoint/delete", {"index": 1})
        self.assertTrue(self.gps.get_snapshot().completed)
        self.post("waypoint/delete", {"index": 0})
        self.assertEqual(self.gps.get_snapshot().active_idx, 0)
        self.assertIsNone(self.gps.get_snapshot().area_id)

    def test_rename_preserves_preset_origin_across_saved_slots(self):
        preset = self.gps.load_from_preset_route(1, {"name": "巡航", "strokes": [
            {"points_native": [(100, 300), (600, 500)]},
        ]})
        self.post("rename", {"name": "本地名"})
        self.gps.start_new_route()
        nav = GpsNavigator(self.db, self.path)
        nav.switch_route(preset.route_id)
        self.assertTrue(nav.to_api_dict()["preset_origin"])

    def test_reject_outside_rectangle_polygon_snap_and_stale_version(self):
        area = self.db.areas[1]
        area.boundary_z7 = [(100, 100), (900, 100), (900, 900), (100, 900)]
        self.add(200)
        self.add(600)
        before, contents = self.gps.get_snapshot(), self.path.read_bytes()
        for x, y in ((100, 200), (-1, 500), (0, 0), (1000, 200), (250, 1000), (899, 910)):
            self.post("waypoint/move", dict(index=0, npx=x, npy=y), 400)
            self.post("waypoint/insert", dict(after_index=0, npx=x, npy=y), 400)
        self.db.pois_by_area[1] = [SimpleNamespace(native_px=99, native_py=500, name="外部", id="B")]
        self.post("waypoint/move", dict(index=0, npx=101, npy=500, snap=True), 400)
        self.post("waypoint/delete", dict(index=-1), 400)
        self.post("waypoint/delete", dict(index=True), 422)
        self.post("waypoint/insert", dict(after_index=2, npx=200, npy=500), 400)
        self.post("waypoint/delete", dict(index=0, gps_version=before.gps_version-1), 400)
        with self.assertRaises(ValueError):
            move_waypoint(self.gps, 1, float("nan"), 500)
        self.assertIs(self.gps.get_snapshot(), before)
        self.assertEqual(self.path.read_bytes(), contents)

    def test_web_drawing_at_player_never_forks_or_completes(self):
        self.post("editing", {"enabled": True})
        for index in range(3):
            self.post("add", dict(area_id=1, npx=500 + index, npy=500, snap=False, fork_if_completed=True))
            self.assertIsNone(self.gps.update_player_position(1, 0, 0))
            s = self.gps.get_snapshot()
            self.assertEqual((s.active_idx, len(s.waypoints), s.saved_routes), (0, index+1, ()))
            self.assertFalse(s.completed)
        self.post("editing", {"enabled": False})
        self.assertEqual(self.gps.update_player_position(1, 0, 0)["reached_index"], 0)
        self.engine.push_toast.assert_not_called()

    def test_first_click_before_web_request_and_already_completed(self):
        self.add(500, fork_if_completed=True)
        self.assertIsNone(self.gps.update_player_position(1, 0, 0))
        self.add(600, fork_if_completed=True)
        self.assertEqual(len(self.gps.get_snapshot().waypoints), 2)
        self.gps.clear()
        self.add(500)
        self.assertEqual(self.gps.update_player_position(1, 0, 0)["event"], "route_completed")
        self.gps.set_editing_mode(True)
        self.post("add", dict(area_id=1, npx=510, npy=500, fork_if_completed=True))
        s = self.gps.get_snapshot()
        self.assertEqual((s.active_idx, len(s.waypoints), s.saved_routes), (0, 2, ()))
        self.engine.push_toast.assert_not_called()

    def test_f6_tabs_and_lost_browser_do_not_cancel_each_other(self):
        self.db.overlay_enabled = self.db.overlay_bigmap_enabled = True
        ctrl = D3D11FrameLockedOverlay(self.db, self.engine, gps=self.gps)
        with patch.object(ctrl, "_apply_win32_passthrough"):
            ctrl.request_set_gps_draw(True)
            ctrl._apply_input_requests(True)
            self.assertTrue(self.gps.editing_mode)
            self.post("editing", {"enabled": True, "client_id": "A"})
            self.post("editing", {"enabled": False, "client_id": "A"})
            self.add(500)
            self.assertIsNone(self.gps.update_player_position(1, 0, 0))
            self.post("editing", {"enabled": True, "client_id": "B"})
            ctrl._apply_input_requests(False)
            self.assertTrue(self.gps.editing_mode)
            with patch("ap_map_overlay.modules.route_editing.time.monotonic", return_value=1e12):
                self.assertFalse(self.gps.editing_mode)
                self.assertTrue(self.gps.update_player_position(1, 0, 0))

    def test_explicit_replay_ends_first_click_grace_period(self):
        self.add(500, fork_if_completed=True)
        self.assertIsNone(self.gps.update_player_position(1, 0, 0))
        self.gps.restart_route()
        self.assertEqual(self.gps.update_player_position(1, 0, 0)["event"], "route_completed")

    def test_only_editing_enabled_hub_rename(self):
        with override_modules(route_reverse=False, route_segments=False):
            hub, buttons = self.hub()
            self.assertFalse(buttons["改名"].isEnabled())
            hub.gps.add_waypoint_world(100000, 0, 0)
            hub.refresh()
            with patch("ap_map_overlay.control_hub_window.QInputDialog.getText", return_value=("巡山", True)):
                buttons["改名"].click()
            self.assertIn("巡山", hub.current_route.text())
            self.assertIn("巡山", hub.route_select.currentText())

    def test_disabled_restores_original_auto_fork_and_hides_all_edits(self):
        with override_modules(route_editing=False):
            for action in ("editing", "rename", "waypoint/move", "waypoint/insert", "waypoint/delete"):
                self.post(action, {}, 404)
            self.gps.set_editing_mode(True)
            self.assertFalse(self.gps.editing_mode)
            self.add(500, fork_if_completed=True)
            self.assertTrue(self.gps.update_player_position(1, 0, 0))
            self.add(600, fork_if_completed=True)
            self.assertEqual(len(self.gps.get_snapshot().saved_routes), 1)
            self.assertTrue(self.gps.rename_current_route("长" * 40))
            self.assertNotIn("改名", self.hub()[1])


if __name__ == "__main__":
    unittest.main()
