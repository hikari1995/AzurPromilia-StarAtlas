"""Camera-relative navigation from a north-up, normalized 246 px minimap."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import logging
import math
from typing import TYPE_CHECKING

import cv2
import numpy as np

from .app_meta import STATIC_DIR

if TYPE_CHECKING:
    from .gps_router import GpsWaypoint
    from .vision_engine import VisionSnapshot

ICON_PATH = STATIC_DIR / "assets/special_kibo_compass.png"
EGG_TEMPLATE_PATH = STATIC_DIR / "assets/rare_kibo_egg_template.png"
DISK_SIZE = 246
CENTER = DISK_SIZE / 2
_STRONG_ATLAS_FIX = .55
log = logging.getLogger(__name__)


def map_bearing(dx: float, dy: float) -> float:
    """Bearing of a native map pixel displacement; screen Y increases south."""
    return math.degrees(math.atan2(dx, -dy)) % 360.0


def relative_bearing(bearing: float, view_heading: float) -> float:
    return (bearing - view_heading + 180.0) % 360.0 - 180.0


@dataclass(frozen=True, slots=True)
class CompassTarget:
    angle_deg: float
    distance_m: float
    label: str = ""
    opacity: float = 1.0
    waypoint_index: int | None = None


@dataclass(frozen=True, slots=True)
class StarCompassState:
    active: bool = False
    gps: CompassTarget | None = None
    kibo: CompassTarget | None = None
    sound_edge: bool = False
    radar_locked: bool = True
    kibo_acquired_frame: int | None = None

    @property
    def is_empty(self) -> bool:
        return not self.active or (self.gps is None and self.kibo is None)


@dataclass(frozen=True, slots=True)
class RadarCalibration:
    """Distances and geometry are in the 246 px disk, HSV uses OpenCV units."""
    # A weaker registration needs measured HUD geometry to open the same gate.
    min_lock_confidence: float = 0.45
    usable_radius_px: float = .98 * CENTER + 1  # One pixel for HUD resampling/registration.
    body_hsv_min: tuple[int, int, int] = (99, 40, 105)
    body_hsv_max: tuple[int, int, int] = (165, 255, 255)
    gold_hsv_min: tuple[int, int, int] = (4, 72, 132)
    gold_hsv_max: tuple[int, int, int] = (33, 255, 255)
    icon_height_range_px: tuple[int, int] = (14, 49)
    min_shape_iou: float = 0.65
    min_gold_recall: float = 0.46
    min_color_correlation: float = 0.70
    confirm_frames: int = 3
    atlas_hold_s: float = 2.5
    target_hold_s: float = 1.0
    fade_out_s: float = .35
    position_tolerance_px: float = 9.0
    max_gap_s: float = 0.75
    sound_cooldown_s: float = 15.0
    distance_multiplier: float = 1.0
    static_artifact_travel_m: float = 18.0
    static_artifact_shift_px: float = 5.0

    def __post_init__(self):
        thresholds = (self.min_lock_confidence, self.min_shape_iou, self.min_gold_recall,
                      self.min_color_correlation)
        if not all(0 < value <= 1 for value in thresholds):
            raise ValueError("Confidence and match thresholds must be in (0, 1].")
        if not (0 < self.usable_radius_px <= CENTER
                and 0 < self.icon_height_range_px[0] <= self.icon_height_range_px[1] < DISK_SIZE
                and self.confirm_frames >= 2 and self.atlas_hold_s > 0
                and self.target_hold_s > 0 and self.fade_out_s > 0
                and self.position_tolerance_px > 0 and self.max_gap_s > 0
                and self.sound_cooldown_s >= 0 and self.distance_multiplier > 0):
            raise ValueError("Invalid minimap geometry, calibration or frame counts.")


# Sample independent annuli so a white POI, label or the central arrow cannot
# masquerade as a wide translucent sector extending out from the player.
_ANGLES = np.deg2rad(np.arange(360, dtype=np.float32))
_RADII = np.linspace(15, 76, 24, dtype=np.float32)[:, None]
_FAN_X = CENTER + _RADII * np.sin(_ANGLES)
_FAN_Y = CENTER - _RADII * np.cos(_ANGLES)
_FADE_RADII = np.arange(28, 64, dtype=np.float32)[:, None]
_FADE_X = CENTER + _FADE_RADII * np.sin(_ANGLES)
_FADE_Y = CENTER - _FADE_RADII * np.cos(_ANGLES)


def _angular_runs(lit: np.ndarray):
    for start in np.flatnonzero(lit & ~np.roll(lit, 1)):
        length = 1
        while length < len(lit) and lit[(start + length) % len(lit)]:
            length += 1
        yield start, length


def _faded_sector_heading(disk: np.ndarray) -> float | None:
    # A translucent cone can cross a coastline. On uninterrupted terrain its
    # white contribution decays smoothly with radius in *all three* channels.
    # Start beyond the central player/ore stack and stop short of rim icons.
    samples = cv2.remap(disk[:, :, :3], _FADE_X, _FADE_Y, cv2.INTER_LINEAR).astype(np.float32)
    bands = np.median(samples.reshape(6, 6, len(_ANGLES), 3), axis=1)
    radius = np.arange(6, dtype=np.float32) - 2.5
    slope = np.einsum("r,rac->ac", radius, bands) / np.dot(radius, radius)
    fit = bands.mean(axis=0) + radius[:, None, None] * slope
    error = np.sqrt(np.mean((bands - fit) ** 2, axis=(0, 2)))
    drop = -5 * slope
    lit = (drop.min(axis=1) > 8) & (drop.mean(axis=1) > 14) & (error < 5)
    light = bands.mean(axis=2)
    headings = []
    for start, length in _angular_runs(lit):
        if not 12 <= length <= 120:
            continue
        end = start + length - 1
        # At least one flank must expose unlit terrain. A hillside can have
        # the same radial slope on both sides and provides no camera bearing.
        for inside, outside in ((start + 3, start - 6), (end - 3, end + 6)):
            flank = light[:, outside % len(lit)]
            contrast = light[:, inside % len(lit)] - flank
            if (np.count_nonzero(contrast > 12) >= 4 and np.ptp(flank) < 15
                    and contrast[:2].mean() - contrast[-2:].mean() > 8):
                # Interpolate the two transitions in the limiting radial drop.
                # Indices stay unwrapped, including for a cone crossing north.
                margin = np.minimum.reduce((drop.min(axis=1) - 8, drop.mean(axis=1) - 14, 5 - error))
                lo = _edge_crossing(margin, start, -1)
                hi = _edge_crossing(margin, end, 1)
                headings.append(((lo + hi) * .5) % 360)
                break
    return float(headings[0]) if len(headings) == 1 else None


def _edge_crossing(margin, inside, direction):
    a = margin[inside % len(margin)]
    b = margin[(inside + direction) % len(margin)]
    return inside + direction * float(np.clip(a / max(1e-6, a - b), 0, 1))


def sector_heading(disk: np.ndarray) -> float | None:
    samples = cv2.remap(disk[:, :, :3], _FAN_X, _FAN_Y, cv2.INTER_LINEAR).astype(np.float32)
    b, g, r = samples.transpose(2, 0, 1)
    # White and pale cyan both lift blue and green above the terrain baseline.
    light = np.minimum(b, g) - 0.42 * (samples.max(axis=2) - samples.min(axis=2))
    bands = np.median(light.reshape(4, 6, -1), axis=1)
    bands -= np.median(bands, axis=1, keepdims=True)
    bands = (np.roll(bands, 1, axis=1) + 2 * bands + np.roll(bands, -1, axis=1)) * 0.25
    threshold = np.maximum(11.0, 0.47 * np.percentile(bands, 94, axis=1, keepdims=True))
    evidence = bands > threshold
    # Allow an icon to occlude two annuli over part of an otherwise continuous fan.
    lit = evidence.sum(axis=0) >= 2
    candidates = []
    for start, length in _angular_runs(lit):
        if 24 <= length <= 120:
            indices = (start + np.arange(length)) % len(lit)
            # Both flanks must step back down. Coastlines and roads often have
            # one sharp flank with a broad bright plateau beyond the other.
            before = bands[:, (start + np.arange(-12, -3)) % len(lit)].mean(axis=1)
            after = bands[:, (start + length + np.arange(3, 12)) % len(lit)].mean(axis=1)
            left = bands[:, indices[:9]].mean(axis=1) - before
            right = bands[:, indices[-9:]].mean(axis=1) - after
            if np.count_nonzero(left > 8) < 3 or np.count_nonzero(right > 8) < 3:
                continue
            runs = evidence[:, indices]
            supported = np.flatnonzero(runs.mean(axis=1) >= 0.73)
            if len(supported) >= 3:
                # Locate each half-height crossing in the continuous intensity
                # profile. Independent annuli suppress a POI on a single flank.
                centers = []
                for row in supported:
                    plateau = np.median(bands[row, indices])
                    flanks = []
                    for edge, direction, base in ((start, 1, before[row]), (start+length-1, -1, after[row])):
                        margin = bands[row] - (base + plateau) * .5
                        span = edge + direction * np.arange(-6, 10)
                        hits = np.flatnonzero(margin[span % len(lit)] > 0)
                        if len(hits) and hits[0] > 0:
                            flanks.append(_edge_crossing(margin, span[hits[0]], -direction))
                    if len(flanks) == 2:
                        centers.append(sum(flanks) * .5)
                if not centers:
                    continue
                strength = float(np.median(bands[:, indices])) * math.sqrt(length)
                candidates.append((strength, float(np.median(centers)) % 360))
    candidates.sort(reverse=True)
    if not candidates:
        return _faded_sector_heading(disk)
    if len(candidates) > 1 and candidates[1][0] >= 0.78 * candidates[0][0]:
        return None
    return candidates[0][1]


class ViewHeading:
    def __init__(self):
        self.angle: float | None = None
        self.last_update: float | None = None
        self.last_sector = -math.inf
        self.sector_visible = False

    def update(self, disk: np.ndarray | None, arrow_deg: float | None, now: float) -> float | None:
        measurement = sector_heading(disk) if disk is not None else None
        self.sector_visible = measurement is not None
        if measurement is not None:
            self.last_sector = now
        elif now - self.last_sector >= 0.12:
            measurement = arrow_deg  # The vision engine already shape-validated the native chevron.
        dt = 0.0 if self.last_update is None else max(0.0, now - self.last_update)
        if not self.sector_visible:
            dt = min(dt, max(0., now - self.last_sector - .12))
        self.last_update = now
        if measurement is None or not math.isfinite(measurement):
            return self.angle
        if self.angle is None:
            self.angle = measurement % 360
        else:
            delta = relative_bearing(measurement, self.angle)
            tau = .045 if self.sector_visible else .08
            self.angle = (self.angle + delta * (-math.expm1(-dt / tau))) % 360
        return self.angle


@dataclass(frozen=True)
class _EggStructure:
    shell_sectors: np.ndarray
    landmarks: tuple[np.ndarray, ...]
    ear_band: slice
    ear_columns: tuple[np.ndarray, ...]
    gold_top: np.ndarray
    interior: np.ndarray
    gray: np.ndarray
    gradient: np.ndarray


def _gradient(gray):
    return np.dstack((cv2.Sobel(gray, cv2.CV_32F, 1, 0), cv2.Sobel(gray, cv2.CV_32F, 0, 1)))


def _top_edge(mask):
    return np.where(mask.any(axis=0), mask.argmax(axis=0), mask.shape[0])


def _egg_structure(body, detail, opaque, colors):
    h, w = body.shape
    y, x = np.mgrid[:h, :w]
    x, y = (x + .5) / w, (y + .5) / h
    octant = (np.arctan2(y - .55, x - .5) * (4 / np.pi) + 8).astype(int) % 8
    shell = np.where((detail != 0) & (body == 0), octant + 1, 0).astype(np.uint8)
    ears = (y >= .29) & (y < .39)
    left = ears & (x < .50) & (body != 0)
    right = ears & (x >= .57) & (body != 0)
    notch = ears & (x >= .46) & (x < .62) & (shell != 0)
    band = slice(round(.23*h), round(.49*h))
    columns = tuple((x[0] >= lo) & (x[0] < hi) for lo, hi in ((.32, .46), (.60, .73), (.49, .59)))
    gray = cv2.cvtColor(colors, cv2.COLOR_BGR2GRAY)
    return _EggStructure(shell, (left, right, notch), band, columns, _top_edge(body[band]),
                         cv2.erode(opaque, np.ones((3, 3), np.uint8)),
                         gray, _gradient(gray))


@dataclass(frozen=True)
class _Template:
    body: np.ndarray
    detail: np.ndarray
    colors: np.ndarray
    bounds: tuple[int, int, int, int]
    body_area: int
    detail_area: int
    egg: _EggStructure | None


@dataclass(frozen=True)
class _IconMatch:
    """Normalized disk coordinates and mean shape IoU, detail recall and foreground colour correlation."""
    center: tuple[float, float]
    box: tuple[int, int, int, int]
    score: float


def _color_ranges(config: RadarCalibration, egg: bool):
    if egg:  # Gold silhouette and its low-saturation, pale shell.
        return ((12, 48, 124), (38, 255, 255)), ((0, 0, 160), (179, 62, 255))
    return (config.body_hsv_min, config.body_hsv_max), (config.gold_hsv_min, config.gold_hsv_max)


@lru_cache(maxsize=8)
def _templates(config: RadarCalibration, egg: bool) -> tuple[_Template, ...]:
    path = EGG_TEMPLATE_PATH if egg else ICON_PATH
    try:
        sprite = cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_UNCHANGED)
    except (OSError, cv2.error):
        sprite = None
    if sprite is None or sprite.ndim != 3 or sprite.shape[2] != 4:
        log.warning("特殊奇波模板缺失或损坏：%s", path.name)
        return ()
    body_range, detail_range = _color_ranges(config, egg)
    low, high = config.icon_height_range_px
    result = []
    for h in sorted({*range(low, high + 1, 2), high}):
        w = max(1, round(h * sprite.shape[1] / sprite.shape[0]))
        interp = cv2.INTER_AREA if h < sprite.shape[0] else cv2.INTER_LINEAR
        image = cv2.resize(sprite, (w, h), interpolation=interp)
        colors = image[:, :, :3]
        hsv = cv2.cvtColor(colors, cv2.COLOR_BGR2HSV)
        opaque = np.uint8(image[:, :, 3] >= 195)
        body = cv2.inRange(hsv, *body_range) & opaque
        detail = cv2.inRange(hsv, *detail_range) & opaque
        if body.any() and detail.any():
            structure = _egg_structure(body, detail, opaque, colors) if egg else None
            result.append(_Template(body, detail, colors, cv2.boundingRect(body),
                                    cv2.countNonZero(body), cv2.countNonZero(detail), structure))
    return tuple(result)


def _matches_egg(egg, bgr, valid, body, detail):
    # The pale shell must surround the gold figure on every observable side.
    # Outside the minimap genuinely missing sectors and ears cast no votes.
    sectors = egg.shell_sectors[valid != 0]
    expected = np.bincount(sectors, minlength=9)[1:]
    actual = np.bincount(sectors[detail[valid != 0] != 0], minlength=9)[1:]
    if np.any((expected >= 3) & (actual < .61 * expected)):
        return False
    for region, observed in zip(egg.landmarks, (body, body, detail)):
        visible = region & (valid != 0)
        n = np.count_nonzero(visible)
        if n >= 2 and np.count_nonzero(observed[visible]) < .55 * n:
            return False
    # A bright oval can overlap each colour mask separately. Its upper
    # contour has a single crown. Both visible ears must rise above the notch.
    visible_cols = valid[egg.ear_band].all(axis=0)
    left, right, notch = (cols & visible_cols for cols in egg.ear_columns)
    if notch.any():
        tops = _top_edge(body[egg.ear_band])
        expected_notch, actual_notch = np.median(egg.gold_top[notch]), np.median(tops[notch])
        for ear in (left, right):
            if ear.any():
                depth = expected_notch - np.median(egg.gold_top[ear])
                if depth >= 1 and actual_notch - np.median(tops[ear]) < .35 * depth:
                    return False
    inside = (egg.interior & cv2.erode(valid, np.ones((3, 3), np.uint8))) != 0
    n = np.count_nonzero(inside)
    if n < 12 or np.count_nonzero(bgr[inside].min(axis=1) >= 249) > .55 * n:
        return False
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    a, b = gray[inside].astype(np.float32), egg.gray[inside].astype(np.float32)
    a -= a.mean()
    b -= b.mean()
    if np.vdot(a, b) < .70 * max(1., np.linalg.norm(a) * np.linalg.norm(b)):
        return False
    a, b = _gradient(gray)[inside], egg.gradient[inside]
    return np.vdot(a, b) >= .52 * max(1., np.linalg.norm(a) * np.linalg.norm(b))


def _match_score(stamp: _Template, bgr, valid, body, detail, cfg: RadarCalibration) -> float:
    visible_body = stamp.body & valid
    union = cv2.countNonZero(visible_body | body)
    iou = cv2.countNonZero(visible_body & body) / max(1, union)
    if iou < cfg.min_shape_iou or cv2.countNonZero(visible_body) < max(7, .25 * stamp.body_area):
        return 0.0
    visible_detail = stamp.detail & valid
    count = cv2.countNonZero(visible_detail)
    if count < max(3, .08 * stamp.detail_area):
        return 0.0
    recall = cv2.countNonZero(visible_detail & detail) / count
    if recall < cfg.min_gold_recall:
        return 0.0
    ink = (visible_body | visible_detail) != 0
    actual = bgr[ink].astype(np.float32)
    expected = stamp.colors[ink].astype(np.float32)
    actual -= actual.mean(axis=0)
    expected -= expected.mean(axis=0)
    corr = float(np.vdot(actual, expected)) / max(1.0, np.linalg.norm(actual) * np.linalg.norm(expected))
    if corr < cfg.min_color_correlation or (stamp.egg and not _matches_egg(stamp.egg, bgr, valid, body, detail)):
        return 0.0
    return float((iou + recall + min(1., corr)) / 3)


class SpecialKiboRadar:
    def __init__(self, calibration: RadarCalibration = RadarCalibration()):
        self.config = calibration
        y, x = np.ogrid[:DISK_SIZE, :DISK_SIZE]
        self.disk_mask = np.uint8((x - CENTER)**2 + (y - CENTER)**2 <= calibration.usable_radius_px**2)
        self.pad = calibration.icon_height_range_px[1] + 2
        self._valid = np.pad(self.disk_mask, self.pad)
        self.last_sound = -math.inf
        self.clear()

    def clear(self):
        self.pending: tuple[float, float] | None = None
        self.position: tuple[float, float] | None = None
        self.hits = 0
        self.last_frame: int | None = None
        self.last_observation = self.last_hit = self.last_atlas_fix = -math.inf
        self._anchor_hit: tuple[float, float] | None = None
        self._anchor_player: tuple[float, float] | None = None
        self._suppressed_hit: tuple[float, float] | None = None
        self._suppressed_last = -math.inf
        self.acquired_frame = None

    def has_atlas_fix(self, snap: VisionSnapshot) -> bool:
        if not snap.minimap_confidence >= self.config.min_lock_confidence:
            return False
        if snap.minimap_confidence >= _STRONG_ATLAS_FIX:
            return True
        # Only an accepted, current overworld registration supplies both the
        # measured player-chevron geometry and scale. A coast has zero confidence.
        radius = 92 * snap.minimap_ui_scale
        w, h = snap.viewport_screen_rect[2:]
        return (snap.window_found and snap.mm_1080_px_per_native > 0 and radius > 0
                and radius <= snap.minimap_cx <= w - radius and radius <= snap.minimap_cy <= h - radius)

    def lock_alive(self, now: float) -> bool:
        return 0 <= now - self.last_atlas_fix <= self.config.atlas_hold_s

    def has_recent_fix(self, snap: VisionSnapshot, now: float) -> bool:
        return (snap.mode == "overworld" and snap.player_known and
                (self.has_atlas_fix(snap) or self.lock_alive(now)))

    def opacity(self, now: float) -> float:
        if self.position is None or not self.lock_alive(now):
            return 0.0
        elapsed = max(0.0, now - self.last_hit - self.config.target_hold_s)
        return max(0.0, 1.0 - elapsed / self.config.fade_out_s)

    def _fit_component(self, component, templates, bgr, body, detail) -> _IconMatch | None:
        x, y, w, h, area = component
        cx = cy = CENTER + self.pad
        far_x = max(abs(x - cx), abs(x + w - 1 - cx))
        far_y = max(abs(y - cy), abs(y + h - 1 - cy))
        clipped = math.hypot(far_x, far_y) >= self.config.usable_radius_px - 2
        best = None
        for stamp in templates:
            bx, by, bw, bh = stamp.bounds
            if w > bw + 3 or h > bh + 3 or (not clipped and (w < bw - 3 or h < bh - 3)):
                continue
            if area < (.18 if clipped else .48) * stamp.body_area or area > 1.65 * stamp.body_area:
                continue
            th, tw = stamp.body.shape
            # Align the observed component with the expected coloured body.
            # At the rim its missing half may extend beyond any side of the ROI.
            left, right = sorted((x - bx, x + w - bx - bw))
            top, bottom = sorted((y - by, y + h - by - bh))
            search = np.s_[top-1:bottom+th+1, left-1:right+tw+1]
            if cv2.countNonZero(detail[search]) < 3:
                continue
            agreement = cv2.matchTemplate(body[search], stamp.body, cv2.TM_CCORR)
            if clipped:
                visible = cv2.matchTemplate(self._valid[search], stamp.body, cv2.TM_CCORR)
                agreement -= .5 * visible  # Minimise mismatches using only in-disk pixels.
            ox, oy = cv2.minMaxLoc(agreement)[3]
            x0, y0 = left - 1 + ox, top - 1 + oy
            region = np.s_[y0:y0+th, x0:x0+tw]
            score = _match_score(stamp, bgr[region], self._valid[region], body[region], detail[region], self.config)
            if score > 0 and (best is None or score > best.score):
                px, py = x0 - self.pad, y0 - self.pad
                best = _IconMatch((px + (tw-1)/2, py + (th-1)/2), (px, py, tw, th), score)
        # Fit first, then gate the inferred centre. Clamping candidates to the
        # circle could pull an icon whose centre is outside into the radar.
        if best is not None and math.dist(best.center, (CENTER, CENTER)) <= self.config.usable_radius_px:
            return best
        return None

    def _find_icon(self, disk: np.ndarray) -> _IconMatch | None:
        p = self.pad
        hsv = cv2.cvtColor(disk[:, :, :3], cv2.COLOR_BGR2HSV)
        bgr = None
        best = None
        for egg in (False,):
            body_range, detail_range = _color_ranges(self.config, egg)
            body = cv2.inRange(hsv, *body_range) & self.disk_mask
            if cv2.countNonZero(body) < 7:
                continue
            detail = cv2.inRange(hsv, *detail_range) & self.disk_mask
            if cv2.countNonZero(detail) < 3:
                continue
            _, _, stats, _ = cv2.connectedComponentsWithStats(body)
            if bgr is None:
                bgr = cv2.copyMakeBorder(disk[:, :, :3], p, p, p, p, cv2.BORDER_CONSTANT)
            body = cv2.copyMakeBorder(body, p, p, p, p, cv2.BORDER_CONSTANT)
            detail = cv2.copyMakeBorder(detail, p, p, p, p, cv2.BORDER_CONSTANT)
            templates = _templates(self.config, egg)
            for x, y, w, h, area in stats[1:].tolist():
                if area < 7 or min(w, h) < 2 or max(w, h) > self.config.icon_height_range_px[1]:
                    continue
                match = self._fit_component((x+p, y+p, w, h, area), templates, bgr, body, detail)
                if match is not None and (best is None or match.score > best.score):
                    best = match
        return best

    def observe(self, snap: VisionSnapshot, disk: np.ndarray | None, now: float) -> bool:
        cfg = self.config
        if not self.has_recent_fix(snap, now):
            self.clear()
            return False
        if self.last_frame == snap.frame_id:
            return False
        if not 0 <= now - self.last_observation <= cfg.max_gap_s:
            self.pending, self.hits = None, 0
        if self.has_atlas_fix(snap):
            self.last_atlas_fix = now
        if now < self.last_observation or self.opacity(now) <= 0:
            self.position = None
        self.last_frame, self.last_observation = snap.frame_id, now
        match = self._find_icon(disk) if disk is not None and disk.shape[:2] == (DISK_SIZE, DISK_SIZE) else None
        hit = match.center if match is not None else None
        if hit is None:
            self._anchor_hit = self._anchor_player = None
            if self._suppressed_hit is not None and now - self._suppressed_last > cfg.target_hold_s:
                self._suppressed_hit = None
        else:
            if self._suppressed_hit is not None:
                if math.dist(hit, self._suppressed_hit) <= cfg.position_tolerance_px:
                    self._suppressed_last = now
                    self.pending = self.position = None
                    self.hits = 0
                    return False
                self._suppressed_hit = None
            if self.has_atlas_fix(snap) and math.isfinite(snap.player_wx) and math.isfinite(snap.player_wz):
                ppos = (snap.player_wx, snap.player_wz)
                if self._anchor_hit is None or math.dist(hit, self._anchor_hit) > cfg.static_artifact_shift_px:
                    self._anchor_hit, self._anchor_player = hit, ppos
                elif self._anchor_player is not None and math.dist(ppos, self._anchor_player) >= cfg.static_artifact_travel_m:
                    # A genuine wild kibo is stationary in world space and must shift on the minimap
                    # when the player travels >= 18m; a screen-locked mount/HUD icon stays fixed here.
                    self._suppressed_hit = hit
                    self._suppressed_last = now
                    self._anchor_hit = self._anchor_player = None
                    self.pending = self.position = None
                    self.hits = 0
                    return False
        if hit is None:
            self.pending, self.hits = None, 0
        elif self.pending is None or math.dist(self.pending, hit) > cfg.position_tolerance_px:
            self.pending, self.hits = hit, 1
        else:
            self.pending = hit
            self.hits += 1
        steady = hit is not None and self.position is not None and math.dist(self.position, hit) <= cfg.position_tolerance_px
        if hit is not None and (steady or self.hits >= cfg.confirm_frames):
            if steady:
                self.position = tuple((old + new) * 0.5 for old, new in zip(self.position, hit))
            else:
                self.position = hit
                # A new confirmed detection is independent of the audio cooldown.
                self.acquired_frame = snap.frame_id
            self.last_hit = now
            if not steady and now - self.last_sound >= cfg.sound_cooldown_s:
                self.last_sound = now
                return True
        return False


class StarCompass:
    """Advance vision once per captured frame. Snapshot reads only project targets."""
    def __init__(self, calibration: RadarCalibration = RadarCalibration()):
        self.radar = SpecialKiboRadar(calibration)
        self.reset()

    def reset(self):
        self.context = None
        self.radar_settings = None
        self.heading = ViewHeading()
        self.radar.clear()
        self.frame = self.sound_frame = -1
        self.last_observation = -math.inf

    def configure(self, snap: VisionSnapshot, enabled: bool, radar_enabled: bool,
                  profile_revision: int, radar_revision: int) -> bool:
        if not enabled or snap.mode != "overworld" or not snap.player_known:
            if self.context is not None:
                self.reset()
            return False
        context = (profile_revision, snap.window_hwnd, snap.active_area_id, snap.viewport_screen_rect[2:])
        if context != self.context:
            self.reset()
            self.context = context
        settings = (radar_revision, radar_enabled)
        if settings != self.radar_settings:
            self.radar.clear()
            self.sound_frame = -1
        self.radar_settings = settings
        return True

    def observe(self, snap: VisionSnapshot, disk: np.ndarray | None, now: float, *, radar_enabled: bool) -> bool:
        if self.context is None or snap.mode != "overworld" or not snap.player_known:
            self.reset()
            return False
        if snap.frame_id == self.frame:
            return False
        if now - self.last_observation > self.radar.config.max_gap_s:
            self.heading = ViewHeading()
        self.frame, self.last_observation = snap.frame_id, now
        self.heading.update(disk, snap.player_heading_deg, now)
        if not radar_enabled and self.radar.has_atlas_fix(snap):
            self.radar.last_atlas_fix = now
        if radar_enabled and self.radar.observe(snap, disk, now):
            self.sound_frame = self.frame
            return True
        return False

    def snapshot(self, snap: VisionSnapshot, target: GpsWaypoint | None, projection_scale: float,
                 *, now: float | None = None, waypoint_index: int | None = None) -> StarCompassState:
        view = self.heading.angle
        if (self.context is None or snap.mode != "overworld" or not snap.player_known
                or self.frame != snap.frame_id or view is None):
            return StarCompassState()
        gps = kibo = None
        if target is not None and target.area_id == snap.active_area_id:
            bearing = map_bearing(target.native_px - snap.player_npx, target.native_py - snap.player_npy)
            distance = math.hypot(target.world_x - snap.player_wx, target.world_z - snap.player_wz)
            gps = CompassTarget(relative_bearing(bearing, view), distance, target.label,
                                waypoint_index=waypoint_index)
        scale = snap.mm_1080_px_per_native * projection_scale
        now = self.last_observation if now is None else now
        opacity = self.radar.opacity(now)
        if self.radar.position is not None and opacity > 0 and scale > 0 and math.isfinite(scale):
            dx, dy = (v - CENTER for v in self.radar.position)
            cfg = self.radar.config
            distance = math.hypot(dx, dy) * (184 / DISK_SIZE) / scale * cfg.distance_multiplier
            kibo = CompassTarget(relative_bearing(map_bearing(dx, dy), view), distance,
                                 opacity=opacity)
        radar_locked = self.radar_settings[1] and self.radar.lock_alive(now)
        return StarCompassState(True, gps, kibo, kibo is not None and self.sound_frame == self.frame,
                                radar_locked, self.radar.acquired_frame if kibo else None)
