import { CommandBar } from './command-bar';
import { I, LoadError, Loading, useCanWrite, useMe } from './lib';
import { Link } from './router';
import { getSubstrateCounts, type QueueSummary } from './api';
import { HomeSetup } from './setup';
import { dataOf, useAsync, useRefreshWhileVisible, type Async } from './use-async';

export function HomeScreen({ queue, refreshQueue }: { queue: Async<QueueSummary>; refreshQueue: () => void }) {
  const role = useMe()?.role;
  const canWrite = useCanWrite();
  const curator = role === 'admin' || role === 'writer';
  const { state: counts, reload } = useAsync(getSubstrateCounts);
  useRefreshWhileVisible(refreshQueue, 60_000);
  const pending = dataOf(queue);
  const n = dataOf(counts);
  const stats: [number, string][] = n ? [
    [n.statements, 'statements'], [n.entities, 'entities'], [n.names, 'names'],
    [n.links, 'links'], [n.entity_links, 'entity links'],
  ] : [];

  return (
    <main className="page home">
      <div className="home-hero">
        <h1 className="home-title">Explore your <em>knowledge base</em></h1>
        <CommandBar hero />
      </div>

      <section className="home-section" aria-labelledby="home-attention">
        <div className="row between">
          <h2 id="home-attention" className="section-label">Review queues</h2>
          <button className="btn ghost sm" disabled={queue.status === 'loading'} onClick={refreshQueue}>Refresh</button>
        </div>
        {queue.status === 'error' && <LoadError error={queue.error} what="the review queue" onRetry={refreshQueue} />}
        {!pending && queue.status === 'loading' && <Loading what="the review queue" />}
        {pending && <>
          {(pending.questions > 0 || pending.corrections > 0) && <div className="row wrap gap-sm review-links">
            {pending.questions > 0 && <Link to={{ view: 'drafts', filter: 'questions' }} className="btn ask">
              {curator ? 'Answer questions' : 'Reviewer questions'} · {pending.questions}
            </Link>}
            {pending.corrections > 0 && <Link to={{ view: 'drafts', filter: 'corrections' }} className="btn ask">
              {curator ? 'Review corrections' : 'Suggested corrections'} · {pending.corrections}
            </Link>}
          </div>}
          <div className="attention-grid">
            <Link to={{ view: 'drafts' }} className="attention-card write">
              <span className="ac-n">{pending.submitted}</span>
              <span className="ac-l">Submitted drafts</span>
              <span className="ac-sub">{pending.open} still open with authors</span>
            </Link>
            <Link to={{ view: 'gaps' }} className="attention-card warn">
              <span className="ac-n">{pending.gaps}</span>
              <span className="ac-l">Open knowledge gaps</span>
              <span className="ac-sub">{curator ? 'Review reports or propose a correction' : 'Read reports and decisions'}</span>
            </Link>
            <Link to={{ view: 'documentation', tab: 'updates' }} className="attention-card docs">
              <span className="ac-n">{pending.document_updates}</span>
              <span className="ac-l">Document updates</span>
              <span className="ac-sub">New revisions and outstanding work</span>
            </Link>
          </div>
        </>}
      </section>

      <nav className="home-section row wrap gap-sm" aria-label="Quick links">
        {canWrite && <Link className="btn" to={{ view: 'ingest' }}><I.ingest width="15" height="15" />Ingest text &amp; past runs</Link>}
        <Link className="btn" to={{ view: 'documentation', tab: 'runs' }}>Generation history</Link>
        {role === 'admin' && <>
          <Link className="btn" to={{ view: 'health', list: null, status: 'waiting' }}>Waiting for an agent</Link>
          <Link className="btn" to={{ view: 'health', list: null, status: 'attention' }}>Jobs needing attention</Link>
        </>}
      </nav>

      <section className="home-section" aria-labelledby="home-holds">
        <h2 id="home-holds" className="section-label">Browse knowledge</h2>
        {counts.status === 'error' && <LoadError error={counts.error} what="knowledge base totals" onRetry={reload} />}
        {counts.status === 'loading' && <Loading what="knowledge base totals" />}
        {n && <Link to={{ view: 'browse' }} className="stat-strip" title="Browse every record">
          {stats.map(([n, label]) => <span key={label} className="stat"><span className="stat-n">{n.toLocaleString()}</span><span className="stat-l">{label}</span></span>)}
        </Link>}
      </section>
      <HomeSetup />
    </main>
  );
}
