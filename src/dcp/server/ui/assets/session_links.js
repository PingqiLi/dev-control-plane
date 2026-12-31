// Only opt in on a desktop Mac. Keep the original, selectable text everywhere else.
(function (global) {
  "use strict";
  const nav = global.navigator;
  const mac = /^(MacIntel|MacArm|macOS)$/.test(nav?.userAgentData?.platform || nav?.platform) &&
    !(nav.maxTouchPoints > 1);
  const uuid = /^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/i;

  function create(harness, id, svg = false) {
    if (!mac || typeof id !== "string" || id.length !== 36 || !uuid.test(id)) return null;
    const kind = String(harness).toLowerCase();
    const codex = kind === "codex";
    if (!codex && kind !== "antigravity") return null;
    const prefix = codex ? "codex://threads/" : "dcp-session://antigravity/";
    const label = (codex ? "在本机 Codex 打开会话 " : "用 DCP Session Opener 在本机定位 Antigravity 会话 ") + id;
    const link = svg ? document.createElementNS("http://www.w3.org/2000/svg", "a") : document.createElement("a");
    link.setAttribute("href", prefix + id.toLowerCase());
    link.setAttribute("aria-label", label);
    link.setAttribute("class", "session-link");
    link.setAttribute("draggable", "false");
    if (svg) {
      const title = document.createElementNS(link.namespaceURI, "title");
      title.textContent = label;
      link.appendChild(title);
    } else {
      link.title = label;
    }
    return link;
  }

  function hydrate(root) {
    if (!mac) return;
    for (const el of root.querySelectorAll("[data-session-harness][data-session-id]")) {
      const link = create(el.dataset.sessionHarness, el.dataset.sessionId);
      if (!link) continue;
      link.append(...el.childNodes);
      el.replaceWith(link);
    }
  }
  global.DcpSessionLinks = { create, hydrate };
})(globalThis);
