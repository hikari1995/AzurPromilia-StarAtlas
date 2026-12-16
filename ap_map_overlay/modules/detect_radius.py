"""Independent module: customizable detection radius presets & bounds (detect_radius)."""
from __future__ import annotations

import math

from ..feature_modules import is_enabled

MODULE_ID = "detect_radius"
DEFAULT_DETECT_RADIUS_M = 85.0 * 0.58  # 49.3 m standard outdoor minimap radius
MIN_DETECT_RADIUS_M = 30.0
MAX_DETECT_RADIUS_M = 120.0

PRESET_RADII: tuple[dict[str, object], ...] = (
    {"value": round(DEFAULT_DETECT_RADIUS_M, 1), "label": "50m", "hint": "小地图标准探测范围"},
    {"value": 80.0, "label": "80m", "hint": "滑翔宽视野扫图"},
    {"value": 100.0, "label": "100m", "hint": "坐骑飞行全图扫图"},
)


def clamp_detect_radius_m(value: object) -> float:
    """Validate and clamp a user-chosen detection radius into [30, 120] meters."""
    if type(value) not in (int, float) or not math.isfinite(float(value)):
        raise ValueError("探测半径须为有效数字（30～120 米）")
    return round(max(MIN_DETECT_RADIUS_M, min(MAX_DETECT_RADIUS_M, float(value))), 1)


def bootstrap_payload() -> dict[str, object]:
    """Return frontend configuration gated by the detect_radius module flag."""
    if not is_enabled(MODULE_ID):
        return {
            "enabled": False,
            "default_m": DEFAULT_DETECT_RADIUS_M,
        }
    return {
        "enabled": True,
        "default_m": DEFAULT_DETECT_RADIUS_M,
        "min_m": MIN_DETECT_RADIUS_M,
        "max_m": MAX_DETECT_RADIUS_M,
        "presets": [dict(item) for item in PRESET_RADII],
    }
