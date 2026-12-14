import { useCallback, useState } from 'react';
import { I, EmptyState, LoadError, Loading, Notice, PageHeader, formatDate } from './lib';
import { statementKinds } from './data';
import { PageControls, SearchList, useListPosition } from './pagination';
import { canLeave, hasUnsavedChanges, Link, useRouter, useUnsavedChanges, type Route } from './router';
import { errorMessage, knowledgeGaps, postJSON, type GapAction, type GapStatus, type KnowledgeGap } from './api';
import { dataOf, useAsync } from './use-async';

export function ReportGap({ initial = '', statementId, onReported }: {
  initial?: string; statementId?: string; onReported?: () => void;
}) {
  const [open, setOpen] = useState(false);
  const [text, setText] = useState(initial);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [id, setId] = useState('');
  const dirty = open && text !== initial;
  useUnsavedChanges(dirty);
  const send = async () => {
    setBusy(true);
    setError('');
    try {
      const report = await knowledgeGaps.report(text.trim(), statementId);
      setId(report.gap_id);
      setOpen(false);
      onReported?.();
    } catch (e) { setError(errorMessage(e, 'The report could not be filed.')); }
    finally { setBusy(false); }
  };
  if (id) return <div className="row wrap gap-sm">
    <p className="report-done" role="status">Gap reported. <Link to={{ view: 'gaps', id }}>Open report</Link></p>
    {onReported && <button className="btn sm" onClick={() => { setId(''); setText(initial); setOpen(true); }}>Report another gap</button>}
  </div>;
  if (!open) return <button className="btn sm" onClick={() => setOpen(true)}><I.gap width="14" height="14" />Report a gap</button>;
  return <div className="report-gap">
    <label className="field">{statementId ? 'What is missing or incorrect in this statement?' : 'Gap report'}
      <textarea className="input" autoFocus disabled={busy} value={text} onChange={e => setText(e.target.value)} rows={3} />
    </label>
    <div className="row gap-sm">
      <button className="btn primary" disabled={!text.trim() || busy} onClick={send}>{busy ? 'Reporting…' : 'File gap report'}</button>
      <button className="btn ghost" disabled={busy} onClick={() => {
        if (dirty && !window.confirm('Discard gap report?')) return;
        setText(initial); setError(''); setOpen(false);
      }}>Cancel</button>
    </div>
    {error && <Notice tone="error">{error}</Notice>}
  </div>;
}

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
  const dirty = !!text.trim() || kind !== 'state';
  useUnsavedChanges(dirty, gap.id);
  const { state, reload } = useAsync(useCallback(async (signal: AbortSignal) => {
    if (!gap.statement_id) return { kinds: await statementKinds(signal) };
    const { statements } = await postJSON<{ statements: { text: string }[] }>('/get-statements', { ids: [gap.statement_id] }, signal);
    if (!statements.length) throw new Error('The original statement is unavailable.');
    return { original: statements[0].text };
  }, [gap.statement_id]));
  const what = gap.statement_id ? 'statement' : 'statement kinds';
  if (state.status === 'loading') return <Loading what={what} />;
  if (state.status === 'error') return <>
    <LoadError what={what} error={state.error} onRetry={reload} />
    <button className="btn sm" onClick={() => done('')}>Cancel</button>
  </>;
  const { original, kinds } = state.data;
  const selected = kinds?.find(item => item.kind === kind);
  const submit = async () => {
    setBusy(true); setError('');
    try {
      done(await knowledgeGaps.propose(gap, text.trim(), kind, original));
    } catch (e) { setError(errorMessage(e)); }
    finally { setBusy(false); }
  };
  return <div className="gap-correction">
    <p>Add to your open draft or start one. Review and submit it there, then resolve this gap once addressed.</p>
    {kinds ? <>
      <label className="field">Statement kind
        <select className="input" value={selected?.kind ?? ''} disabled={busy} onChange={event => setKind(event.target.value)}>
          {!selected && <option value="">Choose a kind</option>}
          {kinds.map(item => <option key={item.kind}>{item.kind}</option>)}
        </select>
      </label>
      <p className="hint">{selected?.when_to_use || selected?.description}</p>
    </> : <p>Current wording — {original}</p>}
    <label className="field">{gap.statement_id ? 'Replacement text' : 'New statement'}
      <textarea className="input" rows={4} value={text} onChange={e => setText(e.target.value)} disabled={busy} />
    </label>
    <button className="btn sm" onClick={submit} disabled={busy || !text.trim() || (!!kinds && !selected) || text.trim() === original}>Stage correction</button>
    <button className="btn sm" disabled={busy} onClick={() => { if (!dirty || window.confirm('Discard correction?')) done(''); }}>Cancel</button>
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
  useUnsavedChanges(!!reason.trim(), gap.id);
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
          {!route.id && <Link to={{ ...route, id: gap.id }} title={gap.id}>Open report</Link>}
          {gap.statement_id && <Link to={{ view: 'statement', id: gap.statement_id }}>Statement {gap.statement_id.slice(0, 12)}</Link>}
          {gap.draft_id && <Link to={{ view: 'draft', id: gap.draft_id }}>Draft {gap.draft_id.slice(0, 12)}</Link>}
          {gap.document_id && <a href={'#/documentation?document=' + encodeURIComponent(gap.document_id)}>Document {gap.document_id.slice(0, 12)}</a>}
        </div>
        {error && <Notice tone="error">{error}</Notice>}
        {canWrite && (gap.status === 'open' ? <>
          <div>
            {draft ? <Link className="btn sm write" to={{ view: 'draft', id: draft }}>Review staged correction</Link> :
              proposing ? <Correction gap={gap} done={id => { setProposing(false); setDraft(id); if (id) refreshQueue(); }} /> :
              <button className="btn sm" disabled={busy} onClick={() => setProposing(true)}>Propose correction</button>}
          </div>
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
  const refresh = () => { if (canLeave()) reload(); };
  // Refreshing a page can push another open editor off the end of the list.
  const refreshList = (savedId?: string) => {
    const others = new Set(data?.gaps.filter(g => g.id !== savedId).map(g => g.id));
    if (!hasUnsavedChanges(others)) reload();
  };
  const saved = (row: KnowledgeGap) => {
    update(current => ({ ...current, gaps: current.gaps.flatMap(g => g.id !== row.id ? [g] : id || filter === 'all' || filter === row.status ? [row] : []) }));
    refreshQueue(); refreshList(row.id);
  };
  return (
    <main className="page narrow">
      <PageHeader eyebrow="Curate" title="Knowledge gaps"
        blurb={data?.can_write ? 'Stage a correction in a draft. Resolve the report once addressed, or dismiss it with a reason.' : 'Review missing information, reported issues and past decisions.'}
        actions={<>{!id && <ReportGap onReported={refreshList} />}<button className="btn sm" disabled={state.status === 'loading'} onClick={refresh}>Refresh</button></>} />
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
      {state.status === 'error' && <LoadError error={state.error} what="knowledge gaps" onRetry={refresh} />}
      {data && (data.gaps.length
        ? <fieldset disabled={state.status === 'loading'} aria-label="Gap reports">
          <ul className="card-list">{data.gaps.map(gap => <GapCard key={gap.id + gap.status} gap={gap} route={route} canWrite={data.can_write} refreshQueue={refreshQueue} saved={saved} />)}</ul>
        </fieldset>
        : <EmptyState title={id ? 'Gap not found' : 'No matching gaps'} />)}
      {!id && data && <PageControls page={page} size={30} total={data.counts[filter] ?? 0} change={page => go({ ...route, page })} />}
    </main>
  );
}
