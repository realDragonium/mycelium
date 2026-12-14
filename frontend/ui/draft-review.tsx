// Drafts: every change waits here as a draft before it reaches the knowledge
// base. Authors submit; curators (real writers or admins) approve, which
// replays the operations, or reject, which drops them.
import { Suspense, useCallback, useEffect, useMemo, useState, type FormEvent, type ReactNode } from 'react';
import { PageControls, SearchList, useListPosition } from './pagination';
import { GraphView } from './graph-scope';
import { draftReviewProviderName, ErrorBoundary, RecordIndex, useRecordIndex, EmptyState, useCanWrite, useMe, I, KindTag, LinkTag, LoadError, Loading, Notice, PageHeader, formatDate, relTime } from './lib';
import { canLeave, hasUnsavedChanges, Link, useRouter, useUnsavedChanges, type DraftFilter, type Route } from './router';
import { type ReviewSettings, HttpError, deleteJSON, enc, errorMessage, getJSON, getReviewSettings, patchJSON, postJSON } from './api';
import { buildIndex, invalidateSubstrate, fromWire, type RawDump, type Entity, type EntityLink, type Link as SubstrateLink, type Name, type Statement, type SubstrateData } from './data';
import { dataOf, useAsync, useOnSettingsSaved } from './use-async';

/* ============================ wire shapes ============================ */
type DraftStatus = 'open' | 'submitted' | 'approved' | 'rejected' | 'withdrawn';
interface LinkRef { from_id: string; link_type: string; to_id: string; when_json: string | null }
// Older assessments recorded a whole-payload `revise` with fewer fields.
interface Correction {
  action: string; operation_ref?: string | null; statement?: number | null; text?: string | null; kind?: string | null;
  description?: string | null; link?: LinkRef | null; tool_name?: string | null; payload_json?: string | null; reason: string;
}
interface Contradiction { statement_id: string; resolution: string }
interface Answer { run_id: string; questions: string[]; answer: string; answered_by: string; answered_at: string }
type AssessmentLabel = 'good' | 'changes_suggested' | 'reject' | 'needs_context';
interface AssessmentPart {
  operation_refs: string[]; label: AssessmentLabel; rationale: string; questions: string[];
  corrections: Correction[]; contradictions: Contradiction[];
}
interface Assessment {
  run_id: string; status: 'running' | 'completed' | 'failed'; label?: string | null; stale?: boolean;
  provider?: string | null; model?: string | null; reasoning_effort?: string | null; mode?: string | null; reviewer_id?: string | null;
  application?: 'unapplied' | 'applied' | 'rejected' | 'needs_human' | 'held' | null; draft_revision?: number;
  rationale?: string | null; detail?: string | null; questions: string[]; corrections: Correction[];
  contradictions?: Contradiction[]; parts?: AssessmentPart[]; answers?: Answer[]; attempt?: number; previous_failure?: string | null;
}
// The reviewer stopped to ask a person rather than reject: the draft waits
// until a curator answers, then the reviewer runs again with the answer.
// What the drafts list carries of an assessment.
type AssessmentSummary = Pick<Assessment, 'run_id' | 'status' | 'label' | 'stale' | 'application'>;
const asksPerson = (a: AssessmentSummary | null | undefined) => !!a && a.status === 'completed' && a.application === 'needs_human';
// The reviewer would correct the draft, and the policy leaves applying the
// corrections to a curator.
export const heldForCurator = (a: AssessmentSummary | null | undefined) => !!a && a.status === 'completed' && a.application === 'held';
interface DraftSummary {
  author?: string | null;
  id: string; title: string | null; status: DraftStatus; created_at: string; created_by: string | null;
  submitted_at: string | null; decided_at: string | null; op_count?: number; review_assessment: AssessmentSummary | null;
}
type Payload = Record<string, unknown>;
// What the draft's creator checked in the product to support one operation.
interface Evidence {
  kind: 'code' | 'ui' | 'doc' | 'media' | 'other'; path?: string; lines?: string; commit?: string; url?: string;
  statement_id?: string; draft_id?: string; excerpt: string; claim: string;
}
interface DraftOp { operation_ref: string; seq: number; kind: string; payload: Payload; evidence: Evidence[] }
interface DraftSource { repository: string; pull_request: number; merged_commit: string; workflow_run_id: number; workflow_run_attempt: number }
// Who approved, rejected, reopened or asked about the draft, person or agent.
interface Decision {
  action: 'approved' | 'rejected' | 'reopened' | 'needs_context'; decided_by: string; decided_at: string;
  reason: string | null; evidence: Evidence[]; corrections: unknown[];
}
type Draft = Omit<DraftSummary, 'review_assessment'> & {
  revision: number; knowledge_version: string; context: RawDump;
  records?: { kind: 'statement' | 'entity'; id: string }[];
  ops: DraftOp[]; review_assessment: Assessment | null; source: DraftSource | null; decided_by: string | null; decisions: Decision[];
};
// Statements the server refused while applying a draft by hand; nothing was applied.
interface RejectedStatement { seq: number; kind: string; text: string | null; reasons: string[] }
const rejectionsOf = (e: unknown): RejectedStatement[] => {
  if (!(e instanceof HttpError) || e.status !== 422) return [];
  const { detail } = e;
  return detail && typeof detail === 'object' && 'rejections' in detail && Array.isArray(detail.rejections) ? detail.rejections as RejectedStatement[] : [];
};

interface DraftPage {
  drafts: DraftSummary[]; size: number;
  counts: { total: number; open: number; submitted: number; questions: number; corrections: number; operations: number };
}

const drafts = {
  list: (queue: DraftFilter, page: number, q: string, submitted = false, signal?: AbortSignal) =>
    getJSON<DraftPage>('/api/draft-queue?' + new URLSearchParams({ queue, page: String(page), q, submitted_only: String(submitted) }), signal),
  get: (id: string) => getJSON<{ draft: Draft }>(`/api/drafts/${enc(id)}?preview=true`).then(r => r.draft),
  act: (draft: Draft, action: 'submit' | 'withdraw' | 'approve' | 'reject' | 'review') =>
    postJSON<unknown>(`/api/drafts/${enc(draft.id)}/${action}${action === 'review' ? '' : '?expected_revision=' + draft.revision + (action === 'approve' ? '&expected_knowledge=' + draft.knowledge_version : '')}`),
  reopen: (id: string, reason: string) => postJSON<unknown>(`/api/drafts/${enc(id)}/reopen`, { reason }),
  answer: (id: string, runId: string, answer: string) => postJSON<unknown>(`/api/drafts/${enc(id)}/review/answer`, { run_id: runId, answer }),
  accept: (id: string, runId: string, corrections: Correction[], version: string) => postJSON<unknown>(`/api/drafts/${enc(id)}/review/accept`, { run_id: runId, corrections, expected_knowledge: version }),
  discardOp: (id: string, ref: string, revision: number) => deleteJSON<unknown>(`/api/drafts/${enc(id)}/ops/${enc(ref)}?expected_revision=${revision}`),
  editOp: (id: string, ref: string, payload: Payload, revision: number) => patchJSON<unknown>(`/api/drafts/${enc(id)}/ops/${enc(ref)}`, { payload, expected_revision: revision }),
};

const isActive = (d: DraftSummary) => d.status === 'open' || d.status === 'submitted';
const str = (v: unknown): string => typeof v === 'string' ? v : v == null ? '' : JSON.stringify(v);
const arr = (v: unknown): Payload[] => Array.isArray(v) ? v.filter((x): x is Payload => !!x && typeof x === 'object') : [];

/* ============================ AI review ============================ */
const LABELS: Record<string, string> = { good: 'Good', changes_suggested: 'Changes suggested', reject: 'Reject suggested', needs_context: 'Needs context' };

function assessmentResult(a: AssessmentSummary): string {
  if (asksPerson(a)) return 'Question for a curator';
  if (heldForCurator(a)) return 'Corrections for a curator';
  if (a.status === 'running') return 'Running';
  if (a.status === 'failed') return 'Failed';
  return (a.label && LABELS[a.label]) || 'Completed';
}

function AssessmentBadge({ assessment }: { assessment: AssessmentSummary }) {
  return <span className={`review-badge${asksPerson(assessment) || heldForCurator(assessment) ? ' asks' : ''}`}>AI review: {assessmentResult(assessment)}{assessment.stale ? ' · stale' : ''}</span>;
}

function AssessmentPanel({ assessment }: { assessment: Assessment }) {
  return (
    <section className="card review-card" aria-label="AI review">
      <div className="row between"><AssessmentBadge assessment={assessment} /><span className="muted small">{assessment.provider === 'agent' ? `External agent · ${assessment.reviewer_id ? `reviewer ${assessment.reviewer_id}` : 'not yet reviewed'}` : `${draftReviewProviderName(assessment.provider)} · ${assessment.model || 'model not recorded'} · effort ${assessment.reasoning_effort ?? 'model default'}`}</span></div>
      <p className="small">
        {assessment.mode === 'review-only' ? 'Review only: this review does not edit, reject or apply the draft.' : 'Review and apply.'}
        {' '}Status: {assessment.status}.{' '}
        {assessment.application === 'applied' ? 'The review applied this draft.'
          : assessment.application === 'rejected' ? 'The review rejected this draft.'
          : assessment.application === 'needs_human' ? 'The reviewer is waiting for a curator to answer its questions.'
          : assessment.application === 'held' ? 'The reviewer suggests corrections, which only a curator applies.'
          : 'Nothing was applied or rejected automatically.'}
      </p>
      {assessment.stale && <Notice tone="warn">This assessment is stale: it reviewed revision {assessment.draft_revision}, and the draft has changed since.</Notice>}
      {assessment.rationale && <p className="pre-wrap">{assessment.rationale}</p>}
      {assessment.parts && assessment.parts.length > 1 && <>
        <h3 className="section-label">Reviewed in {assessment.parts.length} parts</h3>
        <div className="stack-sm">{assessment.parts.map((part, i) => (
          <div key={i}>
            <div><b>Part {i + 1}</b> · {LABELS[part.label]} · {part.operation_refs.length} operation{part.operation_refs.length === 1 ? '' : 's'}</div>
            {part.rationale && <p className="pre-wrap">{part.rationale}</p>}
            {part.questions.length > 0 && <><div className="section-label">Questions</div><ul>{part.questions.map((q, j) => <li key={j}>{q}</li>)}</ul></>}
            {part.corrections.length > 0 && <p className="muted small">{part.corrections.length} correction{part.corrections.length === 1 ? '' : 's'}</p>}
            <details><summary>Operations</summary><ul className="mono small">{part.operation_refs.map(ref => <li key={ref}>{ref}</li>)}</ul></details>
          </div>
        ))}</div>
      </>}
      {assessment.detail && <p className="pre-wrap">{assessment.detail}</p>}
      {assessment.questions.length > 0 && !asksPerson(assessment) && <><h3 className="section-label">Questions</h3><ul>{assessment.questions.map((q, i) => <li key={i}>{q}</li>)}</ul></>}
      {!!assessment.contradictions?.length && <>
        <h3 className="section-label">Contradictions with existing knowledge</h3>
        <ul>{assessment.contradictions.map((c, i) => <li key={i}><Ref id={c.statement_id} />: {c.resolution}</li>)}</ul>
      </>}
      {!!assessment.previous_failure && <p className="hint">Attempt {assessment.attempt}; the previous attempt failed: {assessment.previous_failure}</p>}
      {assessment.corrections.length > 0 && <>
        <h3 className="section-label">Suggested corrections</h3>
        <ul>{assessment.corrections.map((c, i) => (
          <li key={i}>
            <CorrectionLine c={c} />
            {c.payload_json && <details><summary>Proposed payload</summary><pre className="code">{c.payload_json}</pre></details>}
          </li>
        ))}</ul>
      </>}
    </section>
  );
}

const linkText = (l: LinkRef) => `${l.from_id} —${l.link_type}→ ${l.to_id}${l.when_json ? ` when ${l.when_json}` : ''}`;

function CorrectionLine({ c }: { c: Correction }) {
  const target = `${c.operation_ref ?? ''}${c.statement != null ? ` statement ${c.statement}` : ''}`;
  const change = c.action === 'edit'
    ? [c.text != null && `text “${c.text}”`, c.kind && `kind ${c.kind}`, c.description != null && `description “${c.description}”`].filter(Boolean).join(', ')
    : c.link ? linkText(c.link)
    : c.tool_name ?? '';
  return <><b>{c.action.replace('_', ' ')}</b> <span className="mono small">{target}</span>{change && <> · {change}</>}: <span className="muted">{c.reason}</span></>;
}

/* ============================ operations ============================ */
type Category = 'statements' | 'entities' | 'names' | 'links';
function categoryOf(op: DraftOp): Category | null {
  const k = op.kind;
  if (['upsert_statement', 'upsert_statements', 'patch_statement', 'replace_text', 'merge_statements', 'delete_statement'].includes(k)) return 'statements';
  if (['upsert_entity', 'delete_entity', 'merge_entities'].includes(k)) return 'entities';
  if (['upsert_name', 'alias_suggestion', 'rename_name', 'move_name', 'delete_name'].includes(k)) return 'names';
  if (['add_links', 'remove_links', 'add_entity_links', 'remove_entity_links'].includes(k)) return 'links';
  return null;
}

function Ref({ id }: { id: unknown }) {
  const key = str(id);
  const idx = useRecordIndex();
  const label = idx.statements[key]?.title || idx.entities[key]?.name || key;
  const to: Route | null = idx.entities[key] ? { view: 'entity', id: key } : idx.statements[key] ? { view: 'statement', id: key } : null;
  return to ? <Link to={to} className="lp" title={label}>{label}</Link> : <span className="lp" title={label}>{label}</span>;
}

// A queued statement's system: an entity id or name, or null to clear it.
function SystemLine({ payload }: { payload: Payload }) {
  if (!('system' in payload)) return null;
  return <div className="op-name-line"><span className="arr">system</span>{payload.system == null ? <span className="muted small">our product</span> : <Ref id={payload.system} />}</div>;
}

function KV({ obj }: { obj: Payload }) {
  const entries = Object.entries(obj);
  if (!entries.length) return null;
  return <div className="op-kv">{entries.map(([k, v]) => <span key={k}><span className="k">{k}</span> {str(v)}</span>)}</div>;
}

function LinkChanges({ op }: { op: DraftOp }) {
  const idx = useRecordIndex();
  const id = str(op.payload.id);
  const items = op.kind === 'upsert_statements' ? arr(op.payload.statements) : [op.payload];
  const lines: ReactNode[] = [];
  const edge = (label: string, from: string, type: string, to: string, when?: unknown) => {
    lines.push(<div className="op-link-line" key={lines.length}>
      <strong>{label}</strong><Ref id={from} /><LinkTag type={type} hasWhen={!!when} /> → <Ref id={to} />
      {!!when && <code>when {JSON.stringify(when)}</code>}
    </div>);
  };
  if (op.kind === 'delete_statement') {
    for (const l of [...(idx.outgoing[id] || []), ...(idx.incoming[id] || [])]) edge('Remove', l.from, l.link_type, l.to, l.when);
  }
  if (op.kind === 'upsert_statement' || op.kind === 'upsert_statements') {
    items.forEach((item, i) => {
      const source = id || (op.kind === 'upsert_statements' ? '@' + i : 'New statement');
      const current = idx.outgoing[source] || [];
      const next = arr(item.links);
      const same = (l: SubstrateLink, n: Payload) => l.to === n.to_id && l.link_type === n.link_type
        && JSON.stringify(l.when ?? null) === JSON.stringify(n.when ?? null);
      for (const l of current) if (!next.some(n => same(l, n))) edge('Remove', source, l.link_type, l.to, l.when);
      for (const n of next) if (!current.some(l => same(l, n))) edge('Add', source, str(n.link_type), str(n.to_id), n.when);
      for (const n of arr(item.incoming_links)) edge('Add incoming', str(n.from_id), str(n.link_type), source, n.when);
    });
  }
  return <>{lines}</>;
}

function UpdatePreview({ op }: { op: DraftOp }) {
  const p = op.payload;
  const idx = useRecordIndex();
  const changes: [string, string, string][] = [];
  if (op.kind === 'upsert_entity') {
    const name = str(p.name).toLowerCase();
    const match = Object.values(idx.namesByEntity).flat().find(n => n.text.toLowerCase() === name);
    const current = match && idx.entities[match.entity];
    if (current) changes.push(['Description', current.description, str(p.description)]);
  } else if (['upsert_statement', 'patch_statement', 'replace_text'].includes(op.kind)) {
    const current = idx.statements[str(p.id)];
    if (current) {
      if (p.text != null) changes.push(['Text', current.text, str(p.text)]);
      if (p.kind != null) changes.push(['Kind', current.kind, str(p.kind)]);
      if ('system' in p) {
        const label = (id: string) => idx.entities[id]?.name || id || 'Our product';
        changes.push(['System', label(current.system || ''), label(str(p.system))]);
      }
    }
  }
  const changed = changes.filter(([, before, after]) => before !== after);
  if (!changed.length) return <OpBody op={op} />;
  return <>
    <Ref id={op.kind === 'upsert_entity' ? p.name : p.id} />
    {changed.map(([field, before, after]) => <div key={field} className="review-change">
      <div><strong>{field} before</strong>{before || 'Empty'}</div>
      <div><strong>Proposed {field.toLowerCase()}</strong>{after || 'Empty'}</div>
    </div>)}
  </>;
}

function OpBody({ op }: { op: DraftOp }) {
  const p = op.payload;
  switch (op.kind) {
    case 'alias_suggestion': {
      const proposal = (p.proposal || {}) as Payload;
      const evidence = (p.evidence || {}) as Payload;
      return <div>
        <div className="op-name-line"><span className="alias-q">“{str(proposal.alias)}”</span><span className="arr">→</span><Ref id={proposal.entity_id} /></div>
        <p className="small">{p.status === 'pending' ? 'Needs a decision' : str(p.status)} in <Link to={{ view: 'names' }}>Names &amp; aliases</Link>.</p>
        {!!evidence.quote && <blockquote>{str(evidence.quote)}</blockquote>}
        {!!proposal.reason && <p className="small muted">{str(proposal.reason)}</p>}
      </div>;
    }
    case 'upsert_statement':
      return <><div className="op-kind"><KindTag kind={str(p.kind)} /></div><div className="op-stmt-text">{str(p.text)}</div><SystemLine payload={p} /></>;
    case 'upsert_statements': {
      const stmts = arr(p.statements);
      return <>
        <div className="mono small muted">{stmts.length} statement{stmts.length === 1 ? '' : 's'}</div>
        <SystemLine payload={p} />
        {stmts.map((s, i) => <div key={i} className="op-stmt-text row gap-sm">{!!s.kind && <KindTag kind={str(s.kind)} />}<span>{str(s.text)}</span>{'system' in s && <SystemLine payload={s} />}</div>)}
      </>;
    }
    case 'upsert_entity':
      return <><div className="op-ent-name">{str(p.name)}</div><div className="op-ent-desc">{str(p.description)}</div></>;
    case 'upsert_name':
      return <div className="op-name-line"><span className="alias-q">“{str(p.text)}”</span><span className="arr">→</span><Ref id={p.entity_id} /></div>;
    case 'remove_links':
    case 'add_links':
      return <>{arr(p.links).map((l, i) => (
        <div key={i} className="op-link-line"><strong>{op.kind === 'add_links' ? 'Add' : 'Remove'}</strong><Ref id={l.from_id} /><LinkTag type={str(l.link_type)} hasWhen={!!l.when} /><Ref id={l.to_id} />{!!l.when && <code>when {JSON.stringify(l.when)}</code>}</div>
      ))}</>;
    case 'remove_entity_links':
    case 'add_entity_links':
      return <>{arr(p.links).map((l, i) => (
        <div key={i} className="op-link-line"><strong>{op.kind === 'add_entity_links' ? 'Add' : 'Remove'}</strong><Ref id={l.from_entity_id ?? l.from_id} /><LinkTag type={str(l.link_type)} /><Ref id={l.to_entity_id ?? l.to_id} /></div>
      ))}</>;
    case 'merge_statements':
      return <div className="op-link-line"><Ref id={p.from_id} /><span className="arr">⤳ merge into</span><Ref id={p.into_id} /></div>;
    case 'patch_statement': {
      const rest = Object.fromEntries(Object.entries(p).filter(([k]) => k !== 'id' && k !== 'system'));
      return <><div className="op-name-line"><span className="arr">patch</span><Ref id={p.id} /></div><KV obj={rest} /><SystemLine payload={p} /></>;
    }
    default:
      return <KV obj={p} />;
  }
}

function EvidenceList({ items }: { items: Evidence[] }) {
  return (
    <div className="op-evidence">
      <div className="mono small muted">evidence</div>
      {items.map((e, i) => {
        const where = e.path ? `${e.path}${e.lines ? `:${e.lines}` : ''}${e.commit ? ` @ ${e.commit.slice(0, 10)}` : ''}` : null;
        return (
          <div key={i} className="op-evidence-item">
            <div className="row gap-sm"><span className="tag">{e.kind}</span><span>{e.claim}</span></div>
            <div className="mono small muted">
              {where}{where && e.url ? ' · ' : ''}{e.url && <a href={e.url} target="_blank" rel="noreferrer noopener">{e.url}</a>}
              {e.statement_id && <Link to={{ view: 'statement', id: e.statement_id }}>statement {e.statement_id}</Link>}
              {e.draft_id && <Link to={{ view: 'draft', id: e.draft_id }}>evidence of draft {e.draft_id}</Link>}
            </div>
            {e.excerpt && <pre className="op-evidence-excerpt">{e.excerpt}</pre>}
          </div>
        );
      })}
    </div>
  );
}

function OpCard({ op, editable, busy, onDiscard, onSave }: {
  op: DraftOp; editable: boolean; busy: boolean; onDiscard: () => void; onSave: (payload: Payload) => Promise<boolean>;
}) {
  const [json, setJson] = useState<string | null>(null);
  const saved = JSON.stringify(op.payload, null, 2);
  const [base, setBase] = useState(saved);
  const conflict = json !== null && saved !== base;
  useUnsavedChanges(json !== null && json !== saved, op.operation_ref);
  const [parseErr, setParseErr] = useState<string | null>(null);
  const save = async () => {
    let parsed: unknown;
    try { parsed = JSON.parse(json || ''); } catch (e) { setParseErr(errorMessage(e)); return; }
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) { setParseErr('The payload must be a JSON object.'); return; }
    if (await onSave(parsed as Payload)) setJson(null);
  };
  return (
    <div className="op">
      <div className="op-head">
        <span className="op-plus">{/^(remove|delete)_/.test(op.kind) ? '−' : op.payload.id || op.kind.startsWith('merge_') ? '↻' : '+'}</span>
        <span className="op-type">{op.kind}</span>
        <span className="op-seq">op {String(op.seq).padStart(2, '0')}</span>
        <span className="op-spacer" />
        {editable && json == null && <>
          <button className="btn ghost xs" disabled={busy} onClick={() => { setParseErr(null); setBase(saved); setJson(saved); }} title="Edit this operation's payload as JSON">Edit</button>
          <button className="op-discard" disabled={busy} title="Discard this operation" aria-label={`Discard operation ${op.seq}`} onClick={onDiscard}>✕</button>
        </>}
      </div>
      <div className="op-body">
        {json == null ? <>{editable ? <UpdatePreview op={op} /> : <OpBody op={op} />}<LinkChanges op={op} />{op.evidence.length > 0 && <EvidenceList items={op.evidence} />}</> : (
          <div className="stack-sm">
            {conflict && <Notice tone="warn"><div>This operation changed. Compare your edit with the latest saved payload.
              <pre className="code">{saved}</pre></div></Notice>}
            <textarea disabled={busy} className="code-input" value={json} spellCheck={false} rows={10} aria-label={`Payload of operation ${op.seq}`}
              onChange={e => { setJson(e.target.value); setParseErr(null); }} />
            {parseErr && <p className="form-error" role="alert">{parseErr}</p>}
            <div className="row gap-sm">
              <button className="btn primary sm" disabled={busy || !editable} onClick={save}>{conflict ? 'Save over latest payload' : 'Save payload'}</button>
              <button className="btn ghost sm" disabled={busy} onClick={() => setJson(null)}>Cancel</button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}

/* ============================ scoped graph ============================ */
// The records a draft touches, new ones as placeholder nodes, plus one hop of
// existing context, in the same shape as /api/data so the statement graph can
// draw it unchanged. New and existing records share one style for now.
function scopedSubstrate(ops: DraftOp[], full: SubstrateData): SubstrateData {
  const ents = new Map(full.entities.map(e => [e.id, e]));
  const stmts = new Map(full.statements.map(s => [s.id, s]));
  const nameByText = new Map(full.names.map(n => [n.text, n]));
  const touchedEnt = new Set<string>(), touchedStm = new Set<string>();
  const synthEnts: Entity[] = [], synthStmts: Statement[] = [], synthNames: Name[] = [];
  const synthLinks: SubstrateLink[] = [], synthEntLinks: EntityLink[] = [];
  let n = 0;
  const newId = (kind: string) => `_draft_${kind}_${n++}`;
  const touch = (id: string) => (id.startsWith('ent_') ? touchedEnt : touchedStm).add(id);

  for (const op of ops) {
    const p = op.payload;
    if (op.kind === 'upsert_entity') {
      const existing = nameByText.get(str(p.name));
      if (existing) touchedEnt.add(existing.entity);
      else {
        const id = newId('ent');
        synthEnts.push({ id, name: str(p.name), description: str(p.description) });
        synthNames.push({ id: newId('nam'), text: str(p.name), entity: id });
      }
    } else if (['upsert_statement', 'replace_text', 'patch_statement'].includes(op.kind) && p.id) {
      touchedStm.add(str(p.id));
    } else if (op.kind === 'upsert_statement') {
      const id = newId('stm');
      const mentions = (Array.isArray(p.mentions) ? p.mentions : []).map(str);
      mentions.forEach(m => touchedEnt.add(m));
      synthStmts.push({ id, kind: str(p.kind) || 'claim', text: str(p.text), system: p.system ? str(p.system) : null, mentions, title: str(p.text) });
      for (const l of arr(p.links)) { touchedStm.add(str(l.to_id)); synthLinks.push({ from: id, to: str(l.to_id), link_type: str(l.link_type) }); }
    } else if (op.kind === 'delete_entity' || op.kind === 'delete_statement') {
      touch(str(p.id));
    } else if (op.kind === 'merge_entities') {
      if (p.source_id) touchedEnt.add(str(p.source_id));
      if (p.target_id) touchedEnt.add(str(p.target_id));
    } else if (op.kind === 'add_links' || op.kind === 'remove_links') {
      for (const l of arr(p.links)) { touch(str(l.from_id)); touch(str(l.to_id)); if (op.kind === 'add_links') synthLinks.push({ from: str(l.from_id), to: str(l.to_id), link_type: str(l.link_type) }); }
    } else if (op.kind === 'add_entity_links' || op.kind === 'remove_entity_links') {
      for (const l of arr(p.links)) {
        const from = str(l.from_entity_id ?? l.from_id), to = str(l.to_entity_id ?? l.to_id);
        touchedEnt.add(from); touchedEnt.add(to);
        if (op.kind === 'add_entity_links') synthEntLinks.push({ from, to, link_type: str(l.link_type) });
      }
    }
  }

  const scopedEnt = new Set(touchedEnt), scopedStm = new Set(touchedStm);
  for (const l of full.entity_links) {
    if (touchedEnt.has(l.from)) scopedEnt.add(l.to);
    if (touchedEnt.has(l.to)) scopedEnt.add(l.from);
  }
  for (const l of full.links) {
    if (touchedStm.has(l.from)) scopedStm.add(l.to);
    if (touchedStm.has(l.to)) scopedStm.add(l.from);
  }
  for (const s of full.statements) {
    if (touchedStm.has(s.id)) s.mentions.forEach(e => scopedEnt.add(e));
    if (s.mentions.some(e => touchedEnt.has(e))) scopedStm.add(s.id);
  }
  const synthStmIds = new Set(synthStmts.map(s => s.id));
  const inScope = (id: string) => scopedStm.has(id) || synthStmIds.has(id);
  return {
    entities: [...[...scopedEnt].flatMap(id => ents.get(id) || []), ...synthEnts],
    statements: [
      ...[...scopedStm].flatMap(id => { const s = stmts.get(id); return s ? [{ ...s, mentions: s.mentions.filter(e => scopedEnt.has(e)) }] : []; }),
      ...synthStmts,
    ],
    names: [...full.names.filter(nm => scopedEnt.has(nm.entity)), ...synthNames],
    links: [...full.links.filter(l => scopedStm.has(l.from) && scopedStm.has(l.to)), ...synthLinks.filter(l => inScope(l.from) && inScope(l.to))],
    entity_links: [...full.entity_links.filter(l => scopedEnt.has(l.from) && scopedEnt.has(l.to)), ...synthEntLinks],
  };
}

function DraftGraph({ ops, context }: { ops: DraftOp[]; context: SubstrateData }) {
  const scoped = useMemo(() => scopedSubstrate(ops, context), [ops, context]);
  const index = useMemo(() => buildIndex(scoped), [scoped]);
  if (scoped.entities.length + scoped.statements.length === 0) return <p className="muted small">Nothing to draw yet.</p>;
  return <div className="draft-graph">
    <ErrorBoundary fallback={<Notice tone="warn">The graph could not load. Save any edits before reloading the app.</Notice>}>
      <Suspense fallback={<Loading what="the graph" />}>
        <GraphView data={scoped} index={index} embedded />
      </Suspense>
    </ErrorBoundary>
  </div>;
}

/* ============================ the reviewer's question ============================ */
function ReviewerQuestion({ draftId, assessment, settings, onAnswered, onMoved }: {
  settings: ReviewSettings | null;
  draftId: string; assessment: Assessment; onAnswered: () => void; onMoved: (message: string) => void;
}) {
  const [answer, setAnswer] = useState('');
  useUnsavedChanges(!!answer.trim());
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const send = async (e: FormEvent) => {
    e.preventDefault();
    if (!answer.trim() || busy) return;
    setBusy(true); setError(null);
    try { await drafts.answer(draftId, assessment.run_id, answer.trim()); setAnswer(''); onAnswered(); }
    catch (ex) {
      // 400: the reviewer asked again or the draft moved on; show what is current.
      if (ex instanceof HttpError && ex.status === 400) onMoved(`Your answer was not sent (${ex.message.replace(/\.$/, '')}). The reviewer asked again or the draft moved on; it has been reloaded to show where it stands.`);
      else setError(errorMessage(ex, 'The answer could not be sent.'));
    } finally { setBusy(false); }
  };
  return (
    <section className="question-card" aria-labelledby="reviewer-question">
      <div className="qc-head">
        <span className="qc-icon"><I.interp width="18" height="18" /></span>
        <div>
          <h2 id="reviewer-question">The reviewer needs your answer</h2>
          <p className="muted small">The reviewer needs context from a curator. {settings?.external_agent ? 'Answering queues another review for an external agent.' : settings ? 'Answering starts another review via a paid API.' : 'Another review may use a paid API.'}</p>
        </div>
      </div>
      <ol className="qc-questions">{assessment.questions.map((q, i) => <li key={i}>{q}</li>)}</ol>
      {assessment.rationale && <details className="disclosure"><summary>Why it is asking</summary><p className="pre-wrap">{assessment.rationale}</p></details>}
      {assessment.stale && <Notice tone="warn">The draft changed after the reviewer asked. You can still answer; if the reviewer has moved on, the draft reloads.</Notice>}
      <form onSubmit={send} className="stack-sm">
        <label className="field"><span>Your answer</span>
          <textarea className="input" rows={5} maxLength={6000} value={answer} onChange={e => setAnswer(e.target.value)} required
            placeholder="Answer each question. The reviewer reads this as context from a curator, not as evidence for the draft's claims." />
        </label>
        {error && <p className="form-error" role="alert">{error}</p>}
        <div className="row gap-sm">
          <button type="submit" className="btn primary" disabled={busy || !answer.trim()}>{busy ? 'Sending…' : 'Answer and review again'}</button>
          <span className="hint">{answer.length}/6000</span>
        </div>
      </form>
    </section>
  );
}

/* ============================ corrections held for a curator ============================ */
function HeldCorrections({ draftId, assessment, version, canApprove, onApplied, onMoved }: {
  version: string; canApprove: () => boolean;
  draftId: string; assessment: Assessment; onApplied: () => void; onMoved: (message: string) => void;
}) {
  const [chosen, setChosen] = useState<{ on: boolean; c: Correction }[]>(() => assessment.corrections.map(c => ({ on: true, c })));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const edit = (i: number, change: Partial<Correction>) => setChosen(cs => cs.map((x, j) => j === i ? { ...x, c: { ...x.c, ...change } } : x));
  const picked = chosen.filter(x => x.on).map(x => x.c);
  const apply = async () => {
    if (busy || !picked.length || !canApprove()) return;
    setBusy(true); setError(null);
    try { await drafts.accept(draftId, assessment.run_id, picked, version); onApplied(); }
    catch (ex) {
      if (ex instanceof HttpError && (ex.status === 409 || (ex.status === 400 && /reload|changed|again/.test(ex.message)))) onMoved(`The corrections were not applied (${ex.message.replace(/\.$/, '')}). The draft has been reloaded to show where it stands.`);
      else setError(errorMessage(ex, 'The corrections could not be applied.'));
    } finally { setBusy(false); }
  };
  return (
    <section className="question-card" aria-labelledby="held-corrections">
      <div className="qc-head">
        <span className="qc-icon"><I.interp width="18" height="18" /></span>
        <div>
          <h2 id="held-corrections">The reviewer suggests corrections</h2>
          <p className="muted small">The {draftReviewProviderName(assessment.provider)} reviewer would accept this draft with these corrections. Automatic review applies only clean approvals, so nothing changes until you apply them. Untick or edit a correction first if it is wrong; Approve and apply below approves the draft without them.</p>
        </div>
      </div>
      {assessment.rationale && <details className="disclosure"><summary>The reviewer's reasoning</summary><p className="pre-wrap">{assessment.rationale}</p></details>}
      <ul className="stack-sm">{chosen.map(({ on, c }, i) => (
        <li key={i}>
          <label className="check"><input type="checkbox" checked={on} onChange={e => setChosen(cs => cs.map((x, j) => j === i ? { ...x, on: e.target.checked } : x))} /><span><CorrectionLine c={c} /></span></label>
          {on && c.action === 'edit' && <div className="field-grid">
            {c.text != null && <label className="field"><span>Text</span><textarea className="input" rows={2} value={c.text} onChange={e => edit(i, { text: e.target.value })} /></label>}
            {c.kind != null && <label className="field"><span>Kind</span><input className="input" value={c.kind} onChange={e => edit(i, { kind: e.target.value })} /></label>}
            {c.description != null && <label className="field"><span>Description</span><textarea className="input" rows={2} value={c.description} onChange={e => edit(i, { description: e.target.value })} /></label>}
          </div>}
          {on && c.payload_json && <details><summary>Proposed payload</summary><pre className="code">{c.payload_json}</pre></details>}
        </li>
      ))}</ul>
      {error && <p className="form-error" role="alert">{error}</p>}
      <div className="row gap-sm">
        <button type="button" className="btn primary" disabled={busy || !picked.length} onClick={() => void apply()}>{busy ? 'Applying…' : `Apply ${picked.length} correction${picked.length === 1 ? '' : 's'} and approve`}</button>
      </div>
    </section>
  );
}

const DECISION_LABELS: Record<Decision['action'], string> = { approved: 'Approved', rejected: 'Rejected', reopened: 'Reopened', needs_context: 'Asked a person' };

function Decisions({ decisions }: { decisions: Decision[] }) {
  if (!decisions.length) return null;
  return (
    <div className="rail-sec">
      <div className="rs-label">Decisions</div>
      <ol className="stack-sm">{decisions.map((d, i) => (
        <li key={i} className="small">
          <b>{DECISION_LABELS[d.action]}</b> by <span className="mono">{d.decided_by}</span> · {relTime(d.decided_at)}
          {d.corrections.length > 0 && ` · ${d.corrections.length} correction${d.corrections.length === 1 ? '' : 's'}`}
          {d.reason && <p className="pre-wrap muted">{d.reason}</p>}
          {d.evidence.length > 0 && <ul>{d.evidence.map((e, j) => <li key={j}><span className="mono">{e.path ? `${e.path}${e.lines ? `:${e.lines}` : ''}` : e.url ?? e.statement_id ?? e.draft_id ?? e.kind}</span> — {e.claim}</li>)}</ul>}
        </li>
      ))}</ol>
    </div>
  );
}

function PastAnswers({ answers }: { answers: Answer[] }) {
  if (!answers.length) return null;
  return (
    <details className="card disclosure">
      <summary>Earlier questions and answers · {answers.length}</summary>
      {answers.map((a, i) => (
        <div key={i} className="qa">
          <ol>{a.questions.map((q, j) => <li key={j}>{q}</li>)}</ol>
          <p className="pre-wrap"><b>Answer</b> ({a.answered_by.slice(0, 8)}, {formatDate(a.answered_at)}): {a.answer}</p>
        </div>
      ))}
    </details>
  );
}

/* ============================ review ============================ */
export function DraftReview({ id, queueFilter = 'active', page = 1, q = '', refreshQueue }: { page?: number; q?: string; id: string; queueFilter?: DraftFilter; refreshQueue: () => void }) {
  const { go } = useRouter();
  const me = useMe();
  const curator = me?.role === 'admin' || me?.role === 'writer';
  const draftQ = useAsync(useCallback(() => drafts.get(id), [id]));
  const settingsQ = useAsync(getReviewSettings);
  const [filter, setFilter] = useState<'all' | Category>('all');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [showGraph, setShowGraph] = useState(false);
  const [moved, setMoved] = useState<string | null>(null);
  const [rejections, setRejections] = useState<RejectedStatement[]>([]);
  const draft = dataOf(draftQ.state);
  const context = useMemo(() => draft && fromWire(draft.context), [draft]);
  const idx = useMemo(() => context && buildIndex(context), [context]);
  const settings = settingsQ.state.status === 'ready' ? settingsQ.state.data : null;

  // Review settings change elsewhere (Settings, another tab): re-read them
  // when the window regains focus or a setting is saved.
  const reloadSettings = settingsQ.reload;
  useOnSettingsSaved(reloadSettings);
  useEffect(() => {
    window.addEventListener('focus', reloadSettings);
    return () => window.removeEventListener('focus', reloadSettings);
  }, [reloadSettings]);

  // Poll while an AI review runs.
  const running = draft?.review_assessment?.status === 'running';
  const reloadDraft = draftQ.reload;
  useEffect(() => {
    if (!running || busy) return;
    const t = setInterval(reloadDraft, 3000);
    return () => clearInterval(t);
  }, [running, busy, reloadDraft]);

  useEffect(() => {
    if (draft?.status === 'approved') invalidateSubstrate();
    if (draft?.decided_at) refreshQueue();
  }, [draft?.status, draft?.decided_at, refreshQueue]);

  if (!draft || !context || !idx) {
    if (draftQ.state.status === 'error') return <main className="page narrow"><LoadError error={draftQ.state.error} what="this draft" onRetry={reloadDraft} /></main>;
    return <main className="page narrow"><Loading what={`draft ${id}`} /></main>;
  }

  const run = async (label: string, action: () => Promise<unknown>, after?: () => void) => {
    setBusy(true); setError(null); setMoved(null); setRejections([]);
    try { await action(); reloadDraft(); after?.(); return true; }
    catch (e) {
      if (e instanceof HttpError && e.status === 409) {
        setMoved(e.message.includes('affected knowledge') ? e.message : 'The draft changed or is being applied. Review the latest version before trying again.');
        reloadDraft();
      } else {
        setError(label + ' failed. ' + errorMessage(e));
        setRejections(rejectionsOf(e));
      }
      return false;
    }
    finally { setBusy(false); }
  };
  const canApprove = () => {
    if (!hasUnsavedChanges(new Set(draft.ops.map(op => op.operation_ref)))) return true;
    setError('Save or cancel your operation edits before approving this draft.');
    return false;
  };
  const decide = async (action: 'approve' | 'reject' | 'withdraw', question: string, next = false) => {
    if (action === 'approve' && !canApprove()) return;
    if (!window.confirm(question)) return;
    if (!await run(action, () => drafts.act(draft, action), action === 'approve' ? invalidateSubstrate : undefined)) return;
    if (next) {
      try {
        const following = (await drafts.list(queueFilter, 1, q, true)).drafts[0];
        go(following ? { view: 'draft', id: following.id, filter: queueFilter, page, q } : { view: 'drafts', filter: queueFilter, page, q });
      } catch (e) { setError('Approved. Could not load the next draft. ' + errorMessage(e)); }
    }
  };
  const reopen = () => {
    const reason = window.prompt('Reopen this rejected draft so it can be decided again. Why?')?.trim();
    if (reason) void run('Reopen', () => drafts.reopen(id, reason));
  };

  const ops = draft.ops;
  const active = isActive(draft);
  const canSubmit = curator || me?.id === draft.created_by;
  const pendingAliases = ops.some(op => op.kind === 'alias_suggestion' && op.payload.status === 'pending');
  const counts: Record<'all' | Category, number> = { all: ops.length, statements: 0, entities: 0, names: 0, links: 0 };
  ops.forEach(o => { const category = categoryOf(o); if (category) counts[category]++; });
  const shown = ops.filter(o => filter === 'all' || categoryOf(o) === filter);
  const changeFilter = (next: typeof filter) => {
    if (next === 'all' || canLeave(new Set(shown.filter(op => categoryOf(op) !== next).map(op => op.operation_ref)))) {
      setFilter(next);
    }
  };
  const canRunReview = draft.status === 'submitted' && !!settings?.can_review && settings.mode !== 'off' && !running;
  const source = draft.source;
  const sourceRepositoryPath = source?.repository.split('/').map(segment => encodeURIComponent(segment)).join('/');

  return (
    <RecordIndex.Provider value={idx}><main className="page">
      <PageHeader eyebrow={<Link to={{ view: 'drafts', filter: queueFilter, page, q }}>← Drafts</Link>}
        title={draft.title || draft.id}
        blurb={<span className="mono small">{draft.id} · {ops.length} operation{ops.length === 1 ? '' : 's'} · created {formatDate(draft.created_at)}{draft.created_by ? ` by ${draft.created_by.slice(0, 8)}` : ''}</span>}
        actions={<span className={`status-badge ${draft.status}`}>{draft.status}</span>} />
      {source && <p className="muted small">From pull request <a href={`https://github.com/${sourceRepositoryPath}/pull/${source.pull_request}`} target="_blank" rel="noreferrer">{source.repository}#{source.pull_request}</a> · merge commit <code>{source.merged_commit.slice(0, 7)}</code> · <a href={`https://github.com/${sourceRepositoryPath}/actions/runs/${source.workflow_run_id}/attempts/${source.workflow_run_attempt}`} target="_blank" rel="noreferrer">workflow run</a></p>}

      {draft.status === 'submitted' && <Notice>Submitted {relTime(draft.submitted_at)}. {running
        ? draft.review_assessment?.provider === 'agent'
          ? <>External review is pending. {me?.role === 'admin' && <Link to={{ view: 'health', list: null, kind: 'draft_review', status: 'agent' }}>Check agent tasks</Link>}</>
          : 'Automatic review is running.'
        : 'No changes applied yet.'}</Notice>}
      {draft.status === 'approved' && <Notice tone="success">Approved {relTime(draft.decided_at)}{draft.decided_by ? ` by ${draft.decided_by}` : ''}. The operations were applied to the knowledge base.</Notice>}
      {!!draft.records?.length && <section className="card stack-sm">
        <h2 className="section-label">Applied knowledge</h2>
        <div className="row gap-sm" style={{ flexWrap: 'wrap' }}>{draft.records.map(record =>
          <Link className="btn sm" key={record.id} to={{ view: record.kind, id: record.id }}>
            Open {record.kind} · {idx.entities[record.id]?.name || idx.statements[record.id]?.title || record.id}
          </Link>)}</div>
      </section>}
      {(draft.status === 'rejected' || draft.status === 'withdrawn') && <Notice>{draft.status === 'rejected' ? 'Rejected' : 'Withdrawn'} {relTime(draft.decided_at)}{draft.decided_by ? ` by ${draft.decided_by}` : ''}. The draft is closed without applying its operations{ops.some(o => o.kind === 'alias_suggestion') ? '; aliases accepted earlier stay recorded in Names & aliases' : ''}.</Notice>}
      {pendingAliases && <Notice tone="warn">Decide each alias suggestion in <Link to={{ view: 'names' }}>Names &amp; aliases</Link> before approving or closing this draft. Automatic review stays advisory.</Notice>}
      {error && <Notice tone="error"><div>{error}{rejections.length > 0 && (
        <ul>{rejections.map((r, i) => (
          <li key={`${r.seq}-${i}`}><span className="mono">op {String(r.seq).padStart(2, '0')}</span>{r.text && <> “{r.text}”</>}: {r.reasons.join('; ')}</li>
        ))}</ul>
      )}</div></Notice>}
      {draftQ.state.status === 'error' && <LoadError error={draftQ.state.error} what="the latest draft" onRetry={reloadDraft} />}
      {moved && <Notice tone="warn">{moved}</Notice>}
      {curator && asksPerson(draft.review_assessment) && draft.review_assessment && draft.status === 'submitted' && (
        <ReviewerQuestion settings={settings} draftId={id} assessment={draft.review_assessment}
          onAnswered={() => { setMoved(null); reloadDraft(); }} onMoved={m => { setMoved(m); reloadDraft(); }} />
      )}
      {curator && heldForCurator(draft.review_assessment) && draft.review_assessment && !draft.review_assessment.stale && draft.status === 'submitted' && (
        <HeldCorrections version={draft.knowledge_version} canApprove={canApprove} key={draft.review_assessment.run_id} draftId={id} assessment={draft.review_assessment}
          onApplied={() => { invalidateSubstrate(); setMoved(null); reloadDraft(); }} onMoved={m => { setMoved(m); reloadDraft(); }} />
      )}
      {!!draft.review_assessment?.answers?.length && <PastAnswers answers={draft.review_assessment.answers} />}

      <div className="draft-grid">
        <div>
          <div className="filter-row" role="group" aria-label="Filter operations">
            {(['all', 'statements', 'entities', 'names', 'links'] as const).map(f => (
              <button key={f} className={`fchip${filter === f ? ' on' : ''}`} aria-pressed={filter === f} onClick={() => changeFilter(f)}>
                {f}<span className="fc-ct">{counts[f]}</span>
              </button>
            ))}
            <span className="spacer" />
            {ops.length > 0 && <button className="btn ghost sm" aria-expanded={showGraph} onClick={() => setShowGraph(v => !v)}><I.graph width="14" height="14" />{showGraph ? 'Hide graph' : 'Show graph'}</button>}
          </div>
          {showGraph && <section className="card"><p className="muted small">Current records and nearby links, with proposed additions. See the operation list for removals. Drag, zoom and click as in the statement graph.</p><DraftGraph ops={ops} context={context} /></section>}
          {ops.length === 0 ? <EmptyState title="This draft is empty" blurb="Every operation was discarded." />
            : shown.length === 0 ? <p className="muted mono small">No operations match this filter.</p>
            : <div className="ops">{shown.map(op => (
              <OpCard key={op.operation_ref} op={op} busy={busy} editable={curator && active && op.kind !== 'alias_suggestion'}
                onDiscard={() => void run('Discard', () => drafts.discardOp(id, op.operation_ref, draft.revision))}
                onSave={payload => run('Save', () => drafts.editOp(id, op.operation_ref, payload, draft.revision))} />
            ))}</div>}
        </div>

        <aside className="rail">
          {active && canSubmit && (
            <div className="rail-sec">
              <div className="rs-label">Decide</div>
              <div className="stack-sm">
                {draft.status === 'open' && <button className="btn write" disabled={busy || !ops.length} onClick={() => void run('Submit', () => drafts.act(draft, 'submit'))}><I.check width="15" height="15" />Submit for review</button>}
                {curator && <>
                <button className="btn primary" disabled={busy || pendingAliases} onClick={() => decide('approve', 'Approve this draft and apply its operations to the knowledge base?')}>Approve and apply</button>
                {draft.status === 'submitted' && <button className="btn" disabled={busy || pendingAliases} onClick={() => void decide('approve', 'Apply this draft and open the next submitted draft in this queue?', true)}>Approve and next →</button>}
                <button className="btn danger" disabled={busy || pendingAliases} onClick={() => decide('reject', 'Reject this draft? Its operations will not be applied.')}>Reject</button>
                </>}
                <button className="btn ghost" disabled={busy || pendingAliases} onClick={() => decide('withdraw', 'Withdraw this draft? It closes without applying anything.')}>Withdraw</button>
              </div>
              {draft.status === 'open' && <p className="hint">
                {!settings ? 'Check review settings before submitting. Review may use a paid API.'
                  : settings.mode === 'off' ? 'Submitting sends this draft to curators.'
                  : <>{settings.external_agent ? 'Submitting queues external review.' : 'Submitting starts review via a paid API.'} {settings.mode === 'auto-apply' && 'Approved changes can be applied automatically.'}</>}
              </p>}
            </div>
          )}
          {curator && draft.status === 'rejected' && (
            <div className="rail-sec">
              <div className="rs-label">Decide</div>
              <button className="btn" disabled={busy} onClick={reopen}>Reopen</button>
              <p className="hint">Reopening returns the draft to submitted so it can be approved, corrected or rejected again. It needs the writer or admin role, and is refused when knowledge the draft changes was rewritten after it.</p>
            </div>
          )}
          <Decisions decisions={draft.decisions} />
          <div className="rail-sec">
            <div className="rs-label">AI review</div>
            {draft.review_assessment ? <AssessmentBadge assessment={draft.review_assessment} /> : <p className="muted small">Not reviewed yet.</p>}
            {curator && draft.status === 'submitted' && (
              <div className="stack-sm">
                <button className="btn sm" disabled={busy || !canRunReview} onClick={() => void run('Review', () => drafts.act(draft, 'review'))}>
                  {running ? 'Review running…' : draft.review_assessment ? 'Run review again' : 'Run review'}
                </button>
                <p className="hint">
                  {!settings ? 'Review settings are unavailable.'
                    : !settings.can_review ? 'Running a review needs a real curator role.'
                    : settings.mode === 'off' ? 'Automatic review is off.'
                    : `${settings.mode === 'review-only' ? 'Review only' : 'Review and apply'} · ${settings.external_agent ? 'External agent' : `Paid API · ${draftReviewProviderName(settings.provider)} · ${settings.model || 'no model configured'}`}.`}
                  {' '}<Link to={{ view: 'settings', section: 'review' }}>Draft review settings</Link>
                </p>
              </div>
            )}
          </div>
        </aside>
      </div>
      {draft.review_assessment && <AssessmentPanel assessment={draft.review_assessment} />}
      {!active && <p className="hint"><button className="link-btn" onClick={() => go({ view: 'drafts', filter: queueFilter, page, q })}>Back to drafts</button></p>}
    </main></RecordIndex.Provider>
  );
}

/* ============================ list ============================ */
export function DraftsList({ filter = 'active', q = '', page = 1 }: { filter?: DraftFilter; q?: string; page?: number }) {
  const canWrite = useCanWrite();
  const { go } = useRouter();
  const { state, reload } = useAsync(useCallback((signal: AbortSignal) => drafts.list(filter, page, q, false, signal), [filter, page, q]));
  const result = dataOf(state);
  useListPosition(!!result);
  const list = result?.drafts;
  const running = !!list?.some(d => d.review_assessment?.status === 'running');
  useEffect(() => {
    if (!running) return;
    const t = setInterval(reload, 3000);
    return () => clearInterval(t);
  }, [running, reload]);

  const { total, questions, corrections: held, open, submitted, operations } = result?.counts ??
    { total: 0, questions: 0, corrections: 0, open: 0, submitted: 0, operations: 0 };
  const activeCount = open + submitted;
  const filters: { id: DraftFilter; label: string; count: number }[] = [
    { id: 'active', label: 'Active', count: activeCount },
    { id: 'attention', label: 'Needs a curator', count: questions + held },
    { id: 'questions', label: 'Questions', count: questions },
    { id: 'corrections', label: 'Corrections', count: held },
    { id: 'completed', label: 'Completed', count: total - activeCount },
    { id: 'all', label: 'All', count: total },
  ];
  const summary: [number, string][] = [
    [submitted, 'awaiting a decision'],
    [open, 'open with their authors'],
    [operations, 'operations in open drafts'],
  ];

  return (
    <main className="page narrow">
      <PageHeader eyebrow="Curate" title="Drafts"
        blurb="Open drafts are still with their authors. Submitted drafts are ready for review."
        actions={canWrite && <Link className="ingest-btn" to={{ view: 'ingest' }}><I.ingest width="15" height="15" />Ingest text</Link>} />
      <SearchList label="Search by title, author, record or status" q={q} search={q => go({ view: 'drafts', filter, q })} />
      <div className="summary-cells">{summary.map(([n, l]) => <div key={l} className="sum-cell"><div className="sum-n">{n}</div><div className="sum-l">{l}</div></div>)}</div>
      <div className="filter-row" role="group" aria-label="Filter drafts">
        {filters.map(item => (
          <button key={item.id} className={`fchip${filter === item.id ? ' on' : ''}`} aria-pressed={filter === item.id} onClick={() => go({ view: 'drafts', filter: item.id, q })}>
            {item.label}<span className="fc-ct">{item.count}</span>
          </button>
        ))}
        <span className="spacer" />
        <Link to={{ view: 'settings', section: 'review' }} className="btn ghost sm">Draft review settings</Link>
      </div>
      {state.status === 'error' && <LoadError error={state.error} what="drafts" onRetry={reload} />}
      {!list && state.status === 'loading' && <Loading what="drafts" />}
      {list && (!total && !q
        ? <EmptyState title="No drafts yet" blurb="Ingest raw text or connect an agent: every change stages here as a draft before it reaches the knowledge base." />
        : list.length === 0
          ? <EmptyState title="No drafts in this queue" blurb="Try another search or choose a different filter." />
          : <div className="row-list">{list.map(d => <DraftRow key={d.id} d={d} queue={{ filter, page, q }} />)}</div>)}
      {result && <PageControls page={page} size={result.size} total={filters.find(f => f.id === filter)?.count ?? 0}
        change={page => go({ view: 'drafts', filter, q, page })} />}
    </main>
  );
}

function DraftRow({ d, queue }: { d: DraftSummary; queue: { filter: DraftFilter; page: number; q: string } }): ReactNode {
  const ops = d.op_count || 0;
  return (
    <Link to={{ view: 'draft', id: d.id, ...queue }} className="list-row">
      <span className={`dot ${d.status}`} />
      <span className="lr-body">
        <span className="lr-title">{d.title || d.id}</span>
        {d.review_assessment && <AssessmentBadge assessment={d.review_assessment} />}
        <span className="lr-meta"><span className="mono">{d.id}</span><span>·</span><span>{d.author || d.created_by?.slice(0, 8) || 'ingest'}</span><span>·</span><span>{ops} op{ops === 1 ? '' : 's'}</span></span>
      </span>
      <span className={`status-badge ${d.status}`}>{d.status}</span>
      <span className="lr-time">{relTime(d.created_at)}</span>
    </Link>
  );
}
