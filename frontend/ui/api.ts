// Every HTTP call the app makes goes through `request`, which throws an
// HttpError carrying the server's `detail` on any non-2xx response, or a
// human message for the status when the server sent none. A network failure
// is an HttpError with status 0.
//
// The generic parameter on the helpers is the caller's statement of what the
// endpoint returns; nothing checks it at runtime, so keep each one next to the
// endpoint it describes.

export class HttpError extends Error {
  readonly status: number;
  readonly path: string;
  // The server's `detail` as sent, for endpoints that return more than a message.
  readonly detail: unknown;
  readonly body: unknown;
  constructor(message: string, status: number, path: string, detail: unknown = null, body: unknown = null) {
    super(message);
    this.status = status;
    this.path = path;
    this.detail = detail;
    this.body = body;
  }
}

export function errorMessage(error: unknown, fallback = 'The request failed. Try again.'): string {
  if (forbidden(error)) return statusMessage(403);
  if (error instanceof Error && error.message) return error.message;
  return typeof error === 'string' && error ? error : fallback;
}

export const signedOut = (error: unknown) => error instanceof HttpError && error.status === 401;
export const forbidden = (error: unknown) => error instanceof HttpError && error.status === 403;

export const SESSION_EXPIRED = 'mycelium:session-expired';
let expired = false;

export async function sessionFetch(path: string, init?: RequestInit): Promise<Response> {
  if (expired && path !== '/api/me') throw new HttpError(statusMessage(401), 401, path);
  const response = await fetch(path, init);
  if (response.status === 401) {
    expired = true;
    window.dispatchEvent(new Event(SESSION_EXPIRED));
    throw new HttpError(statusMessage(401), 401, path);
  }
  return response;
}

export async function resumeSession(previous: Me) {
  const me = await getMe();
  if (me.id !== previous.id || me.role !== previous.role) {
    throw new Error('Your account or access has changed. Copy your edits before reloading this tab.');
  }
  expired = false;
}

function detailOf(body: unknown): string | null {
  if (!body || typeof body !== 'object' || !('detail' in body)) return null;
  const { detail } = body;
  if (typeof detail === 'string') return detail;
  if (detail && typeof detail === 'object' && 'message' in detail && typeof detail.message === 'string') return detail.message;
  return null;
}

function statusMessage(status: number): string {
  if (status === 0) return 'Could not reach the server. Check your connection and try again.';
  if (status === 401) return 'You are signed out. Sign in and try again.';
  if (status === 403) return 'You do not have permission to do this.';
  if (status === 404) return 'Not found. It may have been moved or deleted.';
  if (status === 405) return 'This action is not allowed here.';
  if (status === 409) return 'This changed in the meantime. Reload and try again.';
  if (status === 413) return 'That is too large to send.';
  if (status === 400 || status === 422) return 'The server did not accept the request. Check the values and try again.';
  if (status === 429) return 'Too many requests. Wait a moment and try again.';
  if (status >= 500) return 'The server ran into a problem. Try again shortly.';
  return `The request failed (status ${status}). Try again.`;
}

// "Propose as draft": knowledge requests carry a marker that makes the server
// treat a writer or admin as a drafter, so their writes stage on their own
// draft. Knowledge means the tool routes (every path outside /api/) and the
// names workspace, whose live edits a drafter cannot make; curation and
// settings stay as they are.
let proposing = false;
export const setProposing = (on: boolean) => { proposing = on; };
export const PROPOSAL_CHANGED = 'mycelium:proposal-changed';
const marksProposal = (path: string) =>
  proposing && (!path.startsWith('/api/') || path.startsWith('/api/names-workspace') || path.startsWith('/api/alias-suggestions'));

async function request<T>(method: string, path: string, body?: unknown, signal?: AbortSignal): Promise<T> {
  const headers: Record<string, string> = { accept: 'application/json' };
  const marked = marksProposal(path);
  if (marked) headers['x-mycelium-propose'] = 'draft';
  const raw = body instanceof Blob;
  if (body !== undefined) headers['content-type'] = raw ? body.type || 'application/octet-stream' : 'application/json';
  let res: Response;
  let text: string;
  try {
    res = await sessionFetch(path, {
      method, headers, signal, credentials: 'same-origin',
      body: body === undefined ? undefined : raw ? body : JSON.stringify(body),
    });
    text = await res.text();
  } catch (error) {
    if (error instanceof HttpError || (error instanceof DOMException && error.name === 'AbortError')) throw error;
    const message = method === 'GET' ? statusMessage(0)
      : 'The server did not confirm the request. Check whether it took effect before trying again.';
    throw new HttpError(message, 0, path);
  }
  let parsed: unknown = null;
  if (text) {
    try { parsed = JSON.parse(text); } catch { parsed = text; }
  }
  if (!res.ok) throw new HttpError(detailOf(parsed) || statusMessage(res.status), res.status, path, parsed && typeof parsed === 'object' && 'detail' in parsed ? parsed.detail : null, parsed);
  if (method !== 'GET' && SETTINGS_PATHS.some(prefix => path.startsWith(prefix))) window.dispatchEvent(new Event(SETTINGS_SAVED));
  if (method !== 'GET' && (marked || path.startsWith('/api/drafts/'))) window.dispatchEvent(new Event(PROPOSAL_CHANGED));
  return parsed as T;
}

// Several screens and banners read the same settings; a save anywhere tells
// them to load again (see `useOnSettingsSaved`).
export const SETTINGS_SAVED = 'mycelium:settings-saved';
const SETTINGS_PATHS = [
  '/api/product-settings', '/api/model-settings', '/api/draft-review/settings', '/api/setup',
  '/api/audiences', '/api/documentation/profiles', '/api/documentation/prompts', '/api/github',
];

export const getJSON = <T>(path: string, signal?: AbortSignal) => request<T>('GET', path, undefined, signal);
export const postJSON = <T>(path: string, body: unknown = {}, signal?: AbortSignal) => request<T>('POST', path, body, signal);
export const patchJSON = <T>(path: string, body: unknown) => request<T>('PATCH', path, body);
export const putJSON = <T>(path: string, body: unknown) => request<T>('PUT', path, body);
export const deleteJSON = <T>(path: string, body?: unknown) => request<T>('DELETE', path, body);
export const uploadRaw = <T>(method: 'POST' | 'PUT', path: string, body: Blob, signal?: AbortSignal) => request<T>(method, path, body, signal);

export const enc = encodeURIComponent;

/* -------------------------- model settings --------------------------- */
export type Provider = 'claude' | 'openai';
export type Effort = string | null;
export interface ProviderStatus { provider: Provider; available: boolean; reason?: string | null }
export interface ActionSettings {
  action: string; provider: Provider; model: string; source: string; revision: number | string;
  claude_model: string; openai_model: string; claude_reasoning_effort?: Effort; openai_reasoning_effort?: Effort;
  external_agent?: boolean; agent_review?: 'server' | 'agent';
  configuration_error?: string | null; model_warning?: string | null; providers: ProviderStatus[];
}
// A model an admin made selectable.
export interface CatalogModel { provider: Provider; model: string }
export interface ModelSettings { can_configure: boolean; actions: ActionSettings[]; catalog: CatalogModel[] }

export const getModels = (signal: AbortSignal) => getJSON<ModelSettings>('/api/model-settings', signal);

/* ------------------------------ identity ------------------------------ */
export type Role = 'reader' | 'drafter' | 'writer' | 'admin';
export interface Me { id: string; name: string; role: Role; type: string; auth_enabled: boolean }
export const getMe = () => getJSON<Me>('/api/me');
// The open draft drafted writes go onto, which "Propose as draft" fills.
export interface MyDraft { id: string; op_count: number }
export const getMyDraft = (signal?: AbortSignal) => getJSON<{ draft: MyDraft | null }>('/api/me/draft', signal).then(r => r.draft);
export interface SubstrateCounts { statements: number; entities: number; names: number; links: number; entity_links: number }
export interface QueueSummary { open: number; submitted: number; questions: number; corrections: number; gaps: number; document_updates: number }
export const getSubstrateCounts = () => getJSON<SubstrateCounts>('/api/substrate-counts');
// `partial_restore` names the databases startup found missing beside a
// populated substrate; it and `quarantine` are fixed for the life of the
// server process.
export type ServerInfo =
  | { state: 'ready'; partial_restore: string[]; quarantine: boolean }
  | { state: 'starting' | 'migrating' | 'indexing'; detail: string; elapsed_s: number };
export const getServerInfo = () => getJSON<ServerInfo>('/api/server-info');

/* -------------------------------- media ------------------------------- */
export type MediaFilter = 'all' | 'unattached' | 'no_alt_text' | 'unlabelled' | 'old';
export const MEDIA_FILTERS: readonly MediaFilter[] = ['all', 'unattached', 'no_alt_text', 'unlabelled', 'old'];
export const isMediaFilter = (value: string): value is MediaFilter => (MEDIA_FILTERS as readonly string[]).includes(value);
export type MediaTargetKind = 'statement' | 'entity';
export interface MediaAttachment { kind: MediaTargetKind; id: string }
export interface MediaView {
  locale: string | null; variant_of: string | null; other_locales: (string | null)[];
  id: string; content_type: string; byte_size: number; content_version: number; content_updated_at: string;
  alt_text: string; caption: string; origin: 'uploaded' | 'agent' | 'captured';
  source_url: string | null; product_version: string | null; captured_at: string | null;
  audiences: string[] | null; labelled_by: string | null; labelled_at: string | null;
  content_changed_at: string | null; attachments: MediaAttachment[]; stale: string[];
  url: string; created_at: string; created_by: string | null;
}
export interface MediaDetails {
  locale: string | null;
  alt_text: string; caption: string; source_url: string | null; product_version: string | null; captured_at: string | null;
}

export const media = {
  library: (show: MediaFilter, signal?: AbortSignal) => getJSON<MediaView[]>(`/api/media?show=${enc(show)}`, signal),
  attached: (kind: MediaTargetKind, id: string, signal?: AbortSignal) =>
    postJSON<MediaView[]>('/list-media', kind === 'statement' ? { statement_id: id } : { entity_id: id }, signal),
  upload: (file: File, details: MediaDetails, target?: MediaAttachment, variantOf?: string) => {
    const params = new URLSearchParams({ alt_text: details.alt_text, caption: details.caption });
    if (variantOf) params.set('variant_of', variantOf);
    if (details.locale) params.set('locale', details.locale);
    if (details.source_url) params.set('source_url', details.source_url);
    if (details.product_version) params.set('product_version', details.product_version);
    if (details.captured_at) params.set('captured_at', details.captured_at);
    if (target) params.set(target.kind === 'statement' ? 'statement_id' : 'entity_id', target.id);
    return uploadRaw<MediaView>('POST', `/api/media?${params}`, file);
  },
  update: (id: string, details: MediaDetails) => patchJSON<MediaView>(`/api/media/${enc(id)}`, details),
  replace: (id: string, file: File) => uploadRaw<MediaView>('PUT', `/api/media/${enc(id)}/content`, file),
  remove: (id: string) => deleteJSON<{ deleted: true }>(`/api/media/${enc(id)}`),
  label: (id: string, audiences: string[] | null) => putJSON<MediaView>(`/api/media/${enc(id)}/audiences`, { audiences }),
  confirmLabel: (id: string) => postJSON<MediaView>(`/api/media/${enc(id)}/audiences/confirm`),
  attach: (id: string, target: MediaAttachment) => postJSON<MediaView>(`/api/media/${enc(id)}/attachments`, target),
  detach: (id: string, target: MediaAttachment) => deleteJSON<MediaView>(`/api/media/${enc(id)}/attachments/${target.kind}/${enc(target.id)}`),
};

/* -------------------------------- Find -------------------------------- */
export type FindMode = 'semantic' | 'grep' | 'survey';
export const FIND_MODES: readonly FindMode[] = ['semantic', 'grep', 'survey'];
export const isFindMode = (value: string): value is FindMode => (FIND_MODES as readonly string[]).includes(value);

export interface FindRow {
  retrieval?: 'keyword';
  id: string; kind: string; text: string;
  // Semantic and survey rows carry a relevance score; grep is literal and
  // reports how it matched and how often instead. A query that is a statement
  // id matches it exactly in every mode: `via: 'id'`, no score.
  score: number | null;
  via: 'text' | 'mention' | 'both' | 'id' | null;
  occurrences: number;
}
export interface EntityHit { retrieval?: 'keyword'; id: string; name: string; matched_name: string; description: string; score: number | null }

type StatementHit = Pick<FindRow, 'id' | 'kind' | 'text'>;
type RawScored = StatementHit & { retrieval?: 'keyword' } & ({ score: number } | { matched_via: 'id' });
type RawGrep = StatementHit & { matched_via: NonNullable<FindRow['via']> };

export const FIND_SIZE = 80;
export const statementFilters = (signal: AbortSignal) =>
  getJSON<{ kinds: Record<string, number>; systems: { id: string | null; name: string | null }[] }>('/api/statement-filters', signal);

export async function findStatements(mode: FindMode, q: string, page: number, kind: string, system: string, signal: AbortSignal) {
  const criteria = { query: q, kind: kind || null, system: system || null };
  if (mode === 'grep') {
    const res = await postJSON<{ statements: RawGrep[]; total: number }>('/grep-statements',
      { ...criteria, limit: FIND_SIZE, offset: (page - 1) * FIND_SIZE }, signal);
    const needle = q.toLowerCase();
    const rows = res.statements.map((s): FindRow => {
      const hay = s.text.toLowerCase();
      let n = 0;
      for (let i = hay.indexOf(needle); i !== -1; i = hay.indexOf(needle, i + needle.length)) n++;
      return { id: s.id, kind: s.kind, text: s.text, score: null, via: s.matched_via, occurrences: n };
    });
    return { rows, total: res.total };
  }
  const body = mode === 'survey' ? { ...criteria, limit: 6, decompose: true } : { ...criteria, limit: 14 };
  const list = await postJSON<RawScored[]>('/search-statements', body, signal);
  const rows = list
    .map((s): FindRow => ({
      id: s.id, kind: s.kind, text: s.text, occurrences: 0, retrieval: s.retrieval,
      ...('score' in s ? { score: s.score, via: null } : { score: null, via: s.matched_via }),
    }))
    .sort((a, b) => (b.score ?? Infinity) - (a.score ?? Infinity));
  return { rows, total: rows.length };
}

export async function searchEntities(query: string, signal?: AbortSignal, literal = false): Promise<EntityHit[]> {
  const res = await postJSON<{ entities: EntityHit[] }>('/search-entities', { query, k: literal ? 8 : 6, literal }, signal);
  return res.entities;
}

/* -------------------------- statement edits --------------------------- */
// replace_text writes live for writers and admins and stages a draft op for
// drafters and for anyone proposing; `force` retries past a phrasing-catalog
// rejection.
export type EditResult =
  | { status: 'saved'; pending: boolean }
  | { status: 'staged'; draftId: string }
  | { status: 'rejected'; violations: unknown[] };

interface RawReplaceText { embedding_pending?: boolean; rejected?: boolean; violations?: unknown[]; draft_id?: string; queued?: boolean }
export async function editStatement(id: string, text: string, expectedText: string, force: boolean): Promise<EditResult> {
  const raw = await postJSON<RawReplaceText | null>('/replace-text', { id, text, expected_text: expectedText, allow_phrasing_violations: force });
  if (raw?.rejected) return { status: 'rejected', violations: raw.violations || [] };
  if (raw?.draft_id && raw.queued) return { status: 'staged', draftId: raw.draft_id };
  return { status: 'saved', pending: !!raw?.embedding_pending };
}

// A statement's system is set or cleared (null) through patch_statement; a
// drafter's change is staged in their draft instead.
export async function setStatementSystem(id: string, system: string | null): Promise<{ status: 'saved' } | { status: 'staged'; draftId: string }> {
  const raw = await postJSON<RawReplaceText | null>('/patch-statement', { id, system });
  if (raw?.draft_id && raw.queued) return { status: 'staged', draftId: raw.draft_id };
  return { status: 'saved' };
}

/* -------------------------------- write ------------------------------- */
// Creating an entity or attaching an alias enqueues a mention rescan, so
// statements containing the new name pick up the mention on the next drain.
// A drafted write answers with its draft receipt instead.
type Written = { draft_id?: string; queued?: string } | null;
export const upsertEntity = (name: string, description: string) => postJSON<Written>('/upsert-entity', { name, description });
export const upsertName = (text: string, entityId: string) => postJSON<Written>('/upsert-name', { text, entity_id: entityId });

// Alias suggestions land in their own, already-submitted draft, so one ingest
// can produce two drafts.
export type IngestResult =
  | { outcome: 'draft_created'; draft_id: string; alias_draft_id?: string | null; submitted_for_review?: boolean; ops?: unknown[] }
  | { outcome: 'nothing_to_ingest'; reason?: string }
  | { outcome: 'waiting_for_agent'; agent_task: string; message: string };

/* ---------------------------- review mode ----------------------------- */
// Whether drafts from ingest go straight to the AI reviewer, and
// whether an accepted review applies without a person.
export type ReviewMode = 'off' | 'review-only' | 'auto-apply';
export interface ReviewSettings { mode: ReviewMode; can_review: boolean; provider: Provider; model: string; external_agent: boolean }
export const getReviewSettings = (signal: AbortSignal) => getJSON<ReviewSettings>('/api/draft-review/settings', signal);

/* ---------------------------- knowledge gaps --------------------------- */
export type GapStatus = 'open' | 'resolved' | 'dismissed';
export type GapAction = 'resolve' | 'dismiss' | 'reopen';
export interface KnowledgeGap {
  id: string; text: string; status: GapStatus;
  created_at: string; created_by: string | null;
  resolved_at: string | null; resolved_by: string | null;
  dismissed_at: string | null; dismissed_by: string | null;
  // Why a person or agent closed it.
  closing_reason: string | null;
  // What the report came from, when the reporter named it.
  draft_id: string | null; statement_id: string | null; document_id: string | null;
}
export const GAP_REPORTED = 'mycelium:gap-reported';
export const knowledgeGaps = {
  list: (status: GapStatus | 'all', query: string, page: number, id: string | undefined, signal: AbortSignal) => {
    const params = new URLSearchParams(id ? { gap_id: id } : { status, query, page: String(page) });
    return getJSON<{ gaps: KnowledgeGap[]; can_write: boolean; counts: Partial<Record<GapStatus | 'all', number>> }>('/api/knowledge-gaps?' + params, signal);
  },
  update: (gap: KnowledgeGap, action: GapAction, reason: string) =>
    patchJSON<{ gap: KnowledgeGap }>('/api/knowledge-gaps/' + enc(gap.id), { action, reason, expected_status: gap.status }).then(r => r.gap),
  propose: async (gap: KnowledgeGap, text: string, kind: string, original?: string) => {
    const { draft_id } = await postJSON<{ draft_id: string }>('/open-draft', { title: 'Correction for gap ' + gap.id });
    if (!draft_id) throw new Error('Could not open a proposal.');
    const result = gap.statement_id
      ? await postJSON<Written>('/replace-text', { draft_id, id: gap.statement_id, text, expected_text: original })
      : await postJSON<Written>('/upsert-statement', { draft_id, text, kind, links: [] });
    if (!result?.queued) throw new Error('Check the draft before trying again.');
    return draft_id;
  },
  report: async (text: string, statement_id?: string) => {
    const report = await postJSON<{ gap_id: string }>('/report-knowledge-gap', { text, statement_id });
    window.dispatchEvent(new Event(GAP_REPORTED));
    return report;
  },
};

/* -------------------------- names workspace -------------------------- */
export type NameActionKind = 'add' | 'correct' | 'prefer' | 'move' | 'split' | 'merge' | 'remove';
export type NameAction =
  | { kind: 'add'; entity_id: string; text: string }
  | { kind: 'correct'; entity_id: string; name_id: string; text: string }
  | { kind: 'prefer'; entity_id: string; name_id: string }
  | { kind: 'move'; entity_id: string; name_id: string; target_entity_id: string }
  | { kind: 'split'; entity_id: string; name_ids: string[]; preferred_name_id: string; description: string }
  | { kind: 'merge'; entity_id: string; target_entity_id: string; preferred_name_id: string; description: string }
  | { kind: 'remove'; entity_id: string; name_id: string };

export interface WorkspaceName { id: string; text: string; generated_from_name_id: string | null }
export interface WorkspaceConcept {
  id: string; description: string; preferred_name_id: string | null;
  label: string; names: WorkspaceName[];
}
export interface NamesCatalogue {
  revision: string; entities: WorkspaceConcept[]; can_write: boolean; allowed_actions: NameActionKind[];
}
export interface NamesExample { id: string; kind: string; text: string }
export interface NamesRelationship { source: string; target: string; link_type: string }
export interface NamesHistory {
  at: string; actor: string | null; op: string; target_id: string;
  before_json: string | null; after_json: string | null; context_json: string | null;
}
export interface NamesDetail {
  revision: string; entity: WorkspaceConcept; examples: NamesExample[]; example_count: number;
  relationships: NamesRelationship[]; history: NamesHistory[]; history_available: boolean;
}
export interface NamesPreview {
  revision: string; action: NameAction; summary: string; names: WorkspaceName[];
  examples: NamesExample[]; example_count: number;
  relationships_before: NamesRelationship[]; relationships_after: NamesRelationship[]; warnings: string[];
}
export interface NamesApplied { entity_id: string; revision: string; documents_unanchored: number }
export interface MentionCandidate {
  statement_id: string; text: string; kind: string;
  names: { name_id: string; text: string }[];
  match: 'derived' | 'approved' | 'possible';
}
export interface MentionCandidatePage {
  matches: MentionCandidate[]; next_after: number; has_more: boolean; scanned: number;
}

export interface DuplicateMatch { a_name: string; b_name: string; via: 'fold' | 'same_words' | 'initials' | 'embedding'; score: number }
export interface DuplicateCandidate { a_entity_id: string; b_entity_id: string; score: number; matches: DuplicateMatch[] }
export interface DuplicatePage { candidates: DuplicateCandidate[]; total: number }
export interface DismissedDuplicate { a_entity_id: string; b_entity_id: string; dismissed_at: string; dismissed_by: string | null }

export const namesWorkspace = {
  catalogue: (signal?: AbortSignal) => getJSON<NamesCatalogue>('/api/names-workspace', signal),
  detail: (id: string, signal?: AbortSignal) => getJSON<NamesDetail>(`/api/names-workspace/${enc(id)}`, signal),
  preview: (action: NameAction) => postJSON<NamesPreview>('/api/names-workspace/preview', { action }),
  apply: (action: NameAction, expectedRevision: string) => postJSON<NamesApplied>('/api/names-workspace/apply', { action, expected_revision: expectedRevision }),
  mentionCandidates: (entityId: string, after: number, signal?: AbortSignal) =>
    getJSON<MentionCandidatePage>(`/api/mention-candidates?${new URLSearchParams({ entity_id: entityId, after: String(after), limit: '30' })}`, signal),
  duplicates: (limit: number, signal?: AbortSignal) => postJSON<DuplicatePage>('/find-entity-duplicates', { limit }, signal),
  dismissDuplicate: (a: string, b: string) => postJSON<null>('/api/names-workspace/duplicates/dismiss', { a_entity_id: a, b_entity_id: b }),
  dismissedDuplicates: (signal?: AbortSignal) => getJSON<{ dismissed: DismissedDuplicate[] }>('/api/names-workspace/duplicates/dismissed', signal),
  restoreDuplicate: (a: string, b: string) => postJSON<null>('/api/names-workspace/duplicates/restore', { a_entity_id: a, b_entity_id: b }),
};

/* ----------------------------- activity ------------------------------ */
export interface ActivityEvent {
  event_id: string | number;
  at: string;
  actor: string | null;
  op: string;
  target_kind: string;
  target_id: string;
}
export interface ActivityResponse { context: import('./data').RawDump; events: ActivityEvent[]; total: number; limit: number; offset: number }
export const getActivity = (query: URLSearchParams) => getJSON<ActivityResponse>(`/api/history?${query.toString()}`);

/* -------------------------------- Ask --------------------------------- */
export type Confidence = 'high' | 'medium' | 'low';
export interface GuideLink {
  document_id: string; title: string; locale: string | null; url: string;
  freshness: 'current' | 'out_of_date' | 'unknown'; translation_outdated: boolean;
}
export interface RawAnswered {
  outcome: 'answered';
  answer: string;
  confidence: Confidence;
  interpretation: { as_asked?: string; resolved_to?: string; reframed?: boolean; reframe_reason?: string };
  gaps: string[];
  provenance: string[];
  published_documents?: GuideLink[];
  trace?: AskTrace;
}
export interface RawClarification {
  outcome: 'needs_clarification';
  question: string;
  candidates: { interpretation?: string; would_pull?: string | string[] }[];
  known_so_far?: string | string[];
}
export interface AskTrace {
  question?: string; model?: string; op_count?: number;
  tool_calls?: { name?: string }[];
  sub_question_ledger?: { sub_question: string; status?: string }[];
  degraded?: boolean; forced_finalize?: boolean;
}
export type AskResult = RawAnswered | RawClarification;
export type AskEvent =
  | { type: 'progress'; message: string }
  | { type: 'answer_delta'; text: string }
  | { type: 'answer_reset' };

function completedAsk(raw: unknown): AskResult {
  const r = raw as Partial<Omit<RawAnswered, 'outcome'>> & Partial<Omit<RawClarification, 'outcome'>> & { outcome?: string; detail?: string } | null;
  if (!r || (r.outcome !== 'answered' && r.outcome !== 'needs_clarification')) {
    throw new Error(r?.detail || 'Ask returned no complete result.');
  }
  if (r.outcome === 'answered' && (typeof r.answer !== 'string' || !['high', 'medium', 'low'].includes(r.confidence || '')
      || !Array.isArray(r.provenance) || !Array.isArray(r.gaps) || !r.interpretation)) throw new Error('Ask returned an invalid answer.');
  if (r.outcome === 'needs_clarification' && (typeof r.question !== 'string' || !Array.isArray(r.candidates)
      || r.candidates.length < 2)) throw new Error('Ask returned an invalid clarification.');
  return r as AskResult;
}

async function readAskStream(res: Response, onEvent: (event: AskEvent) => void, signal: AbortSignal): Promise<AskResult> {
  if (!res.body) throw new Error('This browser cannot read the Ask stream.');
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (signal.aborted) throw new DOMException('Ask cancelled.', 'AbortError');
      buffer = (buffer + decoder.decode(value, { stream: !done })).replace(/\r\n/g, '\n');
      for (let boundary = buffer.indexOf('\n\n'); boundary >= 0; boundary = buffer.indexOf('\n\n')) {
        const frame = buffer.slice(0, boundary);
        buffer = buffer.slice(boundary + 2);
        const data = frame.split('\n').filter(line => line.startsWith('data:')).map(line => line.slice(5).trimStart()).join('\n');
        if (!data) continue;
        const event = JSON.parse(data) as { type?: string; result?: unknown; message?: string; text?: unknown };
        if (event.type === 'complete') return completedAsk(event.result);
        if (event.type === 'error') throw new Error(event.message || 'Ask failed.');
        if (event.type === 'cancelled') throw new DOMException('Ask cancelled.', 'AbortError');
        if (event.type === 'progress') onEvent({ type: 'progress', message: event.message || '' });
        if (event.type === 'answer_reset') onEvent({ type: 'answer_reset' });
        if (event.type === 'answer_delta') {
          if (typeof event.text !== 'string') throw new Error('Invalid Ask answer delta.');
          onEvent({ type: 'answer_delta', text: event.text });
        }
      }
      if (done) throw new Error('The connection ended before Ask completed. Any text shown is incomplete.');
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

export async function ask(question: string, signal: AbortSignal, onEvent: (event: AskEvent) => void): Promise<AskResult> {
  const res = await sessionFetch('/ask', {
    method: 'POST', credentials: 'same-origin', signal,
    headers: { accept: 'text/event-stream', 'content-type': 'application/json' },
    body: JSON.stringify({ question, verbose: true }),
  });
  if (!res.ok) {
    let detail = statusMessage(res.status);
    try { detail = detailOf(await res.json()) || detail; } catch { /* non-JSON body */ }
    throw new HttpError(detail, res.status, '/ask');
  }
  return (res.headers.get('content-type') || '').includes('text/event-stream')
    ? readAskStream(res, onEvent, signal)
    : completedAsk(await res.json());
}

/* --------------------------- knowledge health -------------------------- */
export type StatementFilter = 'isolated' | 'unmentioned' | 'unlabelled';
export type EntityFilter = 'undescribed' | 'unused';
export type HealthList = StatementFilter | EntityFilter;
export const STATEMENT_FILTERS: readonly StatementFilter[] = ['isolated', 'unmentioned', 'unlabelled'];
export const HEALTH_LISTS: readonly HealthList[] = [...STATEMENT_FILTERS, 'undescribed', 'unused'];
export const isHealthList = (value: string): value is HealthList => (HEALTH_LISTS as readonly string[]).includes(value);
export const isStatementFilter = (value: HealthList): value is StatementFilter => (STATEMENT_FILTERS as readonly string[]).includes(value);

export interface HealthCounts {
  statements: number; entities: number;
  isolated: number; unmentioned: number; undescribed: number; unused: number;
  unlabelled: number; labelling_failed: number;
  open_gaps: number; pending_drafts: number; open_drafts: number; out_of_date_documents: number; old_media: number;
}
// `max_run_tokens` is 0 when runs have no token cap.
export interface ConnectLimits { batch_size: number; max_run_tokens: number; provider: string; model: string; external_agent: boolean }
export type CurationKind = 'isolated' | 'unnamed' | 'rephrase' | 'gap' | 'question' | 'duplicate' | 'undescribed' | 'unused';
// `name` is null once the holder is no longer a known user. Outcome `looked`
// is the server's connect pass; the rest come from outside agents.
export interface CurationHolder { claimed_by: string; name: string | null; items: number; expires_at: string }
export interface CurationSummary {
  kind: CurationKind; claims: CurationHolder[]; attempted: number;
  outcomes: Partial<Record<'looked' | 'proposed' | 'no_link' | 'skipped' | 'answered' | 'resolved' | 'not_applicable', number>>;
}
export type AutomationKind = 'audience_review' | 'connect' | 'gap_follow_up' | 'draft_review' | 'curation' | 'mention' | 'embedding';
export interface AutomationStop { kind: AutomationKind; item_id: string; failures: number; reason: string; updated_at: string }
// Statements per system, most first; `main_statements` counts those of the
// knowledge base's own product.
export interface SystemCount { entity_id: string; name: string; statements: number }
export const JOB_KINDS = ['documentation', 'document_review', 'documentation_planning', 'plan_review', 'audience_labelling', 'audience_review', 'ingest', 'connect', 'alias_discovery', 'draft_review'] as const;
export type JobKind = typeof JOB_KINDS[number];
export const JOB_STATUS = {
  queued: 'Queued', running: 'Running', waiting: 'Waiting for an external agent', claimed: 'External agent working',
  in_review: 'Checking agent submission', failed: 'Failed', nothing_written: 'No document saved',
  delivery_failed: 'Publication failed', recovered: 'Recovered',
};
export const JOB_FILTERS = { active: 'Active', attention: 'Needs attention', agent: 'External agent tasks', ...JOB_STATUS };
export type JobFilter = keyof typeof JOB_FILTERS;
export const jobFilter = (value: string): value is JobFilter => Object.hasOwn(JOB_FILTERS, value);
export const jobKind = (value: string) => JOB_KINDS.find(kind => kind === value);
export interface BackgroundJob {
  id: string; kind: JobKind; created_at: string; updated_at: string; reason: string | null; agent_id: string | null;
  status: keyof typeof JOB_STATUS;
  target: 'draft' | 'run' | 'plan' | 'ingest' | 'document' | null; target_id: string | null;
}
export interface Operations {
  workers: { name: string; last_success: string | null; stopped: boolean; failure: string | null }[];
  blocked: { worker: string; reason: string }[]; quarantine: boolean;
  total: number; as_of: string; active_count: number; active: BackgroundJob[]; recent: BackgroundJob[];
}
export interface HealthView { operations: Operations | null; systems: SystemCount[]; main_statements: number; counts: HealthCounts; connect: ConnectLimits | null; connect_error: string | null; curation: CurationSummary[]; uncovered_by_profile: Record<string, number>; stopped: AutomationStop[] }
export interface HealthStatement {
  id: string; kind: string; text: string; links: number; mentions: string[];
  label_error: string | null; in_pending_draft: boolean; settled_at: string | null;
}
export interface HealthEntity { id: string; name: string | null; description: string | null }
export interface Page<T> { items: T[]; next_after: string | null }
export type ConnectResult =
  | Extract<IngestResult, { outcome: 'waiting_for_agent' }>
  | (Exclude<IngestResult, { outcome: 'waiting_for_agent' }> & { tokens: number; flagged?: string[]; gaps_filed?: string[] });

export const knowledgeHealth = {
  view: (kind: JobKind | undefined, status: JobFilter | undefined, page: number, signal: AbortSignal) => {
    const params = new URLSearchParams({ job_page: String(page) });
    if (kind) params.set('job_kind', kind);
    if (status) params.set('job_status', status);
    return getJSON<HealthView>('/api/knowledge-health?' + params, signal);
  },
  statements: (which: StatementFilter, params: { after?: string | null; limit?: number; toConnect?: boolean } = {}) => {
    const qs = new URLSearchParams({ limit: String(params.limit ?? 50) });
    if (params.after) qs.set('after', params.after);
    if (params.toConnect) qs.set('to_connect', 'true');
    return getJSON<Page<HealthStatement>>(`/api/knowledge-health/statements/${which}?${qs}`);
  },
  entities: (which: EntityFilter, after?: string | null) =>
    getJSON<Page<HealthEntity>>(`/api/knowledge-health/entities/${which}?${new URLSearchParams(after ? { after } : {})}`),
  connect: (statementIds: string[]) => postJSON<ConnectResult>('/connect-statements', { statement_ids: statementIds }),
  freeClaims: (kind: CurationKind, claimedBy: string) =>
    postJSON<{ freed: number }>('/api/knowledge-health/claims/free', { kind, claimed_by: claimedBy }),
  retryStopped: (kind: AutomationKind, itemId: string) =>
    postJSON<{ retried: boolean }>('/api/knowledge-health/stopped/retry', { kind, item_id: itemId }),
};
