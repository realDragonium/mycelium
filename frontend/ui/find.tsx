// Find: semantic, grep and survey over statements, run server-side, plus the
// entities whose names match. Shows real scores and never hides the tail.
import { useCallback, type ReactNode } from 'react';
import { EditableStatementText, EmptyState, I, KindTag, LoadError, Notice, PageHeader, ScoreMeter, type IconName } from './lib';
import { canLeave, Link, useRouter, type Route } from './router';
import { ReportGap } from './knowledge-gaps';
import { PageControls, useListPosition } from './pagination';
import { FIND_SIZE, statementFilters, findStatements, searchEntities, type EntityHit, type FindMode, type FindRow } from './api';
import { useAsync } from './use-async';

const MODES: Record<FindMode, { name: string; icon: IconName; desc: string; note: ReactNode }> = {
  semantic: { name: 'Semantic', icon: 'semantic', desc: 'by meaning',
    note: <>Results are ranked by <b>meaning</b>. Related wording may also match.</> },
  grep: { name: 'Grep', icon: 'grep', desc: 'text & aliases',
    note: <>Matches <b>exact text</b> inside statements and includes statements that mention a matching name or alias.</> },
  survey: { name: 'Survey', icon: 'survey', desc: 'broader results',
    note: <>Searches each part of your query and combines the results, including weaker matches.</> },
};

export function FindLanes({ mode, onMode }: { mode: FindMode; onMode: (mode: FindMode) => void }) {
  return (
    <div className="find-lanes" role="group" aria-label="Find mode">
      <span className="ll">mode</span>
      {(Object.keys(MODES) as FindMode[]).map(k => {
        const m = MODES[k];
        return (
          <button key={k} className={`lane${mode === k ? ' on' : ''}`} aria-pressed={mode === k} onClick={() => onMode(k)}>
            {I[m.icon]({ className: 'lane-glyph' })}
            <span className="lane-name">{m.name}</span>
            <span className="lane-desc">{m.desc}</span>
          </button>
        );
      })}
    </div>
  );
}

function ResultRow({ r, rank, mode, query, tail }: { r: FindRow; rank: number; mode: FindMode; query: string; tail?: boolean }) {
  const { go } = useRouter();
  const grep = mode === 'grep';
  const statement = { id: r.id, text: r.text, mentions: [] };
  return (
    <div className={`res${tail ? ' tail' : ''}`} onClick={() => go({ view: 'statement', id: r.id })}>
      <div className="r-rank">{String(rank).padStart(2, '0')}</div>
      <div className="r-kind"><KindTag kind={r.kind} /></div>
      <div className="r-body">
        <div className="r-id">
          <Link to={{ view: 'statement', id: r.id }}>{r.id}</Link>
          {grep && (r.via === 'mention' || r.via === 'both') && <> · via alias</>}
        </div>
        <EditableStatementText statement={statement} className="r-text" highlightQuery={grep ? query : ''} compact />
      </div>
      <div className="r-right">
        {/* An id match and grep have no relevance score; show how it matched instead. */}
        {r.via === 'id'
          ? <span className="r-sub" title="the query is this statement's id">exact id</span>
          : r.via
          ? <span className="r-sub" title={`matched via ${r.via}`}>{r.via}{r.occurrences > 0 && <> · {r.occurrences}×</>}</span>
          : <ScoreMeter score={r.score} />}
      </div>
    </div>
  );
}

function EntityStrip({ hits }: { hits: EntityHit[] }) {
  if (!hits.length) return null;
  return (
    <section className="entity-strip" aria-label="Matching entities">
      <span className="ll">entities</span>
      {hits.map(h => (
        <Link key={h.id} to={{ view: 'entity', id: h.id }} className="echip" title={h.description}>
          {h.name}{h.matched_name !== h.name && <span className="echip-alias"> · “{h.matched_name}”</span>}
        </Link>
      ))}
    </section>
  );
}

export function FindResults({ query, mode, page = 1, kind = '', system = '' }: Extract<Route, { view: 'find' }>) {
  const { go } = useRouter();
  const m = MODES[mode];
  const q = query.trim();
  const filters = useAsync(statementFilters);
  const kinds = Object.keys(filters.state.status === 'ready' ? filters.state.data.kinds : {});
  const systems = filters.state.status === 'ready' ? filters.state.data.systems : [];
  const change = (next: { mode?: FindMode; kind?: string; system?: string; page?: number }) =>
    go({ view: 'find', query, mode, kind, system, ...next });
  const load = useCallback(async (signal: AbortSignal) => {
    if (!q) return { rows: [], total: 0, entities: [], entityError: false };
    const [result, entities] = await Promise.all([
      findStatements(mode, q, page, kind, system, signal),
      searchEntities(q, signal, mode === 'grep').catch(() => null),
    ]);
    return { ...result, entities: entities ?? [], entityError: entities === null };
  }, [mode, q, kind, system, page]);
  const { state, reload } = useAsync(load);

  useListPosition(state.status === 'ready');
  if (!q) {
    return <main className="page narrow"><EmptyState title="Nothing to find yet" blurb="Type a query and pick a mode. Find returns raw matches with scores; you judge relevance." /></main>;
  }

  const rows = state.status === 'ready' ? state.data.rows : [];
  const keyword = rows.some(row => row.retrieval === 'keyword');
  const entityFallback = mode !== 'grep' && state.status === 'ready' && state.data.entities.some(e => e.retrieval === 'keyword');
  // Survey has no score floor: split the strong head from the faded tail.
  const strong = (r: FindRow) => r.score === null || r.score >= 0.4;
  const head = mode === 'survey' ? rows.filter(strong) : rows;
  const tail = mode === 'survey' ? rows.filter(r => !strong(r)) : [];

  return (
    <main className="page narrow">
      <PageHeader eyebrow="Find" title={<span className="mono">{query}</span>}
        actions={<span className="count-pill">{state.status === 'loading' ? 'searching…' : state.status === 'error' ? 'Search unavailable' :
          mode === 'grep' ? state.data.total + (state.data.total === 1 ? ' matching statement' : ' matching statements') : rows.length + ' ranked results'}</span>} />
      <FindLanes mode={mode} onMode={mode => change({ mode })} />
      {filters.state.status === 'error' && <LoadError error={filters.state.error} what="filters" onRetry={filters.reload} />}
      <div className="filter-row">
        <select className="input" aria-label="Statement kind" value={kind} onChange={e => change({ kind: e.target.value })}>
          <option value="">All kinds</option>
          {kind && !kinds.includes(kind) && <option>{kind}</option>}
          {kinds.map(k => <option key={k}>{k}</option>)}
        </select>
        <select className="input" aria-label="Statement system" value={system} onChange={e => change({ system: e.target.value })}>
          <option value="">All systems</option><option value="main">Our product</option>
          {system && system !== 'main' && !systems.some(s => s.id === system) && <option>{system}</option>}
          {systems.map(s => s.id && <option key={s.id} value={s.id}>{s.name || s.id}</option>)}
        </select>
        {(kind || system) && <button className="btn sm" onClick={() => change({ kind: '', system: '' })}>Clear filters</button>}
      </div>
      <div className="find-note"><I.find className="fn-icon" width="15" height="15" /><div>{keyword ? 'Semantic search is unavailable. Showing keyword matches. Scores show the fraction of query words matched.' : m.note}</div></div>

      {state.status === 'loading' ? (
        <div className="results"><div className="res"><div className="r-rank">··</div><div className="r-body"><div className="r-text muted">searching…</div></div></div></div>
      ) : state.status === 'error' ? (
        <LoadError error={state.error} what="results" onRetry={reload} />
      ) : (
        <>
          {entityFallback && <Notice>Entity suggestions use keyword matching while semantic lookup is unavailable.</Notice>}
          {state.data.entityError && <Notice tone="warn">Could not load matching entities. <button className="btn sm" onClick={() => { if (canLeave()) reload(); }}>Retry search</button></Notice>}
          <EntityStrip hits={state.data.entities} />
          {rows.length === 0 && state.data.entities.length ? <p className="muted">No matching statements.</p> : rows.length === 0 ? (
            <EmptyState
              title={mode === 'grep' ? <>No literal match for “{query}”</> : <>No matches for “{query}”</>}
              blurb={mode === 'grep' ? 'Grep is exact. Try Semantic for meaning-based recall, or check the wording.' : 'An empty result is a signal: the knowledge base may not cover this yet.'} />
          ) : (
            <div className="results reveal">
              {head.map((r, i) => <ResultRow key={r.id} r={r} rank={(page - 1) * FIND_SIZE + i + 1} mode={mode} query={query} />)}
              {tail.length > 0 && <>
                <div className="tail-divider">long tail · {tail.length} weak match{tail.length === 1 ? '' : 'es'} · shown, not hidden</div>
                {tail.map((r, i) => <ResultRow key={r.id} r={r} rank={head.length + i + 1} mode={mode} query={query} tail />)}
              </>}
            </div>
          )}
          {!rows.length && page === 1 && <ReportGap initial={`I could not find information about “${q}”.`} />}
          {mode === 'grep' && <PageControls page={page} size={FIND_SIZE} total={state.data.total} change={page => change({ page })} />}
        </>
      )}
    </main>
  );
}
