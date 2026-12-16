"""Tests for independent pluggable module: workshop_author_manage."""
from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

import uvicorn

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ap_map_overlay import feature_modules as fm
from ap_map_overlay.database import MapDatabase
from ap_map_overlay.gps_router import GpsNavigator
from ap_map_overlay.vision_engine import VisionSnapshot
from ap_map_overlay.web_server import create_web_app


def _sha256(val: str) -> str:
    return hashlib.sha256(val.encode("utf-8")).hexdigest()


class _FakeWorker:
    def __init__(self):
        self.routes: dict[str, dict] = {}
        self.calls: list[tuple[str, str]] = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code: int, body: dict):
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                u = urlsplit(self.path)
                parent.calls.append(("GET", u.path))
                q = parse_qs(u.query)
                if u.path == "/v1/workshop/routes" and q.get("mine") == ["1"]:
                    cid = (q.get("cid") or [""])[0]
                    h = _sha256(cid)
                    items = [
                        {k: v for k, v in r.items() if k != "cid_hash"}
                        for r in parent.routes.values()
                        if not r.get("deleted") and r.get("cid_hash") == h
                    ]
                    self._send(200, {"ok": True, "items": items, "total": len(items), "page": 1, "limit": 50, "has_more": False})
                    return
                self._send(404, {"ok": False, "error": "not found"})

            def do_PUT(self):
                u = urlsplit(self.path)
                parent.calls.append(("PUT", u.path))
                rid = u.path.rsplit("/", 1)[-1]
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length))
                row = parent.routes.get(rid)
                if not row or row.get("deleted"):
                    self._send(404, {"ok": False, "error": "not found"})
                    return
                if row["cid_hash"] != _sha256(body.get("cid", "")):
                    self._send(403, {"ok": False, "code": "FORBIDDEN_AUTHOR", "error": "forbidden"})
                    return
                for k in ("title", "author", "summary", "tags", "area_id", "stops"):
                    if k in body:
                        row[k] = body[k]
                if "stops" in body:
                    row["stop_count"] = len(body["stops"])
                self._send(200, {"ok": True, "route": {k: v for k, v in row.items() if k != "cid_hash"}})

            def do_DELETE(self):
                u = urlsplit(self.path)
                parent.calls.append(("DELETE", u.path))
                rid = u.path.rsplit("/", 1)[-1]
                cid = self.headers.get("X-Xingtu-Cid", "")
                row = parent.routes.get(rid)
                if not row or row.get("deleted"):
                    self._send(404, {"ok": False, "error": "not found"})
                    return
                if row["cid_hash"] != _sha256(cid):
                    self._send(403, {"ok": False, "code": "FORBIDDEN_AUTHOR", "error": "forbidden"})
                    return
                row["deleted"] = True
                self._send(200, {"ok": True, "deleted_id": rid})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class WorkshopAuthorModuleTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.worker = _FakeWorker()
        self.addCleanup(self.worker.close)
        self.enterContext(patch.dict(os.environ, {"AP_WORKSHOP_API_URL": self.worker.url}, clear=False))
        self.db = MapDatabase(state_file=self.temp / "progress.json")
        self.gps = GpsNavigator(self.db, self.temp / "gps.json")
        self.engine = SimpleNamespace(get_snapshot=VisionSnapshot, gps=self.gps)
        sock = self.enterContext(socket.socket())
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        self.base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        self.srv = uvicorn.Server(uvicorn.Config(create_web_app(self.db, self.engine, gps=self.gps),
                                                 log_level="error", access_log=False))
        self.th = threading.Thread(target=self.srv.run, kwargs={"sockets": [sock]}, daemon=True)
        self.th.start()
        self.addCleanup(self.th.join, 5)
        self.addCleanup(setattr, self.srv, "should_exit", True)
        deadline = time.monotonic() + 8
        while not self.srv.started and self.th.is_alive() and time.monotonic() < deadline:
            time.sleep(0.02)

    def _call(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = Request(self.base + path, method=method, data=data,
                      headers={"Content-Type": "application/json"} if data else {})
        with urlopen(req, timeout=5) as r:
            return r.status, json.load(r)

    def test_legacy_route_claim_update_replace_stops_and_delete(self):
        # Seed a legacy route uploaded before this module existed (only cid_hash matches db.install_id).
        self.worker.routes["legacy-1"] = {
            "id": "legacy-1",
            "title": "旧版宝箱线",
            "author": "老作者",
            "summary": "旧版上传",
            "area_id": 100000,
            "area_name": "新芽山谷",
            "tags": ["每日宝箱"],
            "stop_count": 2,
            "downloads": 42,
            "created_at": "2026-12-10 12:00:00",
            "stops": [{"x": 2048, "y": 2048}, { "x": 2148, "y": 2148 }],
            "cid_hash": _sha256(self.db.install_id),
        }
        self.worker.routes["other-2"] = {
            **self.worker.routes["legacy-1"],
            "id": "other-2",
            "title": "别人的路线",
            "cid_hash": _sha256("f" * 32),
        }

        # 1. Home page never calls remote worker (offline invariant).
        with urlopen(self.base + "/", timeout=5) as r:
            self.assertEqual(r.status, 200)
        self.assertEqual(self.worker.calls, [])

        # 2. List own routes returns only legacy-1.
        st, mine = self._call("GET", "/api/workshop/mine")
        self.assertEqual((st, mine["total"], mine["items"][0]["id"]), (200, 1, "legacy-1"))

        # 3. Update title + replace stops with current hand-drawn route.
        self.gps.start_new_route("我的新手绘")
        self.gps.add_waypoint_native(100000, 2050, 2050, snap_poi_radius_px=0)
        self.gps.add_waypoint_native(100000, 2150, 2150, snap_poi_radius_px=0)
        self.gps.add_waypoint_native(100000, 2250, 2200, snap_poi_radius_px=0)
        st, upd = self._call("PUT", "/api/workshop/routes/legacy-1", {
            "title": "新版修订宝箱线",
            "summary": "补了第3站",
            "tags": ["每日宝箱", "扫图"],
            "replace_stops": True,
        })
        self.assertEqual(st, 200)
        self.assertEqual(upd["route"]["title"], "新版修订宝箱线")
        self.assertEqual(upd["route"]["stop_count"], 3)

        # 4. Forbidden on someone else's route.
        with self.assertRaises(HTTPError) as exc:
            self._call("DELETE", "/api/workshop/routes/other-2")
        self.assertEqual(exc.exception.code, 403)

        # 5. Delete own legacy route succeeds and vanishes from list.
        st, deleted = self._call("DELETE", "/api/workshop/routes/legacy-1")
        self.assertEqual((st, deleted["deleted_id"]), (200, "legacy-1"))
        _, mine_after = self._call("GET", "/api/workshop/mine")
        self.assertEqual(mine_after["total"], 0)

    def test_module_disabled_blocks_author_endpoints(self):
        with fm.override_modules(workshop_author_manage=False):
            with self.assertRaises(HTTPError) as exc1:
                self._call("GET", "/api/workshop/mine")
            self.assertEqual(exc1.exception.code, 404)
            with self.assertRaises(HTTPError) as exc2:
                self._call("DELETE", "/api/workshop/routes/legacy-1")
            self.assertEqual(exc2.exception.code, 404)


if __name__ == "__main__":
    unittest.main()
