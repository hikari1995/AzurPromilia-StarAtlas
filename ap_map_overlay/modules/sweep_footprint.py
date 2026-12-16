"""Session-only sweep coverage. Map coordinates are native pixels, distances are metres."""
from __future__ import annotations

from collections import deque
from functools import lru_cache
import math
from threading import RLock

import cv2
import numpy as np

from ..feature_modules import is_enabled
from ..star_compass import CENTER, DISK_SIZE

GRID_M = 10
MARK_SEPARATION_M = 25
MAX_MARKS = 60
MASK_SIZE = 512


def active(db) -> bool:
    return bool(getattr(db, "sweep_footprint_enabled", False) and is_enabled("sweep_footprint"))


class _Grid:
    """One byte per 10 m cell, plus a fixed-resolution union mask for native rendering."""
    def __init__(self, projection):
        self.step = GRID_M * projection.scale
        self.cells = np.zeros((math.ceil(projection.scene_height / GRID_M),
                               math.ceil(projection.scene_width / GRID_M)), np.uint8)
        self.count = 0
        self.coverage = np.zeros((MASK_SIZE, MASK_SIZE), np.uint8)
        self.image = None

    def add(self, x, y, radius):
        i, j = int(x / self.step), int(y / self.step)
        if self.cells[j, i] >= radius:
            return False
        if not self.cells[j, i]:
            self.count += 1
        self.cells[j, i] = radius
        sy, sx = (MASK_SIZE / n for n in self.cells.shape)
        center = round((i + .5) * sx - .5), round((j + .5) * sy - .5)
        axes = round(radius / GRID_M * sx), round(radius / GRID_M * sy)
        cv2.ellipse(self.coverage, center, axes, 0, 0, 360, 255, -1)
        self.image = None
        return True

    def points(self, cells):
        ys, xs = np.nonzero(cells)
        return [{"npx": round((x + .5) * self.step, 3), "npy": round((y + .5) * self.step, 3),
                 "radius_m": int(cells[y, x])} for y, x in zip(ys.tolist(), xs.tolist())]

    def fog(self):
        if self.image is None:
            from PyQt6.QtGui import QImage, qRgba
            alpha = cv2.GaussianBlur(self.coverage, (5, 5), 1.1)
            indexed = QImage(alpha.data, MASK_SIZE, MASK_SIZE, MASK_SIZE, QImage.Format.Format_Indexed8)
            indexed.setColorTable([qRgba(54, 223, 186, round(i * .21)) for i in range(256)])
            self.image = indexed.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
        return self.image


class SweepFootprintTracker:
    """A single account's trip. Only confirmed frames mutate it, never live polling."""
    def __init__(self, areas):
        self._areas = areas
        self._lock = RLock()
        self._grids: dict[int, _Grid] = {}
        self._marks = deque(maxlen=MAX_MARKS)
        self._last_detection = None
        self._version = 0

    @property
    def version(self):
        with self._lock:
            return self._version

    def record(self, area_id, npx, npy, radius_m=50.0):
        area = self._areas.get(area_id)
        if not is_enabled("sweep_footprint") or not area or radius_m not in (50, 100):
            return False
        proj = area.projection
        if not (0 <= npx < proj.width and 0 <= npy < proj.height):
            return False
        with self._lock:
            if area_id not in self._grids:
                self._grids[area_id] = _Grid(proj)
            if not self._grids[area_id].add(npx, npy, radius_m):
                return False
            self._version += 1
            return True

    def record_kibo(self, area_id, npx, npy, ts):
        area = self._areas.get(area_id)
        if not is_enabled("sweep_footprint") or not area or not math.isfinite(ts):
            return False
        proj = area.projection
        if not (0 <= npx < proj.width and 0 <= npy < proj.height):
            return False
        with self._lock:
            if any(aid == area_id and math.hypot(x - npx, y - npy) <= MARK_SEPARATION_M * proj.scale
                   for aid, x, y, _ in self._marks):
                return False
            self._marks.append((area_id, npx, npy, ts))
            self._version += 1
            return True

    def observe(self, snap, radius_m, radar, now):
        if not (snap.mode == "overworld" and snap.player_known and snap.minimap_confidence >= .45):
            return
        aid = snap.active_area_id
        with self._lock:
            self.record(aid, snap.player_npx, snap.player_npy, radius_m)
            if (radar is None or radar.position is None or radar.last_hit != now
                    or radar.acquired_frame == self._last_detection or snap.mm_1080_px_per_native <= 0):
                return
            # Radar samples a 246 px resampling of a north-up, 184 logical-pixel disc.
            factor = 184 / DISK_SIZE / snap.mm_1080_px_per_native * radar.config.distance_multiplier
            x, y = radar.position
            self.record_kibo(aid, snap.player_npx + (x - CENTER) * factor,
                             snap.player_npy + (y - CENTER) * factor, snap.timestamp)
            self._last_detection = radar.acquired_frame

    def clear(self, area_id=None):
        with self._lock:
            if area_id is None:
                self._grids.clear()
                self._marks.clear()
            else:
                self._grids.pop(area_id, None)
                self._marks = deque((m for m in self._marks if m[0] != area_id), maxlen=MAX_MARKS)
            self._version += 1

    def summary(self, area_id):
        with self._lock:
            grid = self._grids.get(area_id)
            return {"footprint_version": self._version, "footprint_cells": grid.count if grid else 0,
                    "footprint_kibo_count": sum(mark[0] == area_id for mark in self._marks)}

    def snapshot(self, area_id):
        # Copy one byte per grid cell, then build the much larger web response
        # outside the capture/render lock. The marks and grid share one version.
        with self._lock:
            grid = self._grids.get(area_id)
            cells = grid.cells.copy() if grid else None
            version = self._version
            marks = [{"npx": x, "npy": y, "ts": ts} for aid, x, y, ts in self._marks if aid == area_id]
        return {"area_id": area_id, "footprint_version": version,
                "cells": grid.points(cells) if grid else [], "marks": marks}

    def layer(self, area_id):
        with self._lock:
            grid = self._grids.get(area_id)
            return (grid.fog() if grid else None,
                    tuple((x, y) for aid, x, y, _ in self._marks if aid == area_id))


@lru_cache(maxsize=12)
def _diamond(r):
    from PyQt6.QtCore import QPointF, Qt
    from PyQt6.QtGui import QColor, QImage, QPainter, QPen, QPolygonF

    image = QImage(2*r, 2*r, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(0)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.translate(r, r)
    for fraction, fill, stroke in ((.86, "#302737", "#FFE498"), (.54, "#FFBF42", "#FFF0AB")):
        d = r * fraction
        painter.setBrush(QColor(fill))
        painter.setPen(QPen(QColor(stroke), 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        painter.drawPolygon(QPolygonF([QPointF(0, -d), QPointF(d, 0), QPointF(0, d), QPointF(-d, 0)]))
    painter.end()
    return image


def map_layer(db, aid, left, top, zoom, right, height, ui_scale):
    """One merged texture below map content. Markers draw above the ordinary POIs."""
    if not active(db) or not (db.overlay_enabled and db.overlay_bigmap_enabled):
        return None, ()
    proj = db.areas[aid].projection
    image, points = db.footprint_tracker.layer(aid)
    fog = (image, -left * zoom, -top * zoom, proj.width * zoom, proj.height * zoom) if image else None
    r = round(12 * ui_scale)
    markers = []
    for x, y in points:
        sx, sy = (x - left) * zoom, (y - top) * zoom
        if -r < sx < right + r and -r < sy < height + r:
            markers.append((_diamond(r), sx - r, sy - r))
    return fog, markers
