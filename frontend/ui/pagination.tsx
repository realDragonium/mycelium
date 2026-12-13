import { useLayoutEffect } from 'react';

export function useListPosition(ready: boolean) {
  useLayoutEffect(() => {
    if (!ready) return;
    const hash = location.hash;
    const entry: { top?: number } | null = history.state;
    window.scrollTo(0, entry?.top ?? 0);
    const remember = () => {
      if (location.hash === hash) history.replaceState({ ...history.state, top: window.scrollY }, '');
    };
    window.addEventListener('scroll', remember);
    return () => window.removeEventListener('scroll', remember);
  }, [ready]);
}

export function PageControls({ page, size, total, change }: {
  page: number; size: number; total: number; change: (page: number) => void;
}) {
  const pages = Math.max(1, Math.ceil(total / size));
  if (pages === 1 && page === 1) return null;
  return <nav className="filter-row" aria-label="Results pages">
    <button className="btn sm" disabled={page === 1} onClick={() => change(Math.min(pages, page - 1))}>Previous</button>
    <span>{page > pages ? 'No more results' : 'Page ' + page + ' of ' + pages} · {total} results</span>
    <button className="btn sm" disabled={page >= pages} onClick={() => change(page + 1)}>Next</button>
  </nav>;
}

export function SearchList({ label, q, search }: { label: string; q: string; search: (q: string) => void }) {
  return <form role="search" className="filter-row" onSubmit={e => {
    e.preventDefault();
    search(String(new FormData(e.currentTarget).get('query') ?? '').trim());
  }}>
    <input key={q} type="search" name="query" className="input" defaultValue={q} aria-label={label} placeholder={label} />
    <button className="btn sm">Search</button>
    {q && <button className="btn sm" type="button" onClick={() => search('')}>Clear</button>}
  </form>;
}
