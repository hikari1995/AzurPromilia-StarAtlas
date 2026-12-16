"""Release acceptance on a private loopback port, temporary saves and the Qt offscreen platform."""
import ast
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["QT_QPA_FONTDIR"] = str(Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts")
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QFontDatabase, QImage, QPainter
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QLabel, QMessageBox, QPushButton, QScrollArea, QWidget
import uvicorn

from ap_map_overlay import app_meta
from ap_map_overlay.control_hub_window import CORE, PANEL_INSET, PANEL_WIDTH, ControlHubWindow, TitleBar
from ap_map_overlay.database import FILTER_GROUPS, MapDatabase
from ap_map_overlay.gps_router import GpsNavigator
from ap_map_overlay.vision_engine import DesktopGameWindowCapture, VisionEngine
from ap_map_overlay.web_server import create_web_app

ROOT = Path(__file__).resolve().parents[1]


class ReleaseHubTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(patch.dict(os.environ, {"AP_DISABLE_UPDATE_CHECK": "1"}))
        if not QApplication.instance():
            QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
        cls.app = QApplication.instance() or QApplication([])
        for font in ("msyh.ttc", "msyhbd.ttc", "segoeui.ttf"):
            QFontDatabase.addApplicationFont(str(Path(os.environ["QT_QPA_FONTDIR"]) / font))
        cls.temp = cls.enterClassContext(tempfile.TemporaryDirectory(prefix="atlas-hub-"))
        cls.state = Path(cls.temp) / "user_progress.json"
        cls.state.write_text('{"done_map":{}}', encoding="utf-8")
        cls.db = MapDatabase(state_file=cls.state)
        cls.gps = GpsNavigator(cls.db, Path(cls.temp) / "gps_route.json")
        cls.engine = VisionEngine(cls.db, cls.gps)
        cls.listener = cls.enterClassContext(socket.socket())
        port = int(os.environ.get("AGENT_DESK_PORT") or 0)
        if port == 18765:
            port = 0
        cls.listener.bind(("127.0.0.1", port))
        cls.listener.listen()
        cls.port = cls.listener.getsockname()[1]
        assert cls.port != 18765
        cls.server = uvicorn.Server(uvicorn.Config(create_web_app(cls.db, cls.engine, gps=cls.gps),
                                                   log_level="error", access_log=False))
        cls.thread = threading.Thread(target=cls.server.run, kwargs={"sockets": [cls.listener]}, daemon=True)
        cls.thread.start()
        cls.addClassCleanup(cls.stop_server)
        deadline = time.monotonic() + 10
        while not cls.server.started and cls.thread.is_alive() and time.monotonic() < deadline:
            time.sleep(.02)
        assert cls.server.started, "测试星图服务未就绪"
        cls.hub = ControlHubWindow(cls.db, cls.engine, cls.gps, web_port=cls.port, tray_enabled=False)
        cls.hub.show()
        cls.app.processEvents()
        cls.addClassCleanup(cls.hub.close)

    @classmethod
    def stop_server(cls):
        cls.server.should_exit = True
        cls.thread.join(5)

    def api(self, path, payload=None):
        req = Request(f"http://127.0.0.1:{self.port}{path}",
                      data=json.dumps(payload).encode() if payload is not None else None,
                      headers={"Content-Type": "application/json"})
        with urlopen(req, timeout=5) as response:
            return json.load(response)

    def press(self, widget):
        QTest.mouseClick(widget, Qt.MouseButton.LeftButton)
        self.app.processEvents()

    def assert_page_fits(self):
        page = self.hub.pages.currentWidget()
        self.assertFalse(page.findChildren(QScrollArea))
        for widget in page.findChildren(QWidget):
            if not widget.isVisible():
                continue
            name = widget.accessibleName() or getattr(widget, "text", lambda: "")()
            self.assertTrue(widget.parentWidget().rect().contains(widget.geometry()), name)
            bounds = widget.rect().translated(widget.mapTo(page, widget.rect().topLeft()))
            self.assertTrue(page.rect().contains(bounds), name)
            if isinstance(widget, QLabel) and widget.text():
                if widget.wordWrap():
                    self.assertGreaterEqual(widget.height(), widget.heightForWidth(widget.width()), name)
                else:
                    self.assertGreaterEqual(widget.width(), widget.sizeHint().width(), name)
                    self.assertGreaterEqual(widget.height(), widget.sizeHint().height(), name)

    def test_01_render_six_pages(self):
        self.assertEqual((self.hub.minimumWidth(), self.hub.minimumHeight()), (920, 600))
        self.assertEqual(self.hub.sidebar.width(), 168)
        bar = self.hub.findChild(TitleBar)
        self.assertEqual(bar.height(), 30)
        self.assertFalse(bar.findChildren(QLabel))
        self.assertEqual([b.text() for b in bar.findChildren(QPushButton)], ["置顶", "−", "×"])
        self.assertEqual([w for w in self.hub.findChildren(QLabel) if w.text() == app_meta.APP_NAME],
                         [self.hub.sidebar.findChild(QLabel, "brand")])
        logo, = [w for w in self.hub.sidebar.findChildren(QLabel) if not w.pixmap().isNull()]
        self.assertEqual((logo.width(), logo.height()), (34, 34))
        self.assertEqual(logo.pixmap().width() / logo.pixmap().devicePixelRatio(), 34)
        self.assertFalse(self.hub.windowIcon().isNull())
        for i in range(7):
            self.press(self.hub.nav[i])
            self.assertEqual(self.hub.pages.currentIndex(), i)
            self.assertTrue(self.hub.pages.currentWidget().isVisible())
            width, height = self.hub.width(), self.hub.height()
            self.assertEqual((width, height), (1000, 660))
            self.assert_page_fits()
            for widget in self.hub.pages.currentWidget().findChildren(QWidget):
                if widget.isVisible():
                    right = widget.mapTo(self.hub, widget.rect().topRight()).x()
                    self.assertLessEqual(right, width * .67)
            img = QImage(width * 2, height * 2, QImage.Format.Format_ARGB32_Premultiplied)
            img.setDevicePixelRatio(2)
            img.fill(Qt.GlobalColor.transparent)
            painter = QPainter(img)
            self.hub.render(painter)
            painter.end()
            self.assertGreater(img.pixelColor(50, 50).alpha(), 240)
            # Character and forest have distinct colours in the uncovered right-hand panel.
            self.assertEqual((img.width(), img.height()), (2000, 1320))
            self.assertGreater(len({img.pixelColor(x, y).rgb() for x in range(1360, 1960, 24)
                                    for y in range(270, 960, 24)}), 90)
            if i == 0:
                # Detect missing glyphs on headless Windows hosts even when images and controls draw.
                origin = self.hub.heading.mapTo(self.hub, self.hub.heading.rect().topLeft())
                bright = sum(img.pixelColor(x, y).lightness() > 140
                             for x in range(origin.x()*2, (origin.x()+220)*2, 2)
                             for y in range(origin.y()*2, (origin.y()+self.hub.heading.height())*2, 2))
                self.assertGreater(bright, 60)
            if i in (0, 1, 6):
                name = {0: "verify_hub_home.png", 1: "verify_hub_layers.png", 6: "verify_hub_about.png"}[i]
                self.assertTrue(img.save(str(Path(self.temp) / name)))
        self.addCleanup(self.hub.resize, 1000, 660)
        self.hub.resize(920, 600)
        for i in range(7):
            self.press(self.hub.nav[i])
            self.assert_page_fits()

    def test_v102_record_keys_and_release_only_launcher_undo(self):
        self.hub.select_tab(4)
        with patch("ap_map_overlay.control_hub_window.ctypes.windll.user32.UnregisterHotKey") as release:
            self.hub.hotkeys = object()
            release.assert_called_once_with(None, 0xA103)
        key = self.hub.key_buttons["hotkey_mark_nearest"]
        self.press(key)
        QTest.keyClick(key, Qt.Key.Key_7, Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
        self.assertEqual((self.db.hotkey_mark_nearest, key.text()), ("Ctrl+Shift+7", "Ctrl+Shift+7"))
        for invalid in (Qt.Key.Key_F8, Qt.Key.Key_Escape):
            self.press(key)
            QTest.keyClick(key, invalid)
            self.assertEqual(self.db.hotkey_mark_nearest, "Ctrl+Shift+7")
        self.press(key)
        QTest.keyClick(key, Qt.Key.Key_N, Qt.KeyboardModifier.AltModifier)
        self.assertIn("重复", self.hub.key_hint.text())
        self.press(self.hub.reset_keys)
        self.assertEqual((self.db.hotkey_mark_nearest, self.db.hotkey_skip_gps, self.db.hotkey_undo_mark),
                         ("Alt+E", "Alt+N", "Ctrl+Alt+Z"))

    def test_v102_shortcuts_web_daily_skip_and_replay(self):
        h = self.hub
        h.select_tab(0)
        self.assertEqual(len(h.preset_buttons), 43)
        boot = self.api("/api/bootstrap")
        self.assertEqual(boot["app_version"], "v1.2.0")
        for area in boot["areas"]:
            aid = area["area_id"]
            h.preset_area.setCurrentIndex(h.preset_area.findData(aid))
            self.app.processEvents()
            self.assert_page_fits()
            self.assertEqual(area["routes"][-1]["name"], "每日宝箱 · 扫图路线")
            idx = len(area["routes"]) - 1
            btn = h.preset_buttons[(aid, idx, 0)]
            self.assertTrue(btn.isVisible())
            self.press(btn)
            snap = self.gps.get_snapshot()
            self.assertEqual((snap.area_id, len(snap.waypoints)), (aid, {100000:47,101000:50,200000:3}[aid]))
            self.assertEqual(self.api("/api/live")["gps"]["route_id"], snap.route_id)
            self.press(h.skip)
            self.assertEqual(self.gps.get_snapshot().active_idx, 1)
            self.press(h.replay)
            self.assertEqual(self.gps.get_snapshot().active_idx, 0)
            self.gps.set_active_index(len(snap.waypoints)-1)
            skipped = self.api("/api/gps/skip", {})
            self.assertTrue(skipped["ok"] and skipped["gps"]["completed"])
            self.assertFalse(self.api("/api/gps/skip", {})["ok"])
            h.refresh()
            self.assertFalse(h.skip.isEnabled())
        h.preset_area.setCurrentIndex(h.preset_area.findData(101000))
        self.press(h.preset_buttons[(101000, 0, 2)])
        self.assertIn("完整扫图 · 第 3 条", self.gps.get_snapshot().route_name)
        self.assertTrue(self.gps.get_snapshot().active)

    def test_v102_profiles_reset_windows_and_live_refresh(self):
        h, db = self.hub, self.db
        h.select_tab(5)
        before = db.active_profile_id
        version = db.state_version
        with patch("ap_map_overlay.control_hub_window.QInputDialog.getText", return_value=("测试号", True)):
            self.press(h.create_account)
        self.assertNotEqual(db.active_profile_id, before)
        self.assertEqual(h.profile_select.currentText(), "测试号")
        with patch("ap_map_overlay.control_hub_window.QInputDialog.getText", return_value=("测试号二", True)):
            self.press(h.rename_account)
        daily = next(p for p in db.pois_by_area[101000] if p.category == "daily_chest")
        db.mark_done(daily.id, source="manual_hotkey")
        h.refresh()
        self.assertTrue(h.counts["daily_chest"].text().startswith("1 /"))
        live = self.api(f"/api/live?area_id=101000&known_version={version}")
        self.assertFalse(live["unchanged"])
        self.assertEqual(live["profile_name"], "测试号二")
        self.assertEqual(live["stats"]["group_counts"]["daily_chest"]["done"], 1)
        # A browser poll can lag behind a desktop switch. Old clicks must not touch the new account.
        stale = live["profile_revision"] - 1
        for path, values in (("filters", {"hide_done": True}), ("auto/undo", {}), ("poi/toggle", {"poi_id": daily.id})):
            with self.assertRaises(HTTPError) as rejected:
                self.api(f"/api/{path}?profile_revision={stale}", values)
            self.assertEqual(rejected.exception.code, 409)
        self.assertTrue(db.is_done(daily.id))
        self.assertFalse(db.hide_done)
        target = dict(title="云游窗口", class_name="Chrome_WidgetWin_1", width=1920, height=1080, hwnd=321)
        with patch.object(DesktopGameWindowCapture, "list_candidate_windows", return_value=[target]):
            h.capture_mode.setCurrentIndex(1)
            h.capture_mode.activated[int].emit(1)
            self.press(h.refresh_windows)
            h.window_select.activated[int].emit(1)
        self.assertEqual(db.capture_binding()[:4], ("manual", "云游窗口", "Chrome_WidgetWin_1", 321))
        path = str(Path(self.temp) / "账号导出.json")
        with patch("ap_map_overlay.control_hub_window.QFileDialog.getSaveFileName", return_value=(path, "JSON")):
            self.press(h.export_account)
        self.assertEqual(json.loads(Path(path).read_bytes())["name"], "测试号二")
        h.select_tab(2)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.press(h.reset_daily)
        self.assertFalse(db.is_done(daily.id))
        h.select_tab(5)
        def choose_new(dialog):
            dialog.defaultButton().click()
        with patch("ap_map_overlay.control_hub_window.QFileDialog.getOpenFileName", return_value=(path, "JSON")), \
             patch.object(QMessageBox, "exec", choose_new):
            self.press(h.import_account)
        self.assertEqual(len(db.list_profiles()), 3)
        self.assertTrue(db.is_done(daily.id))
        self.assertEqual(db.capture_target_hwnd, 0)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.press(h.delete_account)
            h.profile_select.activated[int].emit(h.profile_select.findText("测试号二"))
            self.press(h.delete_account)
        self.assertEqual(db.active_profile_id, before)
        self.assertEqual(h.capture_mode.currentData(), "auto")
        self.assertFalse(h.delete_account.isEnabled())
        self.assertEqual(self.api("/api/live")["profile_name"], "默认账号")

    def test_02_all_switches_bidirectional_and_persistent(self):
        switch_tabs = {
            "overlay_enabled": 0,
            "overlay_bigmap_enabled": 3,
            "overlay_minimap_gps_enabled": 3,
            "minimap_lane_enabled": 3,
            "star_compass_enabled": 3,
            "special_kibo_radar_enabled": 3,
            "auto_verify_kibo_puzzle": 2,
            "auto_verify_chest_wumi": 2,
            "auto_verify_astraxiom": 2,
            "hide_done": 1,
            "show_routes": 3,
        }
        for key in ["overlay_enabled", *(key for key, _ in CORE)]:
            self.hub.select_tab(switch_tabs[key])
            with self.subTest(key=key):
                toggle = self.hub.switches[key]
                initial = getattr(self.db, key)
                self.press(toggle)
                expected = not initial
                self.assertEqual(getattr(self.db, key), expected)
                self.assertEqual(json.loads(self.state.read_text(encoding="utf-8"))[key], expected)
                live = self.api("/api/live?known_version=" + str(self.db.state_version))
                self.assertEqual(live["filters"][key], expected)
                self.assertEqual(live["engine_version"], app_meta.ENGINE_VERSION)
                self.assertEqual(live["author_name"], app_meta.AUTHOR_NAME)
                self.assertEqual(live["data_source_detail"], app_meta.DATA_SOURCE_DETAIL)
                self.assertEqual(live["data_source_summary"], app_meta.DATA_SOURCE_SUMMARY)
                self.assertEqual(self.api("/api/filters", {key: initial})["filters"][key], initial)
                QTest.qWait(300)
                self.assertEqual(toggle.isChecked(), initial)
        self.assertEqual(MapDatabase(state_file=self.state).get_filter_state(), self.db.get_filter_state())
        self.assertEqual(self.api("/api/filters")["filters"], self.db.get_filter_state())

    def test_03_layers_routes_undo(self):
        self.hub.select_tab(1)
        def click_title(text):
            target = next(b for b in self.hub.pages.currentWidget().findChildren(QPushButton) if b.text() == text)
            self.press(target)
        for title, expected in (("全关", 0), ("全开", sum(g["id"] not in ("capturable_kibo", "collect") for g in FILTER_GROUPS)),
                                ("核心探索", sum(g["default_on"] for g in FILTER_GROUPS))):
            click_title(title)
            self.assertEqual(len(self.db.active_groups), expected)
        for key, toggle in self.hub.groups.items():
            self.press(toggle)
            self.assertEqual(toggle.isChecked(), key in self.db.active_groups)
        poi = next(p for p in self.db.poi_by_id.values() if p.group_id in self.hub.counts)
        self.db.mark_done(poi.id, source="auto_minimap")
        self.hub.refresh()
        self.assertTrue(self.hub.counts[poi.group_id].text().startswith("1 /"))
        self.hub.select_tab(2)
        with patch.object(self.engine, "notify_undo", wraps=self.engine.notify_undo) as notify:
            self.press(self.hub.undo)
            notify.assert_called_once_with(poi.id)
        self.assertFalse(self.db.is_done(poi.id))
        self.hub.select_tab(0)
        for i in range(2):
            self.gps.add_waypoint_world(poi.area_id, poi.world_x + i, poi.world_z)
        first = self.gps.get_snapshot().route_id
        click_title("新开路线")
        second = self.gps.get_snapshot().route_id
        self.assertNotEqual(first, second)
        self.gps.add_waypoint_world(poi.area_id, poi.world_x + 20, poi.world_z)
        self.hub.refresh()
        self.hub.route_select.activated[int].emit(self.hub.route_select.findData(first))
        self.gps.set_active_index(1)
        self.press(self.hub.restart)
        self.assertEqual(self.gps.get_snapshot().active_idx, 0)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.press(self.hub.delete)
        self.assertEqual(self.api("/api/live")["gps"]["route_id"], second)

    def test_web_drawing_guide_and_layout_at_both_window_sizes(self):
        self.hub.select_tab(0)
        page = self.hub.pages.currentWidget()
        guide = next(b for b in page.findChildren(QPushButton) if b.text() == "网页精细画线 ↗")
        title = next(w for w in page.findChildren(QLabel) if w.text() == "当前领航与自建路线")
        main = next(b for b in self.hub.sidebar.findChildren(QPushButton) if b.text() == "打开独立星图")
        workshop = next(b for b in self.hub.sidebar.findChildren(QPushButton) if b.text() == "路线创意工坊 ↗")
        self.assertEqual(main.toolTip(), "在浏览器打开高清大地图，支持自由缩放、单选预设分段和精细画 GPS 路线（F9）")
        with patch("ap_map_overlay.control_hub_window.QDesktopServices.openUrl") as open_url:
            self.press(guide)
            self.press(main)
            self.press(workshop)
            self.assertEqual([call.args[0].toString() for call in open_url.call_args_list],
                             [f"http://127.0.0.1:{self.port}/?guide=gps", f"http://127.0.0.1:{self.port}/",
                              f"http://127.0.0.1:{self.port}/?tab=workshop"])
        self.addCleanup(self.hub.resize, 1000, 660)
        for width, height in ((1000, 660), (920, 600)):
            self.hub.resize(width, height)
            self.app.processEvents()
            self.assertEqual((self.hub.width(), self.hub.height()), (width, height))
            self.hub.select_tab(0)
            self.assertLess(title.geometry().right(), guide.x())
            self.assertTrue(title.geometry().top() - 4 <= guide.geometry().center().y() <= title.geometry().bottom() + 4)
            self.assertGreaterEqual(guide.width(), guide.sizeHint().width())
            for i in range(7):
                self.hub.select_tab(i)
                self.assert_page_fits()
                page = self.hub.pages.currentWidget()
                for w in page.findChildren(QWidget):
                    if w.isVisible():
                        self.assertLessEqual(w.mapTo(page, w.rect().topRight()).x(), PANEL_INSET + PANEL_WIDTH)
        self.hub.select_tab(4)
        help_text = "".join(w.text() for w in self.hub.pages.currentWidget().findChildren(QLabel))
        for phrase in ("网页独立星图画线更清晰", "F9", "按类型筛选点位", "单选一条扫图分段", "箭头实时领航"):
            self.assertIn(phrase, help_text)

    def test_preset_api_bounds_and_single_stroke(self):
        aid = 100000
        routes = self.db.routes_by_area[aid]
        idx = next(i for i, route in enumerate(routes) if route["strokes"][0]["label"] == "B1")
        payload = {"area_id": aid, "route_index": idx}
        before = self.gps.get_snapshot()
        for index in (-1, len(routes[idx]["strokes"])):
            with self.subTest(index=index), self.assertRaises(HTTPError) as error:
                self.api("/api/gps/from_route", {**payload, "stroke_index": index})
            self.assertEqual(error.exception.code, 404)
            self.assertEqual(self.gps.get_snapshot(), before)
        imported = self.api("/api/gps/from_route", {**payload, "stroke_index": 1})
        self.assertEqual(imported["gps"]["route_name"], "预设·新芽山谷·可选 Boss · B2")
        self.assertEqual({p["label"] for p in imported["gps"]["waypoints"]}, {"B2"})
        self.assertEqual(imported["loaded_count"], len(imported["gps"]["waypoints"]))
        self.api("/api/gps/active", {"index": 1})
        again = self.api("/api/gps/from_route", {**payload, "stroke_index": 1})["gps"]
        self.assertEqual((again["route_id"], again["active_idx"]), (imported["gps"]["route_id"], 0))
        self.assertEqual(len(again["routes"]), len(imported["gps"]["routes"]))

    def test_04_desktop_window_enumeration(self):
        windows = {1: ("SDL_app", "pc2 (RTX 5090 D) - Moonlight"),
                   2: ("UnityWndClass", "蓝色星原：旅谣"), 3: ("UnityWndClass", "其他游戏"),
                   4: ("Chrome_WidgetWin_1", "Azur Promilia"), 5: ("SDL_app", "Sunshine")}
        cap = DesktopGameWindowCapture()
        with patch.dict(os.environ, {"AP_DEV_ALLOW_STREAM": ""}), \
             patch("win32gui.IsWindowVisible", return_value=True), patch("win32gui.IsIconic", return_value=False), \
             patch("win32gui.GetClassName", side_effect=lambda h: windows[h][0]), \
             patch("win32gui.GetWindowText", side_effect=lambda h: windows[h][1]), \
             patch("win32gui.GetClientRect", return_value=(0, 0, 1920, 1080)), \
             patch("win32gui.EnumWindows", side_effect=lambda cb, arg: [cb(h, arg) for h in windows]):
            self.assertEqual(cap.find_target_window(), (2, "蓝色星原：旅谣"))
            del windows[2]
            cap.last_hwnd = 0
            self.assertIsNone(cap.find_target_window())
            with patch.dict(os.environ, {"AP_DEV_ALLOW_STREAM": "1"}):
                self.assertEqual(cap.find_target_window()[0], 1)
        for name in ("AzurPromilia", "Azur Promilia"):
            self.assertEqual(cap.match_priority("UnityWndClass", name), 0)
            self.assertIsNone(cap.match_priority("Other", name))

    def test_05_public_text_and_manifest(self):
        self.assertEqual(app_meta.APP_VERSION, "v1.2.0")
        self.assertEqual(app_meta.ENGINE_VERSION, "1.0-d3d11-165hz-desktop")
        self.assertEqual(app_meta.OVERLAY_TITLE, "星图 v1.2 · 桌面165Hz")
        for name in ("ap_map_overlay/control_hub_window.py", "ap_map_overlay/app_meta.py", "run_overlay.py",
                     "ap_map_overlay/gpu_overlay_controller.py", "ap_map_overlay/qt_overlay.py",
                     "ap_map_overlay/win32_tray.py", "README.md",
                     "ap_map_overlay/static/index.html", "ap_map_overlay/static/style.css",
                     "ap_map_overlay/static/app.js", "README_发布说明.txt", "启动_蓝色星原领航台.bat",
                     "启动_蓝色星原领航台_控制台.bat"):
            content = (ROOT / name).read_text(encoding="utf-8")
            if name.endswith("qt_overlay.py"):
                # The fallback widget retains its legacy Python class name for existing callers.
                content = "\n".join(n.value for n in ast.walk(ast.parse(content))
                                    if isinstance(n, ast.Constant) and isinstance(n.value, str))
            content = (name + "\n" + content).casefold()
            self.assertNotIn("moonlight", content, name)
            self.assertNotIn("串流", content, name)
            self.assertNotIn("透视", content, name)
            self.assertNotIn("apbettermap", content, name)
            self.assertNotIn("ok-ap", content, name)
        res = subprocess.run([sys.executable, "-X", "utf8", "scripts/build_release.py", "--check"],
                             cwd=ROOT, capture_output=True, encoding="utf-8", check=True)
        report = json.loads(res.stdout)
        self.assertEqual(report["version"], app_meta.APP_VERSION)
        self.assertEqual((report["pois"], report["boss_portraits"], report["routes"]), (12239, 27, 7))
        resources = report["resources"]
        self.assertIn("ap_map_overlay/static/assets/sifria_bg.jpg", resources)
        for extension in ("png", "ico"):
            self.assertIn(f"ap_map_overlay/static/assets/lumi_icon.{extension}", resources)
        with urlopen(f"http://127.0.0.1:{self.port}/", timeout=5) as page:
            self.assertIn(b'href="/static/assets/lumi_icon.png"', page.read())
        with urlopen(f"http://127.0.0.1:{self.port}/static/assets/lumi_icon.png", timeout=5) as icon:
            self.assertEqual(icon.headers.get_content_type(), "image/png")
            self.assertEqual(icon.read(), (app_meta.STATIC_DIR / "assets/lumi_icon.png").read_bytes())
        for name in resources:
            self.assertFalse(set(Path(name).parts) & {"data", "design_reference", "state", "tests", "__pycache__"})
        for aid in (100000, 101000, 200000):
            self.assertIn(f"native_atlas/{aid}/reference.jpg", resources)

    def test_06_render_and_gps_pause(self):
        from dataclasses import replace
        from ap_map_overlay.gpu_overlay_controller import D3D11FrameLockedOverlay

        ctrl = D3D11FrameLockedOverlay(self.db, self.engine, web_port=self.port, gps=self.gps)
        old = self.db.get_filter_state()
        self.addCleanup(self.db.update_filters, **old)
        snap = self.engine.get_snapshot()
        self.db.update_filters(overlay_enabled=False)
        for mode in ("big_map", "overworld", "idle"):
            self.assertIsNone(ctrl.build_gpu_instances(None, replace(snap, mode=mode), 1920, 1080))
        self.assertFalse(ctrl.request_set_gps_draw(True))
        self.assertFalse(ctrl.request_set_interactive(True))
        self.db.update_filters(overlay_enabled=True, overlay_bigmap_enabled=False, overlay_minimap_gps_enabled=False)
        self.assertIsNone(ctrl.build_gpu_instances(None, replace(snap, mode="big_map", big_map_view=object()), 1920, 1080))
        self.assertIsNone(ctrl.build_gpu_instances(None, replace(snap, mode="overworld"), 1920, 1080))
        with patch.object(self.gps, "update_player_position") as advance:
            self.engine._advance_gps_and_emit_toast(100000, 0, 0)
            advance.assert_not_called()

    def test_07_occupied_port_preserves_service(self):
        from run_overlay import bind_local
        with self.assertRaises(OSError):
            bind_local(self.port)
        self.assertEqual(self.api("/api/live")["app_name"], app_meta.APP_NAME)

    def test_08_frozen_roots(self):
        root = Path(self.temp)
        with patch.object(sys, "frozen", True, create=True), \
             patch.object(sys, "_MEIPASS", str(root / "_internal"), create=True), \
             patch.object(sys, "executable", str(root / "蓝色星原领航台.exe")):
            self.assertEqual(app_meta.resource_root(), root / "_internal")
            self.assertEqual(app_meta.state_dir(), root / "state")

    def test_09_area_counts_and_live_progress(self):
        self.hub.select_tab(1)
        chips = self.hub.pages.currentWidget().findChildren(QPushButton, "area")
        self.assertEqual([b.text() for b in chips], ["全图三区", "新芽山谷", "弗利斯城邦", "夏露露村"])
        self.assertTrue(chips[0].isChecked())
        self.addCleanup(self.press, chips[0])
        chest = self.hub.counts["chest"]
        self.assertEqual(chest.text(), "0 / 525")
        filters = self.db.get_filter_state()
        version = self.db.state_version
        self.press(chips[1])
        self.assertEqual(chest.text(), "0 / 263")
        self.assertEqual(self.db.state_version, version)

        # Include a completion from another area and exercise the normal timer refresh.
        for aid in (100000, 101000):
            poi = next(p for p in self.db.pois_by_area[aid] if p.group_id == "chest")
            self.db.mark_done(poi.id)
            self.addCleanup(self.db.unmark_done, poi.id)
        QTest.qWait(300)
        self.assertEqual(chest.text(), "1 / 263")
        for selected, aid in enumerate((None, 100000, 101000, 200000)):
            self.press(chips[selected])
            self.assertEqual([i for i, chip in enumerate(chips) if chip.isChecked()], [selected])
            pois = self.db.poi_by_id.values() if aid is None else self.db.pois_by_area[aid]
            stats = self.db.stats_summary(aid)
            self.assertEqual(stats["group_counts"]["sidequest"]["total"], (77, 24, 36, 17)[selected])
            self.assertEqual(stats["total_done"], sum(self.db.is_done(p.id) for p in pois))
            for group in FILTER_GROUPS:
                gid = group["id"]
                members = [p for p in pois if p.group_id == gid]
                done = sum(self.db.is_done(p.id) for p in members)
                self.assertEqual(stats["group_counts"][gid], {"done": done, "total": len(members)})
                if gid in ("capturable_kibo", "collect"):
                    self.assertNotIn(gid, self.hub.counts)
                else:
                    self.assertEqual(self.hub.counts[gid].text(), f"{done:,} / {len(members):,}")
        self.press(chips[0])
        self.assertEqual(chest.text(), "2 / 525")
        self.assertEqual(self.db.stats_summary(), self.db.stats_summary(None))
        self.assertEqual(self.db.get_filter_state(), filters)

    def test_10_reset_requires_confirmation_and_refreshes_current_area(self):
        self.hub.select_tab(1)
        chips = self.hub.pages.currentWidget().findChildren(QPushButton, "area")
        self.press(chips[1])
        self.addCleanup(self.press, chips[0])
        self.hub.select_tab(2)
        reset = next(b for b in self.hub.pages.currentWidget().findChildren(QPushButton)
                     if b.text() == "重置全部进度")
        for size in ((1000, 660), (920, 600)):
            self.hub.resize(*size)
            self.app.processEvents()
            self.assertEqual(self.hub.undo.y(), reset.y())
            self.assertLess(self.hub.undo.geometry().right(), reset.x())
            self.assertGreaterEqual(reset.width(), reset.sizeHint().width())
            self.assertGreaterEqual(self.hub.undo.width(), self.hub.undo.sizeHint().width())
            self.assert_page_fits()
        self.hub.resize(1000, 660)
        for aid in (100000, 101000):
            chest = next(p for p in self.db.pois_by_area[aid] if p.group_id == "chest")
            self.db.mark_done(chest.id, source="auto_minimap")
        self.db.mark_verified_undone(next(p.id for p in self.db.pois_by_area[200000] if p.group_id == "chest"))
        self.hub.refresh()
        self.assertEqual(self.hub.counts["chest"].text(), "1 / 263")
        filters = self.db.get_filter_state()
        gps = self.gps.get_snapshot()
        version = self.db.state_version
        original = self.state.read_bytes()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Cancel) as question:
            self.press(reset)
            self.assertEqual(question.call_args.args[-1], QMessageBox.StandardButton.Cancel)
        self.assertEqual(self.db.state_version, version)
        self.assertEqual(self.state.read_bytes(), original)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.press(reset)
        self.assertEqual(self.hub.counts["chest"].text(), "0 / 263")
        self.assertFalse(self.hub.undo.isEnabled())
        self.assertEqual(self.db.state_version, version + 1)
        self.assertEqual(self.gps.get_snapshot(), gps)
        persisted = MapDatabase(state_file=self.state)
        self.assertEqual((persisted.done_map, persisted.verified_undone, persisted.auto_history), ({}, {}, []))
        self.assertEqual(persisted.get_filter_state(), filters)
