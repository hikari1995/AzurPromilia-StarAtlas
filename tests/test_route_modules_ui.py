"""Cross-module smoke tests on temporary saves and a private loopback web map."""
from itertools import product
import os
from pathlib import Path
import shutil
import socket
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest

from fastapi.testclient import TestClient
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ap_map_overlay.database import MapDatabase
from ap_map_overlay.feature_modules import override_modules
from ap_map_overlay.gps_router import GpsNavigator
from ap_map_overlay.vision_engine import VisionSnapshot
from ap_map_overlay.web_server import create_web_app


FLAGS = ("route_reverse", "route_editing", "route_segments")


class RouteIntegrationTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="route-integration-")))
        self.db = MapDatabase(state_file=root / "progress.json")
        self.db.update_filters(active_groups=[])
        self.gps = GpsNavigator(self.db, root / "gps.json")
        engine = SimpleNamespace(gps=self.gps, get_snapshot=VisionSnapshot, push_toast=lambda *a, **kw: None)
        self.app = create_web_app(self.db, engine, gps=self.gps)

    def test_api_switch_matrix(self):
        client = self.enterContext(TestClient(self.app))
        for values in product((False, True), repeat=3):
            flags = dict(zip(FLAGS, values))
            with self.subTest(flags=flags), override_modules(**flags):
                self.gps.clear()
                self.gps.add_waypoint_world(100000, 1, 1)
                self.gps.add_waypoint_world(100000, 2, 2)
                boot = client.get("/api/bootstrap").json()["feature_modules"]
                self.assertEqual({k: boot[k] for k in FLAGS}, flags)
                for key, action, payload in zip(FLAGS, ("reverse", "rename", "segment/break"),
                                                ({}, {"name": "测试线"}, {})):
                    before = self.gps.get_snapshot()
                    result = client.post("/api/gps/" + action, json=payload)
                    self.assertEqual(result.status_code, 200 if flags[key] else 404)
                    if not flags[key]:
                        self.assertIs(self.gps.get_snapshot(), before)
                self.gps.add_waypoint_world(100000, 3, 3)
                s = self.gps.get_snapshot()
                self.assertEqual(s.waypoints[0].wx, 2 if flags["route_reverse"] else 1)
                self.assertEqual(s.waypoints[-1].segment_id, int(flags["route_segments"]))
                if flags["route_editing"]:
                    self.assertEqual(s.route_name, "测试线")

    def serve(self):
        listener = self.enterContext(socket.socket())
        listener.bind(("127.0.0.1", int(os.environ.get("AGENT_DESK_PORT") or 0)))
        listener.listen()
        server = uvicorn.Server(uvicorn.Config(self.app, log_level="error", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(setattr, server, "should_exit", True)
        deadline = time.monotonic() + 8
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(server.started)
        return f"http://127.0.0.1:{listener.getsockname()[1]}"

    def test_browser_gestures_breaks_pixels_and_offline_controls(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("网页交互验证需要 Playwright 和 Chromium")
        pw = self.enterContext(sync_playwright())
        candidates = [shutil.which("chromium"), shutil.which("google-chrome"), pw.chromium.executable_path]
        for root in ("ProgramFiles", "ProgramFiles(x86)"):
            if os.environ.get(root):
                candidates.extend(Path(os.environ[root]) / rel for rel in (
                    "Google/Chrome/Application/chrome.exe", "Microsoft/Edge/Application/msedge.exe"))
        binary = next((str(p) for p in candidates if p and Path(p).is_file()), None)
        if not binary:
            self.skipTest("本机没有 Chromium 或 Edge")
        url = self.serve()
        browser = pw.chromium.launch(executable_path=binary, headless=True)
        self.addCleanup(browser.close)
        page = browser.new_page(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
        page.set_default_timeout(8000)
        errors, requests = [], []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.on("request", lambda req: requests.append(req.url))
        # Read the actual coverage layer before it is blended with progressively
        # loaded terrain. A thumbnail -> HD replacement must not affect this test.
        page.add_init_script("""
            const draw = CanvasRenderingContext2D.prototype.drawImage;
            CanvasRenderingContext2D.prototype.drawImage = function(source, ...args) {
              if (this.canvas.id === "mapCanvas" && source instanceof HTMLCanvasElement &&
                  source.width === this.canvas.width && this.globalAlpha > .4) {
                const layer = source.getContext("2d");
                window.coverage = [750, 910, 1030].map(x => layer.getImageData(x, 420, 1, 1).data[3]);
              }
              return draw.call(this, source, ...args);
            };
        """)

        def open_routes():
            page.goto(url)
            page.wait_for_function("document.getElementById('btnFitMap').onclick !== null")
            page.click("#tabRoutes")

        def action(name, perform):
            with page.expect_response(url + "/api/gps/" + name) as event:
                perform()
            result = event.value
            self.assertEqual(result.status, 200, name)
            page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
            if name == "editing":
                return None
            return result.json().get("gps")

        def add(x, y):
            return action("add", lambda: page.mouse.click(x, y))

        def pixel(x, y):
            return page.eval_on_selector("#mapCanvas", "(el, xy) => Array.from(el.getContext('2d').getImageData(...xy, 1, 1).data)", [x, y])

        def alt(x, y):
            page.keyboard.down("Alt")
            page.mouse.click(x, y)
            page.keyboard.up("Alt")

        open_routes()
        self.assertTrue(page.is_disabled("#btnGpsReverse"))
        action("editing", lambda: page.click("#btnGpsDrawSide"))
        self.assertTrue(self.gps.editing_mode)
        add(700, 420)
        self.assertTrue(page.is_disabled("#btnGpsReverse"))
        original = add(840, 420)
        self.assertTrue(page.is_enabled("#btnGpsReverse"))
        inserted = action("waypoint/insert", lambda: alt(770, 420))
        self.assertEqual(inserted["total_count"], 3)
        page.mouse.move(770, 420)
        page.mouse.down()
        page.mouse.move(770, 475, steps=4)
        moved = action("waypoint/move", page.mouse.up)
        self.assertEqual(moved["waypoints"][1]["uid"], inserted["waypoints"][1]["uid"])
        self.assertGreater(moved["waypoints"][1]["npy"], inserted["waypoints"][1]["npy"])
        deleted = action("waypoint/delete", lambda: page.mouse.click(770, 475, button="right"))
        self.assertEqual(deleted["waypoints"], original["waypoints"])
        add(900, 530)
        undone = action("undo", lambda: page.mouse.click(990, 540, button="right"))
        self.assertEqual(undone["waypoints"], original["waypoints"])
        action("segment/break", lambda: page.click("#btnGpsBreak"))
        add(980, 420)
        line = add(1110, 420)
        self.assertEqual([s["count"] for s in line["segments"]], [2, 2])
        self.assertEqual(page.locator("#gpsRouteSegments button").count(), 2)
        alt(910, 420)
        page.get_by_text("未插入", exact=False).first.wait_for()
        self.assertEqual(len(self.gps.get_snapshot().waypoints), 4)
        action("editing", lambda: page.click("#btnFinishDraw"))
        self.assertFalse(self.gps.editing_mode)
        left, gap, right = page.evaluate("window.coverage")
        self.assertGreater(min(left, right), 0)
        self.assertEqual(gap, 0)
        self.assertNotEqual(pixel(750, 420), pixel(1030, 420))
        selected = action("segment/select", lambda: page.locator("#gpsRouteSegments button").last.click())
        self.assertEqual(selected["active_idx"], 2)
        page.once("dialog", lambda dialog: dialog.accept("河岸往返"))
        action("rename", lambda: page.click("#btnGpsRename"))
        self.assertIn("河岸往返", page.locator("#gpsRouteSelect").inner_text())
        reversed_route = action("reverse", lambda: page.click("#btnGpsReverse"))
        self.assertEqual(reversed_route["active_idx"], 0)
        self.assertEqual(reversed_route["waypoints"][0]["uid"], line["waypoints"][-1]["uid"])
        for disabled in FLAGS:
            with override_modules(**{disabled: False}):
                open_routes()
                page.click("#btnGpsDrawSide")
                for key, button in zip(FLAGS, ("#btnGpsReverse", "#btnGpsRename", "#btnGpsBreak")):
                    self.assertEqual(page.is_visible(button), key != disabled)
                self.assertEqual(page.is_visible("#gpsRouteSegments"), disabled != "route_segments")
                if disabled == "route_editing":
                    self.assertFalse(self.gps.editing_mode)
                else:
                    action("editing", lambda: page.click("#btnFinishDraw"))
        self.assertFalse([s for s in requests if not s.startswith(url + "/") or "/api/workshop/" in s])
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
