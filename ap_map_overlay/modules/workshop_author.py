"""Independent module: workshop author self-service update & delete (workshop_author_manage).

Uses the existing persistent anonymous device id (``db.install_id``) matched
against ``workshop_routes.cid_hash`` on the Worker, so routes published by
earlier versions on the same device can also be managed without adding logins.
"""
from __future__ import annotations

from urllib.parse import urlencode

from .. import workshop_client as ws
from ..feature_modules import is_enabled

MODULE_ID = "workshop_author_manage"


def ensure_enabled() -> None:
    if not is_enabled(MODULE_ID):
        raise ws.WorkshopError(404, "module_disabled", "工坊作者管理模块未启用")


def list_my_routes(db, page: int = 1, limit: int = 50) -> dict:
    ensure_enabled()
    if page < 1 or not 1 <= limit <= 100:
        raise ws.invalid("分页参数无效")
    query = urlencode({"mine": "1", "cid": ws.device_id(db), "page": page, "limit": limit, "sort": "latest"})
    result = ws.request_json("GET", f"{ws.base_url()}/v1/workshop/routes?{query}")
    items = result.get("items")
    if (
        not isinstance(items, list)
        or len(items) > limit
        or not isinstance(result.get("has_more"), bool)
        or any(type(result.get(k)) is not int for k in ("page", "limit", "total"))
    ):
        raise ws.bad_response()
    return result


def update_my_route(db, identifier: str, raw: dict, snapshot=None) -> dict:
    ensure_enabled()
    rid = ws.route_id(identifier)
    if not isinstance(raw, dict):
        raise ws.invalid("请求内容格式无效")
    payload: dict = {"cid": ws.device_id(db)}
    for key in ws.FIELDS:
        if key in raw and raw[key] is not None:
            payload[key] = ws.checked_text(key, raw[key])
    if "tags" in raw and raw["tags"] is not None:
        tags = raw["tags"]
        if not isinstance(tags, list) or len(tags) > len(ws.TAGS) or any(t not in ws.TAGS for t in tags):
            raise ws.invalid("请选择工坊提供的分类标签")
        payload["tags"] = list(dict.fromkeys(tags))
    if raw.get("replace_stops"):
        if snapshot is None or not snapshot.waypoints or snapshot.area_id is None:
            raise ws.invalid("当前没有可用于替换的手绘路线（至少需要 2 站）")
        if snapshot.route_name.startswith("预设·") or snapshot.route_id.startswith("workshop_"):
            raise ws.invalid("请先切换到自己绘制的路线后再替换站点")
        stops = [{"x": p.npx, "y": p.npy} for p in snapshot.waypoints]
        payload["area_id"] = snapshot.area_id
        payload["stops"] = ws.checked_stops(db, snapshot.area_id, stops)
    elif "stops" in raw and raw["stops"] is not None:
        area_id = raw.get("area_id")
        payload["area_id"] = area_id
        payload["stops"] = ws.checked_stops(db, area_id, raw["stops"])
    return ws.request_json("PUT", f"{ws.base_url()}/v1/workshop/routes/{rid}", payload=payload)


def delete_my_route(db, identifier: str) -> dict:
    ensure_enabled()
    rid = ws.route_id(identifier)
    return ws.request_json(
        "DELETE",
        f"{ws.base_url()}/v1/workshop/routes/{rid}",
        headers={"X-Xingtu-Cid": ws.device_id(db)},
    )
