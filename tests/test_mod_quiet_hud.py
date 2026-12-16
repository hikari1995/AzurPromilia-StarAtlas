"""Profile compatibility and passive/interactive HUD isolation."""
import json
import os
from pathlib import Path
import tempfile
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", str(Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"))

from ap_map_overlay import profiles
from ap_map_overlay.database import MapDatabase
from ap_map_overlay.feature_modules import override_modules
from win32con import VK_F6
from ap_map_overlay.vision_engine import BigMapView, VisionSnapshot
from PyQt6.QtCore import Qt, QPoint
from PyQt6.QtTest import QTest
if __package__:
    from .module_render_support import ModuleTestCase
else:
    from module_render_support import ModuleTestCase


class ProfileTests(unittest.TestCase):
    def test_v1_to_v6_and_dormant_settings(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = folder / "profile.json"
        db = MapDatabase(state_file=folder / "state.json")
        db.update_filters(quiet_hud_enabled=True)
        db.export_profile_bundle(path)
        doc = json.loads(path.read_text("utf-8"))
        self.assertEqual(doc["version"], 6)
        self.assertTrue(doc["settings"]["quiet_hud_enabled"])
        db.create_profile("未开启")
        self.assertFalse(db.quiet_hud_enabled)
        db.switch_profile("default")
        with override_modules(quiet_hud=False):
            self.assertNotIn("quiet_hud_enabled", db.get_filter_state())
            db.update_filters(quiet_hud_enabled=False, hide_done=True)
            db.export_profile_bundle(path)
        self.assertTrue(MapDatabase(state_file=db.state_file).quiet_hud_enabled)
        self.assertTrue(json.loads(path.read_text("utf-8"))["settings"]["quiet_hud_enabled"])
        for version in range(1, 7):
            with self.subTest(version=version):
                settings = doc["settings"].copy()
                if version == 1:
                    del settings["star_compass_enabled"], settings["special_kibo_radar_enabled"]
                if version < 3:
                    del settings["minimap_lane_enabled"]
                if version < 4:
                    del settings["minimap_lane_opacity"], settings["selected_kibo_species"]
                if version < 5:
                    del settings["selected_collect_items"]
                if version < 6:
                    for key in profiles.MODULE_DEFAULTS:
                        del settings[key]
                path.write_text(json.dumps(dict(doc, version=version, settings=settings)), "utf-8")
                db.import_profile_bundle(path, as_new_profile=False)
                self.assertEqual(db.quiet_hud_enabled, version == 6)
                if version < 6:
                    for key, value in profiles.MODULE_DEFAULTS.items():
                        self.assertEqual(getattr(db, key), value)
        del doc["settings"]["quiet_hud_enabled"]
        path.write_text(json.dumps(doc), "utf-8")
        with self.assertRaises(ValueError):
            db.import_profile_bundle(path)


class QuietHudTests(ModuleTestCase):
    def test_zero_passive_pixels_preserve_f6_f8_and_restore_baseline(self):
        self.surfaces()
        view = BigMapView(100000, "新芽山谷", 1., 2500., 2400., 10, .05)
        world = VisionSnapshot(window_found=True, mode="overworld")
        for snap in (world, VisionSnapshot(window_found=True, mode="big_map", big_map_view=view,
                                           big_map_open_mono=time.perf_counter()),
                     VisionSnapshot(window_found=True, mode="idle", recent_toasts=(
                         {"ts": time.time(), "kind": "gps_step", "title": "领航", "detail": "已过站"},))):
            self.db.update_filters(quiet_hud_enabled=True)
            for layer in self.render(snap):
                self.assertEqual(layer[:, :, 3].sum(), 0)
            with override_modules(quiet_hud=False):
                for layer in self.render(snap):
                    self.assertGreater(layer[:250, :, 3].sum(), 0)
        active = VisionSnapshot(window_found=True, mode="big_map", big_map_view=view)
        self.engine._snapshot = active
        self.ctrl.gps_draw_mode = True
        def f6(vk):
            return 0x8000 if vk == VK_F6 else 0

        with override_modules(quiet_hud=False):
            self.qt._poll_draw_key(active, f6)
            self.assertFalse(self.qt.gps_draw_mode)
        self.qt._poll_draw_key(active, f6)
        self.qt._poll_draw_key(active, f6)
        self.assertTrue(self.qt.gps_draw_mode)
        for layer in self.render(active):
            self.assertGreater(layer[:80, :, 3].sum(), 0)
        QTest.mouseClick(self.qt, Qt.MouseButton.LeftButton, pos=QPoint(700, 450))
        self.assertEqual(len(self.gps.get_snapshot().waypoints), 1)
        self.assertTrue(self.render(active)[0][445:455, 695:705, 3].any())
        QTest.mouseClick(self.qt, Qt.MouseButton.RightButton, pos=QPoint(700, 450))
        self.assertFalse(self.gps.get_snapshot().waypoints)
        self.qt._poll_draw_key(active, lambda vk: 0)
        self.qt._poll_draw_key(active, f6)
        self.assertFalse(self.qt.gps_draw_mode)
        self.qt.set_interactive(True, silent=True)
        self.ctrl.gps_draw_mode, self.ctrl.interactive = False, True
        for layer in self.render(active):
            self.assertGreater(layer[:80, :, 3].sum(), 0)

    def test_hub_and_api_gates(self):
        hub = self.hub()
        client = self.client()
        key = "quiet_hud_enabled"
        hub.switches[key].click()
        self.assertTrue(client.get("/api/live").json()["filters"][key])
        with override_modules(quiet_hud=False):
            self.assertNotIn(key, self.hub().switches)
            boot = client.get("/api/bootstrap").json()
            self.assertFalse(boot["feature_modules"]["quiet_hud"])
            self.assertNotIn(key, boot["filters"])
            self.assertEqual(client.post("/api/filters", json={key: False}).status_code, 404)
            self.assertTrue(client.post("/api/filters", json={"sweep_footprint_enabled": True}).is_success)
            self.assertTrue(self.db.sweep_footprint_enabled)
        self.assertTrue(self.db.quiet_hud_enabled)
