"""On-demand route workshop transport, publication rules and GPS import."""
from __future__ import annotations

from http.client import HTTPException
import json
import os
import re
import unicodedata
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, build_opener
from uuid import uuid4

from . import update_checker
from .app_meta import APP_VERSION


WORKSHOP_API_URL = ""
TAGS = ("每日宝箱", "闪光奇波", "扫图", "采集")
FIELDS = {"title": ("路线标题", 2, 30), "author": ("署名昵称", 1, 16), "summary": ("简短说明", 0, 100)}
# Shared with the browser through the local bootstrap. Patterns use the common
# subset of Python and JavaScript regular expressions, after NFKC normalization.
CONTENT_RULES = (
    (r"https?[:/]|[a-z][a-z0-9+.-]*://|www\.|"
     r"\.(?:com|cn|cc|net|org|gg|me|top|xyz|io|tv|live|vip|icu|site|link|ly|co|app|dev|中国|公司|网络)|"
     r"[a-z0-9\u00a1-\uffff-]+\.[a-z]{2,63}|(?:[0-9]{1,3}\.){3}[0-9]{1,3}|[\w.+-]+@[\w.-]+",
     "请移除网址、域名或短链"),
    (r"qq|扣扣|企鹅号|群号|群聊|进群|加群|入群|交流群|微信|微[信芯]号?|薇信|威信|加微|vx|v信|"
     r"频道|discord|telegram|wechat|weixin|whatsapp|t\.me|tg|淘宝|闲鱼|代练|收费|付费|私聊|私信|联系方式|"
     r"(?:[0-9][-_.·()]*){5,}", "请移除联系方式、群号或交易引流信息"),
    (r"色情|成人视频|约炮|裸聊|赌博|博彩|赌球|毒品|贩毒|吸毒|诈骗|外挂|傻逼|煞笔|操你|妈的|去死|"
     r"fuck|shit|bitch|porn|casino|nigger", "含有不适合公开发布的词语"),
)
_COMPILED_RULES = [(re.compile(pattern), message) for pattern, message in CONTENT_RULES]
_MAX_RESPONSE = 1_048_576


class WorkshopError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code


def invalid(message):
    return WorkshopError(400, "invalid_route", message)


def bad_response():
    return WorkshopError(502, "bad_response", "工坊返回的数据不完整，请重试")


def service_url(workshop_url, update_url=""):
    """An explicit base may have a path. An update endpoint contributes only its origin."""
    value = workshop_url or update_url
    if not value:
        return ""
    try:
        url = update_checker._web_url(value)
        _ = url.port  # Reject malformed ports before making a request.
        if workshop_url and (url.query or url.fragment):
            raise ValueError
    except ValueError:
        raise WorkshopError(503, "configuration", "工坊地址配置无效，请检查服务设置") from None
    return url._replace(path=url.path.rstrip("/") if workshop_url else "", query="", fragment="").geturl()


def base_url():
    if os.environ.get("AP_DISABLE_WORKSHOP") == "1":
        raise WorkshopError(503, "disabled", "创意工坊已关闭，仍可离线使用星图")
    url = service_url(os.environ.get("AP_WORKSHOP_API_URL") or WORKSHOP_API_URL,
                      os.environ.get("AP_UPDATE_CHECK_URL") or update_checker.UPDATE_CHECK_URL)
    if not url:
        raise WorkshopError(503, "unconfigured", "尚未配置工坊服务，可继续使用离线星图")
    return url


def route_id(value):
    if type(value) not in (str, int) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", str(value)):
        raise invalid("路线编号无效")
    return str(value)


def request_json(method, url, *, payload=None, headers=None):
    data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode() if payload is not None else None
    request = Request(url, data=data, method=method,
                      headers={"Accept": "application/json",
                               "User-Agent": f"XingtuDesktop/{APP_VERSION.lstrip('v')}",
                               **({"Content-Type": "application/json"} if data else {}),
                               **(headers or {})})
    try:
        with build_opener(update_checker._NoRedirect()).open(request, timeout=6) as response:
            if method == "DELETE" and response.status == 204:
                return {"ok": True}
            raw = response.read(_MAX_RESPONSE + 1)
        if len(raw) > _MAX_RESPONSE:
            raise bad_response()
        result = json.loads(raw)
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise bad_response()
        return result
    except HTTPError as exc:
        with exc:
            status = exc.code
            try:
                error = json.loads(exc.read(4096))
            except (ValueError, OSError, HTTPException, RecursionError):
                error = {}
        messages = {400: "路线未通过工坊校验，请检查后重试", 401: "管理密钥无效", 403: "工坊拒绝了这次操作",
                    404: "这条路线已下架或不存在", 429: "今日上传次数已用完，请明天再来"}
        code = error.get("code") if isinstance(error, dict) else None
        safe_code = code if isinstance(code, str) and re.fullmatch(r"[a-zA-Z0-9_]{1,64}", code) else "remote_error"
        raise WorkshopError(status if status in messages else 502, safe_code,
                            messages.get(status, "暂时无法连接工坊，请稍后重试")) from None
    except (OSError, HTTPException):
        raise WorkshopError(503, "unavailable", "暂时连不上创意工坊，请检查网络后重试") from None
    except (ValueError, RecursionError):
        raise bad_response() from None


def checked_text(name, value):
    label, minimum, maximum = FIELDS[name]
    if not isinstance(value, str) or not minimum <= len(value.strip()) <= maximum:
        raise invalid(f"{label}须为 {minimum}～{maximum} 字")
    value = value.strip()
    normal = unicodedata.normalize("NFKC", value).lower().replace("。", ".")
    compact = "".join(c for c in normal if not c.isspace() and unicodedata.category(c) != "Cf")
    for pattern, message in _COMPILED_RULES:
        if pattern.search(compact):
            raise invalid(f"{label}：{message}")
    if any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} and c != "\n" for c in value):
        raise invalid(f"{label}含有不可见字符")
    return value


def checked_stops(db, area_id, stops):
    import cv2
    import numpy as np

    area = db.areas.get(area_id) if type(area_id) is int else None
    if not area or area.is_home or len(area.boundary_z7) < 3:
        raise invalid("请选择有效的地图区域")
    if not isinstance(stops, list) or not 2 <= len(stops) <= 200:
        raise invalid("路线须包含 2～200 站")
    polygon = np.asarray(area.boundary_z7, dtype=np.float32)
    # Same native -> Z7 transform and strict interior as gps_router.safe_native_points.
    # Publication rejects exterior vertices instead of repairing someone else's path.
    offset = 3072 if area_id == 200000 else 0
    result = []
    for index, stop in enumerate(stops, 1):
        if isinstance(stop, dict):
            if stop.get("area_id", area_id) != area_id:
                raise invalid(f"第 {index} 站与路线区域不一致")
            x, y = stop.get("x", stop.get("npx")), stop.get("y", stop.get("npy"))
        elif isinstance(stop, list) and len(stop) == 2:
            x, y = stop
        else:
            raise invalid(f"第 {index} 站缺少地图坐标")
        if not (type(x) in (int, float) and type(y) in (int, float)
                and 0 <= x < area.projection.width and 0 <= y < area.projection.height
                and cv2.pointPolygonTest(polygon, (x + offset, y + offset), False) > 0):
            raise invalid(f"第 {index} 站超出地图边界或坐标无效")
        result.append({"x": x, "y": y})
    return result


def public_fields(db, raw):
    fields = {key: checked_text(key, raw.get(key, "")) for key in FIELDS}
    tags = raw.get("tags", [])
    if not isinstance(tags, list) or len(tags) > len(TAGS) or any(t not in TAGS for t in tags):
        raise invalid("请选择工坊提供的分类标签")
    area_id = raw.get("area_id")
    return {**fields, "area_id": area_id, "tags": list(dict.fromkeys(tags)),
            "stops": checked_stops(db, area_id, raw.get("stops"))}


def device_id(db):
    if not re.fullmatch(r"[a-f0-9]{32}", db.install_id or ""):
        raise WorkshopError(503, "device_id", "本地匿名编号不可用，请检查存档目录后重试")
    return db.install_id


def list_routes(db, area, tag, q, sort, page, limit):
    if area != "all" and area not in {str(a.area_id) for a in db.areas.values() if not a.is_home}:
        raise invalid("筛选区域无效")
    if tag not in ("all", *TAGS) or sort not in ("popular", "latest") or page < 1 or not 1 <= limit <= 100:
        raise invalid("筛选条件或页码无效")
    query = urlencode(dict(area=area, tag=tag, q=q.strip(), sort=sort, page=page, limit=limit))
    result = request_json("GET", f"{base_url()}/v1/workshop/routes?{query}")
    items = result.get("items")
    if (not isinstance(items, list) or len(items) > limit or not isinstance(result.get("has_more"), bool)
            or any(type(result.get(k)) is not int for k in ("page", "limit", "total"))):
        raise bad_response()
    for row in items:
        if (not isinstance(row, dict) or type(row.get("id")) not in (int, str)
                or any(not isinstance(row.get(k), str) for k in ("title", "author", "summary", "area_name"))
                or any(type(row.get(k)) is not int for k in ("stop_count", "downloads", "area_id"))
                or not isinstance(row.get("tags"), list)):
            raise bad_response()
    return result


def quota(db):
    result = request_json("GET", f"{base_url()}/v1/workshop/quota?" + urlencode({"cid": device_id(db)}))
    if any(type(result.get(k)) is not int or result[k] < 0 for k in ("daily_limit", "used", "remaining")):
        raise bad_response()
    return result


def publish(db, raw, snapshot=None):
    payload = public_fields(db, raw)
    if "source_route_id" in raw and (
        snapshot is None or snapshot.route_id != raw["source_route_id"] or snapshot.area_id != payload["area_id"]
        or snapshot.route_name.startswith("预设·") or snapshot.route_id.startswith("workshop_")
        or payload["stops"] != [{"x": p.npx, "y": p.npy} for p in snapshot.waypoints]
    ):
        raise WorkshopError(409, "route_changed", "当前路线已更改，请重新打开上传浮层")
    return request_json("POST", f"{base_url()}/v1/workshop/routes", payload={**payload, "cid": device_id(db)})


def fetch_route(db, identifier, *, download=False):
    identifier = route_id(identifier)
    url = f"{base_url()}/v1/workshop/routes/{identifier}"
    result = request_json("POST" if download else "GET", url + ("/download" if download else ""))
    raw = result.get("route")
    if not isinstance(raw, dict) or str(raw.get("id")) != identifier:
        raise bad_response()
    try:
        fields = public_fields(db, raw)
    except WorkshopError:
        raise WorkshopError(502, "invalid_remote_route", "工坊路线内容或站点未通过校验") from None
    if raw.get("stop_count") != len(fields["stops"]):
        raise bad_response()
    return {**result, "route": {**raw, **fields}}


def activate_route(db, gps, route):
    from .gps_router import GpsSavedRoute, GpsWaypoint

    aid = route["area_id"]
    projection = db.areas[aid].projection
    waypoints = tuple(GpsWaypoint(uuid4().hex, aid, *projection.pixel_to_world(p["x"], p["y"]), p["x"], p["y"])
                      for p in route["stops"])
    local_id = "workshop_" + route_id(route["id"])
    # Use the navigator's single atomic save, preserving the previous cursor.
    # Remote IDs distinguish identical titles and keep repeated loads in one slot.
    with gps._lock:
        state = gps.get_snapshot()
        kept = tuple(r for r in state.saved_routes if r.route_id != local_id)
        if state.waypoints and state.route_id != local_id:
            kept += (GpsSavedRoute(state.route_id, state.route_name, state.area_id, state.active_idx, state.waypoints),)
        try:
            return gps._publish(waypoints, 0, route_id=local_id, route_name=route["title"], saved_routes=kept)
        except OSError:
            raise WorkshopError(500, "save_failed", "GPS 路线保存失败，请检查存档目录后重试") from None
