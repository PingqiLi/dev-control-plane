/* DCP TaskBoard Interactive DAG Engine & Pure SVG Renderer (Zero external deps, Strict CSP) */
(function (global) {
  "use strict";

  const SVG_NS = "http://www.w3.org/2000/svg";
  const NODE_W = 246;
  const NODE_H = 100;
  const COMP_PAD_X = 28;
  const COMP_PAD_TOP = 50;
  const COMP_PAD_BOTTOM = 26;
  const COMP_GAP = 42;
  const WORLD_PAD = 32;
  const DRAG_THRESHOLD_PX = 5;
  const MIN_SCALE = 0.2;
  const MAX_SCALE = 2.0;
  const WHEEL_LINE_PX = 18;
  const WHEEL_PAGE_PX = 240;
  const PINCH_ZOOM_SENSITIVITY = 0.0075;
  const PINCH_MAX_STEP_PX = 24;
  const PAN_KEEP_MARGIN_PX = 120;

  function normalizeWheelDeltas(ev) {
    const mode = Number(ev && ev.deltaMode) || 0;
    const mult = mode === 1 ? WHEEL_LINE_PX : (mode === 2 ? WHEEL_PAGE_PX : 1);
    let dx = (Number(ev && ev.deltaX) || 0) * mult;
    let dy = (Number(ev && ev.deltaY) || 0) * mult;
    if (!Number.isFinite(dx)) dx = 0;
    if (!Number.isFinite(dy)) dy = 0;
    return { dx, dy };
  }

  function computeWheelAction(ev, currentScale) {
    const { dx, dy } = normalizeWheelDeltas(ev);
    const isZoom = !!(ev && (ev.ctrlKey || ev.metaKey));
    if (isZoom) {
      if (dy === 0) return { kind: "noop" };
      const clampedDy = Math.max(-PINCH_MAX_STEP_PX, Math.min(PINCH_MAX_STEP_PX, dy));
      const factor = Math.exp(-clampedDy * PINCH_ZOOM_SENSITIVITY);
      const base = Number.isFinite(currentScale) && currentScale > 0 ? currentScale : 1;
      const nextScale = Math.max(Math.min(MIN_SCALE, base), Math.min(MAX_SCALE, base * factor));
      return { kind: "zoom", factor, nextScale };
    }
    let panDx = -dx;
    let panDy = -dy;
    if (ev && ev.shiftKey && dx === 0 && dy !== 0) {
      panDx = -dy;
      panDy = 0;
    }
    if (panDx === 0 && panDy === 0) return { kind: "noop" };
    return { kind: "pan", dx: panDx, dy: panDy };
  }

  function clampPanOffset(tx, ty, scale, worldW, worldH, visW, visH) {
    if (!(worldW > 0) || !(worldH > 0) || !(visW > 0) || !(visH > 0) || !(scale > 0)) {
      return { tx, ty };
    }
    const scaledW = worldW * scale;
    const scaledH = worldH * scale;
    const keepX = Math.min(PAN_KEEP_MARGIN_PX, scaledW * 0.5, visW * 0.5);
    const keepY = Math.min(PAN_KEEP_MARGIN_PX, scaledH * 0.5, visH * 0.5);
    const minTx = keepX - scaledW;
    const maxTx = visW - keepX;
    const minTy = keepY - scaledH;
    const maxTy = visH - keepY;
    return {
      tx: Math.max(minTx, Math.min(maxTx, tx)),
      ty: Math.max(minTy, Math.min(maxTy, ty)),
    };
  }

  const STATE_URGENCY = {
    escalated: 0,
    active: 1,
    reviewing: 2,
    evidence_wait: 3,
    manual_acceptance: 4,
    review_queued: 5,
    awaiting_unknown: 6,
    ready: 7,
    blocked: 8,
    pending: 9,
    parked: 10,
    done: 11,
  };

  function svgEl(tag, attrs) {
    const el = document.createElementNS(SVG_NS, tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (v !== undefined && v !== null) el.setAttribute(k, String(v));
      }
    }
    return el;
  }

  const { formatElapsedShort, formatStartClock, buildElapsedTooltip } = global.DcpTime;

  function cmpTask(a, b) {
    const pa = Number.isFinite(a.prioNum) ? a.prioNum : 100;
    const pb = Number.isFinite(b.prioNum) ? b.prioNum : 100;
    if (pa !== pb) return pa - pb;
    return a.id < b.id ? -1 : (a.id > b.id ? 1 : 0);
  }

  function cmpIsolated(a, b) {
    const ua = STATE_URGENCY[a.bucket] ?? 8;
    const ub = STATE_URGENCY[b.bucket] ?? 8;
    if (ua !== ub) return ua - ub;
    return cmpTask(a, b);
  }

  function charVisualWidth(ch, basePx, isMono) {
    const code = ch.codePointAt(0) || 0;
    if (code >= 0x2e80 && code <= 0x9fff) return basePx * 1.07;
    if (code >= 0xf900 && code <= 0xfaff) return basePx * 1.07;
    if (code >= 0xff00 && code <= 0xffef) return basePx * 1.05;
    if (code >= 0x3000 && code <= 0x30ff) return basePx * 1.05;
    if (isMono) {
      if (ch === " ") return basePx * 0.56;
      return basePx * 0.66;
    }
    if (ch === " ") return basePx * 0.32;
    if ("ilI1.,:;'|![]()".includes(ch)) return basePx * 0.36;
    if ("mwMW@#%&".includes(ch)) return basePx * 0.86;
    if (code >= 65 && code <= 90) return basePx * 0.68;
    return basePx * 0.58;
  }

  function estimateTextWidth(str, basePx, isMono) {
    let w = 0;
    for (const ch of str) w += charVisualWidth(ch, basePx, isMono);
    return w;
  }

  function truncateToWidth(text, maxPx, basePx, isMono) {
    const s = String(text || "").trim();
    if (!s) return "";
    if (maxPx <= basePx) return "…";
    if (estimateTextWidth(s, basePx, isMono) <= maxPx) return s;
    const ellipsisW = basePx * (isMono ? 0.8 : 0.9);
    let out = "";
    let acc = 0;
    for (const ch of s) {
      const cw = charVisualWidth(ch, basePx, isMono);
      if (acc + cw + ellipsisW > maxPx) break;
      out += ch;
      acc += cw;
    }
    return (out.trimEnd() || s.slice(0, 1)) + "…";
  }

  function wrapLines(text, maxPx, basePx, maxLines) {
    const raw = String(text || "").replace(/\s+/g, " ").trim();
    if (!raw) return [""];
    const lines = [];
    let cur = "";
    let curW = 0;
    const chars = Array.from(raw);
    let idx = 0;
    while (idx < chars.length) {
      const ch = chars[idx];
      const cw = charVisualWidth(ch, basePx);
      if (cur && curW + cw > maxPx) {
        if (lines.length === maxLines - 1) {
          const rest = cur + chars.slice(idx).join("");
          lines.push(truncateToWidth(rest, maxPx, basePx));
          return lines;
        }
        // Prefer breaking at last natural boundary inside the tail
        let breakAt = -1;
        for (let k = cur.length - 1; k >= Math.max(1, cur.length - 14); k -= 1) {
          const c2 = cur[k];
          if (c2 === " " || c2 === "/" || c2 === "-" || c2 === "_" || c2 === "." || c2 === "、" || c2 === "，" || c2 === "：") {
            breakAt = k + (c2 === " " ? 0 : 1);
            break;
          }
        }
        if (breakAt > 0 && breakAt < cur.length) {
          const head = cur.slice(0, breakAt).trimEnd();
          const tail = cur.slice(breakAt).trimStart();
          lines.push(head);
          cur = tail;
          curW = estimateTextWidth(cur, basePx);
          continue;
        }
        lines.push(cur.trimEnd());
        cur = ch === " " ? "" : ch;
        curW = ch === " " ? 0 : cw;
        idx += 1;
        continue;
      }
      if (!cur && ch === " ") {
        idx += 1;
        continue;
      }
      cur += ch;
      curW += cw;
      idx += 1;
    }
    if (cur) lines.push(cur.trimEnd());
    return lines.slice(0, maxLines);
  }

  function parseDependsAttr(raw) {
    if (!raw) return [];
    try {
      const parsed = JSON.parse(raw);
      if (!Array.isArray(parsed)) return [];
      const out = [];
      const seen = new Set();
      for (const item of parsed) {
        const s = String(item || "").trim();
        if (s && !seen.has(s)) {
          seen.add(s);
          out.push(s);
        }
      }
      return out;
    } catch (_) {
      return [];
    }
  }

  function isTerminalNode(node) {
    if (!node) return false;
    return node.isTerminal ?? (node.state === "done" || node.state === "cancelled");
  }

  function isDoneNode(node) {
    if (!node) return false;
    return (node.bucket || node.state) === "done";
  }

  function extractNodesFromCards(cards) {
    const nodes = [];
    for (const card of cards) {
      const id = (card.dataset.taskId || "").trim();
      const state = (card.dataset.state || "").trim();
      const bucket = (card.dataset.statusBucket || state || "pending").trim();
      if (!id || bucket === "cancelled") continue;
      const prioNum = Number(card.dataset.prioNum);
      const rawClaimedAt = Number(card.dataset.claimedAt);
      nodes.push({
        id,
        idText: (card.dataset.idText || id).trim(),
        aliases: (card.dataset.aliases || "").trim(),
        search: (card.dataset.search || "").trim(),
        title: (card.dataset.title || id).trim(),
        state,
        bucket,
        isTerminal: card.dataset.isTerminal === undefined
          ? isTerminalNode({ state }) : card.dataset.isTerminal === "1",
        bucketLabel: (card.dataset.bucketLabel || state || "").trim(),
        prio: (card.dataset.prio || "P2").trim(),
        prioCls: (card.dataset.prioCls || "prio-p2").trim(),
        prioNum: Number.isFinite(prioNum) ? prioNum : 100,
        scope: (card.dataset.scope || "other").trim(),
        owner: (card.dataset.owner || "").trim(),
        harness: (card.dataset.activeHarness || "").trim(),
        assignee: (card.dataset.assignee || "").trim(),
        leaseExpired: card.dataset.leaseExpired === "1",
        claimedAt: Number.isFinite(rawClaimedAt) && rawClaimedAt > 0 ? rawClaimedAt : null,
        elapsed: (card.dataset.elapsed || "").trim(),
        elapsedApprox: card.dataset.elapsedApprox === "1",
        readyNext: card.dataset.readyNext === "1",
        blockedReason: (card.dataset.blockedReason || "").trim(),
        escReason: (card.dataset.escReason || "").trim(),
        escKind: (card.dataset.escalatedKind || "").trim(),
        rework: card.dataset.isRework === undefined
          ? card.dataset.rework === "1" && ["ready", "claimed", "verifying", "escalated"].includes(state)
          : card.dataset.isRework === "1",
        env: (card.dataset.env || "").trim(),
        dependsOn: parseDependsAttr(card.dataset.depends),
        highlighted: card.dataset.dagHighlight === "1",
        highlightLabel: (card.dataset.dagHighlightLabel || "").trim(),
        patrolTip: (card.dataset.patrolTip || "").trim(),
        prelandStatus: (card.dataset.prelandStatus || "").trim(),
        prelandLabel: (card.dataset.prelandLabel || "").trim(),
        prelandTip: (card.dataset.prelandTip || "").trim(),
      });
    }
    return nodes;
  }

  // Tarjan SCC on directed graph (nodeIds[], outMap: Map<id, id[]>)
  function findStronglyConnectedComponents(nodeIds, outMap) {
    let index = 0;
    const indices = new Map();
    const lowlink = new Map();
    const stack = [];
    const onStack = new Set();
    const sccs = [];

    function strongConnect(v) {
      indices.set(v, index);
      lowlink.set(v, index);
      index += 1;
      stack.push(v);
      onStack.add(v);

      const neighbors = outMap.get(v) || [];
      for (const w of neighbors) {
        if (!indices.has(w)) {
          strongConnect(w);
          lowlink.set(v, Math.min(lowlink.get(v), lowlink.get(w)));
        } else if (onStack.has(w)) {
          lowlink.set(v, Math.min(lowlink.get(v), indices.get(w)));
        }
      }

      if (lowlink.get(v) === indices.get(v)) {
        const comp = [];
        while (true) {
          const w = stack.pop();
          onStack.delete(w);
          comp.push(w);
          if (w === v) break;
        }
        sccs.push(comp);
      }
    }

    for (const id of nodeIds) {
      if (!indices.has(id)) strongConnect(id);
    }
    return sccs;
  }

  /**
   * Scope-first graph model builder:
   * 1. Select scope nodes (open / open_deps [1-hop done prereqs] / all, excluding cancelled).
   * 2. Take induced raw edges (prereq u -> dependent v) strictly within scope.
   * 3. Decompose weakly connected components (size >= 2 => DAG swim-block, size == 1 => isolated tray).
   * 4. Detect cycles per component via Tarjan SCC (never silently drop edges).
   * 5. Run transitive reduction per acyclic component AFTER scoping so hidden done nodes never drop true edges.
   */
  function computeGraphModel(allNodes, options) {
    const opts = options || {};
    const scopeMode = opts.scopeMode === "open_deps" || opts.scopeMode === "all" ? opts.scopeMode : "open";
    const viewFilter = opts.viewFilter === "goal" ? "goal" : "tasks";

    const rawNodeById = new Map();
    for (const n of allNodes) {
      if (n && n.id && (n.bucket || n.state) !== "cancelled") {
        rawNodeById.set(n.id, n);
      }
    }

    // Immutable normalized raw adjacency across all board nodes
    const rawDepsById = new Map();
    const rawBlocksById = new Map();
    for (const id of rawNodeById.keys()) {
      rawDepsById.set(id, []);
      rawBlocksById.set(id, []);
    }
    for (const [id, n] of rawNodeById.entries()) {
      const seen = new Set();
      const valid = [];
      for (const dep of n.dependsOn || []) {
        if (dep && dep !== id && rawNodeById.has(dep) && !seen.has(dep)) {
          seen.add(dep);
          valid.push(dep);
          rawBlocksById.get(dep).push(id);
        }
      }
      rawDepsById.set(id, valid);
    }

    const doneDepCountById = new Map();
    const unmetDepCountById = new Map();
    for (const [id, deps] of rawDepsById.entries()) {
      let doneC = 0;
      let unmetC = 0;
      for (const d of deps) {
        if (isDoneNode(rawNodeById.get(d))) doneC += 1;
        else unmetC += 1;
      }
      doneDepCountById.set(id, doneC);
      unmetDepCountById.set(id, unmetC);
    }

    // Step 1: Determine scope node set
    const pool = [];
    for (const n of rawNodeById.values()) {
      if (viewFilter === "goal" && n.scope !== "goal") continue;
      pool.push(n);
    }

    const scopeSet = new Set();
    if (scopeMode === "all") {
      for (const n of pool) scopeSet.add(n.id);
    } else {
      const openSeeds = pool.filter((n) => !isTerminalNode(n));
      for (const n of openSeeds) scopeSet.add(n.id);
      if (scopeMode === "open_deps") {
        // Strictly 1-hop upstream done prerequisites from open seeds
        for (const seed of openSeeds) {
          for (const depId of rawDepsById.get(seed.id) || []) {
            const depNode = rawNodeById.get(depId);
            if (depNode && isDoneNode(depNode)) {
              scopeSet.add(depId);
            }
          }
        }
      }
    }

    // Step 2: Induced raw edges within scope (prereq u -> dependent v)
    const scopeEdges = [];
    const scopeOut = new Map();
    const scopeIn = new Map();
    const undirAdj = new Map();
    for (const id of scopeSet) {
      scopeOut.set(id, []);
      scopeIn.set(id, []);
      undirAdj.set(id, []);
    }
    for (const v of scopeSet) {
      for (const u of rawDepsById.get(v) || []) {
        if (u !== v && scopeSet.has(u)) {
          scopeEdges.push({ from: u, to: v });
          scopeOut.get(u).push(v);
          scopeIn.get(v).push(u);
          undirAdj.get(u).push(v);
          undirAdj.get(v).push(u);
        }
      }
    }

    // Step 3: Weakly connected components
    const visited = new Set();
    const isolatedNodes = [];
    const components = [];
    const sortedScopeIds = Array.from(scopeSet).sort((a, b) => cmpTask(rawNodeById.get(a), rawNodeById.get(b)));

    for (const startId of sortedScopeIds) {
      if (visited.has(startId)) continue;
      const queue = [startId];
      visited.add(startId);
      const compIds = [];
      let head = 0;
      while (head < queue.length) {
        const cur = queue[head++];
        compIds.push(cur);
        for (const nb of undirAdj.get(cur) || []) {
          if (!visited.has(nb)) {
            visited.add(nb);
            queue.push(nb);
          }
        }
      }
      if (compIds.length === 1) {
        isolatedNodes.push(rawNodeById.get(compIds[0]));
        continue;
      }

      compIds.sort((a, b) => cmpTask(rawNodeById.get(a), rawNodeById.get(b)));
      const compSet = new Set(compIds);
      const compOut = new Map();
      const compIn = new Map();
      for (const id of compIds) {
        compOut.set(id, []);
        compIn.set(id, []);
      }
      const compEdges = [];
      for (const e of scopeEdges) {
        if (compSet.has(e.from) && compSet.has(e.to)) {
          compEdges.push(e);
          compOut.get(e.from).push(e.to);
          compIn.get(e.to).push(e.from);
        }
      }
      for (const id of compIds) {
        compOut.get(id).sort((a, b) => cmpTask(rawNodeById.get(a), rawNodeById.get(b)));
        compIn.get(id).sort((a, b) => cmpTask(rawNodeById.get(a), rawNodeById.get(b)));
      }

      // Step 4: Tarjan SCC cycle detection
      const sccs = findStronglyConnectedComponents(compIds, compOut);
      const cycleNodeIds = new Set();
      for (const scc of sccs) {
        if (scc.length > 1) {
          for (const cid of scc) cycleNodeIds.add(cid);
        }
      }
      const hasCycle = cycleNodeIds.size > 0;

      // Step 5: Transitive reduction on acyclic components
      let coreEdges = compEdges;
      let redundantEdges = [];
      if (!hasCycle) {
        const inDeg = new Map();
        const readyQ = [];
        for (const id of compIds) {
          const deg = compIn.get(id).length;
          inDeg.set(id, deg);
          if (deg === 0) readyQ.push(id);
        }
        readyQ.sort((a, b) => cmpTask(rawNodeById.get(a), rawNodeById.get(b)));
        const topo = [];
        while (readyQ.length > 0) {
          const u = readyQ.shift();
          topo.push(u);
          for (const v of compOut.get(u)) {
            const nextDeg = inDeg.get(v) - 1;
            inDeg.set(v, nextDeg);
            if (nextDeg === 0) {
              readyQ.push(v);
              readyQ.sort((a, b) => cmpTask(rawNodeById.get(a), rawNodeById.get(b)));
            }
          }
        }
        const reach = new Map();
        for (let i = topo.length - 1; i >= 0; i -= 1) {
          const u = topo[i];
          const rset = new Set();
          for (const v of compOut.get(u)) {
            rset.add(v);
            const rv = reach.get(v);
            if (rv) {
              for (const x of rv) rset.add(x);
            }
          }
          reach.set(u, rset);
        }
        coreEdges = [];
        redundantEdges = [];
        for (const e of compEdges) {
          let isRedundant = false;
          for (const w of compOut.get(e.from)) {
            if (w !== e.to && reach.get(w)?.has(e.to)) {
              isRedundant = true;
              break;
            }
          }
          if (isRedundant) redundantEdges.push(e);
          else coreEdges.push(e);
        }
      }

      const compNodes = compIds.map((id) => rawNodeById.get(id));
      let activeCount = 0;
      let escalatedCount = 0;
      let readyCount = 0;
      let doneCount = 0;
      let minPrio = 9999;
      for (const n of compNodes) {
        if (n.bucket === "active") activeCount += 1;
        if (n.bucket === "escalated") escalatedCount += 1;
        if (n.bucket === "ready") readyCount += 1;
        if (isDoneNode(n)) doneCount += 1;
        if (n.prioNum < minPrio) minPrio = n.prioNum;
      }

      components.push({
        nodes: compNodes,
        nodeIds: compIds,
        rawEdges: compEdges,
        coreEdges,
        redundantEdges,
        hasCycle,
        cycleNodeIds,
        cycleEdges: hasCycle ? compEdges.filter((e) => cycleNodeIds.has(e.from) && cycleNodeIds.has(e.to)) : [],
        activeCount,
        escalatedCount,
        readyCount,
        doneCount,
        minPrio,
        firstId: compIds[0] || "",
      });
    }

    // Sort components deterministically: anomalies first, then active work, then size
    components.sort((a, b) => {
      if (a.hasCycle !== b.hasCycle) return a.hasCycle ? -1 : 1;
      if (a.activeCount !== b.activeCount) return b.activeCount - a.activeCount;
      if (a.nodes.length !== b.nodes.length) return b.nodes.length - a.nodes.length;
      if (a.minPrio !== b.minPrio) return a.minPrio - b.minPrio;
      return a.firstId < b.firstId ? -1 : (a.firstId > b.firstId ? 1 : 0);
    });
    let acyclicIdx = 0;
    let cyclicIdx = 0;
    components.forEach((c) => {
      if (c.hasCycle) {
        cyclicIdx += 1;
        c.index = cyclicIdx;
        c.id = "cycle-" + cyclicIdx;
      } else {
        acyclicIdx += 1;
        c.index = acyclicIdx;
        c.id = "comp-" + acyclicIdx;
      }
    });

    isolatedNodes.sort(cmpIsolated);

    let coreEdgeTotal = 0;
    let redundantEdgeTotal = 0;
    for (const c of components) {
      coreEdgeTotal += c.coreEdges.length;
      redundantEdgeTotal += c.redundantEdges.length;
    }

    return {
      scopeMode,
      viewFilter,
      rawNodeById,
      rawDepsById,
      rawBlocksById,
      doneDepCountById,
      unmetDepCountById,
      scopeSet,
      scopeOut,
      scopeIn,
      components,
      isolatedNodes,
      totals: {
        inScope: scopeSet.size,
        connected: scopeSet.size - isolatedNodes.length,
        isolated: isolatedNodes.length,
        rawEdges: scopeEdges.length,
        coreEdges: coreEdgeTotal,
        redundantEdges: redundantEdgeTotal,
        active: Array.from(scopeSet).filter((id) => rawNodeById.get(id)?.bucket === "active").length,
      },
    };
  }

  // Pool Adjacent Violators Algorithm (PAVA) for L2-optimal non-overlapping 1D layout
  function packNonOverlapping(items, gap) {
    if (items.length === 0) return;
    // Transform to non-decreasing problem: z_i = x_i - prefixOffset_i
    const prefix = new Array(items.length);
    prefix[0] = 0;
    for (let i = 1; i < items.length; i += 1) {
      prefix[i] = prefix[i - 1] + items[i - 1].size + gap;
    }
    const blocks = [];
    for (let i = 0; i < items.length; i += 1) {
      const targetStart = items[i].targetCenter - items[i].size / 2;
      const val = targetStart - prefix[i];
      blocks.push({ start: i, end: i, sum: val * items[i].weight, weight: items[i].weight });
      while (blocks.length >= 2) {
        const b = blocks[blocks.length - 1];
        const a = blocks[blocks.length - 2];
        if (a.sum / a.weight > b.sum / b.weight) {
          a.end = b.end;
          a.sum += b.sum;
          a.weight += b.weight;
          blocks.pop();
        } else {
          break;
        }
      }
    }
    for (const blk of blocks) {
      const z = blk.sum / blk.weight;
      for (let i = blk.start; i <= blk.end; i += 1) {
        items[i].pos = z + prefix[i];
        items[i].center = items[i].pos + items[i].size / 2;
      }
    }
  }

  function countLayerCrossings(upperIds, lowerIds, edgesFromUpper) {
    const posLower = new Map();
    for (let i = 0; i < lowerIds.length; i += 1) posLower.set(lowerIds[i], i);
    const seq = [];
    for (let i = 0; i < upperIds.length; i += 1) {
      const targets = edgesFromUpper.get(upperIds[i]) || [];
      if (targets.length === 0) continue;
      if (targets.length === 1) {
        const tp = posLower.get(targets[0]);
        if (tp !== undefined) seq.push(tp);
        continue;
      }
      const tPos = [];
      for (const t of targets) {
        const tp = posLower.get(t);
        if (tp !== undefined) tPos.push(tp);
      }
      if (tPos.length > 1) tPos.sort((a, b) => a - b);
      for (let k = 0; k < tPos.length; k += 1) seq.push(tPos[k]);
    }
    const n = seq.length;
    if (n < 2) return 0;
    // Fenwick tree (BIT) inversion count in O(E log L)
    const maxVal = lowerIds.length;
    const bit = new Int32Array(maxVal + 2);
    let crossings = 0;
    for (let i = 0; i < n; i += 1) {
      const v = seq[i] + 1;
      // Count prior elements strictly greater than seq[i]: i - prefixSum(v)
      let leq = 0;
      for (let idx = v; idx > 0; idx -= idx & -idx) leq += bit[idx];
      crossings += i - leq;
      for (let idx = v; idx <= maxVal; idx += idx & -idx) bit[idx] += 1;
    }
    return crossings;
  }

  function countTotalCrossings(layers, segOut) {
    let total = 0;
    for (let r = 0; r < layers.length - 1; r += 1) {
      total += countLayerCrossings(layers[r], layers[r + 1], segOut);
    }
    return total;
  }

  // Secondary ordering quality: count (parkedLeaf before non-parked non-dummy) inversions per rank
  // so equal-crossing layouts always keep parked leaves grouped on the outer flank.
  function countParkedIntrusions(layers, itemsById) {
    let intrusions = 0;
    for (let r = 0; r < layers.length; r += 1) {
      const arr = layers[r];
      let parkedSeen = 0;
      for (let i = 0; i < arr.length; i += 1) {
        const it = itemsById.get(arr[i]);
        if (!it || it.isDummy) continue;
        if (it.isParkedLeaf) parkedSeen += 1;
        else intrusions += parkedSeen;
      }
    }
    return intrusions;
  }

  // Exact O(deg(a) + deg(b)) crossing delta when swapping adjacent nodes (a, b) against one reference layer
  function pairCrossingDeltaOneSide(adjA, adjB) {
    const na = adjA.length;
    const nb = adjB.length;
    if (na === 0 || nb === 0) return 0;
    // Both adjA and adjB are sorted ascending positions in the adjacent reference layer.
    // cAB = pairs (x in adjA, y in adjB) with x > y; cBA = pairs with y > x.
    let cAB = 0;
    let cBA = 0;
    let jLess = 0;
    let jLeq = 0;
    for (let i = 0; i < na; i += 1) {
      const x = adjA[i];
      while (jLess < nb && adjB[jLess] < x) jLess += 1;
      while (jLeq < nb && adjB[jLeq] <= x) jLeq += 1;
      cAB += jLess;
      cBA += nb - jLeq;
    }
    return cBA - cAB;
  }

  // Gansner et al. (1993) Network Simplex minimum total edge-length rank assignment
  function assignRanksNetworkSimplex(nodeIds, coreEdges, coreIn, coreOut, nodeById) {
    const n = nodeIds.length;
    const rank = new Map();
    for (const id of nodeIds) rank.set(id, 0);
    if (n <= 1 || coreEdges.length === 0) return rank;

    // 1. Feasible longest-path initial ranking via deterministic Kahn topological sort
    const inDegRem = new Map();
    const q = [];
    for (const id of nodeIds) {
      const d = coreIn.get(id).length;
      inDegRem.set(id, d);
      if (d === 0) q.push(id);
    }
    q.sort((a, b) => cmpTask(nodeById.get(a), nodeById.get(b)));
    while (q.length > 0) {
      const u = q.shift();
      const ru = rank.get(u);
      for (const v of coreOut.get(u)) {
        if (ru + 1 > rank.get(v)) rank.set(v, ru + 1);
        const nd = inDegRem.get(v) - 1;
        inDegRem.set(v, nd);
        if (nd === 0) {
          q.push(v);
          q.sort((a, b) => cmpTask(nodeById.get(a), nodeById.get(b)));
        }
      }
    }

    // 2. Construct initial feasible tight spanning tree
    const idToIdx = new Map();
    for (let i = 0; i < n; i += 1) idToIdx.set(nodeIds[i], i);
    const rArr = new Int32Array(n);
    const outDeg = new Int32Array(n);
    const inDeg = new Int32Array(n);
    for (let i = 0; i < n; i += 1) {
      rArr[i] = rank.get(nodeIds[i]);
      outDeg[i] = coreOut.get(nodeIds[i]).length;
      inDeg[i] = coreIn.get(nodeIds[i]).length;
    }

    const m = coreEdges.length;
    const eFrom = new Int32Array(m);
    const eTo = new Int32Array(m);
    const adjUndir = Array.from({ length: n }, () => []);
    for (let ei = 0; ei < m; ei += 1) {
      const u = idToIdx.get(coreEdges[ei].from);
      const v = idToIdx.get(coreEdges[ei].to);
      eFrom[ei] = u;
      eTo[ei] = v;
      adjUndir[u].push({ to: v, ei });
      adjUndir[v].push({ to: u, ei });
    }

    const inTree = new Uint8Array(n);
    const isTreeEdge = new Uint8Array(m);
    inTree[0] = 1;
    let treeNodes = 1;

    while (treeNodes < n) {
      // Absorb all zero-slack (tight) edges crossing the tree boundary
      let grew = true;
      while (grew) {
        grew = false;
        for (let ei = 0; ei < m; ei += 1) {
          const u = eFrom[ei];
          const v = eTo[ei];
          const a = inTree[u];
          const b = inTree[v];
          if (a !== b && rArr[v] - rArr[u] === 1) {
            isTreeEdge[ei] = 1;
            if (a) inTree[v] = 1;
            else inTree[u] = 1;
            treeNodes += 1;
            grew = true;
          }
        }
      }
      if (treeNodes >= n) break;

      // Tighten minimum-slack crossing edge
      let bestEi = -1;
      let bestSlack = Infinity;
      let shiftSign = 1;
      for (let ei = 0; ei < m; ei += 1) {
        const u = eFrom[ei];
        const v = eTo[ei];
        const a = inTree[u];
        const b = inTree[v];
        if (a !== b) {
          const slack = rArr[v] - rArr[u] - 1;
          if (slack < bestSlack) {
            bestSlack = slack;
            bestEi = ei;
            shiftSign = a ? 1 : -1;
          }
        }
      }
      if (bestEi === -1) break;
      if (bestSlack > 0) {
        for (let i = 0; i < n; i += 1) {
          if (inTree[i]) rArr[i] += shiftSign * bestSlack;
        }
      }
      isTreeEdge[bestEi] = 1;
      const bu = eFrom[bestEi];
      const bv = eTo[bestEi];
      if (!inTree[bu]) { inTree[bu] = 1; treeNodes += 1; }
      if (!inTree[bv]) { inTree[bv] = 1; treeNodes += 1; }
    }

    // 3. Network Simplex cut-value pivots (O(V) postorder cut calculation per pivot)
    const parent = new Int32Array(n);
    const parentEdge = new Int32Array(n);
    const parentFromChild = new Uint8Array(n);
    const tin = new Int32Array(n);
    const tout = new Int32Array(n);
    const order = new Int32Array(n);
    const netOut = new Int32Array(n);
    const visited = new Uint8Array(n);

    const maxPivots = Math.min(1600, Math.max(160, n * 6));
    let zeroSlackStreak = 0;
    const maxZeroStreak = Math.max(32, n * 2);

    for (let pivot = 0; pivot < maxPivots; pivot += 1) {
      // Iterative DFS from root 0 on the current spanning tree to get Euler intervals & postorder
      visited.fill(0);
      parent.fill(-1);
      parentEdge.fill(-1);
      let timer = 0;
      let orderLen = 0;
      const stackNode = [0];
      const stackState = [0];
      visited[0] = 1;

      while (stackNode.length > 0) {
        const idx = stackNode.length - 1;
        const u = stackNode[idx];
        const st = stackState[idx];
        if (st === 0) {
          tin[u] = ++timer;
          order[orderLen++] = u;
        }
        const adj = adjUndir[u];
        if (st < adj.length) {
          stackState[idx] = st + 1;
          const nb = adj[st];
          if (isTreeEdge[nb.ei] && !visited[nb.to]) {
            visited[nb.to] = 1;
            parent[nb.to] = u;
            parentEdge[nb.to] = nb.ei;
            parentFromChild[nb.to] = eFrom[nb.ei] === nb.to ? 1 : 0;
            stackNode.push(nb.to);
            stackState.push(0);
          }
        } else {
          tout[u] = timer;
          stackNode.pop();
          stackState.pop();
        }
      }

      // Compute subtree net outflow bottom-up and pick most negative cut value
      let leaveChild = -1;
      let leaveEdge = -1;
      let bestCut = 0;
      for (let i = orderLen - 1; i >= 0; i -= 1) {
        const u = order[i];
        netOut[u] = outDeg[u] - inDeg[u];
      }
      for (let i = orderLen - 1; i >= 1; i -= 1) {
        const u = order[i];
        const p = parent[u];
        if (p >= 0) netOut[p] += netOut[u];
        // Tree edge e connects p and u.
        // If e is u -> p (parentFromChild[u] === 1): tailSide = S(u), cut(e) = netOut[u]
        // If e is p -> u (parentFromChild[u] === 0): headSide = S(u), cut(e) = -netOut[u]
        const cutVal = parentFromChild[u] ? netOut[u] : -netOut[u];
        const pe = parentEdge[u];
        if (cutVal < bestCut || (cutVal === bestCut && cutVal < 0 && pe < leaveEdge)) {
          bestCut = cutVal;
          leaveChild = u;
          leaveEdge = pe;
        }
      }

      if (leaveEdge === -1) break; // Optimal!

      // Find min-slack non-tree entering edge from headSide -> tailSide
      const loT = tin[leaveChild];
      const hiT = tout[leaveChild];
      const subIsTail = parentFromChild[leaveChild] === 1;
      let enterEdge = -1;
      let minSlack = Infinity;
      for (let ei = 0; ei < m; ei += 1) {
        if (isTreeEdge[ei]) continue;
        const u = eFrom[ei];
        const v = eTo[ei];
        const uInSub = tin[u] >= loT && tin[u] <= hiT;
        const vInSub = tin[v] >= loT && tin[v] <= hiT;
        const fromHeadToTail = subIsTail ? (!uInSub && vInSub) : (uInSub && !vInSub);
        if (!fromHeadToTail) continue;
        const slack = rArr[v] - rArr[u] - 1;
        if (slack < minSlack) {
          minSlack = slack;
          enterEdge = ei;
        }
      }
      if (enterEdge === -1) break;

      if (minSlack === 0) {
        zeroSlackStreak += 1;
        if (zeroSlackStreak > maxZeroStreak) break;
      } else {
        zeroSlackStreak = 0;
        const delta = subIsTail ? -minSlack : minSlack;
        for (let i = 0; i < n; i += 1) {
          if (tin[i] >= loT && tin[i] <= hiT) rArr[i] += delta;
        }
      }
      isTreeEdge[leaveEdge] = 0;
      isTreeEdge[enterEdge] = 1;
    }

    // 4. Normalize min rank to 0
    let minR = Infinity;
    let maxR = -Infinity;
    for (let i = 0; i < n; i += 1) {
      if (rArr[i] < minR) minR = rArr[i];
      if (rArr[i] > maxR) maxR = rArr[i];
    }
    for (let i = 0; i < n; i += 1) rArr[i] -= minR;
    maxR -= minR;

    // 5. Tie-breaking layer balance for zero-cost movable nodes (inDeg === outDeg)
    const layerCounts = new Int32Array(maxR + 1);
    for (let i = 0; i < n; i += 1) layerCounts[rArr[i]] += 1;
    for (let i = 0; i < n; i += 1) {
      if (inDeg[i] === 0 || outDeg[i] === 0 || inDeg[i] !== outDeg[i]) continue;
      const id = nodeIds[i];
      let lo = 0;
      let hi = maxR;
      for (const p of coreIn.get(id)) {
        const rp = rArr[idToIdx.get(p)] + 1;
        if (rp > lo) lo = rp;
      }
      for (const c of coreOut.get(id)) {
        const rc = rArr[idToIdx.get(c)] - 1;
        if (rc < hi) hi = rc;
      }
      if (lo >= hi) continue;
      const cur = rArr[i];
      let bestR = cur;
      let bestCnt = layerCounts[cur] - 1;
      for (let r = hi; r >= lo; r -= 1) {
        const cnt = r === cur ? layerCounts[r] - 1 : layerCounts[r];
        if (cnt < bestCnt) {
          bestCnt = cnt;
          bestR = r;
        }
      }
      if (bestR !== cur) {
        layerCounts[cur] -= 1;
        layerCounts[bestR] += 1;
        rArr[i] = bestR;
      }
    }

    // Final safety normalization
    minR = Infinity;
    for (let i = 0; i < n; i += 1) if (rArr[i] < minR) minR = rArr[i];
    for (let i = 0; i < n; i += 1) rank.set(nodeIds[i], rArr[i] - minR);
    return rank;
  }

  // Deterministic multi-start weighted-median + barycenter crossing minimization with
  // full-layer O(deg) incremental transpose & sifting polish.
  function minimizeCrossings(initialLayers, itemsById, segIn, segOut, cmpLayerTie) {
    const layerCount = initialLayers.length;
    if (layerCount <= 1) return initialLayers.map((l) => l.slice());

    const cloneLayers = (ls) => ls.map((l) => l.slice());
    const indexMap = (arr) => {
      const m = new Map();
      for (let i = 0; i < arr.length; i += 1) m.set(arr[i], i);
      return m;
    };

    const weightedMedianVal = (vals) => {
      const len = vals.length;
      if (len === 1) return vals[0];
      vals.sort((a, b) => a - b);
      const mid = len >> 1;
      if (len % 2 === 1) return vals[mid];
      if (len === 2) return (vals[0] + vals[1]) / 2;
      const left = vals[mid - 1] - vals[0];
      const right = vals[len - 1] - vals[mid];
      if (left + right === 0) return (vals[mid - 1] + vals[mid]) / 2;
      return (vals[mid - 1] * right + vals[mid] * left) / (left + right);
    };

    const buildAdjIndex = (layerArr, adjMap, refIdx) => {
      const res = new Map();
      for (let i = 0; i < layerArr.length; i += 1) {
        const id = layerArr[i];
        const nbs = adjMap.get(id) || [];
        if (nbs.length === 0) {
          res.set(id, []);
          continue;
        }
        const pos = [];
        for (let k = 0; k < nbs.length; k += 1) {
          const p = refIdx.get(nbs[k]);
          if (p !== undefined) pos.push(p);
        }
        if (pos.length > 1) pos.sort((a, b) => a - b);
        res.set(id, pos);
      }
      return res;
    };

    const transposePass = (ls, maxPasses) => {
      let improved = true;
      let pass = 0;
      while (improved && pass < maxPasses) {
        improved = false;
        pass += 1;
        for (let r = 0; r < layerCount; r += 1) {
          const arr = ls[r];
          if (arr.length < 2) continue;
          const upIdx = r > 0 ? indexMap(ls[r - 1]) : null;
          const dnIdx = r + 1 < layerCount ? indexMap(ls[r + 1]) : null;
          const upAdj = upIdx ? buildAdjIndex(arr, segIn, upIdx) : null;
          const dnAdj = dnIdx ? buildAdjIndex(arr, segOut, dnIdx) : null;
          for (let i = 0; i < arr.length - 1; i += 1) {
            const a = arr[i];
            const b = arr[i + 1];
            let delta = 0;
            if (upAdj) delta += pairCrossingDeltaOneSide(upAdj.get(a), upAdj.get(b));
            if (dnAdj) delta += pairCrossingDeltaOneSide(dnAdj.get(a), dnAdj.get(b));
            const ia = itemsById.get(a);
            const ib = itemsById.get(b);
            const fixesParked = delta === 0 && ia && ib && ia.isParkedLeaf && !ib.isParkedLeaf && !ib.isDummy;
            if (delta < 0 || fixesParked) {
              arr[i] = b;
              arr[i + 1] = a;
              improved = true;
            }
          }
        }
      }
    };

    const siftingPass = (ls, rounds) => {
      for (let round = 0; round < rounds; round += 1) {
        let movedAny = false;
        for (let r = 0; r < layerCount; r += 1) {
          const arr = ls[r];
          if (arr.length < 3 || arr.length > 72) continue;
          const upIdx = r > 0 ? indexMap(ls[r - 1]) : null;
          const dnIdx = r + 1 < layerCount ? indexMap(ls[r + 1]) : null;
          const upAdj = upIdx ? buildAdjIndex(arr, segIn, upIdx) : null;
          const dnAdj = dnIdx ? buildAdjIndex(arr, segOut, dnIdx) : null;

          // Sift higher-degree items first (deterministic tie-break by layer tie order)
          const candidates = arr.slice().sort((a, b) => {
            const da = (upAdj ? upAdj.get(a).length : 0) + (dnAdj ? dnAdj.get(a).length : 0);
            const db = (upAdj ? upAdj.get(b).length : 0) + (dnAdj ? dnAdj.get(b).length : 0);
            if (db !== da) return db - da;
            return cmpLayerTie(itemsById.get(a), itemsById.get(b));
          });

          for (const id of candidates) {
            const startIdx = arr.indexOf(id);
            if (startIdx === -1) continue;
            const idUp = upAdj ? upAdj.get(id) : null;
            const idDn = dnAdj ? dnAdj.get(id) : null;

            let bestIdx = startIdx;
            let bestDelta = 0;

            // Sweep left from startIdx to 0
            let curDelta = 0;
            for (let i = startIdx - 1; i >= 0; i -= 1) {
              const other = arr[i];
              // Moving id left past other swaps (other, id) -> (id, other)
              if (upAdj) curDelta += pairCrossingDeltaOneSide(upAdj.get(other), idUp);
              if (dnAdj) curDelta += pairCrossingDeltaOneSide(dnAdj.get(other), idDn);
              if (curDelta < bestDelta) {
                bestDelta = curDelta;
                bestIdx = i;
              }
            }

            // Sweep right from startIdx to arr.length - 1
            curDelta = 0;
            for (let i = startIdx + 1; i < arr.length; i += 1) {
              const other = arr[i];
              // Moving id right past other swaps (id, other) -> (other, id)
              if (upAdj) curDelta += pairCrossingDeltaOneSide(idUp, upAdj.get(other));
              if (dnAdj) curDelta += pairCrossingDeltaOneSide(idDn, dnAdj.get(other));
              if (curDelta < bestDelta) {
                bestDelta = curDelta;
                bestIdx = i;
              }
            }

            if (bestIdx !== startIdx && bestDelta < 0) {
              arr.splice(startIdx, 1);
              arr.splice(bestIdx, 0, id);
              movedAny = true;
            }
          }
        }
        if (!movedAny) break;
      }
    };

    const buildDfsInit = (reverseDir) => {
      const out = Array.from({ length: layerCount }, () => []);
      const vis = new Set();
      const dfs = (u) => {
        if (vis.has(u)) return;
        vis.add(u);
        const it = itemsById.get(u);
        if (it) out[it.rank].push(u);
        const nbs = (reverseDir ? segIn.get(u) : segOut.get(u)) || [];
        const sortedNbs = nbs.slice().sort((a, b) => cmpLayerTie(itemsById.get(a), itemsById.get(b)));
        for (const v of sortedNbs) dfs(v);
      };
      if (!reverseDir) {
        for (let r = 0; r < layerCount; r += 1) {
          for (const id of initialLayers[r]) dfs(id);
        }
      } else {
        for (let r = layerCount - 1; r >= 0; r -= 1) {
          for (const id of initialLayers[r]) dfs(id);
        }
      }
      return out;
    };

    const mirrorNonParked = (ls) => ls.map((arr) => {
      const nonParked = [];
      const parked = [];
      for (const id of arr) {
        if (itemsById.get(id)?.isParkedLeaf) parked.push(id);
        else nonParked.push(id);
      }
      nonParked.reverse();
      return nonParked.concat(parked);
    });

    let bestLayers = cloneLayers(initialLayers);
    let bestCrossings = countTotalCrossings(bestLayers, segOut);
    let bestParkedIntrusions = countParkedIntrusions(bestLayers, itemsById);

    const isBetterLayout = (c, pi) => (
      c < bestCrossings || (c === bestCrossings && pi < bestParkedIntrusions)
    );

    const runPass = (seedLayers, useMedian) => {
      const cur = cloneLayers(seedLayers);
      let stale = 0;
      for (let sweep = 0; sweep < 14; sweep += 1) {
        if (sweep % 2 === 0) {
          for (let r = 1; r < layerCount; r += 1) {
            const refIdx = indexMap(cur[r - 1]);
            const selfIdx = indexMap(cur[r]);
            const score = new Map();
            for (const id of cur[r]) {
              const parents = segIn.get(id) || [];
              if (parents.length === 0) {
                score.set(id, selfIdx.get(id));
              } else {
                const vals = [];
                for (const p of parents) vals.push(refIdx.get(p) ?? 0);
                score.set(id, useMedian ? weightedMedianVal(vals) : (vals.reduce((a, b) => a + b, 0) / vals.length));
              }
            }
            cur[r].sort((a, b) => {
              const diff = score.get(a) - score.get(b);
              if (Math.abs(diff) > 1e-6) return diff;
              return cmpLayerTie(itemsById.get(a), itemsById.get(b));
            });
          }
        } else {
          for (let r = layerCount - 2; r >= 0; r -= 1) {
            const refIdx = indexMap(cur[r + 1]);
            const selfIdx = indexMap(cur[r]);
            const score = new Map();
            for (const id of cur[r]) {
              const children = segOut.get(id) || [];
              if (children.length === 0) {
                score.set(id, selfIdx.get(id));
              } else {
                const vals = [];
                for (const c of children) vals.push(refIdx.get(c) ?? 0);
                score.set(id, useMedian ? weightedMedianVal(vals) : (vals.reduce((a, b) => a + b, 0) / vals.length));
              }
            }
            cur[r].sort((a, b) => {
              const diff = score.get(a) - score.get(b);
              if (Math.abs(diff) > 1e-6) return diff;
              return cmpLayerTie(itemsById.get(a), itemsById.get(b));
            });
          }
        }

        transposePass(cur, 3);
        const c = countTotalCrossings(cur, segOut);
        const pi = countParkedIntrusions(cur, itemsById);
        if (isBetterLayout(c, pi)) {
          bestCrossings = c;
          bestParkedIntrusions = pi;
          bestLayers = cloneLayers(cur);
          stale = 0;
          if (bestCrossings === 0 && bestParkedIntrusions === 0) return;
        } else {
          stale += 1;
          if (stale >= 4) break;
        }
      }
    };

    const seeds = [
      initialLayers,
      mirrorNonParked(initialLayers),
      buildDfsInit(false),
      buildDfsInit(true),
    ];

    for (let s = 0; s < seeds.length && !(bestCrossings === 0 && bestParkedIntrusions === 0); s += 1) {
      runPass(seeds[s], true);
      if (bestCrossings === 0 && bestParkedIntrusions === 0) break;
      runPass(seeds[s], false);
    }

    if (bestCrossings > 0 || bestParkedIntrusions > 0) {
      const candidate = cloneLayers(bestLayers);
      siftingPass(candidate, 2);
      transposePass(candidate, 4);
      const afterSift = countTotalCrossings(candidate, segOut);
      const afterPi = countParkedIntrusions(candidate, itemsById);
      if (isBetterLayout(afterSift, afterPi)) {
        bestCrossings = afterSift;
        bestParkedIntrusions = afterPi;
        bestLayers = candidate;
      }
    }

    return bestLayers;
  }

  // Brandes-Köpf (2001) 4-way vertical alignment & horizontal compaction adapted for
  // variable-width items (cards, leaf clusters, dummies) + parked-leaf non-skewing.
  function assignCrossCoordinatesBK(layers, itemsById, segIn, segOut, nodeGap) {
    const layerCount = layers.length;
    if (layerCount === 0) return;

    // Precompute type-1 conflicts (non-inner segment crossing an inner dummy->dummy segment)
    const type1Conflicts = new Set();
    const conflictKey = (u, v) => `${u}\0${v}`;
    const posInLayer = layers.map((arr) => {
      const m = new Map();
      for (let i = 0; i < arr.length; i += 1) m.set(arr[i], i);
      return m;
    });

    for (let r = 1; r < layerCount - 1; r += 1) {
      let k0 = 0;
      let l = 0;
      const upper = layers[r];
      const lower = layers[r + 1];
      for (let l1 = 0; l1 < lower.length; l1 += 1) {
        const v = lower[l1];
        const vItem = itemsById.get(v);
        let isInner = false;
        let innerParentPos = -1;
        if (vItem && vItem.isDummy) {
          const ps = segIn.get(v) || [];
          if (ps.length === 1 && itemsById.get(ps[0])?.isDummy) {
            isInner = true;
            innerParentPos = posInLayer[r].get(ps[0]) ?? -1;
          }
        }
        if (l1 === lower.length - 1 || isInner) {
          const k1 = isInner ? innerParentPos : upper.length - 1;
          while (l <= l1) {
            const w = lower[l];
            const ps = segIn.get(w) || [];
            for (const u of ps) {
              const k = posInLayer[r].get(u);
              if (k === undefined) continue;
              if (k < k0 || k > k1) {
                type1Conflicts.add(conflictKey(u, w));
              }
            }
            l += 1;
          }
          k0 = k1;
        }
      }
    }

    const computeOnePass = (orderedLayers, isDownward, mirrorX) => {
      // orderedLayers is in sweep direction (top->bottom when isDownward=false aligns to parents;
      // bottom->top when isDownward=true aligns to children). If mirrorX, each layer is reversed.
      const workLayers = orderedLayers.map((arr) => (mirrorX ? arr.slice().reverse() : arr.slice()));
      const idxOf = new Map();
      const predInLayer = new Map();
      for (let r = 0; r < workLayers.length; r += 1) {
        const arr = workLayers[r];
        for (let i = 0; i < arr.length; i += 1) {
          idxOf.set(arr[i], i);
          if (i > 0) predInLayer.set(arr[i], arr[i - 1]);
        }
      }

      const root = new Map();
      const align = new Map();
      for (const id of itemsById.keys()) {
        root.set(id, id);
        align.set(id, id);
      }

      // Vertical alignment
      for (let r = 1; r < workLayers.length; r += 1) {
        let prevBound = -1;
        const arr = workLayers[r];
        for (let i = 0; i < arr.length; i += 1) {
          const v = arr[i];
          const vItem = itemsById.get(v);
          let nbs = (isDownward ? segOut.get(v) : segIn.get(v)) || [];
          if (nbs.length === 0) continue;

          // Keep active/non-parked hubs aligned to non-parked children so parked leaf fan-outs never drag the spine
          if (isDownward && vItem && !vItem.isParkedLeaf && nbs.length > 1) {
            const nonParked = nbs.filter((nid) => !itemsById.get(nid)?.isParkedLeaf);
            if (nonParked.length > 0) nbs = nonParked;
          }

          const sortedNbs = nbs
            .filter((u) => idxOf.has(u))
            .sort((a, b) => idxOf.get(a) - idxOf.get(b));
          if (sortedNbs.length === 0) continue;

          const d = sortedNbs.length;
          const mLow = Math.floor((d - 1) / 2);
          const mHigh = Math.ceil((d - 1) / 2);
          for (let m = mLow; m <= mHigh; m += 1) {
            if (align.get(v) !== v) break;
            const u = sortedNbs[m];
            const uPos = idxOf.get(u);
            const hasConflict = isDownward
              ? type1Conflicts.has(conflictKey(v, u))
              : type1Conflicts.has(conflictKey(u, v));
            if (!hasConflict && prevBound < uPos) {
              align.set(u, v);
              root.set(v, root.get(u));
              align.set(v, root.get(v));
              prevBound = uPos;
            }
          }
        }
      }

      // Horizontal compaction via exact block-DAG longest-path packing (avoids sink-shift negative blowup)
      const blockMembers = new Map();
      for (let r = 0; r < workLayers.length; r += 1) {
        for (const id of workLayers[r]) {
          const rt = root.get(id);
          if (!blockMembers.has(rt)) blockMembers.set(rt, []);
          blockMembers.get(rt).push(id);
        }
      }

      const sep = (leftId, rightId) => (
        itemsById.get(leftId).size / 2 + nodeGap + itemsById.get(rightId).size / 2
      );

      // Build acyclic block precedence constraints: block(pred) -> block(w) with min center distance sep(pred, w)
      const blkOut = new Map();
      const blkInDeg = new Map();
      const blkHalfMax = new Map();
      for (const [rt, members] of blockMembers.entries()) {
        blkOut.set(rt, []);
        blkInDeg.set(rt, 0);
        let maxHalf = 0;
        for (const m of members) {
          const h = itemsById.get(m).size / 2;
          if (h > maxHalf) maxHalf = h;
        }
        blkHalfMax.set(rt, maxHalf);
      }
      for (let r = 0; r < workLayers.length; r += 1) {
        const arr = workLayers[r];
        for (let i = 1; i < arr.length; i += 1) {
          const uRt = root.get(arr[i - 1]);
          const vRt = root.get(arr[i]);
          if (uRt === vRt) continue;
          const dist = sep(arr[i - 1], arr[i]);
          blkOut.get(uRt).push({ to: vRt, dist });
          blkInDeg.set(vRt, blkInDeg.get(vRt) + 1);
        }
      }

      // Topological longest-path center coordinates: tightest left-aligned packing with zero artificial gaps
      const x = new Map();
      const q = [];
      for (const [rt, deg] of blkInDeg.entries()) {
        if (deg === 0) {
          x.set(rt, blkHalfMax.get(rt));
          q.push(rt);
        }
      }
      let qHead = 0;
      while (qHead < q.length) {
        const uRt = q[qHead++];
        const xu = x.get(uRt);
        for (const edge of blkOut.get(uRt)) {
          const cand = xu + edge.dist;
          const prev = x.get(edge.to);
          if (prev === undefined || cand > prev) x.set(edge.to, cand);
          const nd = blkInDeg.get(edge.to) - 1;
          blkInDeg.set(edge.to, nd);
          if (nd === 0) q.push(edge.to);
        }
      }

      // Secondary compaction pull: bring unconstrained prefix blocks (that have successors) right up to their
      // tightest right-hand neighbor so single-branch subtrees sit snugly beside their consumers.
      const topoBlocks = q;
      for (let i = topoBlocks.length - 1; i >= 0; i -= 1) {
        const uRt = topoBlocks[i];
        const outs = blkOut.get(uRt);
        if (outs.length === 0) continue;
        // Only pull blocks with no predecessors (root classes) toward their immediate tight right neighbor
        let hasPred = false;
        const members = blockMembers.get(uRt);
        for (const m of members) {
          if (predInLayer.has(m)) { hasPred = true; break; }
        }
        if (hasPred) continue;
        let maxAllowed = Infinity;
        for (const edge of outs) {
          const lim = x.get(edge.to) - edge.dist;
          if (lim < maxAllowed) maxAllowed = lim;
        }
        if (Number.isFinite(maxAllowed) && maxAllowed > x.get(uRt)) {
          x.set(uRt, maxAllowed);
        }
      }

      const coords = new Map();
      for (const id of itemsById.keys()) {
        const rt = root.get(id);
        const cx = x.get(rt) ?? 0;
        coords.set(id, mirrorX ? -cx : cx);
      }
      return coords;
    };

    const revLayers = layers.slice().reverse();
    const passMaps = [
      { map: computeOnePass(layers, false, false), leftBiased: true },
      { map: computeOnePass(layers, false, true), leftBiased: false },
      { map: computeOnePass(revLayers, true, false), leftBiased: true },
      { map: computeOnePass(revLayers, true, true), leftBiased: false },
    ];

    // Align all 4 layouts to the smallest-width layout (Brandes-Köpf Sec 4.3)
    let bestWidth = Infinity;
    let refMin = 0;
    let refMax = 0;
    const bounds = passMaps.map(({ map }) => {
      let mn = Infinity;
      let mx = -Infinity;
      for (const [id, cx] of map.entries()) {
        const half = itemsById.get(id).size / 2;
        if (cx - half < mn) mn = cx - half;
        if (cx + half > mx) mx = cx + half;
      }
      if (!Number.isFinite(mn)) { mn = 0; mx = 0; }
      const w = mx - mn;
      if (w < bestWidth) {
        bestWidth = w;
        refMin = mn;
        refMax = mx;
      }
      return { mn, mx };
    });

    for (let k = 0; k < passMaps.length; k += 1) {
      const delta = passMaps[k].leftBiased ? (refMin - bounds[k].mn) : (refMax - bounds[k].mx);
      const mp = passMaps[k].map;
      for (const [id, cx] of mp.entries()) mp.set(id, cx + delta);
    }

    // Balanced median of 4 directional center coordinates as structural initialization
    for (const [id, it] of itemsById.entries()) {
      const vals = [
        passMaps[0].map.get(id),
        passMaps[1].map.get(id),
        passMaps[2].map.get(id),
        passMaps[3].map.get(id),
      ].sort((a, b) => a - b);
      const center = (vals[1] + vals[2]) / 2;
      it.center = center;
      it.targetCenter = center;
      it.pos = center - it.size / 2;
    }

    // Compact away staircase widening while preserving straight spines & long-edge corridors:
    // multi-pass weighted PAVA gives high pull to 1-to-1 spine edges and dummy corridors,
    // and minimal pull to parked leaves so active spines never drift.
    const edgePullWeight = (selfItem, nbItem, isParent) => {
      if (nbItem.isParkedLeaf && !selfItem.isParkedLeaf) return 0.1;
      if (selfItem.isDummy && nbItem.isDummy) return 6.0;
      if (selfItem.isDummy || nbItem.isDummy) return 2.8;
      const selfSameSideDeg = isParent ? (segIn.get(selfItem.id)?.length || 0) : (segOut.get(selfItem.id)?.length || 0);
      const nbOppSideDeg = isParent ? (segOut.get(nbItem.id)?.length || 0) : (segIn.get(nbItem.id)?.length || 0);
      if (selfSameSideDeg === 1 && nbOppSideDeg === 1) return 4.0;
      return 1.0;
    };

    const weightedTarget = (selfItem, parentIds, childIds) => {
      let wSum = 0;
      let wTotal = 0;
      if (parentIds) {
        for (const pid of parentIds) {
          const nb = itemsById.get(pid);
          if (!nb) continue;
          const w = edgePullWeight(selfItem, nb, true);
          wSum += nb.center * w;
          wTotal += w;
        }
      }
      if (childIds) {
        for (const cid of childIds) {
          const nb = itemsById.get(cid);
          if (!nb) continue;
          const w = edgePullWeight(selfItem, nb, false);
          wSum += nb.center * w;
          wTotal += w;
        }
      }
      return wTotal > 0 ? wSum / wTotal : selfItem.center;
    };

    // First enforce non-overlapping per rank on the BK coordinates
    for (let r = 0; r < layerCount; r += 1) {
      const layerItems = layers[r].map((id) => itemsById.get(id));
      for (const it of layerItems) it.targetCenter = it.center;
      packNonOverlapping(layerItems, nodeGap);
    }

    // 10 alternating sweeps + 2 balanced sweeps converge deeply without staircase blowup
    for (let iter = 0; iter < 10; iter += 1) {
      if (iter % 2 === 0) {
        for (let r = 1; r < layerCount; r += 1) {
          const layerItems = layers[r].map((id) => itemsById.get(id));
          for (const it of layerItems) {
            const parents = segIn.get(it.id) || [];
            it.targetCenter = parents.length > 0 ? weightedTarget(it, parents, null) : it.center;
          }
          packNonOverlapping(layerItems, nodeGap);
        }
      } else {
        for (let r = layerCount - 2; r >= 0; r -= 1) {
          const layerItems = layers[r].map((id) => itemsById.get(id));
          for (const it of layerItems) {
            const children = segOut.get(it.id) || [];
            it.targetCenter = children.length > 0 ? weightedTarget(it, null, children) : it.center;
          }
          packNonOverlapping(layerItems, nodeGap);
        }
      }
    }

    for (let pass = 0; pass < 2; pass += 1) {
      for (let r = 0; r < layerCount; r += 1) {
        const layerItems = layers[r].map((id) => itemsById.get(id));
        for (const it of layerItems) {
          const parents = segIn.get(it.id) || [];
          const children = segOut.get(it.id) || [];
          it.targetCenter = (parents.length > 0 || children.length > 0)
            ? weightedTarget(it, parents, children)
            : it.center;
        }
        packNonOverlapping(layerItems, nodeGap);
      }
    }
  }

  // Straighten both multi-layer dummy chains and 1-to-1 vertical spines within their free corridor intervals
  function straightenChainsAndSpines(coreChains, layers, itemsById, segIn, segOut, nodeGap) {
    const posMap = new Map();
    for (let r = 0; r < layers.length; r += 1) {
      const arr = layers[r];
      for (let i = 0; i < arr.length; i += 1) posMap.set(arr[i], { r, i });
    }

    const freeInterval = (id) => {
      const it = itemsById.get(id);
      const loc = posMap.get(id);
      if (!it || !loc) return { lo: -Infinity, hi: Infinity };
      const arr = layers[loc.r];
      const leftIt = loc.i > 0 ? itemsById.get(arr[loc.i - 1]) : null;
      const rightIt = loc.i + 1 < arr.length ? itemsById.get(arr[loc.i + 1]) : null;
      return {
        lo: leftIt ? (leftIt.pos + leftIt.size + nodeGap + it.size / 2) : -Infinity,
        hi: rightIt ? (rightIt.pos - nodeGap - it.size / 2) : Infinity,
      };
    };

    // 1. Align maximal 1-to-1 vertical spines to a single straight line whenever free intervals intersect
    const visitedSpine = new Set();
    for (let r = 0; r < layers.length; r += 1) {
      for (const id of layers[r]) {
        if (visitedSpine.has(id)) continue;
        const it = itemsById.get(id);
        if (!it || it.isDummy || it.isCluster) continue;
        // Start only at head of a 1-to-1 chain
        const ins = segIn.get(id) || [];
        if (ins.length === 1 && (segOut.get(ins[0])?.length || 0) === 1 && !itemsById.get(ins[0])?.isDummy) continue;
        const spine = [id];
        let cur = id;
        while (true) {
          const outs = segOut.get(cur) || [];
          if (outs.length !== 1) break;
          const nxt = outs[0];
          const nxtIt = itemsById.get(nxt);
          if (!nxtIt || nxtIt.isDummy || nxtIt.isCluster) break;
          if ((segIn.get(nxt)?.length || 0) !== 1) break;
          spine.push(nxt);
          cur = nxt;
        }
        if (spine.length < 2) continue;
        for (const sid of spine) visitedSpine.add(sid);

        // Compute anchor target from non-spine neighbors at head/tail (or chain average)
        let commonLo = -Infinity;
        let commonHi = Infinity;
        let centerSum = 0;
        for (const sid of spine) {
          const iv = freeInterval(sid);
          if (iv.lo > commonLo) commonLo = iv.lo;
          if (iv.hi < commonHi) commonHi = iv.hi;
          centerSum += itemsById.get(sid).center;
        }
        if (commonLo <= commonHi) {
          const headParents = segIn.get(spine[0]) || [];
          const tailChildren = segOut.get(spine[spine.length - 1]) || [];
          let desired = centerSum / spine.length;
          const anchorCoords = [];
          for (const pid of headParents) if (itemsById.has(pid)) anchorCoords.push(itemsById.get(pid).center);
          for (const cid of tailChildren) {
            const cIt = itemsById.get(cid);
            if (cIt && !cIt.isParkedLeaf) anchorCoords.push(cIt.center);
          }
          if (anchorCoords.length > 0) {
            desired = anchorCoords.reduce((a, b) => a + b, 0) / anchorCoords.length;
          }
          const target = Math.max(commonLo, Math.min(commonHi, desired));
          for (const sid of spine) {
            const sIt = itemsById.get(sid);
            sIt.center = target;
            sIt.pos = target - sIt.size / 2;
          }
        }
      }
    }

    // 2. Align multi-layer dummy chains strictly vertically within their free corridor intersection
    for (const ch of coreChains) {
      const chain = ch.chain;
      if (chain.length <= 2) continue;
      const startIt = itemsById.get(chain[0]);
      const endIt = itemsById.get(chain[chain.length - 1]);
      if (!startIt || !endIt) continue;
      const desired = (startIt.center + endIt.center) / 2;

      let commonLo = -Infinity;
      let commonHi = Infinity;
      const bounds = [];
      for (let k = 1; k < chain.length - 1; k += 1) {
        const did = chain[k];
        const it = itemsById.get(did);
        if (!it) continue;
        const iv = freeInterval(did);
        bounds.push({ it, lo: iv.lo, hi: iv.hi });
        if (iv.lo > commonLo) commonLo = iv.lo;
        if (iv.hi < commonHi) commonHi = iv.hi;
      }

      if (bounds.length > 0 && commonLo <= commonHi) {
        const clamped = Math.max(commonLo, Math.min(commonHi, desired));
        for (const b of bounds) {
          b.it.center = clamped;
          b.it.pos = clamped - b.it.size / 2;
        }
      } else {
        for (let k = 0; k < bounds.length; k += 1) {
          const b = bounds[k];
          if (b.lo <= b.hi) {
            const t = (k + 1) / (bounds.length + 1);
            const interp = startIt.center + (endIt.center - startIt.center) * t;
            const clamped = Math.max(b.lo, Math.min(b.hi, interp));
            b.it.center = clamped;
            b.it.pos = clamped - b.it.size / 2;
          }
        }
      }
    }
  }

  // Greedy interval coloring + vertical-constraint track ordering to avoid unnecessary orthogonal crossings
  function assignChannelTracks(segments, pad) {
    if (segments.length === 0) return { trackCount: 0, trackOf: new Map() };
    const sorted = segments.slice().sort((a, b) => {
      if (Math.abs(a.lo - b.lo) > 0.5) return a.lo - b.lo;
      const wa = a.hi - a.lo;
      const wb = b.hi - b.lo;
      if (Math.abs(wa - wb) > 0.5) return wa - wb;
      return a.key < b.key ? -1 : (a.key > b.key ? 1 : 0);
    });
    const trackEnds = [];
    const trackSegs = [];
    for (const seg of sorted) {
      let chosen = -1;
      for (let t = 0; t < trackEnds.length; t += 1) {
        if (trackEnds[t] + pad <= seg.lo) {
          chosen = t;
          break;
        }
      }
      if (chosen === -1) {
        chosen = trackEnds.length;
        trackEnds.push(seg.hi);
        trackSegs.push([seg]);
      } else {
        trackEnds[chosen] = seg.hi;
        trackSegs[chosen].push(seg);
      }
    }

    const tCount = trackSegs.length;
    const order = Array.from({ length: tCount }, (_, idx) => idx);
    if (tCount > 1 && tCount <= 24) {
      // Cost of placing track A above track B:
      // 1) B's source stems drop down through A's horizontal spans (if b.src strictly inside a.[lo, hi])
      // 2) A's target stems drop down through B's horizontal spans (if a.dst strictly inside b.[lo, hi])
      const eps = 1.0;
      const pairCost = (idxA, idxB) => {
        const segsA = trackSegs[idxA];
        const segsB = trackSegs[idxB];
        let cost = 0;
        for (let i = 0; i < segsA.length; i += 1) {
          const sa = segsA[i];
          for (let j = 0; j < segsB.length; j += 1) {
            const sb = segsB[j];
            if (sb.src > sa.lo + eps && sb.src < sa.hi - eps) cost += 1;
            for (let k = 0; k < sa.dsts.length; k += 1) {
              const d = sa.dsts[k];
              if (d > sb.lo + eps && d < sb.hi - eps) cost += 1;
            }
          }
        }
        return cost;
      };
      // Precompute pairwise cost matrix and polish order with bubble/adjacent swaps
      const mat = Array.from({ length: tCount }, (_, a) => (
        Array.from({ length: tCount }, (__, b) => (a === b ? 0 : pairCost(a, b)))
      ));
      let improved = true;
      let passes = 0;
      while (improved && passes < 8) {
        improved = false;
        passes += 1;
        for (let i = 0; i < tCount - 1; i += 1) {
          const a = order[i];
          const b = order[i + 1];
          if (mat[b][a] < mat[a][b]) {
            order[i] = b;
            order[i + 1] = a;
            improved = true;
          }
        }
      }
    }

    const trackOf = new Map();
    for (let pos = 0; pos < tCount; pos += 1) {
      const segs = trackSegs[order[pos]];
      for (let i = 0; i < segs.length; i += 1) {
        trackOf.set(segs[i].key, pos);
      }
    }
    return { trackCount: tCount, trackOf };
  }

  /**
   * Upgraded Sugiyama layered layout for one acyclic component:
   * 1. Network Simplex minimum total edge-length ranking.
   * 2. High-fanout pure-leaf cluster packing (compact sub-grid, zero overlap, strict monotonicity).
   * 3. Multi-start weighted-median/barycenter crossing minimization + full-layer transpose & sifting.
   * 4. Brandes-Köpf 4-way alignment with variable-width compaction & long-edge straightening.
   * 5. Two-endpoint vertical/horizontal dummy corridors + rounded orthogonal bus track routing (zero card piercing).
   * Uses ONLY coreEdges so toggling redundant edges never moves nodes.
   */
  function layoutComponent(comp, direction) {
    const dir = direction === "LR" ? "LR" : "TB";
    const isLR = dir === "LR";
    const nodeMain = isLR ? NODE_W : NODE_H;
    const nodeCross = isLR ? NODE_H : NODE_W;
    const baseRankGap = isLR ? 80 : 62;
    const nodeGap = isLR ? 24 : 26;
    const dummyCross = isLR ? 20 : 22;

    const LEAF_PACK_THRESHOLD = 4;
    const LEAF_GUTTER = 20;
    const LEAF_CROSS_GAP = 14;
    const LEAF_MAIN_GAP = isLR ? 32 : 28;

    const nodeById = new Map();
    for (const n of comp.nodes) nodeById.set(n.id, n);

    const coreOut = new Map();
    const coreIn = new Map();
    for (const id of comp.nodeIds) {
      coreOut.set(id, []);
      coreIn.set(id, []);
    }
    for (const e of comp.coreEdges) {
      coreOut.get(e.from).push(e.to);
      coreIn.get(e.to).push(e.from);
    }

    // 1. Network Simplex minimum edge-length ranking
    const rank = assignRanksNetworkSimplex(comp.nodeIds, comp.coreEdges, coreIn, coreOut, nodeById);

    let maxR = 0;
    for (const r of rank.values()) if (r > maxR) maxR = r;
    const layerCount = maxR + 1;
    const layers = Array.from({ length: layerCount }, () => []);
    const itemsById = new Map();

    // 1b. Pack high-fanout single-parent pure leaves into compact sub-grid macro items
    // grouped separately by (parentId, isParkedLeaf) so parked leaves remain grouped on the outer flank.
    const leafBuckets = new Map();
    for (const id of comp.nodeIds) {
      const ins = coreIn.get(id);
      const outs = coreOut.get(id);
      if (ins.length === 1 && outs.length === 0) {
        const parentId = ins[0];
        if (rank.get(id) === rank.get(parentId) + 1) {
          const node = nodeById.get(id);
          const isParked = !!(node && node.bucket === "parked");
          const bKey = `${parentId}\0${isParked ? "1" : "0"}`;
          if (!leafBuckets.has(bKey)) {
            leafBuckets.set(bKey, { parentId, isParked, rank: rank.get(id), ids: [] });
          }
          leafBuckets.get(bKey).ids.push(id);
        }
      }
    }

    const leafToCluster = new Map();
    const clustersById = new Map();
    for (const grp of leafBuckets.values()) {
      if (grp.ids.length < LEAF_PACK_THRESHOLD) continue;
      grp.ids.sort((a, b) => cmpTask(nodeById.get(a), nodeById.get(b)));
      const k = grp.ids.length;
      const crossCount = k <= 6 ? 2 : (k <= 12 ? 3 : 4);
      const mainCount = Math.ceil(k / crossCount);
      const cellCross = LEAF_GUTTER + nodeCross;
      const crossStep = cellCross + LEAF_CROSS_GAP;
      const mainStep = nodeMain + LEAF_MAIN_GAP;
      const crossSize = crossCount * cellCross + (crossCount - 1) * LEAF_CROSS_GAP;
      const mainSize = mainCount * nodeMain + (mainCount - 1) * LEAF_MAIN_GAP;

      const cid = `__cl_${grp.parentId}_${grp.isParked ? "p" : "a"}`;
      const firstNode = nodeById.get(grp.ids[0]);
      const clusterMeta = {
        id: cid,
        parentId: grp.parentId,
        isParked: grp.isParked,
        rank: grp.rank,
        memberIds: grp.ids,
        crossCount,
        mainCount,
        crossStep,
        mainStep,
        crossSize,
        mainSize,
      };
      clustersById.set(cid, clusterMeta);
      for (const lid of grp.ids) leafToCluster.set(lid, cid);

      const citem = {
        id: cid,
        isDummy: false,
        isCluster: true,
        isParkedLeaf: grp.isParked,
        rank: grp.rank,
        size: crossSize,
        mainSize,
        prioNum: firstNode ? firstNode.prioNum : 500,
        tieKey: grp.ids[0],
        pos: 0,
        center: 0,
        targetCenter: 0,
        weight: grp.isParked ? 0.25 : 0.9,
      };
      itemsById.set(cid, citem);
      layers[grp.rank].push(cid);
    }

    for (const id of comp.nodeIds) {
      if (leafToCluster.has(id)) continue;
      const r = rank.get(id);
      const node = nodeById.get(id);
      const isParkedLeaf = !!(
        node &&
        node.bucket === "parked" &&
        (coreOut.get(id) || []).length === 0
      );
      const item = {
        id,
        isDummy: false,
        isCluster: false,
        isParkedLeaf,
        rank: r,
        size: nodeCross,
        mainSize: nodeMain,
        prioNum: node.prioNum,
        tieKey: id,
        pos: 0,
        center: 0,
        targetCenter: 0,
        weight: isParkedLeaf ? 0.35 : 1.0,
      };
      itemsById.set(id, item);
      layers[r].push(id);
    }

    // 2. Insert virtual dummy routing nodes for edges spanning > 1 layer; collapse clustered leaf edges to 1 macro edge
    const segOut = new Map();
    const segIn = new Map();
    const addSegEdge = (u, v) => {
      if (!segOut.has(u)) segOut.set(u, []);
      if (!segIn.has(v)) segIn.set(v, []);
      segOut.get(u).push(v);
      segIn.get(v).push(u);
    };
    const seenClusterEdge = new Set();
    const coreChains = [];
    const clusteredLeafEdges = [];
    for (let ei = 0; ei < comp.coreEdges.length; ei += 1) {
      const e = comp.coreEdges[ei];
      const cid = leafToCluster.get(e.to);
      if (cid) {
        if (!seenClusterEdge.has(cid)) {
          seenClusterEdge.add(cid);
          addSegEdge(e.from, cid);
        }
        clusteredLeafEdges.push({ edge: e, clusterId: cid });
        continue;
      }
      const ru = rank.get(e.from);
      const rv = rank.get(e.to);
      const chain = [e.from];
      if (rv - ru > 1) {
        let prev = e.from;
        for (let r = ru + 1; r < rv; r += 1) {
          const did = `__d_${ei}_${r}`;
          const ditem = {
            id: did,
            isDummy: true,
            isCluster: false,
            isParkedLeaf: false,
            rank: r,
            size: dummyCross,
            mainSize: nodeMain,
            prioNum: 500,
            tieKey: `${e.from}->${e.to}#${r}`,
            pos: 0,
            center: 0,
            targetCenter: 0,
            weight: 1.8,
          };
          itemsById.set(did, ditem);
          layers[r].push(did);
          addSegEdge(prev, did);
          chain.push(did);
          prev = did;
        }
        addSegEdge(prev, e.to);
      } else {
        addSegEdge(e.from, e.to);
      }
      chain.push(e.to);
      coreChains.push({ edge: e, chain });
    }

    const cmpLayerTie = (ia, ib) => {
      if (ia.isDummy !== ib.isDummy) return ia.isDummy ? 1 : -1;
      if (ia.isParkedLeaf !== ib.isParkedLeaf) return ia.isParkedLeaf ? 1 : -1;
      if (ia.prioNum !== ib.prioNum) return ia.prioNum - ib.prioNum;
      return ia.tieKey < ib.tieKey ? -1 : (ia.tieKey > ib.tieKey ? 1 : 0);
    };

    for (let r = 0; r < layerCount; r += 1) {
      layers[r].sort((a, b) => cmpLayerTie(itemsById.get(a), itemsById.get(b)));
    }

    // 3. Multi-start crossing minimization + transpose & sifting
    const orderedLayers = minimizeCrossings(layers, itemsById, segIn, segOut, cmpLayerTie);

    // 4. Brandes-Köpf 4-way alignment + compact elastic tightening + spine/corridor straightening
    assignCrossCoordinatesBK(orderedLayers, itemsById, segIn, segOut, nodeGap);
    straightenChainsAndSpines(coreChains, orderedLayers, itemsById, segIn, segOut, nodeGap);

    // Normalize transverse coordinates to start at 0
    let minCross = Infinity;
    let maxCross = -Infinity;
    for (const it of itemsById.values()) {
      if (it.pos < minCross) minCross = it.pos;
      if (it.pos + it.size > maxCross) maxCross = it.pos + it.size;
    }
    if (!Number.isFinite(minCross)) {
      minCross = 0;
      maxCross = nodeCross;
    }
    const crossOffset = isLR ? COMP_PAD_TOP : COMP_PAD_X;
    const mainOffset = isLR ? COMP_PAD_X : COMP_PAD_TOP;
    const crossCenterOf = (id) => crossOffset + (itemsById.get(id).center - minCross);
    const crossStartOf = (id) => crossOffset + (itemsById.get(id).pos - minCross);

    // Precompute adaptive main-axis size per layer (expands cleanly for multi-row leaf clusters)
    const layerMainSize = new Array(layerCount).fill(nodeMain);
    for (const it of itemsById.values()) {
      if (it.mainSize > layerMainSize[it.rank]) layerMainSize[it.rank] = it.mainSize;
    }

    // 5. Orthogonal bus & track assignment per inter-layer channel
    // First compute target entry cross positions (inPorts) for all non-clustered targets
    const inCrossByChain = new Map();
    const inByNode = new Map();
    for (let i = 0; i < coreChains.length; i += 1) {
      const ch = coreChains[i];
      const v = ch.chain[ch.chain.length - 1];
      const prevId = ch.chain[ch.chain.length - 2];
      if (!inByNode.has(v)) inByNode.set(v, []);
      inByNode.get(v).push({ idx: i, sortVal: crossCenterOf(prevId), other: ch.edge.from });
    }
    for (const [vid, list] of inByNode.entries()) {
      list.sort((a, b) => (a.sortVal !== b.sortVal ? a.sortVal - b.sortVal : (a.other < b.other ? -1 : 1)));
      const vStart = crossStartOf(vid);
      const nIn = list.length;
      for (let i = 0; i < nIn; i += 1) {
        const frac = nIn === 1 ? 0.5 : (0.22 + (0.56 * i) / (nIn - 1));
        inCrossByChain.set(list[i].idx, vStart + nodeCross * frac);
      }
    }

    // Gather horizontal/vertical bus intervals per channel r (between layer r and r + 1)
    const channelBusGroups = Array.from({ length: Math.max(0, layerCount - 1) }, () => new Map());
    const addBusTarget = (r, busKey, srcCross, dstCross) => {
      if (r < 0 || r >= channelBusGroups.length) return;
      if (Math.abs(srcCross - dstCross) < 1.25) return; // Straight vertical/horizontal pass-through needs no track
      const mp = channelBusGroups[r];
      let grp = mp.get(busKey);
      if (!grp) {
        grp = { key: busKey, src: srcCross, dsts: [dstCross], lo: Math.min(srcCross, dstCross), hi: Math.max(srcCross, dstCross) };
        mp.set(busKey, grp);
      } else {
        grp.dsts.push(dstCross);
        if (srcCross < grp.lo) grp.lo = srcCross;
        if (srcCross > grp.hi) grp.hi = srcCross;
        if (dstCross < grp.lo) grp.lo = dstCross;
        if (dstCross > grp.hi) grp.hi = dstCross;
      }
    };

    for (let i = 0; i < coreChains.length; i += 1) {
      const chain = coreChains[i].chain;
      for (let k = 0; k < chain.length - 1; k += 1) {
        const uId = chain[k];
        const vId = chain[k + 1];
        const r = itemsById.get(uId).rank;
        const srcC = crossCenterOf(uId);
        const dstC = k === chain.length - 2 ? inCrossByChain.get(i) : crossCenterOf(vId);
        const busKey = k === 0 ? `src:${uId}` : `dum:${uId}`;
        addBusTarget(r, busKey, srcC, dstC);
      }
    }

    // Register leaf-cluster targets into the parent's shared bus in channel (cluster.rank - 1)
    for (const cl of clustersById.values()) {
      const r = cl.rank - 1;
      const srcC = crossCenterOf(cl.parentId);
      const clStart = crossStartOf(cl.id);
      for (let idx = 0; idx < cl.memberIds.length; idx += 1) {
        const cSlot = idx % cl.crossCount;
        const mSlot = Math.floor(idx / cl.crossCount);
        const targetC = mSlot === 0
          ? (clStart + cSlot * cl.crossStep + LEAF_GUTTER + nodeCross / 2)
          : (clStart + cSlot * cl.crossStep + 9);
        addBusTarget(r, `src:${cl.parentId}`, srcC, targetC);
      }
    }

    const channelTrackInfo = [];
    const channelGap = [];
    for (let r = 0; r < channelBusGroups.length; r += 1) {
      const segs = Array.from(channelBusGroups[r].values());
      const info = assignChannelTracks(segs, 12);
      channelTrackInfo.push(info);
      // Expand channel cleanly when many crossing tracks coexist so tracks never crowd
      const needed = info.trackCount <= 1 ? baseRankGap : Math.max(baseRankGap, 38 + info.trackCount * 13);
      channelGap.push(needed);
    }

    // Compute exact main-axis start/end coordinates for every layer
    const layerMainStart = new Array(layerCount);
    const layerMainEnd = new Array(layerCount);
    let mCursor = mainOffset;
    for (let r = 0; r < layerCount; r += 1) {
      layerMainStart[r] = mCursor;
      layerMainEnd[r] = mCursor + layerMainSize[r];
      mCursor = layerMainEnd[r] + (r < channelGap.length ? channelGap[r] : 0);
    }
    const mainSpan = layerCount > 0 ? (layerMainEnd[layerCount - 1] - mainOffset) : nodeMain;
    const crossSpan = maxCross - minCross;

    const channelTrackMain = (r, busKey) => {
      const info = channelTrackInfo[r];
      const m0 = layerMainEnd[r];
      const gap = channelGap[r];
      const safePad = 18;
      if (!info || info.trackCount <= 1) return m0 + gap * 0.5;
      const tIdx = info.trackOf.get(busKey) ?? 0;
      const usable = Math.max(1, gap - safePad * 2);
      return m0 + safePad + ((tIdx + 0.5) / info.trackCount) * usable;
    };

    const mkPt = (mainCoord, crossCoord) => (isLR ? { x: mainCoord, y: crossCoord } : { x: crossCoord, y: mainCoord });

    // Place all real nodes (regular + leaf-cluster members)
    const nodePositions = new Map();
    for (const it of itemsById.values()) {
      if (it.isDummy || it.isCluster) continue;
      const cLocal = crossStartOf(it.id);
      const mLocal = layerMainStart[it.rank];
      const x = isLR ? mLocal : cLocal;
      const y = isLR ? cLocal : mLocal;
      nodePositions.set(it.id, { x, y, w: NODE_W, h: NODE_H, rank: it.rank });
    }

    const leafSlotMeta = new Map();
    for (const cl of clustersById.values()) {
      const clCrossStart = crossStartOf(cl.id);
      const clMainStart = layerMainStart[cl.rank];
      for (let idx = 0; idx < cl.memberIds.length; idx += 1) {
        const lid = cl.memberIds[idx];
        const cSlot = idx % cl.crossCount;
        const mSlot = Math.floor(idx / cl.crossCount);
        const cardCross = clCrossStart + cSlot * cl.crossStep + LEAF_GUTTER;
        const cardMain = clMainStart + mSlot * cl.mainStep;
        const gutterCross = clCrossStart + cSlot * cl.crossStep + 9;
        const x = isLR ? cardMain : cardCross;
        const y = isLR ? cardCross : cardMain;
        nodePositions.set(lid, { x, y, w: NODE_W, h: NODE_H, rank: cl.rank });
        leafSlotMeta.set(lid, {
          clusterId: cl.id,
          cSlot,
          mSlot,
          cardCrossCenter: cardCross + nodeCross / 2,
          cardMainStart: cardMain,
          gutterCross,
        });
      }
    }

    // Route regular & multi-layer core edges through strict orthogonal bus + vertical/horizontal dummy corridors
    const routedCoreEdges = [];
    for (let i = 0; i < coreChains.length; i += 1) {
      const { edge, chain } = coreChains[i];
      const uPos = nodePositions.get(edge.from);
      const vPos = nodePositions.get(edge.to);
      if (!uPos || !vPos) continue;
      const srcExitMain = isLR ? (uPos.x + uPos.w) : (uPos.y + uPos.h);
      const dstEntryMain = isLR ? vPos.x : vPos.y;
      const dstCross = inCrossByChain.get(i);

      const pts = [mkPt(srcExitMain, crossCenterOf(edge.from))];
      for (let k = 0; k < chain.length - 1; k += 1) {
        const uId = chain[k];
        const vId = chain[k + 1];
        const r = itemsById.get(uId).rank;
        const srcC = crossCenterOf(uId);
        const dstC = k === chain.length - 2 ? dstCross : crossCenterOf(vId);
        const nextMainEntry = k === chain.length - 2 ? dstEntryMain : layerMainStart[r + 1];

        if (Math.abs(srcC - dstC) >= 1.25) {
          const busKey = k === 0 ? `src:${uId}` : `dum:${uId}`;
          const trackM = channelTrackMain(r, busKey);
          pts.push(mkPt(trackM, srcC));
          pts.push(mkPt(trackM, dstC));
        }

        if (k < chain.length - 2) {
          // Two-endpoint straight corridor across intermediate layer r + 1 (guaranteed zero card piercing)
          pts.push(mkPt(nextMainEntry, dstC));
          pts.push(mkPt(layerMainEnd[r + 1], dstC));
        } else {
          pts.push(mkPt(nextMainEntry, dstC));
        }
      }

      routedCoreEdges.push({
        from: edge.from,
        to: edge.to,
        redundant: false,
        orthogonal: true,
        points: pts,
      });
    }

    // Route clustered leaf edges via shared parent bus + per-column/row clean gutter corridor
    for (const item of clusteredLeafEdges) {
      const { edge, clusterId } = item;
      const uPos = nodePositions.get(edge.from);
      const slot = leafSlotMeta.get(edge.to);
      const cl = clustersById.get(clusterId);
      if (!uPos || !slot || !cl) continue;
      const r = cl.rank - 1;
      const srcExitMain = isLR ? (uPos.x + uPos.w) : (uPos.y + uPos.h);
      const srcC = crossCenterOf(edge.from);
      const trackM = channelTrackMain(r, `src:${edge.from}`);
      const pts = [mkPt(srcExitMain, srcC)];

      if (slot.mSlot === 0) {
        if (Math.abs(srcC - slot.cardCrossCenter) >= 1.25) {
          pts.push(mkPt(trackM, srcC));
          pts.push(mkPt(trackM, slot.cardCrossCenter));
        }
        pts.push(mkPt(slot.cardMainStart, slot.cardCrossCenter));
      } else {
        const entryTurnMain = slot.cardMainStart - Math.round(LEAF_MAIN_GAP / 2);
        if (Math.abs(srcC - slot.gutterCross) >= 1.25) {
          pts.push(mkPt(trackM, srcC));
          pts.push(mkPt(trackM, slot.gutterCross));
        }
        pts.push(mkPt(entryTurnMain, slot.gutterCross));
        pts.push(mkPt(entryTurnMain, slot.cardCrossCenter));
        pts.push(mkPt(slot.cardMainStart, slot.cardCrossCenter));
      }

      routedCoreEdges.push({
        from: edge.from,
        to: edge.to,
        redundant: false,
        orthogonal: true,
        points: pts,
      });
    }

    // Build gentle bowed overlay curves for redundant edges (zero layout impact)
    const routedRedundantEdges = [];
    for (let i = 0; i < comp.redundantEdges.length; i += 1) {
      const e = comp.redundantEdges[i];
      const pu = nodePositions.get(e.from);
      const pv = nodePositions.get(e.to);
      if (!pu || !pv) continue;
      const start = isLR ? { x: pu.x + pu.w, y: pu.y + pu.h * 0.5 } : { x: pu.x + pu.w * 0.5, y: pu.y + pu.h };
      const end = isLR ? { x: pv.x, y: pv.y + pv.h * 0.5 } : { x: pv.x + pv.w * 0.5, y: pv.y };
      const bow = (i % 2 === 0 ? 1 : -1) * (28 + (i % 4) * 10);
      const mid = isLR
        ? { x: (start.x + end.x) / 2, y: (start.y + end.y) / 2 + bow }
        : { x: (start.x + end.x) / 2 + bow, y: (start.y + end.y) / 2 };
      routedRedundantEdges.push({
        from: e.from,
        to: e.to,
        redundant: true,
        orthogonal: false,
        points: [start, mid, end],
      });
    }

    const width = (isLR ? mainSpan : crossSpan) + COMP_PAD_X * 2;
    const height = (isLR ? crossSpan : mainSpan) + COMP_PAD_TOP + COMP_PAD_BOTTOM;

    return {
      compId: comp.id,
      direction: dir,
      layerCount,
      width,
      height,
      nodePositions,
      coreEdges: routedCoreEdges,
      redundantEdges: routedRedundantEdges,
    };
  }

  function simplifyOrthogonalPoints(pts) {
    const dedup = [];
    for (let i = 0; i < pts.length; i += 1) {
      const p = pts[i];
      const prev = dedup[dedup.length - 1];
      if (!prev || Math.hypot(p.x - prev.x, p.y - prev.y) > 0.25) dedup.push(p);
    }
    if (dedup.length <= 2) return dedup;
    const out = [dedup[0]];
    for (let i = 1; i < dedup.length - 1; i += 1) {
      const a = out[out.length - 1];
      const b = dedup[i];
      const c = dedup[i + 1];
      const sameX = Math.abs(a.x - b.x) < 0.25 && Math.abs(b.x - c.x) < 0.25;
      const sameY = Math.abs(a.y - b.y) < 0.25 && Math.abs(b.y - c.y) < 0.25;
      if (sameX || sameY) continue;
      out.push(b);
    }
    out.push(dedup[dedup.length - 1]);
    return out;
  }

  function buildEdgeSvgPath(points, direction, offsetX, offsetY, orthogonal) {
    if (!points || points.length < 2) return "";
    const isLR = direction === "LR";
    const rawPts = points.map((p) => ({ x: p.x + offsetX, y: p.y + offsetY }));

    if (orthogonal) {
      const pts = simplifyOrthogonalPoints(rawPts);
      if (pts.length < 2) return "";
      if (pts.length === 2) {
        return `M ${pts[0].x.toFixed(1)} ${pts[0].y.toFixed(1)} L ${pts[1].x.toFixed(1)} ${pts[1].y.toFixed(1)}`;
      }
      const CORNER_R = 7.5;
      let d = `M ${pts[0].x.toFixed(1)} ${pts[0].y.toFixed(1)}`;
      for (let i = 1; i < pts.length - 1; i += 1) {
        const prev = pts[i - 1];
        const cur = pts[i];
        const next = pts[i + 1];
        const dx1 = cur.x - prev.x;
        const dy1 = cur.y - prev.y;
        const dx2 = next.x - cur.x;
        const dy2 = next.y - cur.y;
        const len1 = Math.hypot(dx1, dy1);
        const len2 = Math.hypot(dx2, dy2);
        const r = Math.min(CORNER_R, len1 * 0.42, len2 * 0.42);
        if (r < 0.5) {
          d += ` L ${cur.x.toFixed(1)} ${cur.y.toFixed(1)}`;
        } else {
          const bx = cur.x - (dx1 / len1) * r;
          const by = cur.y - (dy1 / len1) * r;
          const ax = cur.x + (dx2 / len2) * r;
          const ay = cur.y + (dy2 / len2) * r;
          d += ` L ${bx.toFixed(1)} ${by.toFixed(1)} Q ${cur.x.toFixed(1)} ${cur.y.toFixed(1)}, ${ax.toFixed(1)} ${ay.toFixed(1)}`;
        }
      }
      const last = pts[pts.length - 1];
      d += ` L ${last.x.toFixed(1)} ${last.y.toFixed(1)}`;
      return d;
    }

    const pts = rawPts;
    if (pts.length === 2) {
      const a = pts[0];
      const b = pts[1];
      if (isLR) {
        const dx = Math.max(22, Math.abs(b.x - a.x) * 0.48);
        return `M ${a.x.toFixed(1)} ${a.y.toFixed(1)} C ${(a.x + dx).toFixed(1)} ${a.y.toFixed(1)}, ${(b.x - dx).toFixed(1)} ${b.y.toFixed(1)}, ${b.x.toFixed(1)} ${b.y.toFixed(1)}`;
      }
      const dy = Math.max(22, Math.abs(b.y - a.y) * 0.48);
      return `M ${a.x.toFixed(1)} ${a.y.toFixed(1)} C ${a.x.toFixed(1)} ${(a.y + dy).toFixed(1)}, ${b.x.toFixed(1)} ${(b.y - dy).toFixed(1)}, ${b.x.toFixed(1)} ${b.y.toFixed(1)}`;
    }

    // Smooth curved fallback for bowed redundant edges
    let d = `M ${pts[0].x.toFixed(1)} ${pts[0].y.toFixed(1)}`;
    for (let i = 0; i < pts.length - 1; i += 1) {
      const p0 = pts[Math.max(0, i - 1)];
      const p1 = pts[i];
      const p2 = pts[i + 1];
      const p3 = pts[Math.min(pts.length - 1, i + 2)];
      let cp1x;
      let cp1y;
      let cp2x;
      let cp2y;

      if (i === 0) {
        if (isLR) {
          const span = Math.max(18, Math.abs(p2.x - p1.x) * 0.45);
          cp1x = p1.x + span;
          cp1y = p1.y;
        } else {
          const span = Math.max(18, Math.abs(p2.y - p1.y) * 0.45);
          cp1x = p1.x;
          cp1y = p1.y + span;
        }
      } else {
        cp1x = p1.x + (p2.x - p0.x) * 0.24;
        cp1y = p1.y + (p2.y - p0.y) * 0.24;
      }

      if (i === pts.length - 2) {
        if (isLR) {
          const span = Math.max(18, Math.abs(p2.x - p1.x) * 0.45);
          cp2x = p2.x - span;
          cp2y = p2.y;
        } else {
          const span = Math.max(18, Math.abs(p2.y - p1.y) * 0.45);
          cp2x = p2.x;
          cp2y = p2.y - span;
        }
      } else {
        cp2x = p2.x - (p3.x - p1.x) * 0.24;
        cp2y = p2.y - (p3.y - p1.y) * 0.24;
      }

      d += ` C ${cp1x.toFixed(1)} ${cp1y.toFixed(1)}, ${cp2x.toFixed(1)} ${cp2y.toFixed(1)}, ${p2.x.toFixed(1)} ${p2.y.toFixed(1)}`;
    }
    return d;
  }

  // Seven canonical DAG primary states (orthogonal rework/sub-phase cues live in badge tag & footer)
  function statusVisualMeta(node) {
    const b = node.bucket;
    if (b === "escalated" || b === "manual_acceptance") return { cls: "st-escalated", badge: "需处理" };
    if (b === "active" || b === "verifying") return { cls: "st-active", badge: "执行中" };
    if (b === "ready") return { cls: "st-ready", badge: "待开发" };
    if (b === "reviewing" || b === "evidence_wait" || b === "review_queued" || b === "awaiting_unknown") {
      return { cls: "st-review", badge: "验收中" };
    }
    if (b === "blocked" || b === "parked") return { cls: "st-blocked", badge: "已阻塞" };
    if (b === "done") return { cls: "st-done", badge: "已完成" };
    return { cls: "st-pending", badge: "等依赖" };
  }

  function statusSubDetail(node) {
    const b = node.bucket;
    if (b === "active" || b === "verifying") {
      if (node.leaseExpired) return "租约到期";
      if (node.state === "verifying") return "验证中";
      return "";
    }
    if (b === "escalated") return node.escKind === "signoff" ? "需你确认" : "需你决策";
    if (b === "manual_acceptance") return "人工验收";
    if (b === "reviewing") return "AI 复审中";
    if (b === "review_queued") return "排队等待 AI 复审";
    if (b === "evidence_wait") return "等运行证据";
    if (b === "awaiting_unknown") return "状态待核实";
    if (b === "parked") return node.bucketLabel === "已归拢" ? "已归拢" : "远期搁置";
    if (b === "blocked") return "外部阻塞";
    return "";
  }

  function createController(opts) {
    const container = opts.container;
    const cards = opts.cards || [];
    const onSelect = opts.onSelect || (() => {});
    const onClearSelection = opts.onClearSelection || (() => {});
    const onClearFilters = opts.onClearFilters || (() => {});
    const onClearSearch = opts.onClearSearch || (() => {});
    const onBeforeSearchStep = typeof opts.onBeforeSearchStep === "function" ? opts.onBeforeSearchStep : null;
    const onScopeChange = opts.onScopeChange || (() => {});
    const onRequestSync = typeof opts.onRequestSync === "function" ? opts.onRequestSync : null;
    const getNowSec = typeof opts.getNowSec === "function" ? opts.getNowSec : null;

    let allNodes = extractNodesFromCards(cards);
    const mobile = () => container.closest("#mobile-dag") !== null;
    let renderedMobile = false;
    const cameraKey = () =>
      "dcp_dag_camera:" + (document.body?.dataset?.activeProject || "") + ":" + (mobile() ? "m:" : "d:") + state.viewFilter;

    function saveCameraState() {
      if (!state.mounted || container.classList.contains("hidden")) return;
      const hasFrames = !!(state.world && state.world.compFrames && state.world.compFrames.length);
      const vis = hasFrames ? getVisibleCanvasRect() : { width: 0, height: 0 };
      const camera = {
        scope: state.scopeMode,
        direction: state.direction,
        showRedundant: !!state.showRedundant,
        trayOpen: !!state.trayOpen,
        scale: state.scale,
        width: hasFrames ? state.world.width : 0,
        height: hasFrames ? state.world.height : 0,
        x: hasFrames && state.scale > 0 ? (vis.width / 2 - state.tx) / state.scale : null,
        y: hasFrames && state.scale > 0 ? (vis.height / 2 - state.ty) / state.scale : null,
      };
      try { sessionStorage.setItem(cameraKey(), JSON.stringify(camera)); } catch (_) {}
    }
    const saveMobileCamera = saveCameraState;
    if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
      window.addEventListener("pagehide", saveCameraState);
    }

    const state = {
      mounted: false,
      scopeMode: "open", // "open" | "open_deps" | "all"
      direction: "TB", // "TB" (default) | "LR"
      showRedundant: false,
      showMinimap: true,
      viewFilter: "tasks",
      isSubFiltering: false,
      filterStatusVal: "all",
      matchedIds: null, // Set<string> | null
      searchQuery: "",
      searchResults: [], // Ranked task IDs across all scopes in active view
      searchTargetId: null,
      searchIndex: -1,
      selectedId: null,
      tabStop: null,
      hoveredId: null,
      recentFocusId: null,
      escalatedCycleIdx: -1,
      reworkCycleIdx: -1,
      activeCycleIdx: -1,
      highlightCycleIdx: -1,
      model: null,
      world: null, // { width, height, compFrames[], nodeRects: Map, edgeEls: [], nodeEls: Map }
      tx: 0,
      ty: 0,
      scale: 1,
      cameraMoveSeq: 0,
      hasInitializedViewport: false,
      trayOpen: false,
      isPointerActive: false,
      liveSyncMode: "live", // "live" | "syncing" | "synced" | "stale"
      liveSyncLabel: "实时同步",
    };

    let toolbarEl = null, noticeBarEl = null, cycleWarnEl = null, stageEl = null, canvasWrapEl = null;
    let svgRootEl = null, viewportGEl = null, minimapWrapEl = null, minimapSvgEl = null;
    let minimapMatchLayerEl = null, minimapVpRectEl = null, trayDetailsEl = null, trayToggleBtnEl = null;
    let resizeObserver = null, zoomLabelEl = null, matchCounterEl = null, liveSyncBtnEl = null;
    let recentFocusTimer = null, searchNavEl = null, searchStatusEl = null;
    let searchPrevBtn = null, searchNextBtn = null, searchClearBtn = null;
    const activeTimerRefs = new Map(); // Active SVG nodes with live elapsed pill

    function resolveNodeElapsed(node, nowSecOverride) {
      if (!node || node.bucket !== "active") return "";
      const nowRef = Number.isFinite(Number(nowSecOverride))
        ? Number(nowSecOverride)
        : (getNowSec ? getNowSec() : null);
      if (node.claimedAt !== null && Number.isFinite(nowRef) && nowRef > 0) {
        return formatElapsedShort(nowRef - node.claimedAt);
      }
      if (node.elapsed) return node.elapsed;
      if (node.claimedAt !== null) return formatElapsedShort(Date.now() / 1000 - node.claimedAt);
      return "";
    }

    function buildNodeMetaText(node, visMeta, doneDeps, unmetDeps, elapsedText, nowSec) {
      const isHighlighted = !!node.highlighted;
      const hlBadgeText = isHighlighted ? (node.highlightLabel || "关键节点") : "";
      const subDetail = statusSubDetail(node);
      const statusSummary = visMeta.badge + (node.rework ? " · 返工" : "") + (subDetail ? `（${subDetail}）` : "");
      const ariaBits = [node.idText, node.title, statusSummary];
      if (node.assignee) {
        ariaBits.push(node.leaseExpired ? `记录执行者 ${node.assignee}（租约已到期，待核实）` : `当前执行者 ${node.assignee}`);
      }
      if (elapsedText) {
        ariaBits.push(node.leaseExpired ? `已持续 ${elapsedText}` : `已执行 ${elapsedText}`);
      }
      if (isHighlighted) {
        ariaBits.push(`关键标记 ${hlBadgeText}`);
      }

      const tipLines = [`${node.idText} · ${node.title}`, `状态：${statusSummary}`];
      if (isHighlighted) {
        tipLines.push(`关键标记：★ ${hlBadgeText}`);
      }
      if (node.assignee) {
        tipLines.push(node.leaseExpired ? `记录执行者（租约已到期，待核实）：${node.assignee}` : `当前执行者：${node.assignee}`);
      } else if (node.leaseExpired) {
        tipLines.push("租约已到期，待核实");
      }
      if (elapsedText) {
        tipLines.push(buildElapsedTooltip(node.claimedAt, elapsedText, {
          approx: node.elapsedApprox,
          expired: node.leaseExpired,
          nowSec,
        }));
      }
      if (doneDeps > 0 || unmetDeps > 0) {
        tipLines.push(`直接前置：已完成 ${doneDeps} / 未完成 ${unmetDeps}`);
      }
      if (node.patrolTip) {
        ariaBits.push(`瓶颈 ${node.patrolTip}`);
        tipLines.push(`瓶颈：${node.patrolTip}`);
      }
      if (node.prelandLabel) {
        ariaBits.push(`合入前预审 ${node.prelandLabel}`);
        tipLines.push(node.prelandTip || `合入前预审：${node.prelandLabel}`);
      }
      return {
        ariaLabel: ariaBits.join(" · "),
        tooltip: tipLines.join("\n"),
      };
    }

    function computeElapsedPillMetrics(elapsedText) {
      const w = Math.max(32, Math.ceil(estimateTextWidth(elapsedText, 10, true)) + 12);
      const x = NODE_W - 10 - w;
      return { x, w };
    }

    function getVisibleCanvasRect() {
      if (!canvasWrapEl) return { width: 960, height: 600, overlapRight: 0 };
      const wrapRect = canvasWrapEl.getBoundingClientRect();
      let overlapRight = 0;
      if (!mobile() && document.body.dataset.inspectorOpen === "1") {
        const insp = document.getElementById("inspector-pane");
        if (insp) {
          const ir = insp.getBoundingClientRect();
          if (ir.width > 0 && ir.left < wrapRect.right && ir.right > wrapRect.left) {
            overlapRight = Math.max(0, wrapRect.right - ir.left);
          }
        }
      }
      return {
        width: Math.max(240, wrapRect.width - overlapRight),
        height: Math.max(mobile() ? 1 : 200, wrapRect.height),
        fullWidth: Math.max(240, wrapRect.width),
        fullHeight: Math.max(200, wrapRect.height),
        overlapRight,
      };
    }

    function applyTransform() {
      state.cameraMoveSeq += 1;
      if (viewportGEl) {
        viewportGEl.setAttribute("transform", `translate(${state.tx.toFixed(1)}, ${state.ty.toFixed(1)}) scale(${state.scale.toFixed(4)})`);
      }
      if (canvasWrapEl && mobile()) {
        canvasWrapEl.classList.toggle("dag-compact", state.scale < 0.8);
        canvasWrapEl.classList.toggle("dag-overview", state.scale < 0.5);
      }
      if (zoomLabelEl) {
        zoomLabelEl.textContent = Math.round(state.scale * 100) + "%";
      }
      updateMinimapViewport();
    }

    function updateMinimapViewport() {
      if (!minimapVpRectEl || !state.world || !canvasWrapEl || !state.showMinimap) return;
      const vis = getVisibleCanvasRect();
      const vx = -state.tx / state.scale;
      const vy = -state.ty / state.scale;
      const vw = vis.width / state.scale;
      const vh = vis.height / state.scale;
      const clampedX = Math.max(0, Math.min(state.world.width, vx));
      const clampedY = Math.max(0, Math.min(state.world.height, vy));
      const clampedW = Math.max(24, Math.min(state.world.width - clampedX, vw - Math.max(0, -vx)));
      const clampedH = Math.max(24, Math.min(state.world.height - clampedY, vh - Math.max(0, -vy)));
      minimapVpRectEl.setAttribute("x", clampedX.toFixed(1));
      minimapVpRectEl.setAttribute("y", clampedY.toFixed(1));
      minimapVpRectEl.setAttribute("width", clampedW.toFixed(1));
      minimapVpRectEl.setAttribute("height", clampedH.toFixed(1));
    }

    function fitBox(box, maxScaleCap, minScaleFloor) {
      if (!box) return;
      const vis = getVisibleCanvasRect();
      const pad = 28;
      const sx = Math.max(1, vis.width - pad * 2) / Math.max(1, box.w);
      const sy = Math.max(1, vis.height - pad * 2) / Math.max(1, box.h);
      let s = Math.min(sx, sy);
      if (typeof maxScaleCap === "number") s = Math.min(s, maxScaleCap);
      if (typeof minScaleFloor === "number") s = Math.max(s, minScaleFloor);
      state.scale = Math.min(MAX_SCALE, s);
      state.tx = (vis.width - box.w * state.scale) / 2 - box.x * state.scale;
      state.ty = (vis.height - box.h * state.scale) / 2 - box.y * state.scale;
      applyTransform();
    }

    function setReadableInitialViewport() {
      if (!state.world || state.world.compFrames.length === 0) return;
      if (canvasWrapEl && canvasWrapEl.getBoundingClientRect().width < 80) {
        state.hasInitializedViewport = false;
        return;
      }
      const vis = getVisibleCanvasRect();
      const firstFrame = state.world.compFrames[0];
      if (mobile()) {
        const active = allNodes.find(n => n.bucket === "active" && state.world.nodeRects.has(n.id));
        const first = active?.id || state.world.nodeRects.keys().next().value;
        state.scale = 1;
        state.hasInitializedViewport = true;
        panToNode(first, { center: true });
        return;
      }
      // Readable initial scale (0.78..1.0): never shrink a 13-layer graph into unreadable microscopic text
      const fitWidthScale = (vis.width - 48) / Math.max(1, firstFrame.w);
      const readableScale = Math.max(0.76, Math.min(1.0, fitWidthScale));
      state.scale = readableScale;

      // Center horizontally on first component and align top
      state.tx = Math.max(20, (vis.width - firstFrame.w * state.scale) / 2) - firstFrame.x * state.scale;
      state.ty = 20 - firstFrame.y * state.scale;

      // Bring the highest-signal focus node (active -> escalated -> rework) cleanly into
      // the visible canvas area above the bottom-left legend overlay.
      const bottomSafe = mobile() ? 16 : 52;
      const usableH = Math.max(180, vis.height - bottomSafe);
      const priorityNode =
        firstFrame.comp.nodes.find((n) => n.bucket === "active") ||
        firstFrame.comp.nodes.find((n) => n.bucket === "escalated") ||
        firstFrame.comp.nodes.find((n) => n.rework && !isTerminalNode(n));
      if (priorityNode && state.world.nodeRects.has(priorityNode.id)) {
        const nr = state.world.nodeRects.get(priorityNode.id);
        const screenY = nr.y * state.scale + state.ty;
        if (screenY + nr.h * state.scale > usableH * 0.78) {
          state.ty = Math.min(20 - firstFrame.y * state.scale, usableH * 0.4 - (nr.y + nr.h / 2) * state.scale);
        }
        const padX = 24;
        const screenX = nr.x * state.scale + state.tx;
        const screenRight = (nr.x + nr.w) * state.scale + state.tx;
        if (screenX < padX) {
          state.tx += padX - screenX;
        } else if (screenRight > vis.width - padX) {
          state.tx -= screenRight - (vis.width - padX);
        }
      }
      state.hasInitializedViewport = true;
      applyTransform();
    }

    function isNodeVisibleInViewport(taskId) {
      if (!state.world || !state.world.nodeRects.has(taskId)) return false;
      const nr = state.world.nodeRects.get(taskId);
      const vis = getVisibleCanvasRect();
      if (!(vis.width > 0) || !(vis.height > 0)) return false;
      const bottomSafe = mobile() ? 12 : 48;
      const left = nr.x * state.scale + state.tx;
      const right = (nr.x + nr.w) * state.scale + state.tx;
      const top = nr.y * state.scale + state.ty;
      const bottom = (nr.y + nr.h) * state.scale + state.ty;
      const visW = Math.max(0, Math.min(right, vis.width - 12) - Math.max(left, 12));
      const visH = Math.max(0, Math.min(bottom, Math.max(80, vis.height - bottomSafe)) - Math.max(top, 12));
      const nodeW = Math.max(1, right - left);
      const nodeH = Math.max(1, bottom - top);
      return visW / nodeW >= 0.6 && visH / nodeH >= 0.6;
    }

    function panToNode(taskId, optsPan) {
      const po = optsPan || {};
      if (!state.world || !state.world.nodeRects.has(taskId)) return false;
      const nr = state.world.nodeRects.get(taskId);
      const vis = getVisibleCanvasRect();
      const bottomReserve = mobile() ? 16 : 48;
      if (po.center) {
        if (mobile() && state.scale < 1) state.scale = 1;
        else if (state.scale < 0.72) state.scale = 0.9;
        // Keep the full card readable inside narrow canvases (e.g. beside an open Inspector drawer)
        if (vis.width > 0 && nr.w * state.scale > vis.width - 24) {
          state.scale = Math.max(MIN_SCALE, (vis.width - 24) / Math.max(1, nr.w));
        }
        state.tx = vis.width / 2 - (nr.x + nr.w / 2) * state.scale;
        let targetTy = vis.height / 2 - (nr.y + nr.h / 2) * state.scale;
        const centeredBottom = targetTy + (nr.y + nr.h) * state.scale;
        const maxSafeBottom = vis.height - bottomReserve;
        if (centeredBottom > maxSafeBottom) {
          targetTy = Math.max(12 - nr.y * state.scale, targetTy - (centeredBottom - maxSafeBottom));
        }
        state.ty = targetTy;
        applyTransform();
        if (po.ensureCanvasVisible && canvasWrapEl && typeof canvasWrapEl.scrollIntoView === "function") {
          canvasWrapEl.scrollIntoView({ behavior: "smooth", block: "center" });
        }
        return true;
      }
      // Minimal pan ONLY when selected node is occluded by Inspector, legend, or outside visible canvas
      const margin = 24;
      const bottomLimit = Math.max(margin + 60, vis.height - (mobile() ? 24 : 58));
      const left = nr.x * state.scale + state.tx;
      const right = (nr.x + nr.w) * state.scale + state.tx;
      const top = nr.y * state.scale + state.ty;
      const bottom = (nr.y + nr.h) * state.scale + state.ty;
      let dx = 0;
      let dy = 0;
      if (right > vis.width - margin) dx = (vis.width - margin) - right;
      if (left + dx < margin) dx = margin - left;
      if (bottom > bottomLimit) dy = bottomLimit - bottom;
      if (top + dy < margin) dy = margin - top;
      if (Math.abs(dx) > 1 || Math.abs(dy) > 1) {
        state.tx += dx;
        state.ty += dy;
        applyTransform();
      }
      return true;
    }

    function computeAncestry(focusId) {
      const upNodes = new Set();
      const downNodes = new Set();
      const upEdges = new Set();
      const downEdges = new Set();
      if (!focusId || !state.model) return { upNodes, downNodes, upEdges, downEdges };

      const qUp = [focusId];
      const visUp = new Set([focusId]);
      while (qUp.length > 0) {
        const cur = qUp.shift();
        for (const p of state.model.scopeIn.get(cur) || []) {
          upEdges.add(p + "->" + cur);
          if (!visUp.has(p)) {
            visUp.add(p);
            upNodes.add(p);
            qUp.push(p);
          }
        }
      }
      const qDown = [focusId];
      const visDown = new Set([focusId]);
      while (qDown.length > 0) {
        const cur = qDown.shift();
        for (const c of state.model.scopeOut.get(cur) || []) {
          downEdges.add(cur + "->" + c);
          if (!visDown.has(c)) {
            visDown.add(c);
            downNodes.add(c);
            qDown.push(c);
          }
        }
      }
      return { upNodes, downNodes, upEdges, downEdges };
    }

    function computeRankedSearchResults(query, matchedIds) {
      const q = String(query || "").trim().toLowerCase();
      if (!q || !state.model) return [];
      const scopeSet = state.model.scopeSet;
      const scored = [];
      for (const n of state.model.rawNodeById.values()) {
        if (state.viewFilter === "goal" && n.scope !== "goal") continue;
        if (matchedIds instanceof Set && !matchedIds.has(n.id)) continue;
        const idL = n.id.toLowerCase();
        const idTextL = (n.idText || "").toLowerCase();
        const aliasTokens = (n.aliases || "").toLowerCase().split(/\s+/).filter(Boolean);
        const titleL = (n.title || "").toLowerCase();
        let tier = 5;
        if (idL === q) tier = 0;
        else if (idTextL === q || aliasTokens.includes(q)) tier = 1;
        else if (idL.startsWith(q) || idTextL.startsWith(q) || aliasTokens.some((a) => a.startsWith(q))) tier = 2;
        else if (idL.includes(q) || idTextL.includes(q) || aliasTokens.some((a) => a.includes(q))) tier = 3;
        else if (titleL.includes(q)) tier = 4;
        scored.push({
          node: n,
          tier,
          inScope: scopeSet.has(n.id) ? 0 : 1,
          terminal: isTerminalNode(n) ? 1 : 0,
        });
      }
      scored.sort((a, b) => {
        if (a.tier !== b.tier) return a.tier - b.tier;
        if (a.tier > 1 && a.inScope !== b.inScope) return a.inScope - b.inScope;
        if (a.terminal !== b.terminal) return a.terminal - b.terminal;
        return cmpTask(a.node, b.node);
      });
      return scored.map((entry) => entry.node.id);
    }

    function updateMinimapMatchLayer() {
      if (!minimapMatchLayerEl || !state.world) return;
      minimapMatchLayerEl.textContent = "";
      const hasFilter = !!(state.isSubFiltering && state.matchedIds);
      const targetId = state.searchTargetId;
      if (!hasFilter && !targetId) return;
      const targetRects = [];
      for (const [id, r] of state.world.nodeRects.entries()) {
        const isTarget = !!(targetId && id === targetId);
        const isHit = hasFilter && state.matchedIds.has(id);
        if (!isTarget && !isHit) continue;
        if (isTarget) {
          targetRects.push(r);
          continue;
        }
        minimapMatchLayerEl.appendChild(svgEl("rect", {
          class: "dag-mm-match-ring",
          x: (r.x - 16).toFixed(1),
          y: (r.y - 16).toFixed(1),
          width: (r.w + 32).toFixed(1),
          height: (r.h + 32).toFixed(1),
          rx: 18,
        }));
        minimapMatchLayerEl.appendChild(svgEl("rect", {
          class: "dag-mm-node dag-mm-match-node",
          x: r.x.toFixed(1),
          y: r.y.toFixed(1),
          width: r.w.toFixed(1),
          height: r.h.toFixed(1),
          rx: 6,
        }));
      }
      for (const r of targetRects) {
        minimapMatchLayerEl.appendChild(svgEl("rect", {
          class: "dag-mm-search-target-ring",
          x: (r.x - 24).toFixed(1),
          y: (r.y - 24).toFixed(1),
          width: (r.w + 48).toFixed(1),
          height: (r.h + 48).toFixed(1),
          rx: 22,
        }));
        minimapMatchLayerEl.appendChild(svgEl("rect", {
          class: "dag-mm-node dag-mm-match-node",
          x: r.x.toFixed(1),
          y: r.y.toFixed(1),
          width: r.w.toFixed(1),
          height: r.h.toFixed(1),
          rx: 6,
        }));
      }
    }

    function syncSearchNav() {
      if (!searchNavEl) return;
      const hasQuery = !!state.searchQuery;
      searchNavEl.classList.toggle("hidden", !hasQuery);
      if (!hasQuery) return;
      const total = state.searchResults.length;
      const activeIdx = state.searchTargetId ? state.searchResults.indexOf(state.searchTargetId) : -1;
      state.searchIndex = activeIdx;
      if (searchStatusEl) {
        if (total === 0) {
          searchStatusEl.textContent = "搜索 0 命中";
        } else if (activeIdx >= 0) {
          const targetNode = state.model?.rawNodeById.get(state.searchTargetId);
          const lbl = targetNode ? targetNode.idText : state.searchTargetId;
          searchStatusEl.textContent = `${activeIdx + 1} / ${total} · ${lbl}`;
        } else {
          const inScopeHits = state.model
            ? state.searchResults.filter((id) => state.model.scopeSet.has(id)).length
            : total;
          searchStatusEl.textContent = inScopeHits === 0 && total > 0
            ? `全部命中 ${total}`
            : `命中 ${total} 项`;
        }
      }
      if (searchPrevBtn) searchPrevBtn.disabled = total === 0;
      if (searchNextBtn) searchNextBtn.disabled = total === 0;
    }

    function syncVisualHighlights() {
      if (!state.world) return;
      const focusId = state.hoveredId || state.selectedId;
      const hasFocusInGraph = !!(focusId && state.world.nodeEls.has(focusId));
      const anc = hasFocusInGraph ? computeAncestry(focusId) : null;
      const hasFilter = !!(state.isSubFiltering && state.matchedIds);
      const hasActiveSearch = !!state.searchQuery;

      for (const [id, gEl] of state.world.nodeEls.entries()) {
        const isSel = id === state.selectedId;
        const isSearchTarget = !!(state.searchTargetId && id === state.searchTargetId);
        const isFocus = hasFocusInGraph && id === focusId;
        const isUp = !!(anc && anc.upNodes.has(id));
        const isDown = !!(anc && anc.downNodes.has(id));
        const filterHit = !hasFilter || state.matchedIds.has(id);

        let dimmed = false;
        if (isSearchTarget) dimmed = false;
        else if (hasActiveSearch && hasFilter && filterHit) dimmed = false;
        else if (hasFocusInGraph && !isFocus && !isUp && !isDown) dimmed = true;
        else if (hasFilter && !filterHit && !isSel) dimmed = true;

        const isRecent = !!(state.recentFocusId && id === state.recentFocusId);
        gEl.classList.toggle("is-selected", isSel);
        if (gEl.getAttribute("aria-pressed") !== String(isSel)) gEl.setAttribute("aria-pressed", String(isSel));
        gEl.classList.toggle("is-search-target", isSearchTarget);
        gEl.classList.toggle("is-recent-focus", isRecent);
        gEl.classList.toggle("is-upstream", isUp);
        gEl.classList.toggle("is-downstream", isDown);
        gEl.classList.toggle("is-filter-match", hasFilter && filterHit);
        gEl.classList.toggle("is-dimmed", dimmed && !isRecent);
      }

      for (const edgeRec of state.world.edgeEls) {
        const key = edgeRec.from + "->" + edgeRec.to;
        const isUp = !!(anc && anc.upEdges.has(key));
        const isDown = !!(anc && anc.downEdges.has(key));
        const touchesSearchTarget = !!(
          state.searchTargetId &&
          (edgeRec.from === state.searchTargetId || edgeRec.to === state.searchTargetId)
        );
        const filterRelated = !hasFilter || (state.matchedIds.has(edgeRec.from) && state.matchedIds.has(edgeRec.to));
        const fromNode = state.model.rawNodeById.get(edgeRec.from);
        const toNode = state.model.rawNodeById.get(edgeRec.to);
        const isActiveTouch = !hasFocusInGraph && !edgeRec.redundant && !!(
          (fromNode && fromNode.bucket === "active") ||
          (toNode && toNode.bucket === "active")
        );
        let dimmed = false;
        if (touchesSearchTarget) dimmed = false;
        else if (hasFocusInGraph && !isUp && !isDown) dimmed = true;
        else if (hasFilter && !filterRelated && !isUp && !isDown) dimmed = true;

        edgeRec.el.classList.toggle("is-upstream", isUp);
        edgeRec.el.classList.toggle("is-downstream", isDown);
        edgeRec.el.classList.toggle("is-active-touch", isActiveTouch && !dimmed);
        edgeRec.el.classList.toggle("is-dimmed", dimmed);
        edgeRec.el.classList.toggle("hidden", edgeRec.redundant && !state.showRedundant);
        if (isUp) edgeRec.el.setAttribute("marker-end", "url(#dag-arrow-up)");
        else if (isDown || (isActiveTouch && !dimmed)) edgeRec.el.setAttribute("marker-end", "url(#dag-arrow-down)");
        else if (edgeRec.redundant) edgeRec.el.setAttribute("marker-end", "url(#dag-arrow-redundant)");
        else edgeRec.el.setAttribute("marker-end", "url(#dag-arrow)");
      }

      // Sync tray card & cycle warning card highlights
      for (const panelEl of [trayDetailsEl, cycleWarnEl]) {
        if (!panelEl || typeof panelEl.querySelectorAll !== "function") continue;
        for (const item of panelEl.querySelectorAll(".dag-tray-card")) {
          const tid = item.dataset.taskId || "";
          const hit = !hasFilter || state.matchedIds.has(tid);
          const isSearchTarget = !!(state.searchTargetId && tid === state.searchTargetId);
          const isRecent = !!(state.recentFocusId && tid === state.recentFocusId);
          item.classList.toggle("is-selected", tid === state.selectedId);
          const pressed = String(tid === state.selectedId);
          if (item.getAttribute("aria-pressed") !== pressed) item.setAttribute("aria-pressed", pressed);
          item.classList.toggle("is-search-target", isSearchTarget);
          item.classList.toggle("is-recent-focus", isRecent);
          item.classList.toggle("is-dimmed", hasFilter && !hit && tid !== state.selectedId && !isSearchTarget && !isRecent);
          item.classList.toggle("is-filter-match", hasFilter && hit);
        }
      }

      updateMinimapMatchLayer();
      syncSearchNav();
      syncMatchCounterAndNotice();
    }

    function syncMatchCounterAndNotice() {
      if (!state.model) return;
      const inScopeTotal = state.model.totals.inScope;
      let hitCount = inScopeTotal;
      if (state.isSubFiltering && state.matchedIds) {
        hitCount = 0;
        for (const id of state.model.scopeSet) {
          if (state.matchedIds.has(id)) hitCount += 1;
        }
      }

      if (matchCounterEl) {
        if (state.isSubFiltering) {
          matchCounterEl.textContent = `命中 ${hitCount} / 范围内 ${inScopeTotal}`;
          matchCounterEl.classList.add("is-filtering");
        } else {
          const t = state.model.totals;
          matchCounterEl.textContent = `${t.connected} 连线 · ${t.isolated} 独立`;
          matchCounterEl.classList.remove("is-filtering");
        }
      }

      if (noticeBarEl) {
        noticeBarEl.textContent = "";
        if (state.isSubFiltering && hitCount === 0 && inScopeTotal > 0) {
          const msg = document.createElement("span");
          const crossScopeHits = state.searchQuery ? state.searchResults.length : 0;
          if (state.filterStatusVal === "done" && state.scopeMode === "open") {
            msg.textContent = "当前范围仅包含未完成任务，筛选「任务已完成」无命中。";
            const switchBtn = document.createElement("button");
            switchBtn.type = "button";
            switchBtn.className = "btn btn-primary btn-xs";
            switchBtn.textContent = "切换到全部";
            switchBtn.addEventListener("click", () => setScopeMode("all"));
            const clearBtn = document.createElement("button");
            clearBtn.type = "button";
            clearBtn.className = "btn btn-subtle btn-xs";
            clearBtn.textContent = "清除筛选";
            clearBtn.addEventListener("click", () => onClearFilters());
            noticeBarEl.append(msg, switchBtn, clearBtn);
          } else if (crossScopeHits > 0 && state.scopeMode !== "all") {
            msg.textContent = `当前范围内无命中，但在「全部」中命中 ${crossScopeHits} 项。`;
            const jumpBtn = document.createElement("button");
            jumpBtn.type = "button";
            jumpBtn.className = "btn btn-primary btn-xs";
            jumpBtn.textContent = "切换到全部并定位";
            jumpBtn.addEventListener("click", () => stepSearch(1));
            const clearBtn = document.createElement("button");
            clearBtn.type = "button";
            clearBtn.className = "btn btn-subtle btn-xs";
            clearBtn.textContent = "清除搜索";
            clearBtn.addEventListener("click", () => onClearSearch());
            noticeBarEl.append(msg, jumpBtn, clearBtn);
          } else {
            msg.textContent = `当前筛选条件下范围内 ${inScopeTotal} 项无命中（保留拓扑上下文）。`;
            const clearBtn = document.createElement("button");
            clearBtn.type = "button";
            clearBtn.className = "btn btn-subtle btn-xs";
            clearBtn.textContent = "清除筛选";
            clearBtn.addEventListener("click", () => onClearFilters());
            noticeBarEl.append(msg, clearBtn);
          }
          noticeBarEl.classList.remove("hidden");
        } else {
          noticeBarEl.classList.add("hidden");
        }
      }
    }

    let keyboardNodes = new Map();

    function collectKeyboardNodes() {
      keyboardNodes.get(state.tabStop)?.setAttribute("tabindex", "-1");
      keyboardNodes = new Map(state.world?.nodeEls);
      for (const panel of [cycleWarnEl, trayDetailsEl]) {
        if (!panel || (panel === trayDetailsEl && !panel.open)) continue;
        for (const card of panel.querySelectorAll(".dag-tray-card")) keyboardNodes.set(card.dataset.taskId, card);
      }
      setTabStop(keyboardNodes.has(state.tabStop) ? state.tabStop : keyboardNodes.keys().next().value);
    }

    function setTabStop(id, focus = false) {
      const target = keyboardNodes.get(id);
      if (!target) return;
      keyboardNodes.get(state.tabStop)?.setAttribute("tabindex", "-1");
      state.tabStop = id;
      target.setAttribute("tabindex", "0");
      if (focus) {
        target.focus({ preventScroll: true });
        if (state.world.nodeEls.has(id)) panToNode(id, { center: false });
        else target.scrollIntoView({ block: "nearest" });
      }
    }

    function bindTaskKeys(el, id) {
      el.addEventListener("focus", () => setTabStop(id));
      el.addEventListener("keydown", ev => {
        if (ev.key === "Enter" || ev.key === " ") {
          ev.preventDefault();
          ev.stopPropagation();
          onSelect(id, el, true);
          return;
        }
        if (!["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Home", "End"].includes(ev.key)) return;
        ev.preventDefault();
        ev.stopPropagation();
        const ids = Array.from(keyboardNodes.keys());
        let index = ids.indexOf(id);
        if (ev.key === "Home") index = 0;
        else if (ev.key === "End") index = ids.length - 1;
        else index += ["ArrowLeft", "ArrowUp"].includes(ev.key) ? -1 : 1;
        setTabStop(ids[Math.max(0, Math.min(ids.length - 1, index))], true);
      });
    }

    function renderNodeSvg(node, rect, model, existing) {
      const visMeta = statusVisualMeta(node);
      const doneDeps = model.doneDepCountById.get(node.id) || 0;
      const unmetDeps = model.unmetDepCountById.get(node.id) || 0;

      const isActive = node.bucket === "active" || node.bucket === "verifying";
      const isReworkReady = node.bucket === "ready" && !!node.rework;
      const isNeedsAction = node.bucket === "escalated" || node.bucket === "manual_acceptance";
      const isParked = node.bucket === "parked";
      const nowSec = getNowSec ? getNowSec() : null;
      const elapsedText = isActive ? resolveNodeElapsed(node, nowSec) : "";
      const isHighlighted = !!node.highlighted;
      const hlBadgeText = isHighlighted ? (node.highlightLabel || "关键节点") : "";
      const metaText = buildNodeMetaText(node, visMeta, doneDeps, unmetDeps, elapsedText, nowSec);
      const gClasses = [`dag-node`, `dag-node-${visMeta.cls}`];
      if (isActive) gClasses.push("is-active-task");
      if (isActive && node.leaseExpired) gClasses.push("is-lease-expired");
      if (node.rework) gClasses.push("is-rework-task");
      if (isParked) gClasses.push("is-parked-node");
      if (isHighlighted) gClasses.push("is-highlighted");
      const gAttrs = {
        class: gClasses.join(" "),
        transform: `translate(${rect.x.toFixed(1)}, ${rect.y.toFixed(1)})`,
        tabindex: state.tabStop === node.id ? "0" : "-1",
        role: "button",
        "aria-label": metaText.ariaLabel,
        "data-dag-node-id": node.id,
        "data-dag-state": node.state,
        "data-dag-bucket": node.bucket,
      };
      if (isActive) {
        gAttrs["data-dag-active"] = "1";
        if (node.leaseExpired) gAttrs["data-dag-lease-expired"] = "1";
        if (elapsedText) gAttrs["data-dag-elapsed"] = elapsedText;
      }
      if (node.patrolTip) gAttrs["data-bottleneck"] = "1";
      if (node.rework) {
        gAttrs["data-dag-rework"] = "1";
      }
      if (isHighlighted) {
        gAttrs["data-dag-highlight"] = "1";
        if (node.highlightLabel) gAttrs["data-dag-highlight-label"] = node.highlightLabel;
      }
      if (node.prelandStatus) {
        gAttrs["data-dag-preland"] = node.prelandStatus;
      }
      const g = existing || svgEl("g");
      if (existing) {
        g.textContent = "";
        for (const attr of ["data-dag-active", "data-dag-lease-expired", "data-dag-elapsed", "data-bottleneck",
          "data-dag-rework", "data-dag-highlight", "data-dag-highlight-label", "data-dag-preland"]) {
          if (!(attr in gAttrs)) g.removeAttribute(attr);
        }
        activeTimerRefs.delete(node.id);
      }
      for (const [name, value] of Object.entries(gAttrs)) g.setAttribute(name, value);

      const titleTag = svgEl("title");
      titleTag.textContent = metaText.tooltip;
      g.appendChild(titleTag);

      // Prominent outer halo behind active, ready-rework, needs-action, or highlighted milestone cards
      if (isActive) {
        g.appendChild(svgEl("rect", {
          class: "dag-node-halo",
          x: -5,
          y: -5,
          width: NODE_W + 10,
          height: NODE_H + 10,
          rx: 13,
          ry: 13,
        }));
      } else if (isReworkReady) {
        g.appendChild(svgEl("rect", {
          class: "dag-node-rework-halo",
          x: -5,
          y: -5,
          width: NODE_W + 10,
          height: NODE_H + 10,
          rx: 13,
          ry: 13,
        }));
      } else if (isNeedsAction) {
        g.appendChild(svgEl("rect", {
          class: "dag-node-esc-halo",
          x: -5,
          y: -5,
          width: NODE_W + 10,
          height: NODE_H + 10,
          rx: 13,
          ry: 13,
        }));
      } else if (isHighlighted) {
        g.appendChild(svgEl("rect", {
          class: "dag-node-hl-halo",
          x: -5,
          y: -5,
          width: NODE_W + 10,
          height: NODE_H + 10,
          rx: 13,
          ry: 13,
        }));
      }

      // Card body, active footer band & left status accent
      g.appendChild(svgEl("rect", { class: "dag-node-bg", x: 0, y: 0, width: NODE_W, height: NODE_H, rx: 9, ry: 9 }));
      if (isActive) {
        g.appendChild(svgEl("rect", {
          class: "dag-node-foot-band",
          x: 6.5,
          y: 72,
          width: NODE_W - 8.5,
          height: NODE_H - 74,
          rx: 6,
          ry: 6,
        }));
      }
      g.appendChild(svgEl("rect", {
        class: "dag-node-accent",
        x: 1,
        y: 1,
        width: (isActive || isReworkReady || isNeedsAction) ? 5.5 : 4.5,
        height: NODE_H - 2,
        rx: 2.5,
      }));

      // Row 1: Priority pill + Monospace ID + [Orthogonal 返工 tag] + Canonical 7-state Status badge
      const prioW = node.prio.length > 2 ? 32 : 26;
      g.appendChild(svgEl("rect", { class: `dag-prio-bg ${node.prioCls}`, x: 12, y: 10, width: prioW, height: 17, rx: 4 }));
      const prioText = svgEl("text", { class: `dag-prio-text ${node.prioCls}`, x: 12 + prioW / 2, y: 21.8, "text-anchor": "middle" });
      prioText.textContent = node.prio;
      g.appendChild(prioText);

      const badgeW = Math.max(44, Math.ceil(estimateTextWidth(visMeta.badge, 10.5)) + 14);
      const badgeX = NODE_W - 10 - badgeW;
      g.appendChild(svgEl("rect", { class: `dag-st-bg dag-st-${visMeta.cls}`, x: badgeX, y: 10, width: badgeW, height: 17, rx: 4 }));
      const stText = svgEl("text", { class: `dag-st-text dag-st-${visMeta.cls}`, x: badgeX + badgeW / 2, y: 21.8, "text-anchor": "middle" });
      stText.textContent = visMeta.badge;
      g.appendChild(stText);

      let rightBadgeEdge = badgeX;
      if (node.rework) {
        const rwW = 34;
        const rwX = badgeX - 4 - rwW;
        g.appendChild(svgEl("rect", { class: "dag-rework-tag-bg", x: rwX, y: 10, width: rwW, height: 17, rx: 4 }));
        const rwText = svgEl("text", { class: "dag-rework-tag-text", x: rwX + rwW / 2, y: 21.8, "text-anchor": "middle" });
        rwText.textContent = "返工";
        g.appendChild(rwText);
        rightBadgeEdge = rwX;
      }

      const idMaxW = Math.max(40, rightBadgeEdge - (12 + prioW + 10));
      const idEl = svgEl("text", { class: "dag-node-id", x: 12 + prioW + 6, y: 22 });
      idEl.textContent = truncateToWidth(node.idText, idMaxW, 11, true);
      g.appendChild(idEl);

      // Row 2-3: 2-line wrapped title
      const titleLines = wrapLines(node.title, NODE_W - 28, mobile() ? 15.5 : 12.2, 2);
      const titleText = svgEl("text", { class: "dag-node-title", x: 12, y: titleLines.length === 1 ? 50 : 43 });
      titleLines.forEach((line, i) => {
        const tspan = svgEl("tspan", { x: 12, dy: i === 0 ? 0 : 16.5 });
        tspan.textContent = line;
        titleText.appendChild(tspan);
      });
      g.appendChild(titleText);

      // Row 4: Footer divider + Sub-phase / Assignee hint + Right elapsed pill or mini counter
      g.appendChild(svgEl("line", { class: "dag-node-sep", x1: 12, y1: 71, x2: NODE_W - 12, y2: 71 }));

      const showElapsedPill = isActive && !!elapsedText;
      let rightPillText = "";
      let rightPillCls = "dag-foot-meta";
      if (!showElapsedPill) {
        if (node.prelandLabel && (node.prelandStatus === "claimed" || node.prelandStatus === "pending")) {
          rightPillText = node.prelandLabel;
          rightPillCls = "dag-foot-meta is-preland";
        } else if (node.prelandLabel) {
          rightPillText = node.prelandLabel;
          rightPillCls =
            node.prelandStatus === "reject" || node.prelandStatus === "needs_human"
              ? "dag-foot-meta is-warn"
              : (node.prelandStatus === "pass" ? "dag-foot-meta is-go" : "dag-foot-meta is-preland");
        } else if (doneDeps > 0 && state.scopeMode === "open") {
          rightPillText = `✓${doneDeps}前置`;
        }
      }
      const reworkReserveW = 0;
      let pillMetrics = null;
      let footRightEdge;
      if (showElapsedPill) {
        pillMetrics = computeElapsedPillMetrics(elapsedText);
        footRightEdge = pillMetrics.x - 6;
      } else {
        const rightReserve = rightPillText ? Math.ceil(estimateTextWidth(rightPillText, 10.2, true)) + 14 : 0;
        footRightEdge = NODE_W - 12 - rightReserve;
      }

      if (isActive) {
        const dotCls = node.leaseExpired ? "dag-foot-dot is-expired" : "dag-foot-dot is-active";
        g.appendChild(svgEl("circle", { class: dotCls, cx: 17, cy: 84.5, r: 3.6 }));
        const footText = svgEl("text", {
          class: node.leaseExpired ? "dag-node-assignee is-expired" : "dag-node-assignee",
          x: 25,
          y: 88,
        });
        let label;
        if (node.leaseExpired) {
          label = node.assignee ? `租约到期 · ${node.assignee}` : "租约已到期，待核实";
        } else if (node.state === "verifying") {
          label = node.assignee ? `验证中 · ${node.assignee}` : "正在沙箱验证";
        } else {
          label = node.assignee || "执行中";
        }
        footText.textContent = truncateToWidth(label, Math.max(40, footRightEdge - 25), 10.8, true);
        g.appendChild(footText);

        if (showElapsedPill && pillMetrics) {
          const pillRect = svgEl("rect", {
            class: node.leaseExpired ? "dag-elapsed-bg is-expired" : "dag-elapsed-bg",
            x: pillMetrics.x,
            y: 76.5,
            width: pillMetrics.w,
            height: 17,
            rx: 4,
          });
          const pillText = svgEl("text", {
            class: node.leaseExpired ? "dag-elapsed-text is-expired" : "dag-elapsed-text",
            x: pillMetrics.x + pillMetrics.w / 2,
            y: 88.3,
            "text-anchor": "middle",
          });
          pillText.textContent = elapsedText;
          g.append(pillRect, pillText);
          if (node.claimedAt !== null) {
            activeTimerRefs.set(node.id, {
              node,
              g,
              titleTag,
              footText,
              footLabel: label,
              reworkTextEl: null,
              reworkReserveW,
              pillRect,
              pillText,
              doneDeps,
              unmetDeps,
              visMeta,
              lastElapsed: elapsedText,
            });
          }
        }
      } else if (node.bucket === "escalated") {
        g.appendChild(svgEl("circle", { class: "dag-foot-dot is-escalated", cx: 17, cy: 84.5, r: 3.4 }));
        const ft = svgEl("text", { class: "dag-node-foot is-escalated", x: 25, y: 88 });
        const escFallback = node.escKind === "signoff" ? "需你确认" : "需你决策";
        ft.textContent = truncateToWidth(node.escReason || escFallback, Math.max(40, footRightEdge - 25), 10.8, false);
        g.appendChild(ft);
      } else if (node.bucket === "manual_acceptance") {
        g.appendChild(svgEl("circle", { class: "dag-foot-dot is-escalated", cx: 17, cy: 84.5, r: 3.4 }));
        const ft = svgEl("text", { class: "dag-node-foot is-escalated", x: 25, y: 88 });
        ft.textContent = truncateToWidth("人工验收 · 待确认", Math.max(40, footRightEdge - 25), 10.8, false);
        g.appendChild(ft);
      } else if (isReworkReady) {
        g.appendChild(svgEl("circle", { class: "dag-foot-dot is-rework", cx: 17, cy: 84.5, r: 3.4 }));
        const ft = svgEl("text", { class: "dag-node-foot is-rework", x: 25, y: 88 });
        const rwTxt = node.readyNext ? "优先返工 · 可立即开工" : "待返工 · 等待认领";
        ft.textContent = truncateToWidth(rwTxt, Math.max(40, footRightEdge - 25), 10.8, false);
        g.appendChild(ft);
      } else if (node.readyNext) {
        g.appendChild(svgEl("circle", { class: "dag-foot-dot is-go", cx: 17, cy: 84.5, r: 3.2 }));
        const ft = svgEl("text", { class: "dag-node-foot is-go", x: 25, y: 88 });
        ft.textContent = truncateToWidth("无锁冲突 · 可立即开工", Math.max(40, footRightEdge - 25), 10.8, false);
        g.appendChild(ft);
      } else if (node.bucket === "reviewing") {
        g.appendChild(svgEl("circle", { class: "dag-foot-dot is-review", cx: 17, cy: 84.5, r: 3.4 }));
        const ft = svgEl("text", { class: "dag-node-foot is-review", x: 25, y: 88 });
        ft.textContent = truncateToWidth("AI 复审中", Math.max(40, footRightEdge - 25), 10.8, false);
        g.appendChild(ft);
      } else if (node.bucket === "review_queued") {
        const ft = svgEl("text", { class: "dag-node-foot is-review", x: 12, y: 88 });
        ft.textContent = truncateToWidth("排队等待 AI 复审", Math.max(40, footRightEdge - 12), 10.8, false);
        g.appendChild(ft);
      } else if (node.bucket === "evidence_wait") {
        const ft = svgEl("text", { class: "dag-node-foot is-review", x: 12, y: 88 });
        ft.textContent = truncateToWidth("等运行证据", Math.max(40, footRightEdge - 12), 10.8, false);
        g.appendChild(ft);
      } else if (node.bucket === "awaiting_unknown") {
        const ft = svgEl("text", { class: "dag-node-foot is-review", x: 12, y: 88 });
        ft.textContent = truncateToWidth("状态待核实", Math.max(40, footRightEdge - 12), 10.8, false);
        g.appendChild(ft);
      } else if (node.bucket === "blocked") {
        g.appendChild(svgEl("circle", { class: "dag-foot-dot is-blocked", cx: 17, cy: 84.5, r: 3.2 }));
        const ft = svgEl("text", { class: "dag-node-foot", x: 25, y: 88 });
        ft.textContent = truncateToWidth(node.blockedReason || "等待外部条件", Math.max(40, footRightEdge - 25), 10.8, false);
        g.appendChild(ft);
      } else if (node.bucket === "parked") {
        const ft = svgEl("text", { class: "dag-node-foot", x: 12, y: 88 });
        const parkedTxt = node.bucketLabel === "已归拢"
          ? (node.blockedReason || "已归拢待结算")
          : (node.blockedReason ? "远期搁置：" + node.blockedReason : "远期搁置");
        ft.textContent = truncateToWidth(parkedTxt, Math.max(40, footRightEdge - 12), 10.8, false);
        g.appendChild(ft);
      } else if (node.bucket === "pending") {
        const ft = svgEl("text", { class: "dag-node-foot", x: 12, y: 88 });
        const pendingTxt = unmetDeps > 0 ? `等待 ${unmetDeps} 项未完上游` : "等待上游";
        ft.textContent = truncateToWidth(pendingTxt, Math.max(40, footRightEdge - 12), 10.8, false);
        g.appendChild(ft);
      } else if (isDoneNode(node)) {
        const ft = svgEl("text", { class: "dag-node-foot is-done", x: 12, y: 88 });
        ft.textContent = "✓ 已完成";
        g.appendChild(ft);
      } else {
        const ft = svgEl("text", { class: "dag-node-foot", x: 12, y: 88 });
        ft.textContent = truncateToWidth(node.bucketLabel || node.state, Math.max(40, footRightEdge - 12), 10.8, false);
        g.appendChild(ft);
      }

      if (rightPillText) {
        const rt = svgEl("text", { class: rightPillCls, x: NODE_W - 12, y: 88, "text-anchor": "end" });
        rt.textContent = rightPillText;
        g.appendChild(rt);
      }

      // Floating top-right bookmark ribbon for highlighted key nodes or live pre-land review
      if (isHighlighted) {
        const ribbonLabel = truncateToWidth(`★ ${hlBadgeText}`, 98, 9.8, false);
        const ribbonW = Math.max(54, Math.min(108, Math.ceil(estimateTextWidth(ribbonLabel, 9.8, false)) + 14));
        const ribbonX = NODE_W - 10 - ribbonW;
        g.appendChild(svgEl("rect", {
          class: "dag-hl-ribbon-bg",
          x: ribbonX,
          y: -11,
          width: ribbonW,
          height: 18,
          rx: 9,
          ry: 9,
        }));
        const ribbonText = svgEl("text", {
          class: "dag-hl-ribbon-text",
          x: ribbonX + ribbonW / 2,
          y: 1.2,
          "text-anchor": "middle",
        });
        ribbonText.textContent = ribbonLabel;
        g.appendChild(ribbonText);
      } else if (isActive && node.prelandLabel && (node.prelandStatus === "claimed" || node.prelandStatus === "pending")) {
        const ribbonLabel = truncateToWidth(node.prelandLabel, 98, 9.8, false);
        const ribbonW = Math.max(58, Math.min(108, Math.ceil(estimateTextWidth(ribbonLabel, 9.8, false)) + 14));
        const ribbonX = NODE_W - 10 - ribbonW;
        g.appendChild(svgEl("rect", {
          class: "dag-preland-ribbon-bg",
          x: ribbonX,
          y: -11,
          width: ribbonW,
          height: 18,
          rx: 9,
          ry: 9,
        }));
        const ribbonText = svgEl("text", {
          class: "dag-preland-ribbon-text",
          x: ribbonX + ribbonW / 2,
          y: 1.2,
          "text-anchor": "middle",
        });
        ribbonText.textContent = ribbonLabel;
        g.appendChild(ribbonText);
      }

      if (existing) return g;
      bindTaskKeys(g, node.id);
      g.addEventListener("mouseenter", () => {
        state.hoveredId = node.id;
        syncVisualHighlights();
      });
      g.addEventListener("mouseleave", () => {
        if (state.hoveredId === node.id) {
          state.hoveredId = null;
          syncVisualHighlights();
        }
      });

      return g;
    }

    function renderToolbar(model, compFrames) {
      const ae = typeof document !== "undefined" ? document.activeElement : null;
      const focusedScope = ae && (typeof toolbarEl.contains !== "function" || toolbarEl.contains(ae)) ? (ae.dataset?.dagScope || ae.getAttribute?.("data-dag-scope") || null) : null;
      toolbarEl.textContent = "";

      const backGroupLink = opts.getBackGroupLink ? opts.getBackGroupLink() : opts.backGroupLink;
      if (backGroupLink && backGroupLink.href) {
        const backA = document.createElement("a");
        backA.className = "dag-tool-btn dag-back-group-link";
        backA.href = backGroupLink.href;
        backA.textContent = backGroupLink.label || "← 返回分组视图";
        toolbarEl.appendChild(backA);
      }

      // Group 1: Scope selector
      const scopeGroup = document.createElement("div");
      scopeGroup.className = "dag-seg-group";
      scopeGroup.setAttribute("role", "group");
      scopeGroup.setAttribute("aria-label", "依赖图节点范围");
      const scopes = [["open", "仅未完成"], ["open_deps", "含已完成前置"], ["all", "全部"]];
      let restoreScopeBtn = null;
      for (const [k, label] of scopes) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "dag-seg-btn" + (state.scopeMode === k ? " is-active" : "");
        btn.dataset.dagScope = k;
        btn.setAttribute("aria-pressed", state.scopeMode === k ? "true" : "false");
        btn.textContent = label;
        btn.addEventListener("click", () => setScopeMode(k));
        scopeGroup.appendChild(btn);
        if (focusedScope === k) restoreScopeBtn = btn;
      }
      toolbarEl.appendChild(scopeGroup);

      // Group 2: Component quick-jump pills (when >= 1 acyclic component)
      if (compFrames.length > 0) {
        const compGroup = document.createElement("div");
        compGroup.className = "dag-comp-pills";
        compGroup.setAttribute("aria-label", "定位主干分量");
        for (const frame of compFrames) {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "dag-pill-btn";
          btn.dataset.dagComp = frame.comp.id;
          btn.textContent = `主干 #${frame.comp.index} (${frame.comp.nodes.length})`;
          const actTip = frame.comp.activeCount > 0 ? ` · ${frame.comp.activeCount} 执行中` : "";
          btn.title = `适配主干分量 #${frame.comp.index}（${frame.comp.nodes.length} 节点 · ${frame.layout.layerCount} 层${actTip}）`;
          btn.addEventListener("click", () => fitBox(frame, 1.05, MIN_SCALE));
          compGroup.appendChild(btn);
        }
        toolbarEl.appendChild(compGroup);
      }

      // Needs-action jumper ("需处理" = escalated + manual_acceptance)
      const escalatedTasks = [];
      const reworkTasks = [];
      const activeTasks = [];
      const highlightedTasks = [];
      for (const id of model.scopeSet) {
        const n = model.rawNodeById.get(id);
        if (!n) continue;
        if (n.bucket === "escalated" || n.bucket === "manual_acceptance") escalatedTasks.push(n);
        if (n.rework && !isTerminalNode(n)) reworkTasks.push(n);
        if (n.bucket === "active" || n.bucket === "verifying") activeTasks.push(n);
        if (n.highlighted) highlightedTasks.push(n);
      }
      escalatedTasks.sort(cmpTask);
      reworkTasks.sort((a, b) => {
        const ra = a.bucket === "ready" ? 0 : (a.bucket === "active" ? 1 : 2);
        const rb = b.bucket === "ready" ? 0 : (b.bucket === "active" ? 1 : 2);
        return ra !== rb ? ra - rb : cmpTask(a, b);
      });
      activeTasks.sort(cmpTask);
      highlightedTasks.sort(cmpTask);

      if (escalatedTasks.length > 0) {
        const escBtn = document.createElement("button");
        escBtn.type = "button";
        escBtn.className = "dag-tool-btn dag-tool-escalated";
        escBtn.id = "dag-btn-next-escalated";
        escBtn.textContent = `需处理 (${escalatedTasks.length}) ↓`;
        escBtn.title = "依次定位需人工决策或人工验收的任务（含独立托盘任务）";
        escBtn.addEventListener("click", () => {
          state.escalatedCycleIdx = (state.escalatedCycleIdx + 1) % escalatedTasks.length;
          const target = escalatedTasks[state.escalatedCycleIdx];
          focusTask(target.id, { openInspector: true, center: true, flash: true });
        });
        toolbarEl.appendChild(escBtn);
      }

      if (reworkTasks.length > 0) {
        const rwBtn = document.createElement("button");
        rwBtn.type = "button";
        rwBtn.className = "dag-tool-btn dag-tool-rework";
        rwBtn.id = "dag-btn-next-rework";
        rwBtn.textContent = `返工 (${reworkTasks.length}) ↓`;
        rwBtn.title = "依次定位待返工或返工中的任务（含独立托盘任务）";
        rwBtn.addEventListener("click", () => {
          state.reworkCycleIdx = (state.reworkCycleIdx + 1) % reworkTasks.length;
          const target = reworkTasks[state.reworkCycleIdx];
          focusTask(target.id, { openInspector: true, center: true, flash: true });
        });
        toolbarEl.appendChild(rwBtn);
      }

      if (activeTasks.length > 0) {
        const actBtn = document.createElement("button");
        actBtn.type = "button";
        actBtn.className = "dag-tool-btn dag-tool-active";
        actBtn.id = "dag-btn-next-active";
        actBtn.textContent = `执行中 (${activeTasks.length}) ↓`;
        actBtn.title = "依次定位当前执行中的任务（含独立托盘任务）";
        actBtn.addEventListener("click", () => {
          state.activeCycleIdx = (state.activeCycleIdx + 1) % activeTasks.length;
          const target = activeTasks[state.activeCycleIdx];
          focusTask(target.id, { openInspector: true, center: true, flash: true });
        });
        toolbarEl.appendChild(actBtn);
      }

      if (highlightedTasks.length > 0) {
        const hlBtn = document.createElement("button");
        hlBtn.type = "button";
        hlBtn.className = "dag-tool-btn dag-tool-highlight";
        hlBtn.id = "dag-btn-next-highlight";
        if (highlightedTasks.length === 1 && highlightedTasks[0].highlightLabel) {
          hlBtn.textContent = `★ ${highlightedTasks[0].highlightLabel} ↓`;
        } else {
          hlBtn.textContent = `★ 关键节点 (${highlightedTasks.length}) ↓`;
        }
        hlBtn.title = "依次定位已标记高亮的关键任务节点";
        hlBtn.addEventListener("click", () => {
          state.highlightCycleIdx = (state.highlightCycleIdx + 1) % highlightedTasks.length;
          const target = highlightedTasks[state.highlightCycleIdx];
          focusTask(target.id, { openInspector: true, center: true });
        });
        toolbarEl.appendChild(hlBtn);
      }

      const spacer = document.createElement("span");
      spacer.className = "dag-toolbar-spacer";
      toolbarEl.appendChild(spacer);

      // Right controls: Direction TB/LR, Redundant edges toggle, Fit All, Zoom, Minimap, Counter
      const dirGroup = document.createElement("div");
      dirGroup.className = "dag-seg-group";
      dirGroup.setAttribute("role", "group");
      dirGroup.setAttribute("aria-label", "排布方向");
      for (const [dKey, dLbl, dTip] of [
        ["TB", "纵向", "自上而下排布（默认，适合长主干与中文标题）"],
        ["LR", "横向", "自左向右排布"],
      ]) {
        const b = document.createElement("button");
        b.type = "button";
        b.className = "dag-seg-btn" + (state.direction === dKey ? " is-active" : "");
        b.dataset.dagDir = dKey;
        b.textContent = dLbl;
        b.title = dTip;
        b.addEventListener("click", () => {
          if (state.direction === dKey) return;
          state.direction = dKey;
          state.hasInitializedViewport = false;
          rebuildAndRender();
        });
        dirGroup.appendChild(b);
      }
      toolbarEl.appendChild(dirGroup);

      if (model.totals.redundantEdges > 0) {
        const redBtn = document.createElement("button");
        redBtn.type = "button";
        redBtn.className = "dag-tool-btn" + (state.showRedundant ? " is-active" : "");
        redBtn.id = "dag-btn-redundant";
        redBtn.textContent = `冗余边 (${model.totals.redundantEdges})`;
        redBtn.title = "以虚线叠加显示被传递归约折叠的原始依赖边（不改变节点布局）";
        redBtn.addEventListener("click", () => {
          state.showRedundant = !state.showRedundant;
          redBtn.classList.toggle("is-active", state.showRedundant);
          syncVisualHighlights();
        });
        toolbarEl.appendChild(redBtn);
      }

      if (compFrames.length > 0) {
        const fitBtn = document.createElement("button");
        fitBtn.type = "button";
        fitBtn.className = "dag-tool-btn";
        fitBtn.textContent = mobile() ? "全图" : "适配全图";
        fitBtn.title = "缩放画布以完整查看所有连通分量";
        fitBtn.addEventListener("click", () => {
          if (state.world) {
            fitBox({ x: 0, y: 0, w: state.world.width, h: state.world.height }, 1.0, 0);
          }
        });
        const camera = document.createElement("div");
        camera.className = "dag-camera";
        camera.appendChild(fitBtn);
        toolbarEl.appendChild(camera);

        const zoomGroup = document.createElement("div");
        zoomGroup.className = "dag-zoom-group";
        const btnOut = document.createElement("button");
        btnOut.type = "button";
        btnOut.className = "dag-zoom-btn";
        btnOut.textContent = "−";
        btnOut.title = "缩小";
        btnOut.setAttribute("aria-label", "缩小画布");
        btnOut.addEventListener("click", () => zoomByFactor(0.82));

        zoomLabelEl = document.createElement("button");
        zoomLabelEl.type = "button";
        zoomLabelEl.className = "dag-zoom-val";
        zoomLabelEl.textContent = Math.round(state.scale * 100) + "%";
        zoomLabelEl.title = "重置为 100% 缩放";
        zoomLabelEl.addEventListener("click", () => {
          if (state.scale > 0) {
            zoomByFactor(1.0 / state.scale);
            if (mobile() && state.selectedId) panToNode(state.selectedId, { center: true });
          }
        });

        const btnIn = document.createElement("button");
        btnIn.type = "button";
        btnIn.className = "dag-zoom-btn";
        btnIn.textContent = "+";
        btnIn.title = "放大";
        btnIn.setAttribute("aria-label", "放大画布");
        btnIn.addEventListener("click", () => zoomByFactor(1.22));
        zoomGroup.append(btnOut, zoomLabelEl, btnIn);
        camera.appendChild(zoomGroup);

        const mmBtn = document.createElement("button");
        mmBtn.type = "button";
        mmBtn.className = "dag-tool-btn" + (state.showMinimap ? " is-active" : "");
        mmBtn.textContent = "缩略图";
        mmBtn.title = "切换右下角 Minimap 缩略图";
        mmBtn.addEventListener("click", () => {
          state.showMinimap = !state.showMinimap;
          mmBtn.classList.toggle("is-active", state.showMinimap);
          minimapWrapEl?.classList.toggle("hidden", !state.showMinimap);
          updateMinimapViewport();
        });
        toolbarEl.appendChild(mmBtn);
      }

      if (!mobile()) {
        searchNavEl = document.createElement("div");
        searchNavEl.className = "dag-search-nav hidden";
        searchNavEl.setAttribute("role", "group");
        searchNavEl.setAttribute("aria-label", "依赖图搜索导航");
        searchStatusEl = document.createElement("span");
        searchStatusEl.className = "dag-search-status";
        const mkSearchBtn = (cls, txt, tip, fn) => {
          const b = document.createElement("button");
          b.type = "button"; b.className = "dag-tool-btn " + cls; b.textContent = txt; b.title = tip;
          b.addEventListener("click", fn);
          return b;
        };
        searchPrevBtn = mkSearchBtn("dag-search-btn", "上一项", "定位上一项匹配任务 (Shift+Enter)", () => { if (onBeforeSearchStep) onBeforeSearchStep(); stepSearch(-1); });
        searchNextBtn = mkSearchBtn("dag-search-btn", "下一项", "定位下一项匹配任务 (Enter)", () => { if (onBeforeSearchStep) onBeforeSearchStep(); stepSearch(1); });
        searchClearBtn = mkSearchBtn("dag-search-clear", "清除搜索", "清除搜索关键词 (Esc)", () => onClearSearch());
        searchNavEl.append(searchStatusEl, searchPrevBtn, searchNextBtn, searchClearBtn);
        toolbarEl.appendChild(searchNavEl);
      } else {
        searchNavEl = searchStatusEl = searchPrevBtn = searchNextBtn = searchClearBtn = null;
      }

      if (model.isolatedNodes.length > 0 && !mobile()) {
        trayToggleBtnEl = document.createElement("button");
        trayToggleBtnEl.type = "button";
        trayToggleBtnEl.id = "dag-btn-isolated-tray";
        trayToggleBtnEl.className = "dag-tool-btn dag-tool-tray" + (state.trayOpen ? " is-active" : "");
        trayToggleBtnEl.setAttribute("aria-expanded", String(!!state.trayOpen));
        trayToggleBtnEl.title = "一键展开或收起当前范围内的无连线独立任务面板";
        trayToggleBtnEl.textContent = `独立任务 (${model.isolatedNodes.length})`;
        trayToggleBtnEl.addEventListener("click", () => {
          if (!trayDetailsEl || trayDetailsEl.classList.contains("hidden")) return;
          trayDetailsEl.open = !trayDetailsEl.open;
          state.trayOpen = trayDetailsEl.open;
          syncTrayToggle();
          collectKeyboardNodes();
        });
        toolbarEl.appendChild(trayToggleBtnEl);
      } else {
        trayToggleBtnEl = null;
      }

      matchCounterEl = document.createElement("span");
      matchCounterEl.className = "dag-match-counter";
      toolbarEl.appendChild(matchCounterEl);

      if (onRequestSync) {
        liveSyncBtnEl = document.createElement("button");
        liveSyncBtnEl.type = "button";
        liveSyncBtnEl.id = "dag-btn-live-sync";
        liveSyncBtnEl.className = "dag-sync-pill is-" + (state.liveSyncMode || "live");
        liveSyncBtnEl.title = "每 5 秒自动热同步状态（保留当前视角），点击立即同步";
        const dot = document.createElement("span");
        dot.className = "dag-sync-dot";
        dot.setAttribute("aria-hidden", "true");
        const txt = document.createElement("span");
        txt.className = "dag-sync-label";
        txt.textContent = state.liveSyncLabel || "实时同步";
        liveSyncBtnEl.append(dot, txt);
        liveSyncBtnEl.addEventListener("click", () => onRequestSync());
        toolbarEl.appendChild(liveSyncBtnEl);
      } else {
        liveSyncBtnEl = null;
      }
      if (mobile()) {
        const options = document.createElement("div");
        options.id = "mobile-dag-options";
        for (const child of Array.from(toolbarEl.children)) {
          if (!child.classList.contains("dag-camera")) options.appendChild(child);
        }
        toolbarEl.prepend(options);
      }
      if (restoreScopeBtn) restoreScopeBtn.focus?.({ preventScroll: true });
    }

    function zoomByFactor(factor, clientX, clientY) {
      if (!canvasWrapEl || !Number.isFinite(factor) || factor <= 0) return;
      const rect = canvasWrapEl.getBoundingClientRect();
      const vis = getVisibleCanvasRect();
      const cx = typeof clientX === "number" ? clientX - rect.left : vis.width / 2;
      const cy = typeof clientY === "number" ? clientY - rect.top : vis.height / 2;
      const floor = Math.min(MIN_SCALE, state.scale);
      const nextScale = Math.max(floor, Math.min(MAX_SCALE, state.scale * factor));
      const ratio = nextScale / state.scale;
      let nextTx = cx - (cx - state.tx) * ratio;
      let nextTy = cy - (cy - state.ty) * ratio;
      if (state.world && state.world.compFrames.length > 0) {
        const clamped = clampPanOffset(nextTx, nextTy, nextScale, state.world.width, state.world.height, vis.width, vis.height);
        nextTx = clamped.tx;
        nextTy = clamped.ty;
      }
      state.tx = nextTx;
      state.ty = nextTy;
      state.scale = nextScale;
      applyTransform();
    }

    function renderCycleWarnings(cyclicComps, model) {
      cycleWarnEl.textContent = "";
      if (cyclicComps.length === 0) {
        cycleWarnEl.classList.add("hidden");
        return;
      }
      cycleWarnEl.classList.remove("hidden");
      for (const comp of cyclicComps) {
        const box = document.createElement("div");
        box.className = "dag-cycle-card";
        const head = document.createElement("div");
        head.className = "dag-cycle-head";
        const badge = document.createElement("span");
        badge.className = "badge st-escalated";
        badge.textContent = "检测到依赖环（已降级为清单）";
        const meta = document.createElement("span");
        meta.className = "muted";
        meta.textContent = `该分量包含 ${comp.nodes.length} 项任务（其中 ${comp.cycleNodeIds.size} 项在循环依赖环内），未做静默删边。`;
        head.append(badge, meta);
        box.appendChild(head);

        const edgeRow = document.createElement("div");
        edgeRow.className = "dag-cycle-edges";
        for (const e of comp.cycleEdges.slice(0, 16)) {
          const pill = document.createElement("code");
          pill.className = "dag-cycle-edge-pill";
          const fn = model.rawNodeById.get(e.from);
          const tn = model.rawNodeById.get(e.to);
          pill.textContent = `${fn ? fn.idText : e.from} → ${tn ? tn.idText : e.to}`;
          edgeRow.appendChild(pill);
        }
        box.appendChild(edgeRow);

        const list = document.createElement("div");
        list.className = "dag-tray-grid";
        for (const n of comp.nodes) {
          list.appendChild(buildTrayCard(n, model, comp.cycleNodeIds.has(n.id)));
        }
        box.appendChild(list);
        cycleWarnEl.appendChild(box);
      }
    }

    const panelCards = new Map();

    function buildTrayCard(node, model, inCycle, existing) {
      const visMeta = statusVisualMeta(node);
      const isActive = node.bucket === "active" || node.bucket === "verifying";
      const isParked = node.bucket === "parked";
      const card = existing || document.createElement("button");
      if (existing) card.textContent = "";
      card.type = "button";
      card.className =
        `dag-tray-card dag-tray-${visMeta.cls}` +
        (isActive && node.leaseExpired ? " is-lease-expired" : "") +
        (node.rework ? " is-rework-task" : "") +
        (isParked ? " is-parked-node" : "") +
        (inCycle ? " is-in-cycle" : "");
      card.dataset.taskId = node.id;
      if (node.rework) card.dataset.dagRework = "1";
      else delete card.dataset.dagRework;

      const top = document.createElement("div");
      top.className = "dag-tray-top";
      const left = document.createElement("span");
      left.className = "dag-tray-top-left";
      const prio = document.createElement("span");
      prio.className = `badge ${node.prioCls}`;
      prio.textContent = node.prio;
      const idEl = document.createElement("span");
      idEl.className = "dag-tray-id";
      idEl.textContent = node.idText;
      left.append(prio, idEl);

      const badgeWrap = document.createElement("span");
      badgeWrap.className = "dag-tray-badges";
      if (node.rework) {
        const rwTag = document.createElement("span");
        rwTag.className = "dag-tray-rework-tag";
        rwTag.textContent = "返工";
        badgeWrap.appendChild(rwTag);
      }
      const st = document.createElement("span");
      st.className = `dag-tray-badge dag-st-${visMeta.cls}`;
      st.textContent = visMeta.badge;
      badgeWrap.appendChild(st);
      top.append(left, badgeWrap);

      const title = document.createElement("div");
      title.className = "dag-tray-title";
      title.textContent = node.title;

      card.append(top, title);

      const nowSec = getNowSec ? getNowSec() : null;
      const elapsedText = isActive ? resolveNodeElapsed(node, nowSec) : "";
      if (isActive && (node.assignee || node.leaseExpired || node.state === "verifying" || elapsedText)) {
        const foot = document.createElement("div");
        foot.className = "dag-tray-assignee" + (node.leaseExpired ? " is-expired" : "");
        const mainWrap = document.createElement("span");
        mainWrap.className = "dag-tray-assignee-main";
        const dot = document.createElement("span");
        dot.className = "assignee-dot";
        const txt = document.createElement("span");
        txt.className = "assignee-text";
        txt.textContent = node.leaseExpired
          ? (node.assignee ? `租约到期 · ${node.assignee}` : "租约已到期，待核实")
          : (node.state === "verifying"
              ? (node.assignee ? `验证中 · ${node.assignee}` : "正在沙箱验证")
              : (node.assignee || "执行中"));
        mainWrap.append(dot, txt);
        foot.append(mainWrap);
        const footTips = [];
        if (node.assignee) {
          footTips.push(
            node.leaseExpired
              ? `记录执行者（租约已到期，待核实）：${node.assignee}`
              : `当前执行者：${node.assignee}`
          );
        } else if (node.leaseExpired) {
          footTips.push("租约已到期，待核实");
        }
        if (elapsedText) {
          const elSpan = document.createElement("span");
          elSpan.className = "dag-tray-elapsed" + (node.leaseExpired ? " is-expired" : "");
          if (node.claimedAt !== null) elSpan.dataset.liveElapsed = String(node.claimedAt);
          elSpan.dataset.elapsedApprox = node.elapsedApprox ? "1" : "0";
          elSpan.dataset.elapsedExpired = node.leaseExpired ? "1" : "0";
          elSpan.textContent = elapsedText;
          const elTip = buildElapsedTooltip(node.claimedAt, elapsedText, {
            approx: node.elapsedApprox,
            expired: node.leaseExpired,
            nowSec,
          });
          elSpan.title = elTip;
          footTips.push(elTip);
          foot.append(elSpan);
        }
        foot.title = footTips.join(" · ");
        card.appendChild(foot);
      } else {
        const doneDeps = model.doneDepCountById.get(node.id) || 0;
        const subDetail = statusSubDetail(node);
        if (node.prelandLabel) {
          const plMeta = document.createElement("div");
          const plTone =
            node.prelandStatus === "reject" || node.prelandStatus === "needs_human"
              ? " is-warn"
              : (node.prelandStatus === "pass" ? " is-go" : " is-preland");
          plMeta.className = "dag-tray-sub dag-tray-preland" + plTone;
          plMeta.textContent = node.prelandLabel;
          card.appendChild(plMeta);
        } else if (node.bucket === "parked") {
          const subMeta = document.createElement("div");
          subMeta.className = "dag-tray-sub";
          subMeta.textContent = node.bucketLabel === "已归拢"
            ? (node.blockedReason || "已归拢")
            : (node.blockedReason ? "远期搁置：" + node.blockedReason : "远期搁置");
          card.appendChild(subMeta);
        } else if (subDetail) {
          const subMeta = document.createElement("div");
          subMeta.className = "dag-tray-sub";
          subMeta.textContent = subDetail;
          card.appendChild(subMeta);
        } else if (doneDeps > 0 && state.scopeMode === "open") {
          const depMeta = document.createElement("div");
          depMeta.className = "dag-tray-sub";
          depMeta.textContent = `✓ ${doneDeps} 项前置已完成`;
          card.appendChild(depMeta);
        }
      }

      if (existing) return card;
      panelCards.set(node.id, card);
      card.setAttribute("tabindex", "-1");
      bindTaskKeys(card, node.id);
      card.addEventListener("click", () => onSelect(node.id, card));
      return card;
    }

    function syncTrayToggle() {
      const open = !!(trayDetailsEl && trayDetailsEl.open && !trayDetailsEl.classList.contains("hidden"));
      if (trayToggleBtnEl) {
        trayToggleBtnEl.classList.toggle("is-active", open);
        trayToggleBtnEl.setAttribute("aria-expanded", String(open));
      }
      stageEl?.classList.toggle("is-tray-open", open);
      if (trayDetailsEl) {
        const hint = trayDetailsEl.querySelector(".dag-tray-toggle-hint");
        if (hint) hint.textContent = open ? "收起 ▾" : "展开 ▴";
      }
    }

    function renderIsolatedTray(model, hasConnectedGraph) {
      trayDetailsEl.textContent = "";
      const iso = model.isolatedNodes;
      if (iso.length === 0) {
        trayDetailsEl.classList.add("hidden");
        stageEl?.classList.remove("is-tray-open", "is-tray-only");
        return;
      }
      trayDetailsEl.classList.remove("hidden");
      stageEl?.classList.toggle("is-tray-only", !hasConnectedGraph);
      const autoOpen = !hasConnectedGraph || state.trayOpen;
      trayDetailsEl.open = autoOpen;

      const summary = document.createElement("summary");
      summary.className = "dag-tray-summary";
      updateTraySummary(summary, iso);
      const grid = document.createElement("div");
      grid.className = "dag-tray-grid";
      for (const n of iso) {
        grid.appendChild(buildTrayCard(n, model, false));
      }
      trayDetailsEl.append(summary, grid);
      syncTrayToggle();
    }

    function updateTraySummary(summary, iso) {
      summary.textContent = "";
      const left = document.createElement("span");
      left.className = "dag-tray-summary-left";
      const chev = document.createElement("span");
      chev.className = "group-chevron";
      chev.setAttribute("aria-hidden", "true");
      const label = document.createElement("span");
      label.textContent = `当前范围内无连线任务（${iso.length}）`;
      left.append(chev, label);

      const escIso = iso.filter((n) => n.bucket === "escalated" || n.bucket === "manual_acceptance").length;
      const reworkIso = iso.filter((n) => n.rework && !isTerminalNode(n)).length;
      const actIso = iso.filter((n) => n.bucket === "active" || n.bucket === "verifying").length;
      if (escIso > 0) {
        const p = document.createElement("span"); p.className = "dag-tray-pill dag-tray-esc-pill"; p.textContent = `${escIso} 需处理`; left.appendChild(p);
      }
      if (reworkIso > 0) {
        const p = document.createElement("span"); p.className = "dag-tray-pill dag-tray-rework-pill"; p.textContent = `${reworkIso} 返工`; left.appendChild(p);
      }
      if (actIso > 0) {
        const p = document.createElement("span"); p.className = "dag-tray-active-pill"; p.textContent = `${actIso} 执行中`; left.appendChild(p);
      }
      const right = document.createElement("span");
      right.className = "dag-tray-summary-right";
      const meta = document.createElement("span");
      meta.className = "muted dag-tray-summary-meta";
      const summaryHighlights = [];
      if (escIso > 0) summaryHighlights.push(`${escIso} 项需处理`);
      if (reworkIso > 0) summaryHighlights.push(`${reworkIso} 项返工`);
      if (actIso > 0) summaryHighlights.push(`${actIso} 项执行中`);
      meta.textContent = summaryHighlights.length > 0 ? `含 ${summaryHighlights.join(" · ")}` : "无前置/后置依赖边";
      const hint = document.createElement("span");
      hint.className = "dag-tray-toggle-hint";
      hint.textContent = trayDetailsEl?.open ? "收起 ▾" : "展开 ▴";
      right.append(meta, hint);
      summary.append(left, right);
    }

    function paintMinimapNode(group, node, rect) {
      group.textContent = "";
      let cls = statusVisualMeta(node).cls;
      let ring = "";
      if (node.bucket === "active" || node.bucket === "verifying") {
        cls = node.leaseExpired ? "st-escalated" : node.rework ? "st-rework" : "st-active";
        ring = "dag-mm-active-ring dag-mm-ring-" + cls;
      } else if (["escalated", "manual_acceptance"].includes(node.bucket) || (node.rework && node.bucket === "ready")) {
        cls = node.bucket === "ready" ? "st-rework" : "st-escalated";
        ring = "dag-mm-alert-ring dag-mm-ring-" + cls;
      } else if (node.highlighted) {
        ring = "dag-mm-hl-ring";
        cls = "hl-node";
      }
      if (ring) group.appendChild(svgEl("rect", { class: ring, x: rect.x - 16, y: rect.y - 16,
        width: rect.w + 32, height: rect.h + 32, rx: 18 }));
      group.appendChild(svgEl("rect", { class: "dag-mm-node dag-mm-" + cls, x: rect.x, y: rect.y,
        width: rect.w, height: rect.h, rx: 6 }));
    }

    function renderMinimap(world) {
      if (!minimapWrapEl || !minimapSvgEl) return;
      minimapSvgEl.textContent = "";
      if (!world || world.compFrames.length === 0) {
        minimapWrapEl.classList.add("hidden");
        return;
      }
      minimapWrapEl.classList.toggle("hidden", !state.showMinimap);
      minimapSvgEl.setAttribute("viewBox", `0 0 ${Math.max(1, world.width).toFixed(1)} ${Math.max(1, world.height).toFixed(1)}`);

      for (const f of world.compFrames) {
        minimapSvgEl.appendChild(svgEl("rect", {
          class: "dag-mm-frame",
          x: f.x.toFixed(1),
          y: f.y.toFixed(1),
          width: f.w.toFixed(1),
          height: f.h.toFixed(1),
          rx: 12,
        }));
      }
      world.minimapNodes = new Map();
      for (const [id, rect] of world.nodeRects) {
        const group = svgEl("g");
        world.minimapNodes.set(id, group);
        minimapSvgEl.appendChild(group);
        paintMinimapNode(group, state.model.rawNodeById.get(id), rect);
      }
      minimapMatchLayerEl = svgEl("g", { class: "dag-mm-match-layer" });
      minimapSvgEl.appendChild(minimapMatchLayerEl);
      minimapVpRectEl = svgEl("rect", { class: "dag-minimap-vp", x: 0, y: 0, width: 100, height: 80, rx: 4 });
      minimapSvgEl.appendChild(minimapVpRectEl);
      updateMinimapViewport();
    }

    function componentTitle(comp, layout) {
      const statsBits = [`主干 #${comp.index}`, `${comp.nodes.length} 节点`, `${layout.layerCount} 层`];
      if (comp.activeCount > 0) statsBits.push(`${comp.activeCount} 执行中`);
      if (comp.escalatedCount > 0) statsBits.push(`${comp.escalatedCount} 需决策`);
      return statsBits.join(" · ");
    }

    function buildCanvasSvg(model, compFrames) {
      svgRootEl.textContent = "";
      activeTimerRefs.clear();
      const defs = svgEl("defs");
      const makeMarker = (id, cls) => {
        const m = svgEl("marker", {
          id,
          viewBox: "0 0 10 10",
          refX: 8.8,
          refY: 5,
          markerWidth: 7,
          markerHeight: 7,
          orient: "auto",
        });
        m.appendChild(svgEl("path", { d: "M 0.5 1.2 L 9 5 L 0.5 8.8 z", class: cls }));
        return m;
      };
      defs.appendChild(makeMarker("dag-arrow", "dag-arrow-default"));
      defs.appendChild(makeMarker("dag-arrow-up", "dag-arrow-up"));
      defs.appendChild(makeMarker("dag-arrow-down", "dag-arrow-down"));
      defs.appendChild(makeMarker("dag-arrow-redundant", "dag-arrow-redundant"));
      svgRootEl.appendChild(defs);

      viewportGEl = svgEl("g", { class: "dag-viewport" });
      const framesLayer = svgEl("g", { class: "dag-layer-frames" });
      const edgesLayer = svgEl("g", { class: "dag-layer-edges" });
      const nodesLayer = svgEl("g", { class: "dag-layer-nodes" });
      viewportGEl.append(framesLayer, edgesLayer, nodesLayer);
      svgRootEl.appendChild(viewportGEl);

      const nodeRects = new Map();
      const nodeEls = new Map();
      const edgeEls = [];

      let worldW = WORLD_PAD * 2;
      let worldH = WORLD_PAD * 2;

      for (const frame of compFrames) {
        const { comp, layout, x: fx, y: fy, w: fw, h: fh } = frame;
        worldW = Math.max(worldW, fx + fw + WORLD_PAD);
        worldH = Math.max(worldH, fy + fh + WORLD_PAD);

        // Component backdrop frame & title header
        const fg = svgEl("g", { class: "dag-comp-frame", "data-comp-id": comp.id });
        fg.appendChild(svgEl("rect", { class: "dag-comp-bg", x: fx, y: fy, width: fw, height: fh, rx: 14, ry: 14 }));
        const headText = svgEl("text", { class: "dag-comp-title", x: fx + 18, y: fy + 28 });
        frame.titleEl = headText;
        headText.textContent = componentTitle(comp, layout);
        fg.appendChild(headText);
        framesLayer.appendChild(fg);

        // Redundant edges (behind core edges)
        for (const e of layout.redundantEdges) {
          const d = buildEdgeSvgPath(e.points, layout.direction, fx, fy, !!e.orthogonal);
          if (!d) continue;
          const path = svgEl("path", {
            class: "dag-edge dag-edge-redundant" + (state.showRedundant ? "" : " hidden"),
            d,
            "marker-end": "url(#dag-arrow-redundant)",
            "data-from": e.from,
            "data-to": e.to,
          });
          edgesLayer.appendChild(path);
          edgeEls.push({ from: e.from, to: e.to, redundant: true, el: path });
        }

        // Core edges
        for (const e of layout.coreEdges) {
          const d = buildEdgeSvgPath(e.points, layout.direction, fx, fy, !!e.orthogonal);
          if (!d) continue;
          const path = svgEl("path", {
            class: "dag-edge dag-edge-core",
            d,
            "marker-end": "url(#dag-arrow)",
            "data-from": e.from,
            "data-to": e.to,
          });
          edgesLayer.appendChild(path);
          edgeEls.push({ from: e.from, to: e.to, redundant: false, el: path });
        }

        // Node cards
        for (const n of comp.nodes) {
          const lp = layout.nodePositions.get(n.id);
          if (!lp) continue;
          const rect = { x: fx + lp.x, y: fy + lp.y, w: lp.w, h: lp.h };
          nodeRects.set(n.id, rect);
          const nodeEl = renderNodeSvg(n, rect, model);
          nodesLayer.appendChild(nodeEl);
          nodeEls.set(n.id, nodeEl);
        }
      }

      return { width: worldW, height: worldH, compFrames, nodeRects, nodeEls, edgeEls };
    }

    function arrangeComponentFrames(acyclicComps, direction) {
      const layouts = acyclicComps.map((comp) => ({ comp, layout: layoutComponent(comp, direction) }));
      const frames = [];
      if (direction === "TB") {
        // In TB, place tall components side-by-side in clean rows so tops of each backbone start at y=WORLD_PAD
        const MAX_ROW_W = 3200;
        let curX = WORLD_PAD;
        let curY = WORLD_PAD;
        let rowMaxH = 0;
        for (const item of layouts) {
          const { comp, layout } = item;
          if (curX > WORLD_PAD && curX + layout.width > MAX_ROW_W) {
            curX = WORLD_PAD;
            curY += rowMaxH + COMP_GAP;
            rowMaxH = 0;
          }
          frames.push({ comp, layout, x: curX, y: curY, w: layout.width, h: layout.height });
          curX += layout.width + COMP_GAP;
          if (layout.height > rowMaxH) rowMaxH = layout.height;
        }
      } else {
        // In LR, stack wide pipeline lanes vertically
        let curY = WORLD_PAD;
        for (const item of layouts) {
          const { comp, layout } = item;
          frames.push({ comp, layout, x: WORLD_PAD, y: curY, w: layout.width, h: layout.height });
          curY += layout.height + COMP_GAP;
        }
      }
      return frames;
    }

    function bindCanvasInteractions() {
      let dragging = false;
      const pointers = new Map();
      let origin = null;
      let pressedNode = null;
      let pinch = null;

      function midpoint() {
        const [a, b] = pointers.values();
        return { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2,
          distance: Math.max(1, Math.hypot(a.x - b.x, a.y - b.y)) };
      }

      function setPan(x, y) {
        const vis = getVisibleCanvasRect();
        const pos = clampPanOffset(x, y, state.scale, state.world?.width, state.world?.height, vis.width, vis.height);
        state.tx = pos.tx;
        state.ty = pos.ty;
        applyTransform();
      }

      function startGesture() {
        if (pointers.size === 1) {
          const point = pointers.values().next().value;
          origin = { ...point, tx: state.tx, ty: state.ty };
        } else if (pointers.size >= 2) {
          dragging = true;
          pressedNode = null;
          const mid = midpoint();
          const rect = canvasWrapEl.getBoundingClientRect();
          pinch = { distance: mid.distance, scale: state.scale,
            worldX: (mid.x - rect.left - state.tx) / state.scale,
            worldY: (mid.y - rect.top - state.ty) / state.scale };
        }
      }

      canvasWrapEl.addEventListener("pointerdown", e => {
        if (e.button !== 0 || e.target.closest(".dag-minimap, button") || !state.world?.compFrames.length) return;
        if (!pointers.size) {
          dragging = false;
          pressedNode = e.target.closest(".dag-node");
        }
        pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
        state.isPointerActive = true;
        canvasWrapEl.setPointerCapture?.(e.pointerId);
        startGesture();
      });

      canvasWrapEl.addEventListener("pointermove", e => {
        if (!pointers.has(e.pointerId)) return;
        pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
        if (pointers.size >= 2) {
          const mid = midpoint();
          const rect = canvasWrapEl.getBoundingClientRect();
          state.scale = Math.max(Math.min(pinch.scale, MIN_SCALE),
            Math.min(MAX_SCALE, pinch.scale * mid.distance / pinch.distance));
          setPan(mid.x - rect.left - pinch.worldX * state.scale, mid.y - rect.top - pinch.worldY * state.scale);
          return;
        }
        const dx = e.clientX - origin.x;
        const dy = e.clientY - origin.y;
        if (!dragging && Math.hypot(dx, dy) <= DRAG_THRESHOLD_PX) return;
        dragging = true;
        canvasWrapEl.classList.add("is-dragging");
        setPan(origin.tx + dx, origin.ty + dy);
      });

      function finishPointer(e) {
        if (!pointers.delete(e.pointerId)) return;
        if (pointers.size) { startGesture(); return; }
        state.isPointerActive = false;
        canvasWrapEl.classList.remove("is-dragging");
        if (!dragging && e.type === "pointerup") {
          if (pressedNode) onSelect(pressedNode.getAttribute("data-dag-node-id"), pressedNode);
          else onClearSelection();
        }
        pressedNode = null;
      }
      canvasWrapEl.addEventListener("pointerup", finishPointer);
      canvasWrapEl.addEventListener("pointercancel", finishPointer);
      canvasWrapEl.addEventListener("lostpointercapture", finishPointer);

      // Calibrated trackpad & wheel interactions (Figma/Miro style):
      // - Two-finger swipe / plain wheel => smooth 2D pan with soft bounds
      // - Trackpad pinch (ctrlKey or Safari gesture*) / Cmd+wheel => smooth proportional cursor zoom
      let inSafariGesture = false;
      let gestureStartScale = 1;

      canvasWrapEl.addEventListener("wheel", (e) => {
        if (!state.world || state.world.compFrames.length === 0) return;
        e.preventDefault();
        if (inSafariGesture && (e.ctrlKey || e.metaKey)) return;
        const action = computeWheelAction(e, state.scale);
        if (action.kind === "zoom") {
          zoomByFactor(action.factor, e.clientX, e.clientY);
        } else if (action.kind === "pan") {
          const vis = getVisibleCanvasRect();
          const next = clampPanOffset(
            state.tx + action.dx,
            state.ty + action.dy,
            state.scale,
            state.world.width,
            state.world.height,
            vis.width,
            vis.height
          );
          state.tx = next.tx;
          state.ty = next.ty;
          applyTransform();
        }
      }, { passive: false });

      canvasWrapEl.addEventListener("gesturestart", (e) => {
        if (!state.world || state.world.compFrames.length === 0) return;
        e.preventDefault();
        if (mobile() || pointers.size >= 2) return;
        inSafariGesture = true;
        gestureStartScale = state.scale;
      }, { passive: false });

      canvasWrapEl.addEventListener("gesturechange", (e) => {
        if (!state.world || state.world.compFrames.length === 0) return;
        e.preventDefault();
        if (!inSafariGesture || pointers.size >= 2) return;
        const rawScale = Number(e.scale);
        if (!Number.isFinite(rawScale) || rawScale <= 0 || !(state.scale > 0)) return;
        const targetScale = Math.max(Math.min(MIN_SCALE, gestureStartScale), Math.min(MAX_SCALE, gestureStartScale * rawScale));
        const hasPt = Number.isFinite(e.clientX) && Number.isFinite(e.clientY) && (e.clientX !== 0 || e.clientY !== 0);
        zoomByFactor(targetScale / state.scale, hasPt ? e.clientX : undefined, hasPt ? e.clientY : undefined);
      }, { passive: false });

      const finishSafariGesture = (e) => {
        if (!inSafariGesture) return;
        e.preventDefault?.();
        inSafariGesture = false;
      };
      canvasWrapEl.addEventListener("gestureend", finishSafariGesture, { passive: false });
      canvasWrapEl.addEventListener("gesturecancel", finishSafariGesture, { passive: false });

      // Minimap click/drag navigation (uses exact SVG CTM inverse to handle letterboxing accurately)
      let mmDragging = false;
      const panFromMinimap = (e) => {
        if (!state.world || !minimapSvgEl) return;
        let worldX;
        let worldY;
        const ctm = typeof minimapSvgEl.getScreenCTM === "function" ? minimapSvgEl.getScreenCTM() : null;
        if (ctm && typeof minimapSvgEl.createSVGPoint === "function") {
          const pt = minimapSvgEl.createSVGPoint();
          pt.x = e.clientX;
          pt.y = e.clientY;
          const svgPt = pt.matrixTransform(ctm.inverse());
          worldX = svgPt.x;
          worldY = svgPt.y;
        } else {
          const r = minimapSvgEl.getBoundingClientRect();
          if (r.width <= 0 || r.height <= 0) return;
          worldX = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width)) * state.world.width;
          worldY = Math.max(0, Math.min(1, (e.clientY - r.top) / r.height)) * state.world.height;
        }
        worldX = Math.max(0, Math.min(state.world.width, worldX));
        worldY = Math.max(0, Math.min(state.world.height, worldY));
        const vis = getVisibleCanvasRect();
        state.tx = vis.width / 2 - worldX * state.scale;
        state.ty = vis.height / 2 - worldY * state.scale;
        applyTransform();
      };
      minimapWrapEl.addEventListener("pointerdown", (e) => {
        if (e.button !== 0) return;
        e.stopPropagation();
        mmDragging = true;
        minimapWrapEl.setPointerCapture?.(e.pointerId);
        panFromMinimap(e);
      });
      minimapWrapEl.addEventListener("pointermove", (e) => {
        if (!mmDragging) return;
        panFromMinimap(e);
      });
      const stopMm = (e) => {
        if (!mmDragging) return;
        mmDragging = false;
        if (minimapWrapEl.hasPointerCapture?.(e.pointerId)) {
          minimapWrapEl.releasePointerCapture(e.pointerId);
        }
      };
      minimapWrapEl.addEventListener("pointerup", stopMm);
      minimapWrapEl.addEventListener("pointercancel", stopMm);
    }

    function ensureScaffold() {
      if (state.mounted) return;
      state.mounted = true;
      container.textContent = "";

      toolbarEl = document.createElement("div");
      toolbarEl.className = "dag-toolbar";

      noticeBarEl = document.createElement("div");
      noticeBarEl.className = "dag-notice-bar hidden";
      noticeBarEl.setAttribute("role", "status");

      cycleWarnEl = document.createElement("div");
      cycleWarnEl.className = "dag-cycle-warnings hidden";

      canvasWrapEl = document.createElement("div");
      canvasWrapEl.className = "dag-canvas-wrap";

      svgRootEl = svgEl("svg", {
        class: "dag-svg",
        role: "group",
        "aria-label": "任务依赖图，使用方向键切换任务，按回车或空格查看详情",
      });
      canvasWrapEl.appendChild(svgRootEl);

      // Legend overlay (bottom-left): 7 canonical states + orthogonal 返工 tag
      const legend = document.createElement("div");
      legend.className = "dag-legend";
      for (const [cls, txt] of [
        ["st-escalated", "需处理"],
        ["st-active", "执行中"],
        ["st-ready", "待开发"],
        ["st-review", "验收中"],
        ["st-blocked", "已阻塞"],
        ["st-pending", "等依赖"],
        ["st-done", "已完成"],
      ]) {
        const it = document.createElement("span");
        it.className = "dag-legend-item";
        const sw = document.createElement("span");
        sw.className = `dag-legend-dot dag-ld-${cls}`;
        const lb = document.createElement("span");
        lb.textContent = txt;
        it.append(sw, lb);
        legend.appendChild(it);
      }
      const rwLegend = document.createElement("span");
      rwLegend.className = "dag-legend-item";
      const rwBadge = document.createElement("span");
      rwBadge.className = "dag-legend-tag-rework";
      rwBadge.textContent = "返工";
      const rwLabel = document.createElement("span");
      rwLabel.textContent = "返工标记";
      rwLegend.append(rwBadge, rwLabel);
      legend.appendChild(rwLegend);
      const gestureHint = document.createElement("span");
      gestureHint.className = "dag-legend-hint";
      gestureHint.textContent = "双指/拖拽平移 · 捏合 / ⌘滚轮缩放";
      legend.appendChild(gestureHint);
      canvasWrapEl.appendChild(legend);

      minimapWrapEl = document.createElement("div");
      minimapWrapEl.className = "dag-minimap";
      minimapWrapEl.setAttribute("aria-label", "画布缩略图导航");
      minimapSvgEl = svgEl("svg", { class: "dag-minimap-svg" });
      minimapWrapEl.appendChild(minimapSvgEl);
      canvasWrapEl.appendChild(minimapWrapEl);

      trayDetailsEl = document.createElement("details");
      trayDetailsEl.className = "dag-tray hidden";
      trayDetailsEl.addEventListener("toggle", () => {
        state.trayOpen = trayDetailsEl.open;
        syncTrayToggle();
        collectKeyboardNodes();
      });

      stageEl = document.createElement("div");
      stageEl.className = "dag-stage";
      stageEl.append(canvasWrapEl, trayDetailsEl);
      container.append(toolbarEl, noticeBarEl, cycleWarnEl, stageEl);
      bindCanvasInteractions();

      if (typeof ResizeObserver === "function") {
        let previousRect = null;
        resizeObserver = new ResizeObserver(() => {
          if (container.classList.contains("hidden")) return;
          const rect = getVisibleCanvasRect();
          if (mobile() && previousRect && state.hasInitializedViewport) {
            state.tx += (rect.width - previousRect.width) / 2;
            state.ty += (rect.height - previousRect.height) / 2;
            applyTransform();
          }
          previousRect = rect;
          if (!state.hasInitializedViewport && state.world && state.world.compFrames.length > 0) {
            setReadableInitialViewport();
          } else {
            updateMinimapViewport();
            if (state.selectedId) panToNode(state.selectedId, { center: false });
          }
        });
        resizeObserver.observe(canvasWrapEl);
      }
    }

    function renderEmptyCanvas(model) {
      canvasWrapEl.classList.add("is-empty");
      svgRootEl.textContent = "";
      minimapWrapEl.classList.add("hidden");
      let emptyEl = canvasWrapEl.querySelector(".dag-empty-msg");
      if (!emptyEl) {
        emptyEl = document.createElement("div");
        emptyEl.className = "dag-empty-msg";
        canvasWrapEl.appendChild(emptyEl);
      }
      emptyEl.textContent = "";
      const p1 = document.createElement("p");
      p1.className = "dag-empty-title";
      const p2 = document.createElement("p");
      p2.className = "muted dag-empty-sub";
      if (model.totals.inScope === 0) {
        p1.textContent = state.scopeMode === "open" ? "当前没有未完成任务" : "当前范围内暂无任务";
        p2.textContent = state.scopeMode === "open"
          ? "可切换到「全部」查看历史已完成任务与依赖关系。"
          : "新建任务并配置前置依赖后，依赖拓扑将展示在此处。";
        emptyEl.append(p1, p2);
        if (state.scopeMode === "open" && allNodes.length > 0) {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "btn btn-primary btn-sm";
          btn.textContent = "切换到全部任务";
          btn.addEventListener("click", () => setScopeMode("all"));
          emptyEl.appendChild(btn);
        }
      } else {
        p1.textContent = "当前范围内暂无任务依赖连线";
        p2.textContent = `全部 ${model.totals.isolated} 项任务均无当前范围内的前置/后置边，已展开在下方列表。`;
        emptyEl.append(p1, p2);
      }
    }

    function rebuildAndRender() {
      ensureScaffold();
      renderedMobile = mobile();
      let model = computeGraphModel(allNodes, {
        scopeMode: state.scopeMode,
        viewFilter: state.viewFilter,
      });
      if (renderedMobile && !state.model && !model.components.length && allNodes.some(n => n.dependsOn.length)) {
        state.scopeMode = "all";
        model = computeGraphModel(allNodes, { scopeMode: state.scopeMode, viewFilter: state.viewFilter });
      }
      state.model = model;
      state.escalatedCycleIdx = -1;
      state.reworkCycleIdx = -1;
      state.activeCycleIdx = -1;
      state.highlightCycleIdx = -1;

      const cyclicComps = model.components.filter((c) => c.hasCycle);
      const acyclicComps = model.components.filter((c) => !c.hasCycle);
      const compFrames = arrangeComponentFrames(acyclicComps, state.direction);

      renderToolbar(model, compFrames);
      panelCards.clear();
      renderCycleWarnings(cyclicComps, model);

      const oldEmpty = canvasWrapEl.querySelector(".dag-empty-msg");
      if (compFrames.length > 0) {
        if (oldEmpty) oldEmpty.remove();
        canvasWrapEl.classList.remove("is-empty");
        state.world = buildCanvasSvg(model, compFrames);
        renderMinimap(state.world);
        if (!state.hasInitializedViewport) {
          setReadableInitialViewport();
        } else {
          applyTransform();
        }
      } else {
        state.world = { width: 0, height: 0, compFrames: [], nodeRects: new Map(), nodeEls: new Map(), edgeEls: [] };
        renderEmptyCanvas(model);
      }

      renderIsolatedTray(model, compFrames.length > 0);
      collectKeyboardNodes();
      state.searchResults = state.searchQuery
        ? computeRankedSearchResults(state.searchQuery, state.matchedIds)
        : [];
      if (!state.searchQuery || (state.searchTargetId && !state.searchResults.includes(state.searchTargetId))) {
        state.searchTargetId = null;
        state.searchIndex = -1;
      }
      syncVisualHighlights();
      onScopeChange(model.scopeSet);
    }

    function setScopeMode(nextMode) {
      const m = nextMode === "open_deps" || nextMode === "all" ? nextMode : "open";
      if (state.scopeMode === m && state.model) return;
      state.scopeMode = m;
      state.hasInitializedViewport = false;
      rebuildAndRender();
    }

    function findPanelCard(panelEl, taskId) {
      if (!panelEl || !taskId) return null;
      if (typeof panelEl.querySelectorAll === "function") {
        for (const el of panelEl.querySelectorAll(".dag-tray-card")) {
          if (el.dataset?.taskId === taskId) return el;
        }
      }
      if (typeof CSS !== "undefined" && typeof CSS.escape === "function" && typeof panelEl.querySelector === "function") {
        return panelEl.querySelector(`.dag-tray-card[data-task-id="${CSS.escape(taskId)}"]`);
      }
      return null;
    }

    function navigateToSearchTarget(taskId, optsNav) {
      const no = optsNav || {};
      if (!taskId) return false;
      if (!state.model) rebuildAndRender();
      if (!state.model) return false;

      if (!state.model.scopeSet.has(taskId) && state.model.rawNodeById.has(taskId)) {
        const targetNode = state.model.rawNodeById.get(taskId);
        if (no.allowScopeExpand && targetNode && isTerminalNode(targetNode)) {
          setScopeMode("all");
        } else {
          return false;
        }
      }

      state.searchTargetId = taskId;
      state.searchIndex = state.searchResults.indexOf(taskId);
      syncVisualHighlights();

      if (state.world && state.world.nodeEls.has(taskId)) {
        return panToNode(taskId, {
          center: true,
          ensureCanvasVisible: !!no.ensureCanvasVisible,
        });
      }

      if (trayDetailsEl && !trayDetailsEl.classList.contains("hidden")) {
        const trayCard = findPanelCard(trayDetailsEl, taskId);
        if (trayCard) {
          trayDetailsEl.open = true;
          state.trayOpen = true;
          if (typeof trayCard.scrollIntoView === "function") {
            trayCard.scrollIntoView({ behavior: "smooth", block: "center" });
          }
          return true;
        }
      }

      const cycCard = findPanelCard(cycleWarnEl, taskId);
      if (cycCard) {
        if (typeof cycCard.scrollIntoView === "function") {
          cycCard.scrollIntoView({ behavior: "smooth", block: "center" });
        }
        return true;
      }
      return false;
    }

    function stepSearch(delta) {
      if (!state.model) rebuildAndRender();
      if (!state.model || !state.searchQuery) return false;
      const results = state.searchResults;
      if (!results || results.length === 0) return false;
      const step = delta < 0 ? -1 : 1;
      const curIdx = state.searchTargetId ? results.indexOf(state.searchTargetId) : -1;
      let nextIdx;
      if (curIdx >= 0) {
        nextIdx = (curIdx + step + results.length) % results.length;
      } else {
        nextIdx = step < 0 ? results.length - 1 : 0;
      }
      return navigateToSearchTarget(results[nextIdx], {
        allowScopeExpand: true,
        ensureCanvasVisible: true,
      });
    }

    function revealSearchMatchIfOffscreen() {
      if (mobile() || !state.searchQuery || !state.model || state.searchResults.length === 0) {
        return false;
      }
      const inScope = state.searchResults.filter((id) => state.model.scopeSet.has(id));
      if (inScope.length === 0) return false;
      const anyVisibleOnCanvas = inScope.some((id) => isNodeVisibleInViewport(id));
      if (anyVisibleOnCanvas) return false;
      return navigateToSearchTarget(inScope[0], {
        allowScopeExpand: false,
        ensureCanvasVisible: false,
      });
    }

    function triggerRecentFocusFlash(taskId) {
      if (recentFocusTimer !== null) {
        clearTimeout(recentFocusTimer);
        recentFocusTimer = null;
      }
      state.recentFocusId = taskId || null;
      syncVisualHighlights();
      if (state.recentFocusId && typeof setTimeout === "function") {
        recentFocusTimer = setTimeout(() => {
          recentFocusTimer = null;
          state.recentFocusId = null;
          syncVisualHighlights();
        }, 2600);
      }
    }

    function applyLiveSyncPill() {
      if (!liveSyncBtnEl) return;
      liveSyncBtnEl.className = "dag-sync-pill is-" + (state.liveSyncMode || "live");
      const lbl = liveSyncBtnEl.querySelector(".dag-sync-label");
      if (lbl) lbl.textContent = state.liveSyncLabel || "实时同步";
    }

    function setLiveSyncState(mode, label) {
      state.liveSyncMode = mode || "live";
      if (typeof label === "string" && label) state.liveSyncLabel = label;
      applyLiveSyncPill();
    }

    function focusTask(taskId, optsFocus) {
      const fo = optsFocus || {};
      if (!state.model) rebuildAndRender();
      if (!state.model) return false;

      // Auto-expand scope when deep-linking or jumping to a done task
      if (!state.model.scopeSet.has(taskId) && state.model.rawNodeById.has(taskId)) {
        const targetNode = state.model.rawNodeById.get(taskId);
        if (targetNode && isTerminalNode(targetNode)) {
          setScopeMode("all");
        }
      }

      if (state.world && state.world.nodeEls.has(taskId)) {
        const nodeEl = state.world.nodeEls.get(taskId);
        panToNode(taskId, { center: !!fo.center });
        if (fo.openInspector) {
          onSelect(taskId, nodeEl);
        } else {
          state.selectedId = taskId;
          setTabStop(taskId);
          syncVisualHighlights();
        }
        if (fo.flash) triggerRecentFocusFlash(taskId);
        return true;
      }

      // Task is in isolated tray or cycle card
      if (trayDetailsEl && !trayDetailsEl.classList.contains("hidden")) {
        const trayCard = findPanelCard(trayDetailsEl, taskId);
        if (trayCard) {
          if (!trayDetailsEl.open) {
            trayDetailsEl.open = true;
            syncTrayToggle();
            collectKeyboardNodes();
          }
          state.trayOpen = true;
          if (typeof trayCard.scrollIntoView === "function") {
            trayCard.scrollIntoView({ behavior: "smooth", block: "center" });
          }
          if (fo.openInspector) {
            onSelect(taskId, trayCard);
          } else {
            state.selectedId = taskId;
            setTabStop(taskId);
            syncVisualHighlights();
          }
          if (fo.flash) triggerRecentFocusFlash(taskId);
          return true;
        }
      }
      const cycCard = findPanelCard(cycleWarnEl, taskId);
      if (cycCard) {
        if (typeof cycCard.scrollIntoView === "function") {
          cycCard.scrollIntoView({ behavior: "smooth", block: "center" });
        }
        if (fo.openInspector) onSelect(taskId, cycCard);
        else {
          state.selectedId = taskId;
          setTabStop(taskId);
          syncVisualHighlights();
        }
        if (fo.flash) triggerRecentFocusFlash(taskId);
        return true;
      }
      return false;
    }

    // SVG cards use fixed NODE_W/NODE_H. These inputs can actually change their placement.
    function sameLayout(node, prev) {
      return prev && node.prioNum === prev.prioNum &&
        (node.bucket === "parked") === (prev.bucket === "parked") &&
        (state.viewFilter !== "goal" || node.scope === prev.scope) &&
        (state.scopeMode === "all" || isTerminalNode(node) === isTerminalNode(prev)) &&
        node.dependsOn.length === prev.dependsOn.length && node.dependsOn.every((id, i) => id === prev.dependsOn[i]);
    }

    function updateGraphNodes() {
      const model = state.model;
      if (!model || model.viewFilter !== state.viewFilter || allNodes.length !== model.rawNodeById.size ||
          !allNodes.every(node => sameLayout(node, model.rawNodeById.get(node.id)))) return false;
      const changed = new Set();
      for (const node of allNodes) {
        const prev = model.rawNodeById.get(node.id);
        if (JSON.stringify(node) === JSON.stringify(prev)) continue;
        if (model.scopeSet.has(node.id)) {
          model.totals.active += Number(node.bucket === "active") - Number(prev.bucket === "active");
        }
        if (isDoneNode(node) !== isDoneNode(prev)) {
          for (const child of model.rawBlocksById.get(node.id)) {
            changed.add(child);
            const delta = isDoneNode(node) ? 1 : -1;
            model.doneDepCountById.set(child, model.doneDepCountById.get(child) + delta);
            model.unmetDepCountById.set(child, model.unmetDepCountById.get(child) - delta);
          }
        }
        Object.assign(prev, node);
        changed.add(node.id);
      }
      for (const id of changed) {
        const rect = state.world.nodeRects.get(id);
        const node = model.rawNodeById.get(id);
        if (!rect) {
          const card = panelCards.get(id);
          if (card) buildTrayCard(node, model, card.classList.contains("is-in-cycle"), card);
          continue;
        }
        renderNodeSvg(node, rect, model, state.world.nodeEls.get(id));
        const marker = state.world.minimapNodes?.get(id);
        if (marker) paintMinimapNode(marker, node, rect);
      }
      if (changed.size) {
        for (const comp of model.components) {
          comp.activeCount = comp.nodes.filter(n => n.bucket === "active").length;
          comp.escalatedCount = comp.nodes.filter(n => n.bucket === "escalated").length;
        }
        for (const frame of state.world.compFrames) {
          frame.titleEl.textContent = componentTitle(frame.comp, frame.layout);
        }
        renderToolbar(model, state.world.compFrames);
        if (model.isolatedNodes.some(n => changed.has(n.id))) {
          updateTraySummary(trayDetailsEl.querySelector(".dag-tray-summary"), model.isolatedNodes);
        }
      }
      state.searchResults = state.searchQuery ? computeRankedSearchResults(state.searchQuery, state.matchedIds) : [];
      syncVisualHighlights();
      onScopeChange(model.scopeSet);
      return true;
    }

    function syncCards(nextCards, syncOpts) {
      const so = syncOpts || {};
      allNodes = extractNodesFromCards(nextCards || []);
      if (so.filterCtx) {
        const fc = so.filterCtx;
        if (fc.view === "goal" || fc.view === "tasks") state.viewFilter = fc.view;
        if (fc.isSubFiltering !== undefined) state.isSubFiltering = !!fc.isSubFiltering;
        if (fc.statusVal !== undefined) state.filterStatusVal = fc.statusVal || "all";
        if (fc.matchedIds !== undefined) state.matchedIds = fc.matchedIds instanceof Set ? fc.matchedIds : null;
        if (fc.searchQuery !== undefined) state.searchQuery = String(fc.searchQuery || "").trim();
      }
      if (!state.mounted) return false;

      if (!updateGraphNodes()) {
        // Preserve exact world-center camera coordinates across live in-place updates
        const hadCamera = !!(state.hasInitializedViewport && state.world && state.world.compFrames.length > 0 && state.scale > 0);
        const visBefore = hadCamera ? getVisibleCanvasRect() : null;
        const worldCenterX = hadCamera ? (visBefore.width / 2 - state.tx) / state.scale : null;
        const worldCenterY = hadCamera ? (visBefore.height / 2 - state.ty) / state.scale : null;
        const prevScale = state.scale;

        rebuildAndRender();

        if (hadCamera && state.world && state.world.compFrames.length > 0 && Number.isFinite(worldCenterX) && Number.isFinite(worldCenterY)) {
          const visAfter = getVisibleCanvasRect();
          state.scale = prevScale;
          const clamped = clampPanOffset(
            visAfter.width / 2 - worldCenterX * state.scale,
            visAfter.height / 2 - worldCenterY * state.scale,
            state.scale,
            state.world.width,
            state.world.height,
            visAfter.width,
            visAfter.height,
          );
          state.tx = clamped.tx;
          state.ty = clamped.ty;
          applyTransform();
        }
      }
      if (so.focusTaskId) {
        focusTask(so.focusTaskId, { center: true, openInspector: !!so.openInspector, flash: so.flash !== false });
      }
      if (so.liveMode || so.liveLabel) {
        setLiveSyncState(so.liveMode || "synced", so.liveLabel || "已同步");
      }
      return true;
    }

    return {
      render(renderOpts) {
        const ro = renderOpts || {};
        const nextView = ro.view === "goal" ? "goal" : "tasks";
        const viewChanged = state.viewFilter !== nextView;
        const nextQuery = String(ro.searchQuery || "").trim();
        const queryChanged = state.searchQuery !== nextQuery;
        state.viewFilter = nextView;
        state.isSubFiltering = !!ro.isSubFiltering;
        state.filterStatusVal = ro.statusVal || "all";
        state.matchedIds = ro.matchedIds instanceof Set ? ro.matchedIds : null;
        state.searchQuery = nextQuery;

        let savedCamera;
        if (!state.mounted) {
          try { savedCamera = JSON.parse(sessionStorage.getItem(cameraKey())); } catch (_) {}
          if (savedCamera && ["open", "open_deps", "all"].includes(savedCamera.scope)) {
            state.scopeMode = savedCamera.scope;
            state.direction = savedCamera.direction === "LR" ? "LR" : "TB";
            if (typeof savedCamera.showRedundant === "boolean") state.showRedundant = savedCamera.showRedundant;
            if (typeof savedCamera.trayOpen === "boolean") state.trayOpen = savedCamera.trayOpen;
          }
        }
        const shellChanged = renderedMobile !== mobile();
        if (shellChanged || !state.mounted) state.showMinimap = !mobile();
        if (!state.mounted || !state.model || viewChanged || shellChanged) {
          if (viewChanged || shellChanged) state.hasInitializedViewport = false;
          state.searchTargetId = null;
          state.searchIndex = -1;
          rebuildAndRender();
          if (savedCamera && state.world && savedCamera.width > 0 &&
              savedCamera.width === state.world.width && savedCamera.height === state.world.height &&
              savedCamera.scale > 0 && savedCamera.scale <= MAX_SCALE && Number.isFinite(savedCamera.x) && Number.isFinite(savedCamera.y)) {
            const vis = getVisibleCanvasRect();
            state.scale = savedCamera.scale;
            state.tx = vis.width / 2 - savedCamera.x * state.scale;
            state.ty = vis.height / 2 - savedCamera.y * state.scale;
            applyTransform();
          }
        } else {
          state.searchResults = nextQuery ? computeRankedSearchResults(nextQuery, state.matchedIds) : [];
          if (!nextQuery || queryChanged || (state.searchTargetId && !state.searchResults.includes(state.searchTargetId))) {
            state.searchTargetId = null;
            state.searchIndex = -1;
          }
          syncVisualHighlights();
        }
      },
      cameraPose() { return { scale: state.scale, tx: state.tx, ty: state.ty }; },
      restoreCameraPose(pose) {
        if (!pose || ![pose.tx, pose.ty, pose.scale].every(Number.isFinite) || pose.scale <= 0) return;
        state.scale = pose.scale;
        state.tx = pose.tx;
        state.ty = pose.ty;
        applyTransform();
      },
      saveCameraState,
      saveMobileCamera,
      getTaskRelations(taskId) {
        const model = state.model;
        const node = model?.rawNodeById.get(taskId);
        if (!node) return null;
        const resolve = ids => (ids || []).map(id => model.rawNodeById.get(id));
        return { node, status: statusVisualMeta(node).badge, elapsed: resolveNodeElapsed(node),
          before: resolve(model.rawDepsById.get(taskId)), after: resolve(model.rawBlocksById.get(taskId)) };
      },
      setSelected(taskId) {
        state.selectedId = taskId || null;
        if (taskId) setTabStop(taskId);
        syncVisualHighlights();
      },
      onInspectorLayoutChange(taskId) {
        if (!state.mounted || container.classList.contains("hidden")) return;
        updateMinimapViewport();
        const tid = taskId || state.selectedId;
        if (tid) {
          const seq = state.cameraMoveSeq;
          requestAnimationFrame(() => {
            updateMinimapViewport();
            if (state.cameraMoveSeq === seq) {
              panToNode(tid, { center: false });
            }
          });
        }
      },
      stepSearch,
      revealSearchMatchIfOffscreen,
      getSearchState() {
        return {
          query: state.searchQuery,
          results: state.searchResults.slice(),
          targetId: state.searchTargetId,
          index: state.searchIndex,
        };
      },
      isTaskInScope(taskId) {
        return !!(state.model && state.model.scopeSet.has(taskId));
      },
      getScopeSummary() {
        if (!state.model) return { total: 0, matched: 0 };
        const total = state.model.totals.inScope;
        if (!state.isSubFiltering || !state.matchedIds) return { total, matched: total };
        let matched = 0;
        for (const id of state.model.scopeSet) {
          if (state.matchedIds.has(id)) matched += 1;
        }
        return { total, matched };
      },
      getNodeElement(taskId) {
        if (!taskId) return null;
        if (state.world && state.world.nodeEls.has(taskId)) return state.world.nodeEls.get(taskId);
        return container.querySelector(`.dag-tray-card[data-task-id="${CSS.escape(taskId)}"]`);
      },
      stepTask(currentId, delta) {
        if (!state.model) return false;
        const ordered = [];
        for (const c of state.model.components) {
          for (const n of c.nodes) ordered.push(n.id);
        }
        for (const n of state.model.isolatedNodes) ordered.push(n.id);
        if (ordered.length === 0) return false;
        let idx = ordered.indexOf(currentId);
        if (idx < 0) idx = delta > 0 ? 0 : ordered.length - 1;
        else idx = Math.max(0, Math.min(ordered.length - 1, idx + delta));
        return focusTask(ordered[idx], { openInspector: true, center: false });
      },
      focusTask,
      syncCards,
      setLiveSyncState,
      isInteracting() {
        return !!state.isPointerActive;
      },
      setScopeMode,
      refreshElapsed(nowSecOverride) {
        const nowRef = Number.isFinite(Number(nowSecOverride))
          ? Number(nowSecOverride)
          : (getNowSec ? getNowSec() : Date.now() / 1000);
        for (const ref of activeTimerRefs.values()) {
          if (ref.node.claimedAt === null) continue;
          const nextText = formatElapsedShort(nowRef - ref.node.claimedAt);
          if (!nextText) continue;
          ref.node.elapsed = nextText;
          if (nextText !== ref.lastElapsed) {
            ref.lastElapsed = nextText;
            const m = computeElapsedPillMetrics(nextText);
            ref.pillRect.setAttribute("x", String(m.x));
            ref.pillRect.setAttribute("width", String(m.w));
            ref.pillText.setAttribute("x", String(m.x + m.w / 2));
            ref.pillText.textContent = nextText;
            if (ref.reworkTextEl) {
              ref.reworkTextEl.setAttribute("x", String(m.x - 6));
            }
            const nextFootRight = m.x - 6 - ref.reworkReserveW;
            ref.footText.textContent = truncateToWidth(ref.footLabel, Math.max(40, nextFootRight - 25), 10.8, true);
            ref.g.setAttribute("data-dag-elapsed", nextText);
          }
          const meta = buildNodeMetaText(ref.node, ref.visMeta, ref.doneDeps, ref.unmetDeps, nextText, nowRef);
          ref.titleTag.textContent = meta.tooltip;
          ref.g.setAttribute("aria-label", meta.ariaLabel);
        }
      },
    };
  }

  global.__DCP_DAG__ = {
    createController,
    formatElapsedShort,
    formatStartClock,
    buildElapsedTooltip,
    _formatElapsedShort: formatElapsedShort,
    _computeGraphModel: computeGraphModel,
    _layoutComponent: layoutComponent,
    _buildEdgeSvgPath: buildEdgeSvgPath,
    _wrapLines: wrapLines,
    _computeWheelAction: computeWheelAction,
    _clampPanOffset: clampPanOffset,
  };
})(typeof window !== "undefined" ? window : globalThis);
