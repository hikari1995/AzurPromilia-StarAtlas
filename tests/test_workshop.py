"""Route workshop acceptance against a loopback Worker and temporary account/GPS saves."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen

import uvicorn
from fastapi.responses import HTMLResponse

from ap_map_overlay import workshop_client as ws
from ap_map_overlay.database import MapDatabase
from ap_map_overlay.gps_router import GpsNavigator
from ap_map_overlay.vision_engine import VisionSnapshot
from ap_map_overlay.web_server import create_web_app
from scripts.build_release import workshop_hook


ROOT = Path(__file__).resolve().parents[1]
BAD_TEXT = ["h t t p s ：／／ 示例", "ｗｗｗ．跳转", "来这儿。 c o m", "abc｡gg", "a . i c u", "短链 t.ly",
            "QQ", "群 号", "１２３ ４５６７８", "微 信", "V信", "Ｖ Ｘ", "频道", "Discord", "T G", "淘宝", "闲鱼",
            "代练", "收 费", "加群", "私聊", "赌 博", "色情", "F u C k", "p\u200born"]


class Worker(BaseHTTPRequestHandler):
    """The wire contract here is independent of the client implementation."""

    def log_message(self, *args):
        pass

    def reply(self, status, **data):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def page(self, cid):
        day = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
        used = self.server.usage[day, cid]
        return dict(day=day, daily_limit=20, used=used, remaining=max(0, 20-used))

    def dispatch(self):
        path, query = urlsplit(self.path).path, parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        query = {k: v[0] for k, v in query.items()}
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"]))) if self.headers.get("Content-Length", "0") != "0" else {}
        self.server.calls.append((self.command, path, query, body))
        routes = self.server.routes
        if path == "/v1/workshop/quota" and self.command == "GET":
            return self.reply(200, ok=True, **self.page(query["cid"]))
        if path == "/v1/workshop/routes":
            if self.command == "POST":
                if set(body) != {"cid", "title", "author", "summary", "area_id", "tags", "stops"}:
                    return self.reply(400, ok=False, code="invalid_payload", error="字段不符")
                quota = self.page(body["cid"])
                if not quota["remaining"]:
                    return self.reply(429, ok=False, code="daily_limit", error="今日额度已用尽")
                self.server.usage[quota["day"], body["cid"]] += 1
                identifier = str(len(routes) + 1)
                route = {k: v for k, v in body.items() if k != "cid"}
                route.update(id=identifier, downloads=0, created_at="2026-12-10T00:00:00Z",
                             area_name=self.server.areas[body["area_id"]].name, stop_count=len(body["stops"]))
                routes[identifier] = route
                return self.reply(201, ok=True, route=route, quota=self.page(body["cid"]))
            if self.command == "GET":
                if self.server.fail_list_once:
                    self.server.fail_list_once = False
                    return self.reply(503, ok=False, code="unavailable", error="暂时离线")
                items = [r for r in routes.values() if query["area"] in ("all", str(r["area_id"]))
                         and (query["tag"] == "all" or query["tag"] in r["tags"])
                         and query["q"] in " ".join([r["title"], r["author"], r["summary"]])]
                key = (lambda r: r["downloads"]) if query["sort"] == "popular" else (lambda r: int(r["id"]))
                items.sort(key=key, reverse=True)
                page, limit = int(query["page"]), int(query["limit"])
                rows = [{k: v for k, v in r.items() if k != "stops"} for r in items[(page-1)*limit:page*limit]]
                return self.reply(200, ok=True, items=rows, total=len(items), has_more=page*limit < len(items),
                                  page=page, limit=limit)
        parts = path.strip("/").split("/")
        if len(parts) >= 4 and parts[1:3] == ["workshop", "routes"] and parts[3] in routes:
            route = routes[parts[3]]
            if parts[0] == "v1" and self.command == "GET" and len(parts) == 4:
                return self.reply(200, ok=True, route=route)
            if parts[0] == "v1" and self.command == "POST" and parts[4:] == ["download"]:
                route["downloads"] += 1
                self.server.on_download()
                return self.reply(200, ok=True, downloads=route["downloads"], route=route)
            if parts[0] == "api" and self.command == "DELETE" and len(parts) == 4:
                if self.headers.get("X-Admin-Key") != self.server.key:
                    return self.reply(403, ok=False, code="denied", error="未授权")
                del routes[parts[3]]
                return self.reply(200, ok=True)
        self.reply(404, ok=False, code="not_found", error="找不到路线")

    do_GET = do_POST = do_DELETE = dispatch


def http(base, path, body=None, headers=None):
    request = Request(base + path, data=json.dumps(body).encode() if body is not None else None,
                      headers={"Content-Type": "application/json", **(headers or {})})
    try:
        response = urlopen(request, timeout=8)
    except HTTPError as error:
        response = error
    with response:
        raw = response.read()
        result = json.loads(raw) if response.headers.get_content_type() == "application/json" else raw.decode()
        return response.status, result, response.headers


class WorkshopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix="xingtu-workshop-")))
        cls.db = MapDatabase(state_file=cls.temp / "progress.json")
        cls.gps = GpsNavigator(cls.db, cls.temp / "gps.json")
        cls.worker = cls.enterClassContext(ThreadingHTTPServer(("127.0.0.1", 0), Worker))
        cls.worker.areas = cls.db.areas
        cls.worker.key = secrets.token_urlsafe()
        cls.remote = "http://127.0.0.1:" + str(cls.worker.server_port)
        threading.Thread(target=cls.worker.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.worker.shutdown)
        cls.enterClassContext(patch.dict(os.environ, {"AP_WORKSHOP_API_URL": cls.remote, "AP_DISABLE_WORKSHOP": "0"}))
        engine = SimpleNamespace(get_snapshot=VisionSnapshot, gps=cls.gps, push_toast=lambda *args, **kwargs: None)
        app = create_web_app(cls.db, engine, gps=cls.gps)
        cls.probe_done = threading.Event()
        cls.probe_result = {}

        @app.get("/_browser_probe")
        def probe(detect: bool = False):
            if detect:
                return HTMLResponse('<iframe id="atlas" src="/" style="border:0;width:1200px;height:760px"></iframe>'
                                    '<script>' + DETECT_PROBE + '</script>')
            html = (ROOT / "ap_map_overlay/static/index.html").read_text(encoding="utf-8")
            script = BROWSER_PROBE.replace("__BAD_TEXT__", json.dumps(BAD_TEXT, ensure_ascii=False))
            return HTMLResponse(html.replace("</body>", "<script>" + script + "</script></body>"))

        @app.post("/_probe_result")
        def receive(result: dict):
            cls.probe_result.update(result)
            cls.probe_done.set()
            return {"ok": True}

        listener = cls.enterClassContext(socket.socket())
        listener.bind(("127.0.0.1", int(os.environ.get("AGENT_DESK_PORT") or 0)))
        listener.listen()
        cls.local = "http://127.0.0.1:" + str(listener.getsockname()[1])
        cls.server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        thread = threading.Thread(target=cls.server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        cls.addClassCleanup(thread.join, 6)
        cls.addClassCleanup(setattr, cls.server, "should_exit", True)
        deadline = time.monotonic() + 8
        while not cls.server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(.02)
        if not cls.server.started:
            raise RuntimeError("本地星图测试服务未启动")

    def setUp(self):
        self.worker.calls, self.worker.routes, self.worker.usage = [], {}, Counter()
        self.worker.on_download = lambda: None
        self.worker.fail_list_once = False
        self.payload = self.route()

    @classmethod
    def route(cls, aid=100000):
        points = cls.db.routes_by_area[aid][-1]["strokes"][0]["points_native"][:3]
        return dict(title="河谷巡游", author="星际旅人", summary="沿河采集，第三站折返。", area_id=aid,
                    tags=["采集", "扫图"], stops=[{"x": x, "y": y} for x, y in points])

    def api(self, path, body=None, status=200, headers=None):
        actual, data, _ = http(self.local, "/api/workshop/" + path, body, headers)
        self.assertEqual(actual, status, data)
        return data

    def test_bootstrap_matches_outdoor_minimap_geometry_in_each_area(self):
        status, boot, _ = http(self.local, "/api/bootstrap")
        self.assertEqual(status, 200)
        self.assertEqual(boot["minimap_detect_radius_m"], 49.3)
        self.assertEqual(boot["lane_half_width_m"], 20.0)
        self.assertEqual({a["area_id"] for a in boot["areas"]}, {100000, 101000, 200000})
        nav = GpsNavigator(self.db, self.temp / "detect-geometry.json")
        for area in boot["areas"]:
            aid = area["area_id"]
            with self.subTest(area=aid):
                self.assertEqual(area["scale_px_per_m"], self.db.areas[aid].projection.scale)
                nav.start_new_route()
                nav.add_waypoint_world(aid, 100, 0)
                hud = nav.compute_minimap_overlay(aid, 0, 0, 1920, 1080)
                hud_px_per_m = math.hypot(hud["tx_raw"], hud["ty_raw"]) / 100
                self.assertAlmostEqual(hud["r_clip"] / hud_px_per_m, boot["minimap_detect_radius_m"])
                self.assertAlmostEqual(hud["lane_half_width_px"] / hud_px_per_m, boot["lane_half_width_m"])

    def test_offline_home_and_cache_headers(self):
        for path in ("/", "/api/bootstrap", "/api/live", "/api/gps/new"):
            status, data, headers = http(self.local, path, {} if path.endswith("/new") else None)
            self.assertEqual(status, 200)
            self.assertIn("no-store", headers["Cache-Control"])
            if path == "/":
                self.assertNotIn("__ASSET_VER__", data)
                self.assertRegex(data, r"/static/app\.js\?v=[0-9_]+")
                self.assertRegex(data, r"/static/style\.css\?v=[0-9_]+")
        for path in ("/static/app.js?v=1", "/static/style.css?v=1"):
            self.assertIn("no-store", http(self.local, path)[2]["Cache-Control"])
        self.assertEqual(self.worker.calls, [])
        with patch.dict(os.environ, {"AP_DISABLE_WORKSHOP": "1"}):
            for path in ("routes", "quota", "routes/1"):
                self.assertEqual(self.api(path, status=503)["code"], "disabled")
        with (patch.dict(os.environ, {"AP_WORKSHOP_API_URL": "", "AP_UPDATE_CHECK_URL": ""}),
              patch.object(ws, "WORKSHOP_API_URL", ""), patch.object(ws.update_checker, "UPDATE_CHECK_URL", "")):
            self.assertEqual(self.api("routes", status=503)["code"], "unconfigured")
        self.assertEqual(self.worker.calls, [])

    def test_endpoint_precedence_and_build_hook(self):
        with patch.dict(os.environ, {"AP_WORKSHOP_API_URL": "", "AP_UPDATE_CHECK_URL": "https://update.example/check?q=test"}):
            with patch.object(ws, "WORKSHOP_API_URL", "https://build.example/atlas/"):
                self.assertEqual(ws.base_url(), "https://build.example/atlas")
                with patch.dict(os.environ, {"AP_WORKSHOP_API_URL": self.remote + "/"}):
                    self.assertEqual(ws.base_url(), self.remote)
            self.assertEqual(ws.base_url(), "https://update.example")
            args = workshop_hook(self.temp)
            self.assertEqual(args[0], "--runtime-hook")
            self.assertIn("'https://update.example'", Path(args[1]).read_text(encoding="utf-8"))
        with patch.dict(os.environ, {"AP_WORKSHOP_API_URL": "", "AP_UPDATE_CHECK_URL": ""}):
            self.assertEqual(workshop_hook(self.temp), [])
        for url in ("file:///atlas", "https://bad:password@example.test", "https://example.test/?access=hidden"):
            with self.assertRaises(ws.WorkshopError):
                ws.service_url(url)
        with patch.dict(os.environ), patch.object(ws.update_checker, "UPDATE_CHECK_URL", "https://source.example/v1/check"):
            os.environ.pop("AP_UPDATE_CHECK_URL", None)
            os.environ.pop("AP_WORKSHOP_API_URL", None)
            self.assertEqual(ws.base_url(), "https://source.example")

    def test_all_public_text_fields_filtered_before_network(self):
        for sample in BAD_TEXT:
            for field in ("title", "author", "summary"):
                with self.subTest(field=field, sample=sample):
                    data = self.api("routes", {**self.payload, field: sample}, status=400)
                    self.assertTrue(data["error"])
        for field, invalid in (("title", "甲"), ("title", "星"*31), ("author", ""), ("author", "星"*17),
                               ("summary", "站"*101), ("tags", ["未知分类"])):
            self.api("routes", {**self.payload, field: invalid}, status=400)
        self.assertEqual(self.worker.calls, [])
        for key, value in (("title", "星"*30), ("author", "星"*16), ("summary", "站"*100)):
            self.assertEqual(ws.checked_text(key, value), value)

    def test_stop_counts_polygons_and_native_dimensions(self):
        for aid in (100000, 101000, 200000):
            route = self.route(aid)
            valid = route["stops"][0]
            self.assertEqual(ws.checked_stops(self.db, aid, [valid] * 200), [valid] * 200)
            area = self.db.areas[aid]
            ox = 3072 if aid == 200000 else 0
            bx, by = area.boundary_z7[0]
            for bad in ((0, 0), (bx-ox, by-ox), (-1, 1), (area.projection.width, 0),
                        (1, area.projection.height), (float("inf"), 0), (0, float("nan")), (False, 2), ("12", 1)):
                with self.subTest(aid=aid, bad=bad):
                    self.api("routes", {**route, "stops": [valid, list(bad)]}, status=400)
        for stops in ([], self.payload["stops"][:1], self.payload["stops"][:1]*201,
                      [self.payload["stops"][0], {"x": 5, "y": 6, "area_id": 101000}]):
            self.api("routes", {**self.payload, "stops": stops}, status=400)
        for aid in (True, 0, "100000", 701001):
            self.api("routes", {**self.payload, "area_id": aid}, status=400)
        self.assertEqual(self.worker.calls, [])

    def test_http_list_filters_paging_search_and_detail(self):
        self.api("routes", self.payload, 201)
        second = {**self.route(200000), "title": "夏日漫步", "tags": ["每日宝箱"]}
        self.api("routes", second, 201)
        query = urlencode(dict(area=200000, tag="每日宝箱", q="夏日", sort="latest", page=1, limit=20))
        result = self.api("routes?" + query)
        self.assertEqual(([r["title"] for r in result["items"]], result["total"]), (["夏日漫步"], 1))
        self.assertEqual(self.worker.calls[-1][2], dict(area="200000", tag="每日宝箱", q="夏日", sort="latest", page="1", limit="20"))
        self.assertTrue(self.api("routes?sort=latest&limit=1")["has_more"])
        self.assertEqual(self.api("routes?sort=latest&limit=1&page=2")["items"][0]["id"], "1")
        self.assertEqual(self.api("routes/2")["route"]["stops"], second["stops"])
        self.assertEqual(self.worker.routes["2"]["downloads"], 0)
        self.api("routes/absent", status=404)
        for bad in ("area=701001", "tag=unknown", "sort=wrong", "page=0", "limit=0"):
            count = len(self.worker.calls)
            self.api("routes?" + bad, status=400)
            self.assertEqual(len(self.worker.calls), count)

    def test_load_preserves_previous_gps_and_reloads_only_one_slot(self):
        self.gps.start_new_route("既有采集线")
        for p in self.payload["stops"]:
            self.gps.add_waypoint_native(100000, p["x"], p["y"], snap_poi_radius_px=0)
        self.gps.set_active_index(1)
        previous = self.gps.get_snapshot()
        remote = self.api("routes", self.route(200000), 201)["route"]
        self.api("routes/1")
        self.assertIs(self.gps.get_snapshot(), previous)
        for count in (1, 2):
            result = self.api("routes/1/load?profile_revision=" + str(self.db.profile_revision), {})
            self.assertEqual(result["downloads"], count)
            nav = self.gps.get_snapshot()
            self.assertTrue(nav.active)
            self.assertEqual((nav.active_idx, nav.area_id, nav.route_name), (0, 200000, remote["title"]))
            self.assertEqual([(w.npx, w.npy) for w in nav.waypoints], [(p["x"], p["y"]) for p in remote["stops"]])
            old = next(r for r in nav.saved_routes if r.route_id == previous.route_id)
            self.assertEqual((old.active_idx, old.waypoints), (1, previous.waypoints))
            self.assertFalse(any(r.route_id == nav.route_id for r in nav.saved_routes))
            self.assertEqual(http(self.local, "/api/live")[1]["gps"], result["gps"])
        self.assertEqual(GpsNavigator(self.db, self.temp / "gps.json").get_snapshot(), self.gps.get_snapshot())

    def test_anon_payload_quota_20_and_unlimited_downloads(self):
        self.assertEqual(self.api("quota")["remaining"], 20)
        payload = {**self.payload, "cid": "caller-provided", "profile_name": "local",
                   "stops": [{**p, "uid": "private", "label": "private"} for p in self.payload["stops"]]}
        for used in range(1, 21):
            self.assertEqual(self.api("routes", payload, 201)["quota"]["remaining"], 20-used)
        sent = self.worker.calls[-1][3]
        self.assertEqual(sent, {**self.payload, "cid": self.db.install_id})
        self.assertEqual(self.api("routes", payload, 429)["code"], "daily_limit")
        self.assertEqual(self.api("quota")["used"], 20)
        self.assertEqual(self.api("routes")["total"], 20)
        self.assertEqual(self.api("routes/1/load", {})["downloads"], 1)
        self.assertEqual(self.api("quota")["used"], 20)

    def test_account_switch_and_corrupt_download_do_not_replace_gps(self):
        self.api("routes", self.payload, 201)
        old = self.gps.get_snapshot()
        count = len(self.worker.calls)
        self.api("routes/1/load?profile_revision=-1", {}, 409)
        self.api("routes?profile_revision=-1", self.payload, 409)
        self.api("routes/1/load", {}, 403, {"Origin": "https://unrelated.example"})
        self.assertEqual(len(self.worker.calls), count)
        self.worker.on_download = lambda: self.db.create_profile("工坊账号")
        self.api("routes/1/load", {}, 409)
        self.worker.on_download = lambda: None
        self.worker.routes["1"]["stops"][1] = {"x": -1, "y": 0}
        self.api("routes/1/load", {}, 502)
        self.assertIs(self.gps.get_snapshot(), old)

    def test_offline_error_and_atomic_disk_failure(self):
        before = self.gps.get_snapshot()
        self.api("routes", self.payload, 201)
        with patch("ap_map_overlay.gps_router.os.replace", side_effect=PermissionError):
            self.assertEqual(self.api("routes/1/load", {}, 500)["code"], "save_failed")
        self.assertIs(self.gps.get_snapshot(), before)
        with patch.object(ws, "build_opener", side_effect=OSError("offline")):
            self.assertEqual(self.api("routes", status=503)["code"], "unavailable")
        self.assertFalse(self.api("routes")["has_more"])

    def test_upload_snapshot_detects_edits_without_disclosing_local_identity(self):
        self.gps.start_new_route("临时草稿")
        for p in self.payload["stops"]:
            self.gps.add_waypoint_native(100000, p["x"], p["y"], snap_poi_radius_px=0)
        body = {**self.payload, "source_route_id": self.gps.get_snapshot().route_id}
        self.gps.skip_current_waypoint()
        self.api("routes", body, 201)
        self.assertNotIn("source_route_id", self.worker.calls[-1][3])
        self.gps.pop_last_waypoint()
        self.assertEqual(self.api("routes", body, 409)["code"], "route_changed")
        self.assertEqual(len(self.worker.calls), 1)

    def test_admin_list_key_sources_and_delete(self):
        def run(*args, key=""):
            return subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts/workshop_admin.py"), *args],
                                  env={**os.environ, "XINGTU_ADMIN_KEY": key}, capture_output=True, encoding="utf-8", timeout=10)
        keyfile = self.temp / "test.key"
        keyfile.write_text(self.worker.key, encoding="utf-8-sig")
        for source in ("file", "argument", "environment"):
            self.api("routes", self.payload, 201)
            listing = run("list", "--url", self.remote + "/")
            self.assertEqual(listing.returncode, 0, listing.stderr)
            self.assertIn(self.payload["title"], listing.stdout)
            self.assertNotEqual(run("delete", "1", key=secrets.token_hex()).returncode, 0)
            args = {"file": ("--key-file", str(keyfile)), "argument": ("--key", self.worker.key), "environment": ()}[source]
            result = run("delete", "1", *args, key=self.worker.key if source == "environment" else "")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn(self.worker.key, result.stdout + result.stderr)
            self.assertEqual(self.worker.calls[-1][:2], ("DELETE", "/api/workshop/routes/1"))
            self.api("routes/1", status=404)

    def test_public_source_guards(self):
        files = [ROOT / "ap_map_overlay" / f for f in ("workshop_client.py", "web_server.py")]
        files += [ROOT / "scripts/workshop_admin.py", ROOT / "scripts/build_release.py"]
        files += [p for p in (ROOT / "ap_map_overlay/static").rglob("*") if p.suffix in {".html", ".js", ".css"}]
        for path in files:
            source = path.read_text(encoding="utf-8").lower()
            self.assertNotIn("lucid" + "maple", source, path)
            self.assertNotIn("串" + "流", source, path)
        self.assertEqual(ws.WORKSHOP_API_URL, "")

    def run_browser_probe(self, query=""):
        candidates = [shutil.which(name) for name in ("chromium", "google-chrome", "msedge")]
        for root in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
            if root:
                candidates.extend(Path(root) / suffix for suffix in (
                    "Google/Chrome/Application/chrome.exe", "Microsoft/Edge/Application/msedge.exe"))
        browser = next((path for path in candidates if path and Path(path).is_file()), None)
        driver = os.environ.get("AP_WORKSHOP_TEST_BROWSER_DRIVER")
        if not (driver or browser):
            self.skipTest("浏览器交互回归需要 Chromium 或 Edge")
        self.probe_result.clear()
        self.probe_done.clear()
        with tempfile.TemporaryDirectory(prefix="xingtu-chromium-", ignore_cleanup_errors=True) as profile:
            # A CI broker can open the same probe in its managed browser. The
            # assertions and HTTP round-trip are identical for both launchers.
            launch = [sys.executable, driver] if driver else [
                str(browser), "--headless=new", "--disable-background-networking", "--disable-component-update",
                "--disable-extensions", "--no-first-run", "--no-default-browser-check", "--window-size=1440,860",
                "--user-data-dir=" + profile]
            proc = subprocess.Popen([*launch, self.local + "/_browser_probe" + query],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                self.assertTrue(self.probe_done.wait(35), "浏览器未完成工坊交互")
            finally:
                proc.terminate()
                proc.wait(timeout=10)
        self.assertEqual(self.probe_result, {"ok": True}, self.probe_result)

    def test_browser_detect_range_preview_draw_pixels_and_persistence(self):
        self.gps.start_new_route("探测范围验收")
        self.api("routes", {**self.payload, "stops": self.payload["stops"][:2]}, 201)
        saved_groups = self.db.get_filter_state()["active_groups"]
        self.addCleanup(self.db.update_filters, active_groups=saved_groups)
        self.worker.calls.clear()
        self.run_browser_probe("?detect=true")
        self.assertEqual([path for method, path, _, _ in self.worker.calls if method != "GET"],
                         ["/v1/workshop/routes/1/download"])

    def test_browser_offline_preflight_preview_publish_and_load(self):
        self.gps.start_new_route("沿河采集线")
        for p in self.payload["stops"]:
            self.gps.add_waypoint_native(100000, p["x"], p["y"], snap_poi_radius_px=0)
        self.api("routes", self.payload, 201)
        self.worker.calls.clear()
        self.worker.fail_list_once = True
        self.run_browser_probe()
        self.assertEqual(sum(path.endswith("/download") for _, path, _, _ in self.worker.calls), 1)
        self.assertEqual(sum(method == "POST" and path == "/v1/workshop/routes"
                             for method, path, _, _ in self.worker.calls), 1)


# Test instrumentation is served only by the temporary server above, using the
# real HTML, CSS, app.js, map assets, GPS navigator and two loopback HTTP servers.
DETECT_PROBE = r"""
(async () => {
  const frame = document.getElementById("atlas");
  const win = frame.contentWindow;
  const id = key => frame.contentDocument.getElementById(key);
  const select = css => frame.contentDocument.querySelector(css);
  const check = (value, message) => { if (!value) throw Error(message); };
  const wait = async (predicate, message) => {
    const start = performance.now();
    while (!predicate()) {
      if (performance.now() - start > 6000) throw Error(message);
      await new Promise(resolve => setTimeout(resolve, 20));
    }
  };
  const paint = async () => {
    await new Promise(resolve => win.requestAnimationFrame(() => win.requestAnimationFrame(resolve)));
  };
  const ready = () => wait(() => id("btnGpsDrawSide")?.onclick, "星图未就绪");
  const buttons = () => [...frame.contentDocument.querySelectorAll(".detect-toggle")];
  const pressed = on => buttons().length === 2 && buttons().every(b => b.ariaPressed === String(on));
  const canvas = () => id("mapCanvas");
  const mouse = (type, x, y) => canvas().dispatchEvent(
    new win.MouseEvent(type, {bubbles: true, button: 0, clientX: x, clientY: y}));
  const shot = () => canvas().getContext("2d").getImageData(0, 0, canvas().width, canvas().height);
  function tintAt(before, after, x, y, alpha) {
    const dpr = canvas().width / win.innerWidth;
    const i = 4 * (Math.floor(y * dpr) * before.width + Math.floor(x * dpr));
    return before.data[i + 3] === 255 && [51, 232, 196].every((mint, c) => {
      const expected = before.data[i+c] * (1-alpha) + mint * alpha;
      return Math.abs(after.data[i+c] - expected) <= 3;
    });
  }
  // Observe the actual terrain transform and dashed cursor in CSS pixels, independently of app state.
  function observeCanvas() {
    const ctx = canvas().getContext("2d"), seen = {buffers: new Set()};
    const image = ctx.drawImage.bind(ctx), arc = ctx.arc.bind(ctx), clear = ctx.clearRect.bind(ctx);
    ctx.drawImage = (source, ...args) => {
      if (source instanceof win.HTMLCanvasElement) {
        seen.buffers.add(source);
        seen.layers++;
      }
      const map = source.src?.match(/\/assets\/map\/(\d+)\/(hd|thumb|native)/);
      if (map) {
        const [x, y, width] = args.slice(-4);
        if (!seen.map || x !== seen.map.x || y !== seen.map.y || width !== seen.map.width) {
          seen.moved = performance.now();
        }
        seen.map = {aid: Number(map[1]), kind: map[2], x, y, width};
      }
      return image(source, ...args);
    };
    ctx.arc = (x, y, radius, ...rest) => {
      if (ctx.getLineDash().length) seen.circle = {x, y, radius};
      return arc(x, y, radius, ...rest);
    };
    ctx.clearRect = (...args) => { seen.circle = null; seen.layers = 0; return clear(...args); };
    return seen;
  }
  let result;
  try {
    await ready();
    const boot = await (await fetch("/api/bootstrap")).json();
    const area = aid => boot.areas.find(a => a.area_id === aid);
    let seen = observeCanvas();
    const zoom = () => seen.map.width / area(seen.map.aid).width;
    const radius = () => boot.minimap_detect_radius_m * area(seen.map.aid).scale_px_per_m * zoom();
    const terrain = aid => wait(() => seen.map?.aid === aid &&
      seen.map.kind === (area(aid).has_hd ? "hd" : "native"), "等待区域底图 " + aid);
    await terrain(100000);
    check(pressed(true), "默认探测开关");
    const home = win.performance.getEntriesByType("resource").map(r => new URL(r.name));
    check(home.every(u => u.origin === location.origin && !u.pathname.startsWith("/api/workshop/")), "首页离线");
    id("tabWorkshop").click();
    await wait(() => select(".ws-card-title"), "工坊列表");
    select(".ws-card-title").click();
    await wait(() => !id("wsPreviewBar").hidden, "工坊预览");
    await paint();
    await wait(() => performance.now() - seen.moved > 100, "预览相机未稳定");
    const stops = (await (await fetch("/api/workshop/routes/1")).json()).route.stops;
    const [a, b] = stops.map(p => [seen.map.x + p.x * zoom(), seen.map.y + p.y * zoom()]);
    const length = Math.hypot(b[0]-a[0], b[1]-a[1]);
    const nx = -(b[1]-a[1])/length, ny = (b[0]-a[0])/length, r = radius();
    const preview = shot(), toggle = select("#wsPreviewBar .detect-toggle");
    toggle.click(); await paint();
    let off = shot();
    check(pressed(false), "预览关闭未同步");
    let inside = 0, outside = 0;
    for (const f of [.25, .4, .6, .75]) {
      for (const side of [-1, 1]) {
        const x = a[0]+(b[0]-a[0])*f, y = a[1]+(b[1]-a[1])*f;
        inside += tintAt(off, preview, x+side*nx*r*.72, y+side*ny*r*.72, .15);
        outside += tintAt(off, preview, x+side*nx*(r+4), y+side*ny*(r+4), 0);
      }
    }
    check(inside >= 4 && outside >= 4, "预览真实像素范围 " + [inside, outside, r]);
    toggle.click(); await paint(); check(pressed(true), "预览重新开启未同步");
    toggle.click(); await paint();
    const reloaded = new Promise(resolve => frame.addEventListener("load", resolve, {once:true}));
    win.location.reload(); await reloaded; await ready();
    check(pressed(false) && win.localStorage.getItem("atlasMinimapDetectRange") === "off", "刷新未记忆关闭状态");
    const top = select(".top-bar .detect-toggle");
    top.click(); check(pressed(true), "工具栏重新开启未同步");
    // Remove POIs for exact pixel sampling at a bend, crossing, round cap and forecast.
    id("btnClearAll").click();
    await wait(() => !select(".filter-chip.on"), "点位筛选未生效");
    seen = observeCanvas();
    id("tabRoutes").click(); id("btnGpsDrawSide").click();
    for (const meta of [...boot.areas.slice(1), boot.areas[0]]) {
      [...id("areaTabs").children].find(el => el.textContent === meta.name).click();
      await terrain(meta.area_id);
      mouse("mousemove", 760, 400); await paint();
      check(seen.circle && Math.abs(seen.circle.radius - radius()) < .01, "区域探测圆 " + meta.name);
    }
    const wheel = () => canvas().dispatchEvent(new win.WheelEvent("wheel",
      {bubbles:true, cancelable:true, clientX:780, clientY:380, deltaY:-100}));
    for (let i = 0; radius() < 38 && i < 16; i++) { wheel(); await paint(); }
    const rr = radius();
    check(rr >= 38, "滚轮缩放未更新范围");
    const add = async (x, y, n) => {
      mouse("mousemove", x, y); mouse("mousedown", x, y); mouse("mouseup", x, y);
      await wait(() => id("gpsWaypointList").children.length === n && select(".gps-wp-item"), "画线加站 " + n);
      await paint();
    };
    await add(600, 260, 1); mouse("mouseleave", 600, 260); await paint();
    let on = shot(); top.click(); await paint(); off = shot();
    check(tintAt(off, on, 600, 260+.72*rr, .15) && tintAt(off, on, 600, 260+rr+4, 0), "单站探测圆");
    top.click();
    await add(960, 500, 2); await add(600, 500, 3); await add(960, 260, 4);
    mouse("mousemove", 780, 585); await paint();
    check(seen.circle && seen.circle.x === 780 && seen.circle.y === 585 &&
          Math.abs(seen.circle.radius - rr) < .01, "移动和缩放后的探测圆");
    on = shot(); top.click(); await paint(); off = shot();
    check(!seen.circle, "关闭后光标探测圆仍在");
    for (const [label, x, y, alpha] of [
      ["直段", 850, 500+.68*rr, .15], ["折角", 960+.68*rr, 500+.32*rr, .15],
      ["自交", 780, 380+.72*rr, .15], ["预判与实线交叠", 826, 500+.6*rr, .15],
      ["预判段", 804+.65*rr, 500+rr+5, .08], ["光标圆内", 780, 585+.68*rr, .08],
      ["光标圆外", 780, 585+rr+4, 0]
    ]) check(tintAt(off, on, x, y, alpha), label + "透明度或范围错误");
    top.click(); mouse("mouseleave", 780, 585); await paint();
    check(!seen.circle && tintAt(off, shot(), 780, 585+.68*rr, 0), "鼠标移出仍有预判");
    const buffers = seen.buffers.size;
    for (let i = 0; i < 4; i++) { mouse("mousemove", 810 + i*8, 570); await paint(); }
    check(seen.buffers.size === buffers, "鼠标移动时重复分配离屏画布");
    id("btnFinishDraw").click(); await paint();
    check(!seen.circle && seen.layers > 0, "收笔后应仅保留已定路线的范围");
    [...id("areaTabs").children].find(el => el.textContent === area(200000).name).click();
    await terrain(200000);
    check(seen.layers === 0, "跨区域显示了旧路线覆盖带");
    const preset = id("gpsPresetSelect");
    preset.value = preset.options[preset.options.length-1].value;
    preset.dispatchEvent(new win.Event("change"));
    await wait(() => seen.layers > 0 && select(".gps-wp-item"), "载入预设后的覆盖带");

    frame.style.width = "360px"; await paint();
    const fits = el => {
      const box = el.getBoundingClientRect();
      return box.width > 0 && box.left >= 0 && box.right <= win.innerWidth + 1 &&
        frame.contentDocument.elementFromPoint(box.x + box.width/2, box.y + box.height/2) === el;
    };
    check([...select(".top-bar").children].every(fits), "窄屏工具栏遮挡");
    id("tabWorkshop").click(); await wait(() => select(".ws-card-title"), "窄屏路线列表");
    select(".ws-card-title").click(); await wait(() => !id("wsPreviewBar").hidden, "窄屏预览");
    check([...id("wsPreviewBar").querySelectorAll("button")].every(fits), "窄屏预览条遮挡");
    id("wsLoad").click();
    await wait(() => id("gpsRouteSelect").value.startsWith("workshop_") && id("wsPreviewBar").hidden &&
               seen.map.aid === 100000 && seen.layers > 0, "工坊载入后本地路线的覆盖带");
    result = {ok: true};
  } catch (error) { result = {ok: false, message: error.message}; }
  await fetch("/_probe_result", {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(result)});
})();
"""

BROWSER_PROBE = r"""
(async () => {
  const id = key => document.getElementById(key);
  const check = (value, message) => { if (!value) throw Error(message); };
  const wait = async (fn, label) => {
    const start = performance.now();
    while (!fn()) {
      if (performance.now() - start > 6000) throw Error(label);
      await new Promise(resolve => setTimeout(resolve, 25));
    }
  };
  const edit = (field, text) => {
    id(field).value = text;
    id(field).dispatchEvent(new Event("input", {bubbles: true}));
  };
  let result;
  try {
    await wait(() => id("btnGpsDrawSide").onclick, "首页初始化");
    id("tabRoutes").click();
    id("tabFilters").click();
    await new Promise(resolve => setTimeout(resolve, 720));
    const home = performance.getEntriesByType("resource").map(r => new URL(r.name));
    check(home.every(u => u.origin === location.origin && !u.pathname.startsWith("/api/workshop/")), "首页触发联网");
    id("tabWorkshop").click();
    await wait(() => !id("wsFeedback").hidden && !id("wsRetry").hidden, "网络异常重试入口");
    id("wsRetry").click();
    await wait(() => document.querySelector(".ws-card-title"), "路线列表");
    edit("wsSearch", "没有匹配的路线");
    await wait(() => id("wsStatus").textContent.includes("没有找到"), "搜索空态");
    edit("wsSearch", "星际旅人");
    await wait(() => document.querySelector(".ws-card-title"), "按作者搜索");
    document.querySelector(".ws-card-title").click();
    await wait(() => !id("wsPreviewBar").hidden, "预览条");
    check(id("wsPreviewTitle").textContent.includes("3 站"), "预览站数");
    id("openUpload").click();
    await wait(() => id("wsQuota").textContent.includes("19/20"), "上传额度");
    edit("wsTitle", "河湾巡游");
    edit("wsAuthor", "星绘师");
    for (const sample of __BAD_TEXT__) {
      edit("wsSummary", sample);
      check(id("wsPublish").disabled && id("wsValidation").classList.contains("error"), "浏览器放行 " + sample);
    }
    for (const [name, text] of [["wsTitle", "来私聊"], ["wsAuthor", "ＱＱ"]]) {
      edit("wsSummary", "沿河向南");
      const old = id(name).value;
      edit(name, text);
      check(id("wsPublish").disabled, "字段未拦截 " + name);
      edit(name, old);
    }
    id("uploadTags").lastElementChild.click();
    edit("wsSummary", "沿河向南");
    check(!id("wsPublish").disabled, "有效路线被拦截");
    id("wsPublish").click();
    await wait(() => id("uploadForm").hidden && id("toastStack").textContent.includes("路线已发布"), "路线发布");
    edit("wsSearch", "");
    await wait(() => document.querySelectorAll(".ws-card-title").length === 2, "清除作者筛选后显示新路线");
    document.querySelector(".ws-card-title").click();
    await wait(() => !id("wsPreviewBar").hidden, "再次预览");
    id("wsLoad").click();
    await wait(() => id("tabRoutes").getAttribute("aria-selected") === "true", "载入 GPS");
    check(id("gpsRouteSelect").value.startsWith("workshop_") && id("wsPreviewBar").hidden, "当前 GPS 路线");
    id("openUpload").click();
    check(id("uploadForm").hidden, "已下载路线被识别为自绘路线");
    const post = (path, body) => fetch(path, {method: "POST", headers: {"Content-Type": "application/json"},
                                             body: JSON.stringify(body)}).then(r => r.json());
    const empty = await post("/api/gps/new", {name: "边界预检"});
    await wait(() => id("gpsRouteSelect").value === empty.gps.route_id, "空白路线");
    id("openUpload").click();
    check(id("uploadForm").hidden, "空白路线打开了上传表单");
    for (const x of [0, 1]) await post("/api/gps/add", {area_id:100000, npx:x, npy:0, snap:false});
    await wait(() => id("gpsWaypointList").querySelectorAll(".gps-wp-item").length === 2, "更换草稿");
    id("openUpload").click();
    await wait(() => !id("uploadForm").hidden, "越界草稿预检");
    check(id("wsPublish").disabled && id("wsValidation").textContent.includes("地图边界"), "网页未拦截越界点");
    result = {ok: true};
  } catch (error) { result = {ok: false, message: error.message}; }
  await fetch("/_probe_result", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(result)});
})();
"""
