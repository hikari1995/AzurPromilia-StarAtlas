"""40 m lane geometry, live route state, account settings and real minimap pixel acceptance."""
from dataclasses import replace
import json
import math
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", str(Path(os.environ["WINDIR"]) / "Fonts"))

import cv2
import numpy as np
from fastapi.testclient import TestClient
from PyQt6.QtCore import QEvent, QPoint, QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QFont, QFontDatabase, QImage, QMouseEvent, QPainter
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QSlider, QStyle, QStyleOptionSlider

from ap_map_overlay.control_hub_window import ControlHubWindow
from ap_map_overlay.d3d11_compositor import D3D11GpuEngine
from ap_map_overlay.database import MapDatabase, MapProjection
from ap_map_overlay.gps_router import GpsNavigator, _offset_border
from ap_map_overlay.gpu_overlay_controller import D3D11FrameLockedOverlay, GpuSpriteBaker
from ap_map_overlay.vision_engine import VisionEngine, VisionSnapshot
from ap_map_overlay.web_server import create_web_app

FIXTURE = ROOT / "tests" / "fixtures" / "real_minimap_rare_kibo_edge.jpg"
REVIEW = ROOT / "build" / "minimap-lane-review" / "minimap-lane-verification.png"


class LaneGeometryTests(unittest.TestCase):
    def setUp(self):
        self.proj = MapProjection(2000, 2000, 1000, 1000, 0, 0, 0)
        self.db = SimpleNamespace(areas={1: SimpleNamespace(projection=self.proj)}, minimap_lane_enabled=True)
        self.nav = GpsNavigator(self.db, gps_state_file=None)

    def route(self, *points, index=0):
        self.nav.clear_route()
        for x, z in points:
            self.nav.add_waypoint_world(1, x, z)
        self.nav.set_active_index(index)

    def overlay(self, x=0, z=0, unit=1, px_per_m=1):
        return self.nav.compute_minimap_overlay(
            1, x, z, round(1920 * unit), round(1080 * unit),
            mm_px_per_native=unit * px_per_m / self.proj.scale, minimap_scale=unit,
            minimap_center=(150 * unit, 125 * unit),
        )

    def fix(self, x, z):
        return self.nav.update_player_position(1, x, z)

    def test_offset_zoom_resolution_first_stop_and_dash_clipping(self):
        self.route((0, 0), (240, 0))
        for unit in (1, 1440 / 1080, 2):
            for px_per_m in (0.8, 1.55):
                with self.subTest(unit=unit, zoom=px_per_m):
                    g = self.overlay(-30, 9, unit, px_per_m)
                    cx, cy = g["cx"], g["cy"]
                    pixels = unit * px_per_m
                    self.assertAlmostEqual(g["lane_half_width_px"], 20 * pixels)
                    target_x, target_y = g["tx_clip"], g["ty_clip"]
                    self.assertAlmostEqual(target_x, cx + 30 * pixels)
                    self.assertAlmostEqual(target_y, cy + 9 * pixels)
                    sides = {-1: [], 1: []}
                    for ax, ay, bx, by in g["lane_dashes"]:
                        self.assertAlmostEqual(ay, by)
                        self.assertAlmostEqual(abs(ay - target_y), 20 * pixels)
                        self.assertLessEqual(bx - ax, 6.5 * unit + 1e-7)
                        for pt in ((ax, ay), (bx, by)):
                            self.assertLessEqual(math.dist(pt, (cx, cy)), g["r_clip"] - 1.18 * unit - .65 + 1e-6)
                        sides[1 if ay > target_y else -1].append((ax, bx))
                    for spans in sides.values():
                        self.assertLess(spans[0][0], cx)  # The entry segment extends behind #1.
                        self.assertGreater(spans[-1][1], target_x)
                        full = [(a, b) for a, b in spans if abs(b - a - 6.5 * unit) < 1e-6]
                        self.assertGreater(len(full), 3)
                        gaps = [c - b for (_, b), (c, _) in zip(full, full[1:])]
                        self.assertTrue(any(abs(gap - 4.5 * unit) < 1e-6 for gap in gaps))

    def test_rotated_region_uses_live_native_scale_and_pattern_stays_on_route(self):
        self.proj = self.db.areas[1].projection = MapProjection(2400, 2400, 400, 400, -7, 13, 90)
        self.route((-300, 0), (300, 0), index=1)
        # East in this area is screen-down. A camera pan shifts the same interior dash by exactly 3 m.
        first, second = self.overlay(0, 0, px_per_m=1.4), self.overlay(3, 0, px_per_m=1.4)
        self.assertAlmostEqual(first["lane_half_width_px"], 28)
        for ax, ay, bx, by in first["lane_dashes"]:
            self.assertAlmostEqual(ax, bx)
            self.assertAlmostEqual(abs(ax - first["cx"]), 28)
            if abs(ay - first["cy"]) < 42:
                self.assertTrue(any(math.dist((ax, ay - 4.2, bx, by - 4.2), dash) < 1e-6
                                    for dash in second["lane_dashes"]))

    def test_virtual_entry_only_at_first_stop_and_future_edits_preserve_recorded_exit(self):
        self.route((0, 0), (200, 0))
        self.assertTrue(self.overlay(-70, 0, px_per_m=2)["lane_dashes"])
        self.nav.set_active_index(1)
        self.assertEqual(self.overlay(-70, 0, px_per_m=2)["lane_dashes"], [])
        self.fix(45, 0)
        self.fix(45, 35)
        marker = self.nav.lane_exit_marker
        self.assertIsNotNone(marker)
        self.nav.add_waypoint_world(1, 300, 0)
        self.nav.rename_current_route("支线")
        self.assertEqual(self.nav.lane_exit_marker, marker)

    def test_centered_miter_short_leg_bevel_and_hairpin(self):
        corner = (100, 0)
        right_angle = [(0, 0), corner, (100, 100)]
        left, right = (list(_offset_border(right_angle, half)) for half in (20, -20))
        self.assertEqual(left[0][2:4], (80, 20))
        self.assertEqual(right[0][2:4], (120, -20))
        self.assertEqual(tuple((a + b) / 2 for a, b in zip(left[0][2:4], right[0][2:4])), corner)
        for endpoint in ((30, 55), (100, 3)):  # excessive miter length, then excessive shift on a short leg
            points = [(0, 0), corner, endpoint]
            outer = list(_offset_border(points, -20))
            self.assertEqual(len(outer), 3)
            join = outer[1]
            for pt in (join[:2], join[2:4]):
                self.assertAlmostEqual(math.dist(pt, corner), 20)
            self.assertLessEqual(math.dist(join[:2], join[2:4]), 40)
            inner = list(_offset_border(points, 20))
            self.assertEqual(len(inner), 2)
            if endpoint == (30, 55):
                self.assertEqual(inner[0][2:4], inner[1][:2])  # inside edges trimmed at their intersection
                self.assertLess(inner[0][2], corner[0])
        for half in (20, -20):
            spans = list(_offset_border([(0, 0), corner, (0, 0)], half))
            self.assertEqual(len(spans), 2)
            for _, ay, _, by, _ in spans:
                self.assertEqual(ay, by)  # no transverse stroke across a 180-degree turn
        self.route((0, 0), (0, 0), (60, 0), (65, 10), index=1)
        self.assertTrue(self.overlay()["lane_dashes"])

    def test_single_and_coincident_stations_keep_the_initial_approach_axis(self):
        for points in ([(0, 0)], [(0, 0), (0, 0)]):
            self.route(*points)
            self.fix(-70, 0)
            self.fix(-55, 26)
            self.assertIsNotNone(self.nav.lane_exit_marker)
            g = self.overlay(-55, 26)
            for ax, ay, bx, by in g["lane_dashes"]:
                self.assertAlmostEqual(ay, by)
                self.assertAlmostEqual(abs(ay - g["ty_clip"]), 20)
            self.assertEqual(g["active_index"], 1)

    def test_single_station_at_player_uses_live_heading_in_rotated_area(self):
        self.proj = self.db.areas[1].projection = MapProjection(2400, 2400, 400, 400, -7, 13, 45)
        self.route((0, 0))
        g = self.nav.compute_minimap_overlay(1, 0, 0, 1920, 1080, player_heading_deg=90)
        for ax, ay, bx, by in g["lane_dashes"]:
            self.assertAlmostEqual(ay, by)
            self.assertAlmostEqual(abs(ay - g["cy"]), g["lane_half_width_px"])
        self.assertGreater(len(g["lane_dashes"]), 8)

    def test_visible_ghosts_and_only_two_upcoming_including_after_completion(self):
        self.route((-250, 0), (-30, 5), (15, 0), (42, 4), (64, -10), (5, 12), index=2)
        g = self.overlay()
        self.assertEqual(g["minimap_ghost"], [(2, 120, 120)])
        self.assertEqual(g["minimap_upcoming"], [(4, 192, 121), (5, 214, 135)])
        self.assertEqual(g["next_segment"], (165, 125, 192, 121))
        for _ in range(4):
            self.nav.skip_current_waypoint()
        self.assertTrue(self.nav.get_snapshot().completed)
        g = self.overlay()
        self.assertFalse(g["has_target"])
        self.assertEqual([n for n, *_ in g["minimap_ghost"]], [2, 3, 4, 5, 6])
        self.assertEqual((g["lane_dashes"], g["minimap_upcoming"], g["lane_exit_marker"], g["lane_exit_rim"]),
                         ([], [], None, None))
        self.assertIsNone(self.overlay(500))
        self.nav.restart_route()
        self.assertEqual(self.overlay()["minimap_ghost"], [])
        self.nav.clear_route()
        self.assertIsNone(self.overlay())

    def test_hysteresis_records_first_boundary_crossing_and_returns_at_nine(self):
        self.route((0, 0), (200, 0), (300, 0), index=1)
        self.fix(40, 30)
        self.assertIsNone(self.nav.lane_exit_marker)
        self.fix(40, 20)
        for x, z in ((40, 21), (42, 20), (42, 21), (55, 24)):
            self.fix(x, z)
            self.assertIsNone(self.nav.lane_exit_marker)
        self.fix(55, 24.001)
        aid, x, z = self.nav.lane_exit_marker
        self.assertEqual(aid, 1)
        self.assertAlmostEqual(x, 42)
        self.assertAlmostEqual(z, 20)
        self.fix(55, 24.001)
        self.assertIsNotNone(self.nav.lane_exit_marker)
        self.assertIsNotNone(self.overlay(55, 30)["lane_exit_marker"])
        self.assertIsNone(self.overlay(180, 40)["lane_exit_marker"])
        self.assertIsNotNone(self.nav.lane_exit_marker)  # merely off-screen
        self.fix(42, 45)
        self.fix(42, 29.001)
        self.assertIsNotNone(self.nav.lane_exit_marker)
        self.fix(42, 29)
        self.assertIsNone(self.nav.lane_exit_marker)
        self.assertEqual(self.nav.get_snapshot().active_idx, 1)

    def test_new_exit_survives_outside_jitter_until_nearby_lane_reentry(self):
        self.route((0, 0), (200, 0), index=1)
        self.fix(40, 20)
        self.fix(40, 24.5)
        marker = self.nav.lane_exit_marker
        self.assertEqual(marker, (1, 40, 20))
        for gap in (4.8, 4.5, 4.2, 4.5, 7.7, 8.0, 7.7, 7.4, 12.0, 11.7, 13.99, 8.0):
            self.fix(40, 20 + gap)
            self.assertEqual(self.nav.lane_exit_marker, marker, f"outside gap {gap} m")
        self.fix(40, 10)
        self.assertIsNone(self.nav.lane_exit_marker)

    def test_far_excursion_allows_an_outside_return_even_with_sparse_fixes(self):
        for gaps in ((4.5, 18.0), (14.0,)):
            with self.subTest(gaps=gaps):
                self.route((0, 0), (200, 0), index=1)
                self.fix(40, 20)
                for gap in gaps:
                    self.fix(40, 20 + gap)
                self.fix(40, 29.1)
                self.assertEqual(self.nav.lane_exit_marker, (1, 40, 20))
                self.fix(40, 28)
                self.assertIsNone(self.nav.lane_exit_marker)

    def test_exit_projects_to_disc_or_rim_until_220_world_metres(self):
        # In a 90-degree area, a northeast excursion puts the marker to the upper left.
        self.proj = self.db.areas[1].projection = MapProjection(2000, 2000, 1000, 1000, 0, 0, 90)
        self.route((0, 0), (600, 0), index=1)
        self.fix(40, 20)
        self.fix(40, 24.5)
        marker = self.nav.lane_exit_marker
        for unit, px_per_m in ((1, 1), (2, 1.25)):
            with self.subTest(unit=unit, px_per_m=px_per_m):
                # 68 m fits both discs (exactly on the edge at 1.25 px/m).
                for distance in (68, 100, 220, 221, 100, 25):
                    x, z = 40 + 0.6 * distance, 20 + 0.8 * distance
                    self.fix(x, z)
                    g = self.overlay(x, z, unit, px_per_m)
                    self.assertEqual(self.nav.lane_exit_marker, marker)
                    if distance <= 68:
                        length = distance * px_per_m * unit
                        np.testing.assert_allclose(g["lane_exit_marker"],
                                                   (g["cx"] - .8 * length, g["cy"] - .6 * length))
                        self.assertIsNone(g["lane_exit_rim"])
                    elif distance <= 220:
                        r = g["r_clip"]
                        self.assertIsNone(g["lane_exit_marker"])
                        np.testing.assert_allclose(g["lane_exit_rim"], (g["cx"] - .8 * r, g["cy"] - .6 * r))
                    else:
                        self.assertIsNone(g["lane_exit_marker"])
                        self.assertIsNone(g["lane_exit_rim"])
                        zoomed_out = self.overlay(x, z, unit, px_per_m=.25)
                        self.assertIsNotNone(zoomed_out["lane_exit_marker"])
                        self.assertIsNone(zoomed_out["lane_exit_rim"])

    def test_oblique_crossing_jitter_and_latest_marker_only(self):
        self.route((0, 0), (200, 0), index=1)
        self.fix(40, 10)
        self.fix(60, 25)
        _, x, z = self.nav.lane_exit_marker
        self.assertAlmostEqual(x, 40 + 20 * 2 / 3)
        self.assertAlmostEqual(z, 20)
        self.fix(60, 25)
        self.assertIsNotNone(self.nav.lane_exit_marker)
        self.fix(75, 19)
        self.assertIsNotNone(self.nav.lane_exit_marker)  # re-entered between 10 and 28 m from it
        self.fix(75, 25)
        np.testing.assert_allclose(self.nav.lane_exit_marker, (1, 75, 20), atol=1e-6)
        self.fix(75, 24.7)  # the new crossing starts its own excursion
        np.testing.assert_allclose(self.nav.lane_exit_marker, (1, 75, 20), atol=1e-6)
        self.fix(103, 20)
        self.assertIsNotNone(self.nav.lane_exit_marker)
        self.fix(103.1, 20)
        self.assertIsNone(self.nav.lane_exit_marker)

    def test_normal_arrival_poi_verification_and_route_lifecycle_clear_marker(self):
        def arm():
            self.fix(55, 0)
            self.fix(55, 35)
            self.assertIsNotNone(self.nav.lane_exit_marker)

        self.route((0, 0), (200, 0), (300, 0), index=1)
        arm()
        self.assertEqual(self.fix(200, 0)["next_index"], 2)
        self.assertIsNone(self.nav.lane_exit_marker)
        self.fix(200, 42)  # the arrival fix also armed the lane to the next station
        self.assertIsNotNone(self.nav.lane_exit_marker)
        self.nav.skip_current_waypoint()
        self.assertIsNone(self.nav.lane_exit_marker)
        self.nav.restart_route()
        arm()
        self.nav.restart_route()  # already at #1
        self.assertIsNone(self.nav.lane_exit_marker)
        arm()
        self.nav.update_player_position(2, 0, 0)
        self.assertIsNone(self.nav.lane_exit_marker)
        self.fix(55, 35)
        self.assertIsNone(self.nav.lane_exit_marker)
        arm()
        route_id = self.nav.get_snapshot().route_id
        self.nav.start_new_route()
        self.assertIsNone(self.nav.lane_exit_marker)
        self.nav.add_waypoint_world(1, 200, 0, poi_id="chest")
        self.nav.add_waypoint_world(1, 300, 0)
        self.fix(150, 0)
        self.fix(150, 35)
        self.assertIsNotNone(self.nav.lane_exit_marker)
        event = self.nav.update_player_position(1, 200, 36, done_poi_ids={"chest"})
        self.assertEqual(event["next_index"], 1)
        self.assertIsNone(self.nav.lane_exit_marker)
        self.fix(200, 5)
        self.fix(200, 35)
        self.assertIsNotNone(self.nav.lane_exit_marker)
        self.assertTrue(self.nav.switch_route(route_id))
        self.assertIsNone(self.nav.lane_exit_marker)
        arm()
        self.nav.clear_route()
        self.assertIsNone(self.nav.lane_exit_marker)


def save_comparison(base: QImage, layers: tuple[np.ndarray, ...], metrics: dict) -> bool:
    """Compare D3D11 readbacks with an optional pre-fix 2x HUD crop."""
    panel_w, panel_h = base.width() * 2, base.height() * 2
    margin, gap, top = 24, 20, 80
    prior_path = os.environ.get("AP_MINIMAP_LANE_BEFORE")
    prior = QImage(prior_path) if prior_path else None
    if prior is not None and (prior.width(), prior.height()) != (panel_w, panel_h):
        raise ValueError("Pre-fix comparison crop must match the 2x HUD panel")
    sheet_w = panel_w * len(layers) + margin * 2 + gap * (len(layers) - 1)
    sheet = QImage(sheet_w, top + panel_h + 73, QImage.Format.Format_RGB32)
    sheet.fill(QColor("#0c151c"))
    p = QPainter(sheet)

    def caption(x, y, words, size, color, bold=False):
        font = QFont("Microsoft YaHei UI")
        font.setPixelSize(size)
        font.setBold(bold)
        p.setFont(font)
        p.setPen(QColor(color))
        p.drawText(QPointF(x, y), words)

    caption(margin, 34, "星图航道 · 偏航返航点", 25, "#e4f0f2", True)
    caption(margin, 60, "同一实机小地图底图   ·   受控定位回放   ·   D3D11 像素回读，放大 2 倍", 15, "#a6bec1")
    titles = ("修复前的返航点" if prior is not None else "航道关闭", "返航点在圆盘内", "返航点在圆盘外")
    details = ("同一定位下的原版细环与菱形" if prior is not None else "主导航线与检查点",
               "琥珀金双环与亮心菱形标出离开航道的位置", "贴住盘缘的金点指向同一个返航点")
    for i, pixels in enumerate(layers):
        x = margin + i * (panel_w + gap)
        hud = base.copy()
        overlay = QImage(pixels.data, base.width(), base.height(), pixels.strides[0],
                         QImage.Format.Format_ARGB32_Premultiplied)
        composite = QPainter(hud)
        composite.drawImage(0, 0, overlay)
        composite.end()
        p.drawImage(QRectF(x, top, panel_w, panel_h), prior if i == 0 and prior is not None else hud)
        caption(x, top + panel_h + 29, titles[i], 19, "#82ecd7" if i else "#cfdbde", True)
        caption(x, top + panel_h + 54, details[i], 15, "#aec0c4")
    p.end()
    sheet.setText("minimap_lane_metrics", json.dumps(metrics, ensure_ascii=True))
    REVIEW.parent.mkdir(parents=True, exist_ok=True)
    return sheet.save(str(REVIEW))


class LaneIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(patch.dict(os.environ, {"AP_DISABLE_UPDATE_CHECK": "1"}))
        cls.app = QApplication.instance() or QApplication([])
        for name in ("msyh.ttc", "msyhbd.ttc"):
            QFontDatabase.addApplicationFont(str(Path(os.environ["QT_QPA_FONTDIR"]) / name))

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="ap-minimap-lane-")))
        self.db = MapDatabase(state_file=self.tmp / "progress.json")
        self.nav = GpsNavigator(self.db, self.tmp / "route.json")
        self.aid = 100000

    def test_hub_api_storage_accounts_and_rapid_hot_switch(self):
        db, nav = self.db, self.nav
        engine = VisionEngine(db, nav)
        hub = ControlHubWindow(db, engine, nav, web_port=0, tray_enabled=False)
        self.addCleanup(hub.close)
        hub.show()
        hub.select_tab(3)
        self.app.processEvents()
        key = "minimap_lane_enabled"
        switch = hub.switches[key]
        self.assertEqual((hub.width(), hub.height(), switch.accessibleName()), (1000, 660, "星图航道"))
        self.assertTrue(switch.isVisible() and switch.isChecked())
        for x in (0, 200, 300):
            nav.add_waypoint_world(self.aid, x, 0)
        nav.set_active_index(1)

        def leave():
            nav.update_player_position(self.aid, 60, 0)
            nav.update_player_position(self.aid, 60, 34)
            self.assertIsNotNone(nav.lane_exit_marker)

        def overlay():
            return nav.compute_minimap_overlay(self.aid, 60, 34, 1920, 1080)

        leave()
        QTest.mouseClick(switch, Qt.MouseButton.LeftButton)
        self.assertFalse(json.loads(db.state_file.read_text(encoding="utf-8"))[key])
        off = overlay()
        self.assertEqual((off["lane_dashes"], off["minimap_upcoming"], off["lane_exit_marker"], off["lane_exit_rim"]),
                         ([], [], None, None))
        off_near = nav.compute_minimap_overlay(self.aid, 20, 0, 1920, 1080)
        self.assertEqual([n for n, *_ in off_near["minimap_ghost"]], [1])
        self.assertEqual((off_near["lane_dashes"], off_near["minimap_upcoming"], off_near["lane_exit_marker"]),
                         ([], [], None))
        self.assertTrue(off["has_target"])
        self.assertIsNone(nav.lane_exit_marker)
        nav.update_player_position(self.aid, 60, 0)
        client = self.enterContext(TestClient(create_web_app(db, engine, gps=nav)))
        self.assertFalse(client.get("/api/filters").json()["filters"][key])
        self.assertTrue(client.post("/api/filters", json={key: True}).json()["filters"][key])
        hub.refresh()
        self.assertTrue(switch.isChecked())
        nav.update_player_position(self.aid, 60, 34)
        self.assertIsNone(nav.lane_exit_marker)  # a disabled fix cannot arm a later session
        self.assertTrue(overlay()["lane_dashes"])
        leave()
        db.update_filters(minimap_lane_enabled=False)
        db.update_filters(minimap_lane_enabled=True)
        self.assertIsNone(nav.lane_exit_marker)
        leave()
        marker = nav.lane_exit_marker

        def failed_write(*args, **kwargs):
            # A renderer sampling during this uncommitted write must still see the old lane session.
            self.assertEqual(nav.lane_exit_marker, marker)
            raise OSError("write failed")

        with patch.object(db, "_write_progress", side_effect=failed_write):
            with self.assertRaises(OSError):
                db.update_filters(minimap_lane_enabled=False)
        self.assertTrue(db.minimap_lane_enabled)
        self.assertIsNotNone(nav.lane_exit_marker)
        other = db.create_profile("第二账号")
        self.assertTrue(db.minimap_lane_enabled)
        self.assertIsNone(nav.lane_exit_marker)
        db.update_filters(minimap_lane_enabled=False)
        restored = MapDatabase(state_file=db.state_file)
        self.assertEqual((restored.active_profile_id, restored.minimap_lane_enabled), (other, False))
        restored.switch_profile("default")
        self.assertTrue(restored.minimap_lane_enabled)
        self.assertTrue(restored.overlay_minimap_gps_enabled)

    def test_old_local_account_and_reloaded_completed_route(self):
        file = self.tmp / "old-local.json"
        file.write_text('{"done_map":{},"hide_done":true}', encoding="utf-8")
        db = MapDatabase(state_file=file)
        self.assertTrue(db.minimap_lane_enabled and db.hide_done)
        self.assertEqual(db.minimap_lane_opacity, .75)
        for x in (0, 12):
            self.nav.add_waypoint_world(self.aid, x, 0)
        self.nav.skip_current_waypoint()
        self.nav.skip_current_waypoint()
        restored = GpsNavigator(db, self.tmp / "route.json")
        overlay = restored.compute_minimap_overlay(self.aid, 0, 0, 1920, 1080)
        self.assertEqual([n for n, *_ in overlay["minimap_ghost"]], [1, 2])
        self.assertFalse(overlay["has_target"])
        self.assertIsNone(restored.lane_exit_marker)
        db.update_filters(minimap_lane_enabled=False)
        off_completed = restored.compute_minimap_overlay(self.aid, 0, 0, 1920, 1080)
        self.assertIsNotNone(off_completed)
        self.assertEqual([n for n, *_ in off_completed["minimap_ghost"]], [1, 2])
        self.assertFalse(off_completed["has_target"])
        self.assertEqual(off_completed["lane_dashes"], [])

    def test_current_bundle_strict_and_legacy_bundles_upgrade(self):
        db = self.db
        db.update_filters(minimap_lane_enabled=False, hide_done=True)
        file = db.export_profile_bundle(self.tmp / "bundle.json")
        current = json.loads(file.read_text(encoding="utf-8"))
        db.import_profile_bundle(file)
        self.assertFalse(db.minimap_lane_enabled)
        for version in (1, 2, 3):
            legacy = dict(current, version=version, settings=current["settings"].copy())
            del legacy["settings"]["minimap_lane_opacity"]
            if version < 3:
                del legacy["settings"]["minimap_lane_enabled"]
            if version == 1:
                for key in ("star_compass_enabled", "special_kibo_radar_enabled"):
                    del legacy["settings"][key]
            file.write_text(json.dumps(legacy), encoding="utf-8")
            db.import_profile_bundle(file, False)
            self.assertEqual(db.minimap_lane_enabled, version < 3)
            self.assertTrue(db.hide_done)
            self.assertEqual(db.minimap_lane_opacity, .75)
        for value in ("false", None):
            bad = dict(current, settings=current["settings"].copy())
            if value is None:
                del bad["settings"]["minimap_lane_enabled"]
            else:
                bad["settings"]["minimap_lane_enabled"] = value
            file.write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaises(ValueError):
                db.import_profile_bundle(file, False)
            self.assertFalse(db.minimap_lane_enabled)

    def test_opacity_drag_debounces_disk_and_uses_current_account(self):
        db = self.db
        key = "minimap_lane_opacity"
        engine = VisionEngine(db, self.nav)
        hub = ControlHubWindow(db, engine, self.nav, web_port=0, tray_enabled=False)
        self.addCleanup(hub.close)
        client = self.enterContext(TestClient(create_web_app(db, engine, gps=self.nav)))
        hub.show()
        hub.select_tab(3)
        slider = hub.findChild(QSlider, key)
        self.assertEqual((slider.accessibleName(), slider.minimum(), slider.maximum()), ("航道透明度", 15, 100))
        for width, height in ((920, 600), (1000, 660)):
            hub.resize(width, height)
            self.app.processEvents()
            self.assertTrue(slider.isVisible())
            self.assertIs(slider.parentWidget(), hub.switches["minimap_lane_enabled"].parentWidget())
            self.assertTrue(slider.parentWidget().rect().contains(slider.geometry()))
            self.assertEqual((slider.value(), hub.lane_opacity_value.text()), (75, "75%"))
        review = ROOT / "build/star-compass-review/control-hub-opacity.png"
        review.parent.mkdir(parents=True, exist_ok=True)
        self.assertTrue(hub.grab().save(str(review)))

        option = QStyleOptionSlider()
        slider.initStyleOption(option)
        handle = slider.style().subControlRect(
            QStyle.ComplexControl.CC_Slider, option, QStyle.SubControl.SC_SliderHandle, slider
        ).center()
        with patch.object(db, "_write_progress", wraps=db._write_progress) as writes:
            QTest.mousePress(slider, Qt.MouseButton.LeftButton, pos=handle)
            for dx in (-10, -20, -30):
                dest = handle + QPoint(dx, 0)
                self.app.sendEvent(slider, QMouseEvent(
                    QEvent.Type.MouseMove, QPointF(dest), QPointF(dest),
                    Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                ))
                self.assertEqual(db.minimap_lane_opacity, slider.value()/100)
            self.assertLess(slider.value(), 65)
            self.assertEqual(client.get("/api/filters").json()["filters"][key], slider.value()/100)
            self.assertEqual(hub.lane_opacity_value.text(), f"{slider.value()}%")
            QTest.mouseRelease(slider, Qt.MouseButton.LeftButton, pos=dest)
            writes.assert_not_called()
            self.assertEqual(json.loads(db.state_file.read_bytes())[key], .75)
            QTest.qWait(340)
            self.assertEqual(writes.call_count, 1)
            self.assertEqual(json.loads(db.state_file.read_bytes())[key], slider.value()/100)

        slider.setValue(39)  # Switch before the delayed save. Old edits belong to the departing account.
        other = db.create_profile("新航道")
        hub.refresh()
        self.assertEqual(slider.value(), 75)
        for supplied, expected in ((-10, .15), (4, 1.), (.83, .83)):
            result = client.post("/api/filters", json={key: supplied})
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json()["filters"][key], expected)
            hub.refresh()
            self.assertEqual(slider.value(), round(100*expected))
        self.assertEqual(client.post("/api/filters", json={key: False}).status_code, 422)
        response = client.post("/api/filters", content='{"minimap_lane_opacity":1e999}',
                               headers={"Content-Type": "application/json"})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(db.minimap_lane_opacity, .83)
        for bad in (True, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                db.update_filters(minimap_lane_opacity=bad)
        QTest.qWait(320)
        restored = MapDatabase(state_file=db.state_file)
        self.assertEqual((restored.active_profile_id, restored.minimap_lane_opacity), (other, .83))
        restored.switch_profile("default")
        self.assertEqual(restored.minimap_lane_opacity, .39)
        file = restored.export_profile_bundle(self.tmp / "opacity.json")
        bundle = json.loads(file.read_bytes())
        self.assertEqual((bundle["version"], bundle["settings"][key]), (6, .39))
        bundle["settings"][key] = 12
        file.write_text(json.dumps(bundle), encoding="utf-8")
        restored.import_profile_bundle(file, False)
        self.assertEqual(restored.minimap_lane_opacity, 1.)

    def test_real_hud_dual_capture_d3d11_layers_and_baseline_pixels(self):
        source = cv2.imdecode(np.fromfile(FIXTURE, np.uint8), cv2.IMREAD_COLOR)
        self.assertEqual(source.shape, (282, 330, 3))
        # Put the supplied crop back at its original HUD coordinates for both vision entry points.
        left, top, unit = 35, 18, 1440 / 1080
        roi = cv2.copyMakeBorder(source, top, 0, left, 0, cv2.BORDER_CONSTANT)
        frame = np.zeros((1440, 2560, 3), np.uint8)
        frame[:roi.shape[0], :roi.shape[1]] = roi
        sub = cv2.resize(frame[:, :, 1], (640, 360), interpolation=cv2.INTER_AREA)
        engine = VisionEngine(self.db, self.nav)
        proj = self.db.areas[self.aid].projection
        engine._mm_scale = .58 * proj.scale * engine._atlas_ratio[self.aid] * 1.26
        scale = engine._compute_mm_1080_px_per_native(self.aid) * unit
        px_per_m = scale * proj.scale

        def world(dx, dy):
            return proj.pixel_to_world(4096 + dx / scale, 4096 + dy / scale)

        for offset in ((-147, 165), (-40, 42), (32, -40), (86, -63), (185, -105)):
            self.nav.add_waypoint_world(self.aid, *world(*offset))
        self.nav.set_active_index(2)
        self.db.update_filters(star_compass_enabled=False, minimap_lane_enabled=False)
        ctrl = D3D11FrameLockedOverlay(self.db, engine)
        gpu = D3D11GpuEngine(desktop_duplication=False)
        self.addCleanup(gpu.close)
        baker = GpuSpriteBaker(gpu.atlas)

        def render(snap):
            rows = []
            ctrl._append_overworld_minimap_gps_instances(baker, snap, 2560, 1440, unit, rows)
            data = np.asarray(rows, np.float32)
            pixels = gpu.render_offscreen_bgra(330, 282, False, data)
            return data, pixels

        def project(snap):
            mm_u = snap.minimap_ui_scale
            return self.nav.compute_minimap_overlay(
                self.aid, snap.player_wx, snap.player_wz, 2560, 1440,
                mm_px_per_native=snap.mm_1080_px_per_native * mm_u,
                minimap_center=(snap.minimap_cx, snap.minimap_cy), minimap_scale=mm_u)

        # The JPEG contains no world-coordinate metadata. Supply a controlled terrain fix;
        # both paths still detect the actual chevron, advance GPS and emit the live minimap scale.
        def capture(offset, when, gpu_roi=False):
            args = dict(screen_rect=(0, 0, 2560, 1440), capture_mono=when)
            with patch.object(engine, "_track_overworld_minimap", return_value=(self.aid, *world(*offset), .91)):
                snap = engine.process_gpu_frame(sub, roi, **args) if gpu_roi else engine.process_frame(frame, **args)
            self.assertTrue(snap.mode == "overworld" and snap.player_known)
            return replace(snap, minimap_cx=snap.minimap_cx - left, minimap_cy=snap.minimap_cy - top)

        cpu = capture((0, 0), 100)
        self.assertAlmostEqual(cpu.mm_1080_px_per_native * unit, scale)
        baseline_rows, baseline = render(cpu)
        self.db.update_filters(minimap_lane_enabled=True)
        # Leave the incoming #2 -> #3 leg, chase beyond the disc, then rejoin 10..28 m from the crossing.
        nx, ny = 82 / math.hypot(72, 82), 72 / math.hypot(72, 82)
        capture((-16, 14), 100.1)
        capture((-16 + 36 * px_per_m * nx, 14 + 36 * px_per_m * ny), 100.2, gpu_roi=True)
        marker = self.nav.lane_exit_marker
        rim_snap = capture((128, -18), 100.25, gpu_roi=True)
        self.assertEqual(self.nav.lane_exit_marker, marker)
        rim_geometry = project(rim_snap)
        self.assertTrue(rim_geometry["in_disc"])  # checkpoint 3 is still on the disc
        self.assertIsNone(rim_geometry["lane_exit_marker"])
        rx, ry = rim_geometry["lane_exit_rim"]
        _, rim_pixels = render(rim_snap)
        with patch.object(self.nav, "compute_minimap_overlay", return_value=dict(rim_geometry, lane_exit_rim=None)):
            _, without_rim = render(rim_snap)
        rim_ink = np.any(rim_pixels != without_rim, axis=2)
        cpu = capture((0, 0), 100.3)
        native = capture((0, 0), 100.4, gpu_roi=True)
        self.assertEqual(self.nav.lane_exit_marker, marker)
        enabled_rows, enabled = render(cpu)
        other_rows, other = render(native)
        np.testing.assert_allclose(enabled_rows, other_rows)
        np.testing.assert_array_equal(enabled, other)
        self.assertIn(("minimap_ghost", 2, round(6 * unit)), baker.atlas.entries)
        self.assertIn(("minimap_upcoming", 4, round(6.5 * unit)), baker.atlas.entries)
        main_radius, dot_radius = round(7.5 * unit), round(4.5 * unit)
        self.assertIn(("lane_exit_marker", 0, main_radius), baker.atlas.entries)
        self.assertIn(("lane_exit_rim", 0, dot_radius), baker.atlas.entries)
        self.assertIn(("gps_wp", 3, "minimap_target", round(8 * unit)), baker.atlas.entries)
        self.assertGreater(len(enabled_rows) - len(baseline_rows), 15)
        # Exact legacy SDF rows, including color, both widths and opacity, on top of secondary layers.
        sdf_rows = baseline_rows[baseline_rows[:, 10] == 1.0]
        self.assertEqual(len(sdf_rows), 2)
        np.testing.assert_allclose(sdf_rows[0, [4, 5, 6, 7, 8, 11]], [.37, .76, .95, 1.85*unit, .68, .95*unit])
        np.testing.assert_allclose(sdf_rows[1, [4, 5, 6, 7, 8, 11]], [.30, .95, .75, 2.40*unit, .95, 1.32*unit])
        for row in baseline_rows:
            self.assertTrue(np.any(np.all(enabled_rows == row, axis=1)))
        cx, cy = cpu.minimap_cx, cpu.minimap_cy
        yy, xx = np.ogrid[:282, :330]
        geometry = project(cpu)
        disc = np.hypot(xx + .5 - cx, yy + .5 - cy) <= geometry["r_clip"]
        self.assertFalse(enabled[~disc, 3].any())
        self.assertGreater(rim_ink.sum(), 2 * dot_radius ** 2)
        self.assertFalse(rim_ink[~disc].any())
        rim_distances = np.hypot(xx + .5 - rx, yy + .5 - ry)[rim_ink]
        self.assertLessEqual(rim_distances.min(), 1.5)
        self.assertLessEqual(rim_distances.max(), 2 * dot_radius + 2)  # antialiasing and atlas filtering
        sample_delta = 0
        for fx, fy in ((16, -20), (32, -40), (59, -52)):
            x, y = round(cx + fx), round(cy + fy)
            a, b = baseline[y-2:y+3, x-2:x+3], enabled[y-2:y+3, x-2:x+3]
            self.assertGreater(a[:, :, 3].max(), 140)
            np.testing.assert_array_equal(a, b)
            sample_delta = max(sample_delta, int(np.abs(a.astype(int) - b).max()))
        is_dash = (enabled_rows[:, 10] == 1.) & np.isclose(enabled_rows[:, 4], .40)
        self.assertGreater(is_dash.sum(), 15)
        opaque_dashes = enabled_rows[is_dash].copy()
        opaque_dashes[:, 8] = 1.
        dash_ink = gpu.render_offscreen_bgra(330, 282, False, opaque_dashes)[:, :, 3]
        fixed = gpu.render_offscreen_bgra(330, 282, False, enabled_rows[~is_dash])
        interior = (dash_ink > 130) & (fixed[:, :, 3] == 0)
        self.assertGreater(np.count_nonzero(interior), 60)
        brightness = []
        for opacity in (.15, .45, .75, 1.):
            self.db.update_filters(minimap_lane_opacity=opacity)
            data, layer = render(cpu)
            np.testing.assert_array_equal(data[~is_dash], enabled_rows[~is_dash])
            np.testing.assert_allclose(data[is_dash, 8], opacity)
            np.testing.assert_array_equal(layer[dash_ink == 0], fixed[dash_ink == 0])
            brightness.append(round(float((layer[interior, :3] @ np.array([.114, .587, .299])).mean()), 2))
        self.assertTrue(all(b > a+12 for a, b in zip(brightness, brightness[1:])), brightness)
        changed = int(np.any(enabled != baseline, axis=2).sum())
        self.assertGreater(changed, 550)
        self.assertIsNone(geometry["lane_exit_rim"])
        mx, my = geometry["lane_exit_marker"]
        self.assertTrue(np.all(enabled[int(my), int(mx)] >= (180, 225, 245, 245)))  # bright diamond core (BGRA)
        ring = np.hypot(xx + .5 - mx, yy + .5 - my) / main_radius
        gold = (enabled[:, :, 2] > 210) & (enabled[:, :, 1] > 150) & (enabled[:, :, 0] < 150)
        self.assertGreater(np.count_nonzero(gold & (ring > .75) & (ring < 1.05)), 2 * main_radius)
        live_scale = cpu.mm_1080_px_per_native * cpu.minimap_ui_scale
        width_m = 2 * geometry["lane_half_width_px"] / (live_scale * proj.scale)
        metrics = dict(adapter=gpu.adapter_name, width_m=round(width_m, 6),
                       half_width_px=geometry["lane_half_width_px"], minimap_px_per_native=live_scale,
                       dash_luma_15_45_75_100=brightness, dash_sample_pixels=int(interior.sum()),
                       dashes=len(geometry["lane_dashes"]), ghosts=[n for n, *_ in geometry["minimap_ghost"]],
                       active=geometry["active_index"], upcoming=[n for n, *_ in geometry["minimap_upcoming"]],
                       exit_visible=geometry["lane_exit_marker"] is not None, changed_pixels=changed,
                       exit_radius_px=main_radius, rim_radius_px=dot_radius, rim_ink_pixels=int(rim_ink.sum()),
                       guide_sample_max_channel_delta=sample_delta, exterior_pixels=int(np.count_nonzero(enabled[~disc, 3])))
        self.assertTrue(save_comparison(QImage(str(FIXTURE)), (baseline, enabled, rim_pixels), metrics))
        self.assertEqual(json.loads(QImage(str(REVIEW)).text("minimap_lane_metrics")), metrics)

        # A ghost centered just inside the rim is partially drawn; one just outside emits no ink or arrow.
        self.nav.clear_route()
        for dx in (85 * unit - 1, -(85 * unit + 1)):
            self.nav.add_waypoint_world(self.aid, *world(dx, 0))
        self.nav.skip_current_waypoint()
        self.nav.skip_current_waypoint()
        rows, ghosts = render(cpu)
        self.assertTrue(len(rows) and np.all(rows[:, 10] == 0))
        self.assertFalse(ghosts[~disc, 3].any())
        self.assertGreater(ghosts[:, round(cx + 80*unit):, 3].max(), 68)
        self.assertFalse(ghosts[:, :round(cx), 3].any())
        self.nav.clear_route()
        self.assertFalse(render(cpu)[1].any())


if __name__ == "__main__":
    unittest.main()
