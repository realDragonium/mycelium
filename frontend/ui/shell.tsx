// The app shell: sidebar navigation, the Ask | Find command bar, and the
// screen for the current route.
import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { AskSurface } from './ask';
import { BrowseScreen } from './browse';
import { FindResults } from './find';
import { CommandBar } from './command-bar';
import { GlossaryScreen } from './glossary';
import { FocusedStatementGraph, GraphPicker, GraphScope, GraphView } from './graph-scope';
import { HomeScreen } from './home';
import { IngestSurface, useIngestion } from './ingest';
import { KnowledgeGapsScreen } from './knowledge-gaps';
import { ModelsProvider, DataCtx, ErrorBoundary, I, LoadError, Loading, MeCtx, type IconName } from './lib';
import { Link, RouterCtx, routeToHash, useHashRouter, useRouter, type Route, type View } from './router';
import { getJSON, getServerInfo, GAP_REPORTED, SESSION_EXPIRED, resumeSession, errorMessage, type Me, type QueueSummary } from './api';
import { ensureSubstrate, loadKindGlosses, refreshSubstrate, substrate, substrateLoaded } from './data';
import { updatesSeen, usePrefs } from './prefs';
import { ProposalBanner, ProposeToggle, useProposeMode } from './propose';
import { dataOf, useAsync, useRefreshWhileVisible, type Async } from './use-async';
import { useSetup } from './setup';

const ActivityScreen = lazy(() => import('./activity').then(m => ({ default: m.ActivityScreen })));
const DocumentationWorkspace = lazy(() => import('./documentation-workspace').then(m => ({ default: m.DocumentationWorkspace })));
const DraftReview = lazy(() => import('./draft-review').then(m => ({ default: m.DraftReview })));
const DraftsList = lazy(() => import('./draft-review').then(m => ({ default: m.DraftsList })));
const EntitiesGraph = lazy(() => import('./entities-graph').then(m => ({ default: m.EntitiesGraph })));
const RecordDetail = lazy(() => import('./inspect').then(m => ({ default: m.RecordDetail })));
const KnowledgeHealthScreen = lazy(() => import('./knowledge-health').then(m => ({ default: m.KnowledgeHealthScreen })));
const MediaLibrary = lazy(() => import('./media').then(m => ({ default: m.MediaLibrary })));
const NamesWorkspace = lazy(() => import('./names-workspace').then(m => ({ default: m.NamesWorkspace })));
const SettingsScreen = lazy(() => import('./settings').then(m => ({ default: m.SettingsScreen })));

/* ---------------- Sidebar ---------------- */
interface NavItem { label: string; icon: IconName; to: Route; views: View[]; badge?: number; badgeTone?: 'warn' }

const agentTasks: NavItem = { label: 'Agent tasks', icon: 'plug', to: { view: 'health', list: null, status: 'agent' }, views: ['health'] };

function navGroups(admin: boolean, activeDrafts: number, openGaps: number, documentUpdates: number): { title: string | null; items: NavItem[] }[] {
  return [
    { title: null, items: [{ label: 'Home', icon: 'home', to: { view: 'home' }, views: ['home'] }] },
    { title: 'Explore', items: [
      { label: 'Browse', icon: 'table', to: { view: 'browse' }, views: ['browse', 'statement', 'entity'] },
      { label: 'Statement graph', icon: 'graph', to: { view: 'graph', focus: null, all: false }, views: ['graph'] },
      { label: 'Entity map', icon: 'hub', to: { view: 'entities', focus: null, all: false }, views: ['entities'] },
      { label: 'Documents', icon: 'doc', to: { view: 'documentation' }, views: ['documentation'], badge: documentUpdates },
    ] },
    { title: 'Add knowledge', items: [
      { label: 'Ingest text', icon: 'ingest', to: { view: 'ingest' }, views: ['ingest'] },
    ] },
    { title: 'Curate', items: [
      { label: 'Drafts', icon: 'prov', to: { view: 'drafts' }, views: ['drafts', 'draft'], badge: activeDrafts },
      { label: 'Knowledge health', icon: 'check', to: { view: 'health', list: null }, views: ['health'] },
      ...(admin ? [agentTasks] : []),
      { label: 'Media', icon: 'doc', to: { view: 'media', show: 'all' }, views: ['media'] },
      { label: 'Knowledge gaps', icon: 'gap', to: { view: 'gaps' }, views: ['gaps'], badge: openGaps, badgeTone: 'warn' },
      { label: 'Names & aliases', icon: 'tag', to: { view: 'names' }, views: ['names'] },
      { label: 'Glossary', icon: 'book', to: { view: 'glossary' }, views: ['glossary'] },
      { label: 'Activity', icon: 'clock', to: { view: 'activity', page: 1, selected: null, ops: '', kinds: '', q: '' }, views: ['activity'] },
    ] },
  ];
}

const loadCounts = (user: string, signal: AbortSignal) =>
  getJSON<QueueSummary>('/api/queue-summary?seen=' + encodeURIComponent(updatesSeen(user)), signal);

function Sidebar({ me, open, onClose, queue }: { me: Me | null; open: boolean; onClose: () => void; queue: QueueSummary | undefined }) {
  const { route } = useRouter();
  const { prefs, setPref } = usePrefs();
  const nav = useRef<HTMLElement>(null);
  useEffect(() => {
    if (!open) return;
    const trigger = document.activeElement;
    (nav.current?.querySelector<HTMLElement>('[aria-current]') ?? nav.current?.querySelector('a'))?.focus();
    const dismiss = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        onClose();
        if (trigger instanceof HTMLElement) trigger.focus();
      }
    };
    window.addEventListener('keydown', dismiss);
    return () => window.removeEventListener('keydown', dismiss);
  }, [open, onClose]);
  const groups = navGroups(me?.role === 'admin', queue ? queue.open + queue.submitted : 0, queue?.gaps ?? 0, queue?.document_updates ?? 0)
    .filter(group => me?.role !== 'reader' || !group.items.some(item => item.to.view === 'ingest'));
  const agentView = me?.role === 'admin' && route.view === 'health' && route.status === 'agent';
  const active = (it: NavItem) => it.views.includes(route.view) && (it === agentTasks) === agentView;
  const item = (it: NavItem) => (
    <li key={it.label}>
      <Link to={it.to} current={active(it)} className={`side-link${active(it) ? ' on' : ''}`} onNavigate={onClose}>
        {I[it.icon]({ className: 'side-icon', width: 16, height: 16 })}
        <span>{it.label}</span>
        {!!it.badge && <span className={`side-badge${it.badgeTone ? ` ${it.badgeTone}` : ''}`} aria-label={`${it.badge} need attention`}>{it.badge}</span>}
      </Link>
    </li>
  );
  return (
    <nav id="main-navigation" ref={nav} onBlur={event => {
      if (open && event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) onClose();
    }} className={`sidebar${open ? ' open' : ''}`} aria-label="Main">
      <Link to={{ view: 'home' }} className="brand" onNavigate={onClose}>
        <I.brand className="brand-mark" /><span className="brand-name">Mycelium</span>
      </Link>
      <div className="side-groups">
        {groups.map(g => (
          <div key={g.title || 'top'} className="side-group">
            {g.title && <div className="side-title">{g.title}</div>}
            <ul>{g.items.map(item)}</ul>
          </div>
        ))}
      </div>
      <div className="side-foot">
        <ul>
          {item({ label: 'Settings', icon: 'gear', to: { view: 'settings', section: 'account' }, views: ['settings'] })}
          <li><a className="side-link" href="/connect"><I.plug className="side-icon" /><span>Connect a client</span></a></li>
        </ul>
        <div className="side-user">
          {me && <Link to={{ view: 'settings', section: 'account' }} className="side-me" onNavigate={onClose} title="Account and tokens">
            <span className="me-name">{me.name}</span><span className={`role-badge ${me.role}`}>{me.role}</span>
          </Link>}
          <button className="icon-btn" onClick={() => setPref('theme', prefs.theme === 'dark' ? 'light' : 'dark')}
            title={`Switch to ${prefs.theme === 'dark' ? 'light' : 'dark'} theme`} aria-label="Toggle theme">
            {prefs.theme === 'dark' ? <I.sun /> : <I.moon />}
          </button>
        </div>
      </div>
    </nav>
  );
}

/* ---------------- Partial restore ---------------- */
const LOST_WITH: Record<string, string> = {
  'mycelium-auth.db': 'users and tokens',
  'mycelium-drafts.db': 'drafts and generated documents',
  'mycelium-prompts.db': 'prompt texts and settings',
  'mycelium-history.db': 'audit history',
};

// Not dismissible: the condition lasts until the files are restored and the
// server restarts, and an operator should not have to read logs to find it.
// Rechecked because an open tab outlives the server process it first asked;
// the last answer stays up while a recheck is in flight or fails.
function ServerBanners() {
  const { state, reload } = useAsync(getServerInfo);
  useRefreshWhileVisible(reload, 60_000);
  const info = dataOf(state);
  if (info?.state !== 'ready') return null;
  return <>
    {info.quarantine && <div className="restore-banner notice warn" role="status">
      <I.warn width="16" height="16" />
      <span>
        <strong>Quarantine.</strong> This server was started with <code>--quarantine</code>: background AI work, draft review and publishing to GitHub are off.
        Restart it without the flag once this copy is safe to act on.
      </span>
    </div>}
    <PartialRestoreBanner missing={info.partial_restore} />
  </>;
}

function PartialRestoreBanner({ missing }: { missing: string[] }) {
  if (!missing.length) return null;
  const lost = missing.map(name => LOST_WITH[name] ?? name).join(', ');
  return (
    <div className="restore-banner notice error" role="alert">
      <I.warn width="16" height="16" />
      <span>
        <strong>Partial restore.</strong> This server started without {missing.map((name, i) => <span key={name}>{i ? ', ' : ''}<code>{name}</code></span>)} beside
        a knowledge base that should have {missing.length === 1 ? 'it' : 'them'}, and recreated {missing.length === 1 ? 'it' : 'them'} empty.
        The {lost} kept there are missing from this instance. Restore every file <code>mycelium databases</code> lists, then restart the server.
      </span>
    </div>
  );
}

/* ---------------- Blocked background work ---------------- */
// Admins only. One line per switched-on worker that lacks provider
// credentials; the workers themselves wait quietly instead of failing.
function BlockedWorkBanner() {
  const state = useSetup().state;
  const blocked = state.status === 'ready' ? state.data.blocked : [];
  if (!blocked.length) return null;
  return (
    <div className="restore-banner notice warn" role="status">
      <I.warn width="16" height="16" />
      <span>
        <strong>Background AI work is waiting.</strong>{' '}
        {blocked.map(b => <span key={b.worker}>{b.worker}: {b.reason} </span>)}
        <Link to={{ view: 'settings', section: 'models' }}>Check the models</Link>
      </span>
    </div>
  );
}

/* ---------------- Screen for a route ---------------- */
type ScreenProps = { route: Route; queue: Async<QueueSummary>; refreshQueue: () => void; ingestion: ReturnType<typeof useIngestion>; refresh: () => Promise<void> };

function Screen(props: ScreenProps) {
  const { route } = props;
  const screen = <RouteScreen {...props} />;
  const needsDump = (route.view === 'graph' && route.all)
    || (route.view === 'entities' && (route.all || route.focus));
  if (needsDump) return <NeedsData load={ensureSubstrate}>{screen}</NeedsData>;
  if (route.view === 'browse' || route.view === 'draft' || route.view === 'statement' || route.view === 'entity' || route.view === 'find' || route.view === 'health' || (route.view === 'settings' && route.section === 'audiences')) {
    return <NeedsData load={loadKindGlosses}>{screen}</NeedsData>;
  }
  return screen;
}

function NeedsData({ load, children }: { load: () => Promise<void>; children: ReactNode }) {
  const { state, reload } = useAsync(load);
  if (state.status === 'ready' || substrateLoaded()) return <>{children}</>;
  if (state.status === 'error') return <main className="page"><LoadError error={state.error} what="the knowledge base" onRetry={reload} /></main>;
  return <main className="page"><Loading what="the knowledge base" /></main>;
}

function RouteScreen({ route, queue, refreshQueue, ingestion, refresh }: ScreenProps) {
  switch (route.view) {
    case 'home': return <HomeScreen queue={queue} refreshQueue={refreshQueue} />;
    case 'ask': return <AskSurface key={route.query} query={route.query} />;
    case 'find': return <FindResults {...route} />;
    case 'browse': return <BrowseScreen />;
    case 'graph':
      if (route.all) return <GraphView focusId={route.focus} scope={<GraphScope view="graph" label={null} />} />;
      return route.focus ? <FocusedStatementGraph focus={route.focus} /> : <GraphPicker view="graph" />;
    case 'entities':
      if (!route.all && !route.focus) return <GraphPicker view="entities" />;
      return <EntitiesGraph focusId={route.focus} scope={<GraphScope view="entities" label={route.all ? null : `Around ${substrate.index.entities[route.focus ?? '']?.name ?? route.focus}`} />} />;
    case 'statement': case 'entity': return <RecordDetail kind={route.view} id={route.id} />;
    case 'documentation': return <DocumentationWorkspace updates={dataOf(queue)?.document_updates ?? 0} refreshQueue={refreshQueue} />;
    case 'ingest': return <IngestSurface ingestion={ingestion} />;
    case 'drafts': return <DraftsList q={route.q} page={route.page} filter={route.filter} />;
    case 'draft': return <DraftReview key={route.id} q={route.q} page={route.page} queueFilter={route.filter} id={route.id} refreshQueue={refreshQueue} />;
    case 'health': return <KnowledgeHealthScreen route={route} />;
    case 'media': return <MediaLibrary show={route.show} />;
    case 'gaps': return <KnowledgeGapsScreen key={location.hash} route={route} refreshQueue={refreshQueue} />;
    case 'names': return <NamesWorkspace onDataChanged={refresh} />;
    case 'glossary': return <GlossaryScreen />;
    case 'activity': return <ActivityScreen page={route.page} selected={route.selected} ops={route.ops} kinds={route.kinds} q={route.q} />;
    case 'settings': return <SettingsScreen section={route.section} />;
  }
}

// Screens that need the full width (canvases) or manage their own layout;
// a graph's concept picker is an ordinary page.
const FULL_BLEED: View[] = ['graph', 'entities'];
const fullBleed = (route: Route) => FULL_BLEED.includes(route.view)
  && !((route.view === 'graph' || route.view === 'entities') && !route.all && !route.focus);

function SessionRecovery({ me }: { me: Me }) {
  const [expired, setExpired] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => {
    const show = () => setExpired(true);
    window.addEventListener(SESSION_EXPIRED, show);
    return () => window.removeEventListener(SESSION_EXPIRED, show);
  }, []);
  const resume = async () => {
    try {
      await resumeSession(me);
      setError('');
      setExpired(false);
    } catch (e) { setError(errorMessage(e)); }
  };
  if (!expired) return null;
  return <div className="restore-banner session-recovery notice warn" role="alert">
    <strong>Session expired.</strong> Sign in as {me.name} in a new tab, then return here. Your edits are still open.
    <a className="btn sm" href="/auth/login?next=%2Fui%2F" target="_blank" rel="noopener noreferrer">Sign in</a>
    <button className="btn sm" onClick={resume}>Resume session</button>
    {error && <span>{error}</span>}
  </div>;
}

export function App({ me }: { me: Me }) {
  const router = useHashRouter();
  const { route } = router;
  const { state: counts, reload: refreshQueue } = useAsync(useCallback((signal: AbortSignal) => loadCounts(me.id, signal), [me.id]));
  const queue = dataOf(counts);
  useEffect(() => {
    window.addEventListener('hashchange', refreshQueue);
    window.addEventListener(GAP_REPORTED, refreshQueue);
    return () => {
      window.removeEventListener('hashchange', refreshQueue);
      window.removeEventListener(GAP_REPORTED, refreshQueue);
    };
  }, [refreshQueue]);
  const [version, setVersion] = useState(0);
  const refresh = useCallback(async () => { await refreshSubstrate(); setVersion(v => v + 1); }, []);
  const dataCtx = useMemo(() => ({ version, refresh }), [version, refresh]);
  const ingestion = useIngestion(route.view === 'ingest' && me.role !== 'reader' ? route : null, refreshQueue, router.go);
  const [navOpen, setNavOpen] = useState(false);
  const closeNav = useCallback(() => setNavOpen(false), []);
  const [proposing, setProposing] = useProposeMode(me);

  return (
    <RouterCtx.Provider value={router}>
      <MeCtx.Provider value={me}>
        <DataCtx.Provider value={dataCtx}>
          <ModelsProvider>
            <div className={`shell${fullBleed(route) ? ' full-bleed' : ''}`}>
              <Sidebar queue={queue} me={me} open={navOpen} onClose={closeNav} />
              {navOpen && <div className="side-scrim" onClick={() => setNavOpen(false)} />}
              <div className="main-col">
                <ServerBanners />
                {me.role === 'admin' && (route.view !== 'health' || route.list) && <BlockedWorkBanner />}
                {proposing && <ProposalBanner routeKey={routeToHash(route)} onTurnOff={() => setProposing(false)} />}
                <header className="topbar">
                  <button className="icon-btn menu-btn" onClick={() => setNavOpen(true)} aria-label="Open navigation" aria-controls="main-navigation" aria-expanded={navOpen}><I.menu /></button>
                  {route.view !== 'home' ? <CommandBar /> : <div className="topbar-spacer" />}
                  <ProposeToggle me={me} on={proposing} onChange={setProposing} />
                  {me.role !== 'reader' && <button className="ingest-btn" onClick={() => router.go({ view: 'ingest' })}><I.ingest width="15" height="15" />{ingestion.busy ? 'Starting…' : ingestion.submitted ? 'View ingest' : 'Ingest'}</button>}
                </header>
                <SessionRecovery me={me} />
                <ErrorBoundary key={`${routeToHash(route)}:${proposing}`}>
                  <Suspense fallback={<main className="page"><Loading what="this screen" /></main>}>
                    <Screen route={route} queue={counts} refreshQueue={refreshQueue} ingestion={ingestion} refresh={refresh} />
                  </Suspense>
                </ErrorBoundary>
              </div>
            </div>
          </ModelsProvider>
        </DataCtx.Provider>
      </MeCtx.Provider>
    </RouterCtx.Provider>
  );
}
