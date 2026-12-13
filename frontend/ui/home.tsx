// Home: the Ask | Find entry point, what the knowledge base holds, and what
// is waiting for a person.
import { CommandBar } from './command-bar';
import { I, LoadError, Loading, useCanWrite, useAskExternal } from './lib';
import { Link } from './router';
import { getSubstrateCounts, type QueueSummary } from './api';
import { HomeSetup } from './setup';
import { dataOf, useAsync, type Async } from './use-async';

export function HomeScreen({ queue, refreshQueue }: { queue: Async<QueueSummary>; refreshQueue: () => void }) {
  const canWrite = useCanWrite();
  const askExternal = useAskExternal();
  const { state: counts, reload } = useAsync(getSubstrateCounts);
  const pending = dataOf(queue);
  const n = dataOf(counts);
  const stats: [number, string][] = n ? [
    [n.statements, 'statements'], [n.entities, 'entities'], [n.names, 'names'],
    [n.links, 'links'], [n.entity_links, 'entity links'],
  ] : [];

  return (
    <main className="page home">
      <div className="home-hero">
        <div className="eyebrow">Mycelium · knowledge base</div>
        <h1 className="home-title">Interrogate a substrate<br />built to be <em>read by machines</em>.</h1>
        <p className="home-blurb">
          Knowledge enters through <b>ingest</b> or connected agents, and waits as a draft until someone approves it.
          {askExternal === true
            ? <> <b>Find</b> returns raw, scored matches for you to judge.</>
            : <> Read it back two ways: <b>Ask</b> for a reasoned answer with its gaps and provenance, or <b>Find</b> for raw, scored matches you judge.</>}
        </p>
      </div>

      <div className="home-cmd"><CommandBar hero /></div>

      <HomeSetup />

      <div className={`tier-cards${askExternal === true ? ' find-only' : ''}`}>
        {askExternal !== true && <div className="tier-card ask">
          <div className="tc-head"><span className="tc-dot" /><span className="tc-name">Ask</span><span className="tc-kind">agentic · slow</span></div>
          <p>A reasoning loop returns one answer with confidence, the interpretation it used, explicit gaps, provenance and a trace.</p>
        </div>}
        <div className="tier-card find">
          <div className="tc-head"><span className="tc-dot" /><span className="tc-name">Find</span><span className="tc-kind">deterministic · fast</span></div>
          <p>Semantic, grep and survey return raw statements with relevance scores. Nothing is hidden; the long tail is shown, faded.</p>
        </div>
      </div>

      <section className="home-section" aria-labelledby="home-attention">
        <h2 id="home-attention" className="section-label">Waiting for you</h2>
        {queue.status === 'error' && <LoadError error={queue.error} what="the review queue" onRetry={refreshQueue} />}
        {!pending && queue.status === 'loading' && <Loading what="the review queue" />}
        <div className="attention-grid">
          {pending && <>
            {pending.questions > 0 && <Link to={{ view: 'drafts', filter: 'questions' }} className="attention-card asks">
              <span className="ac-n">{pending.questions}</span>
              <span className="ac-l">reviewer question{pending.questions === 1 ? '' : 's'} for you</span>
              <span className="ac-sub">the AI reviewer is waiting on a curator's answer</span>
            </Link>}
            <Link to={{ view: 'drafts' }} className="attention-card write">
              <span className="ac-n">{pending.submitted}</span>
              <span className="ac-l">draft{pending.submitted === 1 ? '' : 's'} awaiting a decision</span>
              <span className="ac-sub">{pending.open} still open with their authors</span>
            </Link>
            <Link to={{ view: 'gaps' }} className="attention-card warn">
              <span className="ac-n">{pending.gaps}</span>
              <span className="ac-l">open knowledge gap{pending.gaps === 1 ? '' : 's'}</span>
              <span className="ac-sub">reported by agents and people</span>
            </Link>
          </>}
          {canWrite && <Link className="attention-card ingest" to={{ view: 'ingest' }}>
            <span className="ac-icon"><I.ingest width="20" height="20" /></span>
            <span className="ac-l">Ingest raw text</span>
            <span className="ac-sub">Paste text to propose a draft under your review settings.</span>
          </Link>}
        </div>
      </section>

      <section className="home-section" aria-labelledby="home-holds">
        <h2 id="home-holds" className="section-label">What it holds</h2>
        {counts.status === 'error' && <LoadError error={counts.error} what="knowledge base totals" onRetry={reload} />}
        {counts.status === 'loading' && <Loading what="knowledge base totals" />}
        {n && <Link to={{ view: 'browse' }} className="stat-strip" title="Browse every record">
          {stats.map(([n, label]) => <span key={label} className="stat"><span className="stat-n">{n}</span><span className="stat-l">{label}</span></span>)}
        </Link>}
      </section>
    </main>
  );
}
