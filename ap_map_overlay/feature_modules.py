"""Pluggable feature module registry for optional v1.2+ capabilities.

Each feature lives in its own module under ``ap_map_overlay/modules/`` and
checks ``is_enabled("<module_id>")`` at its UI, API, and rendering boundaries.
Toggling a module off cleanly restores the released baseline behaviour without
affecting any other module.

Override order (highest priority first):
1. Runtime test overrides via ``override_modules(...)``
2. Environment variable ``AP_FEATURE_MODULES`` (e.g. ``route_reverse=1,quiet_hud=0``)
3. Environment variable ``AP_DISABLE_MODULES`` (comma-separated module ids)
4. ``DEFAULT_MODULE_FLAGS`` below
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import os
import threading
from typing import Iterator


@dataclass(frozen=True, slots=True)
class FeatureModuleSpec:
    module_id: str
    title: str
    summary: str
    backend_module: str
    default_enabled: bool = True


MODULE_SPECS: tuple[FeatureModuleSpec, ...] = (
    FeatureModuleSpec(
        module_id="route_reverse",
        title="路线一键反向",
        summary="任意内置/自建/工坊路线一键首尾倒置（起点与终点互换）。",
        backend_module="ap_map_overlay.modules.route_reverse",
    ),
    FeatureModuleSpec(
        module_id="route_editing",
        title="路线重命名与单点编辑",
        summary="自定义路线改名、单点拖拽/删除/插点，并修复画线时脚下点位误开新线。",
        backend_module="ap_map_overlay.modules.route_editing",
    ),
    FeatureModuleSpec(
        module_id="route_segments",
        title="自定义路线分段合集",
        summary="自建路线支持添加传送断点分段，网页大地图同屏彩色展示多段路线。",
        backend_module="ap_map_overlay.modules.route_segments",
    ),
    FeatureModuleSpec(
        module_id="detect_radius",
        title="探测范围自定义调节",
        summary="画线与工坊预览探测半径支持 50m / 80m / 100m 等档位与自定义滑块调节。",
        backend_module="ap_map_overlay.modules.detect_radius",
    ),
    FeatureModuleSpec(
        module_id="workshop_author_manage",
        title="工坊作者自主更新与删除",
        summary="基于本机匿名指纹校验原作者身份，支持更新或删除自己上传的工坊路线（兼容历史老路线）。",
        backend_module="ap_map_overlay.modules.workshop_author",
    ),
    FeatureModuleSpec(
        module_id="quiet_hud",
        title="静默纯净模式",
        summary="隐藏不操作时屏幕顶部飘出的状态提示条，避免 QQ 截图入镜。",
        backend_module="ap_map_overlay.modules.quiet_hud",
    ),
    FeatureModuleSpec(
        module_id="sweep_footprint",
        title="扫图足迹与特殊奇波回溯",
        summary="按探测半径记录已飞过的区域并在大地图半透明涂色，同时标记本趟发现的特殊奇波位置。",
        backend_module="ap_map_overlay.modules.sweep_footprint",
    ),
    FeatureModuleSpec(
        module_id="free_follow_compass",
        title="自由跟跑与罗盘微调提醒",
        summary="支持精准踩点/宽松过站/自由底线三种跟跑模式，以及星弧罗盘位置微调与特殊奇波居中提醒。",
        backend_module="ap_map_overlay.modules.free_follow_compass",
    ),
)

MODULE_SPEC_BY_ID: dict[str, FeatureModuleSpec] = {spec.module_id: spec for spec in MODULE_SPECS}
DEFAULT_MODULE_FLAGS: dict[str, bool] = {spec.module_id: spec.default_enabled for spec in MODULE_SPECS}

_LOCK = threading.RLock()
_OVERRIDES: list[dict[str, bool]] = []


def _parse_bool(raw: str) -> bool | None:
    text = raw.strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return None


def _env_flags() -> dict[str, bool]:
    flags: dict[str, bool] = {}
    disabled = os.environ.get("AP_DISABLE_MODULES", "")
    for item in disabled.split(","):
        key = item.strip()
        if key in MODULE_SPEC_BY_ID:
            flags[key] = False
    explicit = os.environ.get("AP_FEATURE_MODULES", "")
    for pair in explicit.split(","):
        if "=" not in pair:
            continue
        key, val = pair.split("=", 1)
        key = key.strip()
        parsed = _parse_bool(val)
        if key in MODULE_SPEC_BY_ID and parsed is not None:
            flags[key] = parsed
    return flags


def active_flags() -> dict[str, bool]:
    """Return current enabled/disabled status for every registered module."""
    flags = dict(DEFAULT_MODULE_FLAGS)
    flags.update(_env_flags())
    with _LOCK:
        for layer in _OVERRIDES:
            flags.update(layer)
    return flags


def is_enabled(module_id: str) -> bool:
    """Return True if the named pluggable module is currently enabled."""
    if module_id not in MODULE_SPEC_BY_ID:
        raise KeyError(f"Unknown feature module: {module_id}")
    return active_flags()[module_id]


def module_catalog() -> list[dict[str, object]]:
    """Return UI/diagnostics-friendly metadata for all pluggable modules."""
    flags = active_flags()
    return [
        {
            "id": spec.module_id,
            "title": spec.title,
            "summary": spec.summary,
            "backend_module": spec.backend_module,
            "enabled": flags[spec.module_id],
        }
        for spec in MODULE_SPECS
    ]


@contextmanager
def override_modules(**overrides: bool) -> Iterator[dict[str, bool]]:
    """Temporarily override module flags (primarily for isolated testing)."""
    unknown = set(overrides) - set(MODULE_SPEC_BY_ID)
    if unknown:
        raise KeyError(f"Unknown feature module(s): {sorted(unknown)}")
    layer = {k: bool(v) for k, v in overrides.items()}
    with _LOCK:
        _OVERRIDES.append(layer)
    try:
        yield active_flags()
    finally:
        with _LOCK:
            _OVERRIDES.remove(layer)
