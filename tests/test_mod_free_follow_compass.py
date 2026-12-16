"""Three route modes, paired renderer pixels, timed alerts and desktop control bounds."""
from dataclasses import replace
from itertools import product
import json
import math
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

if __package__:
    from .module_render_support import ModuleTestCase
else:
    from module_render_support import ModuleTestCase
from PyQt6.QtWidgets import QWidget

from ap_map_overlay.database import MapDatabase
from ap_map_overlay.feature_modules import override_modules
from ap_map_overlay.modules.free_follow_compass import CenterAlert, compass_layout, direction_text
from ap_map_overlay.star_compass import CENTER, DISK_SIZE, CompassTarget, StarCompass, StarCompassState
from ap_map_overlay.vision_engine import VisionSnapshot


AREA = 100000
WORLD = VisionSnapshot(mode="overworld", window_found=True, player_known=True, minimap_confidence=.8,
                       minimap_cx=150, minimap_cy=125, minimap_ui_scale=1.)


class FollowTests(ModuleTestCase):
    def test_arrival_rules_and_free_skip(self):
        nav, db = self.gps, self.db
        for x in (0., 100., 200.):
            nav.add_waypoint_world(AREA, x, 0.)
        self.assertEqual(db.gps_follow_mode, "strict")
        self.assertIsNone(nav.update_player_position(AREA, 10.51, 0))
        self.assertEqual(nav.update_player_position(AREA, 10.5, 0)["next_index"], 1)
        db.update_filters(gps_follow_mode="relaxed")
        self.assertIsNone(nav.update_player_position(AREA, 67.99, 0))
        self.assertEqual(nav.update_player_position(AREA, 68., 0)["next_index"], 2)
        nav.restart_route()
        with override_modules(free_follow_compass=False):
            self.assertIsNone(nav.update_player_position(AREA, 32., 0))
        db.update_filters(gps_follow_mode="free")
        self.assertIsNone(nav.update_player_position(101000, 100., 0))
        self.assertIsNone(nav.update_player_position(AREA, 50., 0))
        hit = nav.update_player_position(AREA, 101., 0)
        self.assertEqual((hit["reached_index"], hit["next_index"]), (1, 2))
        self.assertEqual(nav.update_player_position(AREA, 200., 0)["event"], "route_completed")

    def test_full_route_disc_clip_completed_and_disabled(self):
        self.surfaces()
        db, nav = self.db, self.gps
        db.update_filters(gps_follow_mode="free", minimap_lane_enabled=False, quiet_hud_enabled=True)
        for x, z in ((-120., 0.), (120., 0.), (120., 20.), (-120., 20.)):
            nav.add_waypoint_world(AREA, x, z)
        def geometry():
            return nav.compute_minimap_overlay(AREA, 0., 0., 1920, 1080, minimap_center=(150, 125))
        before = geometry()["free_segments"]
        self.assertEqual(len(before), 2)
        for ax, ay, bx, by in before:
            self.assertLessEqual(max(math.hypot(x-150, y-125) for x, y in ((ax, ay), (bx, by))), 85)
        for _ in range(4):
            nav.skip_current_waypoint()
            self.assertEqual(geometry()["free_segments"], before)
        yy, xx = np.ogrid[:1080, :1920]
        outside = (xx+.5-150)**2 + (yy+.5-125)**2 > 85**2
        for layer in self.render(WORLD):
            self.assertGreater(np.count_nonzero(layer[..., 3]), 500)
            self.assertFalse(layer[..., 3][outside].any())
        with override_modules(free_follow_compass=False):
            self.assertIsNone(geometry())
            for layer in self.render(WORLD):
                self.assertFalse(layer.any())
        nav.restart_route()
        nav.add_waypoint_world(AREA, 0., 0.)
        nav.set_active_index(4)
        for layer in self.render(WORLD):
            self.assertTrue(layer[119:131, 144:156, 3].any())

    def test_native_and_qt_compass_geometry_and_center_alert_fade(self):
        self.surfaces()
        db = self.db
        db.update_filters(quiet_hud_enabled=True, star_compass_radius_scale=1.25, star_compass_offset_y=-48,
                          kibo_center_alert_enabled=True)
        snap = replace(WORLD, star_compass=StarCompassState(True, CompassTarget(90., 40.)))
        self.assertEqual(compass_layout(db), (1.25, -48))
        for layer in self.render(snap):
            self.assertGreater(layer[487:497, 1170:1182, 3].max(), 100)
            self.assertFalse(layer[535:545, 1128:1138, 3].any())
        with override_modules(free_follow_compass=False):
            self.assertEqual(compass_layout(db), (1., 0))
            for layer in self.render(snap):
                self.assertGreater(layer[535:545, 1128:1138, 3].max(), 100)
        self.assertEqual(direction_text(-45., 38.2), "左前方 · 约 38m")
        alert = replace(WORLD, star_compass=StarCompassState(True, kibo=CompassTarget(-45., 38.2)))

        def ink(frame, when):
            with patch("time.perf_counter", return_value=when):
                return [int(img[120:182, 830:1090, 3].sum()) for img in self.render(frame)]
        self.ctrl._center_alert.reset()
        self.qt._center_alert.reset()
        start = ink(alert, 100.)
        half = ink(alert, 100. + CenterAlert.HOLD + CenterAlert.FADE / 2)
        for a, b in zip(start, half):
            self.assertGreater(a, 1_000_000)
            self.assertAlmostEqual(b/a, .5, delta=.03)
        self.assertEqual(ink(alert, 103.), [0, 0])
        self.assertEqual(ink(alert, 120.), [0, 0])
        ink(WORLD, 121.)
        self.assertEqual(ink(alert, 122.), start)
        ink(WORLD, 122.1)
        self.assertTrue(all(0 < x < y for x, y in zip(ink(WORLD, 122.3), start)))
        self.assertEqual(ink(WORLD, 122.55), [0, 0])
        with override_modules(free_follow_compass=False):
            self.assertEqual(ink(alert, 123.), [0, 0])
        db.update_filters(kibo_center_alert_enabled=False)
        self.assertEqual(ink(alert, 124.), [0, 0])

    def test_new_detection_during_audio_cooldown_restarts_only_the_visual_alert(self):
        self.db.update_filters(kibo_center_alert_enabled=True)
        alert, compass = CenterAlert(), StarCompass()
        disk = np.zeros((DISK_SIZE, DISK_SIZE, 3), np.uint8)
        sounds, displays = [], []
        with patch.object(compass.radar, "_find_icon") as find:
            for frame_id in range(13):
                now = 100. + frame_id * .4
                snap = replace(WORLD, frame_id=frame_id, mm_1080_px_per_native=.5)
                find.return_value = SimpleNamespace(center=(CENTER + (60 if frame_id < 10 else -60), CENTER))
                compass.configure(snap, True, True, 0, 0)
                if compass.observe(snap, disk, now, radar_enabled=True):
                    sounds.append(frame_id)
                state = compass.snapshot(snap, None, 3.)
                displays.append(alert.sample(replace(snap, star_compass=state), self.db, now))
        self.assertEqual(sounds, [2])
        self.assertIn("右侧", displays[2][0])
        self.assertIsNone(displays[11])
        self.assertIn("左侧", displays[12][0])

    def test_account_controls_invalid_input_and_import(self):
        db, hub = self.db, self.hub()
        client = self.client()
        hub.follow_buttons["relaxed"].click()
        hub.compass_sliders["star_compass_radius_scale"][0].setValue(145)
        hub.compass_sliders["star_compass_offset_y"][0].setValue(-140)
        hub.switches["kibo_center_alert_enabled"].click()
        fields = dict(gps_follow_mode="relaxed", star_compass_radius_scale=1.45,
                      star_compass_offset_y=-140, kibo_center_alert_enabled=True)
        persisted = MapDatabase(state_file=db.state_file)
        self.assertEqual({k: getattr(persisted, k) for k in fields}, fields)
        path = db.export_profile_bundle(self.folder / "follow.json")
        db.create_profile("初次领航")
        hub.refresh()
        self.assertTrue(hub.follow_buttons["strict"].isChecked())
        self.assertEqual(compass_layout(db), (1., 0))
        self.assertFalse(db.kibo_center_alert_enabled)
        db.import_profile_bundle(path)
        self.assertEqual({k: getattr(db, k) for k in fields}, fields)
        doc = json.loads(path.read_text("utf8"))
        for field, invalid in (("gps_follow_mode", "auto"), ("star_compass_radius_scale", 1.46),
                               ("star_compass_radius_scale", .69), ("star_compass_offset_y", -141),
                               ("star_compass_offset_y", 141), ("star_compass_offset_y", 2.5),
                               ("kibo_center_alert_enabled", 1)):
            with self.subTest(field=field, invalid=invalid):
                payload = {field: invalid}
                self.assertEqual(client.post("/api/filters", json=payload).status_code, 422)
                bad = dict(doc, settings={**doc["settings"], **payload})
                path.write_text(json.dumps(bad), "utf8")
                with self.assertRaises(ValueError):
                    db.import_profile_bundle(path)
                self.assertEqual({k: getattr(db, k) for k in fields}, fields)
        with override_modules(free_follow_compass=False):
            self.assertEqual(client.post("/api/filters", json=fields).status_code, 404)
            self.assertFalse(fields.keys() & client.get("/api/live").json()["filters"].keys())

    def test_account_switch_cancels_stale_desktop_actions(self):
        db, hub = self.db, self.hub()
        slider = hub.compass_sliders["star_compass_offset_y"][0]
        slider.setSliderDown(True)
        slider.setSliderPosition(60)
        db.create_profile("切换中的账号")
        hub.refresh()
        slider.setSliderDown(False)
        self.assertEqual((slider.value(), db.star_compass_offset_y), (0, 0))
        db.switch_profile("default")
        hub.follow_buttons["free"].click()
        self.assertEqual(db.gps_follow_mode, "strict")
        self.assertTrue(hub.follow_buttons["strict"].isChecked())
        hub.follow_buttons["free"].click()
        self.assertEqual(db.gps_follow_mode, "free")

    def test_each_module_combination_and_six_pages_fit(self):
        client = self.client()
        for quiet, sweep, follow in product((True, False), repeat=3):
            with self.subTest(quiet=quiet, sweep=sweep, follow=follow), override_modules(
                    quiet_hud=quiet, sweep_footprint=sweep, free_follow_compass=follow):
                hub = self.hub()
                self.assertEqual((hub.width(), hub.height()), (1000, 660))
                boot = client.get("/api/bootstrap").json()
                hub.select_tab(3)
                self.app.processEvents()
                for enabled, key in ((quiet, "quiet_hud_enabled"), (sweep, "sweep_footprint_enabled"),
                                     (follow, "kibo_center_alert_enabled")):
                    self.assertEqual(key in hub.switches, enabled)
                    self.assertEqual(key in boot["filters"], enabled)
                    if enabled:
                        self.assertTrue(hub.switches[key].isVisible())
                        hub.switches[key].click()
                        self.assertEqual(self.db.get_filter_state()[key], hub.switches[key].isChecked())
                self.assertEqual(hasattr(hub, "follow_buttons"), follow)
                self.assertEqual(hasattr(hub, "sweep_radius"), sweep)
                if follow:
                    hub.select_tab(0)
                    self.app.processEvents()
                    hub.follow_buttons["free"].click()
                    self.assertEqual(self.db.gps_follow_mode, "free")
                for index in range(hub.pages.count()):
                    hub.select_tab(index)
                    self.app.processEvents()
                    page = hub.pages.currentWidget()
                    for child in page.findChildren(QWidget):
                        if child.isVisible():
                            self.assertTrue(child.parentWidget().rect().contains(child.geometry()),
                                            (index, child.objectName(), child.geometry()))
                hub.close()
