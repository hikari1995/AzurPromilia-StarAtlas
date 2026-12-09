(() => {
  const canvas = document.getElementById("mapCanvas");
  const ctx = canvas.getContext("2d");

  const state = {
    areas: [],
    areaMap: {},
    filterGroups: [],
    groupMeta: {},
    currentAreaId: 100000,
    loadedAreaId: 0,
    knownVersion: -1,
    reqSeq: 0,
    followVisionArea: true,
    viewMode: new URLSearchParams(window.location.search).get("mode") === "overlay" ? "overlay" : "atlas",
    filters: {
      active_groups: [],
      show_routes: false,
      hide_done: false,
      auto_verify_kibo_puzzle: true,
      auto_verify_chest_wumi: true,
      auto_verify_astraxiom: false,
      search_query: "",
    },
    pois: [],
    stats: null,
    vision: null,
    gps: null,
    knownGpsVersion: -1,
    gpsDrawMode: false,
    previewRoute: null,
    hoverStroke: null,
    guideOpen: false,
    camLeft: 1800,
    camTop: 2200,
    camZoom: 0.35,
    dragging: false,
    dragMoved: false,
    dragStartX: 0,
    dragStartY: 0,
    dragStartLeft: 0,
    dragStartTop: 0,
    hoveredPoi: null,
    selectedPoi: null,
    seenToastIds: new Set(),
  };

  const mapImages = {};
  const iconImages = {};
  const importedStrokes = new WeakMap();

  function getMapImage(areaId, kind) {
    const key = `${areaId}_${kind}`;
    if (!mapImages[key]) {
      const img = new Image();
      img.src = `/assets/map/${areaId}/${kind}`;
      img.onload = () => requestRender();
      mapImages[key] = img;
    }
    return mapImages[key];
  }

  function getIconImage(iconRel) {
    if (!iconRel) return null;
    if (!iconImages[iconRel]) {
      const img = new Image();
      img.src = `/assets/icon/${iconRel}`;
      img.onload = () => requestRender();
      iconImages[iconRel] = img;
    }
    return iconImages[iconRel];
  }

  let renderQueued = false;
  function requestRender() {
    if (!renderQueued) {
      renderQueued = true;
      requestAnimationFrame(() => {
        renderQueued = false;
        renderCanvas();
      });
    }
  }

  function resizeCanvas() {
    const dpr = window.devicePixelRatio || 1;
    const w = window.innerWidth;
    const h = window.innerHeight;
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    requestRender();
  }

  window.addEventListener("resize", resizeCanvas);

  function fitCurrentArea() {
    const area = state.areaMap[state.currentAreaId];
    if (!area) return;
    const w = window.innerWidth;
    const h = window.innerHeight;
    const railOffset = 336;
    const availW = Math.max(400, w - railOffset - 32);
    const availH = Math.max(320, h - 48);

    let minX = 0, minY = 0, maxX = area.width, maxY = area.height;
    if (area.boundary_z7 && area.boundary_z7.length > 4) {
      const xs = area.boundary_z7.map(p => (area.area_id === 200000 ? p[0] - 3072 : p[0]));
      const ys = area.boundary_z7.map(p => (area.area_id === 200000 ? p[1] - 3072 : p[1]));
      minX = Math.max(0, Math.min(...xs) - 220);
      maxX = Math.min(area.width, Math.max(...xs) + 220);
      minY = Math.max(0, Math.min(...ys) - 220);
      maxY = Math.min(area.height, Math.max(...ys) + 220);
    }
    const spanW = Math.max(400, maxX - minX);
    const spanH = Math.max(400, maxY - minY);
    const z = Math.min(availW / spanW, availH / spanH);
    state.camZoom = z;
    const cx = (minX + maxX) * 0.5;
    const cy = (minY + maxY) * 0.5;
    const screenCenterX = railOffset + availW * 0.5;
    const screenCenterY = h * 0.5;
    state.camLeft = cx - screenCenterX / z;
    state.camTop = cy - screenCenterY / z;
    closePoiCard();
    requestRender();
  }

  function focusRealisticBigMapZoom() {
    const area = state.areaMap[state.currentAreaId];
    if (!area) return;
    state.camZoom = 0.88;
    const cx = area.area_id === 200000 ? 1024 : 3150;
    const cy = area.area_id === 200000 ? 1024 : 3850;
    state.camLeft = cx - (316 + (window.innerWidth - 316) * 0.5) / state.camZoom;
    state.camTop = cy - (window.innerHeight * 0.5) / state.camZoom;
    requestRender();
  }

  function nativeToScreen(npx, npy) {
    return [
      (npx - state.camLeft) * state.camZoom,
      (npy - state.camTop) * state.camZoom,
    ];
  }

  function screenToNative(sx, sy) {
    return [
      state.camLeft + sx / state.camZoom,
      state.camTop + sy / state.camZoom,
    ];
  }

  function framePreset(points, onlyIfStartOutside = false) {
    if (!points.length) return;
    const left = document.getElementById("controlRail").getBoundingClientRect().right + 24;
    const top = Math.max(74, document.querySelector(".map-notices").getBoundingClientRect().bottom + 16);
    const right = window.innerWidth - 24;
    const bottom = window.innerHeight - 24;
    if (right <= left || bottom <= top) return;
    const [sx, sy] = nativeToScreen(...points[0]);
    if (onlyIfStartOutside && sx >= left && sx <= right && sy >= top && sy <= bottom) return;
    let [x0, y0] = points[0], x1 = x0, y1 = y0;
    for (const [x, y] of points) {
      x0 = Math.min(x0, x); x1 = Math.max(x1, x);
      y0 = Math.min(y0, y); y1 = Math.max(y1, y);
    }
    state.viewMode = "atlas";
    syncModeButtons();
    state.camZoom = Math.min(2, (right - left) / Math.max(1, x1 - x0), (bottom - top) / Math.max(1, y1 - y0));
    state.camLeft = (x0 + x1) / 2 - (left + right) / (2 * state.camZoom);
    state.camTop = (y0 + y1) / 2 - (top + bottom) / (2 * state.camZoom);
    closePoiCard();
    requestRender();
  }

  function drawPresetPreview() {
    const strokes = state.previewRoute.strokes;
    // Paint the focused path last so crossings never bury its glow or start badge.
    const indices = strokes.map((_, i) => i).filter(i => i !== state.hoverStroke);
    if (state.hoverStroke !== null) indices.push(state.hoverStroke);
    for (const i of indices) {
      const stroke = strokes[i];
      if (!stroke.points_native.length) continue;
      const focused = i === state.hoverStroke;
      const activeStart = state.gps?.waypoints[0]?.uid;
      const selected = activeStart && importedStrokes.get(stroke) === activeStart;
      const color = stroke.color || "#E5B85C";
      const [sx, sy] = nativeToScreen(...stroke.points_native[0]);
      ctx.save();
      ctx.globalAlpha = state.hoverStroke === null || focused ? 1 : 0.24;
      ctx.lineJoin = ctx.lineCap = "round";
      ctx.beginPath();
      ctx.moveTo(sx, sy);
      for (const p of stroke.points_native.slice(1)) ctx.lineTo(...nativeToScreen(...p));
      ctx.strokeStyle = "#111b25";
      ctx.lineWidth = focused ? 8 : 5;
      ctx.stroke();
      ctx.strokeStyle = color;
      ctx.lineWidth = focused ? 4.8 : selected ? 3.8 : 2.8;
      if (focused) { ctx.shadowColor = color; ctx.shadowBlur = 10; }
      ctx.stroke();
      ctx.shadowBlur = 0;
      if (selected) {
        ctx.beginPath();
        ctx.arc(sx, sy, 15, 0, 2 * Math.PI);
        ctx.strokeStyle = "#fff";
        ctx.lineWidth = 1.5;
        ctx.stroke();
      }
      ctx.beginPath();
      ctx.arc(sx, sy, focused ? 13 : 11, 0, 2 * Math.PI);
      ctx.fillStyle = "#101e2b";
      ctx.fill();
      ctx.strokeStyle = color;
      ctx.lineWidth = 2.4;
      ctx.stroke();
      ctx.font = "bold 12px 'Microsoft YaHei UI', sans-serif";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillStyle = "#fff";
      ctx.fillText(stroke.label || String(i + 1), sx, sy + 0.5);
      ctx.restore();
    }
  }

  function drawHaloText(text, x, y, fillColor) {
    ctx.save();
    ctx.font = "600 12px 'HarmonyOS Sans SC', 'Microsoft YaHei UI', sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.lineJoin = "round";
    ctx.strokeStyle = "rgba(7, 12, 18, 0.92)";
    ctx.lineWidth = 3.2;
    ctx.strokeText(text, x, y);
    ctx.fillStyle = fillColor;
    ctx.fillText(text, x, y);
    ctx.restore();
  }

  // ---------------------------------------------------------------------------
  // Canvas Rendering (Authentic Azur Promilia Native Medallions & Halo Text)
  // ---------------------------------------------------------------------------
  function renderCanvas() {
    const w = window.innerWidth;
    const h = window.innerHeight;
    ctx.clearRect(0, 0, w, h);

    const area = state.areaMap[state.currentAreaId];
    if (!area) return;

    if (
      state.viewMode === "overlay" &&
      state.vision &&
      state.vision.big_map_view &&
      state.vision.big_map_view.area_id === area.area_id
    ) {
      const bv = state.vision.big_map_view;
      const vpW = (state.vision.viewport_rect && state.vision.viewport_rect[2]) || 1920;
      const ratio = w / vpW;
      state.camZoom = (1.0 / bv.scale) * ratio;
      state.camLeft = bv.left;
      state.camTop = bv.top;
    }

    const [x0, y0] = nativeToScreen(0, 0);
    const drawW = area.width * state.camZoom;
    const drawH = area.height * state.camZoom;

    // 1. Progressive full-color map canvas (instant 1024px color thumb -> seamless 4096px HD upgrade, never blank!)
    const thumbImg = area.has_hd ? getMapImage(area.area_id, "thumb") : null;
    const nativeImg = getMapImage(area.area_id, "native");
    const hdImg = area.has_hd ? getMapImage(area.area_id, "hd") : null;
    if (hdImg && hdImg.complete && hdImg.naturalWidth > 0) {
      if (area.area_id === 200000) {
        ctx.drawImage(hdImg, 1536, 1536, 1024, 1024, x0, y0, drawW, drawH);
      } else {
        ctx.drawImage(hdImg, x0, y0, drawW, drawH);
      }
    } else if (thumbImg && thumbImg.complete && thumbImg.naturalWidth > 0) {
      if (area.area_id === 200000) {
        ctx.drawImage(thumbImg, 384, 384, 256, 256, x0, y0, drawW, drawH);
      } else {
        ctx.drawImage(thumbImg, x0, y0, drawW, drawH);
      }
    } else if (nativeImg && nativeImg.complete && nativeImg.naturalWidth > 0) {
      ctx.drawImage(nativeImg, x0, y0, drawW, drawH);
    }

    // Soft edge vignette feathering into #0B1218
    const feather = Math.max(24, Math.min(96, Math.min(drawW, drawH) * 0.07));
    ctx.save();
    let grad = ctx.createLinearGradient(0, y0, 0, y0 + feather);
    grad.addColorStop(0, "#0B1218");
    grad.addColorStop(1, "rgba(11, 18, 24, 0)");
    ctx.fillStyle = grad;
    ctx.fillRect(x0 - 2, y0 - 2, drawW + 4, feather + 2);

    grad = ctx.createLinearGradient(0, y0 + drawH - feather, 0, y0 + drawH);
    grad.addColorStop(0, "rgba(11, 18, 24, 0)");
    grad.addColorStop(1, "#0B1218");
    ctx.fillStyle = grad;
    ctx.fillRect(x0 - 2, y0 + drawH - feather, drawW + 4, feather + 2);

    grad = ctx.createLinearGradient(x0, 0, x0 + feather, 0);
    grad.addColorStop(0, "#0B1218");
    grad.addColorStop(1, "rgba(11, 18, 24, 0)");
    ctx.fillStyle = grad;
    ctx.fillRect(x0 - 2, y0 - 2, feather + 2, drawH + 4);

    grad = ctx.createLinearGradient(x0 + drawW - feather, 0, x0 + drawW, 0);
    grad.addColorStop(0, "rgba(11, 18, 24, 0)");
    grad.addColorStop(1, "#0B1218");
    ctx.fillStyle = grad;
    ctx.fillRect(x0 + drawW - feather, y0 - 2, feather + 2, drawH + 4);
    ctx.restore();

    // 2. Subregion outlines
    const subregionLabels = [];
    if (area.subregions && state.viewMode === "atlas") {
      ctx.save();
      ctx.lineWidth = 1.2;
      ctx.strokeStyle = "rgba(220, 236, 248, 0.22)";
      ctx.setLineDash([5, 5]);
      for (const sr of area.subregions) {
        const pts = sr.outline_z7;
        if (!pts || pts.length < 3) continue;
        ctx.beginPath();
        let sumX = 0, sumY = 0;
        pts.forEach((pt, idx) => {
          const nx = area.area_id === 200000 ? pt[0] - 3072 : pt[0];
          const ny = area.area_id === 200000 ? pt[1] - 3072 : pt[1];
          const [sx, sy] = nativeToScreen(nx, ny);
          sumX += sx;
          sumY += sy;
          if (idx === 0) ctx.moveTo(sx, sy);
          else ctx.lineTo(sx, sy);
        });
        ctx.closePath();
        ctx.stroke();
        if (state.camZoom < 0.65 && sr.name) {
          subregionLabels.push({ name: sr.name, cx: sumX / pts.length, cy: sumY / pts.length });
        }
      }
      ctx.restore();
    }

    // 3. Equidistant arc-length routes
    if (!state.previewRoute && state.filters.show_routes && area.routes) {
      const arrowStep = 76;
      for (const rt of area.routes) {
        for (const st of rt.strokes || []) {
          const pts = st.points_native || [];
          if (pts.length < 2) continue;
          ctx.save();
          ctx.lineJoin = "round";
          ctx.lineCap = "round";
          ctx.strokeStyle = "rgba(8, 14, 20, 0.72)";
          ctx.lineWidth = 4.6;
          ctx.beginPath();
          const arrows = [];
          let acc = arrowStep * 0.45;
          for (let i = 0; i < pts.length; i++) {
            const [sx, sy] = nativeToScreen(pts[i][0], pts[i][1]);
            if (i === 0) {
              ctx.moveTo(sx, sy);
            } else {
              ctx.lineTo(sx, sy);
              const [px, py] = nativeToScreen(pts[i - 1][0], pts[i - 1][1]);
              const seg = Math.hypot(sx - px, sy - py);
              if (seg > 0.1) {
                const ux = (sx - px) / seg, uy = (sy - py) / seg;
                const ang = Math.atan2(sy - py, sx - px);
                let rem = seg, cx = px, cy = py;
                while (acc + rem >= arrowStep) {
                  const need = arrowStep - acc;
                  cx += ux * need;
                  cy += uy * need;
                  if (cx >= -20 && cx <= w + 20 && cy >= -20 && cy <= h + 20) {
                    arrows.push([cx, cy, ang]);
                  }
                  rem -= need;
                  acc = 0;
                }
                acc += rem;
              }
            }
          }
          ctx.stroke();
          ctx.strokeStyle = st.color || "#E5B85C";
          ctx.lineWidth = 2.4;
          ctx.stroke();

          ctx.fillStyle = "#FAF0D2";
          ctx.strokeStyle = "rgba(8, 14, 20, 0.75)";
          ctx.lineWidth = 1;
          for (const [ax, ay, ang] of arrows) {
            ctx.save();
            ctx.translate(ax, ay);
            ctx.rotate(ang);
            ctx.beginPath();
            ctx.moveTo(5.2, 0);
            ctx.lineTo(-3.8, -3.5);
            ctx.lineTo(-3.8, 3.5);
            ctx.closePath();
            ctx.fill();
            ctx.stroke();
            ctx.restore();
          }
          ctx.restore();
        }
      }
    }

    // 4. Live Player Minimap Radar & 12~43m Tri-State Ring
    if (
      state.vision &&
      state.vision.player_known &&
      state.vision.active_area_id === area.area_id
    ) {
      const [px, py] = nativeToScreen(state.vision.player_npx, state.vision.player_npy);
      const pxPerMeter = area.scale_px_per_m * state.camZoom;
      const rOuter = 52.5 * pxPerMeter;
      const rGoldMax = 43.0 * pxPerMeter;
      const rGoldMin = 12.0 * pxPerMeter;

      ctx.save();
      if (rGoldMax >= 10) {
        ctx.beginPath();
        ctx.arc(px, py, rGoldMax, 0, Math.PI * 2);
        ctx.arc(px, py, rGoldMin, 0, Math.PI * 2, true);
        ctx.fillStyle = "rgba(60, 200, 150, 0.12)";
        ctx.fill();

        ctx.beginPath();
        ctx.arc(px, py, rOuter, 0, Math.PI * 2);
        ctx.strokeStyle = "rgba(94, 194, 242, 0.45)";
        ctx.lineWidth = 1.3;
        ctx.setLineDash([4, 4]);
        ctx.stroke();
      }

      const rad = ((state.vision.player_heading_deg || 0) * Math.PI) / 180;
      ctx.translate(px, py);
      ctx.rotate(rad);
      ctx.beginPath();
      ctx.moveTo(0, -13);
      ctx.lineTo(9, 10);
      ctx.lineTo(0, 5);
      ctx.lineTo(-9, 10);
      ctx.closePath();
      ctx.fillStyle = "#FFD54F";
      ctx.strokeStyle = "#0B1218";
      ctx.lineWidth = 2.2;
      ctx.stroke();
      ctx.fill();
      ctx.restore();
    }

    // 5. POI Markers (Authentic Boss Portraits + Clean Halo Labels)
    if (state.loadedAreaId !== area.area_id) return;

    const baseRadius = Math.max(5.6, Math.min(14.5, 14.2 * Math.pow(state.camZoom, 0.40)));
    const drawInnerIcons = baseRadius >= 6.8;
    const hasSearch = Boolean(state.filters.search_query);
    const zoomDetailLabels = state.camZoom >= 1.15;
    const occupiedBoxes = [];
    // Reserve subregion landmark label boxes first so POI names never collide with region names in overview!
    if (subregionLabels.length > 0) {
      ctx.save();
      ctx.font = "600 12px 'HarmonyOS Sans SC', 'Microsoft YaHei UI', sans-serif";
      for (const lb of subregionLabels) {
        const tw = ctx.measureText(lb.name).width;
        occupiedBoxes.push([lb.cx - tw * 0.5 - 6, lb.cy - 10, lb.cx + tw * 0.5 + 6, lb.cy + 10]);
      }
      ctx.restore();
    }
    const pad = 44;

    const bossBgImg = getIconImage("game/mapnode_boss_sjbg.png");
    const bossFrameRed = getIconImage("game/mapnode_boss_02.png");
    const bossFrameGod = getIconImage("game/mapnode_godboss_02.png");

    // Draw normal/done first, bosses & hovered on top
    const ordered = [...state.pois].sort((a, b) => {
      const pa = a.group_id === "boss" ? 2 : a.status === "done" ? 0 : 1;
      const pb = b.group_id === "boss" ? 2 : b.status === "done" ? 0 : 1;
      return pa - pb;
    });

    for (const poi of ordered) {
      const [sx, sy] = nativeToScreen(poi.npx, poi.npy);
      if (sx < -pad || sy < -pad || sx > w + pad || sy > h + pad) continue;

      const isDone = poi.status === "done";
      const isVerifiedUndone = poi.status === "verified_undone";
      const isBoss = poi.group_id === "boss";
      const isChest = poi.group_id === "chest" && poi.icon === "game/mapnode_box.png";
      const isHovered = (state.hoveredPoi && state.hoveredPoi.id === poi.id) ||
                        (state.selectedPoi && state.selectedPoi.id === poi.id);
      const grp = state.groupMeta[poi.group_id] || { color: "#5EC2F2" };
      const r = (isHovered ? Math.max(13, baseRadius + 2.8) : baseRadius) * (isBoss ? 1.26 : 1.0);

      ctx.save();
      if (isDone && !isHovered) {
        ctx.globalAlpha = 0.36;
      }
      if (state.previewRoute && !isHovered) ctx.globalAlpha *= 0.4;

      if (isVerifiedUndone) {
        ctx.beginPath();
        ctx.arc(sx, sy, r + 4.5, 0, Math.PI * 2);
        ctx.strokeStyle = "rgba(245, 198, 98, 0.90)";
        ctx.lineWidth = 1.9;
        ctx.stroke();
      }

      if (isBoss && drawInnerIcons) {
        if (bossBgImg && bossBgImg.complete && bossBgImg.naturalWidth > 0) {
          ctx.drawImage(bossBgImg, sx - r, sy - r, r * 2, r * 2);
        }
        const portImg = getIconImage(poi.icon);
        if (portImg && portImg.complete && portImg.naturalWidth > 0) {
          ctx.save();
          ctx.beginPath();
          ctx.arc(sx, sy, r * 0.88, 0, Math.PI * 2);
          ctx.clip();
          ctx.drawImage(portImg, sx - r * 0.96, sy - r * 0.96, r * 1.92, r * 1.92);
          ctx.restore();
        }
        const fImg = poi.tier === "boss_god" ? bossFrameGod : bossFrameRed;
        if (fImg && fImg.complete && fImg.naturalWidth > 0) {
          const fr = r * 1.18;
          ctx.drawImage(fImg, sx - fr, sy - fr, fr * 2, fr * 2);
        }
      } else if (isChest && drawInnerIcons) {
        const boxImg = getIconImage(poi.icon);
        if (boxImg && boxImg.complete && boxImg.naturalWidth > 0) {
          const dr = r * 1.08;
          ctx.drawImage(boxImg, sx - dr, sy - dr, dr * 2, dr * 2);
        }
        if (poi.tier === "gold" || poi.tier === "silver" || isHovered || isDone) {
          ctx.beginPath();
          ctx.arc(sx, sy, r * 0.98, 0, Math.PI * 2);
          ctx.strokeStyle = isDone ? "#3CC896" : poi.tier === "gold" ? "#F0C362" : "#9CD2F5";
          ctx.lineWidth = 1.8;
          ctx.stroke();
        }
      } else {
        ctx.beginPath();
        ctx.arc(sx, sy, r, 0, Math.PI * 2);
        ctx.fillStyle = poi.tier === "gold" ? "rgba(24, 21, 16, 0.84)" : "rgba(14, 22, 30, 0.80)";
        ctx.fill();

        ctx.lineWidth = poi.tier === "gold" || isHovered ? 1.8 : 1.3;
        ctx.strokeStyle = isDone ? "#3CC896" : poi.tier === "gold" ? "#F0C362" : grp.color;
        ctx.stroke();

        if (drawInnerIcons || isHovered) {
          const img = getIconImage(poi.icon);
          if (img && img.complete && img.naturalWidth > 0) {
            const ir = r * 1.40;
            ctx.drawImage(img, sx - ir * 0.5, sy - ir * 0.5, ir, ir);
          }
        }
      }

      if (isDone && r >= 6.5) {
        ctx.globalAlpha = 0.96;
        ctx.beginPath();
        ctx.arc(sx + r * 0.66, sy + r * 0.64, Math.max(3.2, r * 0.35), 0, Math.PI * 2);
        ctx.fillStyle = "#3CC896";
        ctx.fill();
      }

      const wantLabel = isHovered || (
        !isDone && (
          hasSearch ||
          isBoss ||
          isVerifiedUndone ||
          (zoomDetailLabels && (poi.group_id === "kibo_puzzle" || poi.group_id === "challenge"))
        )
      );

      if (wantLabel && (!state.previewRoute || isHovered)) {
        ctx.globalAlpha = 1.0;
        const label = poi.subtitle && isHovered ? `${poi.name} · ${poi.subtitle}` : poi.name;
        ctx.font = "600 12px 'HarmonyOS Sans SC', 'Microsoft YaHei UI', sans-serif";
        const tw = ctx.measureText(label).width;
        const bw = tw + 10;
        const bh = 18;
        const lx = sx - bw * 0.5;
        const ly = sy + r + 5;
        const collides = !isHovered && occupiedBoxes.some(
          b => !(lx + bw < b[0] || lx > b[2] || ly + bh < b[1] || ly > b[3])
        );
        if (!collides) {
          occupiedBoxes.push([lx - 2, ly - 1, lx + bw + 2, ly + bh + 1]);
          const fg = (isBoss || poi.tier === "gold") ? "#F7D486" : isVerifiedUndone ? "#7CE8BE" : "#F2F6FA";
          drawHaloText(label, sx, ly + 8.5, fg);
        }
      }

      ctx.restore();
    }

    if (subregionLabels.length > 0) {
      for (const lb of subregionLabels) {
        drawHaloText(lb.name, lb.cx, lb.cy, "#EDF3F8");
      }
    }

    // 6. Active GPS Multi-Checkpoint Route & Numbered Beacons
    if (
      !state.previewRoute && state.gps &&
      state.gps.area_id === area.area_id &&
      Array.isArray(state.gps.waypoints) &&
      state.gps.waypoints.length > 0
    ) {
      const wps = state.gps.waypoints;
      const actIdx = state.gps.completed ? wps.length : Math.min(state.gps.active_idx || 0, wps.length - 1);
      const scrPts = wps.map((wp) => nativeToScreen(wp.npx, wp.npy));

      const drawGpsSegment = (p0, p1, color, opacity, withArrows) => {
        ctx.save();
        ctx.globalAlpha = opacity;
        ctx.lineCap = "round";
        ctx.lineJoin = "round";
        ctx.strokeStyle = "rgba(7, 13, 19, 0.82)";
        ctx.lineWidth = 5.4;
        ctx.beginPath();
        ctx.moveTo(p0[0], p0[1]);
        ctx.lineTo(p1[0], p1[1]);
        ctx.stroke();

        ctx.strokeStyle = color;
        ctx.lineWidth = 2.9;
        ctx.stroke();

        if (withArrows) {
          const seg = Math.hypot(p1[0] - p0[0], p1[1] - p0[1]);
          if (seg >= 32) {
            const ux = (p1[0] - p0[0]) / seg;
            const uy = (p1[1] - p0[1]) / seg;
            const ang = Math.atan2(uy, ux);
            ctx.fillStyle = "#6CF7D2";
            ctx.strokeStyle = "rgba(7, 13, 19, 0.85)";
            ctx.lineWidth = 1.1;
            for (let d = Math.min(seg * 0.5, 42); d < seg - 18; d += 70) {
              const ax = p0[0] + ux * d;
              const ay = p0[1] + uy * d;
              ctx.save();
              ctx.translate(ax, ay);
              ctx.rotate(ang);
              ctx.beginPath();
              ctx.moveTo(5.6, 0);
              ctx.lineTo(-4.0, -3.7);
              ctx.lineTo(-4.0, 3.7);
              ctx.closePath();
              ctx.fill();
              ctx.stroke();
              ctx.restore();
            }
          }
        }
        ctx.restore();
      };

      if (
        !state.gps.completed &&
        state.vision &&
        state.vision.player_known &&
        state.vision.active_area_id === area.area_id &&
        actIdx < scrPts.length
      ) {
        const pScr = nativeToScreen(state.vision.player_npx, state.vision.player_npy);
        drawGpsSegment(pScr, scrPts[actIdx], "#4AF2C2", 0.96, true);
      }

      for (let i = 0; i < scrPts.length - 1; i++) {
        if (i < actIdx) {
          drawGpsSegment(scrPts[i], scrPts[i + 1], "#5EC2F2", state.gps.completed ? 0.56 : 0.36, false);
        } else {
          drawGpsSegment(scrPts[i], scrPts[i + 1], i === actIdx ? "#4AF2C2" : "#5EC2F2", i === actIdx ? 0.96 : 0.78, true);
        }
      }

      for (let i = 0; i < scrPts.length; i++) {
        const [sx, sy] = scrPts[i];
        const isDoneWp = i < actIdx;
        const isActWp = i === actIdx && !state.gps.completed;
        const rWp = isActWp ? 12.5 : 10.5;
        ctx.save();
        if (isDoneWp) ctx.globalAlpha = 0.52;
        if (isActWp) {
          ctx.beginPath();
          ctx.arc(sx, sy, rWp + 3.6, 0, Math.PI * 2);
          ctx.strokeStyle = "rgba(245, 198, 98, 0.92)";
          ctx.lineWidth = 1.8;
          ctx.stroke();
        }
        ctx.beginPath();
        ctx.arc(sx, sy, rWp, 0, Math.PI * 2);
        ctx.fillStyle = isActWp ? "rgba(11, 26, 32, 0.96)" : "rgba(13, 22, 30, 0.92)";
        ctx.fill();
        ctx.lineWidth = isActWp ? 2.2 : 1.7;
        ctx.strokeStyle = isDoneWp ? "#3CC896" : isActWp ? "#52F5C6" : "#5EC2F2";
        ctx.stroke();

        ctx.fillStyle = "#F4FFFC";
        ctx.font = "700 11.5px 'HarmonyOS Sans SC', 'Microsoft YaHei UI', sans-serif";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText(isDoneWp ? "✓" : String(i + 1), sx, sy + 0.5);
        ctx.restore();

        if (isActWp) {
          const wp = wps[i];
          let distTxt = "";
          if (state.vision && state.vision.player_known && state.vision.active_area_id === area.area_id) {
            const dm = Math.hypot(wp.wx - state.vision.player_wx, wp.wz - state.vision.player_wz);
            distTxt = ` · ${Math.round(dm)}m`;
          }
          drawHaloText(`#${i + 1} ${wp.label}${distTxt}`, sx, sy - rWp - 11, "#6CF7D2");
        } else if (state.gps.completed && i === 0) {
          drawHaloText("↺ #1 起点 (点击重跑)", sx, sy - rWp - 10, "#FFE29A");
        }
      }
    }

    if (state.previewRoute) drawPresetPreview();

    if (state.viewMode === "overlay") {
      ctx.save();
      ctx.font = "500 12.5px 'HarmonyOS Sans SC', 'Microsoft YaHei UI', sans-serif";
      const hint = "桌面 165Hz 显卡锁相预览 · 实机开 M 大地图按 F6 直接画 GPS，跑图时左上角小地图实时渲染领航线";
      const tw = ctx.measureText(hint).width;
      const bx = Math.max(348, (w + 316 - tw) * 0.5 - 14);
      const by = h - 42;
      ctx.fillStyle = "rgba(11, 18, 24, 0.84)";
      ctx.strokeStyle = "rgba(229, 184, 92, 0.36)";
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.roundRect(bx, by, tw + 28, 28, 14);
      ctx.fill();
      ctx.stroke();
      ctx.fillStyle = "#E5B85C";
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      ctx.fillText(hint, bx + 14, by + 14);
      ctx.restore();
    }

    updatePoiCardPosition();
  }

  // ---------------------------------------------------------------------------
  // Pointer Interactions
  // ---------------------------------------------------------------------------
  function hitTestGpsWaypoint(sx, sy) {
    if (
      state.previewRoute || !state.gps ||
      state.gps.area_id !== state.currentAreaId ||
      !Array.isArray(state.gps.waypoints)
    ) {
      return -1;
    }
    const wps = state.gps.waypoints;
    for (let i = wps.length - 1; i >= 0; i--) {
      const [wx, wy] = nativeToScreen(wps[i].npx, wps[i].npy);
      if (Math.hypot(wx - sx, wy - sy) <= 15) {
        return i;
      }
    }
    return -1;
  }

  function hitTestPoi(sx, sy) {
    if (state.loadedAreaId !== state.currentAreaId) return null;
    const hitR = state.camZoom >= 0.85 ? 16 : 13;
    let best = null;
    let bestD = hitR + 4;
    for (let i = state.pois.length - 1; i >= 0; i--) {
      const p = state.pois[i];
      const [px, py] = nativeToScreen(p.npx, p.npy);
      const rEff = p.group_id === "boss" ? hitR * 1.25 : hitR;
      const d = Math.hypot(px - sx, py - sy);
      if (d <= rEff && d < bestD) {
        best = p;
        bestD = d;
      }
    }
    return best;
  }

  canvas.addEventListener("mousedown", (e) => {
    if (e.button !== 0) return;
    state.dragging = true;
    state.dragMoved = false;
    state.dragStartX = e.clientX;
    state.dragStartY = e.clientY;
    state.dragStartLeft = state.camLeft;
    state.dragStartTop = state.camTop;
  });

  window.addEventListener("mousemove", (e) => {
    if (state.dragging) {
      const dx = e.clientX - state.dragStartX;
      const dy = e.clientY - state.dragStartY;
      if (Math.hypot(dx, dy) > 3) state.dragMoved = true;
      state.camLeft = state.dragStartLeft - dx / state.camZoom;
      state.camTop = state.dragStartTop - dy / state.camZoom;
      requestRender();
      return;
    }
    if (e.target === canvas) {
      const hit = hitTestPoi(e.clientX, e.clientY);
      if (hit !== state.hoveredPoi) {
        state.hoveredPoi = hit;
        canvas.style.cursor = state.gpsDrawMode ? "crosshair" : (hit ? "pointer" : "grab");
        requestRender();
      }
    }
  });

  canvas.addEventListener("contextmenu", async (e) => {
    if (state.gpsDrawMode) {
      e.preventDefault();
      await undoGpsWaypoint();
    }
  });

  window.addEventListener("mouseup", async (e) => {
    if (!state.dragging) return;
    state.dragging = false;
    if (!state.dragMoved && e.target === canvas) {
      const hitWpIdx = hitTestGpsWaypoint(e.clientX, e.clientY);
      if (hitWpIdx >= 0) {
        if (hitWpIdx === 0) await restartGpsRoute();
        else await setActiveGpsWaypoint(hitWpIdx);
        return;
      }
      const hit = hitTestPoi(e.clientX, e.clientY);
      if (state.gpsDrawMode) {
        if (hit) {
          await addGpsWaypoint({ area_id: state.currentAreaId, npx: hit.npx, npy: hit.npy, poi_id: hit.id, snap: true, fork_if_completed: true });
        } else {
          const [nx, ny] = screenToNative(e.clientX, e.clientY);
          await addGpsWaypoint({ area_id: state.currentAreaId, npx: nx, npy: ny, snap: true, fork_if_completed: true });
        }
        return;
      }
      if (hit) {
        if (e.shiftKey) {
          await togglePoiDone(hit.id, hit.status !== "done");
        } else {
          openPoiCard(hit);
        }
      } else {
        closePoiCard();
      }
    }
  });

  canvas.addEventListener(
    "wheel",
    (e) => {
      e.preventDefault();
      const [nx, ny] = screenToNative(e.clientX, e.clientY);
      const factor = e.deltaY < 0 ? 1.18 : 1 / 1.18;
      const nextZoom = Math.min(4.5, Math.max(0.08, state.camZoom * factor));
      state.camZoom = nextZoom;
      state.camLeft = nx - e.clientX / nextZoom;
      state.camTop = ny - e.clientY / nextZoom;
      requestRender();
    },
    { passive: false }
  );

  // ---------------------------------------------------------------------------
  // UI Controls & Race-Free Versioned Server Sync
  // ---------------------------------------------------------------------------
  const poiCard = document.getElementById("poiCard");
  function openPoiCard(poi) {
    state.selectedPoi = poi;
    document.getElementById("cardIcon").src = `/assets/icon/${poi.icon}`;
    document.getElementById("cardTitle").textContent = poi.name;
    const statusText =
      poi.status === "done"
        ? poi.done_source === "auto_minimap"
          ? "已完成（小地图自动核销）"
          : "已完成"
        : poi.status === "verified_undone"
        ? "小地图雷达确认未做"
        : "未完成";
    document.getElementById("cardCategory").textContent = `${poi.category_label} · ${statusText}`;
    document.getElementById("cardSubtitle").textContent = poi.subtitle || "";
    document.getElementById("cardCoords").textContent = `世界坐标 (${poi.wx}, ${poi.wy}, ${poi.wz})`;

    const btn = document.getElementById("cardToggleBtn");
    const isDone = poi.status === "done";
    btn.textContent = isDone ? "恢复为未完成" : "标为已完成";
    btn.classList.toggle("is-done", isDone);
    btn.onclick = () => togglePoiDone(poi.id, !isDone);

    const gpsBtn = document.getElementById("cardAddGpsBtn");
    if (gpsBtn) {
      gpsBtn.onclick = async () => {
        await addGpsWaypoint({ area_id: state.currentAreaId, npx: poi.npx, npy: poi.npy, poi_id: poi.id, snap: true });
      };
    }

    poiCard.classList.add("visible");
    updatePoiCardPosition();
    requestRender();
  }

  function closePoiCard() {
    state.selectedPoi = null;
    poiCard.classList.remove("visible");
    requestRender();
  }

  function updatePoiCardPosition() {
    if (!state.selectedPoi || !poiCard.classList.contains("visible")) return;
    const [sx, sy] = nativeToScreen(state.selectedPoi.npx, state.selectedPoi.npy);
    const left = Math.min(window.innerWidth - 296, Math.max(344, sx + 18));
    const top = Math.min(window.innerHeight - 170, Math.max(16, sy - 36));
    poiCard.style.left = `${left}px`;
    poiCard.style.top = `${top}px`;
  }

  async function togglePoiDone(poiId, explicitDone) {
    await fetch("/api/poi/toggle", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ poi_id: poiId, done: explicitDone }),
    });
    state.knownVersion = -1;
    await refreshLive();
    if (state.selectedPoi && state.selectedPoi.id === poiId) {
      const updated = state.pois.find((p) => p.id === poiId);
      if (updated) openPoiCard(updated);
      else closePoiCard();
    }
  }

  async function pushFilterPatch(patch) {
    try {
      const response = await fetch("/api/filters", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch),
      });
      if (!response.ok) throw new Error("save");
    } catch {
      showToast({ title: "设置保存失败", detail: "请检查本地服务和存档目录的写入权限" });
    }
    state.knownVersion = -1;
    await refreshLive();
  }

  function switchArea(newAreaId, manual) {
    if (newAreaId === state.currentAreaId) return;
    state.currentAreaId = newAreaId;
    state.loadedAreaId = 0;
    state.knownVersion = -1;
    state.pois = [];
    state.hoveredPoi = null;
    closePoiCard();
    if (manual) state.followVisionArea = false;
    buildAreaTabs();
    populateGpsPresetRoutes();
    renderGpsPanel();
  }

  function setGpsDrawMode(on) {
    state.gpsDrawMode = Boolean(on);
    canvas.classList.toggle("gps-drawing", state.gpsDrawMode);
    canvas.style.cursor = state.gpsDrawMode ? "crosshair" : "grab";
    const btnTop = document.getElementById("btnGpsDrawTop");
    const btnSide = document.getElementById("btnGpsDrawSide");
    if (btnTop) {
      btnTop.classList.toggle("active", state.gpsDrawMode);
      btnTop.textContent = state.gpsDrawMode ? "完成 GPS 画线" : "GPS 画线领航";
    }
    if (btnSide) {
      btnSide.classList.toggle("active", state.gpsDrawMode);
      btnSide.textContent = state.gpsDrawMode ? "完成" : "画线";
    }
    if (state.gpsDrawMode) {
      state.guideOpen = false;
      closePoiCard();
      closePresetSegments();
    }
    updateGpsNotices();
    requestRender();
  }

  async function addGpsWaypoint(payload) {
    const resp = await fetch("/api/gps/add", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await resp.json();
    if (data.ok && data.gps) {
      state.gps = data.gps;
      state.knownGpsVersion = data.gps.gps_version;
      renderGpsPanel();
      requestRender();
    }
  }

  async function undoGpsWaypoint() {
    const resp = await fetch("/api/gps/undo", { method: "POST" });
    const data = await resp.json();
    if (data.gps) {
      state.gps = data.gps;
      state.knownGpsVersion = data.gps.gps_version;
      renderGpsPanel();
      requestRender();
    }
  }

  async function clearGpsRoute() {
    const resp = await fetch("/api/gps/delete", { method: "POST" });
    const data = await resp.json();
    if (data.gps) {
      state.gps = data.gps;
      state.knownGpsVersion = data.gps.gps_version;
      renderGpsPanel();
      requestRender();
    }
  }

  async function restartGpsRoute() {
    const resp = await fetch("/api/gps/restart", { method: "POST" });
    const data = await resp.json();
    if (data.gps) {
      state.gps = data.gps;
      state.knownGpsVersion = data.gps.gps_version;
      renderGpsPanel();
      requestRender();
    }
  }

  async function createNewGpsRoute() {
    const resp = await fetch("/api/gps/new", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: "" }),
    });
    const data = await resp.json();
    if (data.gps) {
      state.gps = data.gps;
      state.knownGpsVersion = data.gps.gps_version;
      setGpsDrawMode(true);
      renderGpsPanel();
      requestRender();
    }
  }

  async function switchGpsRoute(routeId) {
    closePresetSegments();
    const resp = await fetch("/api/gps/switch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ route_id: routeId }),
    });
    const data = await resp.json();
    if (data.gps) {
      state.gps = data.gps;
      state.knownGpsVersion = data.gps.gps_version;
      if (data.gps.area_id && data.gps.area_id !== state.currentAreaId && state.areaMap[data.gps.area_id]) {
        switchArea(data.gps.area_id, true);
        await refreshLive();
        fitCurrentArea();
      }
      renderGpsPanel();
      requestRender();
    }
  }

  async function setActiveGpsWaypoint(index) {
    const resp = await fetch("/api/gps/active", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ index }),
    });
    const data = await resp.json();
    if (data.gps) {
      state.gps = data.gps;
      state.knownGpsVersion = data.gps.gps_version;
      renderGpsPanel();
      requestRender();
    }
  }

  function populateGpsPresetRoutes() {
    const sel = document.getElementById("gpsPresetSelect");
    if (!sel) return;
    const area = state.areaMap[state.currentAreaId];
    const routes = (area && area.routes) || [];
    closePresetSegments();
    sel.innerHTML = `<option value="">载入内置扫图路线为 GPS…</option>`;
    routes.forEach((rt, idx) => {
      const opt = document.createElement("option");
      opt.value = String(idx);
      opt.textContent = rt.name || "推荐探索线";
      sel.appendChild(opt);
    });
    sel.style.display = routes.length > 0 ? "block" : "none";
  }

  let presetChoice = 0;
  let pendingImport = Promise.resolve();

  function closePresetSegments() {
    presetChoice++;
    state.previewRoute = null;
    state.hoverStroke = null;
    document.getElementById("gpsPresetSelect").value = "";
    document.getElementById("gpsPresetSegments").hidden = true;
    document.getElementById("gpsSegmentGrid").replaceChildren();
    requestRender();
  }

  function importPresetStroke(routeIndex, strokeIndex) {
    const areaId = state.currentAreaId;
    const stroke = state.areaMap[areaId].routes[routeIndex].strokes[strokeIndex];
    const choice = ++presetChoice;
    // A quick series of clicks must reach the navigator in the same order.
    pendingImport = pendingImport.then(async () => {
      const resp = await fetch("/api/gps/from_route", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ area_id: areaId, route_index: routeIndex, stroke_index: strokeIndex }),
      });
      if (!resp.ok) throw new Error("载入失败");
      const data = await resp.json();
      if (!data.ok || !data.gps?.waypoints.length) throw new Error("路径没有航点");
      state.gps = data.gps;
      state.knownGpsVersion = data.gps.gps_version;
      importedStrokes.set(stroke, data.gps.waypoints[0].uid);
      renderGpsPanel();
      if (choice === presetChoice && areaId === state.currentAreaId) {
        framePreset(stroke.points_native, true);
      }
      requestRender();
    }).catch(() => showToast({ title: "路径载入失败", detail: "请重新点选这条路径" }));
  }

  function choosePreset(value) {
    closePresetSegments();
    if (value === "") return;
    const routeIndex = Number(value);
    const route = state.areaMap[state.currentAreaId].routes[routeIndex];
    if (!route?.strokes.length) return;
    setGpsDrawMode(false);
    if (route.strokes.length === 1) {
      importPresetStroke(routeIndex, 0);
      return;
    }
    document.getElementById("gpsPresetSelect").value = value;
    state.previewRoute = route;
    const count = route.strokes.length;
    document.getElementById("gpsSegmentHint").textContent =
      `该套系共 ${count} 条独立路径，点选单条载入（悬停地图高亮）：`;
    const grid = document.getElementById("gpsSegmentGrid");
    grid.classList.toggle("dense", count > 6);
    function highlight(index) {
      state.hoverStroke = index;
      requestRender();
    }
    route.strokes.forEach((stroke, i) => {
      const label = String(stroke.label || i + 1);
      const pill = document.createElement("button");
      pill.type = "button";
      pill.className = "segment-pill";
      pill.textContent = count <= 6 && /^\d+$/.test(label) ? `第 ${label} 条` : label;
      pill.title = `${pill.textContent} · ${stroke.points_native.length} 个点`;
      pill.style.setProperty("--stroke-color", stroke.color || "#E5B85C");
      pill.onmouseenter = pill.onfocus = () => highlight(i);
      pill.onmouseleave = pill.onblur = () => highlight(null);
      pill.onclick = () => importPresetStroke(routeIndex, i);
      grid.appendChild(pill);
    });
    document.getElementById("gpsPresetSegments").hidden = false;
    renderGpsPanel();
    framePreset(route.strokes.flatMap(stroke => stroke.points_native));
  }

  function updateGpsNotices() {
    document.getElementById("gpsDrawStatus").hidden = !state.gpsDrawMode;
    document.getElementById("gpsGuideBanner").hidden = !state.guideOpen;
    document.getElementById("btnGuideHelp").setAttribute("aria-expanded", String(state.guideOpen));
  }

  function initGpsGuide() {
    const forced = new URLSearchParams(location.search).get("guide") === "gps";
    const key = "gpsGuideDismissed";
    let dismissed = false;
    try { dismissed = localStorage.getItem(key) === "1"; } catch { /* Storage can be unavailable. */ }
    state.guideOpen = forced || !dismissed;
    const toggle = () => {
      state.guideOpen = !state.guideOpen;
      if (!state.guideOpen) {
        try { localStorage.setItem(key, "1"); } catch { /* Still works for this visit. */ }
      }
      updateGpsNotices();
    };
    document.getElementById("btnDismissGuide").onclick = toggle;
    document.getElementById("btnGuideHelp").onclick = toggle;
    document.getElementById("btnFinishDraw").onclick = () => setGpsDrawMode(false);
    updateGpsNotices();
    if (forced) {
      const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      document.getElementById("gpsPanel").scrollIntoView({ behavior: reduced ? "instant" : "smooth", block: "nearest" });
      const draw = document.getElementById("btnGpsDrawSide");
      draw.classList.add("guide-highlight");
      setTimeout(() => draw.classList.remove("guide-highlight"), 2400);
    }
  }

  function renderGpsPanel() {
    const statusEl = document.getElementById("gpsStatusText");
    const listEl = document.getElementById("gpsWaypointList");
    const routeSel = document.getElementById("gpsRouteSelect");
    const restartBtn = document.getElementById("btnGpsRestart");
    const newBtn = document.getElementById("btnGpsNew");
    const undoBtn = document.getElementById("btnGpsUndo");
    const clearBtn = document.getElementById("btnGpsClear");
    if (!statusEl || !listEl) return;

    const g = state.gps;
    const wps = (g && g.waypoints) || [];
    if (state.previewRoute) {
      const pills = document.getElementById("gpsSegmentGrid").children;
      state.previewRoute.strokes.forEach((stroke, i) => {
        pills[i].setAttribute("aria-pressed", String(Boolean(wps.length && importedStrokes.get(stroke) === wps[0].uid)));
      });
    }
    const routes = (g && Array.isArray(g.routes)) ? g.routes : [];
    const hasAny = wps.length > 0;
    const hasSaved = routes.length > 0;

    if (restartBtn) {
      restartBtn.disabled = !hasAny;
      restartBtn.classList.toggle("replay-ready", Boolean(hasAny && g.completed));
    }
    if (newBtn) newBtn.disabled = !hasAny;
    if (undoBtn) undoBtn.disabled = !hasAny;
    if (clearBtn) {
      clearBtn.disabled = !hasAny;
      clearBtn.textContent = routes.length >= 2 ? "删本线" : "清空";
    }

    if (routeSel) {
      routeSel.innerHTML = "";
      if (!hasAny && !hasSaved) {
        const opt = document.createElement("option");
        opt.value = "";
        opt.textContent = `${(g && g.route_name) || "路线 1"}（空）`;
        routeSel.appendChild(opt);
        routeSel.disabled = true;
      } else {
        routeSel.disabled = false;
        if (!hasAny && g) {
          const curEmpty = document.createElement("option");
          curEmpty.value = g.route_id || "";
          curEmpty.textContent = `★ ${g.route_name || "新路线"}（空白待打点）`;
          curEmpty.selected = true;
          routeSel.appendChild(curEmpty);
        }
        routes.forEach((rt) => {
          const opt = document.createElement("option");
          opt.value = rt.route_id;
          const aObj = state.areaMap[rt.area_id];
          const aShort = aObj ? aObj.name : "";
          const prog = rt.completed ? "已跑完" : `第${(rt.active_idx || 0) + 1}/${rt.total_count}站`;
          opt.textContent = `${rt.is_current ? "★ " : ""}${rt.name}${aShort ? " · " + aShort : ""} (${rt.total_count}站·${prog})`;
          if (rt.is_current && hasAny) opt.selected = true;
          routeSel.appendChild(opt);
        });
      }
    }

    if (!hasAny) {
      statusEl.textContent = hasSaved ? `${g.route_name || "新路线"} · 待设#1站` : "未设路线";
      listEl.innerHTML = `<div class="feed-empty">游戏内按 F6 或点上方「画线」设 #1 起点；跑完可点「重跑」或「＋新线」独立开线</div>`;
      return;
    }

    const areaInfo = state.areaMap[g.area_id];
    const areaPrefix = g.area_id !== state.currentAreaId && areaInfo ? `${areaInfo.name} · ` : "";
    if (g.completed) {
      statusEl.textContent = `${areaPrefix}已跑完 (${wps.length}站) · 点重跑再出发`;
    } else {
      const remTxt = g.remaining_m > 0 ? ` · 余 ${Math.round(g.remaining_m)}m` : "";
      statusEl.textContent = `${areaPrefix}第 ${(g.active_idx || 0) + 1}/${wps.length} 站${remTxt}`;
    }

    const actIdx = g.completed ? wps.length : Math.min(g.active_idx || 0, wps.length - 1);
    listEl.innerHTML = "";
    wps.forEach((wp, idx) => {
      const row = document.createElement("div");
      const isDone = idx < actIdx;
      const isAct = idx === actIdx && !g.completed;
      row.className = `gps-wp-item ${isAct ? "active" : ""} ${isDone ? "done" : ""}`;

      let rightMeta = isDone ? "已过" : isAct ? "领航中" : "待前往";
      if (isAct && state.vision && state.vision.player_known && state.vision.active_area_id === g.area_id) {
        const dm = Math.hypot(wp.wx - state.vision.player_wx, wp.wz - state.vision.player_wz);
        rightMeta = `${Math.round(dm)}m`;
      }

      const leftSpan = document.createElement("span");
      leftSpan.style.overflow = "hidden";
      leftSpan.style.textOverflow = "ellipsis";
      leftSpan.style.whiteSpace = "nowrap";
      const numBadge = document.createElement("span");
      numBadge.className = "gps-wp-num";
      numBadge.textContent = isDone ? "✓" : String(idx + 1);
      leftSpan.appendChild(numBadge);
      leftSpan.appendChild(document.createTextNode(wp.label || `检查点 ${idx + 1}`));

      const metaSpan = document.createElement("span");
      metaSpan.style.color = isAct ? "#6CF7D2" : "var(--ink-muted)";
      metaSpan.style.flexShrink = "0";
      metaSpan.textContent = rightMeta;

      row.appendChild(leftSpan);
      row.appendChild(metaSpan);
      row.onclick = () => setActiveGpsWaypoint(idx);
      listEl.appendChild(row);
    });
  }

  function buildAreaTabs() {
    const wrap = document.getElementById("areaTabs");
    wrap.innerHTML = "";
    for (const a of state.areas) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `area-tab ${a.area_id === state.currentAreaId ? "active" : ""}`;
      btn.textContent = a.name;
      btn.onclick = async () => {
        switchArea(a.area_id, true);
        await refreshLive();
        fitCurrentArea();
      };
      wrap.appendChild(btn);
    }
  }

  function renderFilterChips() {
    const grid = document.getElementById("filterGrid");
    grid.innerHTML = "";
    const activeSet = new Set(state.filters.active_groups);
    const counts = (state.stats && state.stats.group_counts) || {};

    for (const g of state.filterGroups) {
      const btn = document.createElement("button");
      btn.type = "button";
      const isOn = activeSet.has(g.id);
      btn.className = `filter-chip ${isOn ? "on" : ""}`;
      const c = counts[g.id] || { done: 0, total: 0 };

      btn.innerHTML = `
        <span class="chip-left">
          <img class="chip-icon" src="/assets/icon/${g.icon}" alt="" />
          <span class="chip-label">${g.label}</span>
        </span>
        <span class="chip-count">${c.done}/${c.total}</span>
      `;
      btn.onclick = () => {
        if (activeSet.has(g.id)) activeSet.delete(g.id);
        else activeSet.add(g.id);
        pushFilterPatch({ active_groups: Array.from(activeSet) });
      };
      grid.appendChild(btn);
    }
  }

  function renderAutoFeed() {
    const stats = state.stats;
    if (!stats) return;
    document.getElementById("autoCountText").textContent = `已核销 ${stats.total_auto_done} 项`;
    const recent = stats.recent_auto || [];
    const undoBtn = document.getElementById("btnUndoAuto");
    undoBtn.disabled = recent.length === 0;

    const feed = document.getElementById("autoFeed");
    if (recent.length === 0) {
      feed.innerHTML = `<div class="feed-empty">跑图路过已做奇波解谜（12~43m 无反应或 ✓ 对勾）自动核销</div>`;
      return;
    }
    feed.innerHTML = recent
      .slice(0, 8)
      .map(
        (r) => `
        <div class="feed-item">
          <span>✓ ${r.name}</span>
          <span style="color: var(--ink-muted);">${r.distance_m ? r.distance_m + "m" : "自动"}</span>
        </div>`
      )
      .join("");
  }

  function showToast(t) {
    const stack = document.getElementById("toastStack");
    const div = document.createElement("div");
    div.className = `toast-pill ${t.kind || ""}`;
    div.textContent = `${t.title} · ${t.detail}`;
    stack.appendChild(div);
    setTimeout(() => div.remove(), 4000);
  }

  async function refreshLive() {
    const requestedArea = state.currentAreaId;
    const requestedGpsVersion = state.knownGpsVersion;
    const knownVer = state.loadedAreaId === requestedArea ? state.knownVersion : -1;
    const seq = ++state.reqSeq;

    try {
      const resp = await fetch(`/api/live?area_id=${requestedArea}&known_version=${knownVer}`, { cache: "no-store" });
      const data = await resp.json();
      if (seq < state.reqSeq) return; // Drop stale out-of-order response!

      const v = data.vision;
      state.vision = v;
      if (data.gps && (state.knownGpsVersion === requestedGpsVersion || data.gps.gps_version >= state.knownGpsVersion)) {
        const prevGpsVer = state.knownGpsVersion;
        state.gps = data.gps;
        if (data.gps.gps_version !== prevGpsVer) {
          state.knownGpsVersion = data.gps.gps_version;
          renderGpsPanel();
        } else if (v.player_known && state.gps.active) {
          renderGpsPanel();
        }
      }

      // Auto-follow game area change cleanly without installing wrong-area POIs!
      if (
        state.followVisionArea &&
        v.window_found &&
        v.active_area_id !== state.currentAreaId &&
        state.areaMap[v.active_area_id]
      ) {
        switchArea(v.active_area_id, false);
        fitCurrentArea();
        return refreshLive();
      }

      if (data.area_id === state.currentAreaId && !data.unchanged) {
        state.pois = data.pois || [];
        state.stats = data.stats || state.stats;
        state.filters = data.filters || state.filters;
        state.loadedAreaId = data.area_id;
        state.knownVersion = data.state_version;

        for (const key of ["overlay_enabled", "overlay_bigmap_enabled", "overlay_minimap_gps_enabled"]) {
          document.getElementById(key).checked = Boolean(state.filters[key]);
        }
        document.getElementById("chkRoutes").checked = state.filters.show_routes;
        document.getElementById("chkHideDone").checked = state.filters.hide_done;
        document.getElementById("chkAutoPuzzle").checked = state.filters.auto_verify_kibo_puzzle;
        const chkCW = document.getElementById("chkAutoChestWumi");
        if (chkCW) chkCW.checked = state.filters.auto_verify_chest_wumi !== false;
        document.getElementById("chkAutoAstra").checked = state.filters.auto_verify_astraxiom;

        renderFilterChips();
        renderAutoFeed();
      }

      const badge = document.getElementById("liveBadge");
      const modeTxt = document.getElementById("liveModeText");
      if (!state.filters.overlay_enabled) {
        badge.className = "live-badge idle";
        modeTxt.textContent = "点位投影层已暂停";
      } else if (!v.window_found) {
        badge.className = "live-badge idle";
        modeTxt.textContent = "等待《蓝色星原》游戏窗口";
      } else if (v.mode === "big_map") {
        badge.className = "live-badge bigmap";
        modeTxt.textContent = v.big_map_view && v.big_map_view.is_moving ? "大地图丝滑跟随中" : "大地图零抖锁定中";
      } else if (v.mode === "overworld") {
        badge.className = "live-badge";
        modeTxt.textContent = "小地图雷达巡航中";
      } else {
        badge.className = "live-badge idle";
        modeTxt.textContent = "桌面游戏已连接";
      }

      const areaObj = state.areaMap[state.currentAreaId];
      document.getElementById("telemetryArea").textContent = areaObj ? areaObj.name : "";
      if (v.player_known && v.active_area_id === state.currentAreaId) {
        document.getElementById("telemetryCoord").textContent = `角色 (${v.player_wx}, ${v.player_wz})`;
      }

      for (const t of v.recent_toasts || []) {
        if (!state.seenToastIds.has(t.id)) {
          state.seenToastIds.add(t.id);
          showToast(t);
        }
      }

      requestRender();
    } catch (_e) {
      // Transient reload guard
    }
  }

  function syncModeButtons() {
    document.getElementById("btnModeAtlas").classList.toggle("active", state.viewMode === "atlas");
    document.getElementById("btnModeOverlay").classList.toggle("active", state.viewMode === "overlay");
  }

  async function init() {
    resizeCanvas();
    const bootResp = await fetch("/api/bootstrap", { cache: "no-store" });
    const boot = await bootResp.json();
    state.areas = boot.areas || [];
    for (const a of state.areas) state.areaMap[a.area_id] = a;
    state.filterGroups = boot.filter_groups || [];
    for (const g of state.filterGroups) state.groupMeta[g.id] = g;
    state.filters = boot.filters;
    state.stats = boot.stats;

    buildAreaTabs();
    populateGpsPresetRoutes();
    syncModeButtons();
    renderFilterChips();
    renderAutoFeed();
    renderGpsPanel();
    await refreshLive();

    if (state.viewMode === "overlay") {
      focusRealisticBigMapZoom();
    } else {
      fitCurrentArea();
    }

    for (const g of state.filterGroups) getIconImage(g.icon);
    getIconImage("game/mapnode_boss_sjbg.png");
    getIconImage("game/mapnode_boss_02.png");
    getIconImage("game/mapnode_godboss_02.png");

    const searchInput = document.getElementById("searchInput");
    const searchClear = document.getElementById("searchClear");
    searchInput.value = state.filters.search_query || "";
    searchClear.style.display = searchInput.value ? "block" : "none";

    let searchTimer = null;
    searchInput.addEventListener("input", () => {
      searchClear.style.display = searchInput.value ? "block" : "none";
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => {
        pushFilterPatch({ search_query: searchInput.value.trim() });
      }, 180);
    });
    searchClear.onclick = () => {
      searchInput.value = "";
      searchClear.style.display = "none";
      pushFilterPatch({ search_query: "" });
    };

    document.getElementById("btnSelectCore").onclick = () => {
      pushFilterPatch({
        active_groups: state.filterGroups.filter((g) => g.default_on).map((g) => g.id),
      });
    };
    document.getElementById("btnClearAll").onclick = () => {
      pushFilterPatch({ active_groups: [] });
    };

    for (const key of ["overlay_enabled", "overlay_bigmap_enabled", "overlay_minimap_gps_enabled"]) {
      document.getElementById(key).onchange = (event) => pushFilterPatch({ [key]: event.target.checked });
    }
    document.getElementById("chkRoutes").onchange = (e) => pushFilterPatch({ show_routes: e.target.checked });
    document.getElementById("chkHideDone").onchange = (e) => pushFilterPatch({ hide_done: e.target.checked });
    document.getElementById("chkAutoPuzzle").onchange = (e) => pushFilterPatch({ auto_verify_kibo_puzzle: e.target.checked });
    const chkCWInit = document.getElementById("chkAutoChestWumi");
    if (chkCWInit) chkCWInit.onchange = (e) => pushFilterPatch({ auto_verify_chest_wumi: e.target.checked });
    document.getElementById("chkAutoAstra").onchange = (e) => pushFilterPatch({ auto_verify_astraxiom: e.target.checked });

    document.getElementById("btnUndoAuto").onclick = async () => {
      await fetch("/api/auto/undo", { method: "POST" });
      state.knownVersion = -1;
      await refreshLive();
    };

    const btnGpsTop = document.getElementById("btnGpsDrawTop");
    const btnGpsSide = document.getElementById("btnGpsDrawSide");
    if (btnGpsTop) btnGpsTop.onclick = () => setGpsDrawMode(!state.gpsDrawMode);
    if (btnGpsSide) btnGpsSide.onclick = () => setGpsDrawMode(!state.gpsDrawMode);
    const btnGpsRestart = document.getElementById("btnGpsRestart");
    if (btnGpsRestart) btnGpsRestart.onclick = () => restartGpsRoute();
    const btnGpsNew = document.getElementById("btnGpsNew");
    if (btnGpsNew) btnGpsNew.onclick = () => createNewGpsRoute();
    const gpsRouteSel = document.getElementById("gpsRouteSelect");
    if (gpsRouteSel) {
      gpsRouteSel.onchange = (e) => {
        if (e.target.value) switchGpsRoute(e.target.value);
      };
    }
    const btnGpsUndo = document.getElementById("btnGpsUndo");
    if (btnGpsUndo) btnGpsUndo.onclick = () => undoGpsWaypoint();
    const btnGpsClear = document.getElementById("btnGpsClear");
    if (btnGpsClear) btnGpsClear.onclick = () => clearGpsRoute();
    document.getElementById("gpsPresetSelect").onchange = e => choosePreset(e.target.value);
    document.getElementById("btnCloseSegments").onclick = () => {
      closePresetSegments();
      document.getElementById("gpsPresetSelect").focus();
    };
    initGpsGuide();

    document.getElementById("btnModeAtlas").onclick = () => {
      state.viewMode = "atlas";
      syncModeButtons();
      fitCurrentArea();
    };
    document.getElementById("btnModeOverlay").onclick = () => {
      state.viewMode = "overlay";
      syncModeButtons();
      if (!(state.vision && state.vision.big_map_view)) {
        focusRealisticBigMapZoom();
      } else {
        requestRender();
      }
    };
    document.getElementById("btnFitMap").onclick = () => fitCurrentArea();
    document.getElementById("btnFocusPlayer").onclick = () => {
      if (state.vision && state.vision.player_known) {
        if (state.vision.active_area_id !== state.currentAreaId) {
          switchArea(state.vision.active_area_id, false);
          refreshLive();
        }
        state.camZoom = 1.35;
        state.camLeft = state.vision.player_npx - (window.innerWidth + 316) * 0.5 / state.camZoom;
        state.camTop = state.vision.player_npy - window.innerHeight * 0.5 / state.camZoom;
        requestRender();
      } else {
        fitCurrentArea();
      }
    };

    window.addEventListener("keydown", async (e) => {
      if (e.key === "Escape" && state.gpsDrawMode) {
        setGpsDrawMode(false);
        return;
      }
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "z" && document.activeElement !== searchInput) {
        e.preventDefault();
        await fetch("/api/auto/undo", { method: "POST" });
        state.knownVersion = -1;
        await refreshLive();
      }
    });

    setInterval(refreshLive, 650);
  }

  init();
})();
