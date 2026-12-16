"""Offline species catalogue, account isolation and habitat rendering acceptance."""
from collections import Counter
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import numpy as np
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ap_map_overlay.database import KIBO_PIXEL_DIR, MapDatabase, split_kibo_species
from ap_map_overlay.gps_router import GpsNavigator
from ap_map_overlay.vision_engine import BigMapView, VisionSnapshot
from ap_map_overlay.web_server import create_web_app
from scripts.build_release import KIBO_PIXELS, kibo_pixel_files, manifest

REVIEW = ROOT / "build/kibo-habitat-review"


class HabitatDataTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.save = self.temp / "progress.json"
        self.db = MapDatabase(state_file=self.save)

    def test_catalogue_and_release_files(self):
        db = self.db
        self.assertEqual(split_kibo_species(" 甲、乙,甲，丙/丁++ "), ("甲", "乙", "丙", "丁"))
        species = {}
        total = 0
        for area, cards in db.kibo_species_by_area.items():
            points = [p for p in db.pois_by_area[area] if p.group_id == "capturable_kibo"]
            total += len(points)
            counts = Counter(s for p in points for s in p.species)
            self.assertEqual([(c["name"], c["count"]) for c in cards],
                             sorted(counts.items(), key=lambda item: (-item[1], item[0])))
            species.update((c["name"], c) for c in cards)
        self.assertEqual((total, len(species)), (1164, 153))
        records = json.loads((KIBO_PIXEL_DIR / "manifest.json").read_bytes())
        images = {c["pixel_file"] for c in species.values() if c["pixel_file"]}
        self.assertEqual(len(images), 149)
        self.assertEqual(images, {p.name for p in KIBO_PIXEL_DIR.glob("*.png")})
        for name, entry in records.items():
            card = species[name]
            self.assertEqual((card["pixel_file"], card["e1"], card["e2"], card["no"]),
                             (entry["file"], entry["e1"], entry["e2"], entry["no"]))
            self.assertEqual(card["icon_url"], "/static/assets/kibo_pixels/" + entry["file"])
        self.assertEqual(species["黄羽阿尔比"]["icon_url"], "/assets/icon/game/mapnode_500933.png")
        for name in ("耶罗达", "蒜绒", "蒜鸟"):
            self.assertEqual(species[name]["icon_url"], "/assets/icon/kibo.png")
        self.assertEqual({p.name for p in manifest() if p.parent == KIBO_PIXELS}, images | {"manifest.json"})

    def test_union_and_mixed_marker(self):
        db = self.db
        db.update_filters(active_groups=["capturable_kibo"], selected_kibo_species=[])
        area = 101000
        self.assertEqual(db.query_visible_pois(area), [])
        all_kibo = [p for p in db.pois_by_area[area] if p.group_id == "capturable_kibo"]
        mixed = next(p for p in all_kibo if p.name == "蓝羽西格尼、布鲁达")
        for selection in (["布鲁达"], ["布鲁达", "蓝羽西格尼"]):
            db.update_filters(selected_kibo_species=selection)
            rows = db.query_visible_pois(area)
            expected = {p.id for p in all_kibo if set(p.species).intersection(selection)}
            self.assertEqual({p["id"] for p in rows}, expected)
            self.assertEqual(len(rows), len(expected))
            self.assertTrue(all(p["species_filtered"] for p in rows))
            chosen = next(p for p in rows if p["id"] == mixed.id)
            self.assertEqual(chosen["display_species"], next(s for s in mixed.species if s in selection))
            if len(selection) == 1:
                self.assertEqual(chosen["pixel_file"], "500186.png")
                self.assertEqual(len(rows), 31)
        db.update_filters(selected_kibo_species=[])
        self.assertEqual(db.query_visible_pois(area), [])
        self.assertNotIn("capturable_kibo", db.active_groups)

    def test_release_scans_new_files_and_rejects_a_missing_catalogue_image(self):
        with patch("scripts.build_release.ROOT", self.temp):
            folder = self.temp / KIBO_PIXELS
            folder.mkdir(parents=True)
            (folder / "manifest.json").write_text('{"A":{"file":"1.png","is_pixel":true}}', encoding="utf-8")
            (folder / "extra.png").write_bytes(b"extra")
            (folder / "notes.txt").write_text("local", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "1.png"):
                kibo_pixel_files()
            (folder / "1.png").write_bytes(b"1")
            self.assertEqual({p.name for p in kibo_pixel_files()}, {"manifest.json", "1.png", "extra.png"})

    def test_legacy_save_profiles_bundle_and_write_failure(self):
        self.save.write_text('{"hide_done":true}', encoding="utf-8")
        db = MapDatabase(state_file=self.save)
        self.assertEqual(db.selected_kibo_species, [])
        first = db.active_profile_id
        db.update_filters(selected_kibo_species=["布鲁达", "布鲁达"])
        second = db.create_profile("另一个账号")
        self.assertEqual(db.selected_kibo_species, [])
        db.update_filters(selected_kibo_species=["拉加野猪"])
        db = MapDatabase(state_file=self.save)
        self.assertEqual((db.active_profile_id, db.selected_kibo_species), (second, ["拉加野猪"]))
        db.switch_profile(first)
        self.assertEqual(db.selected_kibo_species, ["布鲁达"])
        db.get_filter_state()["selected_kibo_species"].clear()
        bundle = db.export_profile_bundle(self.temp / "bundle.json")
        db.import_profile_bundle(bundle)
        self.assertEqual(db.selected_kibo_species, ["布鲁达"])
        before = db.state_version
        with patch.object(db, "_write_progress", side_effect=OSError), self.assertRaises(OSError):
            db.update_filters(active_groups=[], selected_kibo_species=[])
        self.assertEqual((db.state_version, db.selected_kibo_species), (before, ["布鲁达"]))
        legacy = json.loads(bundle.read_bytes())
        legacy["version"] = 3
        del legacy["settings"]["selected_kibo_species"]
        bundle.write_text(json.dumps(legacy), encoding="utf-8")
        db.import_profile_bundle(bundle, False)
        self.assertEqual(db.selected_kibo_species, [])
        self.assertTrue(db.hide_done)

    def test_missing_local_region_does_not_quarantine_an_existing_selection(self):
        self.db.update_filters(selected_kibo_species=["布鲁达"])
        with patch("ap_map_overlay.database.RAW_APBM_DIR", self.temp / "missing"):
            db = MapDatabase(state_file=self.save)
            self.assertEqual(db.selected_kibo_species, ["布鲁达"])
            self.assertFalse(self.save.with_suffix(".corrupt.bak").exists())

    def test_nearest_actions_respect_hidden_habitats(self):
        db = self.db
        db.update_filters(active_groups=["capturable_kibo"], selected_kibo_species=["布鲁达"])
        hidden = next(p for p in db.pois_by_area[100000] if p.species)
        self.assertIsNone(db.mark_nearest(hidden.area_id, hidden.world_x, hidden.world_z))
        gps = GpsNavigator(db, self.temp / "gps.json")
        waypoint = gps.add_waypoint_native(hidden.area_id, hidden.native_px, hidden.native_py, visible_only=True)
        self.assertIsNone(waypoint.poi_id)


class HabitatWebTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.db = MapDatabase(state_file=temp / "progress.json")
        gps = GpsNavigator(cls.db, temp / "gps.json")
        engine = SimpleNamespace(get_snapshot=VisionSnapshot, gps=gps)
        listener = cls.enterClassContext(socket.socket())
        listener.bind(("127.0.0.1", int(os.environ.get("AGENT_DESK_PORT") or 0)))
        listener.listen()
        cls.url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(create_web_app(cls.db, engine, gps=gps),
                                               log_level="error", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        cls.addClassCleanup(thread.join, 5)
        cls.addClassCleanup(setattr, server, "should_exit", True)
        deadline = time.monotonic() + 8
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(.02)
        if not server.started:
            raise RuntimeError("星图服务未就绪")

    def setUp(self):
        self.db.update_filters(selected_kibo_species=[], active_groups=[])

    def api(self, path, data=None):
        req = Request(self.url + "/api/" + path, headers={"Content-Type": "application/json"},
                      data=json.dumps(data).encode() if data is not None else None)
        with urlopen(req, timeout=5) as response:
            return json.load(response)

    def test_api_bootstrap_filters_mixed_pois_and_stale_account(self):
        boot = self.api("bootstrap")
        self.assertEqual(boot["filters"]["selected_kibo_species"], [])
        self.assertEqual(boot["kibo_species_by_area"]["101000"], self.db.kibo_species_by_area[101000])
        patch_data = dict(active_groups=["capturable_kibo"], selected_kibo_species=["布鲁达"])
        self.api("filters", patch_data)
        rows = self.api("live?area_id=101000")["pois"]
        self.assertEqual((len(rows), {r["display_species"] for r in rows}), (31, {"布鲁达"}))
        for url in {p["icon_url"] for p in rows}:
            with urlopen(self.url + url) as image:
                self.assertEqual(image.read(), (KIBO_PIXEL_DIR / "500186.png").read_bytes())
        cards = {p["name"]: p for area in boot["kibo_species_by_area"].values() for p in area}
        for name in ("黄羽阿尔比", "耶罗达", "蒜绒", "蒜鸟"):
            with urlopen(self.url + cards[name]["icon_url"]) as image:
                self.assertTrue(image.read().startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(self.api("filters")["filters"]["selected_kibo_species"], ["布鲁达"])
        with self.assertRaises(HTTPError) as invalid:
            self.api("filters", dict(active_groups=[], selected_kibo_species=["不存在"]))
        self.assertEqual(invalid.exception.code, 422)
        self.assertEqual(self.db.active_groups, {"capturable_kibo"})
        before = self.api("live")["profile_revision"]
        first = self.db.active_profile_id
        self.db.create_profile("网页隔离")
        self.addCleanup(self.db.switch_profile, first)
        with self.assertRaises(HTTPError) as stale:
            self.api(f"filters?profile_revision={before}", patch_data)
        self.assertEqual(stale.exception.code, 409)
        self.assertEqual(self.api("bootstrap")["filters"]["selected_kibo_species"], [])

    def test_browser_cards_matching_pixels_captions_and_offline_home(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("浏览器回归需要测试依赖 playwright 和 Chromium / Edge")
        candidates = [shutil.which(name) for name in ("chromium", "google-chrome", "msedge")]
        for root in ("ProgramFiles(x86)", "ProgramFiles"):
            if os.environ.get(root):
                candidates.extend(Path(os.environ[root]) / rel for rel in
                                  ("Microsoft/Edge/Application/msedge.exe", "Google/Chrome/Application/chrome.exe"))
        browser_path = next((str(p) for p in candidates if p and Path(p).is_file()), None)
        with sync_playwright() as pw:
            if not browser_path and not Path(pw.chromium.executable_path).is_file():
                self.skipTest("未安装本地 Chromium / Edge")
            browser = pw.chromium.launch(executable_path=browser_path or pw.chromium.executable_path, headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
            page.set_default_timeout(10000)
            requests, errors = [], []
            page.on("request", lambda req: requests.append(req.url))
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.add_init_script(CANVAS_PROBE)
            page.goto(self.url)
            page.wait_for_function("document.getElementById('btnFitMap').onclick !== null")
            self.assertTrue(page.locator("#kiboPanel").is_hidden())
            self.assertFalse(any("/kibo_pixels/" in url for url in requests))
            if page.locator("#btnDismissGuide").is_visible():
                page.locator("#btnDismissGuide").click()
            page.get_by_role("button", name="弗利斯城邦", exact=True).click()
            self.assertEqual(page.locator("#filter-capturable_kibo").count(), 0)
            page.locator("#kiboBrowse").click()
            cards = page.locator(".kibo-card:visible")
            self.assertEqual(cards.count(), 82)
            self.assertEqual(page.locator("#kiboCards").evaluate(
                "n => getComputedStyle(n).gridTemplateColumns.split(' ').length"), 3)
            catalog = self.db.kibo_species_by_area[101000]
            secondary = next(c for c in catalog if c["e2"] and c["e1"] != c["e2"])
            page.locator("#kiboElements").get_by_role("button", name=secondary["e2"], exact=True).click()
            self.assertEqual(cards.count(), sum(secondary["e2"] in (c["e1"], c["e2"]) for c in catalog))
            page.locator("#kiboElements").get_by_role("button", name="全部").click()
            page.locator("#kiboSearch").fill("不存在")
            self.assertTrue(page.locator("#kiboEmpty").is_visible())
            page.locator("#kiboSearch").fill("布鲁")
            self.assertEqual(cards.count(), 1)
            cards.first.click()
            page.wait_for_function("document.getElementById('kiboBrowseCount').textContent === '已选 1 种'")
            self.assertIn("on", page.locator("#kiboBrowse").get_attribute("class") or "")
            self.assertEqual(cards.first.locator("img").evaluate("n => getComputedStyle(n).imageRendering"), "pixelated")
            page.locator("#kiboSearch").fill("")
            page.wait_for_function("window.drawn?.pixels.length === 31")
            overview = page.evaluate("window.drawn")
            sprites = overview["pixels"]
            self.assertTrue(all(p["file"] == "500186.png" and not p["smooth"] for p in sprites))
            captions = [(x, y) for text, x, y in overview["labels"] if text == "布鲁达"]
            self.assertEqual(len(captions), len(sprites))
            bar = page.locator(".top-bar").bounding_box()
            for p in sprites:
                self.assertTrue(any(abs(x - p["cx"]) <= 1 and 6 <= y - p["feet"] <= 12 for x, y in captions))
                self.assertFalse(p["cx"]+14 > bar["x"] and p["cx"]-14 < bar["x"]+bar["width"]
                                 and p["feet"] > bar["y"] and p["feet"]-28 < bar["y"]+bar["height"])
            for i, (x, y) in enumerate(captions):
                for other_x, other_y in captions[i+1:]:
                    self.assertFalse(abs(x - other_x) < 36 and abs(y - other_y) < 14)
            self.assertTrue(overview["mapSmooth"])
            self.assertTrue(page.evaluate("document.getElementById('mapCanvas').getContext('2d').imageSmoothingEnabled"))
            REVIEW.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=REVIEW / "kibo-pixel-overview.png")
            # Pan the habitats into the map column and inspect the coast at a closer zoom.
            xs, ys = sorted(p["cx"] for p in sprites), sorted(p["feet"] for p in sprites)
            page.mouse.move(xs[len(xs)//2], ys[len(ys)//2])
            page.mouse.down()
            page.mouse.move(895, 440, steps=6)
            page.mouse.up()
            for _ in range(8):
                old_width = page.evaluate("drawn.mapWidth")
                page.mouse.wheel(0, -120)
                page.wait_for_function("previous => drawn.mapWidth > previous", arg=old_width)
            page.wait_for_function("drawn.pixels.length > 0 && drawn.pixels.length < 31")
            blue = page.locator("#kiboCards").get_by_role("button", name=re.compile("^蓝羽西格尼，"))
            blue.click()
            page.wait_for_function("document.getElementById('kiboBrowseCount').textContent === '已选 2 种' && "
                                   "new Set(drawn.pixels.map(p => p.file)).size === 2")
            page.mouse.move(345, 820)
            page.screenshot(path=REVIEW / "kibo-pixel-habitat-ui.png")
            # Rapid multi-select and deselect must not lose a click or rebuild the focused card.
            blue.click()
            page.locator("#kiboCards").get_by_role("button", name="浮云，37 处栖息地").click()
            blue.click()
            page.wait_for_function("document.getElementById('kiboBrowseCount').textContent === '已选 3 种'")
            self.assertEqual(set(self.db.selected_kibo_species), {"布鲁达", "浮云", "蓝羽西格尼"})
            page.locator("#kiboCards").get_by_role("button", name=re.compile("^浮云，")).click()
            page.wait_for_function("document.getElementById('kiboBrowseCount').textContent === '已选 2 种'")
            self.assertEqual(set(self.db.selected_kibo_species), {"布鲁达", "蓝羽西格尼"})
            page.locator("#kiboClear").click()
            page.wait_for_function("document.getElementById('kiboBrowseCount').textContent === '未选'")
            page.wait_for_function("drawn.pixels.length === 0")
            self.assertEqual(self.db.selected_kibo_species, [])
            page.get_by_role("button", name="夏露露村", exact=True).click()
            page.wait_for_function("document.querySelectorAll('.kibo-card').length === 1")
            self.assertIn("拉加野猪", cards.first.inner_text())
            self.assertFalse([u for u in requests if urlsplit(u).netloc != urlsplit(self.url).netloc
                              or "/api/workshop/" in u])
            self.assertEqual(errors, [])
            (REVIEW / "browser-metrics.json").write_text(json.dumps(dict(
                overview_images=len(sprites), overview_captions=len(captions),
                local_requests=len(requests), external_requests=0, viewport=[1440, 900]), indent=2), encoding="utf-8")
            browser.close()


# Observe each frame at the public Canvas API. No production test hooks or overlays are needed.
CANVAS_PROBE = """
const proto = CanvasRenderingContext2D.prototype;
for (const method of ["clearRect", "drawImage", "fillText"]) {
  const original = proto[method];
  proto[method] = function(...args) {
    if (this.canvas.id === "mapCanvas") {
      if (method === "clearRect") window.drawn = {pixels: [], labels: [], mapSmooth: false};
      else if (method === "fillText") drawn.labels.push(args.slice(0,3));
      else {
        const url = args[0].src || "";
        if (url.includes("/assets/map/")) {
          drawn.mapSmooth = this.imageSmoothingEnabled;
          drawn.mapWidth = args.at(-2);
        }
        if (url.includes("/kibo_pixels/")) {
          const [x,y,w,h] = args.slice(-4);
          drawn.pixels.push({file:url.split("/").pop(), smooth:this.imageSmoothingEnabled, cx:x+w/2, feet:y+h});
        }
      }
    }
    return original.apply(this,args);
  };
}
"""


class HabitatOverlayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        os.environ.setdefault("QT_QPA_FONTDIR", str(Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"))
        from PyQt6.QtGui import QFontDatabase
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])
        for name in ("msyh.ttc", "msyhbd.ttc"):
            QFontDatabase.addApplicationFont(str(Path(os.environ["QT_QPA_FONTDIR"]) / name))

    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = MapDatabase(state_file=temp / "progress.json")
        self.gps = GpsNavigator(self.db, temp / "gps.json")
        self.engine = SimpleNamespace(get_snapshot=VisionSnapshot, gps=self.gps)
        self.db.update_filters(active_groups=["capturable_kibo"], selected_kibo_species=["布鲁达"], auto_check_update=False)

    def test_hub_selection_reset_and_layout(self):
        from PyQt6.QtWidgets import QWidget
        from ap_map_overlay.control_hub_window import ControlHubWindow
        hub = ControlHubWindow(self.db, self.engine, self.gps, tray_enabled=False)
        self.addCleanup(hub.close)
        hub.resize(1000, 660)
        hub.show()
        hub.select_tab(1)
        self.db.update_filters(selected_kibo_species=["布鲁达", "浮云"])
        hub.refresh()
        self.app.processEvents()
        self.assertEqual((hub.width(), hub.height()), (1000, 660))
        self.assertEqual(hub.kibo_status.text(), "已选 2 种")
        self.assertTrue(hub.kibo_reset.isVisible() and hub.kibo_status.isVisible())
        self.assertNotIn("capturable_kibo", hub.groups)
        for widget in hub.pages.currentWidget().findChildren(QWidget):
            if widget.isVisible():
                self.assertTrue(widget.parentWidget().rect().contains(widget.geometry()), widget.objectName())
        REVIEW.mkdir(parents=True, exist_ok=True)
        self.assertTrue(hub.grab().save(str(REVIEW / "kibo-hub-layers.png")))
        hub.kibo_reset.click()
        self.assertEqual(self.db.selected_kibo_species, [])
        self.assertTrue(hub.kibo_reset.isHidden() and hub.kibo_status.text() == "未选")
        self.assertNotIn("capturable_kibo", self.db.active_groups)

    def test_d3d11_and_qt_frame_has_every_sprite_and_caption(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtGui import QImage, QPainter
        from ap_map_overlay.d3d11_compositor import D3D11GpuEngine
        from ap_map_overlay.gpu_overlay_controller import D3D11FrameLockedOverlay, GpuSpriteBaker
        from ap_map_overlay.qt_overlay import MoonlightTransparentOverlay
        from ap_map_overlay.kibo_render import habitat_sprite

        def bgra(img):
            img = img.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
            bits = img.constBits()
            bits.setsize(img.sizeInBytes())
            return np.frombuffer(bits, np.uint8).reshape(img.height(), img.width(), 4).copy()

        w, h = 1920, 1080
        points = self.db.query_visible_pois(101000)
        xs, ys = ([p[key] for p in points] for key in ("npx", "npy"))
        scale = max(4, (max(xs) - min(xs)) / (w - 420), (max(ys) - min(ys)) / (h - 320))
        view = BigMapView(101000, "弗利斯城邦", scale, (max(xs)+min(xs)-w*scale)/2,
                          (max(ys)+min(ys)-h*scale)/2, 9, .05, is_moving=True)
        snap = VisionSnapshot(mode="big_map", window_found=True, active_area_id=101000, big_map_view=view)
        self.engine.atw = SimpleNamespace(reproject_for_vsync=lambda *args: (view.left, view.top, scale))
        self.engine.get_snapshot = lambda: snap
        self.enterContext(patch.multiple(MoonlightTransparentOverlay, _force_win32_show_noactivate=Mock(),
                                         _apply_click_through=Mock(), _apply_capture_affinity=Mock()))
        qt = MoonlightTransparentOverlay(self.db, self.engine, register_hotkeys=False, enable_tray=False)
        self.addCleanup(qt.close)
        qt._timer.stop()
        layer = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
        layer.fill(Qt.GlobalColor.transparent)
        painter = QPainter(layer)
        try:
            qt._paint_big_map_layer(painter, snap, w, h, 1)
        finally:
            painter.end()
        ctrl = D3D11FrameLockedOverlay(self.db, self.engine)
        gpu = D3D11GpuEngine(desktop_duplication=False)
        self.addCleanup(gpu.close)
        rows = ctrl.build_gpu_instances(GpuSpriteBaker(gpu.atlas), snap, w, h)
        native = gpu.render_offscreen_bgra(w, h, False, rows)
        gpu_stamps = rows[rows[:, 10] == 0]
        self.assertEqual(len(gpu_stamps), len(points))
        self.assertEqual(len(points), 31)
        self.assertEqual(len(qt._pan_plan_cache[-2]), 0)
        self.assertEqual({m[6]["id"] for m in qt._pan_plan_cache[-1]}, {p["id"] for p in points})
        self.assertTrue(np.equal(gpu_stamps[:, :2], np.round(gpu_stamps[:, :2])).all())

        # Compare against the official PNG's nearest-neighbour texels and the actual ink below its feet.
        args, = [key[1:] for key in gpu.atlas.entries if key[0] == "habitat"]
        self.assertEqual(args[:2], ("/static/assets/kibo_pixels/500186.png", "布鲁达"))
        image, ax, ay = habitat_sprite(*args)
        radius = args[2]
        completed, _, _ = habitat_sprite(*args[:4], "done", False)
        # The shadow below the feet deliberately dims on completion. The lettering keeps its opacity.
        ink_top = ay + radius + int(np.ceil(radius * .28)) + 1
        np.testing.assert_array_equal(bgra(completed)[ink_top:], bgra(image)[ink_top:])
        source = QImage(str(KIBO_PIXEL_DIR / "500186.png")).scaled(2*radius, 2*radius, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.FastTransformation)
        expected = bgra(source)
        mask = expected[:, :, 3] == 255
        self.assertGreater(mask.sum(), 100)
        qt_frame = bgra(layer)
        for x, y, width, height, *_ in gpu_stamps.astype(int):
            for frame in (native, qt_frame):
                top = y + ay + radius - source.height()
                left = x + ax - source.width() // 2
                pixels = frame[top:top+source.height(), left:left+source.width()]
                np.testing.assert_array_equal(pixels[mask], expected[mask])
                letters = frame[y+ay+radius+1:y+height, x:x+width]
                self.assertGreater((letters[:, :, :3].min(axis=2) > 130).sum(), 35)
        for i, (x, y, width, height, *_) in enumerate(gpu_stamps):
            for xx, yy, ww, hh, *_ in gpu_stamps[i+1:]:
                self.assertFalse(x < xx+ww and xx < x+width and y < yy+hh and yy < y+height)
        REVIEW.mkdir(parents=True, exist_ok=True)
        self.assertTrue(layer.save(str(REVIEW / "kibo-qt-layer.png")))
        gpu_img = QImage(native.data, w, h, native.strides[0], QImage.Format.Format_ARGB32_Premultiplied)
        self.assertTrue(gpu_img.save(str(REVIEW / "kibo-d3d11-layer.png")))
        (REVIEW / "overlay-metrics.json").write_text(json.dumps(dict(adapter=gpu.adapter_name, scale=scale,
            habitats=len(points), sprites=len(gpu_stamps), nearest_opaque_texels_per_sprite=int(mask.sum()),
            caption_overlap_pairs=0), indent=2), encoding="utf-8")
        ctrl.gps_draw_mode = True
        ctrl.build_gpu_instances(GpuSpriteBaker(gpu.atlas), snap, w, h)
        x, y, _, hit = next(m for m in ctrl._rendered_pois if 110 < m[1] < h-100 and
                            np.hypot(m[0]-(m[3]["npx"]-view.left)/scale, m[1]-(m[3]["npy"]-view.top)/scale) > 30)
        ctrl._handle_left_click(x, y)
        waypoint, = self.gps.get_snapshot().waypoints
        self.assertEqual(waypoint.poi_id, hit["id"])
        self.assertAlmostEqual(waypoint.native_px, self.db.poi_by_id[hit["id"]].native_px)

    def test_same_mixed_habitat_before_and_after(self):
        from PyQt6.QtCore import QRectF, Qt
        from PyQt6.QtGui import QColor, QFont, QImage, QPainter
        from ap_map_overlay.d3d11_compositor import D3D11GpuEngine
        from ap_map_overlay.gpu_overlay_controller import D3D11FrameLockedOverlay, GpuSpriteBaker

        area = self.db.areas[101000]
        habitats = [p for p in self.db.pois_by_area[area.area_id] if p.species]
        pairs = [p for p in habitats if p.species == ("蓝羽西格尼", "布鲁达")]
        # Choose a mixed habitat with space around it so both crops show the same physical landmark.
        poi = max(pairs, key=lambda p: min((q.native_px-p.native_px)**2 + (q.native_py-p.native_py)**2
                                           for q in habitats if p.id != q.id))
        w, h, scale, header = 640, 360, .75, 42
        left, top = poi.native_px - w*scale/2, poi.native_py - h*scale/2
        view = BigMapView(area.area_id, area.name, scale, left, top, 10, .05)
        snap = VisionSnapshot(mode="big_map", window_found=True, active_area_id=area.area_id, big_map_view=view)
        ctrl = D3D11FrameLockedOverlay(self.db, self.engine)
        gpu = D3D11GpuEngine(desktop_duplication=False)
        self.addCleanup(gpu.close)
        baker = GpuSpriteBaker(gpu.atlas)
        terrain = QImage(str(area.hd_d2_path))
        ratio = terrain.width() / area.projection.width
        source = QRectF(left*ratio, top*ratio, w*scale*ratio, h*scale*ratio)
        comparison = QImage(2*w, h+header, QImage.Format.Format_ARGB32_Premultiplied)
        comparison.fill(QColor("#11272b"))
        painter = QPainter(comparison)
        try:
            for i, (selection, name) in enumerate(((["蓝羽西格尼"], "蓝羽西格尼"), (["布鲁达"], "布鲁达"))):
                self.db.update_filters(selected_kibo_species=selection)
                rows = ctrl.build_gpu_instances(baker, snap, w, h)
                entry, = (e for e in ctrl._pan_plan_cache[-1] if e[11]["id"] == poi.id)
                key, = (k for k, rect in baker.atlas.entries.items() if rect[:4] == entry[:4])
                self.assertEqual((key[0], key[2]), ("habitat", name))
                frame = gpu.render_offscreen_bgra(w, h, False, rows)
                image = QImage(frame.data, w, h, frame.strides[0], QImage.Format.Format_ARGB32_Premultiplied)
                painter.drawImage(QRectF(i*w, header, w, h), terrain, source)
                painter.drawImage(i*w, header, image)
                painter.setFont(QFont("Microsoft YaHei UI", 12))
                painter.setPen(QColor("#e9f7f2"))
                heading = f"只看{name}  ·  {name}"
                painter.drawText(QRectF(i*w+16, 0, w-32, header), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, heading)
        finally:
            painter.end()
        REVIEW.mkdir(parents=True, exist_ok=True)
        self.assertTrue(comparison.save(str(REVIEW / "kibo-mixed-before-after.png")))


class CollectItemFilterTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.save = self.temp / "progress.json"
        self.db = MapDatabase(state_file=self.save)

    def test_collect_icons_coverage_selection_persistence_and_v4_bundle_upgrade(self):
        from PyQt6.QtWidgets import QApplication
        from scripts.build_release import COLLECT_ICONS, collect_icon_files
        from ap_map_overlay.kibo_render import habitat_sprite

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        _app = QApplication.instance() or QApplication([])

        self.assertEqual(len(self.db._collect_items), 53)
        self.assertTrue(all(info["icon_file"] for info in self.db._collect_items.values()))
        self.assertEqual(len(collect_icon_files()), 54)  # 53 pngs + manifest.json
        self.assertTrue(all((ROOT / p).is_file() for p in collect_icon_files()))

        self.db.update_filters(active_groups=["collect"], selected_collect_items=[])
        self.assertEqual(self.db.query_visible_pois(100000), [])

        self.db.update_filters(selected_collect_items=["金露花", "星辉矿"])
        self.assertIn("collect", self.db.active_groups)
        visible = self.db.query_visible_pois(100000)
        self.assertTrue(visible)
        self.assertTrue(all(p["display_species"] in {"金露花", "星辉矿"} for p in visible))
        self.assertTrue(all(p["icon_url"].startswith("/static/assets/collect_icons/") for p in visible))
        self.assertTrue(all(p["species_filtered"] for p in visible))

        # Sprite rendering for high-res collect icons
        sample = next(p for p in visible if p["display_species"] == "金露花")
        img, ax, ay = habitat_sprite(sample["icon_url"], sample["display_species"], 16, 12, "undone", False)
        self.assertGreater(img.width(), 32)
        self.assertGreater(img.height(), 32)

        # Nearest hotkey & GPS snap respect selected_collect_items
        other = next(p for p in self.db.pois_by_area[100000] if p.group_id == "collect" and p.name == "尘石")
        self.assertIsNone(self.db.mark_nearest(other.area_id, other.world_x, other.world_z))
        gps = GpsNavigator(self.db, self.temp / "gps.json")
        wp = gps.add_waypoint_native(other.area_id, other.native_px, other.native_py, visible_only=True)
        self.assertIsNone(wp.poi_id)

        # Multi-profile isolation and legacy v4 bundle upgrade
        second = self.db.create_profile("小号")
        self.assertEqual(self.db.selected_collect_items, [])
        self.db.switch_profile("default")
        self.assertEqual(self.db.selected_collect_items, ["星辉矿", "金露花"])
        bundle = self.db.export_profile_bundle(self.temp / "v4_compat.json")
        doc = json.loads(bundle.read_bytes())
        self.assertEqual(doc["version"], 6)
        doc["version"] = 4
        del doc["settings"]["selected_collect_items"]
        bundle.write_text(json.dumps(doc), encoding="utf-8")
        self.db.import_profile_bundle(bundle, False)
        self.assertEqual(self.db.selected_collect_items, [])

        # Missing icon validation
        with patch("scripts.build_release.ROOT", self.temp):
            folder = self.temp / COLLECT_ICONS
            folder.mkdir(parents=True)
            (folder / "manifest.json").write_text('{"金露花":{"file":"jinluhua.png","cat":"花卉"}}', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "jinluhua.png"):
                collect_icon_files()

    def test_collect_zone_mode_clustering_sprite_and_persistence(self):
        from PyQt6.QtWidgets import QApplication
        from ap_map_overlay.kibo_render import build_collect_zones, collect_zone_sprite

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        _app = QApplication.instance() or QApplication([])

        self.assertEqual(self.db.collect_display_mode, "points")
        with self.assertRaises(ValueError):
            self.db.update_filters(collect_display_mode="invalid")

        self.db.update_filters(active_groups=["collect"], selected_collect_items=["金露花", "月麻"], collect_display_mode="zones")
        self.assertEqual(self.db.collect_display_mode, "zones")
        reloaded = MapDatabase(state_file=self.save)
        self.assertEqual(reloaded.collect_display_mode, "zones")

        pois = self.db.query_visible_pois(100000)
        zones = build_collect_zones(pois, max_dist_m=60.0)
        multi = [z for z in zones if z["count"] >= 3]
        self.assertGreater(len(multi), 10)
        self.assertEqual(sum(z["count"] for z in zones), len(pois))
        biggest = max(multi, key=lambda z: z["count"])
        img, ax, ay = collect_zone_sprite(
            biggest["icon_url"], biggest["name"], biggest["count"], biggest["cat"], 56, 15, 12
        )
        self.assertGreater(img.width(), 100)
        self.assertGreater(img.height(), 100)


if __name__ == "__main__":
    unittest.main()
