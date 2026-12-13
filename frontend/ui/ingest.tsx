import { useCallback, useEffect, useState, type ReactNode } from 'react';
import { Elapsed, I, LoadError, Loading, Notice, PageHeader, useCanWrite } from './lib';
import { Link } from './router';
import { errorMessage, getReviewMode, HttpError, ingest, postJSON, type IngestResult, type ReviewMode } from './api';
import { dataOf, useAsync } from './use-async';
import { loadGraphConcepts } from './data';

// What happens to an extracted draft, in the words of the current review mode.
export function draftFate(mode: ReviewMode | null, noun: string): ReactNode {
  if (mode === 'auto-apply') return <>The {noun} goes <b>straight to the AI reviewer</b>, so you cannot edit it first, and a draft the reviewer accepts is <b>applied without a person approving it</b>.</>;
  if (mode === 'review-only') return <>The {noun} goes <b>straight to the AI reviewer</b>, so you cannot edit it first. The review is advisory: a curator still approves or rejects it.</>;
  if (mode === 'off') return <>You get a <b>draft to review</b> and edit; nothing reaches the knowledge base until a curator approves it.</>;
  return <>It becomes a <b>draft</b> that is reviewed before it reaches the knowledge base.</>;
}

type Completed = Exclude<IngestResult, { outcome: 'waiting_for_agent' }>;
type Job =
  | { phase: 'processing'; startedAt: number }
  | { phase: 'waiting'; id: string }
  | { phase: 'finished'; result: Completed }
  | { phase: 'error'; message: string };

interface AgentIngest {
  status: 'waiting' | 'claimed' | 'in_review' | 'done' | 'failed';
  result: Completed | null;
  error: string | null;
  release_reason: string | null;
}

export function useIngestion(user: string, refreshQueue: () => void) {
  const key = 'mycelium.ingest.task.' + user;
  const [job, setJob] = useState<Job | null>(() => {
    let id: string | null;
    try { id = sessionStorage.getItem(key); } catch { return null; }
    return id ? { phase: 'waiting', id } : null;
  });
  const [source, setSource] = useState('');
  const [system, setSystem] = useState('');
  const start = async () => {
    if (!source.trim() || job) return;
    setJob({ phase: 'processing', startedAt: Date.now() });
    try {
      const result = await ingest(source, system.trim() || null);
      if (result.outcome === 'waiting_for_agent') {
        setJob({ phase: 'waiting', id: result.agent_task });
        try { sessionStorage.setItem(key, result.agent_task); } catch { /* Continue tracking in memory. */ }
      } else {
        setJob({ phase: 'finished', result });
        refreshQueue();
      }
    } catch (error) {
      setJob({ phase: 'error', message: error instanceof HttpError && error.status === 403
        ? 'You need drafter or writer access to ingest.' : errorMessage(error) });
    }
  };
  const reset = (clear: boolean) => {
    try { sessionStorage.removeItem(key); } catch { /* Storage is optional. */ }
    if (clear) { setSource(''); setSystem(''); }
    setJob(null);
  };
  return { job, source, system, setSource, setSystem, start, reset, refreshQueue };
}

function Outcome({ result }: { result: Completed }) {
  if (result.outcome === 'nothing_to_ingest') return <Notice>{result.reason || 'No changes were proposed.'}</Notice>;
  return <div className="result-cards">
    <Link to={{ view: 'draft', id: result.draft_id }} className="result-card write">
      <span className="rc-title">Open draft →</span>
      <span className="rc-body">{result.submitted_for_review ? 'Submitted for review.' : 'Review the proposed changes and submit when ready.'}</span>
      <span className="rc-id mono">{result.draft_id}</span>
    </Link>
    {result.alias_draft_id && result.alias_draft_id !== result.draft_id &&
      <Link to={{ view: 'draft', id: result.alias_draft_id }} className="result-card">
        <span className="rc-title">Alias suggestions →</span>
        <span className="rc-body">Review these separately in Names &amp; aliases.</span>
        <span className="rc-id mono">{result.alias_draft_id}</span>
      </Link>}
  </div>;
}

function AgentProgress({ id, refreshQueue }: { id: string; refreshQueue: () => void }) {
  const { state, reload } = useAsync(useCallback((signal: AbortSignal) =>
    postJSON<AgentIngest>('/get-agent-task', { task_id: id }, signal), [id]));
  const task = dataOf(state);
  useEffect(() => {
    if (state.status !== 'ready') return;
    if (state.data.status === 'done' || state.data.status === 'failed') { refreshQueue(); return; }
    const timer = setTimeout(reload, 4000);
    return () => clearTimeout(timer);
  }, [state, reload, refreshQueue]);
  if (state.status === 'error') return <LoadError error={state.error} what="agent progress" onRetry={reload} />;
  if (!task) return <Loading what="agent progress" />;
  if (task.status === 'failed') return <Notice tone="error">{task.error || 'The agent could not complete this task.'}</Notice>;
  if (task.status === 'done') return task.result ? <Outcome result={task.result} /> : <Notice>Task completed. Check Drafts for the result.</Notice>;
  return <Notice><span role="status">{{ waiting: 'Waiting for an agent', claimed: 'An agent is processing your text', in_review: 'Checking the proposed changes' }[task.status]}.
    {task.release_reason && ' ' + task.release_reason} Return here to follow progress. Starting another ingestion stops tracking this task, which will continue on the server.</span>
    <small className="mono">{id}</small></Notice>;
}

type Ingestion = ReturnType<typeof useIngestion>;

export function IngestSurface({ ingestion }: { ingestion: Ingestion }) {
  const { job, reset, refreshQueue } = ingestion;
  if (!useCanWrite()) return <main className="page"><Notice>Ingestion requires drafter, writer or admin access.</Notice></main>;
  if (!job) return <Composer ingestion={ingestion} />;
  return <main className="page"><div className="ingest-stage stack-sm">
    <PageHeader eyebrow="Add knowledge" title="Ingest text" />
    {job.phase === 'processing' ? <div className="ingest-proc">
      <div className="ip-top" role="status">
        <div className="ip-orb"><span className="ring" /><span className="core" /></div>
        <div className="ip-headline"><div className="h">Extracting knowledge…</div></div>
        <div className="ip-clock"><Elapsed since={job.startedAt} /></div>
      </div>
      <div className="ip-leave-note">You can browse this app and return to Ingest in this tab while the server works.</div>
    </div> : <>
      {job.phase === 'waiting' ? <AgentProgress id={job.id} refreshQueue={refreshQueue} />
        : job.phase === 'finished' ? <Outcome result={job.result} />
        : <Notice tone="error">{job.message}</Notice>}
      <div className="row gap-sm">
        {ingestion.source && <button className="btn ghost" onClick={() => reset(false)}>Back to your text</button>}
        <button className="btn" onClick={() => reset(true)}>Ingest more text</button>
        <Link to={{ view: 'drafts' }} className="btn ghost">All drafts</Link>
      </div>
    </>}
  </div></main>;
}

function Composer({ ingestion }: { ingestion: Ingestion }) {
  const { source, setSource, system, setSystem, start } = ingestion;
  const loaded = useAsync(loadGraphConcepts).state;
  const entityNames = loaded.status === 'ready' ? loaded.data.concepts.map(e => e.name) : [];
  const mode = useAsync(getReviewMode).state;
  const reviewMode = mode.status === 'ready' ? mode.data : null;
  const words = source.trim() ? source.trim().split(/\s+/).length : 0;
  return (
    <main className="page"><div className="ingest-stage">
      <PageHeader eyebrow="Add knowledge" title="Ingest text"
        blurb={<>Paste notes, documentation or a transcript to propose changes. {draftFate(reviewMode, 'draft')} Alias suggestions go to a separate draft.</>} />
      {reviewMode === 'auto-apply' && <Notice tone="warn">Automatic review applies accepted drafts. Text you extract here can reach the knowledge base without a person reading it. <Link to={{ view: 'settings', section: 'review' }}>Draft review settings</Link></Notice>}
      <div className="src-type-row">
        <label className="ll" htmlFor="ingest-system">system</label>
        <input id="ingest-system" className="input" list="ingest-system-names" value={system} onChange={e => setSystem(e.target.value)}
          placeholder="Our product" aria-describedby="ingest-system-help" spellCheck={false} />
        <datalist id="ingest-system-names">{entityNames.map(n => <option key={n} value={n} />)}</datalist>
        <span id="ingest-system-help" className="muted small">The app or platform the text is about, such as a payment platform. Leave empty for our product.</span>
      </div>
      <div className="ingest-field">
        <textarea value={source} onChange={e => setSource(e.target.value)} spellCheck={false} aria-label="Text to ingest"
          placeholder="Paste raw text here. The more context, the richer the extracted draft…" />
        <div className="ingest-foot">
          <span className="if-meta"><b>{words}</b> words · <b>{source.length}</b> chars</span>
          <span className="if-spacer" />
          <button className="btn write" disabled={!source.trim()} onClick={start}><I.ask width="15" height="15" />Extract to draft</button>
        </div>
      </div>
      <p className="hint">Extraction runs on the server and can take a while; the draft appears under Drafts when it is done.</p>
    </div></main>
  );
}
