/* Resizable Left Sidebar & Right Task Inspector Drawer (Strict CSP, CSSOM custom properties)
 * Auto-bundled into ASSETS["app.js"] by static.py. */
(() => {
  "use strict";

  const DESKTOP_MIN_VW = 960;
  const SPLIT_MIN_VW = 1320;
  const KANBAN_OVERLAY_MAX_VW = 1679;

  const SIDEBAR_MIN = 180;
  const SIDEBAR_MAX = 340;
  const SIDEBAR_DEFAULT = 224;

  const INSPECTOR_MIN = 320;
  const INSPECTOR_MAX_ABS = 860;
  const INSPECTOR_MAX_VW_RATIO = 0.68;
  const MAIN_MIN = 360;
  const OVERLAY_MIN_MARGIN = 80;

  const KEY_STEP = 16;
  const KEY_STEP_FAST = 48;

  const STORAGE_SIDEBAR = "dcp_ui_sidebar_w_v1";
  const STORAGE_INSPECTOR = "dcp_ui_inspector_w_v1";

  function safeGetStorage(key) {
    try {
      const raw = window.localStorage.getItem(key);
      if (raw === null || raw === "") return null;
      const num = Number(raw);
      return Number.isFinite(num) && num > 0 ? Math.round(num) : null;
    } catch (_) {
      return null;
    }
  }

  function safeSetStorage(key, value) {
    try {
      if (value === null || value === undefined) {
        window.localStorage.removeItem(key);
      } else {
        window.localStorage.setItem(key, String(Math.round(value)));
      }
    } catch (_) {
      /* ignore private mode / storage quota errors */
    }
  }

  function isOverlayMode(vw, layout) {
    if (vw < DESKTOP_MIN_VW) return true;
    if (vw < SPLIT_MIN_VW) return true;
    if (vw <= KANBAN_OVERLAY_MAX_VW && layout === "board") return true;
    return false;
  }

  function defaultInspectorWidth(vw, layout) {
    if (vw < SPLIT_MIN_VW) {
      return Math.round(Math.min(440, vw * 0.82));
    }
    if (vw <= KANBAN_OVERLAY_MAX_VW && layout === "board") {
      return Math.round(Math.min(456, vw * 0.34));
    }
    return Math.round(Math.max(380, Math.min(464, vw * 0.30)));
  }

  function computeSidebarBounds(vw, inspectorOpen, layout, inspectorWidth) {
    const split = !isOverlayMode(vw, layout);
    let maxW = Math.min(SIDEBAR_MAX, Math.max(SIDEBAR_MIN, vw - MAIN_MIN));
    if (split && inspectorOpen) {
      const effInsp = Number.isFinite(inspectorWidth) ? inspectorWidth : defaultInspectorWidth(vw, layout);
      maxW = Math.min(maxW, vw - MAIN_MIN - effInsp);
    }
    maxW = Math.max(SIDEBAR_MIN, Math.floor(maxW));
    return { min: SIDEBAR_MIN, max: maxW };
  }

  function computeInspectorBounds(vw, layout, sidebarWidth) {
    const split = !isOverlayMode(vw, layout);
    const ratioCap = Math.floor(vw * INSPECTOR_MAX_VW_RATIO);
    let maxW = Math.min(INSPECTOR_MAX_ABS, ratioCap);
    if (split) {
      const effSidebar = Number.isFinite(sidebarWidth) ? sidebarWidth : SIDEBAR_DEFAULT;
      maxW = Math.min(maxW, vw - MAIN_MIN - effSidebar);
    } else {
      maxW = Math.min(maxW, vw - OVERLAY_MIN_MARGIN);
    }
    maxW = Math.max(INSPECTOR_MIN, Math.floor(maxW));
    return { min: INSPECTOR_MIN, max: maxW };
  }

  function clamp(value, min, max) {
    return Math.round(Math.max(min, Math.min(max, value)));
  }

  function resolveEffectiveWidths({ vw, layout, inspectorOpen, desiredSidebar, desiredInspector }) {
    const split = !isOverlayMode(vw, layout);
    let sbBounds = computeSidebarBounds(vw, false, layout, null);
    let effSidebar = desiredSidebar !== null ? clamp(desiredSidebar, sbBounds.min, sbBounds.max) : SIDEBAR_DEFAULT;

    let inspBounds = computeInspectorBounds(vw, layout, effSidebar);
    let effInspector = desiredInspector !== null
      ? clamp(desiredInspector, inspBounds.min, inspBounds.max)
      : defaultInspectorWidth(vw, layout);

    if (split && inspectorOpen) {
      const available = vw - MAIN_MIN;
      if (effSidebar + effInspector > available) {
        // Trim inspector first down to its minimum, then sidebar down to its minimum.
        const inspAfter = Math.max(INSPECTOR_MIN, Math.min(effInspector, available - effSidebar));
        effInspector = Math.round(inspAfter);
        if (effSidebar + effInspector > available) {
          effSidebar = Math.round(Math.max(SIDEBAR_MIN, Math.min(effSidebar, available - effInspector)));
        }
      }
      sbBounds = computeSidebarBounds(vw, true, layout, effInspector);
      inspBounds = computeInspectorBounds(vw, layout, effSidebar);
    }

    return {
      sidebar: effSidebar,
      inspector: effInspector,
      sidebarBounds: sbBounds,
      inspectorBounds: inspBounds,
      split,
    };
  }

  function initPaneResizers() {
    if (typeof document === "undefined" || typeof document.querySelector !== "function") return null;
    const shell = document.querySelector(".app-shell");
    const sidebar = typeof shell?.querySelector === "function" ? shell.querySelector(".app-sidebar") : null;
    const inspector = typeof shell?.querySelector === "function" ? shell.querySelector(".inspector-pane") : null;
    if (!shell || !sidebar || !inspector) return null;
    if (shell.dataset.paneResizerReady === "1") return window.__dcpPaneResizer || null;
    shell.dataset.paneResizerReady = "1";

    const rootStyle = document.documentElement.style;
    const state = {
      desiredSidebar: safeGetStorage(STORAGE_SIDEBAR),
      desiredInspector: safeGetStorage(STORAGE_INSPECTOR),
      activeDrag: null,
    };

    function createHandle(kind) {
      const isSidebar = kind === "sidebar";
      const el = document.createElement("div");
      el.className = isSidebar ? "pane-resizer pane-resizer-sidebar" : "pane-resizer pane-resizer-inspector";
      el.dataset.paneResizer = kind;
      el.setAttribute("role", "separator");
      el.setAttribute("tabindex", "0");
      el.setAttribute("aria-orientation", "vertical");
      el.setAttribute(
        "aria-label",
        isSidebar ? "调节左侧导航栏宽度" : "调节右侧任务详情宽度"
      );
      el.title = isSidebar
        ? "拖拽调节导航栏宽度（双击或按 Home 恢复默认）"
        : "拖拽调节任务详情宽度（双击或按 Home 恢复默认）";
      return el;
    }

    const sidebarHandle = createHandle("sidebar");
    const inspectorHandle = createHandle("inspector");
    sidebar.appendChild(sidebarHandle);
    inspector.appendChild(inspectorHandle);

    function currentEnv() {
      const vw = Math.max(0, window.innerWidth || document.documentElement.clientWidth || 0);
      const layout = document.body.dataset.layout || "list";
      const inspectorOpen = document.body.dataset.inspectorOpen === "1";
      return { vw, layout, inspectorOpen };
    }

    function applyWidths() {
      const { vw, layout, inspectorOpen } = currentEnv();
      const resolved = resolveEffectiveWidths({
        vw,
        layout,
        inspectorOpen,
        desiredSidebar: state.desiredSidebar,
        desiredInspector: state.desiredInspector,
      });

      if (vw < DESKTOP_MIN_VW) {
        rootStyle.removeProperty("--sidebar-w");
        rootStyle.removeProperty("--inspector-w");
      } else {
        if (state.desiredSidebar !== null) {
          rootStyle.setProperty("--sidebar-w", `${resolved.sidebar}px`);
        } else {
          rootStyle.removeProperty("--sidebar-w");
        }
        if (state.desiredInspector !== null) {
          rootStyle.setProperty("--inspector-w", `${resolved.inspector}px`);
        } else {
          rootStyle.removeProperty("--inspector-w");
        }
      }

      sidebarHandle.setAttribute("aria-valuemin", String(resolved.sidebarBounds.min));
      sidebarHandle.setAttribute("aria-valuemax", String(resolved.sidebarBounds.max));
      sidebarHandle.setAttribute("aria-valuenow", String(resolved.sidebar));

      inspectorHandle.setAttribute("aria-valuemin", String(resolved.inspectorBounds.min));
      inspectorHandle.setAttribute("aria-valuemax", String(resolved.inspectorBounds.max));
      inspectorHandle.setAttribute("aria-valuenow", String(resolved.inspector));
      return resolved;
    }

    function setWidth(kind, rawWidth, { persist = true } = {}) {
      const { vw, layout, inspectorOpen } = currentEnv();
      if (vw < DESKTOP_MIN_VW) return;
      if (kind === "sidebar") {
        const effInsp = state.desiredInspector !== null
          ? state.desiredInspector
          : defaultInspectorWidth(vw, layout);
        const bounds = computeSidebarBounds(vw, inspectorOpen, layout, effInsp);
        const clamped = clamp(rawWidth, bounds.min, bounds.max);
        state.desiredSidebar = clamped;
        if (persist) safeSetStorage(STORAGE_SIDEBAR, clamped);
      } else {
        const effSb = state.desiredSidebar !== null ? state.desiredSidebar : SIDEBAR_DEFAULT;
        const bounds = computeInspectorBounds(vw, layout, effSb);
        const clamped = clamp(rawWidth, bounds.min, bounds.max);
        state.desiredInspector = clamped;
        if (persist) safeSetStorage(STORAGE_INSPECTOR, clamped);
      }
      applyWidths();
    }

    function resetWidth(kind) {
      if (kind === "sidebar") {
        state.desiredSidebar = null;
        safeSetStorage(STORAGE_SIDEBAR, null);
      } else {
        state.desiredInspector = null;
        safeSetStorage(STORAGE_INSPECTOR, null);
      }
      applyWidths();
    }

    function stopDrag() {
      const drag = state.activeDrag;
      if (!drag) return;
      state.activeDrag = null;
      drag.handle.classList.remove("is-dragging");
      document.body.classList.remove("is-pane-resizing");
      try {
        if (drag.pointerId !== null && typeof drag.handle.releasePointerCapture === "function") {
          drag.handle.releasePointerCapture(drag.pointerId);
        }
      } catch (_) {
        /* ignore */
      }
      window.removeEventListener("pointermove", onPointerMove);
      window.removeEventListener("pointerup", onPointerUp);
      window.removeEventListener("pointercancel", onPointerUp);
      window.removeEventListener("blur", stopDrag);
    }

    function onPointerMove(ev) {
      const drag = state.activeDrag;
      if (!drag) return;
      if (drag.pointerId !== null && ev.pointerId !== undefined && ev.pointerId !== drag.pointerId) return;
      const dx = ev.clientX - drag.startX;
      const nextWidth = drag.kind === "sidebar" ? drag.startWidth + dx : drag.startWidth - dx;
      setWidth(drag.kind, nextWidth, { persist: true });
    }

    function onPointerUp(ev) {
      const drag = state.activeDrag;
      if (!drag) return;
      if (drag.pointerId !== null && ev.pointerId !== undefined && ev.pointerId !== drag.pointerId) return;
      stopDrag();
    }

    function bindHandle(handle, kind, paneEl) {
      handle.addEventListener("pointerdown", (ev) => {
        if (ev.pointerType === "mouse" && ev.button !== 0) return;
        const { vw, layout } = currentEnv();
        if (vw < DESKTOP_MIN_VW) return;
        ev.preventDefault();
        stopDrag();

        const rectWidth = paneEl.getBoundingClientRect ? paneEl.getBoundingClientRect().width : 0;
        const fallbackWidth = kind === "sidebar"
          ? (state.desiredSidebar ?? SIDEBAR_DEFAULT)
          : (state.desiredInspector ?? defaultInspectorWidth(vw, layout));
        const startWidth = rectWidth > 0 ? Math.round(rectWidth) : fallbackWidth;

        state.activeDrag = {
          kind,
          handle,
          startX: ev.clientX,
          startWidth,
          pointerId: ev.pointerId ?? null,
        };
        handle.classList.add("is-dragging");
        document.body.classList.add("is-pane-resizing");
        try {
          if (ev.pointerId !== undefined && typeof handle.setPointerCapture === "function") {
            handle.setPointerCapture(ev.pointerId);
          }
        } catch (_) {
          /* ignore */
        }
        window.addEventListener("pointermove", onPointerMove);
        window.addEventListener("pointerup", onPointerUp);
        window.addEventListener("pointercancel", onPointerUp);
        window.addEventListener("blur", stopDrag);
      });

      handle.addEventListener("dblclick", (ev) => {
        ev.preventDefault();
        resetWidth(kind);
      });

      handle.addEventListener("keydown", (ev) => {
        const { vw, layout, inspectorOpen } = currentEnv();
        if (vw < DESKTOP_MIN_VW) return;
        if (ev.key === "Home" || ev.key === "End") {
          ev.preventDefault();
          ev.stopPropagation();
          resetWidth(kind);
          return;
        }
        if (ev.key !== "ArrowLeft" && ev.key !== "ArrowRight") return;
        ev.preventDefault();
        ev.stopPropagation();
        const step = ev.shiftKey ? KEY_STEP_FAST : KEY_STEP;
        const resolved = resolveEffectiveWidths({
          vw,
          layout,
          inspectorOpen,
          desiredSidebar: state.desiredSidebar,
          desiredInspector: state.desiredInspector,
        });
        const current = kind === "sidebar" ? resolved.sidebar : resolved.inspector;
        let delta = 0;
        if (kind === "sidebar") {
          delta = ev.key === "ArrowRight" ? step : -step;
        } else {
          delta = ev.key === "ArrowLeft" ? step : -step;
        }
        setWidth(kind, current + delta, { persist: true });
      });
    }

    bindHandle(sidebarHandle, "sidebar", sidebar);
    bindHandle(inspectorHandle, "inspector", inspector);

    window.addEventListener("resize", () => applyWidths());
    if (typeof MutationObserver === "function") {
      const obs = new MutationObserver(() => applyWidths());
      obs.observe(document.body, {
        attributes: true,
        attributeFilter: ["data-layout", "data-inspector-open"],
      });
    }

    applyWidths();

    const api = {
      applyWidths,
      setWidth,
      resetWidth,
      getState: () => ({
        desiredSidebar: state.desiredSidebar,
        desiredInspector: state.desiredInspector,
      }),
      handles: { sidebar: sidebarHandle, inspector: inspectorHandle },
    };
    window.__dcpPaneResizer = api;
    return api;
  }

  if (typeof window !== "undefined") {
    window.__dcpPaneResizerCore = {
      DESKTOP_MIN_VW,
      SIDEBAR_MIN,
      SIDEBAR_MAX,
      SIDEBAR_DEFAULT,
      INSPECTOR_MIN,
      INSPECTOR_MAX_ABS,
      INSPECTOR_MAX_VW_RATIO,
      MAIN_MIN,
      isOverlayMode,
      computeSidebarBounds,
      computeInspectorBounds,
      resolveEffectiveWidths,
      initPaneResizers,
    };
  }

  if (typeof document !== "undefined") {
    if (document.readyState === "loading" && typeof document.addEventListener === "function") {
      document.addEventListener("DOMContentLoaded", initPaneResizers, { once: true });
    } else {
      initPaneResizers();
    }
  }
})();
