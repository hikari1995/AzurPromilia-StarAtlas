"""Release checks use only temporary settings and a test-owned loopback Worker."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
import uuid
import zipfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QDesktopServices, QFontDatabase
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QAbstractButton, QLabel, QScrollArea, QWidget

from ap_map_overlay import app_meta, update_checker as updates
from ap_map_overlay.app_meta import APP_VERSION
from ap_map_overlay.control_hub_window import ControlHubWindow, PANEL_INSET, PANEL_WIDTH, ReleaseNotesDialog
from ap_map_overlay.database import MapDatabase
from ap_map_overlay.gps_router import GpsNavigator
from scripts.build_release import verify_isolation


class MockWorker(BaseHTTPRequestHandler):
    def do_GET(self):
        server = self.server
        server.calls.append((self.path, self.headers))
        server.received.set()
        server.release.wait(8)
        self.send_response(server.status)
        if server.status == 302:
            self.send_header("Location", "/redirected")
        self.end_headers()
        try:
            self.wfile.write(server.payload)
        except OSError:
            pass  # The timeout test deliberately closes the client socket.

    def log_message(self, *args):
        pass


class UpdateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        for font in ("msyh.ttc", "msyhbd.ttc"):
            QFontDatabase.addApplicationFont(str(Path(os.environ["WINDIR"]) / "Fonts" / font))

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="xingtu-check-")))
        self.state = self.root / "state" / "progress.json"
        self.db = MapDatabase(state_file=self.state)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), MockWorker)
        self.addCleanup(self.server.server_close)
        self.server.calls = []
        self.server.received = threading.Event()
        self.server.release = threading.Event()
        self.server.release.set()
        self.server.status = 200
        self.reply(APP_VERSION.lstrip("v"))
        self.port = self.server.server_port
        self.assertNotEqual(self.port, 18765)
        self.endpoint = f"http://127.0.0.1:{self.port}/v1/check"
        self.enterContext(patch.dict(os.environ, {"AP_UPDATE_CHECK_URL": self.endpoint,
                                                "AP_DISABLE_UPDATE_CHECK": "1", "no_proxy": "127.0.0.1"}))
        thread = threading.Thread(target=self.server.serve_forever, args=(.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.release.set)

    def reply(self, version, url="https://downloads.example.org/release", changelog=None):
        body = {"ok": True, "latest_version": version, "download_url": url}
        if changelog is not None:
            body["changelog"] = changelog
        self.server.payload = json.dumps(body, ensure_ascii=False).encode("utf-8")

    def window(self, **kwargs):
        gps = GpsNavigator(self.db, self.root / "gps.json")
        hub = ControlHubWindow(self.db, None, gps, web_port=self.port, tray_enabled=False, **kwargs)
        self.addCleanup(hub.deleteLater)
        self.addCleanup(hub.close)
        hub.show()
        hub.select_tab(6)
        self.app.processEvents()
        return hub

    def wait_for(self, condition, seconds=3):
        deadline = time.monotonic() + seconds
        while not condition() and time.monotonic() < deadline:
            QTest.qWait(20)
        self.assertTrue(condition())

    def test_semantic_versions(self):
        for latest, current in [("1.0.1", "1.0.0"), ("v1.10.0", "1.2.0"), ("1.0.0", "v1.0.0-rc.9"),
                                ("1.0.0-rc.10", "1.0.0-rc.2"), ("1.0.0-alpha.1", "1.0.0-alpha")]:
            self.assertTrue(updates.is_newer_version(latest, current))
            self.assertFalse(updates.is_newer_version(current, latest))
        for latest in ["v1.0.0", "1.0.0+build.23", "", "01.2.3", "1.0.0-01", "1.2", None]:
            self.assertFalse(updates.is_newer_version(latest, "1.0.0"))
        self.assertFalse(updates.is_newer_version("1.0.1", "bad"))

    def test_random_id_migration_persistence_and_reset(self):
        identity = self.db.install_id
        self.assertRegex(identity, r"^[a-f0-9]{32}$")
        self.assertEqual(uuid.UUID(hex=identity).version, 4)
        self.assertEqual(json.loads(self.state.read_text("utf-8"))["install_id"], identity)
        self.assertTrue(self.db.auto_check_update)
        self.assertNotIn("install_id", self.db.get_filter_state())
        self.db.update_filters(auto_check_update=False)
        reload = MapDatabase(state_file=self.state)
        self.assertEqual(reload.install_id, identity)
        self.assertFalse(reload.auto_check_update)
        legacy = self.root / "legacy.json"
        legacy.write_text('{"hide_done":true,"auto_check_update":false,"extra":{"old":1}}', encoding="utf-8")
        migrated = MapDatabase(state_file=legacy)
        self.assertTrue(migrated.hide_done)
        self.assertFalse(migrated.auto_check_update)
        self.assertEqual(json.loads(legacy.read_bytes())["extra"], {"old": 1})
        self.assertNotEqual(migrated.install_id, identity)
        self.assertEqual(MapDatabase(state_file=legacy).install_id, migrated.install_id)

    def test_worker_request_and_daemon_callback(self):
        self.reply("1.10.0")
        done = threading.Event()
        received = []

        def callback(result):
            received.append((result, threading.current_thread().daemon))
            done.set()

        updates.start_check(self.db, callback)
        self.assertTrue(done.wait(3))
        self.assertEqual(received, [(updates.UpdateResult("available", "v1.10.0", "https://downloads.example.org/release"), True)])
        (path, headers), = self.server.calls
        self.assertEqual(urlsplit(path).path, "/v1/check")
        self.assertEqual(parse_qs(urlsplit(path).query), {"v": [APP_VERSION], "cid": [self.db.install_id]})
        self.assertEqual(headers["User-Agent"], f"XingtuDesktop/{APP_VERSION.lstrip('v')}")
        self.assertFalse({"cookie", "referer", "authorization"}.intersection(k.lower() for k in headers))

    def test_current_and_older_release(self):
        for version in [APP_VERSION, "0.9.9", f"{APP_VERSION}-rc.1"]:
            self.reply(version)
            self.assertEqual(updates.check_for_update(self.db), updates.UpdateResult("current", APP_VERSION))

    def test_invalid_responses_and_redirect_issue_one_anonymous_log_each(self):
        for status, data in [(503, b""), (204, b""), (302, b""), (200, b"{"), (200, b"[]"),
                             (200, b'{"latest_version":"broken"}'), (200, b'{"ok":false}'),
                             (200, b'{"latest_version":"2.0.0","download_url":"file:///test"}'),
                             (200, b"x" * 65537)]:
            with self.subTest(status=status, sample=data[:35]):
                self.server.status, self.server.payload = status, data
                before = len(self.server.calls)
                with self.assertLogs(updates.log, "INFO") as logs:
                    self.assertEqual(updates.check_for_update(self.db).status, "failed")
                self.assertEqual(len(logs.output), 1)
                self.assertNotIn(self.db.install_id, logs.output[0])
                self.assertEqual(len(self.server.calls), before + 1)

    def test_background_disabled_and_opt_out_cancel_delayed_or_manual_check(self):
        hub = self.window()
        self.assertFalse(hub.startup_check.isActive())
        self.assertEqual(updates.check_for_update(self.db, automatic=True).status, "disabled")
        os.environ["AP_DISABLE_UPDATE_CHECK"] = "0"
        hub = self.window()
        self.assertTrue(hub.startup_check.isActive())
        hub.switches["auto_check_update"].click()
        self.assertFalse(hub.startup_check.isActive())
        hub.update_btn.click()
        self.assertEqual(hub.update_feedback.text(), "更新检查已关闭")
        self.assertEqual(updates.check_for_update(self.db).status, "disabled")
        QTest.qWait(3100)
        self.assertEqual(self.server.calls, [])

    def test_startup_one_request_after_three_seconds_and_quiet_on_failure(self):
        os.environ["AP_DISABLE_UPDATE_CHECK"] = "0"
        self.server.status = 503
        hub = self.window()
        self.assertEqual(hub.startup_check.interval(), 3000)
        QTest.qWait(1400)
        self.assertEqual(self.server.calls, [])
        self.wait_for(lambda: self.server.received.is_set() and not hub.update_busy, 3)
        self.assertFalse(hub.startup_check.isActive())
        self.assertEqual(len(self.server.calls), 1)
        self.assertEqual(hub.update_feedback.text(), "")
        self.assertEqual(hub.update_btn.text(), "检查更新")
        self.assertTrue(hub.update_chip.isHidden())

    def test_headless_startup_respects_disable_and_dispatches_once(self):
        self.assertIsNone(updates.schedule_headless_check(self.db))
        os.environ["AP_DISABLE_UPDATE_CHECK"] = "0"
        timer = updates.schedule_headless_check(self.db)
        self.addCleanup(timer.cancel)
        self.assertEqual(timer.interval, 3.0)
        self.assertTrue(timer.daemon)
        timer.join(5)
        self.assertFalse(timer.is_alive())
        self.assertEqual(len(self.server.calls), 1)
        self.db.update_filters(auto_check_update=False)
        self.assertIsNone(updates.schedule_headless_check(self.db))

    def test_manual_current_timeout_and_unreachable_keep_ui_responsive(self):
        hub = self.window()
        hub.update_btn.click()
        self.wait_for(lambda: not hub.update_busy)
        self.assertEqual(hub.update_feedback.text(), f"已是最新版本 {APP_VERSION}")
        self.server.received.clear()
        self.server.release.clear()
        start = time.monotonic()
        hub.update_btn.click()
        hub.update_btn.click()
        hub.select_tab(1)
        self.assertEqual(hub.pages.currentIndex(), 1)
        self.assertTrue(self.server.received.wait(1))
        self.assertTrue(hub.update_busy)
        self.wait_for(lambda: not hub.update_busy, 6)
        self.assertGreaterEqual(time.monotonic() - start, 3.8)
        self.assertEqual(hub.update_feedback.text(), "检查失败，请稍后重试")
        self.assertEqual(len(self.server.calls), 2)
        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))
            os.environ["AP_UPDATE_CHECK_URL"] = f"http://127.0.0.1:{unused.getsockname()[1]}/v1/check"
            self.assertEqual(updates.check_for_update(self.db).status, "failed")

    def test_available_highlights_links_and_layout_at_both_sizes(self):
        os.environ["AP_DISABLE_UPDATE_CHECK"] = "0"
        self.reply("1.10.0", changelog="• 新增 <b>星图</b> 测试说明\r\n• 修复切屏问题")
        hub = self.window()
        self.wait_for(lambda: bool(hub.download_url), 5)
        self.assertEqual(hub.update_btn.text(), "发现新版 v1.10.0")
        self.assertEqual(hub.update_btn.objectName(), "release")
        with patch.object(QDesktopServices, "openUrl", return_value=True) as opened:
            for size in [(1000, 660), (920, 600)]:
                hub.resize(*size)
                for page_index, target in [(6, hub.update_btn), (0, hub.update_chip)]:
                    hub.select_tab(page_index)
                    self.app.processEvents()
                    page = hub.pages.currentWidget()
                    self.assertFalse(page.findChildren(QScrollArea))
                    self.assertTrue(target.isVisible())
                    for widget in page.findChildren(QWidget):
                        if not widget.isVisible():
                            continue
                        self.assertTrue(widget.parentWidget().rect().contains(widget.geometry()))
                        self.assertLess(widget.mapTo(page, widget.rect().topRight()).x(), PANEL_INSET + PANEL_WIDTH)
                        if isinstance(widget, QLabel) and widget.wordWrap():
                            self.assertGreaterEqual(widget.height(), widget.heightForWidth(widget.width()))
                        elif isinstance(widget, (QLabel, QAbstractButton)):
                            self.assertGreaterEqual(widget.width(), widget.sizeHint().width(), widget.text())
                    bg = target.grab().toImage().pixelColor(6, target.height() // 2)
                    self.assertGreater(bg.red(), bg.blue())
                    before_calls = opened.call_count
                    target.click()
                    self.app.processEvents()
                    # Clicking "发现新版" opens the announcement dialog instead of jumping directly.
                    self.assertEqual(opened.call_count, before_calls)
                    dlg = hub.release_dialog
                    self.assertIsInstance(dlg, ReleaseNotesDialog)
                    self.assertEqual(dlg.mode, "update_available")
                    self.assertTrue(dlg.isVisible())
                    self.assertIn("v1.10.0", dlg.title_label.text())
                    self.assertEqual(dlg.content_edit.toPlainText(), "• 新增 <b>星图</b> 测试说明\n• 修复切屏问题")
                    dlg.close_btn.click()
                    self.app.processEvents()
                    self.assertEqual(opened.call_count, before_calls)
                    self.assertIsNone(hub.release_dialog)
                    target.click()
                    self.app.processEvents()
                    dlg = hub.release_dialog
                    dlg.download_btn.click()
                    self.app.processEvents()
                    self.assertEqual(opened.call_count, before_calls + 1)
                    self.assertEqual(opened.call_args.args[0].toString(), hub.download_url)
                    self.assertIsNone(hub.release_dialog)
        self.assertEqual(len(self.server.calls), 1)

    def test_changelog_parsing_sanitization_and_truncation(self):
        self.reply("1.10.0")
        res_missing = updates.check_for_update(self.db)
        self.assertEqual((res_missing.status, res_missing.changelog), ("available", ""))

        for bad in (None, 123, ["a"], {"text": "x"}):
            self.reply("1.10.0", changelog=bad)
            res_bad = updates.check_for_update(self.db)
            self.assertEqual((res_bad.status, res_bad.changelog), ("available", ""))

        self.reply("1.10.0", changelog="  第一行\r\n第二行\x00\x07\t含制表符  ")
        res_clean = updates.check_for_update(self.db)
        self.assertEqual(res_clean.changelog, "第一行\n第二行\t含制表符")

        long_text = "更新条目" * 1000
        self.reply("1.10.0", changelog=long_text)
        res_long = updates.check_for_update(self.db)
        self.assertEqual(len(res_long.changelog), updates._MAX_CHANGELOG_CHARS)
        self.assertTrue(res_long.changelog.endswith("…"))

        # Empty server changelog falls back to a concise prompt in the dialog.
        hub = self.window()
        hub.update_results.put(res_missing)
        hub.show_update_result()
        hub.open_update()
        self.app.processEvents()
        self.assertIsNotNone(hub.release_dialog)
        self.assertIn("前往下载", hub.release_dialog.content_edit.toPlainText())
        hub.release_dialog.close_btn.click()

    def test_last_seen_version_persistence_and_profile_isolation(self):
        db = self.db
        self.assertEqual(db.last_seen_version, "")
        self.assertTrue(db.should_show_release_notes(APP_VERSION))
        self.assertNotIn("last_seen_version", db.get_filter_state())

        self.assertTrue(db.mark_release_notes_seen(APP_VERSION))
        self.assertFalse(db.mark_release_notes_seen(APP_VERSION))
        self.assertFalse(db.should_show_release_notes(APP_VERSION))
        self.assertEqual(json.loads(self.state.read_text("utf-8"))["last_seen_version"], APP_VERSION)
        self.assertEqual(MapDatabase(state_file=self.state).last_seen_version, APP_VERSION)

        # Multi-profile create/switch/rename/delete & export/import never drop or export last_seen_version.
        default_id = db.active_profile_id
        alt_id = db.create_profile("小号")
        self.assertEqual(db.last_seen_version, APP_VERSION)
        self.assertEqual(json.loads(self.state.read_text("utf-8"))["last_seen_version"], APP_VERSION)

        export_path = self.root / "profile_export.json"
        db.export_profile_bundle(export_path)
        exported = json.loads(export_path.read_text("utf-8"))
        self.assertNotIn("last_seen_version", exported)
        self.assertNotIn("last_seen_version", exported["settings"])
        self.assertNotIn("last_seen_version", exported["progress"])

        db.switch_profile(default_id)
        self.assertEqual(db.last_seen_version, APP_VERSION)
        db.rename_profile(alt_id, "小号二")
        imported_id = db.import_profile_bundle(export_path, as_new_profile=True)
        self.assertEqual(db.last_seen_version, APP_VERSION)
        self.assertEqual(json.loads(self.state.read_text("utf-8"))["last_seen_version"], APP_VERSION)
        db.delete_profile(imported_id)
        db.delete_profile(alt_id)
        self.assertEqual(MapDatabase(state_file=self.state).last_seen_version, APP_VERSION)

    def test_release_notes_button_and_startup_popup_once(self):
        versions = [entry["version"] for entry in app_meta.RELEASE_NOTES]
        self.assertEqual(versions[:2], ["v1.2.0", "v1.1.1"])

        # Automated offscreen test mode does not auto-popup by default.
        hub_default = self.window()
        self.assertFalse(hub_default.startup_notes_timer.isActive())
        self.assertIsNone(hub_default.release_dialog)

        # Explicitly enabling startup popup displays once (non-blocking) and persists last_seen_version.
        hub1 = self.window(show_startup_notes=True)
        self.assertTrue(hub1.startup_notes_timer.isActive())
        hub1.startup_notes_timer.setInterval(20)
        hub1.startup_notes_timer.start()
        self.wait_for(lambda: hub1.release_dialog is not None and hub1.release_dialog.isVisible(), 2)
        dlg = hub1.release_dialog
        self.assertEqual(dlg.mode, "whats_new")
        self.assertIn(APP_VERSION, dlg.title_label.text())
        self.assertIn("Win11", dlg.content_edit.toPlainText())
        self.assertEqual(self.db.last_seen_version, "")
        dlg.close_btn.click()
        self.app.processEvents()
        self.assertEqual(self.db.last_seen_version, APP_VERSION)
        self.assertEqual(json.loads(self.state.read_text("utf-8"))["last_seen_version"], APP_VERSION)

        # Second launch on the same version does not schedule or show the startup popup again.
        hub2 = self.window(show_startup_notes=True)
        self.assertFalse(hub2.startup_notes_timer.isActive())
        QTest.qWait(80)
        self.assertIsNone(hub2.release_dialog)

        # Clicking "更新日志" in About tab opens full history anytime.
        hub2.changelog_btn.click()
        self.app.processEvents()
        history = hub2.release_dialog
        self.assertIsInstance(history, ReleaseNotesDialog)
        self.assertEqual(history.mode, "history")
        text = history.content_edit.toPlainText()
        self.assertIn("v1.2.0", text)
        self.assertIn("v1.1.1", text)
        self.assertIn("v1.1.0", text)
        self.assertIn("v1.0.1", text)
        history.reject()
        self.app.processEvents()
        self.assertIsNone(hub2.release_dialog)

        # Dismissing via Esc/reject also marks version seen.
        fresh_state = self.root / "state" / "fresh.json"
        fresh_db = MapDatabase(state_file=fresh_state)
        gps = GpsNavigator(fresh_db, self.root / "fresh_gps.json")
        hub3 = ControlHubWindow(fresh_db, None, gps, web_port=self.port, tray_enabled=False, show_startup_notes=True)
        self.addCleanup(hub3.deleteLater)
        self.addCleanup(hub3.close)
        hub3.show()
        hub3.startup_notes_timer.setInterval(20)
        hub3.startup_notes_timer.start()
        self.wait_for(lambda: hub3.release_dialog is not None and hub3.release_dialog.isVisible(), 2)
        hub3.release_dialog.reject()
        self.app.processEvents()
        self.assertEqual(fresh_db.last_seen_version, APP_VERSION)

    def test_late_result_after_opt_out_is_discarded(self):
        hub = self.window()
        self.reply("2.0.0")
        self.server.release.clear()
        hub.update_btn.click()
        self.assertTrue(self.server.received.wait(2))
        hub.switches["auto_check_update"].click()
        self.server.release.set()
        QTest.qWait(400)
        self.assertEqual(hub.download_url, "")
        self.assertEqual(hub.update_btn.text(), "检查更新")
        self.assertTrue(hub.update_banner.isHidden())

    def test_desktop_banner_and_web_live_update_sharing(self):
        from fastapi.testclient import TestClient
        from ap_map_overlay.vision_engine import VisionSnapshot
        from ap_map_overlay.web_server import create_web_app
        from types import SimpleNamespace

        os.environ["AP_DISABLE_UPDATE_CHECK"] = "0"
        self.reply("9.9.0", changelog="• 第一条醒目新功能\n• 第二条修复")
        eng = SimpleNamespace(get_snapshot=VisionSnapshot, gps=GpsNavigator(self.db, self.root / "g_web.json"))
        client = TestClient(create_web_app(self.db, eng, gps=eng.gps))
        self.assertIsNone(client.get("/api/live").json()["update_available"])

        hub = self.window()
        self.wait_for(lambda: bool(hub.download_url), 5)
        self.assertTrue(hub.update_banner.isVisible())
        self.assertIn("v9.9.0", hub.banner_title.text())
        self.assertIn("第一条醒目新功能", hub.banner_summary.text())
        self.assertIn("新版", hub.nav[6].text())

        live_upd = client.get("/api/live").json()["update_available"]
        self.assertEqual(live_upd["version"], "v9.9.0")
        self.assertIn("第一条醒目新功能", live_upd["changelog"])

        # Dismissing banner hides only the banner while keeping top chip & web notice active.
        hub.banner_dismiss_btn.click()
        self.app.processEvents()
        self.assertTrue(hub.update_banner.isHidden())
        self.assertTrue(hub.update_chip.isVisible())

        # Opting out clears both desktop indicators and shared web update cache immediately.
        hub.switches["auto_check_update"].click()
        self.app.processEvents()
        self.assertTrue(hub.update_chip.isHidden())
        self.assertEqual(hub.nav[6].text(), "关于")
        self.assertIsNone(client.get("/api/live").json()["update_available"])
        self.assertEqual(client.post("/api/update/check").json()["status"], "disabled")

    def test_private_release_paths_and_encoded_markers(self):
        for name in ("ops_cloudflare", "state", "logs", "design_reference", "ADMIN_KEY.txt", "private_secret_test"):
            with tempfile.TemporaryDirectory(dir=self.root) as dest:
                (Path(dest) / name).mkdir()
                with self.assertRaisesRegex(ValueError, "私密路径"):
                    verify_isolation(Path(dest))
        for enc in ("ascii", "utf-16-le", "utf-16-be"):
            with tempfile.TemporaryDirectory(dir=self.root) as dest:
                with zipfile.ZipFile(Path(dest) / "example.zip", "w", zipfile.ZIP_DEFLATED) as archive:
                    archive.writestr("example.bin", "private_secret_test".encode(enc))
                with self.assertRaisesRegex(ValueError, "私密标记"):
                    verify_isolation(Path(dest))
