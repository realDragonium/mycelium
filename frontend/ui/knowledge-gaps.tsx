// Knowledge gaps: reports filed by agents (report_knowledge_gap) and people
// (Ask's Report a gap). Writers resolve, dismiss or reopen them.
import { useCallback, useState } from 'react';
import { EmptyState, LoadError, Loading, Notice, PageHeader, formatDate } from './lib';
import { PageControls, SearchList, useListPosition } from './pagination';
import { canLeave, Link, useRouter, useUnsavedChanges, type Route } from './router';
import { errorMessage, knowledgeGaps, postJSON, type GapAction, type GapStatus, type KnowledgeGap } from './api';
import { dataOf, useAsync } from './use-async';

const FILTERS: ReadonlyArray<{ id: GapStatus | 'all'; label: string }> = [
  { id: 'open', label: 'Open' },
  { id: 'resolved', label: 'Resolved' },
  { id: 'dismissed', label: 'Dismissed' },
  { id: 'all', label: 'All' },
];

type GapRoute = Extract<Route, { view: 'gaps' }>;

function Correction({ gap, done }: { gap: KnowledgeGap; done: (id: string) => void }) {
  const [text, setText] = useState('');
  const [kind, setKind] = useState('state');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  useUnsavedChanges(!!text.trim());
  const { state, reload } = useAsync(useCallback(async (signal: AbortSignal) => {
    if (!gap.statement_id) return;
    const { statements } = await postJSON<{ statements: { text: string }[] }>('/get-statements', { ids: [gap.statement_id] }, signal);
    if (!statements.length) throw new Error('The original statement is unavailable.');
    return statements[0].text;
  }, [gap.statement_id]));
  if (state.status === 'loading') return <Loading what="statement" />;
  if (state.status === 'error') return <LoadError what="statement" error={state.error} onRetry={reload} />;
  const submit = async () => {
    setBusy(true); setError('');
    try {
      done(await knowledgeGaps.propose(gap, text.trim(), kind.trim(), state.data));
    } catch (e) { setError(errorMessage(e)); }
    finally { setBusy(false); }
  };
  return <div>
    <p>Add to your open draft or start one. Review and submit it there, then resolve this gap once addressed.</p>
    {gap.statement_id ? <p>Current wording — {state.data}</p> :
      <label>Statement kind<input className="input" value={kind} onChange={e => setKind(e.target.value)} disabled={busy} /></label>}
    <label>{gap.statement_id ? 'Replacement text' : 'New statement'}
      <textarea className="input" value={text} onChange={e => setText(e.target.value)} disabled={busy} />
    </label>
    <button className="btn sm" onClick={submit} disabled={busy || !text.trim() || !kind.trim() || text.trim() === state.data}>Stage correction</button>
    <button className="btn sm" disabled={busy} onClick={() => { if (!text.trim() || window.confirm('Discard correction?')) done(''); }}>Cancel</button>
    {error && <Notice tone="error">{error}</Notice>}
  </div>;
}

function GapCard({ gap, route, canWrite, refreshQueue, saved }: {
  gap: KnowledgeGap; route: GapRoute; canWrite: boolean; refreshQueue: () => void; saved: (gap: KnowledgeGap) => void;
}) {
  const [reason, setReason] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [draft, setDraft] = useState('');
  const [proposing, setProposing] = useState(false);
  useUnsavedChanges(!!reason.trim());
  const decide = async (action: GapAction) => {
    setBusy(true); setError('');
    try {
      const updated = await knowledgeGaps.update(gap, action, reason);
      setReason(''); saved(updated);
    } catch (e) { setError(errorMessage(e)); }
    finally { setBusy(false); }
  };
  const changedAt = gap.resolved_at || gap.dismissed_at;
  const changedBy = gap.resolved_by || gap.dismissed_by;
  return (
    <li className={`card gap-card ${gap.status}`}>
      <div className="gap-body">
        <p>{gap.text}</p>
        <div className="meta-row">
          <span>Reported <time dateTime={gap.created_at}>{formatDate(gap.created_at)}</time>{gap.created_by ? ` by ${gap.created_by.slice(0, 8)}` : ''}</span>
          {changedAt && <span>{gap.status} <time dateTime={changedAt}>{formatDate(changedAt)}</time>{changedBy ? ` by ${changedBy.slice(0, 8)}` : ''}{gap.closing_reason ? `: ${gap.closing_reason}` : ''}</span>}
          <Link to={{ ...route, id: gap.id }}>Gap {gap.id}</Link>
          {gap.statement_id && <Link to={{ view: 'statement', id: gap.statement_id }}>Statement {gap.statement_id.slice(0, 12)}</Link>}
          {gap.draft_id && <Link to={{ view: 'draft', id: gap.draft_id }}>Draft {gap.draft_id.slice(0, 12)}</Link>}
          {gap.document_id && <a href={'#/documentation?document=' + encodeURIComponent(gap.document_id)}>Document {gap.document_id.slice(0, 12)}</a>}
        </div>
        {error && <Notice tone="error">{error}</Notice>}
        {canWrite && (gap.status === 'open' ? <>
          {route.id && <div>
             {draft ? <Link to={{ view: 'draft', id: draft }}>Review staged correction</Link> :
              proposing ? <Correction gap={gap} done={id => { setProposing(false); setDraft(id); if (id) refreshQueue(); }} /> :
              <button className="btn sm" onClick={() => setProposing(true)}>Propose correction</button>}
          </div>}
          {!proposing && <div className="filter-row">
            <input className="input" aria-label="Closing reason" placeholder="Reason (optional)" value={reason} disabled={busy} onChange={e => setReason(e.target.value)} />
            <button className="btn sm" disabled={busy} onClick={() => decide('resolve')}>Resolve</button>
            <button className="btn sm" disabled={busy} onClick={() => decide('dismiss')}>Dismiss</button>
          </div>}
        </> : <button className="btn sm" disabled={busy} onClick={() => decide('reopen')}>Reopen</button>)}
      </div>
      <div className="gap-controls"><span className="status-badge">{gap.status}</span></div>
    </li>
  );
}

export function KnowledgeGapsScreen({ route, refreshQueue }: { route: GapRoute; refreshQueue: () => void }) {
  const { go } = useRouter();
  const { id, filter = 'open', q = '', page = 1 } = route;
  const { state, reload, update } = useAsync(useCallback((signal: AbortSignal) => knowledgeGaps.list(filter, q, page, id, signal), [filter, q, page, id]));
  const data = dataOf(state);
  useListPosition(!!data);
  const saved = (row: KnowledgeGap) => {
    update(current => ({ ...current, gaps: current.gaps.flatMap(g => g.id !== row.id ? [g] : id || filter === 'all' || filter === row.status ? [row] : []) }));
    refreshQueue(); reload();
  };
  return (
    <main className="page narrow">
      <PageHeader eyebrow="Curate" title="Knowledge gaps"
        blurb="Open a report to propose a correction. Resolve it once addressed or dismiss it if no action is needed."
        actions={<button className="btn sm" disabled={state.status === 'loading'} onClick={() => { if (canLeave()) reload(); }}>Refresh</button>} />
      {id ? <Link to={{ ...route, id: undefined }}>Back to gaps</Link> : <>
        <SearchList q={q} label="Search gaps" search={q => go({ ...route, q, page: 1 })} />
        <div className="filter-row" role="group" aria-label="Filter knowledge gaps">
          {FILTERS.map(item => (
            <button key={item.id} className={'fchip' + (filter === item.id ? ' on' : '')} aria-pressed={filter === item.id} onClick={() => go({ ...route, filter: item.id, page: 1 })}>
              {item.label}{data && <span className="fc-ct">{data.counts[item.id] ?? 0}</span>}
            </button>
          ))}
        </div>
      </>}
      {state.status === 'loading' && !data && <Loading what="knowledge gaps" />}
      {state.status === 'error' && <LoadError error={state.error} what="knowledge gaps" onRetry={reload} />}
      {data && (data.gaps.length
        ? <ul className="card-list">{data.gaps.map(gap => <GapCard key={gap.id + gap.status} gap={gap} route={route} canWrite={data.can_write} refreshQueue={refreshQueue} saved={saved} />)}</ul>
        : <EmptyState title={id ? 'Gap not found' : 'No matching gaps'} />)}
      {!id && data && <PageControls page={page} size={30} total={data.counts[filter] ?? 0} change={page => go({ ...route, page })} />}
    </main>
  );
}
