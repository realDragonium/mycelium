// Knowledge health: what needs a curator, counted on the server, with the
// list behind each count and an AI pass that proposes links for statements
// nothing reaches.
import { useCallback, useEffect, useRef, useState } from 'react';
import { draftFate } from './ingest';
import { Card, Elapsed, EmptyState, KindTag, LoadError, Loading, Notice, PageHeader, useMe, tokens } from './lib';
import { PageControls, useListPosition } from './pagination';
import { Link, useRouter, type Route } from './router';
import {
  JOB_FILTERS, JOB_KINDS, JOB_STATUS, jobFilter, jobKind, errorMessage, getReviewSettings, isStatementFilter, knowledgeHealth,
  type AutomationKind, type AutomationStop, type BackgroundJob, type Operations, type ConnectLimits, type ConnectResult, type CurationSummary, type EntityFilter, type HealthCounts, type HealthEntity,
  type HealthList, type HealthStatement, type StatementFilter, type SystemCount,
} from './api';
import { dataOf, useAsync } from './use-async';

const LISTS: Record<HealthList, { title: string; blurb: string; empty: string }> = {
  isolated: { title: 'Isolated statements', blurb: 'No link leads to or from these statements or holds only when they do, so Ask, documentation and the planner only reach them by search.', empty: 'Every statement has a link.' },
  unmentioned: { title: 'Statements naming no concept', blurb: 'No concept name or alias appears in these statements, so nothing about a concept leads to them.', empty: 'Every statement names a concept.' },
  unlabelled: { title: 'Statements without an audience label', blurb: 'Only internal audiences see these statements until they are labelled. A failed labelling attempt shows its error.', empty: 'Every statement has an audience label.' },
  undescribed: { title: 'Concepts without a description', blurb: 'Readers and the AI see only the name of these concepts.', empty: 'Every concept has a description.' },
  unused: { title: 'Concepts no statement mentions', blurb: 'No statement uses any name of these concepts.', empty: 'Every concept is mentioned.' },
};

interface Tile { n: number; label: string; sub: string; to: Route; tone?: 'warn' | 'write' }

function tiles(c: HealthCounts, uncovered: Record<string, number>): Tile[] {
  const list = (l: HealthList): Route => ({ view: 'health', list: l });
  const of = (n: number, total: number) => total ? `${Math.round(n / total * 100)}% of ${total}` : 'none yet';
  return [
    { n: c.isolated, label: 'isolated statements', sub: `${of(c.isolated, c.statements)}, no links or conditions`, to: list('isolated'), tone: 'warn' },
    { n: c.unmentioned, label: 'statements naming no concept', sub: of(c.unmentioned, c.statements), to: list('unmentioned'), tone: 'warn' },
    { n: c.undescribed, label: 'concepts without a description', sub: of(c.undescribed, c.entities), to: list('undescribed') },
    { n: c.unused, label: 'concepts no statement mentions', sub: of(c.unused, c.entities), to: list('unused') },
    { n: c.unlabelled, label: 'statements without an audience label', sub: c.labelling_failed ? `${c.labelling_failed} failed to label` : 'none failed', to: list('unlabelled') },
    { n: c.open_gaps, label: 'open knowledge gaps', sub: 'reported by agents and people', to: { view: 'gaps' }, tone: 'warn' },
    { n: c.out_of_date_documents, label: 'out-of-date documents', sub: 'a statement they cite has changed', to: { view: 'documentation', status: 'outdated' } },
    ...Object.entries(uncovered).map(([profile, n]): Tile => ({ n, label: `statements no ${profile} document cites`, sub: 'open the plan for this profile', to: { view: 'documentation', tab: 'plan', profile } })),
    { n: c.old_media, label: 'old media', sub: 'older than the configured age or an older product version', to: { view: 'media', show: 'old' } },
    { n: c.pending_drafts, label: 'drafts awaiting a decision', sub: `${c.open_drafts} still open with their authors`, to: { view: 'drafts' }, tone: 'write' },
  ];
}


type Run =
  | { phase: 'idle' }
  | { phase: 'running'; count: number; startedAt: number }
  | { phase: 'done'; result: ConnectResult }
  | { phase: 'error'; message: string };

// One connect run at a time per screen; a response after leaving is dropped.
function useConnect(onDone: () => void) {
  const [run, setRun] = useState<Run>({ phase: 'idle' });
  const live = useRef(0);
  useEffect(() => () => { live.current++; }, []);
  const start = useCallback(async (ids: string[]) => {
    const mine = ++live.current;
    setRun({ phase: 'running', count: ids.length, startedAt: Date.now() });
    try {
      const result = await knowledgeHealth.connect(ids);
      if (mine === live.current) { setRun({ phase: 'done', result }); onDone(); }
      return true;
    } catch (e) {
      if (mine === live.current) setRun({ phase: 'error', message: errorMessage(e, 'The connect run failed.') });
      return false;
    }
  }, [onDone]);
  return { run, start };
}

function RunStatus({ run }: { run: Run }) {
  if (run.phase === 'idle') return null;
  if (run.phase === 'running') return <Notice>Looking for connections for {run.count} statement{run.count === 1 ? '' : 's'}… <Elapsed since={run.startedAt} />. This takes a minute or two; the draft will be under <Link to={{ view: 'drafts' }}>Drafts</Link>.</Notice>;
  if (run.phase === 'error') return <Notice tone="error">{run.message}</Notice>;
  const { result } = run;
  if (result.outcome === 'waiting_for_agent') return <Notice>Queued for an outside agent (task {result.agent_task}). Its draft appears in Drafts when the agent submits it.</Notice>;
  const cost = `${tokens(result.tokens)} tokens`;
  const gaps = result.gaps_filed?.length || 0;
  const filed = gaps ? <>; asked for {gaps} statement{gaps === 1 ? '' : 's'} to be rephrased in <Link to={{ view: 'gaps' }}>Knowledge gaps</Link></> : null;
  if (result.outcome === 'nothing_to_ingest') return <Notice tone="warn">No connections proposed ({result.reason || 'nothing found'}); {cost}{filed}.</Notice>;
  const flagged = result.flagged?.length || 0;
  return (
    <Notice tone="success">
      <span>
        Proposed {result.ops?.length || 0} change{result.ops?.length === 1 ? '' : 's'} in <Link to={{ view: 'draft', id: result.draft_id }}>{result.draft_id}</Link>
        {result.alias_draft_id && result.alias_draft_id !== result.draft_id && <>, aliases in <Link to={{ view: 'draft', id: result.alias_draft_id }}>{result.alias_draft_id}</Link></>}
        {result.submitted_for_review ? ', submitted to the AI reviewer' : ''}; {cost}{flagged ? `; ${flagged} note${flagged === 1 ? '' : 's'} for the reviewer` : ''}{filed}.
      </span>
    </Notice>
  );
}

// Where the knowledge lives: our product, then each other app or platform.
function SystemCounts({ systems, main }: { systems: SystemCount[]; main: number }) {
  return (
    <section className="card health-systems" aria-labelledby="health-systems">
      <h2 id="health-systems">Statements by system</h2>
      <p className="muted small">The app or platform each statement belongs to.</p>
      <div className="linkline"><span className="ll-dir">{main}</span><span /><span className="ll-target">Our product</span><span /></div>
      {systems.map(s => (
        <Link key={s.entity_id} to={{ view: 'entity', id: s.entity_id }} className="linkline">
          <span className="ll-dir">{s.statements}</span><span /><span className="ll-target">{s.name}</span><span className="ll-tid">{s.entity_id}</span>
        </Link>
      ))}
    </section>
  );
}

function ConnectPanel({ limits, onDone }: { limits: ConnectLimits; onDone: () => void }) {
  const [scope, setScope] = useState<StatementFilter>('isolated');
  const [count, setCount] = useState(limits.batch_size);
  const [empty, setEmpty] = useState(false);
  const mode = useAsync(getReviewSettings).state;
  const { run, start } = useConnect(onDone);
  const n = Math.max(1, Math.min(limits.batch_size, count || 1));

  const pick = (next: StatementFilter) => { setScope(next); setEmpty(false); };
  const next = async () => {
    setEmpty(false);
    const page = await knowledgeHealth.statements(scope, { limit: n, toConnect: true });
    if (!page.items.length) { setEmpty(true); return; }
    await start(page.items.map(s => s.id));
  };

  return (
    <section className="card health-connect" aria-labelledby="health-connect">
      <h2 id="health-connect">Connect statements with AI</h2>
      <p>
        Proposes links to existing statements and concept mentions for statements that have none. It never rewrites or deletes a statement.
        {' '}{draftFate(mode.status === 'ready' ? mode.data.mode : null, 'proposal')}
      </p>
      <div className="filter-row compact" role="group" aria-label="Which statements">
        {(['isolated', 'unmentioned'] as const).map(s => (
          <button key={s} className={`fchip${scope === s ? ' on' : ''}`} aria-pressed={scope === s} onClick={() => pick(s)}>{LISTS[s].title}</button>
        ))}
      </div>
      <div className="row gap-sm health-connect-run">
        <label className="health-count">Next <input type="number" min={1} max={limits.batch_size} value={count} onChange={e => setCount(Number(e.target.value))} aria-label="Statements per run" /></label>
        <button className="btn write" disabled={run.phase === 'running'} onClick={() => { void next(); }}>Connect next {n}</button>
      </div>
      <p className="hint">
        {limits.external_agent
          ? `Runs are queued for an outside agent; at most ${limits.batch_size} statements a run.`
          : <>Paid API · {limits.model} · at most {limits.batch_size} statements a run · {limits.max_run_tokens ? `stops at ${tokens(limits.max_run_tokens)} tokens a run` : 'no token cap'}.</>}
        {' '}Statements in a pending draft, and those it already looked at, are skipped until they or the statements around them change. <Link to={{ view: 'settings', section: 'limits' }}>Limits</Link> · <Link to={{ view: 'settings', section: 'models' }}>Model</Link>
      </p>
      {empty && <Notice>No {scope === 'isolated' ? 'isolated statements' : 'statements naming no concept'} left that the AI has not already looked at.</Notice>}
      <RunStatus run={run} />
    </section>
  );
}

const WORK: Record<CurationSummary['kind'], string> = {
  isolated: 'Isolated statements',
  unnamed: 'Statements naming no concept',
  rephrase: 'Requests to rephrase',
  gap: 'Other open gaps',
  question: 'Reviewer questions',
  duplicate: 'Duplicate candidates',
  undescribed: 'Concepts without a description',
  unused: 'Concepts no statement mentions',
};
const OUTCOMES = [['looked', 'looked at by the connect pass'], ['proposed', 'proposed'], ['no_link', 'no change'], ['skipped', 'skipped'], ['answered', 'answered'], ['resolved', 'resolved'], ['not_applicable', 'not applicable']] as const;

// What agents working in the product's code have claimed and made of each
// list; an admin frees the claims of an agent that stopped.
function AgentWork({ work, isAdmin, onChange }: { work: CurationSummary[]; isAdmin: boolean; onChange: () => void }) {
  const [error, setError] = useState('');
  const free = async (kind: CurationSummary['kind'], who: string) => {
    setError('');
    try { await knowledgeHealth.freeClaims(kind, who); onChange(); } catch (e) { setError(errorMessage(e, 'Could not release the claims.')); }
  };
  return (
    <section className="card health-agents" aria-labelledby="health-agents">
      <h2 id="health-agents">Work for agents in your codebase</h2>
      <p>Agents working in the product's code claim items over MCP, check them there and propose links or rephrasings with evidence in a draft.</p>
      <table className="tbl">
        <thead><tr><th>List</th><th>Claimed by</th><th>Looked at</th></tr></thead>
        <tbody>
          {work.map(w => (
            <tr key={w.kind}>
              <td>{WORK[w.kind]}</td>
              <td>
                {w.claims.length ? w.claims.map(h => (
                  <div key={h.claimed_by} className="row gap-sm">
                    <span title={`Held until ${h.expires_at}`}>{h.name || h.claimed_by}: {h.items}</span>
                    {isAdmin && <button className="btn sm" onClick={() => { void free(w.kind, h.claimed_by); }}>Release</button>}
                  </div>
                )) : <span className="hint">nobody</span>}
              </td>
              <td>
                {w.attempted ? <>{w.attempted}: {OUTCOMES.filter(([k]) => w.outcomes[k]).map(([k, label]) => `${w.outcomes[k]} ${label}`).join(', ')}</> : <span className="hint">none yet</span>}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {error && <Notice tone="error">{error}</Notice>}
    </section>
  );
}

type HealthRoute = Extract<Route, { view: 'health' }>;

function duration(start: string, end: string) {
  const seconds = Math.max(0, Math.floor((Date.parse(end) - Date.parse(start)) / 1000));
  if (seconds < 60) return seconds + 's';
  if (seconds < 3600) return Math.floor(seconds / 60) + 'm';
  if (seconds < 86400) return Math.floor(seconds / 3600) + 'h ' + Math.floor(seconds % 3600 / 60) + 'm';
  return Math.floor(seconds / 86400) + 'd ' + Math.floor(seconds % 86400 / 3600) + 'h';
}

function JobAction({ job }: { job: BackgroundJob }) {
  const id = job.target_id;
  if (id && job.target === 'draft') return <Link to={{ view: 'draft', id }}>Open draft</Link>;
  if (id && job.target === 'run') return <a href={'#/documentation?run=' + encodeURIComponent(id)}>
    {job.status === 'failed' || job.status === 'nothing_written' ? 'Review and retry' : 'View run'}
  </a>;
  if (id && job.target === 'plan') return <a href={'#/documentation?tab=plan&profile=' + encodeURIComponent(id)}>View plan</a>;
  if (id && job.target === 'document') return <a href={'#/documentation?document=' + encodeURIComponent(id)}>Review publication</a>;
  if (id && job.target === 'ingest') return <Link to={{ view: 'ingest', run: id }}>Open ingestion</Link>;
  if (job.kind === 'ingest') return 'Requester only';
  return job.status === 'failed' ? 'No direct retry' : null;
}

function BackgroundWork({ jobs, route }: { jobs: Operations; route: HealthRoute }) {
  const { go } = useRouter();
  const rows = [...jobs.active, ...jobs.recent];
  return <section className="card health-agents background-work" aria-labelledby="background-work">
    <h2 id="background-work">Background work</h2>
    {jobs.workers.some(w => w.stopped || w.failure) && <Notice tone="warn">A worker needs attention. Check the last pass below and the server logs.</Notice>}
    {jobs.workers.length > 0 && <details open={jobs.workers.some(w => w.stopped || w.failure)}>
      <summary>Periodic workers · since server startup</summary>
      <table className="tbl"><thead><tr><th>Worker</th><th>Status</th><th>Last successful pass</th></tr></thead>
        <tbody>{jobs.workers.map(w => <tr key={w.name}><td>{w.name}</td>
          <td>{w.stopped ? 'Stopped unexpectedly' : w.failure ? 'Pass failed · will retry' : 'Running'}{w.failure && ' · ' + w.failure}</td>
          <td>{w.last_success ? new Date(w.last_success).toLocaleString() : 'No successful pass yet'}</td></tr>)}</tbody>
      </table>
    </details>}
    {jobs.quarantine && <Notice tone="warn">Background workers are paused in quarantine.</Notice>}
    {jobs.blocked.map(b => <Notice key={b.worker} tone="warn"><strong>{b.worker}</strong> · {b.reason} <Link to={{ view: 'settings', section: 'models' }}>Check models</Link></Notice>)}
    <p className="muted small" role="status">{jobs.active_count} active overall · {jobs.total} matching · Updated {new Date(jobs.as_of).toLocaleTimeString()}</p>
    {(route.status === 'waiting' || route.status === 'agent' || rows.some(job => job.status === 'waiting')) &&
      <p>Waiting tasks need a <a href="/connect">connected agent</a> with writer or admin access. Ask it to use <code>mycelium-agent-tasks</code> to claim work. <Link to={{ view: 'settings', section: 'models' }}>Model settings</Link></p>}
    <div className="filter-row">
      <label>Task type <select className="input" value={route.kind ?? ''} onChange={event => go({ ...route, kind: jobKind(event.target.value), page: 1 })}>
        <option value="">All tasks</option>
        {JOB_KINDS.map(kind => <option key={kind} value={kind}>{kind.replaceAll('_', ' ')}</option>)}
      </select></label>
      <label>Task status <select className="input" value={route.status ?? ''} onChange={event => {
        const value = event.target.value;
        go({ ...route, status: jobFilter(value) ? value : undefined, page: 1 });
      }}>
        <option value="">All statuses</option>
        {Object.entries(JOB_FILTERS).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </select></label>
      {(route.kind || route.status) && <Link className="btn sm" to={{ view: 'health', list: null }}>Clear filters</Link>}
    </div>
    {!rows.length && <p>No matching background work.</p>}
    {!!rows.length && <table className="tbl jobs"><thead><tr><th>Job</th><th>Status</th><th>Elapsed</th><th>Last update</th><th>Action</th></tr></thead>
      <tbody>{rows.map(job => <tr key={job.agent_id || job.id}>
        <td>{job.kind.replaceAll('_', ' ')}<div className="mono small">{job.id}</div>
          {job.agent_id && job.agent_id !== job.id && <div className="mono small">{job.agent_id}</div>}</td>
        <td className={`job-status ${job.status}`}>{JOB_STATUS[job.status]}{job.reason && <div className="small">{job.reason}</div>}</td>
        <td data-label="Elapsed">{duration(job.created_at, jobs.active.includes(job) ? jobs.as_of : job.updated_at)}</td>
        <td data-label="Updated" title={new Date(job.updated_at).toLocaleString()}>{duration(job.updated_at, jobs.as_of)} ago</td>
        <td><JobAction job={job} /></td>
      </tr>)}</tbody>
    </table>}
    <PageControls page={route.page ?? 1} size={30} total={jobs.total} change={page => go({ ...route, page })} />
  </section>;
}

const STOP_KIND: Record<AutomationKind, string> = {
  audience_review: 'Audience decision',
  connect: 'Connect pass',
  gap_follow_up: 'Gap follow-up',
  draft_review: 'Draft review',
  curation: 'Curation item',
  mention: 'Mention recompute',
  embedding: 'Embedding',
};

function StoppedAutomations({ items, isAdmin, onChange }: { items: AutomationStop[]; isAdmin: boolean; onChange: () => void }) {
  const [error, setError] = useState('');
  const retry = async (item: AutomationStop) => {
    setError('');
    try { await knowledgeHealth.retryStopped(item.kind, item.item_id); onChange(); } catch (e) { setError(errorMessage(e, 'Could not retry the automation.')); }
  };
  return (
    <Card title="Stopped automations" className="health-agents">
      <p>These items reached their retry limit. They remain stopped until their inputs change or an admin retries them.</p>
      <table className="tbl">
        <thead><tr><th>Automation</th><th>Item</th><th>Reason</th><th>Failures</th><th>Stopped</th>{isAdmin && <th />}</tr></thead>
        <tbody>{items.map(item => (
          <tr key={`${item.kind}:${item.item_id}`}>
            <td>{STOP_KIND[item.kind]}</td>
            <td className="mono">{item.item_id}</td>
            <td>{item.reason}</td>
            <td>{item.failures}</td>
            <td>{new Date(item.updated_at).toLocaleString()}</td>
            {isAdmin && <td><button className="btn sm" onClick={() => { void retry(item); }}>Retry</button></td>}
          </tr>
        ))}</tbody>
      </table>
      {error && <Notice tone="error">{error}</Notice>}
    </Card>
  );
}

function StatementRows({ which, limits, canConnect, onDone }: { which: StatementFilter; limits: ConnectLimits | null; canConnect: boolean; onDone: () => void }) {
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const { state, reload, update } = useAsync(useCallback(() => knowledgeHealth.statements(which), [which]));
  const page = dataOf(state);
  const rows: HealthStatement[] = page?.items ?? [];
  const done = useCallback(() => { setSelected(new Set()); onDone(); reload(); }, [onDone, reload]);
  const { run, start } = useConnect(done);
  const [moreError, setMoreError] = useState('');

  const more = async () => {
    setMoreError('');
    try {
      const next = await knowledgeHealth.statements(which, { after: page?.next_after });
      update(p => ({ items: [...p.items, ...next.items], next_after: next.next_after }));
    } catch (e) { setMoreError(errorMessage(e)); }
  };
  const toggle = (id: string) => setSelected(s => { const n = new Set(s); if (n.has(id)) n.delete(id); else n.add(id); return n; });
  const selectable = canConnect && !!limits && which !== 'unlabelled';
  const tooMany = !!limits && selected.size > limits.batch_size;

  if (state.status === 'loading' && !page) return <Loading what="statements" />;
  if (state.status === 'error') return <LoadError error={state.error} what="statements" onRetry={reload} />;
  if (!rows.length) return <EmptyState title={LISTS[which].empty} />;
  return <>
    {selectable && <div className="row gap-sm health-select">
      <button className="btn write sm" disabled={!selected.size || tooMany || run.phase === 'running'} onClick={() => { void start([...selected]); }}>Connect selected ({selected.size})</button>
      <span className="hint">{limits.external_agent ? 'Waits for an external agent' : 'Uses a paid API'}</span>
      {tooMany && <span className="hint">At most {limits?.batch_size} a run.</span>}
    </div>}
    {selectable && <RunStatus run={run} />}
    <ul className="card-list health-list">
      {rows.map(s => (
        <li key={s.id} className="card health-row">
          {selectable && <input type="checkbox" checked={selected.has(s.id)} onChange={() => toggle(s.id)} aria-label={`Select ${s.id}`} />}
          <div className="health-row-body">
            <Link to={{ view: 'statement', id: s.id }}><KindTag kind={s.kind} /> {s.text}</Link>
            <div className="meta-row">
              <span>{s.links} link{s.links === 1 ? '' : 's'}</span>
              <span>{s.mentions.length ? `names ${s.mentions.join(', ')}` : 'names no concept'}</span>
              {s.label_error && <span className="health-error">labelling failed: {s.label_error}</span>}
              {s.in_pending_draft && <span className="status-badge open">in a pending draft</span>}
              {s.settled_at && <span title={`Looked at ${s.settled_at}; offered again once it or the statements around it change`}>already looked at</span>}
              <span className="mono">{s.id}</span>
            </div>
          </div>
        </li>
      ))}
    </ul>
    {moreError && <Notice tone="error">Could not load more: {moreError}</Notice>}
    {page?.next_after && <button className="btn sm" onClick={() => { void more(); }}>Load more</button>}
  </>;
}

function EntityRows({ which }: { which: EntityFilter }) {
  const { state, reload, update } = useAsync(useCallback(() => knowledgeHealth.entities(which), [which]));
  const page = dataOf(state);
  const rows: HealthEntity[] = page?.items ?? [];
  const [moreError, setMoreError] = useState('');
  const more = async () => {
    setMoreError('');
    try {
      const next = await knowledgeHealth.entities(which, page?.next_after);
      update(p => ({ items: [...p.items, ...next.items], next_after: next.next_after }));
    } catch (e) { setMoreError(errorMessage(e)); }
  };

  if (state.status === 'loading' && !page) return <Loading what="concepts" />;
  if (state.status === 'error') return <LoadError error={state.error} what="concepts" onRetry={reload} />;
  if (!rows.length) return <EmptyState title={LISTS[which].empty} />;
  return <>
    <ul className="card-list health-list">
      {rows.map(e => (
        <li key={e.id} className="card health-row">
          <div className="health-row-body">
            <Link to={{ view: 'entity', id: e.id }}>{e.name || e.id}</Link>
            <div className="meta-row">{e.description ? <span>{e.description}</span> : <span>no description</span>}<span className="mono">{e.id}</span></div>
          </div>
        </li>
      ))}
    </ul>
    {moreError && <Notice tone="error">Could not load more: {moreError}</Notice>}
    {page?.next_after && <button className="btn sm" onClick={() => { void more(); }}>Load more</button>}
  </>;
}

export function KnowledgeHealthScreen({ route }: { route: HealthRoute }) {
  const { list, kind, status, page = 1 } = route;
  const me = useMe();
  const { state, reload } = useAsync(useCallback((signal: AbortSignal) => knowledgeHealth.view(kind, status, page, signal), [kind, status, page]));
  const view = dataOf(state);
  useListPosition(!!view && !list);
  const canConnect = !!me && me.role !== 'reader';

  if (list) {
    const info = LISTS[list];
    return (
      <main className="page narrow">
        <PageHeader eyebrow={<Link to={{ view: 'health', list: null }}>Knowledge health</Link>} title={info.title} blurb={info.blurb} />
        {isStatementFilter(list)
          ? <StatementRows key={list} which={list} limits={view?.connect ?? null} canConnect={canConnect} onDone={reload} />
          : <EntityRows key={list} which={list} />}
      </main>
    );
  }
  return (
    <main className="page">
      <PageHeader eyebrow="Curate" title="Knowledge health"
        blurb={me?.role === 'admin' ? 'Check coverage, follow background jobs and open a count to review the records behind it.' : 'Open a count to review the records behind it.'}
        actions={<button className="btn sm" disabled={state.status === 'loading'} onClick={reload}>Refresh</button>} />
      {state.status === 'loading' && !view && <Loading what="knowledge health" />}
      {state.status === 'error' && <LoadError error={state.error} what="knowledge health" onRetry={reload} />}
      {view && <>
        {view.operations && <BackgroundWork jobs={view.operations} route={route} />}
        {!!view.stopped.length && <StoppedAutomations items={view.stopped} isAdmin={me?.role === 'admin'} onChange={reload} />}
        <div className="attention-grid health-grid">
          {tiles(view.counts, view.uncovered_by_profile).map(t => (
            <Link key={t.label} to={t.to} className={`attention-card${t.n && t.tone ? ` ${t.tone}` : ''}`}>
              <span className="ac-n">{t.n}</span><span className="ac-l">{t.label}</span><span className="ac-sub">{t.sub}</span>
            </Link>
          ))}
        </div>
        {view.systems.length > 0 && <SystemCounts systems={view.systems} main={view.main_statements} />}
        {canConnect && (view.connect
          ? <ConnectPanel limits={view.connect} onDone={reload} />
          : <Notice tone="warn">Connecting statements is unavailable: {view.connect_error}</Notice>)}
        <AgentWork work={view.curation} isAdmin={me?.role === 'admin'} onChange={reload} />
      </>}
    </main>
  );
}
