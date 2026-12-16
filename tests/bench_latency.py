"""2560x1440 end-to-end latency, stationary zero-jitter, and Qt native overlay render benchmark.
Isolated in a temporary sandbox state file so real user progress is NEVER touched.
"""

from __future__ import annotations

import math
import os
from pathlib import Path
import statistics
import sys
import tempfile
import time

import cv2
import numpy as np

os.environ["QT_AUTO_SCREEN_SCALE_FACTOR"] = "0"

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PyQt6.QtGui import QImage, QPainter
from PyQt6.QtWidgets import QApplication

from ap_map_overlay.database import MapDatabase
from ap_map_overlay.qt_overlay import MoonlightTransparentOverlay
from ap_map_overlay.vision_engine import VisionEngine, max_screen_corner_delta_px


def pct(vals: list[float], q: float) -> float:
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((len(s) - 1) * q))))
    return s[idx]


def main() -> None:
    app = QApplication.instance() or QApplication([])
    with tempfile.TemporaryDirectory(prefix="ap_bench_") as tmp_dir:
        db = MapDatabase(state_file=Path(tmp_dir) / "bench_state.json")
        db.update_filters(show_routes=True)
        engine = VisionEngine(db)
        overlay = MoonlightTransparentOverlay(
            db, engine, web_port=18765, register_hotkeys=False, enable_tray=False
        )
        overlay.setGeometry(0, 0, 2560, 1440)

        ref_100 = engine._atlas_bgr[100000]
        ratio = engine._atlas_ratio[100000]
        vx, vy = np.meshgrid(np.arange(2560, dtype=np.float32), np.arange(1440, dtype=np.float32))

        frames: list[tuple[np.ndarray, float, float, float]] = []
        for i in range(36):
            gt_scale = 1.32 - 0.012 * math.sin(i * 0.28) * 15.0
            gt_left = 2100.0 + i * 28.5
            gt_top = 2650.0 + 140.0 * math.sin(i * 0.19)
            f = cv2.remap(
                ref_100,
                (gt_left + vx * np.float32(gt_scale)) * np.float32(ratio),
                (gt_top + vy * np.float32(gt_scale)) * np.float32(ratio),
                cv2.INTER_LINEAR,
            )
            frames.append((f, gt_left, gt_top, gt_scale))

        # 1. Cold-open frame #0 (initial 'M' press)
        t_open0 = time.perf_counter()
        snap0 = engine.process_frame(frames[0][0], screen_rect=(0, 0, 2560, 1440))
        open_ms = (time.perf_counter() - t_open0) * 1000.0
        assert snap0.mode == "big_map" and snap0.big_map_view is not None
        base_v0 = snap0.big_map_view

        # 2. Stationary noisy hold benchmark (15 frames with video noise +-3)
        rng = np.random.default_rng(7)
        still_times: list[float] = []
        still_jitters: list[float] = []
        for _ in range(15):
            noisy = np.clip(
                frames[0][0].astype(np.int16) + rng.integers(-3, 4, size=frames[0][0].shape, dtype=np.int16),
                0,
                255,
            ).astype(np.uint8)
            t0 = time.perf_counter()
            sn_s = engine.process_frame(noisy, screen_rect=(0, 0, 2560, 1440))
            still_times.append((time.perf_counter() - t0) * 1000.0)
            assert sn_s.big_map_view is not None
            still_jitters.append(max_screen_corner_delta_px(sn_s.big_map_view, base_v0, 2560.0, 1440.0))

        # 3. Continuous 35-frame drag + zoom tracking + live Qt paint per frame
        surface = QImage(2560, 1440, QImage.Format.Format_ARGB32_Premultiplied)
        surface.fill(0)
        warm_p = QPainter(surface)
        overlay._paint_big_map_layer(warm_p, snap0, 2560.0, 1440.0, 1440.0 / 1080.0)
        warm_p.end()

        track_times: list[float] = []
        paint_times: list[float] = []
        center_errors: list[float] = []
        for f, gt_l, gt_t, gt_s in frames[1:]:
            t0 = time.perf_counter()
            snap = engine.process_frame(f, screen_rect=(0, 0, 2560, 1440))
            dt_tr = (time.perf_counter() - t0) * 1000.0
            track_times.append(dt_tr)
            assert snap.mode == "big_map" and snap.big_map_view is not None
            v = snap.big_map_view
            ecx, ecy = v.native_to_viewport(gt_l + 1280.0 * gt_s, gt_t + 720.0 * gt_s)
            center_errors.append(math.hypot(ecx - 1280.0, ecy - 720.0))

            surface.fill(0)
            tp = time.perf_counter()
            painter = QPainter(surface)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            overlay._paint_big_map_layer(painter, snap, 2560.0, 1440.0, 1440.0 / 1080.0)
            overlay._paint_top_capsule_bar(painter, snap, 2560.0, 1440.0 / 1080.0)
            painter.end()
            paint_times.append((time.perf_counter() - tp) * 1000.0)

        # 4. Pure 165Hz ATW mouse pan drag Paint benchmark (30 frames of 9px/frame drag at steady scale)
        pan_paint_times: list[float] = []
        pan_noroute_times: list[float] = []
        base_pan_v = snap.big_map_view
        assert base_pan_v is not None
        from dataclasses import replace as dc_replace
        for pi in range(30):
            v_pan = dc_replace(base_pan_v, left=base_pan_v.left - pi * 9.0, top=base_pan_v.top - pi * 4.0, is_moving=True)
            snap_pan = dc_replace(snap, big_map_view=v_pan)
            tp = time.perf_counter()
            painter = QPainter(surface)
            overlay._paint_big_map_layer(painter, snap_pan, 2560.0, 1440.0, 1440.0 / 1080.0)
            painter.end()
            pan_paint_times.append((time.perf_counter() - tp) * 1000.0)

        db.update_filters(show_routes=False)
        for pi in range(30):
            v_pan = dc_replace(base_pan_v, left=base_pan_v.left - pi * 9.0, top=base_pan_v.top - pi * 4.0, is_moving=True)
            snap_pan = dc_replace(snap, big_map_view=v_pan)
            tp = time.perf_counter()
            painter = QPainter(surface)
            overlay._paint_big_map_layer(painter, snap_pan, 2560.0, 1440.0, 1440.0 / 1080.0)
            painter.end()
            pan_noroute_times.append((time.perf_counter() - tp) * 1000.0)

        overlay.close()

    print("=== BENCHMARK RESULTS (2560x1440, 35 live pan+zoom frames + per-frame Qt Native Overlay Paint) ===")
    print(f"  Initial M-open SIFT+Atlas lock : {open_ms:6.2f} ms")
    print(
        f"  Stationary noisy hold (15f)    : p50={statistics.median(still_times):5.2f} ms | "
        f"peak-to-peak 4-corner jitter = {max(still_jitters):5.4f} px"
    )
    print(
        f"  Active pan+zoom track latency  : p50={statistics.median(track_times):6.2f} ms | "
        f"p95={pct(track_times, 0.95):6.2f} ms | max={max(track_times):6.2f} ms"
    )
    print(
        f"  Active tracking accuracy error : median={statistics.median(center_errors):5.2f} px | "
        f"max={max(center_errors):5.2f} px"
    )
    print(
        f"  2560x1440 Qt Zoom+Pan Paint    : p50={statistics.median(paint_times):6.2f} ms | "
        f"p95={pct(paint_times, 0.95):6.2f} ms"
    )
    print(
        f"  2560x1440 165Hz Pan (+Routes)  : p50={statistics.median(pan_paint_times):6.2f} ms | "
        f"p95={pct(pan_paint_times, 0.95):6.2f} ms ({1000.0 / max(0.05, statistics.median(pan_paint_times)):.0f} FPS)"
    )
    print(
        f"  2560x1440 165Hz Pan (Default)  : p50={statistics.median(pan_noroute_times):6.2f} ms | "
        f"p95={pct(pan_noroute_times, 0.95):6.2f} ms ({1000.0 / max(0.05, statistics.median(pan_noroute_times)):.0f} FPS!)"
    )
    total_med = statistics.median(track_times) + statistics.median(paint_times)
    worst_stall = pct(track_times, 0.95) + pct(paint_times, 0.95)
    print(f"  Combined E2E Compute FPS       : {1000.0 / total_med:6.1f} FPS (p95 frame budget = {worst_stall:6.2f} ms)")


if __name__ == "__main__":
    main()
