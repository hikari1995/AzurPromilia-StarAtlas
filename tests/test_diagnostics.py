"""Diagnostics acceptance. All files, hooks, sockets and subprocesses are test-owned."""
from dataclasses import replace
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import zipfile

import cv2
import numpy as np

os.environ["QT_QPA_PLATFORM"] = "offscreen"
from PyQt5.QtCore import Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QLabel, QPushButton, QScrollArea, QSystemTrayIcon, QWidget
from ap_map_overlay import app_meta, diagnostics as diag
from ap_map_overlay.control_hub_window import ControlHubWindow, PANEL_INSET, PANEL_WIDTH
from ap_map_overlay.database import MapDatabase
from ap_map_overlay.gps_router import GpsNavigator
from ap_map_overlay.vision_engine import BigMapView, VisionEngine, VisionSnapshot


class DiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="xingtu-diagnostics-")))
        self.enterContext(patch.dict(os.environ, {"AP_LOG_DIR": str(self.root / "logs"), "AP_DISABLE_UPDATE_CHECK": "1"}))
        self.session = diag.initialize()
        self.addCleanup(diag.shutdown)
        self.state = self.root / "state" / "progress.json"

    def database(self):
        return MapDatabase(state_file=self.state)

    def test_source_frozen_and_explicit_directory(self):
        with patch.dict(os.environ, {"AP_LOG_DIR": ""}):
            self.assertEqual(diag.log_directory(), app_meta.resource_root() / "logs")
            with patch.object(sys, "frozen", True, create=True), patch.object(
                    sys, "executable", str(self.root / "星图.exe")):
                self.assertEqual(diag.log_directory(), self.root / "logs")
        self.assertEqual(diag.log_directory(self.root / "override"), self.root / "override")

    def test_rotation_retention_and_format(self):
        handler = self.session.file
        self.assertEqual((handler.maxBytes, handler.backupCount), (2*1024*1024, 3))
        log = logging.getLogger("ap_map_overlay.vision_engine")
        for n in range(6):
            log.info("%d %s", n, "星"*360000)
        log.info("完成")
        self.session.pending.join()
        self.assertEqual({p.name for p in self.session.directory.glob(diag.RUNTIME + "*")},
                         {diag.RUNTIME, *(diag.RUNTIME + f".{i}" for i in range(1, 4))})
        last = (self.session.directory / diag.RUNTIME).read_text(encoding="utf-8")
        self.assertRegex(last, r"\d\d:\d\d:\d\d\.\d{3} \[MainThread\] INFO ap_map_overlay\.vision_engine 完成")

    def test_private_paths_including_foreign_and_escaped(self):
        for path in [r"C:\Users\私有账户\Desktop\game.py", r"D:\\Users\\私有账户\\x",
                     "/home/私有账户/.local/x", r"\\srv\Users\私有账户\Map"]:
            result = diag.redact(path)
            self.assertIn("<USER>", result)
            self.assertNotIn("私有账户", result)
        result = diag.redact("uid=13579 account=probe7 Bearer token-example user@example.com")
        for secret in ("13579", "probe7", "token-example", "user@example.com"):
            self.assertNotIn(secret, result)

    def test_atomic_options_cli_and_consent_revocation(self):
        db = self.database()
        initial_save = self.state.read_bytes()
        self.assertFalse(db.debug_verbose_log or db.debug_attach_crops or self.session.verbose)
        with patch.object(Path, "replace", side_effect=PermissionError("read-only")):
            with self.assertRaises(PermissionError):
                db.update_filters(debug_attach_crops=True, debug_verbose_log=True)
        self.assertFalse(self.session.attach_crops or self.session.verbose or db.debug_attach_crops)
        self.assertEqual(self.state.read_bytes(), initial_save)
        db.update_filters(debug_attach_crops=True, debug_verbose_log=True)
        self.assertTrue(self.session.attach_crops and self.session.verbose)
        self.assertEqual(diag.logger.getEffectiveLevel(), logging.DEBUG)
        self.assertTrue(self.database().debug_attach_crops)
        db.update_filters(debug_attach_crops=False, debug_verbose_log=False)
        self.assertEqual(diag.logger.getEffectiveLevel(), logging.INFO)
        self.session = diag.initialize(debug=True)
        self.database()
        self.assertTrue(self.session.verbose)
        db.update_filters(debug_verbose_log=False)
        self.assertFalse(self.session.verbose)
        self.assertFalse(json.loads(self.state.read_text(encoding="utf-8"))["debug_verbose_log"])

    def test_export_allowlist_history_and_environment(self):
        db = self.database()
        private = "PRIVATE_玩家_UID_123456789"
        db.update_filters(active_groups=["chest", private], search_query=private)
        db.mark_done(private, source="auto_minimap")
        self.session.port = 49199
        self.session.window = (True, (12, 20, 1920, 1080))
        directory = self.session.directory
        (directory / "session.json").write_text(private, encoding="utf-8")
        for i in range(7):
            path = directory / f"crash_20261201_00000{i}.log"
            path.write_text(r"C:\Users\SecretOwner\app.py", encoding="utf-8")
            os.utime(path, (1000+i, 1000+i))
        self.session.native.write(b"fatal C:\\Users\\SecretOwner\\file.py\n")
        for i in range(1, 4):
            (directory / (diag.RUNTIME + "." + str(i))).write_text("backup", encoding="utf-8")
        first, second = diag.export_diagnostics_zip(), diag.export_diagnostics_zip()
        self.assertNotEqual(first, second)
        with zipfile.ZipFile(first) as z:
            self.assertIsNone(z.testzip())
            expected = {"env_summary.json", diag.RUNTIME, "fatal_native.log",
                        *(diag.RUNTIME + f".{i}" for i in range(1, 4)),
                        *(f"crash_20261201_00000{i}.log" for i in range(2, 7))}
            self.assertEqual(set(z.namelist()), expected)
            for name in expected:
                self.assertNotIn(private, z.read(name).decode())
                self.assertNotIn("SecretOwner", z.read(name).decode())
            env = json.loads(z.read("env_summary.json"))
            self.assertEqual((env["version"], env["engine_version"]), (app_meta.APP_VERSION, app_meta.ENGINE_VERSION))
            self.assertEqual(env["active_layers"], ["chest"])
            self.assertEqual(env["client_rect"], [12, 20, 1920, 1080])
            self.assertEqual(env["listen_port"], 49199)
            self.assertTrue(env["window_bound"])
            self.assertEqual(set(env["features"]), set(diag.OPTIONS))
            self.assertEqual(env["monitor_count"], len(env["monitors"]))
            for screen in env["monitors"]:
                self.assertGreater(min(screen["width"], screen["height"]), 0)
                self.assertGreater(screen["dpi_scale"], 0)

    def test_actual_main_and_thread_crash_hooks(self):
        src = self.root / "crash_probe.py"
        src.write_text(
            "from ap_map_overlay import diagnostics as d\nimport threading\n"
            "d.initialize(gui=True)\n"
            "def fail():\n    raise ValueError(r'C:\\Users\\CrashOwner\\fixture')\n"
            "t = threading.Thread(target=fail, name='CrashWorker')\nt.start()\nt.join()\nfail()\n", encoding="utf-8")
        out = self.root / "subprocess"
        env = {**os.environ, "AP_LOG_DIR": str(out), "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
        proc = subprocess.run([sys.executable, "-B", "-X", "utf8", str(src)], env=env, cwd=self.root, timeout=20)
        self.assertNotEqual(proc.returncode, 0)
        crashes = list(out.glob("crash_*.log"))
        self.assertEqual(len(crashes), 2)
        for path in crashes:
            s = path.read_text(encoding="utf-8")
            for term in ("Traceback (most recent call last)", " in fail", "ValueError", app_meta.APP_VERSION, "<USER>"):
                self.assertIn(term, s)
            self.assertNotIn("CrashOwner", s)
        runtime = (out / diag.RUNTIME).read_text(encoding="utf-8")
        self.assertIn("[CrashWorker] CRITICAL", runtime)
        self.assertIn("[MainThread] CRITICAL", runtime)
        self.assertTrue((out / "fatal_native.log").is_file())

    def test_real_native_fatal_subprocess(self):
        out = self.root / "native"
        src = self.root / "native_probe.py"
        src.write_text(
            "import ctypes, faulthandler\nfrom ap_map_overlay import diagnostics\n"
            "ctypes.windll.kernel32.SetErrorMode(3)\ndiagnostics.initialize()\nfaulthandler._sigsegv()\n",
            encoding="utf-8")
        env = {**os.environ, "AP_LOG_DIR": str(out), "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
        proc = subprocess.run([sys.executable, "-B", "-X", "utf8", str(src)], env=env, cwd=self.root, timeout=20)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("native_probe.py", (out / "fatal_native.log").read_text(encoding="utf-8"))

    def test_no_image_work_by_default_and_one_second_debug(self):
        db = self.database()
        snap = VisionSnapshot(mode="overworld", window_found=True)
        with patch("cv2.resize") as resize, patch("cv2.imencode") as encode:
            self.session.sample(snap, None, None)
            db.update_filters(debug_verbose_log=True)
            with patch("ap_map_overlay.diagnostics.time.monotonic", side_effect=[4., 4.01, 4.999, 5.]):
                for _ in range(4):
                    self.session.sample(snap, None, None, client_rect=(0, 0, 1920, 1080))
            resize.assert_not_called()
            encode.assert_not_called()
        self.session.pending.join()
        contents = (self.session.directory / diag.RUNTIME).read_text(encoding="utf-8")
        self.assertEqual(contents.count("视觉匹配"), 2)
        for key in ("client_rect", "match_inliers", "scale", "gps_confidence", "capture_ms", "track_ms"):
            self.assertIn(key, contents)

    def test_crops_are_only_inner_rois_throttled_and_revocable(self):
        db = self.database()
        db.update_filters(debug_attach_crops=True)
        w, h = 3840, 2160
        frame = np.full((h, w, 3), (0, 0, 255), np.uint8)
        # Any UID/chat/Desktop pixel outside the two safe rectangles is bright red.
        frame[120:374, 164:418] = (20, 190, 20)
        frame[h*3//10:h*6//10, w*3//10:w*6//10] = (50, 130, 50)
        mini = VisionSnapshot(mode="overworld", window_found=True, viewport_screen_rect=(0, 0, w, h))
        big = replace(mini, mode="big_map", big_map_view=BigMapView(1, "", 1., 0., 0., 12, 0.3))
        with patch("ap_map_overlay.diagnostics.time.monotonic", side_effect=[10., 10.999, 11., 12.]), \
             patch("cv2.imencode", wraps=cv2.imencode) as encode:
            self.session.sample(mini, frame, frame[:524, :564])
            self.session.sample(big, frame, None)
            self.assertEqual([kind for kind, _ in self.session.crops], ["minimap"])
            self.session.sample(mini, frame, frame)
            self.session.sample(big, frame, None)
            encode.assert_not_called()
        self.assertEqual(len(self.session.crops), 2)
        self.assertFalse(list(self.session.directory.rglob("*.jpg")))
        with zipfile.ZipFile(diag.export_diagnostics_zip()) as z:
            meta = json.loads(z.read("crop_meta.json"))
            self.assertEqual([m["kind"] for m in meta], ["minimap", "bigmap"])
            for m, limit in zip(meta, [240, 480]):
                roi = cv2.imdecode(np.frombuffer(z.read(m["file"]), np.uint8), cv2.IMREAD_COLOR)
                self.assertEqual(roi.shape[:2], (m["height"], m["width"]))
                self.assertEqual(max(roi.shape[:2]), limit)
                self.assertLess(roi[:, :, 2].max(), 65)
        db.update_filters(debug_attach_crops=False)
        self.assertFalse(self.session.crops)
        with zipfile.ZipFile(diag.export_diagnostics_zip()) as z:
            self.assertFalse(any("crop" in name for name in z.namelist()))
            self.assertNotIn("fatal_native.log", z.namelist())

    def test_obscured_and_held_frames_skipped(self):
        self.database().update_filters(debug_attach_crops=True)
        snap = VisionSnapshot(mode="big_map", window_found=True, window_hwnd=42,
                              big_map_view=BigMapView(1, "", 1., 0., 0., 14, 0.2))
        dummy = np.zeros((270, 480), np.uint8)
        with patch.object(diag, "_unobscured", return_value=False) as visibility:
            self.session.sample(replace(snap, big_map_hold_frame=True), dummy, None)
            visibility.assert_not_called()
            self.session.sample(snap, dummy, None)
            visibility.assert_called_once()
        self.assertFalse(self.session.crops)

    def test_revoking_consent_during_export_discards_encoded_samples(self):
        db = self.database()
        db.update_filters(debug_attach_crops=True)
        self.session.crops.append(("minimap", np.zeros((90, 90), np.uint8)))
        original = cv2.imencode
        def revoke(*args):
            db.update_filters(debug_attach_crops=False)
            return original(*args)
        with patch("cv2.imencode", side_effect=revoke), zipfile.ZipFile(diag.export_diagnostics_zip()) as z:
            self.assertFalse(any("crop" in name for name in z.namelist()))
            self.assertFalse(json.loads(z.read("env_summary.json"))["attach_crops"])
        self.assertFalse(list(self.session.directory.glob("*.tmp")))

    def test_explorer_receives_single_quoted_zip_path(self):
        path = self.root / "带 空格" / "诊断日志.zip"
        with patch("subprocess.Popen") as launch, patch("os.startfile") as open_dir:
            diag.reveal_zip(path)
            self.assertTrue(launch.call_args.args[0].endswith(f' /select,"{path.resolve()}"'))
            diag.open_log_directory()
            open_dir.assert_called_once_with(str(self.session.directory))

    def test_transitions_once_across_165_identical_frames(self):
        engine = VisionEngine.__new__(VisionEngine)
        engine._reported = VisionSnapshot()
        engine.capture = type("Capture", (), {"client_rect": (5, 6, 2048, 1080)})()
        snap = VisionSnapshot(mode="big_map", window_found=True, window_title="PRIVATE_TITLE")
        engine._report_frame(snap)
        for i in range(165):
            engine._report_frame(replace(snap, frame_id=i))
        engine.capture.client_rect = (5, 6, 2560, 1440)
        engine._report_frame(replace(snap, mode="overworld", player_known=True, minimap_confidence=.8))
        engine._report_frame(VisionSnapshot())
        self.session.pending.join()
        s = (self.session.directory / diag.RUNTIME).read_text(encoding="utf-8")
        for event in ("窗口已绑定", "分辨率变化", "大地图显示", "大地图隐藏", "GPS 已定位", "窗口已丢失"):
            self.assertEqual(s.count(event), 1)
        self.assertNotIn("PRIVATE_TITLE", s)

    def test_desktop_buttons_tray_and_small_layouts(self):
        self.app = app = QApplication.instance() or QApplication([])
        db = self.database()
        gps = GpsNavigator(db, self.root / "state" / "gps.json")
        with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True):
            hub = ControlHubWindow(db, None, gps, web_port=49199)
        self.addCleanup(hub.deleteLater)
        self.addCleanup(hub.tray.hide)
        hub.select_tab(3)
        hub.show()
        app.processEvents()
        page = hub.pages.currentWidget()
        buttons = {b.text(): b for b in page.findChildren(QPushButton)}
        for w, h in [(940, 580), (860, 540)]:
            hub.resize(w, h)
            app.processEvents()
            self.assertEqual((hub.width(), hub.height()), (w, h))
            self.assertFalse(page.findChildren(QScrollArea))
            for widget in page.findChildren(QWidget):
                if not widget.isVisible():
                    continue
                self.assertTrue(widget.parentWidget().rect().contains(widget.geometry()))
                self.assertLess(widget.mapTo(page, widget.rect().topRight()).x(), PANEL_INSET+PANEL_WIDTH)
                if isinstance(widget, QLabel) and widget.wordWrap():
                    self.assertGreaterEqual(widget.height(), widget.heightForWidth(widget.width()))
            for a, b in [("访问 B 站主页", "导出诊断日志"), ("复制群号 535714492", "打开日志目录")]:
                self.assertEqual((buttons[a].x(), buttons[a].width()), (buttons[b].x(), buttons[b].width()))
            checks = [hub.switches[k] for k in ("debug_verbose_log", "debug_attach_crops")]
            self.assertEqual(checks[0].y(), checks[1].y())
            for c in checks:
                self.assertGreaterEqual(c.width(), c.sizeHint().width())
        for c in checks:
            self.assertFalse(c.isChecked())
            QTest.mouseClick(c, Qt.LeftButton, pos=c.rect().topLeft()+c.rect().center()/2)
        self.assertTrue(self.session.verbose and self.session.attach_crops)
        menu = {a.text(): a for a in hub.tray_menu.actions()}
        with patch.object(diag, "reveal_zip") as reveal, patch.object(diag, "open_log_directory") as open_dir:
            buttons["导出诊断日志"].click()
            self.assertIn("已导出", hub.export_btn.text())
            buttons["打开日志目录"].click()
            menu["导出诊断日志"].trigger()
            menu["打开日志目录"].trigger()
            self.assertEqual(open_dir.call_count, 2)
            self.assertEqual(reveal.call_count, 2)
            for call in reveal.call_args_list:
                with zipfile.ZipFile(call.args[0]) as z:
                    self.assertIn("env_summary.json", z.namelist())
                    self.assertNotIn(db.install_id.encode(), z.read("env_summary.json"))
        db.update_filters(debug_verbose_log=False, debug_attach_crops=False)
        hub.refresh()
        self.assertFalse(any(c.isChecked() for c in checks))
