from copy import deepcopy
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ap_map_overlay.feature_modules import override_modules
from ap_map_overlay.gps_router import GpsNavigator
from ap_map_overlay.modules.route_reverse import reverse_route_state, reverse_waypoints
from ap_map_overlay.workshop_client import activate_route
from tests.route_module_support import RouteTestCase


class ReverseTests(RouteTestCase):
    def test_reverse_completed_route_twice_and_restart_lane(self):
        original = tuple(self.add(x) for x in (200, 400, 600))
        self.gps.update_player_position(1, -120, 0)
        self.gps.update_player_position(1, -120, 35)
        self.assertIsNotNone(self.gps.lane_exit_marker)
        state = reverse_route_state(self.gps)
        self.assertEqual((state.waypoints, state.active_idx), reverse_waypoints(original, 0))
        self.assertEqual(state.waypoints, original[::-1])
        self.assertIsNone(self.gps.lane_exit_marker)
        self.assertIsNone(self.gps._last_player)
        self.assertTrue(state.route_reversed)
        for _ in original:
            self.gps.skip_current_waypoint()
        result = self.post("reverse")["gps"]
        self.assertFalse(result.get("route_reversed", False))
        self.assertEqual(self.gps.get_snapshot().waypoints, original)
        self.assertEqual(result["active_idx"], 0)
        self.assertFalse(result["completed"])
        self.assertEqual(GpsNavigator(self.db, self.path).get_snapshot(), self.gps.get_snapshot())

    def test_preset_source_and_workshop_copy_are_independent(self):
        route = {"name": "巡航", "strokes": [{"points_native": [(100, 300), (600, 500)]}]}
        raw = deepcopy(route)
        preset = self.gps.load_from_preset_route(1, route, stroke_index=0)
        self.post("reverse")
        self.assertEqual(route, raw)
        self.assertEqual(self.gps.get_snapshot().waypoints, preset.waypoints[::-1])
        remote = {"id": "xyz", "title": "远足", "area_id": 1, "stops": [{"x": 1, "y": 2}, {"x": 2, "y": 4}]}
        workshop = activate_route(self.db, self.gps, remote)
        self.assertFalse(workshop.route_reversed)
        self.assertEqual(reverse_route_state(self.gps).waypoints, workshop.waypoints[::-1])
        self.assertEqual(remote["stops"][0]["x"], 1)
        nav = GpsNavigator(self.db, self.path)
        self.assertTrue(nav.switch_route(preset.route_id))
        self.assertTrue(nav.get_snapshot().route_reversed)
        self.assertEqual(nav.get_snapshot().waypoints, preset.waypoints[::-1])
        fresh = nav.load_from_preset_route(1, route, stroke_index=0)
        self.assertFalse(fresh.route_reversed)
        self.assertEqual([p.npx for p in fresh.waypoints], [100, 600])

    def test_invalid_sizes_and_failed_save_do_not_publish(self):
        for x in (200, 500):
            before = self.gps.get_snapshot()
            self.post("reverse", status=400)
            self.assertIs(before, self.gps.get_snapshot())
            self.add(x)
        before = self.gps.get_snapshot()
        with patch("ap_map_overlay.gps_router.os.replace", side_effect=OSError):
            self.post("reverse", status=500)
        self.assertIs(before, self.gps.get_snapshot())

    def test_only_reverse_enabled_and_hub_click(self):
        with override_modules(route_editing=False, route_segments=False):
            hub, buttons = self.hub()
            self.assertFalse(buttons["反向"].isEnabled())
            first = hub.gps.add_waypoint_world(100000, 0, 0)
            hub.refresh()
            self.assertFalse(buttons["反向"].isEnabled())
            second = hub.gps.add_waypoint_world(100000, 10, 20)
            hub.refresh()
            buttons["反向"].click()
            self.assertEqual(hub.gps.get_snapshot().waypoints, (second, first))
            self.assertIn("反向", hub.current_route.text())

    def test_disabled_api_and_hub(self):
        self.add(10)
        self.add(20)
        before = self.gps.get_snapshot()
        with override_modules(route_reverse=False):
            self.post("reverse", status=404)
            self.assertNotIn("反向", self.hub()[1])
            self.assertIs(self.gps.get_snapshot(), before)


if __name__ == "__main__":
    unittest.main()
