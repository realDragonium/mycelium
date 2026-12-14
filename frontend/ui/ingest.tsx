import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import { I, LoadError, Loading, Notice, PageHeader, useActionModel, useCanWrite, useMe } from './lib';
import { useListPosition } from './pagination';
import { Link, useBeforeUnload, type Router, type Route } from './router';
import { errorMessage, getReviewSettings, postJSON, type ReviewMode } from './api';
import { dataOf, useAsync } from './use-async';
import { loadGraphConcepts } from './data';

// What happens to an extracted draft, in the words of the current review mode.
export function draftFate(mode: ReviewMode | null, noun: string): ReactNode {
  if (mode === 'auto-apply') return <>The {noun} goes <b>straight to the AI reviewer</b>, so you cannot edit it first, and a draft the reviewer accepts is <b>applied without a person approving it</b>.</>;
  if (mode === 'review-only') return <>The {noun} goes <b>straight to the AI reviewer</b>, so you cannot edit it first. The review is advisory: a curator still approves or rejects it.</>;
  if (mode === 'off') return <>You get a <b>draft to review</b> and edit; nothing reaches the knowledge base until a curator approves it.</>;
  return <>It becomes a <b>draft</b> that is reviewed before it reaches the knowledge base.</>;
}

interface History { runs: Run[]; has_more: boolean }
interface Run {
  title: string | null;
  summary: { proposed: number; compared: number; duplicates: number; warnings: Record<string, number> } | null;
  id: string;
  status: 'queued' | 'running' | 'waiting' | 'claimed' | 'in_review' | 'done' | 'failed';
  updated_at: string;
  attempt: number;
  draft_id: string | null;
  alias_draft_id: string | null;
  submitted_for_review: boolean;
  reason: string | null;
}

const active = (run: Run) => run.status !== 'done' && run.status !== 'failed';
const requestId = () => 'ing_' + Array.from(crypto.getRandomValues(new Uint8Array(16)),
  b => b.toString(16).padStart(2, '0')).join('');

export function useIngestion(route: Extract<Route, { view: 'ingest' }> | null, refreshQueue: () => void, go: Router['go']) {
  const visible = !!route;
  const page = route?.page ?? 1;
  const focus = route?.run;
  const [title, setTitle] = useState('');
  const [source, setSource] = useState('');
  const [system, setSystem] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [submitted, setSubmitted] = useState(false);
  const pending = useRef<{ text: string; system: string; title: string; id: string } | null>(null);
  const { state, reload } = useAsync(useCallback((signal: AbortSignal) =>
    visible ? postJSON<History>('/list-ingestions', { run_id: focus || null, offset: (page - 1) * 20 }, signal)
      : Promise.resolve({ runs: [], has_more: false }), [visible, focus, page]));
  const history = dataOf(state);
  // The shell retains the composer across in-app navigation.
  useBeforeUnload(!submitted && !!(title || source || system));
  const runs = history?.runs ?? [];
  const previous = useRef<Run[]>([]);
  useEffect(() => {
    if (!visible || state.status !== 'ready') return;
    if (state.data.runs.some(r => !active(r) && previous.current.some(p => p.id === r.id && active(p)))) refreshQueue();
    previous.current = state.data.runs;
    if (!state.data.runs.some(active)) return;
    const timer = setTimeout(reload, 2500);
    return () => clearTimeout(timer);
  }, [state, visible, refreshQueue, reload]);

  const start = async (retry?: Run) => {
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      if (retry) {
        await postJSON<Run>('/retry-ingestion', { run_id: retry.id, attempt: retry.attempt });
      } else {
        if (pending.current?.text !== source || pending.current.system !== system || pending.current.title !== title) {
          pending.current = { text: source, system, title, id: requestId() };
        }
        const started = await postJSON<Run>('/request-ingestion', { title, request_id: pending.current.id, text: source, system: system.trim() || null });
        pending.current = null;
        setSubmitted(true);
        if (page > 1) go({ view: 'ingest', run: started.id });
      }
      refreshQueue();
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
      reload();
    }
  };
  const reset = (clear: boolean) => {
    if (clear) { setTitle(''); setSource(''); setSystem(''); }
    setError('');
    setSubmitted(false);
  };
  return { focus, page, hasMore: history?.has_more, title, setTitle, source, system, setSource, setSystem, start, reset, busy, error, submitted, runs, state, reload };
}

function ExtractionCost() {
  const model = useActionModel('ingest');
  const provider = model?.providers.find(item => item.provider === model.provider);
  const issue = model && !model.external_agent && (!model.model ? 'Choose a model before extracting.' : provider?.reason);
  return <p className="hint">{!model ? 'Extraction may use a paid API.' : model.external_agent
    ? 'Extraction waits for an external agent.'
    : `Extraction uses the paid ${model.provider === 'claude' ? 'Claude' : 'OpenAI'} API.`}{' '}
    {issue && <strong>{issue} </strong>}
    <Link to={{ view: 'settings', section: 'models' }}>Model settings</Link>
  </p>;
}

type Ingestion = ReturnType<typeof useIngestion>;

const labels = {
  queued: 'Queued for extraction', running: 'Extracting knowledge…', waiting: 'Waiting for an agent',
  claimed: 'An agent is processing your text', in_review: 'Checking the proposed changes',
  failed: 'Extraction failed', done: 'Extraction complete',
};

function Result({ run, ingestion }: { run: Run; ingestion: Ingestion }) {
  const admin = useMe()?.role === 'admin';
  const warnings = Object.entries(run.summary?.warnings ?? {});
  return <section className="card stack-sm">
    <h3><Link to={{ view: 'ingest', run: run.id, page: ingestion.page }}>{run.title || 'Ingestion ' + run.id.slice(-6)}</Link></h3>
    <div className="row gap-sm">
      <strong>{run.status === 'done' && warnings.length ? 'Extraction completed with warnings' : labels[run.status]}</strong>
      <span className="muted small">{new Date(run.updated_at).toLocaleString()} · Attempt {run.attempt}</span>
    </div>
    {run.status === 'waiting' && <p>A connected agent with writer or admin access must claim this extraction. {admin && <Link to={{ view: 'health', list: null, status: 'waiting', kind: 'ingest' }}>View waiting extractions</Link>}</p>}
    {run.summary && <p>{run.summary.proposed} proposed changes · {run.summary.compared} existing statements compared · {run.summary.duplicates} duplicates skipped</p>}
    {!!warnings.length && <details><summary>Inspect warnings ({warnings.reduce((n, [, count]) => n + count, 0)})</summary>
      <ul>{warnings.map(([name, count]) => <li key={name}>{name} × {count}</li>)}</ul>
    </details>}
    {run.reason && <Notice tone={run.status === 'failed' ? 'error' : 'warn'}>{run.reason}</Notice>}
    {run.status === 'failed' && !run.draft_id &&
      <><ExtractionCost /><button className="btn" disabled={ingestion.busy} onClick={() => ingestion.start(run)}>Retry extraction</button></>}
    {!active(run) && run.draft_id && <div className="result-cards">
      <Link to={{ view: 'draft', id: run.draft_id }} className="result-card write">
        <span className="rc-title">Open draft →</span>
        {run.submitted_for_review && <span className="rc-body">Submitted for review.</span>}
        <span className="rc-id mono">{run.draft_id}</span>
      </Link>
      {run.alias_draft_id && run.alias_draft_id !== run.draft_id &&
        <Link to={{ view: 'draft', id: run.alias_draft_id }} className="result-card">
          <span className="rc-title">Alias suggestions →</span>
          <span className="rc-id mono">{run.alias_draft_id}</span>
        </Link>}
    </div>}
  </section>;
}

export function IngestSurface({ ingestion }: { ingestion: Ingestion }) {
  const { reset, submitted, error, runs, state, reload } = ingestion;
  useListPosition(!ingestion.focus && state.status === 'ready');
  if (!useCanWrite()) return <main className="page"><Notice>Ingestion requires drafter, writer or admin access.</Notice></main>;
  return <main className="page"><div className="ingest-stage stack-sm">
    {ingestion.focus ? <>
      <PageHeader eyebrow="Add knowledge" title="Ingestion details" />
      <Link to={{ view: 'ingest', page: ingestion.page }}>← All ingestions</Link>
      {state.status === 'ready' && !runs.length && <Notice>This ingestion is unavailable for your account.</Notice>}
    </> : submitted ? <>
      <PageHeader eyebrow="Add knowledge" title="Ingest text" />
      <div className="row gap-sm">
        <button className="btn ghost" onClick={() => reset(false)}>Back to your text</button>
        <button className="btn" onClick={() => reset(true)}>Ingest more text</button>
        <Link to={{ view: 'drafts' }} className="btn ghost">All drafts</Link>
      </div>
    </> : <Composer ingestion={ingestion} />}
    {error && <Notice tone="error">{error}</Notice>}
    {state.status === 'error' && <LoadError error={state.error} what="recent ingestions" onRetry={reload} />}
    {state.status === 'loading' && !runs.length && <Loading what="recent ingestions" />}
    {!ingestion.focus && !!runs.length && <h2>{ingestion.page > 1 ? 'Earlier ingestions' : 'Recent ingestions'}</h2>}
    {runs.some(active) && <p role="status">You can leave or reload this page. Return to Ingest to check progress.</p>}
    {runs.map(run => <Result key={run.id} run={run} ingestion={ingestion} />)}
    {!ingestion.focus && <div className="row gap-sm">
      {ingestion.page > 1 && <Link className="btn" to={{ view: 'ingest', page: ingestion.page - 1 }}>Newer runs</Link>}
      {ingestion.hasMore && <Link className="btn" to={{ view: 'ingest', page: ingestion.page + 1 }}>Older runs</Link>}
    </div>}
  </div></main>;
}

function Composer({ ingestion }: { ingestion: Ingestion }) {
  const { source, setSource, system, setSystem, start } = ingestion;
  const loaded = useAsync(loadGraphConcepts).state;
  const entityNames = loaded.status === 'ready' ? loaded.data.concepts.map(e => e.name) : [];
  const mode = useAsync(getReviewSettings).state;
  const reviewMode = mode.status === 'ready' ? mode.data.mode : null;
  const words = source.trim() ? source.trim().split(/\s+/).length : 0;
  return (
    <>
      <PageHeader eyebrow="Add knowledge" title="Ingest text"
        blurb={<>Paste notes, documentation or a transcript to propose changes. {draftFate(reviewMode, 'draft')} Alias suggestions go to a separate draft.</>} />
      {reviewMode === 'auto-apply' && <Notice tone="warn">Automatic review applies accepted drafts. Text you extract here can reach the knowledge base without a person reading it. <Link to={{ view: 'settings', section: 'review' }}>Draft review settings</Link></Notice>}
      <label className="field">Run title (optional)
        <input className="input" placeholder="December release notes" maxLength={120} value={ingestion.title}
          disabled={ingestion.busy} onChange={e => ingestion.setTitle(e.target.value)} />
      </label>
      <div className="src-type-row">
        <label className="ll" htmlFor="ingest-system">system</label>
        <input id="ingest-system" className="input" list="ingest-system-names" disabled={ingestion.busy} value={system} onChange={e => setSystem(e.target.value)}
          placeholder="Our product" aria-describedby="ingest-system-help" spellCheck={false} />
        <datalist id="ingest-system-names">{entityNames.map(n => <option key={n} value={n} />)}</datalist>
        <span id="ingest-system-help" className="muted small">The app or platform the text is about, such as a payment platform. Leave empty for our product.</span>
      </div>
      <ExtractionCost />
      {mode.status === 'error' && <Notice tone="warn">Review settings are unavailable. Extraction may trigger paid review or automatic approval.</Notice>}
      {mode.status === 'ready' && mode.data.mode !== 'off' && <p className="hint">{mode.data.external_agent ? 'Draft review waits for an external agent.' : 'Draft review uses a paid API.'}</p>}
      <div className="ingest-field">
        <textarea disabled={ingestion.busy} value={source} onChange={e => setSource(e.target.value)} spellCheck={false} aria-label="Text to ingest"
          placeholder="Paste raw text here. The more context, the richer the extracted draft…" />
        <div className="ingest-foot">
          <span className="if-meta"><b>{words}</b> words · <b>{source.length}</b> chars</span>
          <span className="if-spacer" />
          <button className="btn write" disabled={!source.trim() || ingestion.busy} onClick={() => start()}><I.ask width="15" height="15" />Extract to draft</button>
        </div>
      </div>
      <p className="hint">Failed extractions keep your text for retry. Only you can open your ingestion history.</p>
    </>
  );
}
