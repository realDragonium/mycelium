// Hash routes for the one app. Each screen has one canonical hash; older
// hashes from the former /ui and /cockpit apps still resolve (see the aliased
// cases in parseHash) and are rewritten to the canonical one, so bookmarks
// survive.
import { createContext, useCallback, useContext, useEffect, useState, type CSSProperties, type MouseEvent, type ReactNode } from 'react';
import { jobFilter, jobKind, type JobKind, type JobFilter, isFindMode, isHealthList, isMediaFilter, type FindMode, type HealthList, type GapStatus, type MediaFilter } from './api';

export const SETTINGS_SECTIONS = [
  'account', 'appearance', 'setup', 'members', 'models', 'prompts', 'review', 'limits', 'usage', 'documentation', 'audiences',
] as const;
export type SettingsSection = typeof SETTINGS_SECTIONS[number];
const isSettingsSection = (value: string): value is SettingsSection => (SETTINGS_SECTIONS as readonly string[]).includes(value);

export interface ActivityParams { page: number; selected: string | null; ops: string; kinds: string; q: string }

export type DraftFilter = 'active' | 'attention' | 'questions' | 'corrections' | 'completed' | 'all';
export type Route =
  | { view: 'home' }
  | { view: 'ask'; query: string }
  | { view: 'find'; query: string; mode: FindMode; kind?: string; system?: string; page?: number }
  | { view: 'browse' }
  | { view: 'graph'; focus: string | null; all: boolean }
  | { view: 'entities'; focus: string | null; all: boolean }
  | { view: 'statement'; id: string }
  | { view: 'entity'; id: string }
  | { view: 'documentation'; tab?: 'updates' | 'plan' | 'runs'; profile?: string; status?: 'outdated' | 'agent' }
  | { view: 'ingest'; run?: string; page?: number }
  | { view: 'drafts'; filter?: DraftFilter; q?: string; page?: number }
  | { view: 'draft'; id: string; filter?: DraftFilter; q?: string; page?: number }
  | { view: 'gaps'; id?: string; q?: string; filter?: GapStatus | 'all'; page?: number }
  | { view: 'health'; list: HealthList | null; kind?: JobKind; status?: JobFilter; page?: number }
  | { view: 'media'; show: MediaFilter }
  | { view: 'names' }
  | { view: 'glossary' }
  | ({ view: 'activity' } & ActivityParams)
  | { view: 'settings'; section: SettingsSection };

export type View = Route['view'];

export function parseHash(hash: string): Route {
  const h = hash.replace(/^#/, '');
  const [path, qs] = h.split('?');
  const parts = path.split('/').filter(Boolean).map(decodeURIComponent);
  const p = new URLSearchParams(qs || '');
  const param = (key: string) => p.get(key) || '';
  const [head, arg] = parts;
  switch (head) {
    case undefined: return { view: 'home' };
    case 'ask': return { view: 'ask', query: param('q') };
    case 'find': {
      const mode = param('mode');
      return { view: 'find', query: param('q'), mode: isFindMode(mode) ? mode : 'semantic',
        kind: param('kind'), system: param('system'), page: mode === 'grep' ? Math.max(1, parseInt(param('page'), 10) || 1) : 1 };
    }
    // The former /ui search was a literal match over records.
    case 'search': return { view: 'find', query: param('q'), mode: 'grep' };
    case 'browse': return { view: 'browse' };
    case 'graph': return { view: 'graph', focus: p.get('focus'), all: p.get('all') === '1' };
    case 'entities': return { view: 'entities', focus: p.get('focus'), all: p.get('all') === '1' };
    case 's': case 'b': return arg ? { view: 'statement', id: arg } : { view: 'browse' };
    case 'e': return arg ? { view: 'entity', id: arg } : { view: 'browse' };
    case 'documentation': {
      // Documentation settings moved into Settings; GitHub's install flow
      // still returns to the old tab.
      const tab = p.get('tab');
      return tab === 'settings' || tab === 'profiles' ? { view: 'settings', section: 'documentation' } : { view: 'documentation' };
    }
    case 'ingest': return { view: 'ingest', run: param('run'), page: Math.max(1, parseInt(param('page'), 10) || 1) };
    case 'drafts': case 'draft': {
      const selected = param('filter');
      const filter: DraftFilter = selected === 'attention' || selected === 'questions' || selected === 'corrections' || selected === 'completed' || selected === 'all' ? selected : 'active';
      const queue = { filter, q: param('q'), page: Math.max(1, parseInt(param('page'), 10) || 1) } as const;
      return arg ? { view: 'draft', id: arg, ...queue } : { view: 'drafts', ...queue };
    }
    case 'gaps': case 'coverage': {
      const status = param('status');
      return { view: 'gaps', id: arg, q: param('q'), page: Math.max(1, parseInt(param('page'), 10) || 1),
        filter: status === 'all' || status === 'resolved' || status === 'dismissed' ? status : 'open' };
    }
    case 'health': {
      const status = param('status');
      return { view: 'health', list: arg && isHealthList(arg) ? arg : null, kind: jobKind(param('kind')),
        status: jobFilter(status) ? status : undefined, page: Math.max(1, parseInt(param('page'), 10) || 1) };
    }
    case 'media': { const show = param('show'); return { view: 'media', show: isMediaFilter(show) ? show : 'all' }; }
    case 'names': case 'mentions': case 'pending': return { view: 'names' };
    case 'glossary': return { view: 'glossary' };
    case 'activity': return {
      view: 'activity',
      page: Math.max(1, parseInt(param('page') || '1', 10) || 1),
      selected: p.get('sel'), ops: param('ops'), kinds: param('kinds'), q: param('q'),
    };
    case 'settings': return { view: 'settings', section: arg && isSettingsSection(arg) ? arg : 'account' };
    default: return { view: 'home' };
  }
}

function query(params: Record<string, string | number | null | undefined>): string {
  const qs = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== null && v !== undefined && v !== '') qs.set(k, String(v));
  const s = qs.toString();
  return s ? `?${s}` : '';
}

export function routeToHash(route: Route): string {
  const e = encodeURIComponent;
  switch (route.view) {
    case 'home': return '#/';
    case 'ask': return `#/ask${query({ q: route.query })}`;
    case 'find': return `#/find${query({ q: route.query, mode: route.mode, kind: route.kind, system: route.system, page: route.page && route.page > 1 ? route.page : null })}`;
    case 'browse': return '#/browse';
    case 'graph': return `#/graph${query({ focus: route.focus, all: route.all ? '1' : null })}`;
    case 'entities': return `#/entities${query({ focus: route.focus, all: route.all ? '1' : null })}`;
    case 'statement': return `#/s/${e(route.id)}`;
    case 'entity': return `#/e/${e(route.id)}`;
    case 'documentation': return '#/documentation' + query({ tab: route.tab, profile: route.profile, status: route.status });
    case 'ingest': return '#/ingest' + query({ run: route.run, page: route.page && route.page > 1 ? route.page : null });
    case 'drafts': case 'draft': {
      const base = route.view === 'draft' ? '#/drafts/' + e(route.id) : '#/drafts';
      return base + query({ filter: route.filter === 'active' ? null : route.filter, q: route.q, page: route.page && route.page > 1 ? route.page : null });
    }
    case 'gaps': return '#/gaps' + (route.id ? '/' + e(route.id) : '') +
      query({ status: route.filter === 'open' ? null : route.filter, q: route.q, page: route.page && route.page > 1 ? route.page : null });
    case 'health': return route.list ? `#/health/${route.list}` : '#/health' + query({ kind: route.kind, status: route.status, page: route.page && route.page > 1 ? route.page : null });
    case 'media': return `#/media${query({ show: route.show === 'all' ? null : route.show })}`;
    case 'names': return '#/names';
    case 'glossary': return '#/glossary';
    case 'activity': return `#/activity${query({ page: route.page === 1 ? null : route.page, sel: route.selected, ops: route.ops, kinds: route.kinds, q: route.q })}`;
    case 'settings': return `#/settings/${route.section}`;
  }
}

// The canonical form of the current hash. Documentation keeps its own query
// (tab, document, run) and Settings keeps GitHub's `?github=` return state,
// so those pass their query through.
function canonicalHash(hash: string, route: Route): string {
  const base = routeToHash(route);
  const qs = hash.split('?')[1];
  if (!qs) return base;
  if (route.view === 'documentation') return `${base}?${qs}`;
  if (route.view === 'settings') {
    const github = new URLSearchParams(qs).get('github');
    return github ? `${base}?github=${encodeURIComponent(github)}` : base;
  }
  return base;
}

export interface Router { route: Route; go: (next: Route, options?: { replace?: boolean }) => void }

// Parses the current hash and rewrites an alias to its canonical form in
// place, without adding a history entry.
function readLocation(): Route {
  const hash = window.location.hash || '#/';
  const route = parseHash(hash);
  const canonical = canonicalHash(hash, route);
  if (canonical !== hash) window.history.replaceState(null, '', canonical);
  return route;
}

const dirtyEditors = new Set<{ id?: string }>();

export function useBeforeUnload(dirty: boolean) {
  useEffect(() => {
    if (!dirty) return;
    const warn = (event: BeforeUnloadEvent) => event.preventDefault();
    window.addEventListener('beforeunload', warn);
    return () => window.removeEventListener('beforeunload', warn);
  }, [dirty]);
}

export function useUnsavedChanges(dirty: boolean, id?: string) {
  useBeforeUnload(dirty);
  useEffect(() => {
    if (!dirty) return;
    const editor = { id };
    dirtyEditors.add(editor);
    return () => { dirtyEditors.delete(editor); };
  }, [dirty, id]);
}

export const hasUnsavedChanges = (ids?: Set<string>) =>
  [...dirtyEditors].some(editor => !ids || (editor.id !== undefined && ids.has(editor.id)));

export const canLeave = (removed?: Set<string>) =>
  !hasUnsavedChanges(removed) || window.confirm('Discard unsaved changes?');

export function useHashRouter(): Router {
  const [route, setRoute] = useState(readLocation);
  useEffect(() => {
    const onHash = (event: HashChangeEvent) => {
      if (!canLeave()) {
        event.stopImmediatePropagation();
        window.history.replaceState(null, '', event.oldURL);
        return;
      }
      setRoute(readLocation());
    };
    window.addEventListener('hashchange', onHash, true);
    return () => window.removeEventListener('hashchange', onHash, true);
  }, []);
  const go = useCallback((next: Route, options?: { replace?: boolean }) => {
    const hash = routeToHash(next);
    if (hash === window.location.hash) return;
    if (options?.replace) { window.history.replaceState(null, '', hash); setRoute(next); }
    else window.location.hash = hash;
    window.scrollTo({ top: 0, behavior: 'instant' });
  }, []);
  return { route, go };
}

export const RouterCtx = createContext<Router | null>(null);
export function useRouter(): Router {
  const router = useContext(RouterCtx);
  if (!router) throw new Error('useRouter needs a RouterCtx provider');
  return router;
}

// An anchor to a route: a real link (new tab, copy address) that navigates
// in place on a plain click.
export function Link({ to, className, title, style, children, onNavigate, current }: {
  to: Route; current?: boolean; className?: string; title?: string; style?: CSSProperties; children: ReactNode; onNavigate?: () => void;
}) {
  const { go } = useRouter();
  const click = (e: MouseEvent<HTMLAnchorElement>) => {
    if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
    onNavigate?.();
    go(to);
  };
  return <a href={routeToHash(to)} aria-current={current ? 'page' : undefined} className={className} title={title} style={style} onClick={click}>{children}</a>;
}
