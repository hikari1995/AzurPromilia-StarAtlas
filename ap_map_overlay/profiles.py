"""Validation at the boundary between local progress and portable, untrusted JSON."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re

from .hotkeys import validate_hotkeys

SCHEMA = "xingtu.profile"
VERSION = 4
DEFAULT_LANE_OPACITY = .75
BEIJING = timezone(timedelta(hours=8))


def daily_reset_key(now: datetime | None = None) -> str:
    now = now or datetime.now(BEIJING)
    local = now.astimezone(BEIJING) if now.tzinfo else now.replace(tzinfo=BEIJING)
    return (local - timedelta(hours=4)).date().isoformat()


def profile_name(name: str) -> str:
    if (not isinstance(name, str) or not 1 <= len(name.strip()) <= 32
            or not name.strip().isprintable() or re.search(r"[\x00-\x1f]", name)):
        raise ValueError("账号名需为 1 至 32 个可显示字符")
    return name.strip()


def capture_settings(values: dict) -> dict:
    mode = values.get("capture_mode", "auto")
    title, cls = values.get("capture_target_title", ""), values.get("capture_target_class", "")
    if (mode not in ("auto", "manual") or not all(isinstance(v, str) and "\0" not in v for v in (title, cls))
            or len(title) > 4096 or len(cls) > 256 or (mode == "manual" and not (title.strip() and cls.strip()))):
        raise ValueError("请选择有效的目标窗口")
    return dict(capture_mode=mode, capture_target_title=title, capture_target_class=cls)


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def lane_opacity(value) -> float:
    if type(value) not in (int, float) or (type(value) is float and not math.isfinite(value)):
        raise ValueError("航道透明度须为有限数值")
    return float(max(.15, min(1., value)))


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("档案包含重复字段")
    return result


def load_bundle(path: Path, defaults: dict, groups: dict) -> tuple[str, dict]:
    if path.stat().st_size > 32 * 1024 * 1024:
        raise ValueError("档案文件超过 32 MB")
    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique)
        if (not isinstance(doc, dict) or doc.get("schema") != SCHEMA
                or type(doc.get("version")) is not int or doc["version"] not in (1, 2, 3, VERSION)):
            raise ValueError("不支持的档案格式或版本")
        name = profile_name(doc["name"])
        settings, progress = doc["settings"], doc["progress"]
        if isinstance(settings, dict):
            if doc["version"] < 4:
                settings.setdefault("minimap_lane_opacity", DEFAULT_LANE_OPACITY)
                settings.setdefault("selected_kibo_species", [])
            if "minimap_lane_opacity" in settings:
                settings["minimap_lane_opacity"] = lane_opacity(settings["minimap_lane_opacity"])
        if doc["version"] < 3 and isinstance(settings, dict):
            settings.setdefault("minimap_lane_enabled", defaults["minimap_lane_enabled"])
        if doc["version"] == 1 and isinstance(settings, dict):
            compass_keys = {"star_compass_enabled", "special_kibo_radar_enabled"}
            if set(settings) != set(defaults) - compass_keys:
                raise ValueError("旧版档案设置字段不完整")
            settings.update({k: defaults[k] for k in compass_keys})
        if not isinstance(settings, dict) or set(settings) != set(defaults):
            raise ValueError("档案设置字段不完整")
        for k, v in defaults.items():
            if type(settings[k]) is not type(v):
                raise ValueError("档案设置类型有误")
        if any(not isinstance(g, str) or g not in groups for g in settings["active_groups"]):
            raise ValueError("档案包含未知图层")
        settings.update(validate_hotkeys(settings))
        settings.update(capture_settings(settings))
        key = progress["daily_chest_reset_key"]
        if date.fromisoformat(key).isoformat() != key or key > daily_reset_key():
            raise ValueError("每日宝箱日期有误")
        done, undone, history = (progress[k] for k in ("done_map", "verified_undone", "auto_history"))
        if not isinstance(done, dict) or not isinstance(undone, dict) or not isinstance(history, list):
            raise ValueError("探索记录格式有误")
        for pid, rec in done.items():
            if (not pid or not isinstance(rec, dict) or rec.get("poi_id") != pid
                    or not isinstance(rec.get("name"), str) or not isinstance(rec.get("source"), str)
                    or not _finite(rec.get("ts")) or not isinstance(rec.get("category_label"), str)
                    or type(rec.get("area_id")) is not int
                    or (rec.get("distance_m") is not None and not _finite(rec["distance_m"]))):
                raise ValueError("完成记录有误")
        if any(not pid or pid in done or not _finite(ts) for pid, ts in undone.items()):
            raise ValueError("未完成标记有误")
        seen = set()
        for rec in history:
            pid = rec["poi_id"]
            if pid in seen or rec != done.get(pid) or rec["source"] not in ("auto_minimap", "manual_hotkey"):
                raise ValueError("撤销历史与进度不符")
            seen.add(pid)
        result = dict(settings, done_map=done, verified_undone=undone,
                      auto_history=history, daily_chest_reset_key=key)
        # Reject unpaired UTF-16 surrogates and non-finite extension values before any write.
        json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return name, result
    except (TypeError, KeyError, OverflowError, RecursionError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("档案内容不完整或 JSON 已损坏") from exc
