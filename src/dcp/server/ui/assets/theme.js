// Runs synchronously before the first stylesheet, while the body is still absent.
(function () {
  "use strict";
  const root = document.documentElement;
  let theme = "system";
  try {
    const saved = localStorage.getItem("dcp_ui_theme");
    if (saved === "light" || saved === "dark") theme = saved;
  } catch (_) {} // Storage may be disabled.
  root.dataset.theme = theme;
  root.dataset.systemScheme = window.matchMedia?.("(prefers-color-scheme: dark)")?.matches ? "dark" : "light";
})();
