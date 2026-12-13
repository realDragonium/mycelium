// Force-directed graph view for Mycelium.
import { useCallback, useState, useEffect, useRef, useMemo, type ReactNode } from 'react';
import { useAsync } from './use-async';
import { fitCamera, neighbourhood, type Point } from './graph-fit';
import { KindTag, RecordTag } from './lib';
import { usePrefs, type Prefs } from './prefs';
import { useRouter } from './router';
import { loadEntityPositions, substrate, walkWhenLeaves, type IndexedRecord, type SubstrateData, type SubstrateIndex, type When } from './data';

// Low enough to fit the baked entity layout, which entities are pinned to.
const MIN_ZOOM = 0.05;

type GraphNodeKind = 'statement' | 'entity';
type GraphEdgeKind = 'statement' | 'mention' | 'entity';
interface GraphNode { id: string; kind: GraphNodeKind; claimKind?: string; label: string }
interface GraphEdge { source: string; target: string; link_type: string; kind: GraphEdgeKind; when?: When }
interface SimNode extends GraphNode {
  x: number; y: number; vx: number; vy: number; degree: number;
  fxAcc: number; fyAcc: number;
}
interface SimEdge extends GraphEdge { src: SimNode; tgt: SimNode; weight: number }
interface Panning { startX: number; startY: number; panX: number; panY: number }
interface ConditionHit extends Point { leafId: string }
interface GraphSimulation {
  nodes: SimNode[]; edges: SimEdge[]; idMap: Record<string, SimNode>;
  dragging: { node: SimNode; startX: number; startY: number } | null; pan: Point; zoom: number; panning: Panning | null;
  running: boolean; wakeUntil: number; condHits?: ConditionHit[]; condClick?: ConditionHit | null;
  // Set while the camera follows the layout, framing `focus`'s neighbourhood
  // or the whole graph; cleared once it settles or the user pans or zooms.
  framing: { focus: string | null } | null;
}
interface GraphDrawState {
  selectedId: string | null; hoverId: string | null; neighborhood: Set<string> | null;
  activeTypes: Set<string>; showEntities: boolean; showStatements: boolean;
  theme: Prefs['theme']; searchMatches: Set<string> | null;
}
interface SelectedNeighbor { dir: 'out' | 'in'; link_type: string; target: IndexedRecord }

const LINK_TYPE_COLORS_LIGHT: Record<string, string> = {
  'contains':   '#6b3a8c',
  'triggers':   '#b14b1f',
  'enables':    '#2f6b51',
  'requires':   '#7c2f2a',
  'precedes':   '#4a5d8a',
  'implies':    '#6e5a1c',
  'uses':       '#355e3b',
  'follows':    '#4a5d8a',
  'depends-on': '#7c2f2a',
  'constrains': '#5a4a3a',
  'links-to':   '#6e5a1c',
  'mentions':   '#94897a',
  'describes':  '#0d9488',
  'applies-to': '#b45309',
  'involves':   '#7c3aed',
};
const LINK_TYPE_COLORS_DARK: Record<string, string> = {
  'contains':   '#c9a8e0',
  'triggers':   '#e8a385',
  'enables':    '#93c19d',
  'requires':   '#d99183',
  'precedes':   '#98abd1',
  'implies':    '#d4ba6e',
  'uses':       '#93c19d',
  'follows':    '#98abd1',
  'depends-on': '#d99183',
  'constrains': '#c9bca0',
  'links-to':   '#d4ba6e',
  'mentions':   '#6e6757',
  'describes':  '#5eead4',
  'applies-to': '#fcd34d',
  'involves':   '#c4b5fd',
};

// One synthetic statement→entity edge type per claim kind. New kinds
// added to the substrate fall through to `mentions` (visible but
// neutral grey-dashed) until they're registered here, at which point
// they get their own color and default-on visibility. Single source of
// truth so the renderer, the toolbar, the activeTypes default, and the
// side-panel neighbor list never disagree.
const STMT_ENTITY_EDGE_BY_KIND: Record<string, string> = {
  state:      'describes',
  capability: 'applies-to',
  event:      'involves',
};
const stmtEntityEdgeType = (claimKind: string) => STMT_ENTITY_EDGE_BY_KIND[claimKind] || 'mentions';
const KNOWN_STMT_ENTITY_TYPES = new Set(Object.values(STMT_ENTITY_EDGE_BY_KIND));

// `data` and `index` are optional — when omitted, GraphView reads the
// full substrate from the globals (the original behaviour). Callers
// that want a scoped view (e.g. drafts detail) pass their own dataset
// and matching `buildIndex(data)` result. Same component, same drawing
// + interaction code path — no parallel renderer to drift out of sync.
//
// `embedded` switches the surrounding chrome — drops the 320px detail
// sidepanel and uses the parent container's height instead of a viewport
// calc. Use it when GraphView is mounted inside a smaller area (the
// draft detail page, future inline-graph spots). The canvas itself and
// every interaction stay identical.
// `layout="spiral"` places entities by mention count around the middle
// rather than at their baked positions: a neighbourhood's entities are
// scattered across the baked map, so framing them all leaves every node a dot.
function GraphView({ focusId = null, data: dataProp, index: indexProp, embedded = false, scope, layout = 'baked' }: {
  focusId?: string | null; data?: SubstrateData; index?: SubstrateIndex; embedded?: boolean; scope?: ReactNode;
  layout?: 'baked' | 'spiral';
}) {
  const { go } = useRouter();
  const { theme } = usePrefs().prefs;
  const data = dataProp || substrate.data;
  const idx = indexProp || substrate.index;

  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const containerRef = useRef<HTMLDivElement | null>(null);
  const [hoverId, setHoverId] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(focusId || null);
  const [focusMode, setFocusMode] = useState(false);
  const [showEntities, setShowEntities] = useState(true);
  const [showStatements, setShowStatements] = useState(true);
  const [searchQuery, setSearchQuery] = useState('');

  // Set of node ids that match the current search query — entities by
  // any of their names, statements by title/text. Case-insensitive
  // substring match. Empty when the query is blank.
  const searchMatches = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    if (!q) return null;
    const set = new Set<string>();
    for (const e of data.entities) {
      const names = (idx.namesByEntity[e.id] || []).map(n => n.text);
      const hay = [e.name, e.description || '', ...names].join(' ').toLowerCase();
      if (hay.includes(q)) set.add(e.id);
    }
    for (const b of data.statements) {
      const hay = ((b.title || '') + ' ' + (b.text || '')).toLowerCase();
      if (hay.includes(q)) set.add(b.id);
    }
    return set;
  }, [searchQuery, data, idx.namesByEntity]);
  const [activeTypes, setActiveTypes] = useState(() => {
    // Statement→entity mention is structural for every claim kind: a
    // state, capability, or event without its mentioned entities reads
    // as floating. So all registered per-kind edge types are on by
    // default. The plain `mentions` fallback (used only for unknown
    // kinds) stays opt-in so a new kind can't suddenly fill the canvas
    // with un-styled noise before it gets its own entry in
    // STMT_ENTITY_EDGE_BY_KIND.
    const s = new Set<string>();
    data.links.forEach(l => s.add(l.link_type));
    data.entity_links.forEach(l => s.add(l.link_type));
    KNOWN_STMT_ENTITY_TYPES.forEach(t => s.add(t));
    return s;
  });

  // When new link types appear in the data (after an authoring round-trip
  // or a server data refresh), surface them as visible-by-default so they
  // don't silently hide. Existing user toggle decisions are preserved —
  // we only ADD newly-seen types.
  useEffect(() => {
    const seen = new Set<string>();
    data.links.forEach(l => seen.add(l.link_type));
    data.entity_links.forEach(l => seen.add(l.link_type));
    setActiveTypes(prev => {
      let changed = false;
      const next = new Set(prev);
      for (const t of seen) {
        if (!next.has(t)) { next.add(t); changed = true; }
      }
      return changed ? next : prev;
    });
  }, [data]);

  // Build node list once
  const { nodes, edges } = useMemo(() => {
    const nodes: GraphNode[] = [];
    data.statements.forEach(b => nodes.push({
      id: b.id, kind: 'statement', claimKind: b.kind,
      label: b.title || b.text.slice(0, 60),
    }));
    data.entities.forEach(e => nodes.push({ id: e.id, kind: 'entity', label: e.name }));

    const edges: GraphEdge[] = [];
    data.links.forEach(l => edges.push({
      source: l.from, target: l.to, link_type: l.link_type, kind: 'statement',
      when: l.when,  // carried so the renderer can draw condition connectors
    }));
    // Statement→entity edges. Every mention is structural: a claim of
    // any kind without its mentioned entities reads as floating. Edge
    // *type* is per kind (describes / applies-to / involves) so the
    // renderer can color-code them and the toolbar can toggle each
    // independently — but the existence of a line doesn't depend on
    // the kind. New kinds inherit the dashed grey `mentions` fallback
    // until they earn their own type in STMT_ENTITY_EDGE_BY_KIND.
    data.statements.forEach(b => {
      const link_type = stmtEntityEdgeType(b.kind);
      b.mentions.forEach(eid => edges.push({
        source: b.id, target: eid, link_type, kind: 'mention',
      }));
    });
    // Entity↔entity edges (parent/subsidiary, kind-of, partner-of, etc.).
    // Tagged with kind: 'entity' so we can render them distinctly from
    // statement-links — typically slightly thicker and drawn last so
    // structural relationships read above the statement cloud.
    data.entity_links.forEach(l => edges.push({
      source: l.from, target: l.to, link_type: l.link_type, kind: 'entity',
    }));
    return { nodes, edges };
  }, [data]);

  // Focus neighborhood set
  const neighborhood = useMemo(() => {
    if (!focusMode || !selectedId) return null;
    const set = new Set([selectedId]);
    edges.forEach(e => {
      if (e.source === selectedId) set.add(e.target);
      if (e.target === selectedId) set.add(e.source);
    });
    return set;
  }, [focusMode, selectedId, edges]);

  // Simulation state — kept in refs so we can animate without re-render
  const simRef = useRef<GraphSimulation | null>(null);
  // The focus to frame when the simulation is built after the focus arrived.
  const framingFocusRef = useRef<string | null>(null);

  const { state: positions } = useAsync(useCallback((signal: AbortSignal) =>
    layout === 'spiral' ? Promise.resolve(null) : loadEntityPositions(signal), [layout]));

  useEffect(() => {
    if (positions.status === 'loading') return;
    const baked = positions.status === 'ready' ? positions.data : null;
    const container = containerRef.current;
    const canvas = canvasRef.current;
    if (!container || !canvas) return;

    const context = canvas.getContext('2d');
    if (!context) return;
    const ctx: CanvasRenderingContext2D = context;
    const dpr = window.devicePixelRatio || 1;

    let width = container.clientWidth;
    let height = container.clientHeight;
    const resize = () => {
      width = container.clientWidth;
      height = container.clientHeight;
      canvas.width = width * dpr;
      canvas.height = height * dpr;
      canvas.style.width = width + 'px';
      canvas.style.height = height + 'px';
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    };
    resize();
    const ro = new ResizeObserver(resize);
    ro.observe(container);

    if (!simRef.current) {
      const COMPACT_MULT = embedded ? 0.45 : 1;
      const ORIGIN_X = width / 2, ORIGIN_Y = height / 2;
      // Deterministic PRNG (mulberry32) so refreshing the page lays
      // the graph out identically. Seed is a hash of the sorted node
      // ids, so the same dataset always seeds the same way but a
      // different graph gets its own distinct pattern.
      let seed = 0x9e3779b9;
      const ids = nodes.map(n => n.id).sort();
      for (const id of ids) {
        for (let k = 0; k < id.length; k++) {
          seed = Math.imul(seed ^ id.charCodeAt(k), 0x85ebca6b);
          seed ^= seed >>> 13;
        }
      }
      const rand = () => {
        seed |= 0; seed = (seed + 0x6D2B79F5) | 0;
        let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
        t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
        return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
      };
      const jitter = (s: number) => (rand() * 2 - 1) * s;

      const ENTITY_LAYOUT_SCALE = 1.6 * COMPACT_MULT;
      const entityIdx = nodes.filter(n => n.kind === 'entity');
      const entityPos: Record<string, { x: number; y: number }> = {};
      if (layout === 'spiral') {
        const mentions = (id: string) => (idx.mentionsByEntity[id] || []).length;
        [...entityIdx].sort((a, b) => mentions(b.id) - mentions(a.id)).forEach((e, i) => {
          const r = 140 * COMPACT_MULT * Math.sqrt(i);
          const angle = i * 2.39996;
          entityPos[e.id] = { x: ORIGIN_X + r * Math.cos(angle), y: ORIGIN_Y + r * Math.sin(angle) };
        });
      } else {
        for (const e of entityIdx) {
          const p = baked?.get(e.id);
          entityPos[e.id] = p
            ? { x: ORIGIN_X + p.x * ENTITY_LAYOUT_SCALE, y: ORIGIN_Y + p.y * ENTITY_LAYOUT_SCALE }
            : { x: ORIGIN_X + jitter(80), y: ORIGIN_Y + jitter(80) };
        }
      }

      let cgx = 0, cgy = 0;
      const placedPositions = Object.values(entityPos);
      if (placedPositions.length) {
        for (const p of placedPositions) { cgx += p.x; cgy += p.y; }
        cgx /= placedPositions.length; cgy /= placedPositions.length;
      } else {
        cgx = ORIGIN_X; cgy = ORIGIN_Y;
      }

      // Start a statement near its most connected entity, or at the centre if it mentions none.
      const entityDegreeMap: Record<string, number> = {};
      for (const e of entityIdx) entityDegreeMap[e.id] = 0;
      for (const ed of edges) {
        if (ed.kind !== 'entity') continue;
        if (entityDegreeMap[ed.source] !== undefined) entityDegreeMap[ed.source]++;
        if (entityDegreeMap[ed.target] !== undefined) entityDegreeMap[ed.target]++;
      }
      const STMT_SPAWN_RADIUS = 320 * COMPACT_MULT;
      const np = nodes.map((n): SimNode => {
        if (n.kind === 'entity') {
          const p = entityPos[n.id];
          return {
            ...n,
            x: p.x, y: p.y,
            vx: 0, vy: 0,
            degree: 0,
            fxAcc: 0, fyAcc: 0,
          };
        }
        let anchor = { x: cgx, y: cgy };
        let bestDegree = -1;
        for (const id of idx.statements[n.id].mentions) {
          if (entityDegreeMap[id] > bestDegree) {
            anchor = entityPos[id];
            bestDegree = entityDegreeMap[id];
          }
        }
        return {
          ...n,
          x: anchor.x + jitter(STMT_SPAWN_RADIUS),
          y: anchor.y + jitter(STMT_SPAWN_RADIUS),
          vx: 0, vy: 0,
          degree: 0,
          fxAcc: 0, fyAcc: 0,
        };
      });
      const idMap: Record<string, SimNode> = {};
      np.forEach(n => idMap[n.id] = n);
      const ep: SimEdge[] = edges.flatMap(e => {
        const src = idMap[e.source];
        const tgt = idMap[e.target];
        return src && tgt ? [{ ...e, src, tgt, weight: 1 }] : [];
      });
      // Entity links still count toward the degree used to weight mention springs.
      for (const e of ep) {
        e.src.degree++;
        e.tgt.degree++;
      }
      for (const e of ep) {
        e.weight = 1 / Math.sqrt(e.src.degree * e.tgt.degree);
      }
      const initialWakeMs = Math.min(12000, 2500 + np.length * 2);
      simRef.current = {
        nodes: np, edges: ep, idMap,
        dragging: null, pan: {x:0,y:0}, zoom: 1, panning: null,
        // Quench state — when total kinetic energy drops below a small
        // threshold, the RAF loop pauses. Any user interaction (drag,
        // hover, pan, zoom, toolbar toggle) bumps `wakeUntil` so the
        // sim runs for a brief window even when the graph was settled.
        running: true, wakeUntil: performance.now() + initialWakeMs,
        framing: { focus: framingFocusRef.current },
      };
    }
    const sim = simRef.current;
    let raf = 0;
    const wake = (ms = 600) => { sim.wakeUntil = performance.now() + ms; if (!sim.running) { sim.running = true; raf = requestAnimationFrame(step); } };

    // Mouse handling
    const screenToWorld = (sx: number, sy: number): Point => ({
      x: (sx - sim.pan.x) / sim.zoom,
      y: (sy - sim.pan.y) / sim.zoom,
    });

    const findNodeAt = (sx: number, sy: number): SimNode | null => {
      const w = screenToWorld(sx, sy);
      for (let i = sim.nodes.length - 1; i >= 0; i--) {
        const n = sim.nodes[i];
        const r = nodeRadius(n);
        if (Math.hypot(n.x - w.x, n.y - w.y) <= r + 4 / sim.zoom) return n;
      }
      return null;
    };

    // Hit-test the condition markers (drawn each frame at edge midpoints).
    // Generous radius so the marker is comfortable to click — the visible
    // disc is 5.5px but the hit area is ~10 to forgive imprecise clicks.
    // Returns the first leaf statement_id that lives in the marker's
    // when-tree; for composite AND/OR trees that's the first leaf, which
    // is the simplest "which underlying statement do I jump to" answer
    // and keeps clicking deterministic.
    const findCondHitAt = (sx: number, sy: number): ConditionHit | null => {
      if (!sim.condHits || !sim.condHits.length) return null;
      const w = screenToWorld(sx, sy);
      const tol = 10 / sim.zoom;
      for (let i = sim.condHits.length - 1; i >= 0; i--) {
        const h = sim.condHits[i];
        if (Math.hypot(h.x - w.x, h.y - w.y) <= tol) return h;
      }
      return null;
    };

    const onMouseDown = (e: MouseEvent) => {
      const rect = canvas.getBoundingClientRect();
      const sx = e.clientX - rect.left;
      const sy = e.clientY - rect.top;
      const n = findNodeAt(sx, sy);
      if (n) {
        sim.dragging = { node: n, startX: sx, startY: sy };
        n.vx = 0; n.vy = 0;
        wake(2000);  // a drag wants the sim live so neighbors react
        return;
      }
      const hit = findCondHitAt(sx, sy);
      if (hit) {
        // Defer the selection to mouseup so a drag-away cancels it,
        // matching node-click behavior. Stash the pending hit on sim
        // so onMouseUp can read it without re-running hit testing.
        sim.condClick = { x: sx, y: sy, leafId: hit.leafId };
        wake();
        return;
      }
      sim.panning = { startX: sx, startY: sy, panX: sim.pan.x, panY: sim.pan.y };
      wake();      // pan only needs the next paint, the layout itself isn't moving
    };
    const onMouseMove = (e: MouseEvent) => {
      const rect = canvas.getBoundingClientRect();
      const sx = e.clientX - rect.left;
      const sy = e.clientY - rect.top;
      if (sim.dragging) {
        const w = screenToWorld(sx, sy);
        sim.framing = null;
        sim.dragging.node.x = w.x;
        sim.dragging.node.y = w.y;
        wake(2000);
      } else if (sim.panning) {
        sim.framing = null;
        sim.pan.x = sim.panning.panX + (sx - sim.panning.startX);
        sim.pan.y = sim.panning.panY + (sy - sim.panning.startY);
        wake();
      } else {
        const n = findNodeAt(sx, sy);
        const cond = n ? null : findCondHitAt(sx, sy);
        const next = n ? n.id : null;
        setHoverId((prev) => next === prev ? prev : next);
        canvas.style.cursor = (n || cond) ? 'pointer' : 'grab';
        if (next || cond) wake(150);  // hover halo needs one repaint, not a full sim
      }
    };
    const onMouseUp = (e: MouseEvent) => {
      const rect = canvas.getBoundingClientRect();
      const sx = e.clientX - rect.left;
      const sy = e.clientY - rect.top;
      const moved = sim.panning && (Math.abs(sx - sim.panning.startX) + Math.abs(sy - sim.panning.startY) > 4);
      if (sim.dragging) {
        const { node, startX, startY } = sim.dragging;
        if (Math.hypot(sx - startX, sy - startY) <= 4) {
          setSelectedId(prev => prev === node.id ? null : node.id);
        }
        sim.dragging = null;
      } else if (sim.condClick) {
        const dx = sx - sim.condClick.x;
        const dy = sy - sim.condClick.y;
        if (Math.hypot(dx, dy) <= 5) {
          const target = sim.condClick.leafId;
          setSelectedId((prev) => prev === target ? null : target);
        }
        sim.condClick = null;
      } else if (sim.panning && !moved) {
        // Background click — clear selection so the side panel returns
        // to the empty state.
        setSelectedId(null);
      }
      sim.panning = null;
    };
    const onDblClick = (e: MouseEvent) => {
      const rect = canvas.getBoundingClientRect();
      const sx = e.clientX - rect.left;
      const sy = e.clientY - rect.top;
      const n = findNodeAt(sx, sy);
      if (n) {
        go(n.kind === 'entity' ? { view: 'entity', id: n.id } : { view: 'statement', id: n.id });
      }
    };
    const onWheel = (e: WheelEvent) => {
      e.preventDefault();
      const rect = canvas.getBoundingClientRect();
      const sx = e.clientX - rect.left;
      const sy = e.clientY - rect.top;
      const factor = Math.exp(-e.deltaY * 0.0015);
      const newZoom = Math.max(MIN_ZOOM, Math.min(3, sim.zoom * factor));
      sim.framing = null;
      // zoom around cursor
      sim.pan.x = sx - (sx - sim.pan.x) * (newZoom / sim.zoom);
      sim.pan.y = sy - (sy - sim.pan.y) * (newZoom / sim.zoom);
      sim.zoom = newZoom;
      wake();
    };

    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setSelectedId(null);
    };

    canvas.addEventListener('mousedown', onMouseDown);
    window.addEventListener('mousemove', onMouseMove);
    window.addEventListener('mouseup', onMouseUp);
    canvas.addEventListener('dblclick', onDblClick);
    canvas.addEventListener('wheel', onWheel, { passive: false });
    window.addEventListener('keydown', onKeyDown);

    // Visibility filters affect drawing only, so toggling a link type leaves the layout stable.
    const REPULSE = 2200;
    const LINK_DIST = 160 * (embedded ? 0.5 : 1);
    // A popular entity can have hundreds of mention springs.
    const LINK_K_DEFAULT = 0.03;
    const LINK_K_MENTIONS = 0.01;
    // Cell size matters: too small and most pairs spill into multi-cell
    // checks; too large and the 3×3 neighborhood approaches O(N²) again.
    // 110 keeps each cell to a handful of nodes at typical link distance.
    const CELL = 110;
    // Nodes farther apart than this contribute negligibly to repulsion
    // anyway (~1/d²), so the spatial truncation is essentially exact.
    const REPULSE_CUTOFF_SQ = (CELL * 1.5) * (CELL * 1.5);
    const QUENCH_KE = 0.25;     // total KE per node below which we sleep
    const DAMPING = 0.78;
    const TIME_STEP = 0.05;
    // Caps tame transient spikes — per-node total force, then per-node
    // velocity. Without these, a high-degree node accumulates many
    // simultaneous spring forces and the integrator translates them
    // into hundreds-of-pixels jumps that look like flying.
    const MAX_F = 40;
    const MAX_F_SQ = MAX_F * MAX_F;
    const MAX_V = 180;
    const MAX_V_SQ = MAX_V * MAX_V;

    const integrate = () => {
      let ke = 0;
      // Bucket nodes into cells. A flat Map keyed by `gx*M+gy` is faster
      // than nested objects/maps in V8 for this size.
      const grid = new Map<number, SimNode[]>();
      for (const n of sim.nodes) {
        n.fxAcc = 0; n.fyAcc = 0;  // reset force accumulator
        const gx = Math.floor(n.x / CELL);
        const gy = Math.floor(n.y / CELL);
        const key = gx * 100000 + gy;
        let bucket = grid.get(key);
        if (!bucket) { bucket = []; grid.set(key, bucket); }
        bucket.push(n);
      }

      // Repulsion: only check the node's own cell + 8 neighbors.
      for (const a of sim.nodes) {
        if (a.kind === 'entity' || a === sim.dragging?.node) continue;
        const gx = Math.floor(a.x / CELL);
        const gy = Math.floor(a.y / CELL);
        for (let dx = -1; dx <= 1; dx++) {
          for (let dy = -1; dy <= 1; dy++) {
            const bucket = grid.get((gx + dx) * 100000 + (gy + dy));
            if (!bucket) continue;
            for (const b of bucket) {
              if (a === b) continue;
              const ddx = a.x - b.x;
              const ddy = a.y - b.y;
              const d2 = ddx * ddx + ddy * ddy + 0.01;
              if (d2 > REPULSE_CUTOFF_SQ) continue;
              const d = Math.sqrt(d2);
              const f = REPULSE / d2;
              a.fxAcc += (ddx / d) * f;
              a.fyAcc += (ddy / d) * f;
            }
          }
        }
      }

      // Entities stay pinned, but still repel and attract statements.
      for (const e of sim.edges) {
        if (e.kind === 'entity') continue;
        const dx = e.tgt.x - e.src.x;
        const dy = e.tgt.y - e.src.y;
        const d = Math.hypot(dx, dy) + 0.01;
        const k = e.link_type === 'mentions' ? LINK_K_MENTIONS : LINK_K_DEFAULT;
        const f = (d - LINK_DIST) * k * e.weight;
        const fx = (dx / d) * f;
        const fy = (dy / d) * f;
        e.src.fxAcc += fx; e.src.fyAcc += fy;
        if (e.kind === 'statement') {
          e.tgt.fxAcc -= fx; e.tgt.fyAcc -= fy;
        }
      }

      // Damp + cap + integrate in one pass.
      for (const n of sim.nodes) {
        if (n.kind === 'entity' || n === sim.dragging?.node) continue;
        const fmag2 = n.fxAcc * n.fxAcc + n.fyAcc * n.fyAcc;
        if (fmag2 > MAX_F_SQ) {
          const scale = MAX_F / Math.sqrt(fmag2);
          n.fxAcc *= scale;
          n.fyAcc *= scale;
        }
        n.vx = (n.vx + n.fxAcc) * DAMPING;
        n.vy = (n.vy + n.fyAcc) * DAMPING;
        const vmag2pre = n.vx * n.vx + n.vy * n.vy;
        if (vmag2pre > MAX_V_SQ) {
          const scale = MAX_V / Math.sqrt(vmag2pre);
          n.vx *= scale;
          n.vy *= scale;
        }
        n.x += n.vx * TIME_STEP;
        n.y += n.vy * TIME_STEP;
        ke += n.vx * n.vx + n.vy * n.vy;
      }
      return ke;
    };

    const step = () => {
      const now = performance.now();
      // Four short steps per frame keep drags responsive while the graph settles.
      let ke = 0;
      for (let sub = 0; sub < 4; sub++) ke = integrate();
      if (sim.framing) frame(sim.framing.focus);
      draw();

      // Quench: stop the RAF loop if both (a) the layout has settled
      // and (b) no user interaction has bumped wakeUntil into the
      // future. Anything that wants the loop running calls wake().
      const settled = ke < QUENCH_KE * sim.nodes.length;
      if (settled && now > sim.wakeUntil) {
        sim.framing = null;
        sim.running = false;
        return;  // do NOT requestAnimationFrame
      }
      raf = requestAnimationFrame(step);
    };

    function frame(focus: string | null) {
      const focused = focus ? neighbourhood(focus, sim.nodes, sim.edges) : [];
      const camera = fitCamera(focused.length ? focused : sim.nodes, width, height, MIN_ZOOM, 2.5);
      if (camera) { sim.pan = camera.pan; sim.zoom = camera.zoom; }
    }

    function nodeRadius(n: SimNode) {
      if (n.kind === 'statement') return 6;
      // entity bigger if more mentions
      const mentions = (idx.mentionsByEntity[n.id] || []).length;
      return 5 + Math.min(mentions, 6) * 1.4;
    }

    function draw() {
      const s = drawRef.current.state;
      if (!s) return;
      ctx.clearRect(0, 0, width, height);

      // Background subtle dot grid
      ctx.save();
      ctx.translate(sim.pan.x, sim.pan.y);
      ctx.scale(sim.zoom, sim.zoom);

      const colors = s.theme === 'dark' ? LINK_TYPE_COLORS_DARK : LINK_TYPE_COLORS_LIGHT;
      const edgeAlpha = s.theme === 'dark' ? 0.5 : 0.55;
      const dimAlpha = 0.08;
      const bgColor = s.theme === 'dark' ? '#0a0a0c' : '#ffffff';
      const fgColor = s.theme === 'dark' ? '#f4f4f5' : '#18181b';

      // Precompute the node-id sets that count as "incident to" the
      // current selection, hover, and search matches. Doing this once
      // per frame turns the per-node dim check from O(E) into O(1)
      // lookups.
      const selNeighbors = new Set<string>();
      const hovNeighbors = new Set<string>();
      const searchNeighbors = new Set<string>();
      const searchActive = s.searchMatches && s.searchMatches.size > 0;
      if (s.selectedId || s.hoverId || searchActive) {
        for (const e of sim.edges) {
          if (s.selectedId) {
            if (e.source === s.selectedId) selNeighbors.add(e.target);
            else if (e.target === s.selectedId) selNeighbors.add(e.source);
          }
          if (s.hoverId) {
            if (e.source === s.hoverId) hovNeighbors.add(e.target);
            else if (e.target === s.hoverId) hovNeighbors.add(e.source);
          }
          if (searchActive) {
            // Treat each match like a clicked node — its direct
            // neighbors stay in focus too, so the user can read
            // structure around the match without losing context.
            if (s.searchMatches?.has(e.source)) searchNeighbors.add(e.target);
            if (s.searchMatches?.has(e.target)) searchNeighbors.add(e.source);
          }
        }
      }

      // Edges
      for (const e of sim.edges) {
        if (!s.activeTypes.has(e.link_type)) continue;
        const inHood = !s.neighborhood || (s.neighborhood.has(e.source) && s.neighborhood.has(e.target));
        const incidentToSel = s.selectedId && (e.source === s.selectedId || e.target === s.selectedId);
        const incidentToHover = s.hoverId && (e.source === s.hoverId || e.target === s.hoverId);
        // Search dimming mirrors selection dimming: an edge stays full
        // opacity if it's incident to ANY match, dim otherwise. Same
        // rule as "click a node, see its neighborhood."
        const incidentToMatch = searchActive && (s.searchMatches?.has(e.source) || s.searchMatches?.has(e.target));
        const anyFocus = s.selectedId || s.hoverId || searchActive;
        const dim = anyFocus ? !(incidentToSel || incidentToHover || incidentToMatch) : false;

        if (s.neighborhood && !inHood) continue;

        ctx.strokeStyle = colors[e.link_type] || '#888';
        ctx.globalAlpha = dim ? dimAlpha : edgeAlpha;
        // Entity↔entity edges are structural; render them thicker so
        // they read above the statement-link cloud. Mentions stay
        // dashed and thin to keep them low in the visual hierarchy.
        const isEntityEdge = e.kind === 'entity';
        const baseWidth = isEntityEdge ? 1.8 : 1;
        ctx.lineWidth = (incidentToSel || incidentToHover) ? baseWidth + 0.6 : baseWidth;
        if (e.link_type === 'mentions') {
          ctx.setLineDash([3, 3]);
        } else {
          ctx.setLineDash([]);
        }
        ctx.beginPath();
        ctx.moveTo(e.src.x, e.src.y);
        ctx.lineTo(e.tgt.x, e.tgt.y);
        ctx.stroke();
      }
      ctx.setLineDash([]);
      ctx.globalAlpha = 1;

      // Condition markers — for any edge with a `when` clause, draw a
      // bright amber disc at the edge midpoint plus a thin connector
      // back to each leaf condition node. The disc has to be visible
      // even when the user isn't looking for it: previous styling used
      // a 1.6px grey dot which blended into the edge cloud, making
      // conditional and unconditional edges indistinguishable at a
      // glance. Amber matches the capability tint and is reserved for
      // "this needs your attention" markers in the graph.
      const condMain = s.theme === 'dark' ? '#fbbf24' : '#d97706';
      const condFaint = s.theme === 'dark' ? '#92400e' : '#fde68a';
      // Reset and rebuild the click hit-list every frame; positions
      // change with the simulation. `leafId` is the first leaf of the
      // when-tree so a click jumps to a deterministic underlying
      // statement node.
      sim.condHits = [];
      ctx.save();
      for (const e of sim.edges) {
        if (e.kind !== 'statement' || !e.when) continue;
        if (s.neighborhood && (!s.neighborhood.has(e.src.id) && !s.neighborhood.has(e.tgt.id))) continue;
        const mx = (e.src.x + e.tgt.x) / 2;
        const my = (e.src.y + e.tgt.y) / 2;
        // Only record the hit if the marker is actually visible (not
        // dimmed-out by a selection that excludes both endpoints).
        let firstLeaf: string | null = null;
        for (const lid of walkWhenLeaves(e.when)) { firstLeaf = lid; break; }
        if (firstLeaf && sim.idMap[firstLeaf]) {
          sim.condHits.push({ x: mx, y: my, leafId: firstLeaf });
        }

        // Match the dim treatment used by the edges themselves: when
        // any focus state is active (selection / hover / search), edges
        // not incident to the focus fade to dimAlpha. Markers attach
        // to those edges so they must dim in lockstep.
        const incidentToSel = s.selectedId && (e.source === s.selectedId || e.target === s.selectedId);
        const incidentToHover = s.hoverId && (e.source === s.hoverId || e.target === s.hoverId);
        const searchActiveCond = s.searchMatches && s.searchMatches.size > 0;
        const incidentToMatch = searchActiveCond && (s.searchMatches?.has(e.source) || s.searchMatches?.has(e.target));
        const anyFocusCond = s.selectedId || s.hoverId || searchActiveCond;
        const dim = anyFocusCond ? !(incidentToSel || incidentToHover || incidentToMatch) : false;
        const baseAlpha = dim ? dimAlpha : 1;

        // Connector lines from each leaf condition node to the midpoint.
        ctx.strokeStyle = condMain;
        ctx.lineWidth = 0.8;
        ctx.setLineDash([2, 3]);
        ctx.globalAlpha = 0.55 * baseAlpha;
        for (const leafId of walkWhenLeaves(e.when)) {
          const cn = sim.idMap[leafId];
          if (!cn) continue;
          if (s.neighborhood && !s.neighborhood.has(cn.id)) continue;
          ctx.beginPath();
          ctx.moveTo(cn.x, cn.y);
          ctx.lineTo(mx, my);
          ctx.stroke();
        }
        ctx.setLineDash([]);

        // Midpoint disc — the unmissable marker. Slight halo so it
        // reads against any edge color.
        ctx.globalAlpha = 0.85 * baseAlpha;
        ctx.fillStyle = condFaint;
        ctx.beginPath();
        ctx.arc(mx, my, 5.5, 0, Math.PI * 2);
        ctx.fill();
        ctx.globalAlpha = 1 * baseAlpha;
        ctx.fillStyle = condMain;
        ctx.beginPath();
        ctx.arc(mx, my, 3.2, 0, Math.PI * 2);
        ctx.fill();
        ctx.strokeStyle = bgColor;
        ctx.lineWidth = 1;
        ctx.stroke();
      }
      ctx.restore();
      ctx.setLineDash([]);
      ctx.globalAlpha = 1;

      // Nodes
      for (const n of sim.nodes) {
        if (n.kind === 'entity' && !s.showEntities) continue;
        if (n.kind === 'statement' && !s.showStatements) continue;
        if (s.neighborhood && !s.neighborhood.has(n.id)) continue;

        const isSel = n.id === s.selectedId;
        const isHov = n.id === s.hoverId;
        const isMatch = searchActive && !!s.searchMatches?.has(n.id);
        // Same dim rule as a clicked node: full opacity if you're a
        // match, a selection, a hover, or a direct neighbor of any of
        // those. Otherwise dim. This makes a search visually identical
        // to "many things selected at once."
        const anyFocusNode = s.selectedId || s.hoverId || searchActive;
        const isFocusOrNeighbor = isSel || isHov || isMatch ||
          (s.selectedId && selNeighbors.has(n.id)) ||
          (s.hoverId && hovNeighbors.has(n.id)) ||
          (searchActive && searchNeighbors.has(n.id));
        const dim = anyFocusNode && !isFocusOrNeighbor;

        // Condition-bearing statements (referenced as a `when` leaf
        // somewhere) render demoted: smaller and more transparent. They
        // still exist as nodes — navigable, can have their own children
        // — but visually read as edge metadata, not peers of the events.
        const isCondition = n.kind === 'statement' && (idx.conditionUses[n.id] || []).length > 0;
        const sizeMult = (isSel ? 1.4 : isHov ? 1.2 : 1) * (isCondition && !isSel && !isHov ? 0.65 : 1);
        ctx.globalAlpha = dim ? 0.25 : (isCondition && !isSel && !isHov ? 0.7 : 1);
        const r = nodeRadius(n) * sizeMult;

        if (n.kind === 'statement') {
          // Per-claim-kind palette. Condition-only nodes always render
          // muted (they read as edge metadata, not peers). Otherwise:
          // events = violet, states = teal, capabilities = amber. Open
          // vocabulary; unknown kinds fall through to violet.
          const claimColors: Record<string, string> = s.theme === 'dark'
            ? { event: '#c4b5fd', state: '#5eead4', capability: '#fcd34d' }
            : { event: '#7c3aed', state: '#0d9488', capability: '#b45309' };
          ctx.fillStyle = isCondition
            ? (s.theme === 'dark' ? '#94a3b8' : '#64748b')
            : (n.claimKind ? claimColors[n.claimKind] : undefined) || claimColors.event;
          ctx.strokeStyle = bgColor;
          ctx.lineWidth = 2;
          ctx.beginPath();
          ctx.arc(n.x, n.y, r, 0, Math.PI * 2);
          ctx.fill();
          ctx.stroke();
        } else {
          ctx.fillStyle = s.theme === 'dark' ? '#22d3ee' : '#0e7490';
          ctx.strokeStyle = bgColor;
          ctx.lineWidth = 2;
          ctx.save();
          ctx.translate(n.x, n.y);
          ctx.rotate(Math.PI / 4);
          ctx.beginPath();
          ctx.rect(-r, -r, r * 2, r * 2);
          ctx.fill();
          ctx.stroke();
          ctx.restore();
        }

        if (isSel || isHov || isMatch) {
          // Same blue halo for clicks, hovers, and search matches —
          // search hits read as "selected" rather than as a separate
          // visual category.
          ctx.strokeStyle = s.theme === 'dark' ? '#60a5fa' : '#2563eb';
          ctx.lineWidth = 1.4;
          ctx.beginPath();
          ctx.arc(n.x, n.y, r + 5, 0, Math.PI * 2);
          ctx.stroke();
        }

        // Label
        const showLabel = isSel || isHov || isMatch || sim.zoom > 1.1 || n.kind === 'entity';
        if (showLabel) {
          const label = n.label.length > 36 ? n.label.slice(0, 33) + '…' : n.label;
          ctx.font = `${(isSel || isHov) ? '600 ' : '500 '}${11 / Math.max(1, sim.zoom * 0.9)}px Inter, sans-serif`;
          ctx.textAlign = 'center';
          ctx.textBaseline = 'top';
          ctx.lineWidth = 3 / sim.zoom;
          ctx.strokeStyle = bgColor;
          ctx.strokeText(label, n.x, n.y + r + 4);
          ctx.fillStyle = fgColor;
          ctx.fillText(label, n.x, n.y + r + 4);
        }
        ctx.globalAlpha = 1;
      }

      ctx.restore();
    }

    drawRef.current.requestStep = () => {
      if (!sim.running) {
        sim.running = true;
        raf = requestAnimationFrame(step);
      }
    };
    raf = requestAnimationFrame(step);

    return () => {
      cancelAnimationFrame(raf);
      ro.disconnect();
      canvas.removeEventListener('mousedown', onMouseDown);
      window.removeEventListener('mousemove', onMouseMove);
      window.removeEventListener('mouseup', onMouseUp);
      canvas.removeEventListener('dblclick', onDblClick);
      canvas.removeEventListener('wheel', onWheel);
      window.removeEventListener('keydown', onKeyDown);
    };
  }, [nodes, edges, positions, layout, embedded, idx, go]);

  // Refs for state synced into draw
  const drawRef = useRef<{
    state?: GraphDrawState;
    requestStep?: () => void;
  }>({});
  useEffect(() => {
    drawRef.current.state = { selectedId, hoverId, neighborhood, activeTypes, showEntities, showStatements, theme, searchMatches };
    // Any visual state change needs at least one repaint — even if the
    // sim is quenched, we owe the user a frame so the toggle is visible.
    const sim = simRef.current;
    if (sim) {
      sim.wakeUntil = performance.now() + 200;
      if (!sim.running && drawRef.current.requestStep) drawRef.current.requestStep();
    }
  }, [selectedId, hoverId, neighborhood, activeTypes, showEntities, showStatements, theme, searchMatches]);

  // Update focus ID from prop, and frame it.
  useEffect(() => {
    if (!focusId) return;
    setSelectedId(focusId);
    framingFocusRef.current = focusId;
    const sim = simRef.current;
    if (sim) {
      sim.framing = { focus: focusId };
      sim.wakeUntil = performance.now() + 600;
      if (!sim.running && drawRef.current.requestStep) drawRef.current.requestStep();
    }
  }, [focusId]);

  const colors = theme === 'dark' ? LINK_TYPE_COLORS_DARK : LINK_TYPE_COLORS_LIGHT;
  // Filter list is driven by the data: every link_type that actually
  // appears on a statement_link or entity_link edge, plus the synthetic
  // statement→entity edge types (one per registered claim kind) so the
  // user can toggle those on/off too. Sorted alphabetically. Types
  // without a registered color fall through to a neutral grey via the
  // `colors[t] || '#888'` pattern already used by the renderer.
  const { allTypes, typeCounts } = useMemo(() => {
    const counts: Record<string, number> = {};
    data.links.forEach(l => { counts[l.link_type] = (counts[l.link_type] || 0) + 1; });
    data.entity_links.forEach(l => { counts[l.link_type] = (counts[l.link_type] || 0) + 1; });
    // Statement→entity edges are synthesized from each statement's
    // `mentions` array; their type is derived from the statement's claim
    // kind via `stmtEntityEdgeType` (state→describes, capability→applies-
    // to, event→involves, anything else→mentions). Count them here so
    // the toolbar can toggle and show their volume.
    data.statements.forEach(b => {
      const t = stmtEntityEdgeType(b.kind);
      const m = b.mentions.length;
      counts[t] = (counts[t] || 0) + m;
    });
    KNOWN_STMT_ENTITY_TYPES.forEach(t => { if (!(t in counts)) counts[t] = 0; });
    // Always expose `mentions` as a filter row — it's the catch-all
    // statement→entity edge type for any claim kind we haven't given a
    // dedicated edge type yet, and the user should be able to toggle it
    // even when no current claim kind happens to fall through to it.
    if (!('mentions' in counts)) counts['mentions'] = 0;
    return { allTypes: Object.keys(counts).sort(), typeCounts: counts };
  }, [data]);
  const fallbackSwatch = theme === 'dark' ? '#6b6b73' : '#a1a1aa';

  const selected = selectedId ? idx.byId[selectedId] : null;
  const selectedNeighbors = selected ? (() => {
    const out: SelectedNeighbor[] = [];
    if (selected.kind === 'statement') {
      (idx.outgoing[selected.id] || []).forEach(l => {
        const target = idx.byId[l.to];
        if (target) out.push({ dir: 'out', link_type: l.link_type, target });
      });
      (idx.incoming[selected.id] || []).forEach(l => {
        const target = idx.byId[l.from];
        if (target) out.push({ dir: 'in', link_type: l.link_type, target });
      });
      const selfType = stmtEntityEdgeType(selected.claimKind);
      selected.mentions.forEach(eid => {
        const target = idx.byId[eid];
        if (target) out.push({ dir: 'out', link_type: selfType, target });
      });
    } else if (selected.kind === 'entity') {
      (idx.mentionsByEntity[selected.id] || []).forEach(b => {
        const target = idx.byId[b.id];
        if (target) out.push({ dir: 'in', link_type: stmtEntityEdgeType(b.kind), target });
      });
    }
    return out;
  })() : [];

  return (
    <div className={`graph-page${embedded ? ' is-embedded' : ''}`}>
      <div className="graph-canvas-wrap" ref={containerRef}>
        <canvas ref={canvasRef} className="graph-canvas" />

        <div className="graph-search">
          <input
            type="text"
            className="graph-search-input"
            placeholder="search nodes…"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            spellCheck={false}
          />
          {searchQuery && (
            <span className="graph-search-meta">
              {searchMatches ? `${searchMatches.size} match${searchMatches.size === 1 ? '' : 'es'}` : ''}
              <button
                type="button"
                className="graph-search-clear"
                onClick={() => setSearchQuery('')}
                title="clear search"
              >×</button>
            </span>
          )}
        </div>

        <div className="graph-toolbar">
          <button className={`graph-pill${focusMode ? '' : ' is-off'}`} onClick={() => setFocusMode(v => !v)}>
            <span className="swatch" style={{background: 'currentColor'}} />
            {focusMode ? 'focus mode · on' : 'focus mode · off'}
          </button>
          <button className={`graph-pill${showStatements ? '' : ' is-off'}`} onClick={() => setShowStatements(v => !v)}>
            <span className="swatch" style={{background: theme === 'dark' ? '#c4b5fd' : '#7c3aed', borderRadius:'50%'}} />
            statements · {data.statements.length}
          </button>
          <button className={`graph-pill${showEntities ? '' : ' is-off'}`} onClick={() => setShowEntities(v => !v)}>
            <span className="swatch" style={{background: theme === 'dark' ? '#22d3ee' : '#0e7490', transform:'rotate(45deg)'}} />
            entities · {data.entities.length}
          </button>
          {allTypes.map(t => {
            const on = activeTypes.has(t);
            const swatchColor = colors[t] || fallbackSwatch;
            const count = typeCounts[t] || 0;
            return (
              <button
                key={t}
                className={`graph-pill${on ? '' : ' is-off'}`}
                onClick={() => {
                  setActiveTypes(prev => {
                    const s = new Set(prev);
                    s.has(t) ? s.delete(t) : s.add(t);
                    return s;
                  });
                }}
                title={count === 0 ? `${t} · no edges yet` : `${t} · ${count} edge${count === 1 ? '' : 's'}`}
              >
                <span className="swatch" style={{background: swatchColor, borderRadius: t === 'mentions' ? 4 : 2, height: t === 'mentions' ? 2 : 8}} />
                {t}
                {count > 0 && <span style={{marginLeft: 6, color: 'var(--ink-4)', fontSize: 10.5}}>{count.toLocaleString()}</span>}
              </button>
            );
          })}
        </div>

        <div className="graph-help">
          <span><b>drag</b> nodes · <b>scroll</b> zoom · <b>click</b> select · <b>double-click</b> open</span>
        </div>
      </div>

      {!embedded && <aside className="graph-side">
        {scope}
        {!selected && (
          <div>
            <h3>Graph</h3>
            <div className="graph-empty-state">
              The substrate has no root. Click any node to select it; double-click to open its detail view. Toggle a link type in the toolbar to fade it out.
            </div>
          </div>
        )}

        {selected && (
          <>
            <div>
              <div style={{display:'flex', gap:6, alignItems:'center', flexWrap:'wrap'}}>
                <RecordTag kind={selected.kind} />
                {selected.kind === 'statement' && (
                  <KindTag kind={selected.claimKind} />
                )}
              </div>
              <div className="graph-focus-title" style={{marginTop:8}}>
                {selected.kind === 'entity' ? selected.name : selected.title}
              </div>
              <div style={{fontFamily:'var(--mono)', fontSize:10.5, color:'var(--ink-4)', marginTop:4}}>{selected.id}</div>

              {selected.kind === 'statement' && (
                <p style={{fontSize:13, color:'var(--ink-2)', marginTop:10, lineHeight:1.55}}>
                  {selected.text}
                </p>
              )}
              {selected.kind === 'entity' && (
                <p style={{fontSize:13, color:'var(--ink-2)', marginTop:10, lineHeight:1.55}}>
                  {selected.description}
                </p>
              )}

              <div style={{marginTop:18, display:'flex', gap:10}}>
                <button
                  className="graph-pill"
                  onClick={() => go(selected.kind === 'entity' ? { view: 'entity', id: selected.id } : { view: 'statement', id: selected.id })}
                  style={{color:'var(--accent)', borderColor:'var(--accent)'}}
                >
                  open detail →
                </button>
              </div>
            </div>

            <div>
              <h3>Neighborhood · {selectedNeighbors.length}</h3>
              <div style={{display:'flex', flexDirection:'column', gap:6}}>
                {selectedNeighbors.length === 0 && (
                  <div className="graph-empty-state">An island. Nothing connects to or from this node yet.</div>
                )}
                {selectedNeighbors.map((n, i) => (
                  <div
                    key={i}
                    onClick={() => setSelectedId(n.target.id)}
                    style={{
                      display:'grid',
                      gridTemplateColumns:'auto 1fr',
                      gap:10,
                      padding:'8px 0',
                      borderBottom:'1px dashed var(--rule)',
                      cursor:'pointer',
                      alignItems:'baseline',
                    }}
                  >
                    <span className={`linktype-tag lt-${n.link_type}`} style={{whiteSpace:'nowrap'}}>
                      {n.dir === 'out' ? '↗ ' : '↙ '}{n.link_type}
                    </span>
                    <span style={{fontSize:12.5, color:'var(--ink)', lineHeight:1.4}}>
                      {n.target.kind === 'entity' ? n.target.name : n.target.title}
                    </span>
                  </div>
                ))}
              </div>
            </div>
          </>
        )}
      </aside>}
    </div>
  );
}

export { GraphView };
