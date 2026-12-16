"""Offline POI database, coordinate projection, route loader, native game icon resolver, and atomic tri-state progress store."""

from __future__ import annotations

import base64
from collections import Counter
from collections.abc import Collection
from contextlib import contextmanager
from dataclasses import dataclass, field
import gzip
import json
import math
import os
from pathlib import Path
import re
import shutil
import threading
import time
import uuid
from typing import Any

import numpy as np

import logging
from . import diagnostics, profiles
from .feature_modules import is_enabled
from .modules.sweep_footprint import SweepFootprintTracker
from .hotkeys import DEFAULT_HOTKEYS, validate_hotkeys
from .profiles import daily_reset_key
from .app_meta import APP_VERSION, STATIC_DIR, resource_root, state_dir

log = logging.getLogger(__name__)

STATE_DIR = state_dir()
PROJECT_ROOT = STATE_DIR.parent
RAW_APBM_DIR = resource_root() / "raw_apbm"
NATIVE_ATLAS_DIR = resource_root() / "native_atlas"
KIBO_PIXEL_DIR = STATIC_DIR / "assets" / "kibo_pixels"
COLLECT_ICON_DIR = STATIC_DIR / "assets" / "collect_icons"
_COLLECT_EXCLUDED_NAMES = frozenset({"树根障碍", "巨石", "焰哞哞的红果", "巨大金麦"})

AREA_KEY_TO_ID = {
    "xysg": 100000,
    "fls": 101000,
    "xll": 200000,
}
AREA_ID_TO_KEY = {v: k for k, v in AREA_KEY_TO_ID.items()}

# 100% verified 1-to-1 portrait mapping for all 27 world bosses in Azur Promilia
BOSS_PORTRAIT_ICONS: dict[str, str] = {
    "羊面悍狼": "game/mapnode_310054.png",
    "巨刺凶鸟": "game/mapnode_320007.png",
    "星鳐": "game/mapnode_320008.png",
    "炎晶甲": "game/mapnode_320009.png",
    "菜鸡": "game/mapnode_320010.png",
    "晶晶萤": "game/mapnode_320011.png",
    "蓝羽西格尼": "game/mapnode_320012.png",
    "音霸蛙": "game/mapnode_320014.png",
    "火岩卫": "game/mapnode_320015.png",
    "利牙虎": "game/mapnode_320016.png",
    "猎燃狂鲨": "game/mapnode_320017.png",
    "雷冠牦": "game/mapnode_320018.png",
    "菇噜噜": "game/mapnode_320019.png",
    "雷雷云": "game/mapnode_320020.png",
    "环影猴": "game/mapnode_320023.png",
    "铁鬃霸主": "game/mapnode_400062.png",
    "怯影之翼": "game/mapnode_400064.png",
    "森彩灵蝶": "game/mapnode_400065.png",
    "角斗蜥": "game/mapnode_400069.png",
    "钻山蜥": "game/mapnode_400074.png",
    "幻域兽·柯瑞夏": "game/mapnode_400079.png",
    "幻域兽·阿玛尔蒂亚": "game/mapnode_400085.png",
    "炎鬃霸主": "game/mapnode_400092.png",
    "森境鹿": "game/mapnode_500209.png",
    "蓝晶刺": "game/mapnode_500715.png",
    "暗夜守望者": "game/mapnode_500816.png",
    "黄羽阿尔比": "game/mapnode_500933.png",
}

# High-value user-facing filter groups (clean Chinese labels, authentic game icons)
FILTER_GROUPS: list[dict[str, Any]] = [
    {
        "id": "kibo_puzzle",
        "label": "奇波解谜",
        "color": "#3CC896",
        "icon": "game/mapnode_playable_02.png",
        "default_on": True,
        "auto_verify_supported": True,
        "categories": ["kibo_puzzle"],
    },
    {
        "id": "chest",
        "label": "宝箱",
        "color": "#E5B85C",
        "icon": "game/mapnode_box.png",
        "default_on": True,
        "auto_verify_supported": True,
        "categories": ["chest"],
    },
    {
        "id": "daily_chest",
        "label": "每日宝箱(候选)",
        "color": "#F7D174",
        "icon": "game/mapnode_firstchest.png",
        "default_on": False,
        "auto_verify_supported": False,
        "categories": ["daily_chest"],
    },
    {
        "id": "astraxiom",
        "label": "星律",
        "color": "#5EC2F2",
        "icon": "game/mapnode_oculus.png",
        "default_on": True,
        "auto_verify_supported": True,
        "categories": ["astraxiom"],
    },
    {
        "id": "wumi",
        "label": "乌咪",
        "color": "#F29F58",
        "icon": "game/mapnode_wumi.png",
        "default_on": True,
        "auto_verify_supported": True,
        "categories": ["wumi"],
    },
    {
        "id": "egg",
        "label": "奇波蛋",
        "color": "#F08CAE",
        "icon": "game/mapnode_kiboegg.png",
        "default_on": True,
        "auto_verify_supported": False,
        "categories": ["egg", "refresh_egg"],
    },
    {
        "id": "boss",
        "label": "首领",
        "color": "#E86A58",
        "icon": "game/mapnode_boss_02.png",
        "default_on": True,
        "auto_verify_supported": False,
        "categories": ["boss"],
    },
    {
        "id": "challenge",
        "label": "机关挑战",
        "color": "#63A8F0",
        "icon": "game/mapnode_playable_01.png",
        "default_on": True,
        "auto_verify_supported": True,
        "categories": ["challenge", "exploration_challenge", "puzzle_thunder", "playable"],
    },
    {
        "id": "capturable_kibo",
        "label": "可抓奇波",
        "color": "#58D1B2",
        "icon": "kibo.png",
        "default_on": False,
        "auto_verify_supported": False,
        "categories": ["capturable_kibo", "kibo_spawn"],
    },
    {
        "id": "explore_misc",
        "label": "观景与阅读",
        "color": "#9DB4C8",
        "icon": "viewpoint.png",
        "default_on": False,
        "auto_verify_supported": False,
        "categories": [
            "viewpoint",
            "reading",
            "fine_book",
            "letter",
        ],
    },
    {
        "id": "sidequest",
        "label": "支线委托",
        "color": "#82B1FF",
        "icon": "sidequest.png",
        "default_on": False,
        "auto_verify_supported": False,
        "categories": ["sidequest", "commission"],
    },
    {
        "id": "collect",
        "label": "采集物",
        "color": "#88C478",
        "icon": "game/mapnode_picking.png",
        "default_on": False,
        "auto_verify_supported": False,
        "categories": ["collect"],
    },
    {
        "id": "teleport",
        "label": "星脉节点",
        "color": "#DCE7F2",
        "icon": "game/mapnode_csd.png",
        "default_on": False,
        "auto_verify_supported": False,
        "categories": ["teleport"],
    },
]

CATEGORY_TO_GROUP: dict[str, str] = {}
GROUP_META: dict[str, dict[str, Any]] = {}
for _g in FILTER_GROUPS:
    GROUP_META[_g["id"]] = _g
    for _c in _g["categories"]:
        CATEGORY_TO_GROUP[_c] = _g["id"]


@dataclass(frozen=True, slots=True)
class MapProjection:
    width: int
    height: int
    scene_width: float
    scene_height: float
    offset_x: float
    offset_z: float
    rotation_deg: float

    @property
    def scale(self) -> float:
        return self.width / self.scene_width

    def world_to_pixel(self, world_x: float, world_z: float) -> tuple[float, float]:
        dx, dz = world_x - self.offset_x, world_z - self.offset_z
        angle = math.radians(self.rotation_deg)
        c, s = math.cos(angle), math.sin(angle)
        return (
            self.width / 2.0 + self.scale * (c * dx + s * dz),
            self.height / 2.0 - self.scale * (c * dz - s * dx),
        )

    def pixel_to_world(self, px: float, py: float) -> tuple[float, float]:
        rx = (px - self.width / 2.0) / self.scale
        rz = (self.height / 2.0 - py) / self.scale
        angle = math.radians(self.rotation_deg)
        c, s = math.cos(angle), math.sin(angle)
        return self.offset_x + c * rx - s * rz, self.offset_z + s * rx + c * rz


@dataclass(frozen=True, slots=True)
class AreaAtlas:
    area_id: int
    area_key: str
    name: str
    scene_id: int
    is_home: bool
    projection: MapProjection
    native_ref_path: Path
    hd_d2_path: Path | None
    hd_d8_path: Path | None
    boundary_z7: list[tuple[float, float]] = field(default_factory=list)
    subregions: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True)
class PoiEntry:
    id: str
    area_id: int
    category: str
    category_label: str
    group_id: str
    name: str
    world_x: float
    world_y: float
    world_z: float
    native_px: float
    native_py: float
    z7_px: float
    z7_py: float
    tier: str       # "boss_god" | "boss" | "gold" | "silver" | "normal"
    subtitle: str
    icon_rel: str
    species: tuple[str, ...] = ()

    def habitat_species(self, selected: Collection[str]) -> str | None:
        if selected:
            return next((name for name in self.species if name in selected), None)
        return self.species[0] if self.species else None


def split_kibo_species(name: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(s.strip() for s in re.split(r"[、,，/+]+", name) if s.strip()))


def _kibo_species_info(name: str, record: dict) -> dict:
    filename = record.get("file", "")
    pixel = (filename if isinstance(filename, str) and re.fullmatch(r"[0-9]+\.png", filename)
             and (KIBO_PIXEL_DIR / filename).is_file() else None)
    fallback = "game/mapnode_500933.png" if name == "黄羽阿尔比" else "kibo.png"
    if name == "黄羽阿尔比" and not (RAW_APBM_DIR / "maps/poi/icons" / fallback).is_file():
        fallback = "kibo.png"
    return dict(name=name, pixel_file=pixel,
                icon_url=f"/static/assets/kibo_pixels/{pixel}" if pixel else f"/assets/icon/{fallback}",
                e1=record.get("e1", ""), e2=record.get("e2", ""), no=record.get("no", ""))


def _collect_item_info(name: str, record: dict, fallback_icon: str) -> dict:
    filename = record.get("file", "")
    icon_file = (filename if isinstance(filename, str) and re.fullmatch(r"[a-z0-9_]+\.png", filename)
                 and (COLLECT_ICON_DIR / filename).is_file() else None)
    return dict(name=name, icon_file=icon_file,
                icon_url=f"/static/assets/collect_icons/{icon_file}" if icon_file else f"/assets/icon/{fallback_icon}",
                cat=str(record.get("cat") or "其他"))


def _clean_poi_name(category: str, raw_name: str, cat_label: str) -> str:
    """Strip unpacker internal IDs ('玩法 10231', '观景点 · GJ11028', '采集物 2200088', '1') for pure native labels."""
    name = raw_name.strip()
    if not name or name.isdigit():
        return cat_label if (cat_label and not cat_label.isdigit()) else "探索点"
    if category == "refresh_egg" or name == "奇波蛋刷新候选":
        return "奇波蛋"
    if category == "daily_chest" or name == "宝箱刷新候选":
        return "宝箱（刷新点）"
    name = name.replace("-测试玩法", "")
    # Strip trailing '· GJ11028' or numeric IDs like '玩法 10136' / '采集物 1300314'
    name = re.sub(r"\s*[·\-]\s*[A-Za-z]{1,4}\d{3,}$", "", name).strip()
    if re.match(r"^([^\d]+?)\s*\d{2,}$", name):
        prefix = re.sub(r"\s*\d{2,}$", "", name).strip()
        if prefix in ("玩法", "实体", "点位", "机关", "交互点"):
            return cat_label if (cat_label and not cat_label.isdigit()) else "机关挑战"
        return prefix
    return name


def _resolve_icon_and_tier(category: str, group_id: str, name: str, raw_pt: dict[str, Any]) -> tuple[str, str]:
    """Map every POI to authentic unpacked Azur Promilia client icons whenever available."""
    if category == "boss":
        tier = "boss_god" if "幻域兽" in name else "boss"
        if name in BOSS_PORTRAIT_ICONS:
            return BOSS_PORTRAIT_ICONS[name], tier
        entries = ((raw_pt.get("capture") or {}).get("entries")) or []
        pet_id = entries[0].get("petId") if (entries and isinstance(entries[0], dict)) else None
        if pet_id and (RAW_APBM_DIR / f"maps/poi/icons/game/mapnode_{pet_id}.png").is_file():
            return f"game/mapnode_{pet_id}.png", tier
        return ("game/mapnode_godboss_02.png" if tier == "boss_god" else "game/mapnode_boss_02.png"), tier

    if category == "chest":
        if "金" in name or "华丽" in name or "珍贵" in name:
            return "game/mapnode_box.png", "gold"
        if "银" in name or "精致" in name:
            return "game/mapnode_box.png", "silver"
        return "game/mapnode_box.png", "normal"

    if category == "daily_chest":
        return "game/mapnode_firstchest.png", "normal"
    if category == "astraxiom":
        return "game/mapnode_oculus.png", "gold"
    if category == "wumi":
        return "game/mapnode_wumi.png", "normal"
    if category in ("egg", "refresh_egg"):
        return "game/mapnode_kiboegg.png", "normal"
    if category == "kibo_puzzle":
        return "game/mapnode_playable_02.png", "normal"
    if category in ("challenge", "exploration_challenge", "puzzle_thunder", "playable"):
        return "game/mapnode_playable_01.png", "normal"
    if category == "teleport":
        return "game/mapnode_csd.png", "normal"
    if category == "repair_building":
        return "game/build_hud_repair.png", "normal"
    if category in ("reading", "fine_book", "letter"):
        return "reading.png", "normal"
    if category == "viewpoint":
        return "viewpoint.png", "normal"
    if category == "mining_yard":
        return "game/mapnode_collection02.png", "normal"
    if category == "collect":
        if "星辉矿" in name or "晶" in name:
            return "game/mapnode_ore05.png", "normal"
        if "矿" in name:
            return "game/mapnode_ore03.png", "normal"
        if "石" in name or "岩" in name:
            return "game/mapnode_stone03.png", "normal"
        if "树" in name or "木" in name:
            return "game/mapnode_wood03.png", "normal"
        return "game/mapnode_picking.png", "normal"

    meta = GROUP_META.get(group_id)
    return (meta["icon"] if meta else "check.png"), "normal"


def _extract_subtitle(raw_pt: dict[str, Any]) -> str:
    parts: list[str] = []
    cap = raw_pt.get("capture")
    if isinstance(cap, dict):
        entries = cap.get("entries") or []
        if entries and isinstance(entries[0], dict):
            prob_str = entries[0].get("probabilityPercent")
            if prob_str:
                parts.append(str(prob_str))
    pool = raw_pt.get("randomPool")
    if isinstance(pool, dict):
        cand = pool.get("candidateCount")
        sel = pool.get("selectedCount")
        if cand and sel:
            parts.append(f"候选池 {cand} 选 {sel}")
    if raw_pt.get("category") == "refresh_egg":
        parts.append("动态刷新点")
    return " · ".join(parts)


def _keep_sidequest_starts(pois: list[PoiEntry]) -> list[PoiEntry]:
    steps_by_task: dict[tuple[int, str], list[tuple[str, int]]] = {}
    for index, poi in enumerate(pois):
        if poi.group_id != "sidequest":
            continue
        parts = poi.id.split(":", 2)
        if len(parts) == 3 and parts[0] == "task" and parts[1]:
            steps_by_task.setdefault((poi.area_id, parts[1]), []).append((parts[2], index))

    discard = set()
    for steps in steps_by_task.values():
        try:
            _, start = min(steps, key=lambda step: int(step[0]))
        except ValueError:
            _, start = min(steps)  # Textual step labels use lexical order within this task.
        discard.update(index for _, index in steps if index != start)
    return [poi for index, poi in enumerate(pois) if index not in discard]


class MapDatabase:
    """Loads offline map atlases, POIs and routes, and manages thread-safe atomic user progress."""

    def __init__(self, *, state_file: Path | None = None) -> None:
        self._lock = threading.RLock()
        self.areas: dict[int, AreaAtlas] = {}
        self.pois_by_area: dict[int, list[PoiEntry]] = {}
        self.kibo_species_by_area: dict[int, list[dict]] = {}
        self._kibo_species: dict[str, dict] = {}
        self.collect_items_by_area: dict[int, list[dict]] = {}
        self._collect_items: dict[str, dict] = {}
        self.poi_by_id: dict[str, PoiEntry] = {}
        self.auto_verify_pois_by_area: dict[int, list[PoiEntry]] = {}
        self.routes_by_area: dict[int, list[dict[str, Any]]] = {}

        if state_file is not None:
            self.state_file = Path(state_file)
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
        else:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            current, old = STATE_DIR / "user_progress.json", STATE_DIR / "progress.json"
            self.state_file = current if current.exists() or not old.exists() else old

        self.done_map: dict[str, dict[str, Any]] = {}
        self.verified_undone: dict[str, float] = {}
        self.auto_history: list[dict[str, Any]] = []
        self.active_groups: set[str] = {g["id"] for g in FILTER_GROUPS if g["default_on"]}
        self.selected_kibo_species: list[str] = []
        self.selected_collect_items: list[str] = []
        self.collect_display_mode: str = "points"
        self.overlay_enabled = True
        self.overlay_bigmap_enabled = True
        self.overlay_minimap_gps_enabled = True
        self.minimap_lane_enabled = True
        self.minimap_lane_opacity: float = profiles.DEFAULT_LANE_OPACITY
        self._lane_opacity_pending = False
        self.minimap_lane_context = (True, 0)  # Committed visibility and reset generation for GPS readers.
        self.star_compass_enabled = True
        self.special_kibo_radar_enabled = True
        self.compass_revision = 0  # Invalidate pending detections even across a rapid off/on.
        self.show_routes: bool = False
        self.hide_done: bool = False
        self.auto_verify_kibo_puzzle: bool = True
        self.auto_verify_chest_wumi: bool = True
        self.auto_verify_astraxiom: bool = False
        self.debug_verbose_log = False
        self.debug_attach_crops = False
        self.auto_check_update = True
        self.install_id = ""
        self.last_seen_version = ""
        self.search_query: str = ""
        self.hotkey_mark_nearest, self.hotkey_undo_mark, self.hotkey_skip_gps = DEFAULT_HOTKEYS.values()
        self.capture_mode = "auto"
        self.capture_target_title = self.capture_target_class = ""
        self.capture_target_hwnd = 0  # Valid only for the current Windows session.
        for key, value in profiles.MODULE_DEFAULTS.items():
            setattr(self, key, value)
        self._defaults = self._saved_settings()
        self.daily_chest_reset_key = daily_reset_key()
        self._next_reset_check = 0.0
        self.active_profile_id = "default"
        self._names = {"default": "默认账号"}
        self._inactive: dict[str, dict[str, Any]] = {}
        self.profile_revision = 0
        self._state_version: int = 1
        self._visible_cache: dict[int, tuple[int, list[dict[str, Any]], np.ndarray, np.ndarray]] = {}
        self._stats_cache: dict[int | None, tuple[int, dict[str, Any]]] = {}

        self._load_areas()
        self._load_pois()
        self._daily_ids = {p.id for p in self.poi_by_id.values() if p.category == "daily_chest"}
        self._load_routes()
        self._load_or_init_progress()
        self.footprint_tracker = SweepFootprintTracker(self.areas)
        self._trips = {self.active_profile_id: self.footprint_tracker}
        diagnostics.sync_settings(self)

    @property
    def state_version(self) -> int:
        return self._state_version

    def _load_areas(self) -> None:
        gb_path = RAW_APBM_DIR / "assets" / "game_boundary.json"
        boundaries: dict[str, list[tuple[float, float]]] = {}
        if gb_path.exists():
            gb_data = json.loads(gb_path.read_text(encoding="utf-8"))
            for rk, pts in gb_data.get("regions", {}).items():
                boundaries[rk] = [(float(x), float(y)) for x, y in pts]

        subregions_map: dict[int, list[dict[str, Any]]] = {}
        reg_exp_path = RAW_APBM_DIR / "maps" / "poi" / "region-exploration-data.js"
        if reg_exp_path.exists():
            txt = reg_exp_path.read_text(encoding="utf-8")
            jtxt = txt[txt.find("{") : txt.rfind("}") + 1]
            rdata = json.loads(jtxt)
            for tc_key, regs in rdata.get("maps", {}).items():
                aid = int(tc_key.split("-")[1])
                parsed_regs = []
                for r in regs:
                    outline_z7 = [[float(pt[0]), 8192.0 - float(pt[1])] for pt in r.get("outline", [])]
                    parsed_regs.append({
                        "id": r.get("id"),
                        "name": r.get("name", ""),
                        "outline_z7": outline_z7,
                    })
                subregions_map[aid] = parsed_regs

        for map_json in sorted(NATIVE_ATLAS_DIR.glob("*/map.json")):
            d = json.loads(map_json.read_text(encoding="utf-8"))
            aid = int(d["area_id"])
            akey = AREA_ID_TO_KEY.get(aid, str(aid))
            proj = MapProjection(
                int(d["width"]),
                int(d["height"]),
                float(d["scene_size"][0]),
                float(d["scene_size"][1]),
                float(d["map_offset"][0]),
                float(d["map_offset"][1]),
                float(d["map_rotation"]),
            )
            d2_p = RAW_APBM_DIR / "maps" / "cache" / f"{akey}_z7_d2.png"
            d8_p = RAW_APBM_DIR / "maps" / "cache" / f"{akey}_z7_d8.png"
            self.areas[aid] = AreaAtlas(
                area_id=aid,
                area_key=akey,
                name=d["name"],
                scene_id=int(d["scene_id"]),
                is_home=bool(d.get("is_home", False)),
                projection=proj,
                native_ref_path=map_json.parent / "reference.jpg",
                hd_d2_path=d2_p if d2_p.exists() else None,
                hd_d8_path=d8_p if d8_p.exists() else None,
                boundary_z7=boundaries.get(akey, []),
                subregions=subregions_map.get(aid, []),
            )

    def _load_pois(self) -> None:
        poi_dir = RAW_APBM_DIR / "maps" / "poi"
        manifest = KIBO_PIXEL_DIR / "manifest.json"
        records = json.loads(manifest.read_text(encoding="utf-8")) if manifest.is_file() else {}
        collect_manifest = COLLECT_ICON_DIR / "manifest.json"
        collect_records = json.loads(collect_manifest.read_text(encoding="utf-8")) if collect_manifest.is_file() else {}
        official_goals: dict[str, str] = {}
        reg_path = poi_dir / "region-exploration-data.js"
        if reg_path.is_file():
            reg_txt = reg_path.read_text(encoding="utf-8")
            m_reg = re.search(r"RegionExplorationData\s*=\s*(\{.*\})\s*;?\s*$", reg_txt, re.S)
            if m_reg:
                try:
                    reg_doc = json.loads(m_reg.group(1))
                    for subregs in reg_doc.get("maps", {}).values():
                        for sr in subregs:
                            for goal in sr.get("goals", []):
                                for gpt in goal.get("points", []):
                                    gpid = str(gpt.get("id") or "")
                                    if gpid:
                                        official_goals[gpid] = str(gpt.get("name") or "").strip()
                except Exception:
                    log.debug("解析区域探索度表失败，跳过官方目标名称补充", exc_info=True)
        for aid in (100000, 101000, 200000):
            js_path = poi_dir / f"tc-{aid}.js"
            if not js_path.exists() or aid not in self.areas:
                continue
            txt = js_path.read_text(encoding="utf-8")
            m = re.search(r'receive\(\s*"[^"]+"\s*,\s*"([^"]+)"\s*\)', txt)
            if not m:
                continue
            payload = json.loads(gzip.decompress(base64.b64decode(m.group(1))).decode("utf-8"))
            proj = self.areas[aid].projection
            area_list: list[PoiEntry] = []
            auto_list: list[PoiEntry] = []
            species_counts: Counter[str] = Counter()
            collect_counts: Counter[str] = Counter()
            collect_fallbacks: dict[str, str] = {}

            for pt in payload.get("points", []):
                raw_meta = pt.get("raw") if isinstance(pt.get("raw"), dict) else {}
                if raw_meta.get("isstory") == 1:
                    continue
                cat = str(pt.get("category") or "")
                raw_display = str(pt.get("displayName") or "").strip()
                pid = str(pt["id"])
                if cat == "collect" and raw_display == "金质宝箱":
                    cat = "chest"
                gid = CATEGORY_TO_GROUP.get(cat)
                if not gid:
                    continue
                if "-测试玩法" in raw_display:
                    continue
                if cat == "playable" and pid not in official_goals and re.fullmatch(r"玩法\s*\d+", raw_display):
                    continue
                if cat == "teleport":
                    if raw_meta.get("initStatus") == 1:
                        continue
                    if raw_display == "传送点" and pid not in official_goals:
                        continue
                if cat == "collect":
                    if raw_meta.get("initStatus") == 1:
                        continue
                    if raw_display in _COLLECT_EXCLUDED_NAMES or re.fullmatch(r"采集物\s*\d+", raw_display):
                        continue
                xyz = pt.get("xyz")
                if not xyz or len(xyz) < 3:
                    continue
                wx, wy, wz = float(xyz[0]), float(xyz[1]), float(xyz[2])
                npx, npy = proj.world_to_pixel(wx, wz)
                if aid == 200000:
                    z7x, z7y = 3072.0 + npx, 3072.0 + npy
                else:
                    z7x, z7y = npx, npy

                goal_name = official_goals.get(pid, "")
                if cat == "playable" and goal_name and not re.fullmatch(r"玩法\s*\d+", goal_name):
                    raw_name = goal_name
                else:
                    raw_name = raw_display or str(pt.get("categoryLabel") or cat).strip()
                cat_label = "宝箱" if cat == "chest" else str(pt.get("categoryLabel") or GROUP_META[gid]["label"]).strip()
                name = _clean_poi_name(cat, raw_name, cat_label)
                icon_rel, tier = _resolve_icon_and_tier(cat, gid, name, pt)
                subtitle = _extract_subtitle(pt)
                species = split_kibo_species(name) if gid == "capturable_kibo" else ()
                species_counts.update(species)
                if gid == "collect":
                    collect_counts[name] += 1
                    collect_fallbacks.setdefault(name, icon_rel)

                entry = PoiEntry(
                    id=pid,
                    area_id=aid,
                    category=cat,
                    category_label=cat_label,
                    group_id=gid,
                    name=name,
                    world_x=wx,
                    world_y=wy,
                    world_z=wz,
                    native_px=npx,
                    native_py=npy,
                    z7_px=z7x,
                    z7_py=z7y,
                    tier=tier,
                    subtitle=subtitle,
                    icon_rel=icon_rel,
                    species=species,
                )
                area_list.append(entry)
                if cat in (
                    "kibo_puzzle",
                    "astraxiom",
                    "chest",
                    "wumi",
                    "challenge",
                    "exploration_challenge",
                    "puzzle_thunder",
                    "playable",
                ):
                    auto_list.append(entry)

            area_list = _keep_sidequest_starts(area_list)
            self.pois_by_area[aid] = area_list
            self.poi_by_id.update((poi.id, poi) for poi in area_list)
            self.auto_verify_pois_by_area[aid] = auto_list
            for species_name in species_counts:
                if species_name not in self._kibo_species:
                    self._kibo_species[species_name] = _kibo_species_info(species_name, records.get(species_name, {}))
            self.kibo_species_by_area[aid] = [
                dict(self._kibo_species[s], count=n)
                for s, n in sorted(species_counts.items(), key=lambda item: (-item[1], item[0]))
            ]
            for item_name in collect_counts:
                if item_name not in self._collect_items:
                    self._collect_items[item_name] = _collect_item_info(
                        item_name, collect_records.get(item_name, {}), collect_fallbacks.get(item_name, "game/mapnode_picking.png")
                    )
            self.collect_items_by_area[aid] = [
                dict(self._collect_items[item_name], count=n)
                for item_name, n in sorted(
                    collect_counts.items(),
                    key=lambda item: (item[0] == "灌木", -item[1], item[0]),
                )
            ]

    def _load_routes(self) -> None:
        from .gps_router import safe_native_points
        rt_dir = RAW_APBM_DIR / "assets" / "routes"
        if not rt_dir.exists():
            return
        for fn in sorted(rt_dir.glob("*.apbroute.json")):
            d = json.loads(fn.read_text(encoding="utf-8"))
            rkey = d.get("region", "")
            aid = AREA_KEY_TO_ID.get(rkey)
            if not aid:
                continue
            strokes_out = []
            for st in d.get("strokes", []):
                pts_native = []
                for zx, zy in st.get("points", []):
                    if aid == 200000:
                        pts_native.append([float(zx) - 3072.0, float(zy) - 3072.0])
                    else:
                        pts_native.append([float(zx), float(zy)])
                pts_native = safe_native_points(self.areas[aid], pts_native)
                offset = 3072 if aid == 200000 else 0
                strokes_out.append({
                    "id": st.get("id", ""),
                    "color": st.get("color", "#E5B85C"),
                    "label": st.get("label", ""),
                    "points_native": pts_native,
                    "points_z7": [[x + offset, y + offset] for x, y in pts_native],
                })
            self.routes_by_area.setdefault(aid, []).append({
                "id": fn.stem,
                "name": d.get("name", fn.stem),
                "author": d.get("author", ""),
                "description": d.get("description", ""),
                "strokes": strokes_out,
            })

    def register_navigation_routes(self) -> None:
        """Add runtime GPS presets once, keeping the offline asset manifest file-only."""
        from .gps_router import daily_route
        with self._lock:
            for aid, pois in self.pois_by_area.items():
                routes = self.routes_by_area.setdefault(aid, [])
                if any(r["id"] == f"daily_chest_{aid}" for r in routes):
                    continue
                chests = [p for p in pois if p.category == "daily_chest"]
                if chests:
                    routes.append(daily_route(self.areas[aid], chests))

    def _active_data(self) -> dict:
        return dict(self._saved_settings(), done_map=self.done_map, verified_undone=self.verified_undone,
                    auto_history=self.auto_history[-200:], daily_chest_reset_key=self.daily_chest_reset_key)

    def _prepare_profile(self, saved: dict) -> dict:
        """Upgrade old single-account saves in memory, without sharing collections across accounts."""
        data = {k: saved.get(k, v) for k, v in self._defaults.items()}
        for key, default in profiles.MODULE_DEFAULTS.items():
            try:
                data[key] = profiles.module_setting(key, data[key])
            except ValueError:
                data[key] = default
        try:
            data["minimap_lane_opacity"] = profiles.lane_opacity(data["minimap_lane_opacity"])
        except (ValueError, OverflowError):
            data["minimap_lane_opacity"] = profiles.DEFAULT_LANE_OPACITY
        for k, default in self._defaults.items():
            if type(data[k]) is not type(default):
                data[k] = default
        try:
            data.update(validate_hotkeys(data))
        except ValueError:
            data.update(DEFAULT_HOTKEYS)
        try:
            data.update(profiles.capture_settings(data))
        except ValueError:
            data.update(profiles.capture_settings({}))
        groups = set(data["active_groups"])
        if "daily_chest_reset_key" not in saved and "explore_misc" in groups:
            groups.add("daily_chest")  # Preserve the old refresh-point visibility on upgrade.
        data["active_groups"] = sorted(groups.intersection(GROUP_META))
        # A local save can outlive an installed region or data pack.
        data["selected_kibo_species"] = self._validate_species(data["selected_kibo_species"], require_known=False)
        data["selected_collect_items"] = self._validate_collect_items(data["selected_collect_items"], require_known=False)
        if data.get("collect_display_mode") not in ("points", "zones"):
            data["collect_display_mode"] = "points"
        done = saved.get("done_map", {})
        undone = saved.get("verified_undone", {})
        history = saved.get("auto_history", [])
        if (not isinstance(done, dict) or not all(isinstance(r, dict) for r in done.values())
                or not isinstance(undone, dict) or not isinstance(history, list)
                or not all(isinstance(r, dict) for r in history)):
            raise ValueError("探索记录格式异常")
        data.update(done_map=done, verified_undone={k: float(v) for k, v in undone.items()},
                    auto_history=history[-200:], daily_chest_reset_key=daily_reset_key())
        old_key = saved.get("daily_chest_reset_key")
        if old_key and old_key != data["daily_chest_reset_key"]:
            self._remove_daily(data)
        return data

    def _apply_profile(self, data: dict) -> None:
        for k in self._defaults:
            setattr(self, k, set(data[k]) if k == "active_groups" else data[k])
        self.capture_target_hwnd = 0
        self.done_map = data["done_map"]
        self.verified_undone = data["verified_undone"]
        self.auto_history = data["auto_history"]
        self.daily_chest_reset_key = data["daily_chest_reset_key"]
        self._publish_minimap_lane_setting()

    def _publish_minimap_lane_setting(self) -> None:
        enabled = self.overlay_enabled and self.overlay_minimap_gps_enabled and self.minimap_lane_enabled
        self.minimap_lane_context = enabled, self.minimap_lane_context[1] + 1

    def _load_or_init_progress(self) -> None:
        backup = self.state_file.with_suffix(".bak")
        saved = {}
        for candidate in (self.state_file, backup):
            if not candidate.exists():
                continue
            try:
                saved = json.loads(candidate.read_text(encoding="utf-8-sig"))
                if not isinstance(saved, dict):
                    raise ValueError("进度文件格式异常")
                data = self._prepare_profile(saved)
                active_id = saved.get("active_profile_id", "default")
                names = saved.get("profile_names", {"default": "默认账号"})
                inactive = saved.get("inactive_profiles", {})
                if (not isinstance(names, dict) or active_id not in names or not isinstance(inactive, dict)
                        or set(inactive) != set(names) - {active_id}
                        or not all(isinstance(v, dict) for v in inactive.values())):
                    raise ValueError("账号索引与存档不匹配")
                self._names = {k: profiles.profile_name(v) for k, v in names.items()}
                self.active_profile_id, self._inactive = active_id, inactive
                self._apply_profile(data)
                break
            except (ValueError, TypeError, OverflowError, AttributeError, RecursionError):
                if candidate == self.state_file:
                    shutil.copy2(candidate, candidate.with_suffix(".corrupt.bak"))
                if candidate == backup or not backup.exists():
                    raise ValueError("存档损坏，已保留原文件，请从备份恢复")
        identity = saved.get("install_id")
        self.install_id = (identity if isinstance(identity, str) and re.fullmatch(r"[0-9a-f]{32}", identity)
                           else uuid.uuid4().hex)
        seen = saved.get("last_seen_version")
        seen_clean = seen.strip() if isinstance(seen, str) else ""
        self.last_seen_version = (
            seen_clean if seen_clean and len(seen_clean) <= 64 and seen_clean.isprintable() else ""
        )
        payload = {**saved, **self._payload()}
        if payload != saved or candidate == backup:
            try:
                self._write_progress(payload, make_backup=candidate != backup)
            except OSError:
                self.install_id = ""
                log.warning("进度初始化未能写入，本次跳过更新检查")

    def _payload(self) -> dict:
        # Keep the current account in the legacy top-level format. One replace commits both
        # the index and all profiles, including a switch or an overwrite import.
        return dict(self._active_data(), install_id=self.install_id,
                    last_seen_version=self.last_seen_version,
                    active_profile_id=self.active_profile_id,
                    profile_names=self._names, inactive_profiles=self._inactive)

    def should_show_release_notes(self, version: str = APP_VERSION) -> bool:
        target = version.strip() if isinstance(version, str) else ""
        if not target:
            return False
        with self._lock:
            return self.last_seen_version != target

    def mark_release_notes_seen(self, version: str = APP_VERSION) -> bool:
        target = version.strip() if isinstance(version, str) else ""
        if not target or len(target) > 64 or not target.isprintable():
            raise ValueError("版本号格式无效")
        with self._lock:
            if self.last_seen_version == target:
                return False
            self.last_seen_version = target
            self._save_progress_unlocked()
            return True

    def _invalidate(self) -> None:
        self._state_version += 1
        self._stats_cache.clear()
        self._visible_cache.clear()

    def _save_progress_unlocked(self, *, strict: bool = False) -> None:
        try:
            self._write_progress(self._payload())
        except OSError:
            if strict:
                raise
            log.exception("进度写入失败")
        self._invalidate()

    def _write_progress(self, payload, *, make_backup=True) -> None:
        self._atomic_json(self.state_file, payload, make_backup=make_backup)
        self._lane_opacity_pending = False

    @staticmethod
    def _atomic_json(target: Path, payload: dict, *, make_backup=False) -> None:
        serialized = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)
        tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_text(serialized, encoding="utf-8")
            if make_backup and target.is_file():
                shutil.copy2(target, target.with_suffix(".bak"))
            tmp.replace(target)
        finally:
            tmp.unlink(missing_ok=True)

    def list_profiles(self) -> list[dict]:
        with self._lock:
            return [{"id": pid, "name": name, "active": pid == self.active_profile_id}
                    for pid, name in self._names.items()]

    def clear_footprint(self, area_id: int | None = None) -> None:
        if is_enabled("sweep_footprint"):
            with self._lock:
                self.footprint_tracker.clear(area_id)
                # Wake both settled M-map renderers, including capture timeouts.
                self._state_version += 1

    @contextmanager
    def profile_access(self):
        """Keep the displayed account and the data read or changed together."""
        with self._lock:
            yield self._names[self.active_profile_id]

    def _commit_profiles(self, names: dict, active_id: str, replacement: dict | None = None) -> None:
        """Stage the switch first. A failed write cannot publish half an account."""
        inactive = {**self._inactive, self.active_profile_id: self._active_data()}
        data = inactive.pop(active_id, {}) if replacement is None else replacement
        inactive = {k: v for k, v in inactive.items() if k in names and k != active_id}
        changed = active_id != self.active_profile_id or replacement is not None
        if changed:
            data = self._prepare_profile(data)
        self._write_progress(dict(data, install_id=self.install_id,
                                  last_seen_version=self.last_seen_version,
                                  active_profile_id=active_id,
                                  profile_names=names, inactive_profiles=inactive))
        self.active_profile_id, self._names, self._inactive = active_id, names, inactive
        self._trips = {pid: trip for pid, trip in self._trips.items() if pid in names}
        if changed:
            if replacement is not None or active_id not in self._trips:
                self._trips[active_id] = SweepFootprintTracker(self.areas)
            self.footprint_tracker = self._trips[active_id]
            self._apply_profile(data)
            self.profile_revision += 1
            diagnostics.sync_settings(self, verbose_changed=True)
        self._invalidate()

    def _check_name(self, name: str, current: str | None = None) -> str:
        name = profiles.profile_name(name)
        if any(pid != current and n.casefold() == name.casefold() for pid, n in self._names.items()):
            raise ValueError("账号名已存在")
        return name

    def create_profile(self, name: str) -> str:
        with self._lock:
            pid = uuid.uuid4().hex
            fresh = dict(self._defaults, auto_check_update=self.auto_check_update)
            self._commit_profiles({**self._names, pid: self._check_name(name)}, pid, fresh)
            return pid

    def switch_profile(self, profile_id: str) -> None:
        with self._lock:
            if profile_id not in self._names:
                raise ValueError("找不到该账号")
            if profile_id != self.active_profile_id:
                self._commit_profiles(self._names, profile_id)

    def rename_profile(self, profile_id: str, new_name: str) -> None:
        with self._lock:
            if profile_id not in self._names:
                raise ValueError("找不到该账号")
            names = {**self._names, profile_id: self._check_name(new_name, profile_id)}
            self._commit_profiles(names, self.active_profile_id)

    def delete_profile(self, profile_id: str) -> None:
        with self._lock:
            if profile_id not in self._names or len(self._names) == 1:
                raise ValueError("账号不存在或已是最后一个账号")
            names = {k: v for k, v in self._names.items() if k != profile_id}
            self._commit_profiles(names, self.active_profile_id if self.active_profile_id in names else next(iter(names)))

    def export_profile_bundle(self, file_path: str | Path) -> Path:
        target = Path(file_path).resolve()
        if target in {self.state_file.resolve(), self.state_file.with_suffix(".bak").resolve(),
                      (self.state_file.parent / "gps_route.json").resolve()}:
            raise ValueError("不能覆盖程序正在使用的存档")
        with self._lock:
            self.check_daily_chest_reset()
            settings = self._saved_settings()
            progress = {k: v for k, v in self._active_data().items() if k not in settings}
            self._atomic_json(target, dict(schema=profiles.SCHEMA, version=profiles.VERSION,
                                          name=self._names[self.active_profile_id], settings=settings,
                                          progress=progress))
        return target

    def import_profile_bundle(self, file_path: str | Path, as_new_profile: bool = True) -> str:
        name, data = profiles.load_bundle(Path(file_path), self._defaults, GROUP_META)
        data["selected_kibo_species"] = self._validate_species(data["selected_kibo_species"])
        data["selected_collect_items"] = self._validate_collect_items(data["selected_collect_items"])
        with self._lock:
            names, pid = self._names.copy(), self.active_profile_id
            if as_new_profile:
                pid = uuid.uuid4().hex
                base, n = name, 1
                taken = {s.casefold() for s in names.values()}
                while name.casefold() in taken:
                    n += 1
                    suffix = f" ({n})"
                    name = base[:32-len(suffix)] + suffix
                names[pid] = name
            self._commit_profiles(names, pid, data)
            return pid

    def _remove_daily(self, data: dict) -> None:
        for k in ("done_map", "verified_undone"):
            data[k] = {pid: v for pid, v in data[k].items() if pid not in self._daily_ids}
        data["auto_history"] = [r for r in data["auto_history"] if r.get("poi_id") not in self._daily_ids]

    def reset_daily_chests(self, now=None) -> int:
        with self._lock:
            data = self._active_data()
            self._remove_daily(data)
            count = len(self.done_map) - len(data["done_map"])
            data["daily_chest_reset_key"] = daily_reset_key(now)
            self._write_progress({**self._payload(), **data})
            self.done_map, self.verified_undone = data["done_map"], data["verified_undone"]
            self.auto_history, self.daily_chest_reset_key = data["auto_history"], data["daily_chest_reset_key"]
            self._invalidate()
            return count

    def check_daily_chest_reset(self, now=None) -> bool:
        with self._lock:
            if self.daily_chest_reset_key == daily_reset_key(now):
                return False
            self.reset_daily_chests(now)
            return True

    def poll_daily_reset(self) -> None:
        now = time.monotonic()
        if now >= self._next_reset_check:
            self._next_reset_check = now + 1
            try:
                self.check_daily_chest_reset()
            except OSError:
                self._next_reset_check = now + 30
                log.exception("每日宝箱重置写入失败，稍后重试")

    def mark_nearest(self, area_id: int, player_wx: float, player_wz: float) -> dict | None:
        with self._lock:
            if not all(map(math.isfinite, (player_wx, player_wz))):
                return None
            self.check_daily_chest_reset()
            best, distance = None, 30.0
            query = self.search_query.casefold()
            selected = set(self.selected_kibo_species)
            selected_collect = set(self.selected_collect_items)
            for poi in self.pois_by_area.get(area_id, ()):
                if poi.group_id not in self.active_groups or poi.id in self.done_map:
                    continue
                if poi.species and ((not selected and not query) or (selected and poi.habitat_species(selected) is None)):
                    continue
                if poi.group_id == "collect" and ((not selected_collect and not query) or (selected_collect and poi.name not in selected_collect)):
                    continue
                if query and not any(query in s.casefold() for s in (poi.name, poi.subtitle, poi.category_label)):
                    continue
                d = math.hypot(poi.world_x - player_wx, poi.world_z - player_wz)
                if d <= distance and (best is None or d < distance):
                    best, distance = poi, d
            return self.mark_done(best.id, source="manual_hotkey", distance_m=distance) if best else None

    def clear_all_progress(self) -> int:
        """Reset point progress and return the number of records removed, including undo history."""
        with self._lock:
            previous = self.done_map, self.verified_undone, self.auto_history
            self.done_map, self.verified_undone, self.auto_history = {}, {}, []
            try:
                self._save_progress_unlocked(strict=True)
            except Exception:
                self.done_map, self.verified_undone, self.auto_history = previous
                raise
            log.info("已重置探索进度")
            return sum(map(len, previous))

    def is_done(self, poi_id: str) -> bool:
        with self._lock:
            return poi_id in self.done_map

    def mark_done(self, poi_id: str, *, source: str = "manual", distance_m: float | None = None) -> dict[str, Any] | None:
        with self._lock:
            if poi_id in self._daily_ids:
                self.check_daily_chest_reset()
            if poi_id in self.done_map:
                return None
            poi = self.poi_by_id.get(poi_id)
            now = time.time()
            rec = {
                "poi_id": poi_id,
                "source": source,
                "ts": now,
                "name": poi.name if poi else poi_id,
                "category_label": poi.category_label if poi else "点位",
                "area_id": poi.area_id if poi else 0,
                "distance_m": round(distance_m, 1) if distance_m is not None else None,
            }
            self.done_map[poi_id] = rec
            prev = self.verified_undone.pop(poi_id, None)
            tracked = source in ("auto_minimap", "manual_hotkey")
            if tracked:
                self.auto_history.append(rec)
            try:
                self._save_progress_unlocked(strict=True)
            except OSError:
                self.done_map.pop(poi_id)
                if tracked:
                    self.auto_history.pop()
                if prev is not None:
                    self.verified_undone[poi_id] = prev
                if source == "auto_minimap":
                    log.exception("自动核销写入失败，已保留原进度")
                    return None
                raise
            if tracked:
                log.info("自动核销成功" if source == "auto_minimap" else "快捷键核销成功")
            return rec

    def unmark_done(self, poi_id: str) -> bool:
        with self._lock:
            if poi_id not in self.done_map:
                return False
            self.done_map.pop(poi_id, None)
            self.auto_history = [h for h in self.auto_history if h.get("poi_id") != poi_id]
            self._save_progress_unlocked()
            return True

    def toggle_done(self, poi_id: str) -> bool:
        with self._lock:
            if poi_id in self.done_map:
                self.unmark_done(poi_id)
                return False
            self.mark_done(poi_id, source="manual")
            return True

    def undo_last_auto(self) -> dict[str, Any] | None:
        with self._lock:
            self.check_daily_chest_reset()
            while self.auto_history:
                last = self.auto_history.pop()
                pid = last.get("poi_id", "")
                if pid in self.done_map:
                    rec = self.done_map.pop(pid)
                    try:
                        self._save_progress_unlocked(strict=True)
                    except OSError:
                        self.done_map[pid] = rec
                        self.auto_history.append(last)
                        raise
                    log.info("已撤销核销")
                    return last
            return None

    def mark_verified_undone(self, poi_id: str) -> bool:
        with self._lock:
            if poi_id in self.done_map:
                return False
            is_new = poi_id not in self.verified_undone
            self.verified_undone[poi_id] = time.time()
            if is_new:
                self._save_progress_unlocked()
            return is_new

    def get_filter_state(self) -> dict[str, Any]:
        settings = self._saved_settings()
        for module_id, fields in profiles.MODULE_SETTINGS.items():
            if not is_enabled(module_id):
                for key in fields:
                    del settings[key]
        return settings

    def _saved_settings(self) -> dict[str, Any]:
        with self._lock:
            return {
                **{key: getattr(self, key) for key in profiles.MODULE_DEFAULTS},
                **{key: getattr(self, key) for key in DEFAULT_HOTKEYS},
                "capture_mode": self.capture_mode,
                "capture_target_title": self.capture_target_title,
                "capture_target_class": self.capture_target_class,
                "overlay_enabled": self.overlay_enabled,
                "overlay_bigmap_enabled": self.overlay_bigmap_enabled,
                "overlay_minimap_gps_enabled": self.overlay_minimap_gps_enabled,
                "minimap_lane_enabled": self.minimap_lane_enabled,
                "minimap_lane_opacity": self.minimap_lane_opacity,
                "star_compass_enabled": self.star_compass_enabled,
                "special_kibo_radar_enabled": self.special_kibo_radar_enabled,
                "debug_verbose_log": self.debug_verbose_log,
                "debug_attach_crops": self.debug_attach_crops,
                "auto_check_update": self.auto_check_update,
                "search_query": self.search_query,
                "active_groups": sorted(self.active_groups),
                "selected_kibo_species": list(self.selected_kibo_species),
                "selected_collect_items": list(self.selected_collect_items),
                "collect_display_mode": self.collect_display_mode,
                "show_routes": self.show_routes,
                "hide_done": self.hide_done,
                "auto_verify_kibo_puzzle": self.auto_verify_kibo_puzzle,
                "auto_verify_chest_wumi": self.auto_verify_chest_wumi,
                "auto_verify_astraxiom": self.auto_verify_astraxiom,
            }

    def preview_lane_opacity(self, value: float, profile_revision: int) -> bool:
        """Publish a slider position immediately, under the account that began the edit."""
        with self._lock:
            if self.profile_revision != profile_revision:
                return False
            value = profiles.lane_opacity(value)
            if self.minimap_lane_opacity != value:
                self.minimap_lane_opacity = value
                self._lane_opacity_pending = True
                self._state_version += 1
            return True

    def flush_lane_opacity(self) -> None:
        with self._lock:
            if self._lane_opacity_pending:
                self._write_progress(self._payload())

    def _validate_species(self, names: list[str], *, require_known: bool = True) -> list[str]:
        if not isinstance(names, list) or any(
            not isinstance(n, str) or not n or (require_known and n not in self._kibo_species) for n in names
        ):
            raise ValueError("奇波物种筛选包含未知名称")
        return sorted(set(names))

    def _validate_collect_items(self, names: list[str], *, require_known: bool = True) -> list[str]:
        if not isinstance(names, list) or any(
            not isinstance(n, str) or not n or (require_known and n not in self._collect_items) for n in names
        ):
            raise ValueError("采集物筛选包含未知名称")
        return sorted(set(names))

    def update_filters(
        self,
        *,
        overlay_enabled: bool | None = None,
        overlay_bigmap_enabled: bool | None = None,
        overlay_minimap_gps_enabled: bool | None = None,
        minimap_lane_enabled: bool | None = None,
        minimap_lane_opacity: float | None = None,
        star_compass_enabled: bool | None = None,
        special_kibo_radar_enabled: bool | None = None,
        quiet_hud_enabled: bool | None = None,
        sweep_footprint_enabled: bool | None = None,
        sweep_footprint_radius_m: float | None = None,
        gps_follow_mode: str | None = None,
        star_compass_radius_scale: float | None = None,
        star_compass_offset_y: int | None = None,
        kibo_center_alert_enabled: bool | None = None,
        active_groups: list[str] | None = None,
        selected_kibo_species: list[str] | None = None,
        selected_collect_items: list[str] | None = None,
        collect_display_mode: str | None = None,
        show_routes: bool | None = None,
        hide_done: bool | None = None,
        auto_verify_kibo_puzzle: bool | None = None,
        auto_verify_chest_wumi: bool | None = None,
        auto_verify_astraxiom: bool | None = None,
        debug_verbose_log: bool | None = None,
        debug_attach_crops: bool | None = None,
        auto_check_update: bool | None = None,
        search_query: str | None = None,
        hotkey_mark_nearest: str | None = None,
        hotkey_undo_mark: str | None = None,
        hotkey_skip_gps: str | None = None,
        capture_mode: str | None = None,
        capture_target_title: str | None = None,
        capture_target_class: str | None = None,
        capture_target_hwnd: int | None = None,
    ) -> None:
        with self._lock:
            previous = self._saved_settings()
            supplied = locals()
            module_changes = {
                key: profiles.module_setting(key, supplied[key])
                for module_id, fields in profiles.MODULE_SETTINGS.items() if is_enabled(module_id)
                for key in fields if supplied[key] is not None
            }
            if minimap_lane_opacity is not None:
                minimap_lane_opacity = profiles.lane_opacity(minimap_lane_opacity)
            old_hwnd = self.capture_target_hwnd
            values = dict(previous)
            for k, v in (("hotkey_mark_nearest", hotkey_mark_nearest), ("hotkey_undo_mark", hotkey_undo_mark),
                         ("hotkey_skip_gps", hotkey_skip_gps), ("capture_mode", capture_mode),
                         ("capture_target_title", capture_target_title), ("capture_target_class", capture_target_class)):
                if v is not None:
                    values[k] = v
            keys, capture = validate_hotkeys(values), profiles.capture_settings(values)
            if capture_target_hwnd is not None and (type(capture_target_hwnd) is not int or capture_target_hwnd < 0):
                raise ValueError("无效的窗口句柄")
            if active_groups is not None:
                active_groups = [group for group in active_groups if group in GROUP_META]
            if selected_kibo_species is not None:
                selected_kibo_species = self._validate_species(selected_kibo_species)
            if selected_collect_items is not None:
                selected_collect_items = self._validate_collect_items(selected_collect_items)
            if collect_display_mode is not None and collect_display_mode not in ("points", "zones"):
                raise ValueError("采集物显示模式必须为 points 或 zones")
            if any(previous[k] != v for k, v in capture.items()):
                self.capture_target_hwnd = 0
            if capture_target_hwnd is not None:
                self.capture_target_hwnd = capture_target_hwnd
            changed = old_hwnd != self.capture_target_hwnd
            if minimap_lane_opacity is not None and (self.minimap_lane_opacity != minimap_lane_opacity
                                                     or self._lane_opacity_pending):
                self.minimap_lane_opacity = minimap_lane_opacity
                changed = True
            for key, value in {**keys, **capture, **module_changes}.items():
                if previous[key] != value:
                    setattr(self, key, value)
                    changed = True
            for key, value in (("overlay_enabled", overlay_enabled),
                               ("auto_check_update", auto_check_update),
                               ("debug_verbose_log", debug_verbose_log),
                               ("debug_attach_crops", debug_attach_crops),
                               ("overlay_bigmap_enabled", overlay_bigmap_enabled),
                               ("minimap_lane_enabled", minimap_lane_enabled),
                               ("star_compass_enabled", star_compass_enabled),
                               ("special_kibo_radar_enabled", special_kibo_radar_enabled),
                               ("overlay_minimap_gps_enabled", overlay_minimap_gps_enabled)):
                if value is not None and bool(value) != getattr(self, key):
                    setattr(self, key, bool(value))
                    changed = True
            if active_groups is not None and set(active_groups) != self.active_groups:
                self.active_groups = set(active_groups)
                changed = True
            if selected_kibo_species is not None and selected_kibo_species != self.selected_kibo_species:
                self.selected_kibo_species = selected_kibo_species
                changed = True
            if selected_kibo_species is not None and active_groups is None:
                synced_groups = set(self.active_groups)
                if selected_kibo_species:
                    synced_groups.add("capturable_kibo")
                else:
                    synced_groups.discard("capturable_kibo")
                if synced_groups != self.active_groups:
                    self.active_groups = synced_groups
                    changed = True
            if selected_collect_items is not None and selected_collect_items != self.selected_collect_items:
                self.selected_collect_items = selected_collect_items
                changed = True
            if selected_collect_items is not None and active_groups is None:
                synced_groups = set(self.active_groups)
                if selected_collect_items:
                    synced_groups.add("collect")
                else:
                    synced_groups.discard("collect")
                if synced_groups != self.active_groups:
                    self.active_groups = synced_groups
                    changed = True
            if collect_display_mode is not None and collect_display_mode != self.collect_display_mode:
                self.collect_display_mode = collect_display_mode
                changed = True
            if show_routes is not None and bool(show_routes) != self.show_routes:
                self.show_routes = bool(show_routes)
                changed = True
            if hide_done is not None and bool(hide_done) != self.hide_done:
                self.hide_done = bool(hide_done)
                changed = True
            if auto_verify_kibo_puzzle is not None and bool(auto_verify_kibo_puzzle) != self.auto_verify_kibo_puzzle:
                self.auto_verify_kibo_puzzle = bool(auto_verify_kibo_puzzle)
                changed = True
            if auto_verify_chest_wumi is not None and bool(auto_verify_chest_wumi) != self.auto_verify_chest_wumi:
                self.auto_verify_chest_wumi = bool(auto_verify_chest_wumi)
                changed = True
            if auto_verify_astraxiom is not None and bool(auto_verify_astraxiom) != self.auto_verify_astraxiom:
                self.auto_verify_astraxiom = bool(auto_verify_astraxiom)
                changed = True
            if search_query is not None and search_query.strip() != self.search_query:
                self.search_query = search_query.strip()
                changed = True
            if changed:
                try:
                    self._save_progress_unlocked(strict=True)
                except OSError:
                    self.capture_target_hwnd = old_hwnd
                    self.active_groups = set(previous.pop("active_groups"))
                    for key, value in previous.items():
                        setattr(self, key, value)
                    raise
                if any(previous[k] != getattr(self, k) for k in (
                        "overlay_enabled", "star_compass_enabled", "special_kibo_radar_enabled")):
                    self.compass_revision += 1
                if any(previous[k] != getattr(self, k) for k in (
                        "overlay_enabled", "overlay_minimap_gps_enabled", "minimap_lane_enabled")):
                    self._publish_minimap_lane_setting()
            if changed or debug_verbose_log is not None:
                diagnostics.sync_settings(self, verbose_changed=debug_verbose_log is not None)

    def hotkey_bindings(self) -> tuple[str, str, str]:
        with self._lock:
            return self.hotkey_mark_nearest, self.hotkey_undo_mark, self.hotkey_skip_gps

    def capture_binding(self) -> tuple[str, str, str, int, int]:
        with self._lock:
            return (self.capture_mode, self.capture_target_title, self.capture_target_class,
                    self.capture_target_hwnd, self.profile_revision)

    def set_group_enabled(self, group_id: str, enabled: bool) -> None:
        with self._lock:
            groups = self.active_groups | {group_id} if enabled else self.active_groups - {group_id}
            self.update_filters(active_groups=sorted(groups))

    def query_visible_pois_indexed(self, area_id: int) -> tuple[int, list[dict[str, Any]], np.ndarray, np.ndarray]:
        """Zero-allocation cached POI list + vectorized native_px/native_py float32 arrays for 120+ FPS rendering."""
        with self._lock:
            cached = self._visible_cache.get(area_id)
            if cached is not None and cached[0] == self._state_version:
                return cached
            items = self._build_visible_pois_unlocked(area_id)
            if items:
                npx_arr = np.array([it["npx"] for it in items], dtype=np.float32)
                npy_arr = np.array([it["npy"] for it in items], dtype=np.float32)
            else:
                npx_arr = np.empty(0, dtype=np.float32)
                npy_arr = np.empty(0, dtype=np.float32)
            entry = (self._state_version, items, npx_arr, npy_arr)
            self._visible_cache[area_id] = entry
            return entry

    def query_visible_pois(self, area_id: int) -> list[dict[str, Any]]:
        return self.query_visible_pois_indexed(area_id)[1]

    def _build_visible_pois_unlocked(self, area_id: int) -> list[dict[str, Any]]:
        pois = self.pois_by_area.get(area_id, [])
        q = self.search_query.lower()
        groups = self.active_groups
        selected = set(self.selected_kibo_species)
        selected_collect = set(self.selected_collect_items)
        hide_done = self.hide_done
        done_map = self.done_map
        ver_undone = self.verified_undone

        out: list[dict[str, Any]] = []
        for p in pois:
            if q:
                if q not in p.name.lower() and q not in p.category_label.lower() and q not in p.subtitle.lower():
                    continue
            elif p.group_id not in groups:
                continue

            done_rec = done_map.get(p.id)
            if hide_done and done_rec is not None:
                continue

            status = "undone"
            done_source = None
            if done_rec is not None:
                status = "done"
                done_source = done_rec.get("source", "manual")
            elif p.id in ver_undone:
                status = "verified_undone"

            habitat = {}
            if p.species:
                if not selected and not q:
                    continue
                species = p.habitat_species(selected)
                if species is None:
                    continue
                info = self._kibo_species[species]
                habitat = dict(species=p.species, display_species=species, pixel_file=info["pixel_file"],
                               icon_url=info["icon_url"], species_filtered=bool(selected))
            elif p.group_id == "collect":
                if not selected_collect and not q:
                    continue
                if selected_collect and p.name not in selected_collect:
                    continue
                info = self._collect_items.get(p.name)
                if info:
                    habitat = dict(display_species=p.name, collect_file=info["icon_file"],
                                   collect_cat=info["cat"], icon_url=info["icon_url"],
                                   species_filtered=bool(selected_collect))

            out.append({
                "id": p.id,
                "group_id": p.group_id,
                "category": p.category,
                "category_label": p.category_label,
                "name": p.name,
                "wx": round(p.world_x, 2),
                "wy": round(p.world_y, 2),
                "wz": round(p.world_z, 2),
                "npx": round(p.native_px, 2),
                "npy": round(p.native_py, 2),
                "z7x": round(p.z7_px, 2),
                "z7y": round(p.z7_py, 2),
                "tier": p.tier,
                "subtitle": p.subtitle,
                "icon": p.icon_rel,
                "status": status,
                "done_source": done_source,
                **habitat,
            })
        return out

    def stats_summary(self, area_id: int | None = None) -> dict[str, Any]:
        with self._lock:
            key = area_id if (area_id and area_id in self.pois_by_area) else None
            cached = self._stats_cache.get(key)
            if cached is not None and cached[0] == self._state_version:
                return cached[1]

            target_areas = [key] if key is not None else list(self.pois_by_area.keys())
            group_counts: dict[str, dict[str, int]] = {g["id"]: {"total": 0, "done": 0} for g in FILTER_GROUPS}
            for aid in target_areas:
                for p in self.pois_by_area.get(aid, []):
                    gc = group_counts.get(p.group_id)
                    if gc is not None:
                        gc["total"] += 1
                        if p.id in self.done_map:
                            gc["done"] += 1
            res = {
                "group_counts": group_counts,
                "total_done": (len(self.done_map) if key is None
                               else sum(count["done"] for count in group_counts.values())),
                # The automatic-verification feed and its undo action span all areas.
                "total_auto_done": sum(1 for r in self.done_map.values() if r.get("source") == "auto_minimap"),
                "total_verified_undone": len(self.verified_undone),
                "recent_auto": list(reversed(self.auto_history[-25:])),
            }
            self._stats_cache[key] = (self._state_version, res)
            return res
