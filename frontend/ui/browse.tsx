// Browse: every statement, entity and name as a table.
import { useCallback, useState } from 'react';
import { KindTag, PageHeader, LoadError, Loading } from './lib';
import { Link, useRouter } from './router';
import { titleOf } from './data';
import { getJSON } from './api';
import { useAsync } from './use-async';
import { PageControls, SearchList, useListPosition } from './pagination';

type Tab = 'statement' | 'entity' | 'name';
const TABS: { id: Tab; label: string }[] = [
  { id: 'statement', label: 'Statements' }, { id: 'entity', label: 'Entities' }, { id: 'name', label: 'Names' },
];

interface BrowseState { tab: Tab; hidden: Set<string>; system: string; page: number; q: string }
interface Statements {
  tab: 'statement';
  kinds: Record<string, number>;
  systems: { id: string | null; name: string | null; total: number }[];
  rows: { id: string; kind: string; text: string; system: string | null; outgoing: number; incoming: number; mentions: number }[];
}
interface Entities { tab: 'entity'; rows: { id: string; name: string; description: string | null; aliases: number; mentioned: number }[] }
interface Names { tab: 'name'; rows: { id: string; entity: string; text: string; name: string }[] }
type BrowsePage = { counts: Record<Tab, number>; size: number; total: number } & (Statements | Entities | Names);

function StatementsTable({ filters, change, data, offset }: {
  filters: BrowseState; change: (next: Partial<BrowseState>) => void; data: BrowsePage & Statements; offset: number;
}) {
  const { go } = useRouter();
  const { hidden, system } = filters;
  const { kinds: kindCounts, rows } = data;
  const kinds = Object.keys(kindCounts).sort();
  const systems = data.systems.filter(s => s.id !== null);
  const systemNames = new Map(systems.map(s => [s.id, s.name]));
  const toggle = (kind: string) => {
    const next = new Set(hidden);
    if (next.has(kind)) next.delete(kind); else next.add(kind);
    change({ hidden: next });
  };
  return <>
    <div className="filter-row compact" role="group" aria-label="Statement kinds">
      <span className="ll">kinds</span>
      {kinds.map(k => <button key={k} className={`fchip${hidden.has(k) ? '' : ' on'}`} aria-pressed={!hidden.has(k)} onClick={() => toggle(k)}>{k}<span className="fc-ct">{kindCounts[k]}</span></button>)}
    </div>
    {systems.length > 0 && <div className="filter-row compact">
      <label className="ll" htmlFor="browse-system">system</label>
      <select id="browse-system" className="input" value={system} onChange={e => change({ system: e.target.value })}>
        <option value="all">All systems ({data.counts.statement})</option>
        <option value="main">Our product ({data.systems.find(s => !s.id)?.total ?? 0})</option>
        {systems.map(s => <option key={s.id} value={s.id ?? ''}>{s.name ?? s.id} ({s.total})</option>)}
      </select>
    </div>}
    <table className="tbl">
      <thead><tr><th className="num">#</th><th>kind</th><th>statement</th><th>system</th><th className="num">out</th><th className="num">in</th><th className="num">mentions</th></tr></thead>
      <tbody>
        {rows.map((s, i) => (
          <tr key={s.id} onClick={() => go({ view: 'statement', id: s.id })}>
            <td className="num muted">{offset + i + 1}</td>
            <td><KindTag kind={s.kind} /></td>
            <td><Link to={{ view: 'statement', id: s.id }} className="row-title">{titleOf(s.text)}</Link><div className="row-id">{s.id}</div></td>
            <td className="muted">{s.system ? systemNames.get(s.system) ?? s.system : ''}</td>
            <td className="num">{s.outgoing}</td>
            <td className="num">{s.incoming}</td>
            <td className="num">{s.mentions}</td>
          </tr>
        ))}
      </tbody>
    </table>
  </>;
}

function EntitiesTable({ data, offset }: { data: Entities; offset: number }) {
  const { go } = useRouter();
  return (
    <table className="tbl">
      <thead><tr><th className="num">#</th><th>entity</th><th>description</th><th className="num">aliases</th><th className="num">mentioned</th></tr></thead>
      <tbody>
        {data.rows.map((e, i) => (
          <tr key={e.id} onClick={() => go({ view: 'entity', id: e.id })}>
            <td className="num muted">{offset + i + 1}</td>
            <td><Link to={{ view: 'entity', id: e.id }} className="row-title">{e.name}</Link><div className="row-id">{e.id}</div></td>
            <td className="muted">{e.description}</td>
            <td className="num">{e.aliases}</td>
            <td className="num">{e.mentioned}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function NamesTable({ data, offset }: { data: Names; offset: number }) {
  const { go } = useRouter();
  return (
    <table className="tbl">
      <thead><tr><th className="num">#</th><th>name</th><th>resolves to</th></tr></thead>
      <tbody>
        {data.rows.map((n, i) => {
          return (
            <tr key={n.id} onClick={() => go({ view: 'entity', id: n.entity })}>
              <td className="num muted">{offset + i + 1}</td>
              <td className="mono">“{n.text}”<div className="row-id">{n.id}</div></td>
              <td><Link to={{ view: 'entity', id: n.entity }} className="row-title">{n.name}</Link></td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}

export function BrowseScreen() {
  const [filters, setFilters] = useState<BrowseState>(() => {
    const entry: { browse?: BrowseState } | null = history.state;
    return entry?.browse ?? { tab: 'statement', hidden: new Set<string>(), system: 'all', page: 1, q: '' };
  });
  const { tab, q, page } = filters;
  const change = (next: Partial<BrowseState>) => {
    const browse = { ...filters, page: 1, ...next };
    history.replaceState({ browse }, '');
    setFilters(browse);
  };
  const { state, reload } = useAsync(useCallback((signal: AbortSignal) => {
    const params = new URLSearchParams({ tab, page: String(page), q });
    if (tab === 'statement') {
      params.set('system', filters.system);
      filters.hidden.forEach(k => params.append('hidden', k));
    }
    return getJSON<BrowsePage>('/api/browse?' + params, signal);
  }, [tab, q, page, filters]));
  const data = state.status === 'ready' ? state.data : undefined;
  useListPosition(!!data);
  const offset = (page - 1) * (data?.size ?? 0);
  return (
    <main className="page">
      <PageHeader eyebrow="Explore" title="Browse" blurb="Search the selected table by text or ID." />
      <div className="tabs" role="tablist">
        {TABS.map(t => <button key={t.id} role="tab" aria-selected={tab === t.id} className={tab === t.id ? 'on' : ''} onClick={() => change({ tab: t.id })}>{t.label}<span className="ct">{data?.counts[t.id]}</span></button>)}
      </div>
      <SearchList label="Search records" q={q} search={q => change({ q })} />
      {state.status === 'loading' && <Loading what="records" />}
      {state.status === 'error' && <LoadError error={state.error} what="records" onRetry={reload} />}
      {data && <>
        {data.tab === 'statement' ? <StatementsTable filters={filters} change={change} data={data} offset={offset} />
          : data.tab === 'entity' ? <EntitiesTable data={data} offset={offset} /> : <NamesTable data={data} offset={offset} />}
        {!data.total && <p>No records match these filters.</p>}
        <PageControls page={page} size={data.size} total={data.total} change={page => change({ page })} />
      </>}
    </main>
  );
}
