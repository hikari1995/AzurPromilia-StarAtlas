/* Independent frontend module: detect_radius (customizable 50m / 80m / 100m detection envelope). */
(() => {
  const STORAGE_KEY = "atlasCustomDetectRadiusM";

  function formatLabel(meters) {
    return `${Math.round(meters / 5) * 5}m`;
  }

  function clampRadius(val, minM, maxM, fallback) {
    const n = Number(val);
    if (!Number.isFinite(n)) return fallback;
    return Math.round(Math.max(minM, Math.min(maxM, n)) * 10) / 10;
  }

  window.XingtuDetectRadiusModule = {
    mount({ boot, state, toggles, onChange }) {
      const cfg = boot && boot.detect_radius_config;
      if (!boot?.feature_modules?.detect_radius || !cfg?.enabled) {
        return;
      }
      const minM = Number(cfg.min_m) || 30;
      const maxM = Number(cfg.max_m) || 120;
      const defaultM = Number(cfg.default_m) || state.detectRadiusM || 49.3;
      const presets = Array.isArray(cfg.presets) ? cfg.presets : [];

      let current = defaultM;
      try {
        const saved = localStorage.getItem(STORAGE_KEY);
        if (saved !== null) current = clampRadius(saved, minM, maxM, defaultM);
      } catch {
        // Ignore storage errors in restricted contexts.
      }
      state.detectRadiusM = current;

      const topBar = document.querySelector(".top-bar");
      if (!topBar || document.getElementById("detectRadiusGroup")) {
        if (typeof onChange === "function") onChange(current);
        return;
      }

      const group = document.createElement("div");
      group.id = "detectRadiusGroup";
      group.className = "detect-radius-group";
      group.setAttribute("role", "group");
      group.setAttribute("aria-label", "探测范围半径档位");

      const prefix = document.createElement("span");
      prefix.className = "detect-radius-label";
      prefix.textContent = "探测半径";
      group.appendChild(prefix);

      const buttons = [];
      const applyRadius = (nextVal, persist = true) => {
        const clamped = clampRadius(nextVal, minM, maxM, defaultM);
        state.detectRadiusM = clamped;
        if (persist) {
          try {
            localStorage.setItem(STORAGE_KEY, String(clamped));
          } catch {
            // Session still works without persistence.
          }
        }
        for (const btn of buttons) {
          const matched = Math.abs(Number(btn.dataset.radius) - clamped) < 0.6;
          btn.classList.toggle("active", matched);
          btn.setAttribute("aria-pressed", String(matched));
        }
        for (const t of toggles) {
          t.title = `探测范围半径 ${formatLabel(clamped)}（${clamped.toFixed(1)} 米）· 航道总宽 ${2 * state.laneHalfWidthM} 米`;
        }
        group.hidden = !state.showDetectRange;
        if (typeof onChange === "function") onChange(clamped);
      };

      for (const preset of presets) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "detect-radius-chip";
        btn.dataset.radius = String(preset.value);
        btn.textContent = preset.label;
        btn.title = `${preset.hint || preset.label}（${preset.value}m）`;
        btn.onclick = () => applyRadius(preset.value, true);
        buttons.push(btn);
        group.appendChild(btn);
      }

      topBar.insertAdjacentElement("afterend", group);
      applyRadius(current, false);

      return {
        syncVisibility() {
          group.hidden = !state.showDetectRange;
        },
        setRadius(val) {
          applyRadius(val, true);
        },
      };
    },
  };
})();
