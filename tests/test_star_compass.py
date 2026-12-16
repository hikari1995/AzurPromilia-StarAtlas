"""Camera, minimap gate, live profiles and both native overlay render paths."""
from dataclasses import replace
from itertools import product
import json
import math
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import cv2
import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", str(Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"))
from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QFont, QFontDatabase, QImage, QPainter, QPen, QPolygonF
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from ap_map_overlay.app_meta import STATIC_DIR
from ap_map_overlay.control_hub_window import ControlHubWindow
from ap_map_overlay.database import MapDatabase, MapProjection, RAW_APBM_DIR
from ap_map_overlay.d3d11_compositor import D3D11GpuEngine
from ap_map_overlay.gps_router import GpsNavigator, GpsWaypoint
from ap_map_overlay.gpu_overlay_controller import D3D11FrameLockedOverlay, GpuSpriteBaker
from ap_map_overlay.qt_overlay import MoonlightTransparentOverlay
from ap_map_overlay.star_compass import (
    CENTER, DISK_SIZE, EGG_TEMPLATE_PATH, CompassTarget, ICON_PATH, RadarCalibration,
    SpecialKiboRadar, StarCompass, StarCompassState,
    ViewHeading, map_bearing, relative_bearing, sector_heading,
)
from ap_map_overlay.star_compass_render import _StarCompassSmoother, _icon_source, compass_sprites, paint_star_compass
from ap_map_overlay.vision_engine import VisionEngine, VisionSnapshot, locate_minimap_player_arrow


LOCK = VisionSnapshot(mode="overworld", window_found=True, player_known=True, minimap_confidence=.82,
                      player_heading_deg=0, mm_1080_px_per_native=1.25, player_npx=0, player_npy=0)
DEMO = StarCompassState(True, CompassTarget(35, 84, "测试航点"), CompassTarget(-61, 62))
REAL_MINIMAP = Path(__file__).with_name("fixtures") / "real_minimap_rare_kibo_edge.jpg"


def terrain(angle=None, *, cyan=True):
    y, x = np.mgrid[:246, :246] - 123
    noise = np.random.default_rng(8).integers(-12, 13, size=(246, 246, 1))
    disk = np.uint8(np.array([62, 89, 47]) + noise)
    if angle is not None:
        bearings = np.rad2deg(np.arctan2(x, -y))
        sector = (np.hypot(x, y) < 88) & (abs((bearings-angle+180) % 360-180) <= 28)
        ink = np.array((248, 234, 196) if cyan else (240, 240, 240))
        disk[sector] = np.uint8(.66 * disk[sector] + .34 * ink)
    return disk


def native_stamp(disk, position=(178, 106), height=32, *, raw=True, sprite=ICON_PATH):
    source = RAW_APBM_DIR / "assets/special_kibo_minimap.png" if raw else sprite
    image = cv2.imdecode(np.fromfile(source, np.uint8), cv2.IMREAD_UNCHANGED)
    w = round(image.shape[1] * height / image.shape[0])
    image = cv2.resize(image, (w, height), interpolation=cv2.INTER_AREA)
    x, y = position[0] - w//2, position[1] - height//2
    y0, y1 = max(0, y), min(disk.shape[0], y + height)
    x0, x1 = max(0, x), min(disk.shape[1], x + w)
    if y0 >= y1 or x0 >= x1:
        return disk
    region = disk[y0:y1, x0:x1]
    image = image[y0-y:y1-y, x0-x:x1-x]
    if raw:
        region[:] = image[:, :, :3]
    else:
        a = image[:, :, 3:4].astype(np.float32) / 255
        region[:] = np.uint8(region * (1-a) + image[:, :, :3] * a)
    return disk


def erase_real_egg(image):
    mask = np.zeros(image.shape[:2], np.uint8)
    cv2.ellipse(mask, (71, 122), (15, 18), 0, 0, 360, 255, -1)
    cv2.fillConvexPoly(mask, np.int32([(61, 138), (82, 138), (82, 143),
                                       (74, 150), (68, 150), (61, 144)]), 255)
    return cv2.inpaint(image, mask, 4, cv2.INPAINT_TELEA)


def scaled_real_hud(source, scale):
    # Restore the entire screenshot, including the outside buttons, to its
    # original top-left viewport anchor before normal production extraction.
    resized = cv2.resize(source, None, fx=scale, fy=scale,
                         interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR)
    left, top = round(35 * scale), round(18 * scale)
    roi = cv2.copyMakeBorder(resized, top, 0, left, 0, cv2.BORDER_CONSTANT)
    return roi, (round(2560 * scale), round(1440 * scale)), (left, top)


def pixels(image):
    image = image.convertToFormat(QImage.Format.Format_RGBA8888)
    data = image.constBits()
    data.setsize(image.sizeInBytes())
    return np.frombuffer(data, dtype=np.uint8).reshape(image.height(), image.width(), 4).copy()


def canvas(state, w=1280, h=720):
    image = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    paint_star_compass(painter, state, w, h)
    painter.end()
    return image


def save_real_calibration(path, original, erased, measurement, state):
    """Draw the camera vector in the source image and use the production HUD painter for the preview."""
    col, gap, margin = 528, 32, 40
    panel_h, top = 451, 155
    review = QImage(2*margin + 3*col + 2*gap, 756, QImage.Format.Format_RGB32)
    review.fill(QColor("#12212c"))
    p = QPainter(review)
    p.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)

    def text(x, y, s, size, color="#f0f6f7", bold=False):
        font = QFont("Microsoft YaHei")
        font.setPixelSize(size)
        font.setBold(bold)
        p.setFont(font)
        p.setPen(QColor(color))
        p.drawText(QPointF(x, y), s)

    muted, mint, gold, rose = "#b0c5cd", "#67edd4", "#ffe17c", "#ff8db0"
    text(margin, 61, "珍迹奇波实机校准", 40, bold=True)
    text(margin, 96, "同一张游戏小地图   ·   原图 330 × 282   ·   视觉雷达 246 × 246", 19, muted)
    xs = [margin + i * (col + gap) for i in range(3)]
    for x, label in zip(xs, ("原图命中与镜头朝向", "移除蛋标后的同帧对照", "周身星弧指向预览")):
        text(x, 140, label, 24, bold=True)
    for x, img in zip(xs, (original, erased)):
        rgb = np.ascontiguousarray(img[:, :, ::-1])
        qi = QImage(rgb.data, rgb.shape[1], rgb.shape[0], rgb.strides[0], QImage.Format.Format_RGB888)
        p.drawImage(QRectF(x, top, col, panel_h), qi)

    # Coordinates and angles on this panel come directly from the measured disk.
    p.save()
    p.translate(xs[0], top)
    p.scale(col / original.shape[1], panel_h / original.shape[0])
    cx, cy = measurement["source_disk_center"]
    radius = measurement["source_usable_radius"]
    p.setPen(QPen(QColor(mint), 1.3, Qt.PenStyle.DashLine))
    p.drawEllipse(QPointF(cx, cy), *radius)
    p.setPen(QPen(QColor(gold), 1.8))
    p.drawRect(QRectF(*measurement["source_box"]))
    p.translate(cx, cy)
    p.rotate(measurement["view_deg"])
    p.setPen(QPen(QColor("#272033"), 3.5, cap=Qt.PenCapStyle.RoundCap))
    p.drawLine(QPointF(0, 0), QPointF(0, -63))
    p.setPen(QPen(QColor(rose), 1.8, cap=Qt.PenCapStyle.RoundCap))
    p.drawLine(QPointF(0, 0), QPointF(0, -63))
    p.setBrush(QColor(rose))
    p.drawPolygon(QPolygonF([QPointF(0, -68), QPointF(-3, -60), QPointF(3, -60)]))
    p.restore()

    # A neutral player-centred reference grid keeps the actual 720p sprites legible.
    p.save()
    p.setClipRect(QRectF(xs[2], top, col, panel_h))
    p.fillRect(QRectF(xs[2], top, col, panel_h), QColor("#202f3b"))
    p.translate(xs[2] + col/2, top + panel_h/2)
    p.scale(1.32, 1.32)
    p.setPen(QPen(QColor("#47606d"), 1, Qt.PenStyle.DashLine))
    p.drawEllipse(QPointF(0, 0), 115, 115)
    p.drawLine(QPointF(-170, 0), QPointF(170, 0))
    p.drawLine(QPointF(0, -135), QPointF(0, 135))
    for dx, dy, label in ((-7,-143,"前"), (-7,155,"后"), (-185,5,"左"), (175,5,"右")):
        text(dx, dy, label, 13, muted)
    p.setBrush(QColor("#d8e8e6"))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawEllipse(QPointF(0, 0), 3.5, 3.5)
    text(-13, 23, "玩家", 13, muted)
    p.translate(-640, -360)
    paint_star_compass(p, state, 1280, 720)
    p.restore()

    hx, hy = measurement["source_hit"]
    text(xs[0], 647, f"蛋标中心  ({hx:.1f}, {hy:.1f})    得分  {measurement['score']:.4f}", 21, gold, True)
    text(xs[0], 686, f"粉色箭头   镜头 {measurement['view_deg']:.1f}°", 19, rose)
    text(xs[0], 719, "青色虚线   雷达有效圆环", 19, mint)
    text(xs[1], 647, f"{measurement['negative_frames']} 帧   ·   0 候选   ·   0 提示", 23, mint, True)
    text(xs[1], 686, "保留普通奇波、帐篷、矿箱及玩家箭头", 19, muted)
    text(xs[1], 719, "保留问号、星脉与全部圆外按钮", 19, muted)
    text(xs[2], 647, f"右后方   {state.kibo.angle_deg:+.1f}°", 24, gold, True)
    text(xs[2], 686, f"北起顺时针方位   {measurement['bearing_deg']:.1f}°", 19, muted)
    text(xs[2], 719, "共用稀有图标与金紫星弧，距离按定位比例估算", 18, muted)
    p.end()
    return review.save(str(path))


class HeadingAndRadarTests(unittest.TestCase):
    def test_egg_template_rebuild_and_release_manifest(self):
        from PIL import Image
        from scripts.build_rare_kibo_template import build_template
        from scripts.build_release import ROOT, manifest

        with Image.open(EGG_TEMPLATE_PATH) as image:
            self.assertEqual((image.mode, image.size), ("RGBA", (29, 34)))
            np.testing.assert_array_equal(np.asarray(image), np.asarray(build_template()))
        files = manifest()
        self.assertIn(EGG_TEMPLATE_PATH.relative_to(ROOT), files)
        self.assertIn(ICON_PATH.relative_to(ROOT), files)
        self.assertNotIn(REAL_MINIMAP.resolve().relative_to(ROOT), files)

    def test_white_and_cyan_sectors_all_quadrants_and_clutter(self):
        for angle in (0, 17, 45, 90, 135, 180, 224, 270, 316, 357):
            with self.subTest(angle=angle):
                disk = terrain(angle, cyan=angle % 2 == 0)
                cv2.circle(disk, (156, 146), 6, (239, 242, 244), -1)
                cv2.rectangle(disk, (0, 0), (48, 48), (252, 250, 250), -1)
                self.assertLess(abs(relative_bearing(sector_heading(disk), angle)), 3.1)
        self.assertIsNone(sector_heading(terrain()))
        self.assertIsNone(sector_heading(np.full((246, 246, 3), 220, np.uint8)))

    def test_heading_crosses_north_and_holds_then_uses_validated_arrow(self):
        view = ViewHeading()
        self.assertIsNone(view.update(None, None, 0))
        self.assertAlmostEqual(view.update(terrain(354), 170, 1), 354, delta=2)
        angle = view.update(terrain(6), 170, 1.06)
        self.assertLess(abs(relative_bearing(angle, 0)), 6)
        self.assertEqual(view.update(None, 85, 1.16), angle)
        turning = view.update(None, 85, 1.19)
        self.assertTrue(0 < relative_bearing(turning, angle) < 40)
        self.assertEqual(view.update(None, None, 1.21), turning)
        self.assertLess(abs(relative_bearing(view.update(None, 85, 2), 85)), 1)

    def test_subdegree_sector_centers_and_fine_motion(self):
        y, x = np.mgrid[:246, :246] - CENTER
        radius, bearings = np.hypot(x, y), np.rad2deg(np.arctan2(x, -y))
        base = terrain().astype(np.float32)
        errors = []
        for angle in np.r_[np.arange(.18, 360, 11.23), 358.8, 359.35, 359.9]:
            flank = 28 - np.abs((bearings-angle+180) % 360 - 180)
            coverage = np.clip(.5 + np.deg2rad(flank) * radius, 0, 1) * (radius < 88)
            disk = np.uint8(base + (244-base) * (.34*coverage[:, :, None]))
            errors.append(abs(relative_bearing(sector_heading(disk), angle)))
        self.assertLess(max(errors), .6, errors)
        self.assertLess(np.median(errors), .2)
        view = ViewHeading()
        with patch("ap_map_overlay.star_compass.sector_heading", side_effect=(18., 18.3)):
            view.update(disk, 0, 0.)
            self.assertGreater(view.update(disk, 0, .02), 18.)

    def test_map_and_camera_relative_quadrants(self):
        for vector, bearing in (((0,-1),0), ((1,0),90), ((0,1),180), ((-1,0),270), ((1,-1),45)):
            self.assertAlmostEqual(map_bearing(*vector), bearing)
        for camera in (0, 45, 90, 179, 270, 358):
            for expected in (0, 90, -90, -180):
                self.assertEqual(relative_bearing((camera + expected) % 360, camera), expected)

    def test_rotated_atlas_coast_and_wrong_area(self):
        projection = MapProjection(2048, 2048, 1024, 1024, 0, 0, 35)
        px, py = projection.world_to_pixel(30, 40)
        tx, ty = projection.world_to_pixel(30, 124)
        snap = replace(LOCK, player_npx=px, player_npy=py, player_wx=30, player_wz=40,
                       player_heading_deg=35, minimap_confidence=0)
        target = GpsWaypoint("n", snap.active_area_id, 30, 124, tx, ty, "北")
        tracker = StarCompass()
        tracker.configure(snap, True, True, 3, 0)
        tracker.observe(snap, None, 1, radar_enabled=True)
        result = tracker.snapshot(snap, target, projection.scale)
        self.assertAlmostEqual(result.gps.angle_deg, 0)
        self.assertEqual(result.gps.distance_m, 84)
        self.assertIsNone(result.kibo)
        self.assertTrue(tracker.snapshot(snap, replace(target, area_id=200000), 2).is_empty)

    def test_calibration_errors_fail_closed(self):
        for invalid in (dict(min_lock_confidence=0), dict(confirm_frames=1), dict(target_hold_s=0),
                        dict(usable_radius_px=125), dict(distance_multiplier=0)):
            with self.assertRaises(ValueError):
                RadarCalibration(**invalid)
        radar = SpecialKiboRadar(RadarCalibration(body_hsv_min=(170,240,250), body_hsv_max=(179,255,255)))
        for n in range(3):
            self.assertFalse(radar.observe(replace(LOCK, frame_id=n), native_stamp(terrain()), n*.1))
        self.assertIsNone(radar.position)

    def test_native_capture_and_transparent_sprite_at_multiple_scales(self):
        for raw in (True, False):
            for height in (24, 32, 38):
                with self.subTest(raw=raw, height=height):
                    radar = SpecialKiboRadar()
                    disk = native_stamp(terrain(21), height=height, raw=raw)
                    for n in range(2):
                        self.assertFalse(radar.observe(replace(LOCK, frame_id=n), disk, n*.1))
                        self.assertIsNone(radar.position)
                    self.assertTrue(radar.observe(replace(LOCK, frame_id=2), disk, .2))
                    self.assertLess(math.dist(radar.position, (178, 106)), 8)

    def test_repeat_polls_and_pause_cannot_confirm_a_single_frame(self):
        radar = SpecialKiboRadar()
        disk = native_stamp(terrain())
        for n in range(6):
            self.assertFalse(radar.observe(LOCK, disk, n*.02))
        self.assertEqual(radar.hits, 1)
        self.assertFalse(radar.observe(replace(LOCK, frame_id=1), disk, .2))
        self.assertFalse(radar.observe(replace(LOCK, frame_id=2), disk, 3))
        self.assertEqual(radar.hits, 1)
        self.assertIsNone(radar.position)

    def test_gate_clears_existing_hit_without_running_classifier(self):
        positive = native_stamp(terrain())
        for invalid in (replace(LOCK, mode="loading"), replace(LOCK, mode="menu"),
                        replace(LOCK, mode="abyss"), replace(LOCK, mode="battle_result"),
                        replace(LOCK, mode="big_map"), replace(LOCK, player_known=False),
                        replace(LOCK, minimap_confidence=0), replace(LOCK, minimap_confidence=.54)):
            radar = SpecialKiboRadar()
            for n in range(3):
                radar.observe(replace(LOCK, frame_id=n), positive, n*.1)
            self.assertIsNotNone(radar.position)
            with patch.object(radar, "_find_icon", side_effect=AssertionError("Classifier outside gate")):
                now = 3. if invalid.mode == "overworld" and invalid.player_known else .4
                self.assertFalse(radar.observe(invalid, positive, now))
            self.assertEqual((radar.hits, radar.pending, radar.position), (0, None, None))
            self.assertFalse(radar.observe(LOCK, positive, now+.1))
            self.assertIsNone(radar.position)

    def test_circle_edge_purple_impostors_and_spatial_streak(self):
        radar = SpecialKiboRadar()
        distractor = terrain()
        cv2.circle(distractor, (168, 103), 11, (214, 116, 166), -1)
        cv2.rectangle(distractor, (157, 111), (179, 118), (50, 165, 236), -1)
        no_gold = native_stamp(terrain(), raw=False)
        hsv = cv2.cvtColor(no_gold, cv2.COLOR_BGR2HSV)
        no_gold[cv2.inRange(hsv, radar.config.gold_hsv_min, radar.config.gold_hsv_max) != 0] = (81, 103, 55)
        for disk in (distractor, no_gold, native_stamp(terrain(), (24, 24)),
                     native_stamp(terrain(), (229, 212)), terrain()):
            for n in range(4):
                self.assertFalse(radar.observe(replace(LOCK, frame_id=n), disk, n*.1))
                self.assertIsNone(radar.position)
        for n, pos in enumerate(((180, 110), (180, 110), (85, 100), (180, 110), (85, 100))):
            self.assertFalse(radar.observe(replace(LOCK, frame_id=n), native_stamp(terrain(), pos), n*.1))
            self.assertIsNone(radar.position)
        # This original regression coordinate is inside the circle (0.86 R).
        self.assertIsNotNone(radar._find_icon(native_stamp(terrain(), (229, 125))))

    def test_both_templates_on_clipped_rim_and_outside_the_circle(self):
        radar = SpecialKiboRadar()
        cases = product((ICON_PATH, EGG_TEMPLATE_PATH), (24, 32, 44), (.95, .98, 1.04), range(0, 360, 45))
        for sprite, height, fraction, angle in cases:
            with self.subTest(sprite=sprite.name, height=height, radius=fraction, angle=angle):
                theta = math.radians(angle)
                center = tuple(round(CENTER + fraction * CENTER * d)
                               for d in (math.sin(theta), -math.cos(theta)))
                disk = native_stamp(terrain(), center, height, raw=False, sprite=sprite)
                # Discard everything outside the circle, including the
                # occluded half of a positive. No exterior pixels can vote.
                disk[radar.disk_mask == 0] = (0, 0, 0)
                match = radar._find_icon(disk)
                if fraction > 1 or sprite == EGG_TEMPLATE_PATH:
                    self.assertIsNone(match)
                else:
                    self.assertIsNotNone(match)
                    self.assertLess(math.dist(match.center, center), 2)

    def test_marginal_fix_needs_geometry_then_uses_same_detector_through_coast(self):
        radar = SpecialKiboRadar()
        positive = native_stamp(terrain(), raw=False, sprite=ICON_PATH)
        self.assertIsNone(sector_heading(positive))
        live = replace(LOCK, minimap_confidence=.46, minimap_cx=194, minimap_cy=165, minimap_ui_scale=1.33)
        cases = ((replace(live, minimap_confidence=.44), positive),
                 (replace(live, minimap_cx=24), positive), (replace(live, mm_1080_px_per_native=0), positive))
        with patch.object(radar, "_find_icon", side_effect=AssertionError("缺少独立视觉证据")):
            for n, (snap, disk) in enumerate(cases):
                self.assertFalse(radar.observe(replace(snap, frame_id=n), disk, n*.1))
                self.assertEqual(radar.hits, 0)
        candidate = radar._find_icon(positive)
        self.assertIsNotNone(candidate)
        with patch.object(radar, "_find_icon", return_value=replace(candidate, score=.89)):
            for n, confidence in enumerate((.46, 0., 0., .46, 0.), 4):
                self.assertEqual(radar.observe(replace(live, frame_id=n, minimap_confidence=confidence),
                                               positive, n*.1), n == 6)
        self.assertIsNotNone(radar.position)
        with patch.object(radar, "_find_icon", side_effect=AssertionError("过期定位")):
            self.assertFalse(radar.observe(replace(live, frame_id=9, minimap_confidence=0), positive, 3.21))
        self.assertIsNone(radar.position)

    def test_pulsing_glow_and_earless_gold_egg_never_vote(self):
        radar = SpecialKiboRadar()
        background = terrain(42)
        y, x = np.mgrid[:246, :246]
        radius = ((x-184)/10.)**2 + ((y-121)/13.)**2
        for peak_frames in (2, 3):
            frames = []
            for strength in (.68, .85, 1.)[:peak_frames]:
                warm = np.exp(-radius * .65)[:, :, None] * strength
                core = np.exp(-radius * 2.8)[:, :, None] * strength
                light = background*(1-warm) + np.array([106, 218, 255])*warm + 220*core
                frames.append(np.uint8(np.clip(light, 0, 255)))
            frames += [background]*3
            for n in range(len(frames)*4):
                disk = frames[n % len(frames)]
                self.assertIsNone(radar._find_icon(disk))
                self.assertFalse(radar.observe(replace(LOCK, frame_id=n), disk, n/50))
                self.assertIsNone(radar.position)
        # A closed pale shell around a smooth gold blob also lacks the two ears.
        fake = native_stamp(background.copy(), (184, 121), 34, raw=False, sprite=EGG_TEMPLATE_PATH)
        cv2.ellipse(fake, (184, 122), (8, 12), 0, 0, 360, (96, 170, 206), -1, cv2.LINE_AA)
        self.assertIsNone(radar._find_icon(fake))
        # Keep the authentic shell and colours, removing only the peaks of
        # the two ears. The previous colour matcher scored this oval 0.95.
        sprite = cv2.imdecode(np.fromfile(EGG_TEMPLATE_PATH, np.uint8), cv2.IMREAD_UNCHANGED)
        sprite[8:13, 7:23, :3] = sprite[7:8, 7:23, :3]
        fake = background.copy()
        patch_area = fake[104:138, 170:199]
        alpha = sprite[:, :, 3:4] / 255.
        patch_area[:] = np.uint8(sprite[:, :, :3]*alpha + patch_area*(1-alpha))
        for n in range(24):
            disk = fake if n % 6 < 3 else background
            self.assertIsNone(radar._find_icon(disk))
            self.assertFalse(radar.observe(replace(LOCK, frame_id=n), disk, 2+n/50))
            self.assertIsNone(radar.position)

    def test_mount_hud_static_artifact_suppressed_while_wild_kibo_tracks(self):
        radar = SpecialKiboRadar()
        # 1. Screen-locked artifact (e.g. white dragon mount icon stuck at ~40m) stays at the
        #    exact same minimap pixel while the player flies 24m across the world -> suppressed.
        disk = native_stamp(terrain(7), (195, 123), 30, raw=False, sprite=ICON_PATH)
        for step in range(8):
            snap = replace(LOCK, frame_id=step, player_wx=float(step * 4), player_wz=0.0)
            radar.observe(snap, disk, step * 0.15)
        self.assertIsNone(radar.position)
        # Continues suppressing while still mounted at that spot.
        self.assertFalse(radar.observe(replace(LOCK, frame_id=9, player_wx=36.0, player_wz=0.0), disk, 1.35))
        self.assertIsNone(radar.position)
        # After dismounting (blank frames > target_hold_s), a real wild kibo shifts on the minimap
        # as the player approaches and remains steadily tracked.
        blank = terrain(7)
        radar.observe(replace(LOCK, frame_id=10, player_wx=36.0, player_wz=0.0), blank, 2.6)
        radar.observe(replace(LOCK, frame_id=11, player_wx=36.0, player_wz=0.0), blank, 2.8)
        for step in range(8):
            # Player moves east 3.5m/step -> world-fixed kibo shifts west ~6.5px/step on minimap.
            kx = int(round(195 - step * 6.5))
            wild_disk = native_stamp(terrain(7), (kx, 123), 30, raw=False, sprite=ICON_PATH)
            snap = replace(LOCK, frame_id=12 + step, player_wx=36.0 + step * 3.5, player_wz=0.0)
            radar.observe(snap, wild_disk, 3.0 + step * 0.15)
        self.assertIsNotNone(radar.position)
        self.assertLess(abs(radar.position[0] - (195 - 7 * 6.5)), 8.0)

    def test_altitude_chevrons_and_icon_resolution(self):
        radar = SpecialKiboRadar()
        for sprite in (ICON_PATH, EGG_TEMPLATE_PATH):
            for h in (20, 32, 44):
                for tip in (-1, 0, 1):
                    with self.subTest(sprite=sprite.name, height=h, chevron=tip):
                        disk = native_stamp(terrain(), (84, 85), h, raw=False, sprite=sprite)
                        if tip:
                            y = 85 + h//2 + 5
                            points = np.int32([(79, y - 2*tip), (84, y + 2*tip), (89, y - 2*tip)])
                            cv2.polylines(disk, [points], False, (135, 225, 244), 2, cv2.LINE_AA)
                        match = radar._find_icon(disk)
                        if sprite == EGG_TEMPLATE_PATH:
                            self.assertIsNone(match)
                        else:
                            self.assertIsNotNone(match)
                            self.assertLess(math.dist(match.center, (84, 85)), 2)

    def test_confirm_fade_cooldown_gap_and_distance_calibration(self):
        tracker = StarCompass(RadarCalibration(sound_cooldown_s=2, distance_multiplier=1.2))
        positive = native_stamp(terrain(90), (180, 123), raw=False)
        wp = GpsWaypoint("w", LOCK.active_area_id, 84, 0, 40, 0, "北门")

        def observe(frame, disk, now):
            snap = replace(LOCK, frame_id=frame)
            tracker.configure(snap, True, True, 0, 0)
            edge = tracker.observe(snap, disk, now, radar_enabled=True)
            result = tracker.snapshot(snap, wp, 2.0)
            self.assertEqual(edge, result.sound_edge)
            return result

        for n in range(3):
            result = observe(n, positive, n*.1)
        self.assertTrue(result.sound_edge)
        self.assertAlmostEqual(result.gps.angle_deg, 0, delta=2)
        self.assertEqual((result.gps.distance_m, result.gps.label), (84, "北门"))
        self.assertAlmostEqual(result.kibo.angle_deg, 0, delta=3)
        self.assertAlmostEqual(result.kibo.distance_m, 57 * 184/246 / 2.5 * 1.2, delta=1)
        self.assertFalse(observe(3, positive, .3).sound_edge)
        for i, now in enumerate((.32, .5, .8, 1.29), 4):
            self.assertEqual(observe(i, terrain(90), now).kibo.opacity, 1.)
        self.assertAlmostEqual(observe(8, terrain(), 1.475).kibo.opacity, .5)
        self.assertIsNone(observe(9, terrain(), 1.66).kibo)
        for i in range(10, 13):
            result = observe(i, positive, 1.7 + (i-10)*.05)
        self.assertIsNotNone(result.kibo)
        self.assertFalse(result.sound_edge)
        self.assertIsNone(observe(13, positive, 4).kibo)
        self.assertIsNone(observe(14, positive, 4.1).kibo)
        self.assertTrue(observe(15, positive, 4.2).sound_edge)

    def test_render_clock_at_165hz_crosses_north_fades_and_settles(self):
        smoother = _StarCompassSmoother()
        target = CompassTarget(358, 20)
        goal = StarCompassState(True, target, target)
        states = [smoother.update(goal, n/165) for n in range(32)]
        alphas = [s.kibo.opacity for s in states]
        self.assertEqual((alphas[0], alphas[-1]), (0., 1.))
        self.assertTrue(all(b > a for a, b in zip(alphas[:29], alphas[1:30])))
        self.assertAlmostEqual(alphas[15], (15/165)/.18)
        end = CompassTarget(2, 100)
        goal = StarCompassState(True, end, end)
        states = [smoother.update(goal, 1+n/165) for n in range(90)]
        for key in ("gps", "kibo"):
            targets = [getattr(s, key) for s in states]
            angles = [relative_bearing(t.angle_deg, 358) for t in targets]
            self.assertTrue(all(0 <= b-a < .6 for a, b in zip(angles, angles[1:])))
            self.assertGreater(len(set(angles)), 25)
            self.assertAlmostEqual(targets[7].distance_m, 100 - 80*math.exp(-7/(165*.045)))
            self.assertEqual(targets[-1], end)
        self.assertFalse(smoother.moving)
        rates = []
        for hz in (30, 60, 165):
            s = _StarCompassSmoother()
            s.update(StarCompassState(True, target), 0)
            for n in range(hz//3 + 1):
                s.update(StarCompassState(True, end), 1+n/hz)
            rates.append(s.state.gps.distance_m)
        self.assertLess(max(rates)-min(rates), 1e-8)
        empty = StarCompassState(True, end)
        alphas = [smoother.update(empty, 2+n/165).kibo for n in range(60)]
        self.assertAlmostEqual(alphas[29].opacity, 1-29/(165*.35))
        self.assertIsNone(alphas[-1])
        self.assertFalse(smoother.moving)
        smoother.update(goal, 3.)
        smoother.update(goal, 3.3)
        lost_fix = smoother.update(replace(goal, kibo=None, radar_locked=False), 3.31)
        self.assertIsNone(lost_fix.kibo)
        self.assertEqual(lost_fix.gps, end)


class CompassIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(patch.dict(os.environ, {"AP_DISABLE_UPDATE_CHECK": "1"}))
        cls.app = QApplication.instance() or QApplication([])
        for font in ("segoeui.ttf", "seguisb.ttf", "msyh.ttc"):
            QFontDatabase.addApplicationFont(str(Path(os.environ["QT_QPA_FONTDIR"]) / font))
        cls.temp = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix="star-compass-")))
        cls.review = Path(os.getenv("STAR_COMPASS_REVIEW_DIR", str(cls.temp)))
        cls.review.mkdir(exist_ok=True, parents=True)
        cls.db = MapDatabase(state_file=cls.temp / "progress.json")
        cls.gps = GpsNavigator(cls.db, None)
        cls.chime = Mock()
        cls.engine = VisionEngine(cls.db, cls.gps, on_special_kibo=cls.chime)

    def setUp(self):
        self.db.update_filters(overlay_enabled=True, star_compass_enabled=True, special_kibo_radar_enabled=True,
                               overlay_minimap_gps_enabled=True)
        self.gps.clear_route()
        self.engine.set_capture_idle()
        self.engine._compass = StarCompass()
        self.chime.reset_mock()

    def _real_capture_disk(self, source, scale):
        roi, viewport, (left, top) = scaled_real_hud(source, scale)
        arrow = locate_minimap_player_arrow(roi, viewport)
        self.assertIsNotNone(arrow)
        yaw, cx, cy, unit = arrow
        disk = self.engine._extract_minimap_full_246(roi, mm_geom=(cx, cy, unit))
        self.assertIsNotNone(disk)
        r = 92 * unit
        # Pixel-edge origin and scale map the normalized hit back to the original JPEG.
        origin = (np.array([round(cx-r) - left, round(cy-r) - top]) / scale)
        step = np.array([round(cx+r) - round(cx-r), round(cy+r) - round(cy-r)]) / (DISK_SIZE * scale)
        return disk, yaw, origin, step

    def _real_world_frames(self, source, scale, now, count):
        self.engine.set_capture_idle()
        self.chime.reset_mock()
        roi, (w, h), _ = scaled_real_hud(source, scale)
        frame = np.zeros((h, w, 3), np.uint8)
        frame[:roi.shape[0], :roi.shape[1]] = roi
        sub = cv2.resize(frame[:, :, 1], (w//4, h//4), interpolation=cv2.INTER_AREA)
        for n in range(count):
            args = dict(screen_rect=(0, 0, w, h), capture_mono=now + n*.1)
            snap = (self.engine.process_gpu_frame(sub, roi, **args) if n % 2
                    else self.engine.process_frame(frame, **args))
            self.assertEqual(snap.mode, "overworld")
            yield snap

    def test_real_rare_egg_full_capture_scales_confirm_heading_and_zero_false_positives(self):
        original = cv2.imdecode(np.fromfile(REAL_MINIMAP, np.uint8), cv2.IMREAD_COLOR)
        self.assertEqual(original.shape, (282, 330, 3))
        erased = erase_real_egg(original)
        changed = np.any(original != erased, axis=2)
        self.assertGreater(changed.sum(), 600)
        changed[104:151, 56:87] = False
        self.assertFalse(changed.any(), "抹除区域覆盖了其他实机图标")
        self.db.update_filters(overlay_minimap_gps_enabled=False)
        for i, scale in enumerate((.75, 1.0, 1.35, 1.5)):  # 1080p, 1440p, fractional HUD scaling, 2160p
            with self.subTest(scale=scale):
                disk, _, _, _ = self._real_capture_disk(original, scale)
                heading = sector_heading(disk)
                self.assertIsNotNone(heading)
                self.assertTrue(155 <= heading <= 170, heading)
                tracker = self.engine._compass
                # Shiny eggs on the minimap must never be reported as shiny wild kibos.
                self.assertIsNone(tracker.radar._find_icon(disk))
                now = 1000 + 90*i
                for snap in self._real_world_frames(original, scale, now, 7):
                    self.assertIsNone(snap.star_compass.kibo)
                    self.assertFalse(snap.star_compass.sound_edge)
                    self.assertTrue(snap.star_compass.is_empty)
                self.chime.assert_not_called()

                negative, _, _, _ = self._real_capture_disk(erased, scale)
                self.assertIsNone(tracker.radar._find_icon(negative))
                for snap in self._real_world_frames(erased, scale, now + 30, 5):
                    self.assertTrue(snap.star_compass.is_empty)
                self.chime.assert_not_called()

    def test_real_fading_cone_rotates_and_survives_central_occlusion(self):
        image = cv2.imdecode(np.fromfile(REAL_MINIMAP, np.uint8), cv2.IMREAD_COLOR)
        disk, _, _, _ = self._real_capture_disk(image, 1)
        heading = sector_heading(disk)
        cv2.circle(disk, (123, 123), 26, (40, 190, 255), -1)
        for turn in (0, 90, 180, 270):
            rot = cv2.getRotationMatrix2D((CENTER, CENTER), -turn, 1)
            rotated = cv2.warpAffine(disk, rot, (DISK_SIZE, DISK_SIZE))
            measured = sector_heading(rotated)
            self.assertIsNotNone(measured)
            self.assertLess(abs(relative_bearing(measured, heading + turn)), 3.1)

    def test_real_egg_transplanted_to_outer_arc_with_original_hud(self):
        original = cv2.imdecode(np.fromfile(REAL_MINIMAP, np.uint8), cv2.IMREAD_COLOR)
        background, _, _, _ = self._real_capture_disk(erase_real_egg(original), 1)
        for fraction in (.95, .98):
            for angle in (270, 285, 315):
                with self.subTest(kind="egg_ignored", radius=fraction, angle=angle):
                    theta = math.radians(angle)
                    center = tuple(round(CENTER + fraction * CENTER * d)
                                   for d in (math.sin(theta), -math.cos(theta)))
                    egg_radar = SpecialKiboRadar()
                    egg_disk = native_stamp(background.copy(), center, 34, raw=False, sprite=EGG_TEMPLATE_PATH)
                    egg_disk[egg_radar.disk_mask == 0] = background[egg_radar.disk_mask == 0]
                    for n in range(3):
                        self.assertFalse(egg_radar.observe(replace(LOCK, frame_id=n), egg_disk, .1*n))
                    self.assertIsNone(egg_radar.position)

            for angle in (255, 270, 285):
                with self.subTest(kind="kibo_detected", radius=fraction, angle=angle):
                    theta = math.radians(angle)
                    center = tuple(round(CENTER + fraction * CENTER * d)
                                   for d in (math.sin(theta), -math.cos(theta)))
                    kibo_radar = SpecialKiboRadar()
                    kibo_disk = native_stamp(background.copy(), center, 34, raw=False, sprite=ICON_PATH)
                    kibo_disk[kibo_radar.disk_mask == 0] = background[kibo_radar.disk_mask == 0]
                    for n in range(3):
                        self.assertEqual(kibo_radar.observe(replace(LOCK, frame_id=n), kibo_disk, .1*n), n == 2)
                    self.assertLess(math.dist(kibo_radar.position, center), 2)

    def test_terrain_flank_does_not_override_real_player_chevron(self):
        source = Path(__file__).with_name("fixtures") / "minimap_tristate_gt.bin"
        fixture = cv2.imdecode(np.fromfile(source, np.uint8), cv2.IMREAD_COLOR)
        h, w = fixture.shape[:2]
        frame = np.zeros((1440,2560,3), np.uint8)
        frame[31:31+h,2:2+w] = fixture
        snap = self.engine.process_frame(frame, screen_rect=(0,0,2560,1440))
        self.assertEqual(snap.mode, "overworld")
        geometry = (snap.minimap_cx, snap.minimap_cy, snap.minimap_ui_scale)
        disk = self.engine._extract_minimap_full_246(frame, mm_geom=geometry)
        self.assertIsNone(sector_heading(disk))
        self.assertAlmostEqual(ViewHeading().update(disk, snap.player_heading_deg, 1), 210, delta=3)

    def test_atlas_localization_to_radar_without_mocked_fix(self):
        if __package__:
            from .test_engine_core import _synthesize_overworld_frame
        else:
            from test_engine_core import _synthesize_overworld_frame
        puzzle = [p for p in self.db.pois_by_area[100000] if p.category == "kibo_puzzle"][5]
        frame = _synthesize_overworld_frame(self.engine, 100000, puzzle.world_x+20, puzzle.world_z)
        sub = cv2.resize(frame[:, :, 1], (640,360), interpolation=cv2.INTER_AREA)
        self.db.update_filters(overlay_minimap_gps_enabled=False)
        good = 0
        for i in range(9):
            if i == 2:
                native_stamp(frame, (257, 196), 30)
            args = dict(screen_rect=(0,0,2560,1440), capture_mono=100+i*.25)
            snap = (self.engine.process_gpu_frame(sub, frame[:350,:390], **args) if i%2
                    else self.engine.process_frame(frame, **args))
            self.assertEqual(snap.mode, "overworld")
            if i >= 2 and snap.minimap_confidence >= RadarCalibration().min_lock_confidence:
                good += 1
            else:
                good = 0
            self.assertEqual(snap.star_compass.kibo is not None, good >= 3)
        self.assertGreaterEqual(good, 3)
        self.assertIsNone(snap.star_compass.gps)
        self.chime.assert_called_once_with()

    def test_negative_game_captures_through_both_vision_entries(self):
        catches = sorted((RAW_APBM_DIR / "data/catches").rglob("*.jpg"))
        if not catches:
            self.skipTest("未安装本地实机负样本")
        with patch.object(self.engine._compass.radar, "_find_icon", side_effect=AssertionError("菜单触发了雷达")):
            for path in catches:
                frame = cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_COLOR)
                h, w = frame.shape[:2]
                roi = frame[:round(h*.25), :round(w*.23)]
                sub = cv2.resize(frame[:, :, 1], (w//4, h//4), interpolation=cv2.INTER_AREA)
                for _ in range(3):
                    for snap in (self.engine.process_frame(frame, screen_rect=(0,0,w,h)),
                                 self.engine.process_gpu_frame(sub, roi, screen_rect=(0,0,w,h))):
                        self.assertNotEqual(snap.mode, "overworld", path.name)
                        self.assertTrue(snap.star_compass.is_empty)
        self.chime.assert_not_called()

    def test_cpu_and_gpu_coast_feed_fresh_real_disks_without_gps(self):
        self.db.update_filters(overlay_minimap_gps_enabled=False)
        original = cv2.imdecode(np.fromfile(REAL_MINIMAP, np.uint8), cv2.IMREAD_COLOR)
        with_kibo = native_stamp(erase_real_egg(original), (71, 121), 34, raw=False, sprite=ICON_PATH)
        for n, snap in enumerate(self._real_world_frames(with_kibo, 1., 200., 12)):
            if snap.player_known and self.engine._compass.radar.has_atlas_fix(snap):
                break
        self.assertEqual(self.engine._compass.radar.hits, 1)
        roi, (w, h), _ = scaled_real_hud(with_kibo, 1.)
        frame = np.zeros((h, w, 3), np.uint8)
        sub = cv2.resize(frame[:, :, 1], (w//4, h//4), interpolation=cv2.INTER_AREA)
        tracker = self.engine._compass
        observed = []
        real_observe = tracker.observe

        def record(s, disk, now, **options):
            self.assertIsNotNone(disk)
            observed.append(disk.copy())
            return real_observe(s, disk, now, **options)

        last_fix = 200. + n*.1
        with (patch.object(self.engine, "_track_overworld_minimap", return_value=None),
              patch.object(tracker, "observe", side_effect=record)):
            for i in range(1, 13):
                # Change a few terrain pixels in each capture, away from the target.
                roi[191:196, 215:221] = (i*12, 20, 50)
                frame[:roi.shape[0], :roi.shape[1]] = roi
                args = dict(screen_rect=(0, 0, w, h), capture_mono=last_fix + i*.05)
                snap = (self.engine.process_gpu_frame(sub, roi, **args) if i % 2
                        else self.engine.process_frame(frame, **args))
                self.assertTrue(snap.mode == "overworld" and snap.player_known)
                self.assertEqual(snap.minimap_confidence, 0.)
                self.assertEqual(snap.star_compass.kibo is not None, i >= 2)
                if i >= 2:
                    self.assertEqual(snap.star_compass.kibo.opacity, 1.)
                self.assertEqual(self.engine.get_snapshot().star_compass, snap.star_compass)
        self.assertEqual(len(observed), 12)
        self.assertTrue(all(np.any(a != b) for a, b in zip(observed, observed[1:])))
        self.chime.assert_called_once_with()
        with patch("ap_map_overlay.vision_engine.time.perf_counter", return_value=self.engine._compass_received_mono+2.6):
            self.assertIsNone(self.engine.get_snapshot().star_compass.kibo)
        for changed in (replace(snap, active_area_id=200000), replace(snap, window_hwnd=999)):
            tracker.configure(changed, True, True, self.db.profile_revision, self.db.compass_revision)
            self.assertIsNone(tracker.radar.position)
            self.assertFalse(tracker.radar.has_recent_fix(changed, last_fix+.61))

    def test_invalid_or_transparent_icon_logs_and_draws_visible_fallback(self):
        empty = QImage(8, 8, QImage.Format.Format_ARGB32_Premultiplied)
        empty.fill(Qt.GlobalColor.transparent)
        path = self.temp / "transparent.png"
        self.assertTrue(empty.save(str(path)))
        for invalid in (path, self.temp / "missing.png"):
            with self.assertLogs("ap_map_overlay.star_compass_render", level="ERROR"):
                glyph = pixels(_icon_source(invalid))
            self.assertGreater(np.count_nonzero(glyph[:, :, 3]), 100)
            self.assertGreater(np.count_nonzero(glyph[:, :, 2] > glyph[:, :, 1]), 100)

    def test_real_frame_entry_heading_gps_radar_and_hub_hot_switches(self):
        w, h = 2560, 1440
        frame = np.zeros((h, w, 3), np.uint8)
        disk = native_stamp(terrain(90), (177, 104))
        frame[42:288, 71:317] = disk
        # Game's gold chevron at the real HUD anchor, oriented north.
        cx, cy = 194, 165
        points = np.int32([(cx, cy-10), (cx+7, cy+6), (cx, cy+2), (cx-7, cy+6)])
        cv2.fillPoly(frame, [points], (35,212,255), cv2.LINE_AA)
        roi = cv2.cvtColor(frame[:350, :390], cv2.COLOR_BGR2BGRA)
        sub = cv2.resize(frame[:, :, 1], (w//4,h//4))
        proj = self.db.areas[100000].projection
        wx, wz = proj.pixel_to_world(4096, 4096)
        self.gps.add_waypoint_native(100000, 4096+84*proj.scale, 4096, label="东门", snap_poi_radius_px=0)
        hub = ControlHubWindow(self.db, self.engine, self.gps, web_port=49199, tray_enabled=False)
        self.addCleanup(hub.close)
        hub.show()
        hub.select_tab(3)
        self.app.processEvents()
        for key, title in (("star_compass_enabled", "星弧罗盘"), ("special_kibo_radar_enabled", "特殊奇波方向提示")):
            self.assertEqual(hub.switches[key].accessibleName(), title)
            self.assertTrue(hub.switches[key].isVisible())
        self.assertTrue(hub.grab().save(str(self.review / "control-hub.png")))

        def click(key):
            QTest.mouseClick(hub.switches[key], Qt.MouseButton.LeftButton)
            self.app.processEvents()
            return self.engine.get_snapshot().star_compass

        def capture(n):
            args = dict(screen_rect=(0, 0, w, h), capture_mono=10+n*.1)
            snap = (self.engine.process_gpu_frame(sub, roi, **args) if n%2
                    else self.engine.process_frame(frame, **args))
            self.assertEqual(snap.mode, "overworld")
            return snap.star_compass

        # Exercise both native extractors, the real arrow detector, GPS navigator
        # and UI. Fix the terrain registration only (the synthetic sky has no atlas).
        with patch.object(self.engine, "_track_overworld_minimap", return_value=(100000,wx,wz,.83)):
            self.assertIsNone(capture(1).kibo)
            self.assertIsNone(capture(2).kibo)
            active = capture(3)
            self.assertTrue(active.sound_edge)
            self.assertAlmostEqual(active.gps.angle_deg, 0, delta=4)
            self.assertAlmostEqual(active.gps.distance_m, 84, delta=.02)
            self.assertEqual(active.gps.label, "东门")
            self.assertEqual(active.gps.waypoint_index, 1)
            self.gps.add_waypoint_native(100000, 4096+120*proj.scale, 4096, label="二号点", snap_poi_radius_px=0)
            self.gps.set_active_index(1)
            self.assertEqual(self.engine.get_snapshot().star_compass.gps.waypoint_index, 2)
            self.gps.set_active_index(0)
            for _ in range(5):
                self.engine.get_snapshot()
            self.chime.assert_called_once_with()
            gps_only = click("special_kibo_radar_enabled")
            self.assertEqual(gps_only.gps, active.gps)
            self.assertIsNone(gps_only.kibo)
            click("special_kibo_radar_enabled")
            self.assertIsNone(capture(4).kibo)
            self.assertIsNone(capture(5).kibo)
            self.assertIsNotNone(capture(6).kibo)
            self.assertTrue(click("star_compass_enabled").is_empty)
            stored = MapDatabase(state_file=self.db.state_file)
            self.assertFalse(stored.star_compass_enabled)
            self.assertTrue(stored.special_kibo_radar_enabled)
            click("star_compass_enabled")
            self.gps.clear_route()
            self.assertTrue(capture(7).is_empty)
            capture(8)
            self.assertIsNotNone(capture(9).kibo)
            self.db.update_filters(special_kibo_radar_enabled=False)
            self.db.update_filters(special_kibo_radar_enabled=True)
            self.assertTrue(self.engine.get_snapshot().star_compass.is_empty)
            self.assertIsNone(capture(10).kibo)
        self.chime.assert_called_once_with()

    def test_legacy_and_current_profiles_export_import_account_isolation(self):
        file = self.temp / "legacy.json"
        file.write_text('{"done_map":{},"hide_done":true}', encoding="utf-8")
        db = MapDatabase(state_file=file)
        self.assertTrue(db.star_compass_enabled and db.special_kibo_radar_enabled and db.hide_done)
        db.update_filters(star_compass_enabled=False)
        first = db.active_profile_id
        second = db.create_profile("第二账号")
        db.switch_profile(second)
        db.update_filters(special_kibo_radar_enabled=False)
        db = MapDatabase(state_file=file)
        self.assertEqual((db.star_compass_enabled, db.special_kibo_radar_enabled), (True, False))
        db.switch_profile(first)
        self.assertEqual((db.star_compass_enabled, db.special_kibo_radar_enabled), (False, True))
        bundle = db.export_profile_bundle(self.temp / "bundle.json")
        payload = json.loads(bundle.read_bytes())
        db.import_profile_bundle(bundle, True)
        self.assertEqual((db.star_compass_enabled, db.special_kibo_radar_enabled), (False, True))
        payload["version"] = 1
        for key in ("star_compass_enabled", "special_kibo_radar_enabled"):
            del payload["settings"][key]
        bundle.write_text(json.dumps(payload), encoding="utf-8")
        db.import_profile_bundle(bundle, True)
        self.assertTrue(db.star_compass_enabled and db.special_kibo_radar_enabled and db.hide_done)
        payload["version"] = 2
        payload["settings"]["star_compass_enabled"] = "true"
        payload["settings"]["special_kibo_radar_enabled"] = True
        bundle.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaises(ValueError):
            db.import_profile_bundle(bundle, False)

    def test_idle_alpha_arc_geometry_palette_native_icon_and_comparison(self):
        for state in (StarCompassState(), StarCompassState(True), replace(DEMO, active=False)):
            self.assertEqual(int(pixels(canvas(state))[:, :, 3].sum()), 0)
            self.assertEqual(list(compass_sprites(state, 1280, 720)), [])
        self.assertEqual((pixels(QImage(str(ICON_PATH)))[0, 0, 3]), 0)
        layer = canvas(DEMO)
        rgba = pixels(layer)
        r, g, b, a = rgba.transpose(2, 0, 1).astype(int)
        ink = a > 0
        self.assertFalse(ink[300:420,580:700].any())
        coverage = np.count_nonzero(ink) / ink.size
        self.assertTrue(.0004 < coverage < .006, coverage)
        self.assertGreater(np.count_nonzero((g-r>75) & (b-r>60) & (a>80)), 15)
        self.assertGreater(np.count_nonzero((r-b>60) & (g-b>20) & (a>80)), 15)
        self.assertGreater(np.count_nonzero((b-r>18) & (b-g>24) & (a>60)), 35)
        for sprite in compass_sprites(DEMO, 1280, 720):
            if not sprite.rotation:
                continue
            arc = pixels(sprite.image)[:, :, 3]
            y, x = np.nonzero(arc)
            span = np.rad2deg(2*np.arcsin((x.max()-x.min())/(2*round(720*.16))))
            self.assertTrue(20 <= span <= 26, span)
            self.assertLess(arc[:, :3].max(), arc.max() // 5)
            self.assertEqual(arc[0].sum(), 0)
        # The review image uses a clean shipped illustration, without any baked HUD.
        scene = QImage(str(STATIC_DIR / "assets/sifria_bg.jpg")).scaled(1792,1008,Qt.AspectRatioMode.KeepAspectRatioByExpanding,Qt.TransformationMode.SmoothTransformation)
        scene = scene.copy(scene.width()-1280,(scene.height()-720)//2,1280,720)
        review = QImage(2560, 770, QImage.Format.Format_RGB32)
        review.fill(QColor("#112029"))
        painter = QPainter(review)
        painter.setPen(QColor("#EBF9F6"))
        painter.setFont(QFont("Segoe UI", 15))
        painter.drawText(24, 32, "空闲")
        painter.drawText(1304, 32, "GPS 84m  /  特殊奇波 62m")
        painter.drawImage(0, 50, scene)
        painter.drawImage(1280, 50, scene)
        painter.drawImage(1280, 50, layer)
        painter.end()
        self.assertTrue(review.save(str(self.review / "star-compass-comparison.png")))
        detail = review.copy(1280+460, 50+220, 320, 125).scaledToWidth(960, Qt.TransformationMode.SmoothTransformation)
        self.assertTrue(detail.save(str(self.review / "star-compass-detail.png")))
        self.assertTrue(layer.save(str(self.review / "compass-layer.png")))
        (self.review / "pixel-metrics.json").write_text(json.dumps(dict(
            width=1280, height=720, idle_alpha_sum=0, active_pixels=int(ink.sum()),
            coverage_percent=round(100*coverage, 4)), indent=2), encoding="utf-8")

    def test_gps_compass_displays_waypoint_index_with_distance(self):
        plain = StarCompassState(True, CompassTarget(35, 84, "东门"))
        indexed = StarCompassState(True, CompassTarget(35, 84, "东门", waypoint_index=12))
        plain_sprites = list(compass_sprites(plain, 1280, 720))
        indexed_sprites = list(compass_sprites(indexed, 1280, 720))
        # "84m" (3 glyphs) + arc (1) = 4; "#12 84m" (7 glyphs) + arc (1) = 8.
        self.assertEqual(len(plain_sprites), 4)
        self.assertEqual(len(indexed_sprites), 8)
        # Smoother preserves waypoint_index across interpolation and updates when switching checkpoints.
        smoother = _StarCompassSmoother()
        s1 = smoother.update(indexed, 1.0)
        self.assertEqual(s1.gps.waypoint_index, 12)
        s2 = smoother.update(StarCompassState(True, CompassTarget(45, 50, "南门", waypoint_index=13)), 1.02)
        self.assertEqual(s2.gps.waypoint_index, 13)
        # Special kibo radar remains distance-only even if waypoint_index is set.
        kibo_only = StarCompassState(True, kibo=CompassTarget(-61, 62, waypoint_index=5))
        # arc (1) + icon (1) + "62m" (3 glyphs) = 5.
        self.assertEqual(len(list(compass_sprites(kibo_only, 1280, 720))), 5)
        # Rendered pixels with waypoint index stay outside center and within coverage budget.
        rgba = pixels(canvas(indexed))
        ink = rgba[:, :, 3] > 0
        self.assertFalse(ink[300:420, 580:700].any())
        self.assertGreater(np.count_nonzero(ink), np.count_nonzero(pixels(canvas(plain))[:, :, 3] > 0))

    def test_kibo_chime_plays_synthesized_memory_wav_instead_of_system_alert(self):
        import io
        import wave
        import winsound
        from run_overlay import _build_kibo_chime_wav, play_kibo_chime

        wav_bytes = _build_kibo_chime_wav()
        self.assertTrue(wav_bytes.startswith(b"RIFF"))
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            self.assertEqual((wf.getnchannels(), wf.getsampwidth(), wf.getframerate()), (1, 2, 22050))
            self.assertGreater(wf.getnframes(), 4000)
            pcm = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16)
        self.assertGreater(int(np.max(np.abs(pcm))), 2000)
        self.assertLess(int(np.max(np.abs(pcm))), 25000)
        with patch.object(winsound, "PlaySound") as play_mock:
            play_kibo_chime()
        play_mock.assert_called_once_with(
            wav_bytes,
            winsound.SND_MEMORY | winsound.SND_ASYNC | winsound.SND_NOSTOP,
        )

    def test_real_qt_widget_and_offscreen_d3d11_match_at_multiple_sizes(self):
        snap = replace(LOCK, star_compass=DEMO)
        ctrl = D3D11FrameLockedOverlay(self.db, self.engine, web_port=49199, gps=self.gps)
        # Qt's offscreen platform has no native HWND. Exercise its real paint
        # event with only the three OS window-placement calls suppressed.
        self.enterContext(patch.multiple(MoonlightTransparentOverlay, _force_win32_show_noactivate=Mock(),
                                         _apply_click_through=Mock(), _apply_capture_affinity=Mock()))
        overlay = MoonlightTransparentOverlay(self.db, self.engine, register_hotkeys=False, enable_tray=False)
        self.addCleanup(overlay.close)
        self.addCleanup(setattr, self.engine, "on_frame_updated", None)
        overlay._timer.stop()
        gpu = D3D11GpuEngine(desktop_duplication=False)
        self.addCleanup(gpu.close)
        baker = GpuSpriteBaker(gpu.atlas)
        measurements = []
        for w, h in ((1280,720), (1720,720), (1920,1080)):
            overlay.resize(w, h)
            overlay._compass_smoother.sample(snap, self.db, time.perf_counter() - .25)
            with patch.object(self.engine, "get_snapshot", return_value=snap), patch.object(overlay, "_paint_overworld_minimal_indicator"):
                qt_layer = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
                qt_layer.fill(Qt.GlobalColor.transparent)
                overlay.render(qt_layer)
            with patch.object(ctrl, "_append_overworld_minimap_gps_instances"), patch.object(ctrl, "_append_overworld_indicator"):
                rows = ctrl.build_gpu_instances(baker, snap, w, h)
                self.assertIsNone(ctrl.build_gpu_instances(baker, replace(snap, star_compass=StarCompassState()), w, h))
            self.assertTrue((rows[:, 10] == 3).all())
            native = gpu.render_offscreen_bgra(w, h, False, rows)
            q_alpha, g_alpha = pixels(qt_layer)[:, :, 3], native[:, :, 3]
            q, g = q_alpha > 40, g_alpha > 40
            overlap = np.count_nonzero(q & g) / max(1, np.count_nonzero(q | g))
            self.assertGreater(overlap, .84, (gpu.adapter_name, overlap))
            # Compare premultiplied colors too, including the violet/gold gradient.
            straight = pixels(qt_layer).astype(np.float32)
            qt_bgr = straight[:, :, 2::-1] * (straight[:, :, 3:4] / 255)
            color_error = float(np.abs(qt_bgr - native[:, :, :3])[q & g].mean())
            self.assertLess(color_error, 19)
            measurements.append(dict(width=w, height=h, alpha_iou=round(overlap,4),
                                     mean_color_error_255=round(color_error,2)))
            self.assertEqual(int(gpu.render_offscreen_bgra(w, h, False, None)[:, :, 3].sum()), 0)
            if w == 1280:
                rendered = QImage(native.data, w, h, native.strides[0], QImage.Format.Format_ARGB32_Premultiplied)
                self.assertTrue(rendered.save(str(self.review / "d3d11-layer.png")))
        (self.review / "d3d11-metrics.json").write_text(
            json.dumps(dict(adapter=gpu.adapter_name, comparisons=measurements), indent=2), encoding="utf-8")
        print(f"星弧 D3D11 离屏核验：{gpu.adapter_name}")

    def test_d3d_loop_presents_between_captures_then_sleeps_when_settled(self):
        if __package__:
            from .test_issue1_capture import GAME, RECT, OverlayLoopTests
        else:
            from test_issue1_capture import GAME, RECT, OverlayLoopTests
        loop = OverlayLoopTests()
        loop.setUp()
        self.addCleanup(loop.doCleanups)
        loop.db.profile_revision = loop.db.compass_revision = 0
        loop.db.overlay_minimap_gps_enabled = False
        loop.instances = None
        snap = replace(LOCK, window_hwnd=GAME, viewport_screen_rect=RECT)
        start = replace(snap, star_compass=StarCompassState(True, kibo=CompassTarget(358, 32)))
        end = replace(snap, star_compass=StarCompassState(True, kibo=CompassTarget(2, 64)))
        caps = []
        def capture(*args, **kwargs):
            caps.append(loop.index)
            return start if len(caps) == 1 else end

        loop.engine.process_gpu_frame.side_effect = capture
        loop.engine.get_snapshot.side_effect = lambda: start if len(caps) == 1 else end
        loop.gpu.wgc.acquire_window_viewport.side_effect = lambda *args: "new_frame" if len(caps) < 2 else "timeout"
        # Use the real pacing/present loop with a deterministic display clock and
        # a single instance standing in for the independently pixel-tested atlas.
        def rows(baker, state, w, h):
            return [[state.kibo.angle_deg, state.kibo.opacity]] if state.kibo else []
        with (patch("ap_map_overlay.gpu_overlay_controller.time.perf_counter",
                    side_effect=lambda: 50 + max(loop.index, 0) * .00607),
              patch.object(D3D11FrameLockedOverlay, "_compass_rows", staticmethod(rows))):
            loop.run_frames(22631, [True]*125)
        frames = [(i, data[0]) for i, _, data in loop.presents if data is not None]
        self.assertEqual(len(caps), 2)
        self.assertGreater(len(frames), 35)
        self.assertGreater(sum(i not in caps for i, _ in frames), 32)
        self.assertLessEqual(max(b[0]-a[0] for a, b in zip(frames, frames[1:]) if b[0] < 30), 2)
        self.assertAlmostEqual(frames[-1][1][0], 2.)
        self.assertAlmostEqual(frames[-1][1][1], 1.)
        self.assertLess(frames[-1][0], 80)
        self.assertAlmostEqual(loop.ctrl.gpu_fps_ema, 165, delta=2)

    def test_d3d_continuous_rotations_reuse_atlas_textures(self):
        gpu = D3D11GpuEngine(desktop_duplication=False)
        self.addCleanup(gpu.close)
        baker = GpuSpriteBaker(gpu.atlas)
        ctrl = D3D11FrameLockedOverlay(self.db, self.engine)
        rotations, timings = [], []
        for i in range(165):
            angle = (i // 8)*17. + 345.
            snap = replace(LOCK, star_compass=StarCompassState(
                True, CompassTarget(angle % 360, 71.), CompassTarget((angle+95) % 360, 42.)))
            t0 = time.perf_counter()
            ctrl._compass_smoother.sample(snap, self.db, i/165)
            rows = ctrl._live_instances(baker, snap, 1280, 720, rebuild=False)
            timings.append(1000*(time.perf_counter() - t0))
            self.assertTrue(np.all(rows[:, 10] == 3))
            rotations.append(float(rows[0, 11]))
            frame = gpu.render_offscreen_bgra(1280, 720, False, rows)
            self.assertGreater(np.count_nonzero(frame[:, :, 3]), 100)
        entries = sum(k[0] == "star_compass" for k in baker.atlas.entries)
        self.assertLessEqual(entries, 10)  # Two arcs, one icon and the per-style distance glyphs.
        self.assertGreater(len(set(rotations)), 150)
        (self.review / "compass-interpolation.json").write_text(json.dumps(dict(
            adapter=gpu.adapter_name, frames=len(rotations), clock_hz=165, unique_angles=len(set(rotations)),
            textures=entries, instance_build_p95_ms=round(float(np.percentile(timings[2:], 95)), 3)
        ), indent=2), encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
