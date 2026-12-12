// Geometry and presentation shared by the lazy SVG viewer and its layout worker.
(function (root) {
  "use strict";
  const key = (a, b) => JSON.stringify([a, b]);
  const clamp = (v, a, b) => Math.max(a, Math.min(b, v));

  // Same-source segments form a continuous fork. Cut a gap only where
  // unrelated tracks cross, never at a merge, port or shared bend.
  function wiring(edges) {
    const horizontal = [], vertical = [], breaks = new Map();
    for (const edge of edges) {
      const pts = edge.points;
      for (let i = 1; i < pts.length; i++) {
        const a = pts[i - 1], b = pts[i];
        const across = Math.abs(a.y - b.y) < .25;
        const start = across ? a.x : a.y, end = across ? b.x : b.y;
        if (Math.abs(end - start) < .25) continue;
        const seg = {edge, lo: Math.min(start, end), hi: Math.max(start, end), at: across ? a.y : a.x};
        (across ? horizontal : vertical).push(seg);
      }
    }
    // Scan only vertical tracks in the horizontal span. Leave elbows and ports intact.
    vertical.sort((a, b) => a.at - b.at);
    for (const h of horizontal) {
      let lo = 0, hi = vertical.length;
      while (lo < hi) {
        const mid = (lo + hi) >> 1;
        if (vertical[mid].at < h.lo + 11) lo = mid + 1;
        else hi = mid;
      }
      for (let i = lo; i < vertical.length && vertical[i].at <= h.hi - 11; i++) {
        const v = vertical[i];
        if (v.edge.from === h.edge.from || h.at < v.lo + 10 || h.at > v.hi - 10) continue;
        if (!breaks.has(h.edge)) breaks.set(h.edge, new Map());
        const byRow = breaks.get(h.edge);
        const row = h.at.toFixed(2);
        if (!byRow.has(row)) byRow.set(row, new Set());
        byRow.get(row).add(v.at);
      }
    }
    return breaks;
  }

  function gaps(cuts, a, b, dx, dy) {
    if (!cuts || Math.abs(a.y - b.y) > .25) return "";
    const xs = cuts.get((a.y - dy).toFixed(2));
    if (!xs) return "";
    const sign = Math.sign(b.x - a.x);
    const sorted = Array.from(xs, x => x + dx).filter(x => sign*(x-a.x)>3 && sign*(b.x-x)>3)
      .sort((u, v) => sign * (u - v));
    let path = "", last = null;
    for (const x of sorted) {
      if (last !== null && Math.abs(x-last) <= 7) continue;
      path += " L " + (x-sign*3.5) + " " + a.y + " M " + (x+sign*3.5) + " " + a.y;
      last = x;
    }
    return path;
  }

  function makeMarkers(svgEl, defs) {
    return ["default", "up", "down", "redundant"].map(kind => {
      const id = kind === "default" ? "dag-arrow" : "dag-arrow-" + kind;
      const m = svgEl("marker", {id, viewBox: "0 0 10 10", refX: 10, refY: 5,
        markerUnits: "userSpaceOnUse", markerWidth: 10, markerHeight: 10, orient: "auto"});
      m.appendChild(svgEl("path", {d: "M 0 0.7 L 9.6 5 L 0 9.3 L 2 5 Z", class: "dag-arrow-" + kind}));
      defs.appendChild(m);
      return m;
    });
  }

  function edgeLayer(frame, layer, svgEl, pathFor, state, records) {
    const {layout, x, y} = frame;
    const breaks = layout.breaks ??= wiring(layout.coreEdges);
    for (const edge of [...layout.redundantEdges, ...layout.coreEdges]) {
      const {from, to, redundant, points} = edge;
      const d = pathFor(points, layout.direction, x, y, edge.orthogonal, breaks.get(edge));
      if (!d) continue;
      const el = svgEl("path", {
        class: "dag-edge " + (redundant ? "dag-edge-redundant" + (state.showRedundant ? "" : " hidden") : "dag-edge-core"),
        d, "marker-end": redundant ? "url(#dag-arrow-redundant)" : "url(#dag-arrow)",
        "data-from": from, "data-to": to,
      });
      layer.appendChild(el);
      const xs = points.map(p => p.x + x), ys = points.map(p => p.y + y);
      const bounds = {x1: Math.min(...xs), x2: Math.max(...xs), y1: Math.min(...ys), y2: Math.max(...ys)};
      const rec = {from, to, redundant, el, bounds, key: key(from, to)};
      records.push(rec);
    }
  }

  function paintEdges(state, anc, filter) {
    const {world, model, searchTargetId} = state;
    for (const rec of world.edgeEls) {
      const {from, to, el, redundant} = rec;
      const up = anc?.upEdges.has(rec.key), down = anc?.downEdges.has(rec.key);
      const search = searchTargetId && (from === searchTargetId || to === searchTargetId);
      const match = !filter || (state.matchedIds.has(from) && state.matchedIds.has(to));
      const dim = !search && !up && !down && (!!anc || !match);
      const active = !dim && !anc && !redundant && [from, to].some(id => model.rawNodeById.get(id)?.bucket === "active");
      const direct = (up || down) && (from === anc.focus || to === anc.focus);
      const tone = up ? "up" : down || active ? "down" : redundant ? "redundant" : "";
      const hidden = redundant && !state.showRedundant;
      const style = [tone, active, dim, direct, hidden].join("/");
      if (rec.style === style) continue;
      rec.style = style;
      el.classList.toggle("is-upstream", !!up);
      el.classList.toggle("is-downstream", !!down);
      el.classList.toggle("is-active-touch", !!active);
      el.classList.toggle("is-direct", !!direct);
      el.classList.toggle("is-dimmed", dim);
      el.classList.toggle("hidden", hidden);
      el.setAttribute("marker-end", "url(#dag-arrow" + (tone ? "-" + tone : "") + ")");
    }
  }

  function camera(world, vis, selected) {
    const frames = world.compFrames;
    const weight = n => n.id === selected ? 1000 : n.bucket === "escalated" || n.patrolTip ? 10 :
      n.bucket === "active" ? 8 : n.rework || n.highlighted ? 6 : n.bucket === "ready" ? 2 : 1;
    let best = null, score = -1;
    for (const frame of frames) {
      for (const n of frame.comp.nodes) {
        const value = weight(n);
        if (value > score) { best = n; score = value; }
      }
    }
    const first = frames[0];
    const scale = clamp((vis.width - 48) / first.w, .76, 1);
    const width = vis.width / scale, height = Math.max(120, vis.height - 52) / scale;
    const target = world.nodeRects.get(best?.id);
    if (!target || (world.width < width && world.height < height)) {
      return {scale, tx: (vis.width-world.width*scale)/2, ty: 12-world.compFrames[0].y*scale};
    }
    // Select a dense window containing the anchor. Bias toward the first ranks
    // when there is no active work, and leave breathing room above the legend.
    let result, highest = -Infinity;
    const cx = target.x + target.w / 2, cy = target.y + target.h / 2;
    for (const fx of [.5, .34, .66]) for (const fy of [.38, .55, .22]) {
      const x = clamp(cx - width*fx, 0, Math.max(0, world.width-width));
      const y = clamp(cy - height*fy, 0, Math.max(0, world.height-height));
      let gain = 0;
      for (const frame of frames) for (const n of frame.comp.nodes) {
        const r = world.nodeRects.get(n.id);
        if (r.x >= x+8 && r.x+r.w <= x+width-8 && r.y >= y+8 && r.y+r.h <= y+height-8)
          gain += 1 + weight(n);
      }
      if (gain > highest) {
        highest = gain;
        result = {scale, tx: world.width < width ? (vis.width-world.width*scale)/2 : -x*scale,
          ty: -y*scale};
      }
    }
    return result;
  }

  // Keep immediate neighbours within the remaining pane when they fit together.
  function revealNeighbours(state, id, vis) {
    const {world, scale} = state;
    const current = world?.nodeRects.get(id);
    if (!current) return;
    const rects = [current];
    for (const e of world.edgeEls) {
      if (e.redundant || (e.from !== id && e.to !== id)) continue;
      const other = world.nodeRects.get(e.from === id ? e.to : e.from);
      if (other) rects.push(other);
    }
    const offset = (axis, size, limit) => {
      const lo = Math.min(...rects.map(r => r[axis])) * scale;
      const hi = Math.max(...rects.map(r => r[axis]+r[size])) * scale;
      if (hi-lo > limit-48) return limit/2 - (current[axis]+current[size]/2)*scale;
      return clamp(limit/2 - (current[axis]+current[size]/2)*scale, 24-lo, limit-24-hi);
    };
    state.tx = offset("x", "w", vis.width);
    state.ty = offset("y", "h", Math.max(160, vis.height-60));
  }

  function level(scale) {
    return scale >= .85 ? "full" : scale >= .55 ? "compact" : scale >= .35 ? "id" : "overview";
  }

  function zoom(wrap, world, scale) {
    const detail = level(scale);
    if (wrap.dataset.detail !== detail) wrap.dataset.detail = detail;
    if (!world?.markers || world.markerScale === scale) return;
    world.markerScale = scale;
    // SVG markers are in user space, not multiples of the line weight.
    // At extreme zoom-out cap their size to avoid obscuring short ports.
    const size = Math.min(25, (scale < .55 ? 8 : 10) / scale);
    for (const m of world.markers) {
      m.setAttribute("markerWidth", size);
      m.setAttribute("markerHeight", size);
    }
  }

  // Longest path on the scoped, reduced graph. No duration estimates are implied.
  // Preserve all ties. Cyclic components are displayed separately by the controller.
  function criticalIndex(model) {
    const before = new Map(), after = new Map();
    for (const {nodeIds, coreEdges, hasCycle} of model.components) {
      if (hasCycle) continue;
      const incoming = new Map(), outgoing = new Map();
      for (const id of nodeIds) { incoming.set(id, []); outgoing.set(id, []); }
      for (const e of coreEdges) {
        incoming.get(e.to).push(e.from);
        outgoing.get(e.from).push(e.to);
      }
      const order = nodeIds.filter(id => !incoming.get(id).length);
      const degree = new Map(nodeIds.map(id => [id, incoming.get(id).length]));
      for (let i = 0; i < order.length; i++) for (const next of outgoing.get(order[i])) {
        degree.set(next, degree.get(next)-1);
        if (!degree.get(next)) order.push(next);
      }
      function longest(ids, adjacent, result) {
        const cost = new Map();
        for (const id of ids) {
          const choices = adjacent.get(id);
          let max = 0;
          for (const p of choices) max = Math.max(max, cost.get(p));
          result.set(id, choices.filter(p => cost.get(p) === max));
          cost.set(id, max + 1);
        }
      }
      longest(order, incoming, before);
      longest(order.reverse(), outgoing, after);
    }
    return {before, after};
  }

  function trace(model, focus, mode, redundant) {
    const upNodes = new Set(), downNodes = new Set(), upEdges = new Set(), downEdges = new Set();
    const critical = mode === "critical" ? (model.criticalIndex ??= criticalIndex(model)) : null;
    function walk(map, nodes, edges, up) {
      const queue = [focus];
      for (let i = 0; i < queue.length; i++) {
        const id = queue[i];
        for (const next of map.get(id) || []) {
          const edge = up ? key(next, id) : key(id, next);
          if (mode === "direct" && !redundant && model.hiddenLinks.has(edge)) continue;
          edges.add(edge);
          if (next === focus || nodes.has(next)) continue;
          nodes.add(next);
          if (mode !== "direct") queue.push(next);
        }
      }
    }
    if (mode === "direct" && !redundant && !model.hiddenLinks) {
      model.hiddenLinks = new Set(model.components.flatMap(c => c.redundantEdges.map(e => key(e.from,e.to))));
    }
    walk(critical?.before || model.scopeIn, upNodes, upEdges, true);
    walk(critical?.after || model.scopeOut, downNodes, downEdges, false);
    return {focus, upNodes, downNodes, upEdges, downEdges};
  }

  function traceControls(toolbar, state, sync) {
    const group = document.createElement("div");
    group.className = "dag-seg-group dag-trace";
    group.setAttribute("role", "group");
    group.setAttribute("aria-label", "选中任务后追踪依赖范围");
    const options = [
      ["direct", "直接依赖", "仅标出相邻的前置和下游任务"],
      ["all", "完整链路", "追踪选中任务的所有上下游依赖"],
      ["critical", "关键路径", "按依赖层数标出经过选中任务的最长路径，包含并列路径，不估算工期"],
    ];
    for (const [mode, name, note] of options) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "dag-seg-btn";
      button.dataset.trace = mode;
      button.textContent = name;
      button.title = note;
      button.setAttribute("aria-label", name + "，" + note);
      button.classList.toggle("is-active", mode === state.trace);
      button.setAttribute("aria-pressed", String(mode === state.trace));
      button.addEventListener("click", () => {
        state.trace = mode;
        for (const b of group.children) {
          b.classList.toggle("is-active", b === button);
          b.setAttribute("aria-pressed", String(b === button));
        }
        sync();
      });
      group.appendChild(button);
    }
    toolbar.appendChild(group);
  }

  // Cache geometry, never live status or labels. Each controller owns its worker
  // and cache so a late reply cannot update a different scope or project.
  function planner(source, compute) {
    const cache = new Map();
    let cancel = null, cachedNodes = 0;
    function remember(k, value) {
      cache.set(k, value);
      cachedNodes += value.nodePositions.size;
      while (cache.size > 1 && (cache.size > 256 || cachedNodes > 3000)) {
        const first = cache.keys().next().value;
        cachedNodes -= cache.get(first).nodePositions.size;
        cache.delete(first);
      }
    }
    function plan(comps, direction, compact, done) {
      cancel?.();
      const keys = comps.map(c => JSON.stringify([direction, compact,
        c.nodes.map(n => [n.id, n.prioNum, n.bucket === "parked"]), c.coreEdges, c.redundantEdges]));
      const layouts = keys.map(k => {
        const hit = cache.get(k);
        if (hit) { cache.delete(k); cache.set(k, hit); }
        return hit;
      });
      const missing = [];
      comps.forEach((comp, i) => {
        if (layouts[i]) return;
        const {nodeIds, nodes, coreEdges, redundantEdges, id} = comp;
        missing.push({i, input: {id, nodeIds, coreEdges, redundantEdges,
          nodes: nodes.map(({id, bucket, prioNum}) => ({id, bucket, prioNum}))}});
      });
      let worker, timer, stopped = false;
      function stop() {
        stopped = true;
        if (timer) clearTimeout(timer);
        worker?.terminate();
        cancel = null;
      }
      function finish(results) {
        if (stopped) return;
        stop();
        missing.forEach(({i, input}, j) => {
          const result = results?.[j];
          const layout = result?.nodePositions instanceof Map && result.nodePositions.size === input.nodes.length &&
            result.direction === direction && Array.isArray(result.coreEdges) && Array.isArray(result.redundantEdges)
            ? result : compute(input, direction, compact);
          remember(keys[i], layout);
          layouts[i] = layout;
        });
        done(layouts);
      }
      if (source && typeof Worker === "function" && missing.reduce((n, c) => n + c.input.nodes.length, 0) >= 80) {
        try {
          worker = new Worker(source, {name: "TaskBoard layout"});
          cancel = stop;
          worker.onmessage = e => finish(e.data);
          worker.onerror = worker.onmessageerror = event => { event.preventDefault?.(); finish(); };
          timer = setTimeout(() => finish(), 12000);
          worker.postMessage({comps: missing.map(m => m.input), direction, compact});
          return;
        } catch (_) { /* Unsupported worker or restricted origin: use the same code locally. */ }
      }
      finish();
    }
    return plan;
  }

  function arrange(comps, layouts, direction, vis) {
    const frames = [];
    const vertical = direction === "TB";
    const pad = 32, gap = 32;
    const limit = Math.max(650, Math.round((vertical ? vis.width : vis.height) / .82));
    let cross = pad, main = pad, depth = 0;
    for (let i = 0; i < comps.length; i++) {
      const comp = comps[i], layout = layouts[i];
      const w = layout.width, h = layout.height;
      const span = vertical ? w : h;
      if (cross > pad && cross + span > limit) {
        cross = pad;
        main += depth + gap;
        depth = 0;
      }
      frames.push({comp, layout, x: vertical ? cross : main, y: vertical ? main : cross, w, h});
      cross += span + gap;
      depth = Math.max(depth, vertical ? h : w);
    }
    return frames;
  }

  // Keep keyboard and selection anchors in the DOM. Materialize card contents
  // only inside the viewport plus a pan margin; offscreen cards retain their IDs.
  function crop(state, vis, draw, timers) {
    const w = state.world;
    if (!w || w.nodeRects.size < 120) return false;
    const {tx, ty, scale} = state;
    const x = (-tx-140)/scale, y = (-ty-120)/scale;
    const right = (vis.width-tx+140)/scale, bottom = (vis.height-ty+120)/scale;
    let changed = false;
    for (const [id, r] of w.nodeRects) {
      const g = w.nodeEls.get(id);
      const show = id === state.selectedId || id === state.tabStop || id === state.searchTargetId ||
        (r.x+r.w >= x && r.x <= right && r.y+r.h >= y && r.y <= bottom);
      const culled = g.getAttribute("data-culled") === "1";
      if (show && culled) {
        g.removeAttribute("data-culled");
        draw(state.model.rawNodeById.get(id), r, state.model, g);
        changed = true;
      } else if (!show && !culled) {
        g.setAttribute("data-culled", "1");
        g.textContent = "";
        timers.delete(id);
      }
    }
    for (const rec of w.edgeEls) {
      const b = rec.bounds;
      const hidden = b.x2 < x || b.x1 > right || b.y2 < y || b.y1 > bottom;
      if (rec.culled !== hidden) {
        rec.el.classList.toggle("is-culled", hidden);
        rec.culled = hidden;
      }
    }
    return changed;
  }

  root.DcpDagView = {wiring, gaps, makeMarkers, edgeLayer, paintEdges, camera, revealNeighbours, level, zoom,
    trace, traceControls, planner, arrange, crop};
  if (typeof module === "object" && module.exports) module.exports = root.DcpDagView;
})(globalThis);
