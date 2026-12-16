"""FastAPI real-time companion server & anti-cache static/asset endpoints on 127.0.0.1:18765."""

from __future__ import annotations

from pathlib import Path
import time
from typing import Any, Callable

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import AliasChoices, BaseModel, Field, StrictBool, StrictFloat, StrictInt, StrictStr

from . import feature_modules as modules
from . import update_checker
from . import workshop_client as workshop
from .modules import detect_radius as detect_radius_mod
from .modules import workshop_author as workshop_author_mod
from .database import FILTER_GROUPS, MapDatabase, RAW_APBM_DIR
from .gps_router import GpsNavigator
from .hotkeys import skip_with_toast
from .profiles import MODULE_SETTINGS
from .vision_engine import VisionEngine

from .app_meta import APP_NAME, APP_VERSION, STATIC_DIR, format_release_notes, metadata
ICONS_DIR = RAW_APBM_DIR / "maps" / "poi" / "icons"


class FilterUpdateReq(BaseModel):
    overlay_enabled: bool | None = None
    overlay_bigmap_enabled: bool | None = None
    overlay_minimap_gps_enabled: bool | None = None
    minimap_lane_enabled: bool | None = None
    minimap_lane_opacity: float | None = Field(None, strict=True)
    star_compass_enabled: bool | None = None
    special_kibo_radar_enabled: bool | None = None
    quiet_hud_enabled: bool | None = Field(None, strict=True)
    sweep_footprint_enabled: bool | None = Field(None, strict=True)
    sweep_footprint_radius_m: float | None = Field(None, strict=True)
    gps_follow_mode: str | None = None
    star_compass_radius_scale: float | None = Field(None, strict=True)
    star_compass_offset_y: int | None = Field(None, strict=True)
    kibo_center_alert_enabled: bool | None = Field(None, strict=True)
    active_groups: list[str] | None = None
    selected_kibo_species: list[str] | None = None
    selected_collect_items: list[str] | None = None
    collect_display_mode: str | None = None
    show_routes: bool | None = None
    hide_done: bool | None = None
    auto_verify_kibo_puzzle: bool | None = None
    auto_verify_chest_wumi: bool | None = None
    auto_verify_astraxiom: bool | None = None
    search_query: str | None = None


class PoiToggleReq(BaseModel):
    poi_id: str
    done: bool | None = None


class InteractiveReq(BaseModel):
    desired: bool | None = None


class GpsAddReq(BaseModel):
    area_id: int
    npx: float
    npy: float
    snap: bool = True
    poi_id: str | None = None
    fork_if_completed: bool = True
    new_segment: StrictBool = False


class GpsActiveReq(BaseModel):
    index: int


class GpsEditingReq(BaseModel):
    enabled: StrictBool = Field(validation_alias=AliasChoices("enabled", "editing", "editing_mode"))
    client_id: StrictStr = Field("default", max_length=64)


class GpsEditReq(BaseModel):
    gps_version: StrictInt | None = None


class GpsSegmentBreakReq(GpsEditReq):
    enabled: StrictBool = True


class GpsSegmentSelectReq(GpsEditReq):
    segment_id: StrictInt


class GpsRenameReq(GpsEditReq):
    name: StrictStr = Field(validation_alias=AliasChoices("name", "new_name"))


class GpsDeleteWaypointReq(GpsEditReq):
    index: StrictInt


class GpsPointReq(GpsEditReq):
    npx: StrictFloat
    npy: StrictFloat
    snap: StrictBool = False


class GpsMoveReq(GpsPointReq):
    index: StrictInt


class GpsInsertReq(GpsPointReq):
    after_index: StrictInt


class GpsNewRouteReq(BaseModel):
    name: str = ""


class GpsSwitchReq(BaseModel):
    route_id: str | None = None
    step: int = 1
    restart_if_completed: bool = False


class GpsPresetReq(BaseModel):
    area_id: int
    route_index: int = 0
    stroke_index: int | None = None


def create_web_app(
    db: MapDatabase,
    engine: VisionEngine,
    *,
    gps: GpsNavigator | None = None,
    overlay_ctrl: dict[str, Callable[..., Any]] | None = None,
) -> FastAPI:
    app = FastAPI(title=APP_NAME, version=APP_VERSION, docs_url=None, redoc_url=None)
    gps_nav = gps if gps is not None else (engine.gps if engine.gps is not None else GpsNavigator(db, gps_state_file=None))
    boot_ts = str(int(time.time()))

    @app.exception_handler(workshop.WorkshopError)
    async def workshop_error(request: Request, exc: workshop.WorkshopError) -> JSONResponse:
        return JSONResponse({"ok": False, "code": exc.code, "error": str(exc)}, status_code=exc.status)

    @app.middleware("http")
    async def no_cache_headers(request: Request, call_next: Any) -> Response:
        origin = request.headers.get("origin")
        if request.url.path.startswith(("/api/workshop/", "/api/footprint")) and (
            request.headers.get("sec-fetch-site") == "cross-site"
            or (origin and origin != str(request.base_url).rstrip("/"))
        ):
            message = "请从本地星图打开工坊" if request.url.path.startswith("/api/workshop/") else "请从本地星图操作"
            resp = JSONResponse({"ok": False, "error": message}, status_code=403)
        else:
            resp = await call_next(request)
        if request.url.path == "/" or request.url.path.startswith(("/static", "/api")):
            resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            resp.headers["Pragma"] = "no-cache"
            resp.headers["Expires"] = "0"
        return resp

    @app.get("/", response_class=HTMLResponse)
    async def index_page() -> HTMLResponse:
        html_p = STATIC_DIR / "index.html"
        mod_mtimes = [p.stat().st_mtime for p in (STATIC_DIR / "modules").glob("*") if p.is_file()] if (STATIC_DIR / "modules").is_dir() else []
        v = str(int(max(
            html_p.stat().st_mtime,
            (STATIC_DIR / "style.css").stat().st_mtime if (STATIC_DIR / "style.css").exists() else 0,
            (STATIC_DIR / "app.js").stat().st_mtime if (STATIC_DIR / "app.js").exists() else 0,
            *mod_mtimes,
        )))
        content = html_p.read_text(encoding="utf-8").replace("__ASSET_VER__", f"{boot_ts}_{v}")
        return HTMLResponse(
            content=content,
            headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
        )

    @app.get("/static/{filename:path}")
    async def serve_static(filename: str) -> FileResponse:
        target = (STATIC_DIR / filename).resolve()
        if not target.is_relative_to(STATIC_DIR.resolve()) or not target.is_file():
            raise HTTPException(status_code=404)
        return FileResponse(target)

    @app.get("/assets/icon/{icon_path:path}")
    async def serve_icon(icon_path: str) -> FileResponse:
        target = (ICONS_DIR / icon_path).resolve()
        if not target.is_relative_to(ICONS_DIR.resolve()) or not target.is_file():
            raise HTTPException(status_code=404)
        return FileResponse(target, headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/assets/map/{area_id}/{kind}")
    async def serve_map_image(area_id: int, kind: str) -> FileResponse:
        area = db.areas.get(area_id)
        if not area:
            raise HTTPException(status_code=404)
        if kind == "native" and area.native_ref_path.is_file():
            return FileResponse(area.native_ref_path, headers={"Cache-Control": "public, max-age=86400"})
        if kind == "hd" and area.hd_d2_path and area.hd_d2_path.is_file():
            return FileResponse(area.hd_d2_path, headers={"Cache-Control": "public, max-age=86400"})
        if kind == "thumb" and area.hd_d8_path and area.hd_d8_path.is_file():
            return FileResponse(area.hd_d8_path, headers={"Cache-Control": "public, max-age=86400"})
        if area.native_ref_path.is_file():
            return FileResponse(area.native_ref_path)
        raise HTTPException(status_code=404)

    @app.get("/api/bootstrap")
    async def api_bootstrap() -> JSONResponse:
        from .gps_router import _LANE_HALF_M

        areas_meta = []
        for aid in (100000, 101000, 200000):
            if aid not in db.areas:
                continue
            a = db.areas[aid]
            areas_meta.append({
                "area_id": a.area_id,
                "area_key": a.area_key,
                "name": a.name,
                "width": a.projection.width,
                "height": a.projection.height,
                "scale_px_per_m": a.projection.scale,
                "has_hd": bool(a.hd_d2_path and a.hd_d2_path.exists()),
                "subregions": a.subregions,
                "boundary_z7": a.boundary_z7,
                "routes": db.routes_by_area.get(aid, []),
            })
        return JSONResponse({
            "areas": areas_meta,
            # The base outdoor minimap clips at 85 HUD pixels, each covering 0.58 m.
            "minimap_detect_radius_m": 85.0 * 0.58,
            "detect_radius_config": detect_radius_mod.bootstrap_payload(),
            "lane_half_width_m": _LANE_HALF_M,
            "feature_modules": modules.active_flags(),
            "feature_module_catalog": modules.module_catalog(),
            "workshop_rules": {"tags": workshop.TAGS, "fields": workshop.FIELDS, "content": workshop.CONTENT_RULES},
            "filter_groups": FILTER_GROUPS,
            "kibo_species_by_area": db.kibo_species_by_area,
            "collect_items_by_area": db.collect_items_by_area,
            "state_version": db.state_version,
            **metadata(),
            "release_notes": format_release_notes(),
            "update_available": update_checker.get_cached_update(db),
            "filters": db.get_filter_state(),
            "stats": db.stats_summary(),
        })

    @app.get("/api/live")
    async def api_live(area_id: int | None = None, known_version: int = -1) -> JSONResponse:
        db.poll_daily_reset()
        snap = engine.get_snapshot()
        view_dict = None
        if snap.big_map_view is not None:
            v = snap.big_map_view
            view_dict = {
                "area_id": v.area_id,
                "area_name": v.area_name,
                "scale": round(v.scale, 5),
                "left": round(v.left, 2),
                "top": round(v.top, 2),
                "inliers": v.inliers,
                "residual_px": round(v.residual_px, 3),
                "is_moving": v.is_moving,
                "right_panel_occluded": v.right_panel_occluded,
            }
        target_aid = area_id if (area_id in db.areas) else snap.active_area_id
        if target_aid not in db.areas:
            target_aid = 100000

        overlay_interactive = False
        overlay_gps_draw = False
        if overlay_ctrl and "get_interactive" in overlay_ctrl:
            overlay_interactive = bool(overlay_ctrl["get_interactive"]())
        if overlay_ctrl and "get_gps_draw" in overlay_ctrl:
            overlay_gps_draw = bool(overlay_ctrl["get_gps_draw"]())

        with db.profile_access() as profile_name:
            cur_ver, pois, _, _ = db.query_visible_pois_indexed(target_aid)
            unchanged = (known_version == cur_ver)
            filters = db.get_filter_state()
            revision = db.profile_revision
            stats = None if unchanged else db.stats_summary(target_aid)
            footprint = db.footprint_tracker.summary(target_aid) if modules.is_enabled("sweep_footprint") else {}

        payload: dict[str, Any] = {
            **metadata(),
            "update_available": update_checker.get_cached_update(db),
            "filters": filters,
            "state_version": cur_ver,
            "profile_revision": revision,
            "profile_name": profile_name,
            **footprint,
            "unchanged": unchanged,
            "area_id": target_aid,
            "gps": gps_nav.to_api_dict(),
            "gpu": {
                "active": bool(overlay_ctrl.get("gpu_active")() if (overlay_ctrl and "gpu_active" in overlay_ctrl) else False),
                "adapter": str(overlay_ctrl.get("gpu_adapter")() if (overlay_ctrl and "gpu_adapter" in overlay_ctrl) else ""),
                "vram_mb": int(overlay_ctrl.get("gpu_vram_mb")() if (overlay_ctrl and "gpu_vram_mb" in overlay_ctrl) else 0),
                "present_ms": float(overlay_ctrl.get("gpu_present_ms")() if (overlay_ctrl and "gpu_present_ms" in overlay_ctrl) else 0.0),
                "fps": float(overlay_ctrl.get("gpu_fps")() if (overlay_ctrl and "gpu_fps" in overlay_ctrl) else 0.0),
                "wgc": overlay_ctrl.get("wgc_info")() if (overlay_ctrl and "wgc_info" in overlay_ctrl) else {},
            },
            "vision": {
                "frame_id": snap.frame_id,
                "timestamp": snap.timestamp,
                "capture_ms": snap.capture_ms,
                "track_ms": snap.track_ms,
                "capture_method": snap.capture_method,
                "window_found": snap.window_found,
                "window_title": snap.window_title,
                "viewport_rect": snap.viewport_screen_rect,
                "mode": snap.mode,
                "active_area_id": snap.active_area_id,
                "active_area_name": snap.active_area_name,
                "player_known": snap.player_known,
                "player_wx": snap.player_wx,
                "player_wz": snap.player_wz,
                "player_npx": snap.player_npx,
                "player_npy": snap.player_npy,
                "player_z7x": snap.player_z7x,
                "player_z7y": snap.player_z7y,
                "player_heading_deg": snap.player_heading_deg,
                "minimap_confidence": snap.minimap_confidence,
                "big_map_view": view_dict,
                "recent_toasts": list(snap.recent_toasts),
                "nearby_candidates": list(snap.nearby_candidates),
                "overlay_interactive": overlay_interactive,
                "overlay_gps_draw": overlay_gps_draw,
            },
        }
        if not unchanged:
            payload["pois"] = pois
            payload["stats"] = stats
        return JSONResponse(payload)

    @app.get("/api/filters")
    async def api_get_filters() -> JSONResponse:
        return JSONResponse({**metadata(), "filters": db.get_filter_state(), "state_version": db.state_version})

    @app.post("/api/update/check")
    def api_check_update() -> JSONResponse:
        res = update_checker.check_for_update(db, automatic=False)
        return JSONResponse({
            "ok": True,
            "status": res.status,
            "current_version": APP_VERSION,
            "update_available": update_checker.get_cached_update(db),
        })

    def check_revision(revision):
        if revision is not None and revision != db.profile_revision:
            raise HTTPException(status_code=409, detail="账号已切换，请刷新后重试")

    def check_footprint(area_id, revision):
        if not modules.is_enabled("sweep_footprint") or (area_id is not None and area_id not in db.areas):
            raise HTTPException(status_code=404, detail="足迹图层或区域不可用")
        check_revision(revision)

    @app.get("/api/footprint")
    def api_footprint(area_id: int, profile_revision: int | None = None):
        with db.profile_access():
            check_footprint(area_id, profile_revision)
            tracker, revision = db.footprint_tracker, db.profile_revision
        result = tracker.snapshot(area_id)
        check_revision(revision)
        return JSONResponse({**result, "profile_revision": revision})

    @app.post("/api/footprint/clear")
    def api_clear_footprint(area_id: int | None = None, profile_revision: int | None = None):
        with db.profile_access():
            check_footprint(area_id, profile_revision)
            db.clear_footprint(area_id)
            return {"ok": True, "footprint_version": db.footprint_tracker.version}

    # Synchronous handlers use FastAPI's thread pool. A slow Worker must never
    # stall the map's live polling or hold the account lock during network I/O.
    @app.get("/api/workshop/routes")
    def workshop_routes(area: str = "all", tag: str = "all", q: str = "", sort: str = "popular",
                        page: int = 1, limit: int = 20):
        return workshop.list_routes(db, area, tag, q, sort, page, limit)

    @app.get("/api/workshop/quota")
    def workshop_quota():
        return workshop.quota(db)

    @app.post("/api/workshop/routes", status_code=201)
    def workshop_publish(payload: dict, profile_revision: int | None = None):
        with db.profile_access():
            check_revision(profile_revision)
            snapshot = gps_nav.get_snapshot()
        return workshop.publish(db, payload, snapshot)

    @app.get("/api/workshop/routes/{route_id}")
    def workshop_detail(route_id: str):
        return workshop.fetch_route(db, route_id)

    @app.post("/api/workshop/routes/{route_id}/load")
    def workshop_load(route_id: str, profile_revision: int | None = None):
        with db.profile_access():
            check_revision(profile_revision)
            revision = db.profile_revision
        result = workshop.fetch_route(db, route_id, download=True)
        with db.profile_access():
            check_revision(revision)
            snapshot = workshop.activate_route(db, gps_nav, result["route"])
        return {"ok": True, "downloads": result.get("downloads"), "gps": snapshot.to_api_dict()}

    @app.get("/api/workshop/mine")
    def workshop_mine(page: int = 1, limit: int = 50):
        return workshop_author_mod.list_my_routes(db, page=page, limit=limit)

    @app.put("/api/workshop/routes/{route_id}")
    def workshop_author_update(route_id: str, payload: dict, profile_revision: int | None = None):
        with db.profile_access():
            check_revision(profile_revision)
            snapshot = gps_nav.get_snapshot()
        return workshop_author_mod.update_my_route(db, route_id, payload, snapshot=snapshot)

    @app.delete("/api/workshop/routes/{route_id}")
    def workshop_author_delete(route_id: str):
        return workshop_author_mod.delete_my_route(db, route_id)

    @app.post("/api/filters")
    async def api_update_filters(req: FilterUpdateReq, profile_revision: int | None = None) -> JSONResponse:
        with db.profile_access():
            check_revision(profile_revision)
            try:
                changes = req.model_dump(exclude_none=True)
                for module_id, fields in MODULE_SETTINGS.items():
                    if changes.keys() & fields.keys() and not modules.is_enabled(module_id):
                        raise HTTPException(status_code=404, detail="功能未启用")
                db.update_filters(**changes)
            except ValueError as error:
                raise HTTPException(status_code=422, detail=str(error)) from error
            return JSONResponse({"ok": True, **metadata(), "filters": db.get_filter_state(), "state_version": db.state_version})

    @app.post("/api/poi/toggle")
    async def api_toggle_poi(req: PoiToggleReq, profile_revision: int | None = None) -> JSONResponse:
        if req.poi_id not in db.poi_by_id:
            raise HTTPException(status_code=404, detail="POI not found")
        with db.profile_access():
            check_revision(profile_revision)
            if req.done is None:
                new_state = db.toggle_done(req.poi_id)
            elif req.done:
                db.mark_done(req.poi_id, source="manual")
                new_state = True
            else:
                db.unmark_done(req.poi_id)
                new_state = False
            return JSONResponse({"ok": True, "poi_id": req.poi_id, "done": new_state, "state_version": db.state_version})

    @app.post("/api/auto/undo")
    async def api_undo_auto(profile_revision: int | None = None) -> JSONResponse:
        with db.profile_access():
            check_revision(profile_revision)
            rec = db.undo_last_auto()
        if rec:
            engine.notify_undo(str(rec.get("poi_id", "")))
            engine.push_toast("已撤销最近核销", f"{rec.get('name', '')} 已恢复为未完成", kind="undo")
        return JSONResponse({"ok": rec is not None, "restored": rec, "state_version": db.state_version})

    @app.post("/api/overlay/toggle_interactive")
    async def api_toggle_overlay_interactive(req: InteractiveReq | None = None) -> JSONResponse:
        desired = req.desired if req is not None else None
        if overlay_ctrl and "set_interactive" in overlay_ctrl:
            state = bool(overlay_ctrl["set_interactive"](desired))
            return JSONResponse({"ok": True, "interactive": state})
        if overlay_ctrl and "toggle_interactive" in overlay_ctrl:
            state = bool(overlay_ctrl["toggle_interactive"]())
            return JSONResponse({"ok": True, "interactive": state})
        return JSONResponse({"ok": False, "interactive": False})

    def gps_gate(module_id: str):
        # Check on each request, including requests with invalid or missing fields.
        def check():
            if not modules.is_enabled(module_id):
                raise HTTPException(status_code=404, detail="该路线模块未启用")
        return [Depends(check)]

    def gps_change(operation, *args, **kwargs) -> JSONResponse:
        try:
            state = operation(gps_nav, *args, **kwargs)
        except (ValueError, IndexError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except OSError as exc:
            raise HTTPException(status_code=500, detail="路线保存失败，请检查本地存档目录") from exc
        return JSONResponse({"ok": True, "gps": state.to_api_dict()})

    @app.post("/api/gps/reverse", dependencies=gps_gate("route_reverse"))
    async def api_gps_reverse() -> JSONResponse:
        from .modules.route_reverse import reverse_route_state
        return gps_change(reverse_route_state)

    @app.post("/api/gps/editing", dependencies=gps_gate("route_editing"))
    async def api_gps_editing(req: GpsEditingReq) -> JSONResponse:
        gps_nav.set_editing_mode(req.enabled, source="web:" + req.client_id)
        return JSONResponse({"ok": True, "editing": gps_nav.editing_mode})

    @app.post("/api/gps/rename", dependencies=gps_gate("route_editing"))
    async def api_gps_rename(req: GpsRenameReq) -> JSONResponse:
        from .modules.route_editing import rename_route
        return gps_change(rename_route, **req.model_dump())

    @app.post("/api/gps/waypoint/move", dependencies=gps_gate("route_editing"))
    async def api_gps_move(req: GpsMoveReq) -> JSONResponse:
        from .modules.route_editing import move_waypoint
        return gps_change(move_waypoint, **req.model_dump())

    @app.post("/api/gps/waypoint/delete", dependencies=gps_gate("route_editing"))
    async def api_gps_delete_waypoint(req: GpsDeleteWaypointReq) -> JSONResponse:
        from .modules.route_editing import delete_waypoint
        return gps_change(delete_waypoint, **req.model_dump())

    @app.post("/api/gps/waypoint/insert", dependencies=gps_gate("route_editing"))
    async def api_gps_insert(req: GpsInsertReq) -> JSONResponse:
        from .modules.route_editing import insert_waypoint
        return gps_change(insert_waypoint, **req.model_dump())

    @app.post("/api/gps/segment/break", dependencies=gps_gate("route_segments"))
    async def api_gps_segment_break(req: GpsSegmentBreakReq | None = None) -> JSONResponse:
        from .modules.route_segments import break_segment
        return gps_change(break_segment, **(req or GpsSegmentBreakReq()).model_dump())

    @app.post("/api/gps/segment/select", dependencies=gps_gate("route_segments"))
    async def api_gps_segment_select(req: GpsSegmentSelectReq) -> JSONResponse:
        from .modules.route_segments import select_segment
        return gps_change(select_segment, **req.model_dump())

    @app.post("/api/gps/add")
    async def api_gps_add(req: GpsAddReq) -> JSONResponse:
        if req.new_segment and not modules.is_enabled("route_segments"):
            raise HTTPException(status_code=404, detail="路线分段模块未启用")
        if req.area_id not in db.areas and not (req.poi_id and req.poi_id in db.poi_by_id):
            raise HTTPException(status_code=400, detail="Invalid area")
        previous = gps_nav.get_snapshot()
        if (req.new_segment or previous.segment_break_pending) and modules.is_enabled("route_segments"):
            area = db.poi_by_id[req.poi_id].area_id if req.poi_id and req.poi_id in db.poi_by_id else req.area_id
            if previous.area_id is not None and previous.area_id != area:
                raise HTTPException(status_code=400, detail="请在当前路线所在地图添加分段")
        if req.poi_id and req.poi_id in db.poi_by_id:
            p = db.poi_by_id[req.poi_id]
            wp = gps_nav.add_waypoint_world(
                p.area_id, p.world_x, p.world_z, label=p.name, poi_id=p.id,
                fork_if_completed=req.fork_if_completed, new_segment=req.new_segment,
            )
        else:
            snap_r = 28.0 if req.snap else 0.0
            wp = gps_nav.add_waypoint_native(
                req.area_id, req.npx, req.npy, snap_poi_radius_px=snap_r, visible_only=True,
                fork_if_completed=req.fork_if_completed, new_segment=req.new_segment,
            )
        if previous.completed and req.fork_if_completed and gps_nav.get_snapshot().route_id != previous.route_id:
            cur_s = gps_nav.get_snapshot()
            engine.push_toast(f"已开启独立新线 · {cur_s.route_name}", "上一条完赛路线已自动保存，可随时切回重跑", kind="gps_step")
        return JSONResponse({"ok": wp is not None, "gps": gps_nav.to_api_dict()})

    @app.post("/api/gps/skip")
    async def api_gps_skip() -> JSONResponse:
        state = skip_with_toast(gps_nav, engine)
        return JSONResponse({"ok": state is not None, "gps": (state or gps_nav.get_snapshot()).to_api_dict()})

    @app.post("/api/gps/restart")
    async def api_gps_restart() -> JSONResponse:
        ok = gps_nav.restart_route()
        if ok:
            cur_s = gps_nav.get_snapshot()
            engine.push_toast(f"已从 #1 起点重跑 · {cur_s.route_name}", f"共 {len(cur_s.waypoints)} 站领航已重新激活", kind="gps_step")
        return JSONResponse({"ok": ok, "gps": gps_nav.to_api_dict()})

    @app.post("/api/gps/new")
    async def api_gps_new(req: GpsNewRouteReq | None = None) -> JSONResponse:
        rname = req.name if req is not None else ""
        gs = gps_nav.start_new_route(rname)
        engine.push_toast(f"已新建独立路线 · {gs.route_name}", "旧路线已独立保留，请点击地图添加 #1 起点", kind="gps_step")
        return JSONResponse({"ok": True, "gps": gps_nav.to_api_dict()})

    @app.post("/api/gps/switch")
    async def api_gps_switch(req: GpsSwitchReq) -> JSONResponse:
        target: str | int = req.route_id if (req.route_id is not None and req.route_id != "") else req.step
        ok = gps_nav.switch_route(target, restart_if_completed=req.restart_if_completed)
        return JSONResponse({"ok": ok, "gps": gps_nav.to_api_dict()})

    @app.post("/api/gps/delete")
    async def api_gps_delete() -> JSONResponse:
        gps_nav.delete_current_route()
        return JSONResponse({"ok": True, "gps": gps_nav.to_api_dict()})

    @app.post("/api/gps/undo")
    async def api_gps_undo() -> JSONResponse:
        removed = gps_nav.pop_last_waypoint()
        return JSONResponse({"ok": removed is not None, "gps": gps_nav.to_api_dict()})

    @app.post("/api/gps/clear")
    async def api_gps_clear() -> JSONResponse:
        gps_nav.delete_current_route()
        return JSONResponse({"ok": True, "gps": gps_nav.to_api_dict()})

    @app.post("/api/gps/active")
    async def api_gps_set_active(req: GpsActiveReq) -> JSONResponse:
        ok = gps_nav.set_active_index(req.index)
        return JSONResponse({"ok": ok, "gps": gps_nav.to_api_dict()})

    @app.post("/api/gps/from_route")
    async def api_gps_from_route(req: GpsPresetReq) -> JSONResponse:
        try:
            gs = gps_nav.load_preset_route(req.area_id, req.route_index, req.stroke_index)
        except IndexError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return JSONResponse({"ok": bool(gs.waypoints), "loaded_count": len(gs.waypoints), "gps": gs.to_api_dict()})

    return app
