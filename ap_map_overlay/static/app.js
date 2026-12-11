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
    drawCursor: null,
    showDetectRange: true,
    detectRadiusM: 0,
    laneHalfWidthM: 0,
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
  const habitatHits = new Map();
  const mapChrome = document.querySelectorAll(".top-bar, .map-notice");
  const kibo = { byArea: {}, element: "", cardArea: null, changes: Promise.resolve() };
  const iconImages = {};
  const importedStrokes = new WeakMap();
  const byId = (id) => document.getElementById(id);
  const workshop = {
    pane: "filters", area: "all", tag: "all", page: 1, rules: null,
    listRequest: 0, detailRequest: 0, searchTimer: 0, preview: null, previousView: null,
    cameraFrame: 0, loadingId: null, draft: null, quota: null, publishing: false,
  };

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

  function getIconImage(iconRel, url = `/assets/icon/${iconRel}`) {
    if (!iconRel) return null;
    if (!iconImages[url]) {
      const img = new Image();
      img.onload = () => requestRender();
      img.src = url;
      iconImages[url] = img;
    }
    return iconImages[url];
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

  let stackedMap;
  function resizeCanvas() {
    const dpr = window.devicePixelRatio || 1;
    const w = window.innerWidth;
    const h = window.innerHeight;
    const stacked = w <= 740;
    const railMoved = stackedMap !== undefined && stackedMap !== stacked;
    stackedMap = stacked;
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    if (workshop.preview) {
      framePreset(workshop.preview.stops.map(p => [p.x, p.y]), false, true);
    } else if (railMoved && state.viewMode === "atlas") {
      frameCurrentRouteOrArea();
    }
    requestRender();
  }

  window.addEventListener("resize", resizeCanvas);

  function frameCurrentRouteOrArea() {
    const gps = state.gps;
    if (gps?.area_id === state.currentAreaId && gps.waypoints?.length) {
      framePreset(gps.waypoints.map(p => [p.npx, p.npy]));
    } else {
      fitCurrentArea();
    }
  }

  function fitCurrentArea() {
    const area = state.areaMap[state.currentAreaId];
    if (!area) return;
    const w = window.innerWidth;
    const h = window.innerHeight;
    const stacked = w <= 740;
    const railOffset = stacked ? 16 : 336;
    const mapTop = stacked ? document.querySelector(".map-tools").getBoundingClientRect().bottom : 0;
    const mapBottom = stacked ? byId("controlRail").getBoundingClientRect().top : h;
    const availW = Math.max(1, w - railOffset - (stacked ? 16 : 32));
    const availH = Math.max(1, mapBottom - mapTop - 48);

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
    const screenCenterY = (mapTop + mapBottom) * 0.5;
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

  function framePreset(points, onlyIfStartOutside = false, workshopPreview = false) {
    if (!points.length) return;
    const rail = byId("controlRail").getBoundingClientRect();
    const stacked = window.innerWidth <= 740;
    const margin = workshopPreview ? Math.max(30, (innerWidth - (stacked ? 0 : rail.right)) * .10) : 24;
    const left = (stacked ? 0 : rail.right) + margin;
    const top = workshopPreview ? byId("wsPreviewBar").getBoundingClientRect().bottom + 34 :
      Math.max(74, document.querySelector(".map-notices").getBoundingClientRect().bottom + 16);
    const right = window.innerWidth - margin;
    const bottom = (stacked ? rail.top : window.innerHeight) - (workshopPreview ? 42 : 24);
    if (right <= left || bottom <= top) return;
    const [sx, sy] = nativeToScreen(...points[0]);
    if (onlyIfStartOutside && sx >= left && sx <= right && sy >= top && sy <= bottom) return;
    let [x0, y0] = points[0], x1 = x0, y1 = y0;
    for (const [x, y] of points) {
      x0 = Math.min(x0, x); x1 = Math.max(x1, x);
      y0 = Math.min(y0, y); y1 = Math.max(y1, y);
    }
    if (state.showDetectRange && (workshopPreview || !onlyIfStartOutside)) {
      const radius = state.detectRadiusM * state.areaMap[state.currentAreaId].scale_px_per_m;
      x0 -= radius; x1 += radius; y0 -= radius; y1 += radius;
    }
    state.viewMode = "atlas";
    syncModeButtons();
    let zoom = Math.min(2, (right - left) / Math.max(1, x1 - x0), (bottom - top) / Math.max(1, y1 - y0));
    let firstY = (top + bottom - (y1 - y0) * zoom) / 2;
    if (workshopPreview && !stacked && !byId("uploadForm").hidden) {
      const form = byId("uploadForm").getBoundingClientRect();
      // Keep the numbered stops above the form only where their X overlaps it.
      // A diagonal line can still use the full map, including its lower left.
      for (let step = 0; step < 30; step++) {
        firstY = (top + bottom - (y1 - y0) * zoom) / 2;
        for (const [x, y] of points) {
          const sx = (left + right) / 2 + (x - (x0 + x1) / 2) * zoom;
          if (sx >= form.left - 20 && sx <= form.right + 20) {
            firstY = Math.min(firstY, form.top - 20 - (y - y0) * zoom);
          }
        }
        if (firstY >= top || step === 29) break;
        zoom *= .92;
      }
    }
    const tx = (x0 + x1) / 2 - (left + right) / (2 * zoom);
    const ty = y0 - Math.max(top, firstY) / zoom;
    closePoiCard();
    cancelAnimationFrame(workshop.cameraFrame);
    const start = performance.now(), z0 = state.camZoom, l0 = state.camLeft, t0 = state.camTop;
    function move(t) {
      const f = 1 - (1 - Math.min(1, (t - start) / 260)) ** 3;
      state.camZoom = z0 + (zoom - z0) * f;
      state.camLeft = l0 + (tx - l0) * f;
      state.camTop = t0 + (ty - t0) * f;
      requestRender();
      if (f < 1) workshop.cameraFrame = requestAnimationFrame(move);
    }
    if (workshopPreview && !matchMedia("(prefers-reduced-motion: reduce)").matches) {
      workshop.cameraFrame = requestAnimationFrame(move);
    } else {
      move(start + 260);
    }
  }

  function drawWorkshopPreview(points) {
    ctx.save();
    ctx.lineCap = ctx.lineJoin = "round";
    ctx.beginPath();
    for (const [i, [x, y]] of points.entries()) {
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    }
    ctx.strokeStyle = "#123e40"; ctx.lineWidth = 7; ctx.stroke();
    ctx.shadowColor = "#33E8C4"; ctx.shadowBlur = 7;
    ctx.strokeStyle = "#67ffe3"; ctx.lineWidth = 3; ctx.stroke();
    ctx.shadowBlur = 0;
    ctx.textBaseline = "middle"; ctx.textAlign = "center";
    ctx.font = "700 12px 'Microsoft YaHei UI', sans-serif";
    points.forEach(([x, y], i) => {
      const end = i === 0 || i === points.length - 1;
      ctx.beginPath(); ctx.arc(x, y, end || i >= 99 ? 12 : 10, 0, Math.PI * 2);
      ctx.fillStyle = end ? "#56f2cf" : "#123239"; ctx.fill();
      ctx.strokeStyle = end ? "#102c30" : "#80ffe3"; ctx.lineWidth = 2; ctx.stroke();
      ctx.fillStyle = end ? "#092b27" : "#effffc";
      ctx.fillText(String(i + 1), x, y + .5);
    });
    ctx.restore();
  }

  function initDetectRange() {
    const key = "atlasMinimapDetectRange";
    const toggles = document.querySelectorAll(".detect-toggle");
    try { state.showDetectRange = localStorage.getItem(key) !== "off"; } catch { /* Use the session default. */ }
    const sync = () => {
      for (const button of toggles) button.setAttribute("aria-pressed", String(state.showDetectRange));
      requestRender();
    };
    for (const button of toggles) {
      button.title = `小地图探测半径 ${state.detectRadiusM} 米 · 航道总宽 ${2 * state.laneHalfWidthM} 米`;
      button.onclick = () => {
        state.showDetectRange = !state.showDetectRange;
        try { localStorage.setItem(key, state.showDetectRange ? "on" : "off"); } catch { /* Session still works. */ }
        sync();
      };
    }
    sync();
  }

  function sweepPath(points) {
    if (points.length < 2) return null;
    const path = new Path2D();
    const first = points[0];
    path.moveTo(...first);
    let hasLength = false;
    for (let i = 1; i < points.length; i++) {
      path.lineTo(...points[i]);
      if (points[i][0] !== first[0] || points[i][1] !== first[1]) hasLength = true;
    }
    return hasLength ? path : null;
  }

  function paintSweep(layer, path, point, radius) {
    if (path) {
      layer.lineWidth = 2 * radius;
      layer.stroke(path);
    } else {
      // A single station or a route consisting entirely of coincident stops.
      layer.beginPath();
      layer.arc(...point, radius, 0, 2 * Math.PI);
      layer.fill();
    }
  }

  let detectLayer;
  function compositeDetectLayer(opacity) {
    ctx.save();
    ctx.resetTransform();
    ctx.globalAlpha = opacity;
    ctx.drawImage(detectLayer.canvas, 0, 0);
    ctx.restore();
  }

  function drawDetectRange(area, points, cursor) {
    if (!state.showDetectRange || (!points.length && !cursor)) return;
    const pxPerMeter = area.scale_px_per_m * state.camZoom;
    const radius = state.detectRadiusM * pxPerMeter;
    if (!(radius > 0)) return;
    if (!detectLayer) detectLayer = document.createElement("canvas").getContext("2d");
    const layer = detectLayer;
    if (layer.canvas.width !== canvas.width) layer.canvas.width = canvas.width;
    if (layer.canvas.height !== canvas.height) layer.canvas.height = canvas.height;
    layer.setTransform(ctx.getTransform());
    layer.clearRect(0, 0, innerWidth + 1, innerHeight + 1);
    layer.save();
    layer.lineCap = layer.lineJoin = "round";
    layer.fillStyle = layer.strokeStyle = "#33e8c4";
    const path = sweepPath(points);
    if (cursor) {
      const forecast = points.length ? sweepPath([points[points.length - 1], cursor]) : null;
      layer.globalAlpha = (forecast ? .28 : .08) / .48;
      paintSweep(layer, forecast, cursor, radius);
      if (forecast) {
        layer.globalCompositeOperation = "destination-out";
        layer.globalAlpha = 1 - .08 / .28;
        paintSweep(layer, forecast, cursor, radius - Math.min(1, radius / 3));
      }
    }
    if (points.length) {
      // The opaque route replaces the forecast wherever they overlap.
      layer.globalCompositeOperation = "source-over";
      layer.globalAlpha = 1;
      paintSweep(layer, path, points[0], radius);
      // Punch the whole interior once. Only the outside edge of the union survives at full opacity.
      layer.globalCompositeOperation = "destination-out";
      layer.globalAlpha = 1 - .15 / .48;
      paintSweep(layer, path, points[0], radius - Math.min(1.5, radius / 3));
    }
    layer.restore();
    compositeDetectLayer(.48);

    const halfLane = state.laneHalfWidthM * pxPerMeter;
    if (path && halfLane >= 14) {
      // Cut a thin dashed rim from the union of the 40 m lane on the same backing store.
      layer.clearRect(0, 0, innerWidth + 1, innerHeight + 1);
      layer.save();
      layer.strokeStyle = "#b2ffed";
      layer.lineJoin = "round";
      layer.setLineDash([5, 8]);
      layer.lineWidth = 2 * halfLane;
      layer.stroke(path);
      layer.setLineDash([]);
      layer.lineCap = "round";
      layer.globalCompositeOperation = "destination-out";
      layer.lineWidth -= 2;
      layer.stroke(path);
      layer.restore();
      compositeDetectLayer(.25);
    }
    if (cursor) drawDetectCursor(cursor, radius);
  }

  function drawDetectCursor([x, y], radius) {
    ctx.save();
    ctx.strokeStyle = "rgba(184, 255, 235, .9)";
    ctx.lineWidth = 1.4;
    ctx.setLineDash([5, 4]);
    ctx.beginPath();
    ctx.arc(x, y, radius, 0, Math.PI * 2);
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.beginPath();
    ctx.moveTo(x - 4, y); ctx.lineTo(x + 4, y);
    ctx.moveTo(x, y - 4); ctx.lineTo(x, y + 4);
    ctx.stroke();

    const label = `≈${Math.round(state.detectRadiusM / 5) * 5}m`;
    ctx.font = "600 12px 'Microsoft YaHei UI', sans-serif";
    const width = Math.ceil(ctx.measureText(label).width) + 12;
    const diagonal = radius * Math.SQRT1_2;
    const edgeX = x + (x + diagonal + width / 2 < innerWidth ? diagonal : -diagonal);
    const edgeY = y + (y - diagonal > 20 ? -diagonal : diagonal);
    const lx = Math.max(2, Math.min(innerWidth - width - 2, edgeX - width / 2));
    const ly = Math.max(2, Math.min(innerHeight - 20, edgeY - 9));
    ctx.fillStyle = "rgba(12, 42, 39, .91)";
    ctx.beginPath(); ctx.roundRect(lx, ly, width, 18, 9); ctx.fill();
    ctx.fillStyle = "#c3ffec";
    ctx.textAlign = "center"; ctx.textBaseline = "middle";
    ctx.fillText(label, lx + width / 2, ly + 9);
    ctx.restore();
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

  function drawHabitats(items, occupiedBoxes, w, h) {
    if (!items.length) return;
    const cells = new Set();
    const gridX = state.camLeft * state.camZoom, gridY = state.camTop * state.camZoom;
    function claim(left, top, right, bottom, force = false) {
      const x0 = Math.floor((left + gridX) / 8), x1 = Math.floor((right + gridX) / 8);
      const y0 = Math.floor((top + gridY) / 8), y1 = Math.floor((bottom + gridY) / 8);
      if (!force) {
        for (let y = y0; y <= y1; y++) for (let x = x0; x <= x1; x++) {
          if (cells.has(y * 65536 + x)) return false;
        }
      }
      for (let y = y0; y <= y1; y++) for (let x = x0; x <= x1; x++) cells.add(y * 65536 + x);
      return true;
    }
    for (const box of occupiedBoxes) claim(...box, true);
    for (const element of mapChrome) {
      if (element.hidden) continue;
      const rect = element.getBoundingClientRect();
      if (rect.width && rect.height) claim(rect.left, rect.top, rect.right, rect.bottom, true);
    }
    const rail = byId("controlRail").getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    const align = value => Math.round(value * dpr) / dpr;
    const plans = [];
    ctx.save();
    ctx.font = "600 12px 'HarmonyOS Sans SC', 'Microsoft YaHei UI', sans-serif";
    for (const {poi, sx, sy, r, hovered} of items) {
      if (sx < 0 || sx > w || sy < 0 || sy > h) continue;
      if (sx >= rail.left && sx <= rail.right && sy >= rail.top && sy <= rail.bottom) continue;
      const half = Math.max(r, Math.ceil(ctx.measureText(poi.display_species).width / 2) + 3);
      // Keep a sprite and its caption together. A fine leader retains the precise habitat coordinate.
      let x = sx, y = sy;
      const minX = sx > rail.right ? rail.right : 0;
      const tryPlace = (dx, dy) => {
        const cx = Math.max(minX + half, Math.min(w - half, sx + dx));
        const cy = Math.max(r, Math.min(h - r - 18, sy + dy));
        if (!claim(cx - half, cy - r, cx + half, cy + r + 17)) return false;
        x = cx; y = cy;
        return true;
      };
      let placed = tryPlace(0, 0);
      for (let ring = 1; !placed && ring <= 8; ring++) {
        const dx = ring * (half + 3), dy = ring * (r + 9);
        placed = tryPlace(dx, 0) || tryPlace(-dx, 0) || tryPlace(0, dy) || tryPlace(0, -dy)
          || tryPlace(dx, dy) || tryPlace(-dx, dy) || tryPlace(dx, -dy) || tryPlace(-dx, -dy);
      }
      if (Math.hypot(x - sx, y - sy) > 2) {
        ctx.beginPath();
        ctx.moveTo(sx, sy); ctx.lineTo(x, y);
        ctx.strokeStyle = "rgba(16, 38, 39, .82)";
        ctx.lineWidth = 2.6; ctx.stroke();
        ctx.strokeStyle = "#ade3cf"; ctx.lineWidth = 1.1; ctx.stroke();
        ctx.beginPath(); ctx.arc(sx, sy, 2.8, 0, 2 * Math.PI);
        ctx.fillStyle = "rgba(16, 38, 39, .88)"; ctx.fill();
        ctx.beginPath(); ctx.arc(sx, sy, 2.0, 0, 2 * Math.PI);
        ctx.fillStyle = "#c8f3e1"; ctx.fill();
      }
      habitatHits.set(poi.id, {x, y, r, half});
      plans.push({poi, x, y, r, hovered});
    }
    for (const {poi, x, y, r, hovered} of plans) {
      ctx.globalAlpha = state.previewRoute && !hovered ? .5 : poi.status === "done" && !hovered ? .62 : 1;
      ctx.beginPath();
      ctx.ellipse(x, y + r - 1, r * .76, Math.max(2, r * .22), 0, 0, Math.PI * 2);
      ctx.fillStyle = hovered ? "rgba(26, 78, 66, .75)" : "rgba(10, 25, 29, .42)";
      ctx.fill();
      const img = getIconImage(poi.icon, poi.icon_url);
      if (img.complete && img.naturalWidth) {
        const ratio = 2 * r / Math.max(img.naturalWidth, img.naturalHeight);
        const iw = align(img.naturalWidth * ratio), ih = align(img.naturalHeight * ratio);
        ctx.save();
        ctx.imageSmoothingEnabled = false;
        ctx.drawImage(img, align(x - iw / 2), align(y + r - ih), iw, ih);
        ctx.restore();
      }
      if (poi.status === "done") {
        ctx.beginPath(); ctx.arc(x + r * .7, y + r * .75, 3, 0, Math.PI * 2);
        ctx.fillStyle = "#68e5b5"; ctx.fill();
      }
      ctx.globalAlpha = state.previewRoute && !hovered ? .75 : 1;
      drawHaloText(poi.display_species, align(x), align(y + r + 9), hovered ? "#c5ffe9" : "#f3faf6");
    }
    ctx.restore();
  }

  // ---------------------------------------------------------------------------
  // Canvas Rendering (Authentic Azur Promilia Native Medallions & Halo Text)
  // ---------------------------------------------------------------------------
  function renderCanvas() {
    habitatHits.clear();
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

    const preview = workshop.preview?.area_id === area.area_id ? workshop.preview : null;
    const waypoints = state.gps?.area_id === area.area_id && Array.isArray(state.gps.waypoints) ? state.gps.waypoints : [];
    const routePoints = preview ? preview.stops.map(p => nativeToScreen(p.x, p.y)) :
      waypoints.map(p => nativeToScreen(p.npx, p.npy));
    if (preview) {
      ctx.fillStyle = "rgba(5, 23, 27, .33)";
      ctx.fillRect(0, 0, w, h);
    }
    const showCursor = !preview && state.gpsDrawMode && !(state.dragging && state.dragMoved);
    drawDetectRange(area, routePoints, showCursor ? state.drawCursor : null);

    // 2. Subregion outlines
    const subregionLabels = [];
    if (!preview && area.subregions && state.viewMode === "atlas") {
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
    if (!preview && !state.previewRoute && state.filters.show_routes && area.routes) {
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
      !preview && state.vision &&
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
    if (state.loadedAreaId !== area.area_id) {
      if (preview) drawWorkshopPreview(routePoints);
      return;
    }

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

    const habitatItems = [];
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
      if (poi.display_species && (poi.species_filtered || state.camZoom >= .36 || hasSearch || isHovered)) {
        habitatItems.push({poi, sx, sy, r: Math.round(Math.max(14, baseRadius * 1.35)), hovered: isHovered});
        continue;
      }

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

    drawHabitats(habitatItems, occupiedBoxes, w, h);
    if (subregionLabels.length > 0) {
      for (const lb of subregionLabels) {
        drawHaloText(lb.name, lb.cx, lb.cy, "#EDF3F8");
      }
    }

    if (preview) {
      drawWorkshopPreview(routePoints);
      return;
    }

    // 6. Active GPS Multi-Checkpoint Route & Numbered Beacons
    if (!state.previewRoute && waypoints.length) {
      const wps = waypoints;
      const actIdx = state.gps.completed ? wps.length : Math.min(state.gps.active_idx || 0, wps.length - 1);
      const scrPts = routePoints;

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
    if (workshop.preview) return null;
    if (state.loadedAreaId !== state.currentAreaId) return null;
    const hitR = state.camZoom >= 0.85 ? 16 : 13;
    let best = null;
    let bestD = Infinity;
    for (let i = state.pois.length - 1; i >= 0; i--) {
      const p = state.pois[i];
      const marker = habitatHits.get(p.id);
      if (marker && Math.abs(sx - marker.x) <= marker.half && sy >= marker.y + marker.r
          && sy <= marker.y + marker.r + 17) return p;
      const [px, py] = marker ? [marker.x, marker.y] : nativeToScreen(p.npx, p.npy);
      const rEff = marker?.r || (p.group_id === "boss" ? hitR * 1.25 : hitR);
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
    cancelAnimationFrame(workshop.cameraFrame);
    state.dragging = true;
    state.dragMoved = false;
    state.dragStartX = e.clientX;
    state.dragStartY = e.clientY;
    state.dragStartLeft = state.camLeft;
    state.dragStartTop = state.camTop;
  });

  function clearDrawCursor() {
    if (!state.drawCursor) return;
    state.drawCursor = null;
    requestRender();
  }
  canvas.addEventListener("mouseleave", clearDrawCursor);
  window.addEventListener("blur", clearDrawCursor);

  window.addEventListener("mousemove", (e) => {
    if (state.gpsDrawMode && e.target === canvas) {
      state.drawCursor = [e.clientX, e.clientY];
      if (state.showDetectRange) requestRender();
    }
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
    if (state.dragMoved && state.drawCursor) requestRender();
    if (workshop.preview) return;
    if (!state.dragMoved && e.target === canvas) {
      const hitWpIdx = hitTestGpsWaypoint(e.clientX, e.clientY);
      if (hitWpIdx >= 0) {
        if (hitWpIdx === 0) await runGpsAction("restart");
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
      cancelAnimationFrame(workshop.cameraFrame);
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
    byId("cardIcon").src = poi.icon_url || `/assets/icon/${poi.icon}`;
    byId("cardIcon").classList.toggle("kibo-pixel", Boolean(poi.display_species));
    byId("cardTitle").textContent = poi.display_species || poi.name;
    const statusText =
      poi.status === "done"
        ? poi.done_source === "auto_minimap"
          ? "已完成（小地图自动核销）"
          : "已完成"
        : poi.status === "verified_undone"
        ? "小地图雷达确认未做"
        : "未完成";
    document.getElementById("cardCategory").textContent = `${poi.category_label} · ${statusText}`;
    byId("cardSubtitle").textContent = [poi.species?.length > 1 ? poi.species.join("、") : "", poi.subtitle]
      .filter(Boolean).join(" · ");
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
    const marker = habitatHits.get(state.selectedPoi.id);
    const [sx, sy] = marker ? [marker.x, marker.y] : nativeToScreen(state.selectedPoi.npx, state.selectedPoi.npy);
    const left = Math.min(window.innerWidth - 296, Math.max(344, sx + 18));
    const top = Math.min(window.innerHeight - 170, Math.max(16, sy - 36));
    poiCard.style.left = `${left}px`;
    poiCard.style.top = `${top}px`;
  }

  async function updateProfile(path, values, revision = state.profileRevision) {
    try {
      const response = await fetch(path + "?profile_revision=" + revision, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(values),
      });
      if (response.status === 409) {
        showToast({ title: "账号已切换", detail: "旧操作未执行，请确认账号后重试" });
      } else if (!response.ok) throw new Error("save");
    } catch {
      showToast({ title: "保存失败", detail: "请检查本地服务和存档目录的写入权限" });
    }
    state.knownVersion = -1;
    await refreshLive();
  }

  async function togglePoiDone(poiId, explicitDone) {
    await updateProfile("/api/poi/toggle", { poi_id: poiId, done: explicitDone });
    if (state.selectedPoi && state.selectedPoi.id === poiId) {
      const updated = state.pois.find((p) => p.id === poiId);
      if (updated) openPoiCard(updated);
      else closePoiCard();
    }
  }

  async function pushFilterPatch(patch) {
    await updateProfile("/api/filters", patch);
  }

  function switchArea(newAreaId, manual) {
    if (newAreaId === state.currentAreaId) return;
    state.currentAreaId = newAreaId;
    state.loadedAreaId = 0;
    state.knownVersion = -1;
    state.pois = [];
    state.hoveredPoi = null;
    clearDrawCursor();
    closePoiCard();
    if (manual) state.followVisionArea = false;
    buildAreaTabs();
    renderKiboBrowser();
    populateGpsPresetRoutes();
    renderGpsPanel();
  }

  function setGpsDrawMode(on) {
    state.gpsDrawMode = Boolean(on);
    if (!on) clearDrawCursor();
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

  async function runGpsAction(action) {
    const resp = await fetch("/api/gps/" + action, { method: "POST" });
    if (!resp.ok) throw new Error("GPS 操作失败");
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
    const params = new URLSearchParams(location.search);
    const forced = params.get("guide") === "gps";
    const workshopMode = params.get("tab") === "workshop";
    const key = "gpsGuideDismissed";
    let dismissed = false;
    try { dismissed = localStorage.getItem(key) === "1"; } catch { /* Storage can be unavailable. */ }
    state.guideOpen = forced || (!dismissed && !workshopMode);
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
    document.getElementById("btnGpsSkip").disabled = !g?.active;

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
        if (stackedMap && workshop.pane === "routes") frameCurrentRouteOrArea();
        else fitCurrentArea();
      };
      wrap.appendChild(btn);
    }
  }

  function renderFilterChips() {
    const grid = byId("filterGrid");
    const activeSet = new Set(state.filters.active_groups);
    const counts = (state.stats && state.stats.group_counts) || {};

    for (const g of state.filterGroups) {
      if (g.id === "capturable_kibo") {
        const browse = byId("kiboBrowse");
        if (browse.parentElement !== grid) grid.append(browse, byId("kiboPanel"));
        continue;
      }
      let btn = byId("filter-" + g.id);
      if (!btn) {
        btn = document.createElement("button");
        btn.type = "button";
        btn.id = "filter-" + g.id;
        btn.innerHTML = `<span class="chip-left"><img class="chip-icon" src="/assets/icon/${g.icon}" alt="" />
          <span class="chip-label">${g.label}</span></span><span class="chip-count"></span>`;
        grid.appendChild(btn);
      }
      const isOn = activeSet.has(g.id);
      btn.onclick = () => {
        if (activeSet.has(g.id)) activeSet.delete(g.id);
        else activeSet.add(g.id);
        pushFilterPatch({ active_groups: Array.from(activeSet) });
      };
      btn.className = `filter-chip ${isOn ? "on" : ""}`;
      btn.setAttribute("aria-pressed", String(isOn));
      const c = counts[g.id] || { done: 0, total: 0 };
      btn.querySelector(".chip-count").textContent = `${c.done}/${c.total}`;
    }
    renderKiboBrowser();
  }

  function changeKiboSelection(name) {
    const revision = state.profileRevision;
    // Each click starts from the committed selection, including earlier clicks in this burst.
    kibo.changes = kibo.changes.then(async () => {
      if (revision !== state.profileRevision || revision == null) return;
      const resp = await fetch("/api/filters", { cache: "no-store" });
      if (!resp.ok) throw Error("filters");
      const { filters } = await resp.json();
      const selected = new Set(filters.selected_kibo_species);
      if (!name) selected.clear();
      else if (selected.has(name)) selected.delete(name);
      else selected.add(name);
      const groups = new Set(filters.active_groups);
      if (selected.size > 0) groups.add("capturable_kibo");
      else groups.delete("capturable_kibo");
      const patch = { selected_kibo_species: [...selected], active_groups: [...groups] };
      await updateProfile("/api/filters", patch, revision);
    }).catch(() => showToast({ title: "物种筛选未保存", detail: "请检查本地星图连接" }));
  }

  function renderKiboBrowser() {
    const selected = new Set(state.filters.selected_kibo_species);
    const browse = byId("kiboBrowse");
    const countEl = byId("kiboBrowseCount");
    const hasSelected = selected.size > 0;
    browse.classList.toggle("on", hasSelected);
    if (countEl) countEl.textContent = hasSelected ? `已选 ${selected.size} 种` : "未选";
    if (byId("kiboPanel").hidden) return;
    const grid = byId("kiboCards");
    const cards = kibo.byArea[state.currentAreaId] || [];
    if (kibo.cardArea !== state.currentAreaId) {
      grid.replaceChildren();
      for (const card of cards) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "kibo-card";
        btn.setAttribute("aria-label", `${card.name}，${card.count} 处栖息地`);
        btn.title = [card.name, card.no, [card.e1, card.e2].filter(Boolean).join(" / ")].filter(Boolean).join(" · ");
        const img = new Image();
        img.alt = "";
        img.loading = "lazy";
        img.src = card.icon_url;
        const label = document.createElement("span");
        label.className = "kibo-card-name";
        label.textContent = card.name;
        const count = document.createElement("span");
        count.className = "kibo-count";
        count.textContent = card.count;
        const caption = document.createElement("span");
        caption.className = "kibo-card-caption";
        caption.append(label, count);
        btn.append(img, caption);
        btn.onclick = () => changeKiboSelection(card.name);
        grid.append(btn);
      }
      kibo.cardArea = state.currentAreaId;
      grid.scrollTop = 0;
    }
    const query = byId("kiboSearch").value.trim();
    let matches = 0;
    cards.forEach((card, index) => {
      const btn = grid.children[index];
      btn.hidden = !card.name.includes(query) || Boolean(kibo.element && card.e1 !== kibo.element && card.e2 !== kibo.element);
      btn.setAttribute("aria-pressed", String(selected.has(card.name)));
      if (!btn.hidden) matches++;
    });
    for (const el of byId("kiboElements").children) {
      el.setAttribute("aria-pressed", String(el.value === kibo.element));
    }
    byId("kiboEmpty").hidden = matches > 0;
  }

  function initKiboBrowser(catalog) {
    kibo.byArea = catalog;
    const panel = byId("kiboPanel");
    byId("kiboBrowse").onclick = () => {
      panel.hidden = !panel.hidden;
      byId("kiboBrowse").setAttribute("aria-expanded", String(!panel.hidden));
      renderKiboBrowser();
    };
    for (const element of ["", "水", "火", "风", "木", "地", "雷", "冰", "光", "暗"]) {
      const btn = chip(byId("kiboElements"), element || "全部", !element, () => {
        kibo.element = element;
        renderKiboBrowser();
      });
      btn.value = element;
    }
    byId("kiboSearch").oninput = renderKiboBrowser;
    byId("kiboClear").onclick = () => {
      byId("kiboSearch").value = "";
      kibo.element = "";
      renderKiboBrowser();
      changeKiboSelection(null);
    };
  }

  function renderAutoFeed() {
    const stats = state.stats;
    if (!stats) return;
    document.getElementById("autoCountText").textContent = `自动核销 ${stats.total_auto_done} 项`;
    const recent = stats.recent_auto || [];
    const undoBtn = document.getElementById("btnUndoAuto");
    undoBtn.disabled = recent.length === 0;

    const feed = document.getElementById("autoFeed");
    if (recent.length === 0) {
      feed.innerHTML = `<div class="feed-empty">跑图路过已做奇波解谜（12~43m 无反应或 ✓ 对勾）自动核销</div>`;
      return;
    }
    feed.replaceChildren();
    for (const r of recent.slice(0, 8)) {
      const item = document.createElement("div");
      item.className = "feed-item";
      const name = document.createElement("span");
      name.textContent = "✓ " + r.name;
      const info = document.createElement("span");
      info.style.color = "var(--ink-muted)";
      info.textContent = (r.source === "manual_hotkey" ? "快捷键" : "自动")
        + (r.distance_m != null ? " · " + r.distance_m + "m" : "");
      item.append(name, info);
      feed.append(item);
    }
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
      document.getElementById("activeProfile").textContent = data.profile_name;
      if (state.profileRevision !== data.profile_revision) {
        if (workshop.draft && workshop.draft.revision !== data.profile_revision) closeUpload();
        kibo.element = "";
        byId("kiboSearch").value = "";
        state.profileRevision = data.profile_revision;
        closePoiCard();
        state.hoveredPoi = null;
        clearTimeout(searchTimer);
        document.getElementById("searchInput").value = data.filters.search_query || "";
        document.getElementById("searchClear").style.display = data.filters.search_query ? "block" : "none";
      }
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
        if (state.selectedPoi?.display_species) {
          const updated = state.pois.find(p => p.id === state.selectedPoi.id);
          if (updated) openPoiCard(updated);
          else closePoiCard();
        }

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

  async function workshopApi(path, method = "GET", payload) {
    const options = { method, cache: "no-store" };
    if (payload) {
      options.headers = { "Content-Type": "application/json" };
      options.body = JSON.stringify(payload);
    }
    let response, data;
    try {
      response = await fetch("/api/workshop/" + path, options);
      data = await response.json();
    } catch {
      throw new Error("暂时连不上创意工坊，请检查本地服务和网络后重试");
    }
    if (!response.ok || data.ok !== true) {
      const error = new Error(data.error || (typeof data.detail === "string" && data.detail) || "工坊请求失败，请重试");
      error.status = response.status;
      throw error;
    }
    return data;
  }

  function closeWorkshopPreview(restore = true) {
    ++workshop.detailRequest;
    cancelAnimationFrame(workshop.cameraFrame);
    workshop.preview = null;
    byId("wsPreviewBar").hidden = true;
    document.querySelectorAll(".ws-card.selected").forEach(card => card.classList.remove("selected"));
    const view = workshop.previousView;
    workshop.previousView = null;
    if (restore && view) {
      switchArea(view.area, false);
      Object.assign(state, view.camera);
      syncModeButtons();
    }
    requestRender();
  }

  function setPane(pane) {
    if (workshop.pane === "workshop" && pane !== "workshop") {
      ++workshop.listRequest;
      clearTimeout(workshop.searchTimer);
      closeWorkshopPreview();
    }
    workshop.pane = pane;
    const online = pane === "workshop";
    document.querySelector(".workspace").classList.toggle("workshop-mode", online);
    byId("controlRail").scrollTop = 0;
    byId("railTitle").textContent = online ? "星图 · 路线创意工坊" : "蓝色星原领航台";
    byId("filterPane").hidden = pane !== "filters";
    document.querySelector(".auto-box").hidden = pane !== "filters";
    byId("gpsPanel").hidden = pane !== "routes";
    byId("workshopPane").hidden = !online;
    document.querySelectorAll("[data-pane]").forEach(tab => {
      const active = tab.dataset.pane === pane;
      tab.setAttribute("aria-selected", String(active));
      tab.tabIndex = active ? 0 : -1;
    });
    if (online) {
      setGpsDrawMode(false);
      closePresetSegments();
      closePoiCard();
      readWorkshopList();
    }
  }

  function chip(group, label, pressed, action) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = label;
    button.setAttribute("aria-pressed", String(pressed));
    button.onclick = action;
    group.appendChild(button);
    return button;
  }

  function buildWorkshopFilters() {
    function addFilter(group, label, key, value) {
      chip(group, label, workshop[key] === value, event => {
        workshop[key] = value;
        for (const b of group.children) b.setAttribute("aria-pressed", String(b === event.currentTarget));
        readWorkshopList();
      });
    }
    const areas = byId("wsAreas"), tags = byId("wsTags");
    addFilter(areas, "全图", "area", "all");
    for (const area of state.areas) addFilter(areas, area.name, "area", String(area.area_id));
    addFilter(tags, "全部", "tag", "all");
    for (const tag of workshop.rules.tags) addFilter(tags, tag, "tag", tag);
  }

  function listStatus(message, retry) {
    byId("wsFeedback").hidden = !message && !retry;
    byId("wsStatus").textContent = message;
    byId("wsStatus").hidden = !message;
    byId("wsRetry").hidden = !retry;
    byId("wsRetry").onclick = retry || null;
  }

  function addRouteCard(route) {
    const card = document.createElement("article");
    card.className = "ws-card";
    const id = String(route.id);
    card.dataset.id = id;
    const title = document.createElement("button");
    title.type = "button";
    title.className = "ws-card-title";
    title.textContent = route.title;
    const summary = document.createElement("p");
    summary.textContent = route.summary;
    const bottom = document.createElement("div");
    bottom.className = "ws-card-bottom";
    const meta = document.createElement("small");
    meta.textContent = [route.area_name, route.stop_count + " 站", route.author,
      Number(route.downloads).toLocaleString("zh-CN") + " 次下载"].join(" · ");
    const load = document.createElement("button");
    load.type = "button"; load.className = "ws-secondary"; load.textContent = "载入领航";
    load.disabled = workshop.loadingId !== null;
    load.onclick = event => { event.stopPropagation(); loadWorkshopRoute(id); };
    card.onclick = () => previewWorkshopRoute(id);
    bottom.append(meta, load);
    card.append(title);
    if (route.summary) card.append(summary);
    card.append(bottom);
    byId("wsCards").append(card);
  }

  async function readWorkshopList(append = false) {
    if (workshop.pane !== "workshop") return;
    clearTimeout(workshop.searchTimer);
    const seq = ++workshop.listRequest;
    if (!append) {
      closeWorkshopPreview();
      byId("wsCards").replaceChildren();
      byId("wsCards").parentElement.scrollTop = 0;
    }
    const page = append ? workshop.page + 1 : 1;
    byId("wsMore").hidden = true;
    listStatus("正在读取工坊路线…");
    const query = new URLSearchParams({ area: workshop.area, tag: workshop.tag, q: byId("wsSearch").value.trim(),
      sort: byId("wsSort").value, page, limit: 20 });
    try {
      const data = await workshopApi("routes?" + query);
      if (seq !== workshop.listRequest) return;
      data.items.forEach(addRouteCard);
      workshop.page = page;
      listStatus(byId("wsCards").childElementCount ? "" : "没有找到路线，试试其他区域、标签或关键词。");
      byId("wsMore").hidden = !data.has_more;
    } catch (error) {
      if (seq === workshop.listRequest) listStatus(error.message, () => readWorkshopList(append));
    }
  }

  async function previewWorkshopRoute(id) {
    const seq = ++workshop.detailRequest;
    listStatus("正在读取路线详情…");
    try {
      const { route } = await workshopApi("routes/" + encodeURIComponent(id));
      if (seq !== workshop.detailRequest) return;
      if (!workshop.previousView) {
        const { camLeft, camTop, camZoom, viewMode, followVisionArea } = state;
        workshop.previousView = { area: state.currentAreaId, camera: { camLeft, camTop, camZoom, viewMode, followVisionArea } };
      }
      switchArea(route.area_id, true);
      state.followVisionArea = false;
      workshop.preview = route;
      byId("wsPreviewTitle").textContent = "正在预览：" + route.title + "（" + route.stops.length + " 站）";
      byId("wsPreviewBar").hidden = false;
      document.querySelectorAll(".ws-card").forEach(card => card.classList.toggle("selected", card.dataset.id === id));
      framePreset(route.stops.map(p => [p.x, p.y]), false, true);
      listStatus("");
    } catch (error) {
      if (seq === workshop.detailRequest) listStatus(error.message, () => previewWorkshopRoute(id));
    }
  }

  async function loadWorkshopRoute(id) {
    if (workshop.loadingId !== null) return;
    workshop.loadingId = id;
    const setBusy = busy => {
      byId("wsLoad").disabled = busy;
      document.querySelectorAll(".ws-card .ws-secondary").forEach(b => { b.disabled = busy; });
    };
    setBusy(true);
    const revision = state.profileRevision;
    try {
      const result = await workshopApi("routes/" + encodeURIComponent(id) + "/load?profile_revision=" + revision, "POST");
      if (state.profileRevision !== revision) return;
      state.gps = result.gps;
      state.knownGpsVersion = result.gps.gps_version;
      if (workshop.pane === "workshop") {
        closeWorkshopPreview(false);
        setPane("routes");
        switchArea(result.gps.area_id, true);
        framePreset(result.gps.waypoints.map(p => [p.npx, p.npy]));
      }
      renderGpsPanel();
      showToast({ title: "已载入小地图", detail: result.gps.route_name + " · 从第 1 站开始领航" });
    } catch (error) {
      showToast({ title: "路线载入失败", detail: error.message });
      if (workshop.pane === "workshop") listStatus(error.message, () => loadWorkshopRoute(id));
    } finally {
      workshop.loadingId = null;
      setBusy(false);
    }
  }

  function insideWorkshopMap(area, stop) {
    if (!area || !Number.isFinite(stop.x) || !Number.isFinite(stop.y) ||
        stop.x < 0 || stop.x >= area.width || stop.y < 0 || stop.y >= area.height) return false;
    const points = area.boundary_z7;
    const offset = area.area_id === 200000 ? 3072 : 0;
    const x = Math.fround(stop.x + offset), y = Math.fround(stop.y + offset);
    let inside = false;
    for (let i = 0, j = points.length - 1; i < points.length; j = i++) {
      const [ax, ay] = points[j], [bx, by] = points[i];
      const cross = (x - ax) * (by - ay) - (y - ay) * (bx - ax);
      if (cross === 0 && x >= Math.min(ax, bx) && x <= Math.max(ax, bx)
          && y >= Math.min(ay, by) && y <= Math.max(ay, by)) return false;
      if ((ay > y) !== (by > y) && x < (bx - ax) * (y - ay) / (by - ay) + ax) inside = !inside;
    }
    return inside;
  }

  function uploadFields() {
    return { title: byId("wsTitle").value.trim(), author: byId("wsAuthor").value.trim(),
      summary: byId("wsSummary").value.trim(), tags: [...byId("uploadTags").querySelectorAll('[aria-pressed="true"]')].map(b => b.textContent) };
  }

  function validateUpload() {
    const draft = workshop.draft;
    if (!draft) return false;
    const fields = uploadFields();
    let message = draft.boundaryError || "";
    for (const [name, [label, min, max]] of Object.entries(workshop.rules.fields)) {
      if (message) break;
      const value = fields[name], length = Array.from(value).length;
      if (length < min || length > max) {
        message = label + "须为 " + min + "～" + max + " 字";
        break;
      }
      const compact = value.normalize("NFKC").toLowerCase().replace(/。/g, ".").replace(/[\s\p{Cf}]/gu, "");
      const rule = workshop.rules.content.find(([pattern]) => pattern.test(compact));
      if (rule) message = label + "：" + rule[1];
      else if (/[\p{Cc}\p{Cf}\p{Cs}]/u.test(value.replace(/\n/g, ""))) message = label + "含有不可见字符";
    }
    if (!message && workshop.quota?.remaining === 0) message = "今日上传次数已用完，请明天再来";
    message = draft.error || message;
    byId("wsValidation").textContent = message || "✓ 自动边界校验 · 敏感词与外链已过滤";
    byId("wsValidation").classList.toggle("error", Boolean(message));
    byId("wsPublish").disabled = Boolean(message) || !workshop.quota || workshop.publishing;
    return !byId("wsPublish").disabled;
  }

  async function readQuota() {
    const draft = workshop.draft;
    if (!draft) return;
    draft.error = "";
    workshop.quota = null;
    byId("wsQuota").textContent = "正在读取今日额度…";
    byId("retryQuota").hidden = true;
    validateUpload();
    try {
      const quota = await workshopApi("quota");
      if (workshop.draft !== draft) return;
      workshop.quota = quota;
      byId("wsQuota").textContent = "今日余 " + quota.remaining + "/" + quota.daily_limit + " 次";
    } catch (error) {
      if (workshop.draft !== draft) return;
      byId("wsQuota").textContent = "额度暂不可用";
      byId("retryQuota").hidden = false;
      draft.error = error.message;
    }
    validateUpload();
  }

  function closeUpload() {
    workshop.draft = null;
    byId("uploadForm").hidden = true;
    byId("openUpload").focus();
  }

  function openUpload() {
    if (workshop.draft) { byId("wsTitle").focus(); return; }
    const gps = state.gps;
    if (!gps || gps.waypoints.length < 2 || gps.route_name.startsWith("预设·") || gps.route_id.startsWith("workshop_")) {
      setPane("routes");
      showToast({ title: "先规划一条自己的路线", detail: "在「我的路线」点「画线」，添加至少 2 站后即可上传" });
      return;
    }
    const stops = gps.waypoints.map(p => ({ x: p.native_px, y: p.native_py }));
    const area = state.areaMap[gps.area_id];
    const outside = stops.findIndex(p => !insideWorkshopMap(area, p));
    workshop.draft = { source_route_id: gps.route_id, area_id: gps.area_id, stops, revision: state.profileRevision,
      boundaryError: stops.length > 200 ? "路线最多可发布 200 站" : outside >= 0 ? "第 " + (outside + 1) + " 站超出地图边界" : "" };
    byId("uploadForm").reset();
    byId("wsTitle").value = gps.route_name;
    try { byId("wsAuthor").value = localStorage.getItem("workshopNickname") || ""; } catch { /* Optional local storage. */ }
    byId("uploadTags").replaceChildren();
    for (const tag of workshop.rules.tags) {
      chip(byId("uploadTags"), tag, false, e => {
        const b = e.currentTarget;
        b.setAttribute("aria-pressed", String(b.getAttribute("aria-pressed") !== "true"));
        validateUpload();
      });
    }
    byId("uploadForm").hidden = false;
    if (workshop.preview) framePreset(workshop.preview.stops.map(p => [p.x, p.y]), false, true);
    byId("wsTitle").focus();
    readQuota();
  }

  async function publishRoute(event) {
    event.preventDefault();
    if (!validateUpload()) return;
    const draft = workshop.draft, fields = uploadFields();
    workshop.publishing = true;
    byId("wsPublish").textContent = "正在发布…";
    validateUpload();
    try {
      await workshopApi("routes?profile_revision=" + draft.revision, "POST",
        { ...fields, source_route_id: draft.source_route_id, area_id: draft.area_id, stops: draft.stops });
      if (workshop.draft === draft) closeUpload();
      showToast({ title: "路线已发布", detail: fields.title });
      if (workshop.pane === "workshop") readWorkshopList();
    } catch (error) {
      if (workshop.draft !== draft) return;
      draft.error = error.message;
      if (error.status === 429) {
        workshop.quota.remaining = 0;
        byId("wsQuota").textContent = "今日余 0/" + workshop.quota.daily_limit + " 次";
      }
      byId("retryQuota").hidden = false;
    } finally {
      workshop.publishing = false;
      byId("wsPublish").textContent = "发布上线";
      validateUpload();
    }
  }

  function initWorkshop(rules) {
    workshop.rules = { ...rules, content: rules.content.map(([p, reason]) => [new RegExp(p, "u"), reason]) };
    buildWorkshopFilters();
    const tabs = [...document.querySelectorAll("[data-pane]")];
    tabs.forEach((button, i) => {
      button.onclick = () => setPane(button.dataset.pane);
      button.onkeydown = event => {
        if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
        event.preventDefault();
        const idx = event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 :
          (i + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
        tabs[idx].focus();
        tabs[idx].click();
      };
    });
    byId("wsSearch").oninput = () => {
      ++workshop.listRequest;
      clearTimeout(workshop.searchTimer);
      workshop.searchTimer = setTimeout(() => readWorkshopList(), 230);
    };
    byId("wsSort").onchange = () => readWorkshopList();
    byId("wsMore").onclick = () => readWorkshopList(true);
    byId("closePreview").onclick = () => closeWorkshopPreview();
    byId("wsLoad").onclick = () => { if (workshop.preview) loadWorkshopRoute(String(workshop.preview.id)); };
    byId("openUpload").onclick = openUpload;
    byId("closeUpload").onclick = closeUpload;
    byId("retryQuota").onclick = readQuota;
    byId("uploadForm").oninput = () => {
      if (workshop.quota) workshop.draft.error = "";
      validateUpload();
    };
    byId("wsAuthor").onchange = () => {
      try { localStorage.setItem("workshopNickname", byId("wsAuthor").value.trim()); } catch { /* Optional. */ }
    };
    byId("uploadForm").onsubmit = publishRoute;
    const params = new URLSearchParams(location.search);
    const initialPane = params.get("tab") === "workshop"
      ? "workshop"
      : params.get("guide") === "gps"
        ? "routes"
        : "filters";
    setPane(initialPane);
  }

  let searchTimer = null;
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
    state.detectRadiusM = boot.minimap_detect_radius_m;
    state.laneHalfWidthM = boot.lane_half_width_m;
    initDetectRange();
    initKiboBrowser(boot.kibo_species_by_area || {});

    buildAreaTabs();
    populateGpsPresetRoutes();
    syncModeButtons();
    renderFilterChips();
    renderAutoFeed();
    renderGpsPanel();
    await refreshLive();
    initWorkshop(boot.workshop_rules);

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
      pushFilterPatch({ active_groups: [], selected_kibo_species: [] });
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
      await updateProfile("/api/auto/undo");
    };

    const btnGpsTop = document.getElementById("btnGpsDrawTop");
    const btnGpsSide = document.getElementById("btnGpsDrawSide");
    if (btnGpsTop) btnGpsTop.onclick = () => setGpsDrawMode(!state.gpsDrawMode);
    if (btnGpsSide) btnGpsSide.onclick = () => setGpsDrawMode(!state.gpsDrawMode);
    const btnGpsRestart = document.getElementById("btnGpsRestart");
    if (btnGpsRestart) btnGpsRestart.onclick = () => runGpsAction("restart");
    document.getElementById("btnGpsSkip").onclick = async e => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try { await runGpsAction("skip"); }
      catch { showToast({ title: "跳站失败", detail: "请检查本地服务" }); }
      finally { btn.disabled = !state.gps?.active; }
    };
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
      if (e.key === "Escape" && workshop.draft) { closeUpload(); return; }
      if (e.key === "Escape" && workshop.preview) { closeWorkshopPreview(); return; }
      if (e.key === "Escape" && state.gpsDrawMode) {
        setGpsDrawMode(false);
        return;
      }
      if ((e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey && e.key.toLowerCase() === "z" &&
          !document.activeElement.matches("input, textarea, [contenteditable=true]")) {
        e.preventDefault();
        await updateProfile("/api/auto/undo");
      }
    });

    setInterval(refreshLive, 650);
  }

  init();
})();
