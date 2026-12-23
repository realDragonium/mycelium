import { useEffect, useRef, useState, type FormEvent } from 'react';
import { enc, errorMessage, getJSON, HttpError, postJSON, putJSON, uploadRaw } from './api';
import { Card, formatDate, LoadError, Loading, Notice, useMe } from './lib';
import { useUnsavedChanges } from './router';
import { dataOf, useAsync, useOnSettingsSaved } from './use-async';

const API = '/api/documentation/deployments';
const MAX_ZIP = 32 * 1024 * 1024;
const PROVIDERS = { aws: 'AWS S3', s3: 'S3-compatible storage' };
const FORMATS = { astro: 'Astro', native: 'Mycelium website', bundle: 'Built website ZIP' };
interface Website {
  website: string; profile: string; renderer: keyof typeof FORMATS; title: string;
  repository: string; ref: string; site_module: string;
}
interface Destination extends Website {
  name: string; provider: keyof typeof PROVIDERS; connection: string; bucket: string; region: string;
  prefix: string; distribution_id: string; public_url: string; selective_invalidation: boolean;
}
interface Release { digest: string; files: number; bytes: number; commit: string }
interface Receipt extends Release {
  published_at: string; published_by: string; public_url: string; uploaded: number | null; upload_bytes: number | null;
}
interface GuideChange { title: string; locale: string; url: string; previous_url: string }
interface GuideChanges {
  new: GuideChange[]; changed: GuideChange[]; removed: GuideChange[]; same_text: number; other_pages: string[]; missing: string[];
}
interface Plan extends Release {
  added: number; changed: number; removed: number; additions: string[]; updates: string[]; removals: string[]; pages: string[];
  upload_bytes: number; full: boolean; cache_paths: string[]; incomplete: boolean; needs_publish: boolean;
  retained: Record<string, string>; unplaced?: string[]; guides?: GuideChanges | null;
}
type JobKind = 'build' | 'publish';
interface JobStatus {
  id: string; stage: string; error: string; timeout_seconds: number;
  started_at: string; stage_started_at: string; reported_at?: string;
}
interface Build extends JobStatus { plan: Plan | null }
interface Publication extends JobStatus {
  receipt: Receipt | null; uploaded: number; upload_files: number; transferred_bytes: number; upload_bytes: number;
  last_progress_at?: string;
}
interface JobRef { kind: JobKind; id: string; ready?: boolean }
interface SavedJob extends JobRef { name: string; revision: number }
interface JobUpdate { status: Build | Publication; received: number }
interface Review { plan: Plan; buildId?: string }
interface Settings {
  revision: number; destinations: Destination[]; connections: { name: string; provider: Destination['provider'] }[];
  profiles: string[]; receipts: Record<string, Receipt>; astro_enabled: boolean; incomplete?: string[];
}
const load = (signal: AbortSignal) => getJSON<Settings>(API, signal);
const target = (d: Destination) => d.bucket + '/' + (d.prefix ? d.prefix + '/' : '');
const size = (files: number, bytes: number) => `${files.toLocaleString()} ${files === 1 ? 'file' : 'files'} · ${bytes.toLocaleString()} bytes`;

// Older standalone destinations have no website name. Never group those together.
const siteKey = (d: Destination) => d.website ? 'site/' + d.website : 'single/' + d.name;
function sharedFields({ website, profile, renderer, title, repository, ref, site_module }: Website): Website {
  return { website, profile, renderer, title, repository, ref, site_module };
}
interface Editor { original?: Destination; addTo?: Destination; revision: number }

function operationId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('');
}

// A paused publication can continue while another destination is selected.
// Persist only the lookup details. Each GET still verifies ownership.
function savedJobs(key: string): SavedJob[] {
  try {
    const saved = JSON.parse(sessionStorage.getItem(key) || '[]');
    if (Array.isArray(saved)) return saved.filter(job =>
      (job?.kind === 'build' || job?.kind === 'publish') && typeof job.id === 'string'
      && /^[0-9a-f]{32}$/.test(job.id) && typeof job.name === 'string' && Number.isInteger(job.revision));
  } catch { /* Storage is optional. The active screen can still resume. */ }
  return [];
}

export function SiteDeployments() {
  const jobsKey = 'mycelium:site-jobs:' + useMe()?.id;
  const [saved, setSaved] = useState(() => savedJobs(jobsKey));
  const { state, reload, update } = useAsync(load);
  useOnSettingsSaved(reload);
  const data = dataOf(state);
  const [selected, setSelected] = useState('');
  const [editor, setEditor] = useState<Editor | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const resumable = saved.filter(job => job.revision === data?.revision && data.destinations.some(d => d.name === job.name));
  const current = data?.destinations.find(d => d.name === selected)
    ?? data?.destinations.find(d => d.name === resumable[0]?.name) ?? data?.destinations[0];
  const websites = new Map<string, Destination[]>();
  for (const d of data?.destinations ?? []) {
    const key = siteKey(d);
    if (!websites.has(key)) websites.set(key, []);
    websites.get(key)!.push(d);
  }
  const destinations = current ? websites.get(siteKey(current))! : [];
  const disabled = busy || state.status !== 'ready';
  const open = (draft: Editor) => { setError(''); setEditor(draft); };
  const select = (name: string) => { setError(''); setSelected(name); };
  const storeJobs = (next: SavedJob[]) => {
    setSaved(next);
    try {
      if (next.length) sessionStorage.setItem(jobsKey, JSON.stringify(next));
      else sessionStorage.removeItem(jobsKey);
    } catch { /* A restricted browser can still keep the ID in memory. */ }
  };
  const remember = (job: JobRef | null) => {
    if (!current || !data) return;
    setSelected(current.name);
    const next = resumable.filter(prior => prior.name !== current.name && !(job?.ready && prior.kind === 'build'));
    if (job) next.unshift({ ...job, name: current.name, revision: data.revision });
    storeJobs(next);
  };

  const save = async (replaced?: Destination, next?: Destination) => {
    if (!data || disabled) return;
    if (!next && !window.confirm(`Remove ${replaced?.name} from Mycelium? Uploaded files will stay in the bucket.`)) return;
    const group = editor?.addTo ?? replaced;
    const updated = data.destinations.flatMap(d => {
      if (d.name === replaced?.name) return next ? [next] : [];
      if (next && group && siteKey(group) === siteKey(d)) return [{ ...d, ...sharedFields(next) }];
      return [d];
    });
    if (!replaced && next) updated.push(next);
    setBusy(true); setError('');
    try {
      const result = await putJSON<Settings>(API, { destinations: updated, revision: editor?.revision ?? data.revision });
      storeJobs([]);
      update(() => result);
      select(next?.name ?? destinations.find(d => d.name !== replaced?.name)?.name ?? ''); setEditor(null);
    } catch (e) { setError(errorMessage(e)); }
    finally { setBusy(false); }
  };

  return (
    <Card title="Website deployments" actions={data && !editor &&
      <button className="btn sm" disabled={disabled} onClick={() => open({ revision: data.revision })}>Add website</button>}>
      <p className="muted">Choose a website and one destination. Review the build before publishing to that destination.</p>
      {state.status === 'loading' && !data && <Loading what="website destinations" />}
      {state.status === 'error' && <LoadError error={state.error} what="website destinations" onRetry={reload} />}
      {data && (editor ? (
        <DestinationEditor original={editor.original} addTo={editor.addTo} data={data} busy={disabled}
          onCancel={() => { setError(''); setEditor(null); }} onSave={next => void save(editor.original, next)} />
      ) : <>
        {!current && <p className="hint">No website destinations yet. Add a website with one destination. You can add more later.</p>}
        {current && <>
          <div className="field-grid">
            <label className="field"><span>Website</span>
              <select className="input" disabled={disabled} value={siteKey(current)}
                onChange={e => select(websites.get(e.target.value)![0].name)}>
                {[...websites].map(([key, group]) => <option key={key} value={key}>{group[0].website || group[0].name} ({group.length})</option>)}
              </select>
            </label>
            <label className="field"><span>Destination</span>
              <select className="input" aria-label="Website destination" disabled={disabled} value={current.name}
                onChange={e => select(e.target.value)}>
                {destinations.map(d => <option key={d.name}>{d.name}</option>)}
              </select>
            </label>
          </div>
          <div className="row gap-sm wrap">
            <button className="btn sm" disabled={disabled} onClick={() => open({ addTo: current, revision: data.revision })}>Add destination to website</button>
            <button className="btn ghost sm" disabled={disabled} onClick={() => open({ original: current, revision: data.revision })}>Edit destination</button>
            <button className="btn ghost sm" disabled={disabled} onClick={() => void save(current)}>Remove destination</button>
          </div>
          <PublishSite key={data.revision + '/' + current.name} destination={current} revision={data.revision} astroEnabled={data.astro_enabled}
            resume={resumable.find(job => job.name === current.name)} remember={remember}
            incomplete={data.incomplete?.includes(current.name)}
            receipt={Object.hasOwn(data.receipts, current.name) ? data.receipts[current.name] : undefined} disabled={disabled} setBusy={setBusy}
            onUpload={() => {
              update(s => ({ ...s, incomplete: s.incomplete?.filter(name => name !== current.name) }));
              // A newer upload can supersede the receipt for a resumed job.
              reload();
            }} />
        </>}
        <button className="btn ghost xs" disabled={disabled} onClick={() => { setError(''); reload(); }}>Refresh destinations</button>
      </>)}
      {error && <Notice tone="error">{error}</Notice>}
    </Card>
  );
}

function AstroSetup() {
  return <Notice tone="warn"><span>Astro builds are disabled. The server needs Docker, an image configured with <code>MYCELIUM_ASTRO_IMAGE</code> and access to the GitHub repository. You can save the settings now.</span></Notice>;
}

function DestinationEditor({ original, addTo, data, busy, onCancel, onSave }: {
  original?: Destination; addTo?: Destination; data: Settings; busy: boolean; onCancel: () => void; onSave: (destination: Destination) => void;
}) {
  const [initial] = useState<Destination>(() => original ?? {
    name: '', provider: 'aws', connection: data.connections.find(c => c.provider === 'aws')?.name ?? '',
    bucket: '', region: '', prefix: '', distribution_id: '', public_url: '', selective_invalidation: false,
    ...(addTo ? sharedFields(addTo) : { profile: '', renderer: data.astro_enabled ? 'astro' : 'native', title: '', repository: '', ref: '', site_module: '' }),
    website: addTo?.website || addTo?.name || '',
  });
  const [draft, setDraft] = useState(initial);
  useUnsavedChanges(JSON.stringify(draft) !== JSON.stringify(initial));
  const connections = data.connections.filter(c => c.provider === draft.provider);
  const change = (patch: Partial<Destination>) => setDraft(d => ({ ...d, ...patch }));
  const astro = draft.renderer === 'astro';
  const canSelectPaths = draft.provider === 'aws' && !!draft.distribution_id.trim() && !draft.prefix.trim()
    && URL.canParse(draft.public_url) && new URL(draft.public_url).pathname === '/';
  const siteName = draft.website.trim();
  const standalone = !!original && !original.website;
  const linked = addTo ?? original;
  const siblings = linked ? data.destinations.filter(d => d.name !== original?.name && siteKey(d) === siteKey(linked)) : [];
  const duplicateSite = !!siteName && data.destinations.some(d =>
    d.website.toLowerCase() === siteName.toLowerCase() && (!linked || siteKey(d) !== siteKey(linked)));
  const submit = (event: FormEvent) => {
    event.preventDefault();
    onSave({ ...draft, website: siteName, name: draft.name.trim(), public_url: draft.public_url.trim(),
      selective_invalidation: canSelectPaths && draft.selective_invalidation,
      repository: astro ? draft.repository.trim() : '', ref: astro ? draft.ref.trim() || 'main' : '',
      site_module: astro ? draft.site_module.trim() : '', title: draft.renderer === 'native' ? draft.title.trim() : '',
      bucket: draft.bucket.trim(), prefix: draft.prefix.trim(), region: draft.region.trim(), distribution_id: draft.distribution_id.trim() });
  };
  const duplicate = data.destinations.some(d => d.name.toLowerCase() === draft.name.trim().toLowerCase() && d.name !== original?.name);
  const invalidURL = !!draft.public_url && (!/^https:\/\/[^/@?#\s\\]+(?:\/[^?#\s\\]*)?$/i.test(draft.public_url)
    || !URL.canParse(draft.public_url) || new URL(draft.public_url).port === '0');
  const invalidPrefix = !!draft.prefix && draft.prefix.split('/').some(part => !/^[a-zA-Z0-9_-][a-zA-Z0-9_.-]*$/.test(part) || part.endsWith('.'));

  return (
    <form onSubmit={submit}>
      <fieldset disabled={busy}>
        <h3 className="section-label">Website</h3>
        {addTo && <p className="muted small">This destination will share the website’s writing profile and build settings. Choose its public address and storage below.</p>}
        {original && siblings.length > 0 && <Notice><span>Changes to the website name, writing profile and build settings also apply to {siblings.map(d => d.name).join(', ')}. Each destination keeps its own address and storage.</span></Notice>}
        <div className="field-grid">
          <label className="field"><span>Website name</span>
            <input className="input" required={!standalone} maxLength={100} readOnly={!!addTo?.website} placeholder={standalone ? 'Use destination name' : 'Help center'}
              value={draft.website} onChange={e => change({ website: e.target.value })} />
            {duplicateSite && <span className="form-error">This website already exists. Select it and choose Add destination to website.</span>}
          </label>
          <label className="field"><span>Writing profile</span>
            <select className="input" required disabled={!!addTo} value={draft.profile} onChange={e => change({ profile: e.target.value })}>
              <option value="">Choose an external profile</option>
              {data.profiles.map(p => <option key={p}>{p}</option>)}
            </select>
            <span className="hint">Direct uploads require an external audience. Profiles restricted to GitHub destinations are excluded.</span>
          </label>
          <label className="field"><span>Site format</span>
            <select className="input" disabled={!!addTo} value={draft.renderer} onChange={e => change({ renderer: e.target.value as Destination['renderer'] })}>
              {Object.entries(FORMATS).map(([id, label]) => <option value={id} key={id}>{label}</option>)}
            </select>
          </label>
          {draft.renderer === 'native' && <label className="field"><span>Site title (optional)</span><input className="input" readOnly={!!addTo} maxLength={200} placeholder="Use profile name" value={draft.title} onChange={e => change({ title: e.target.value })} /></label>}
        </div>
        {astro ? <>
          {!data.astro_enabled && <AstroSetup />}
          <div className="field-grid">
            <label className="field"><span>GitHub repository</span>
              <input className="input" required readOnly={!!addTo} maxLength={200} placeholder="owner/repository" value={draft.repository}
                pattern="[A-Za-z0-9\-]+/[A-Za-z0-9_.\-]+" title="Use owner/repository without a URL or .git suffix." onChange={e => change({ repository: e.target.value })} />
            </label>
            <label className="field"><span>Branch, tag or commit</span>
              <input className="input" readOnly={!!addTo} maxLength={200} placeholder="main" value={draft.ref} onChange={e => change({ ref: e.target.value })} />
            </label>
            <label className="field"><span>Site URL module (optional)</span>
              <input className="input" readOnly={!!addTo} maxLength={200} placeholder="src/site.ts" value={draft.site_module}
                pattern="src/(?:[A-Za-z0-9_\-]+/)*[A-Za-z0-9_\-]+\.ts" title="Use a TypeScript module under src/." onChange={e => change({ site_module: e.target.value })} />
            </label>
          </div>
          <p className="muted small">Mycelium builds the selected project with its own theme, components, styles and pages. Connect a trusted repository with <code>bun.lock</code> under Documentation delivery.</p>
          <p className="hint">Mycelium checks the document revisions in <code>sources/</code> and loads approved media into <code>src/assets/</code>. Templates can read reviewed text from <code>.mycelium/documents.json</code>. Existing MDX pages stay intact.</p>
          <p className="hint">Read <code>SITE_URL</code> in your build, or specify a module above. Mycelium replaces that module in the build with a named <code>site</code> export for this destination’s public URL.</p>
        </> : <p className="muted small">{draft.renderer === 'native'
          ? 'Mycelium publishes the whole profile with its own layout and page paths.'
          : 'Build your site on a trusted machine and package it with scripts/package_docs_site.py. Review all static files, including unpinned images, before choosing that ZIP.'}</p>}
        <h3 className="section-label">Destination</h3>
        <div className="field-grid">
          <label className="field"><span>Destination name</span><input className="input" required maxLength={100} value={draft.name} onChange={e => change({ name: e.target.value })} />
            {duplicate && <span className="form-error">This name is already in use.</span>}
          </label>
          <label className="field"><span>Public URL</span><input className="input" type="url" required maxLength={2000} placeholder="https://docs.example.com/" value={draft.public_url} onChange={e => change({ public_url: e.target.value })} />
            {invalidURL && <span className="form-error">Use an HTTPS address without credentials, a query or a fragment.</span>}
          </label>
        </div>
        <div className="field-grid">
          <label className="field"><span>Storage provider</span>
            <select className="input" value={draft.provider} onChange={e => {
              const provider = e.target.value as Destination['provider'];
              change({ provider, connection: data.connections.find(c => c.provider === provider)?.name ?? '', distribution_id: '' });
            }}>
              <option value="aws">{PROVIDERS.aws}</option><option value="s3">{PROVIDERS.s3}</option>
            </select>
          </label>
          <label className="field"><span>Storage connection</span>
            <select className="input" required value={draft.connection} onChange={e => change({ connection: e.target.value })}>
              <option value="">Choose a connection</option>
              {connections.map(c => <option key={c.name}>{c.name}</option>)}
            </select>
            {!connections.length && <span className="hint">Ask your server administrator to configure a connection for this provider.</span>}
          </label>
        </div>
        <div className="field-grid">
          <label className="field"><span>Bucket</span><input className="input" required minLength={3} maxLength={63} pattern="(?!.*\.\.)[a-z0-9][a-z0-9.\-]+[a-z0-9]" title="Use a bucket name with lowercase letters, digits, dots and hyphens." value={draft.bucket} onChange={e => change({ bucket: e.target.value })} /></label>
          <label className="field"><span>Region</span><input className="input" required maxLength={63} pattern="[a-z0-9][a-z0-9\-]*" title="Use lowercase letters, digits and hyphens." value={draft.region} onChange={e => change({ region: e.target.value })} /></label>
          <label className="field"><span>Path prefix (optional)</span><input className="input" maxLength={500} placeholder="Bucket root" value={draft.prefix} onChange={e => change({ prefix: e.target.value })} />
            {invalidPrefix && <span className="form-error">Use a relative path such as help/en with no trailing slash.</span>}
          </label>
          {draft.provider === 'aws' && <label className="field"><span>CloudFront distribution ID (optional)</span><input className="input" maxLength={64} pattern="[A-Z0-9]+" title="Use uppercase letters and digits." value={draft.distribution_id} onChange={e => change({ distribution_id: e.target.value })} /></label>}
        </div>
        {canSelectPaths && <>
          <label className="check small"><input type="checkbox" checked={draft.selective_invalidation}
            onChange={e => change({ selective_invalidation: e.target.checked })} />Refresh changed CloudFront paths only when possible</label>
          <p className="hint">Use for direct paths and directory indexes such as /help/ → /help/index.html. Leave off for custom rewrites or query string caching.</p>
        </>}
        <div className="row gap-sm wrap">
          <button type="submit" className="btn primary sm" disabled={invalidURL || invalidPrefix || duplicate || duplicateSite || (!siteName && !standalone) || !draft.name.trim() || !data.profiles.includes(draft.profile) || !connections.some(c => c.name === draft.connection)}>Save destination</button>
          <button type="button" className="btn ghost sm" onClick={onCancel}>Cancel</button>
        </div>
      </fieldset>
    </form>
  );
}

const REQUEST_SECONDS = 15;
const ZIP_REQUEST_SECONDS = 120;
const STALE_MS = 5000;
const PUBLISH_RECOVERY = 'Some changes may already be live. Refresh destinations, check Last uploaded and review the site again before retrying.';
function uploadCounts(status: Publication) {
  if (!status.upload_files && !status.upload_bytes) return '';
  return `Uploaded ${status.uploaded.toLocaleString()} of ${status.upload_files.toLocaleString()} files`
    + ` · ${status.transferred_bytes.toLocaleString()} of ${status.upload_bytes.toLocaleString()} bytes`;
}

function duration(seconds: number) {
  if (!Number.isFinite(seconds)) return '—';
  return seconds >= 60 ? `${Math.floor(seconds / 60)}m ${seconds % 60}s` : `${seconds}s`;
}
const elapsed = (now: number, start: number) => Math.max(0, Math.floor((now - start) / 1000));

function JobProgress({ kind, update, waiting, pause, known, sendingZip, ready, stop }: {
  kind: JobKind; update: JobUpdate | null; waiting: boolean; pause: string; known: boolean;
  sendingZip: boolean; ready?: boolean; stop: () => void;
}) {
  const [since] = useState(Date.now);
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  const stale = waiting && !sendingZip && now - Math.max(update?.received ?? 0, since) >= STALE_MS;
  const live = waiting && !stale && update && update.received >= since;
  const status = update?.status;
  const transfer = status && 'receipt' in status ? status : null;
  const counts = transfer && uploadCounts(transfer);
  const publishing = kind === 'publish';
  const label = publishing ? 'publication' : 'build';
  const starting = sendingZip ? 'Sending ZIP to Mycelium…' : publishing ? 'Requesting publication…' : 'Requesting Astro build…';
  // Measure server durations on the server clock. Only advance them locally
  // between fresh responses, then freeze them if we lose contact.
  const reported = Date.parse(status?.reported_at ?? '');
  const at = (Number.isFinite(reported) ? reported : update?.received ?? now)
    + (live ? Math.max(0, now - update.received) : 0);
  const stageSeconds = status ? elapsed(at, Date.parse(status.stage_started_at)) : 0;
  const idleSeconds = transfer?.last_progress_at ? elapsed(at, Date.parse(transfer.last_progress_at)) : stageSeconds;
  return (
    <section aria-label={publishing ? 'Website publishing status' : 'Astro build status'}>
      <div className="row gap-sm wrap">
        <strong className="grow" role="status">{status
          ? <>{!live && 'Last reported stage · '}<span>{status.stage}</span></>
          : waiting ? known ? `Checking ${label} status…` : starting : `Previous ${label} in this tab`}</strong>
        {waiting && known && <button className="btn ghost sm" onClick={stop}>Stop waiting</button>}
      </div>
      {transfer && counts && <div className="small">
        {counts}
        {transfer.upload_bytes > 0 && <progress aria-label="Bytes uploaded" style={{ width: '100%' }}
          value={transfer.transferred_bytes} max={transfer.upload_bytes} />}
      </div>}
      {status && update && <p className="small">
        {live ? publishing ? 'Publishing' : 'Build' : 'At last update'} · {duration(elapsed(at, Date.parse(status.started_at)))} total
        {' · '}{duration(stageSeconds)} in this stage
        {status.timeout_seconds > 0 && <> · Stage limit {duration(status.timeout_seconds)}</>}
        <br /><span className="muted">Last server response {duration(elapsed(now, update.received))} ago</span>
      </p>}
      {!update && waiting && <p className="small muted">Waiting for the server · {duration(elapsed(now, since))} elapsed · {sendingZip ? ZIP_REQUEST_SECONDS : REQUEST_SECONDS}s request limit</p>}
      {stale && <Notice tone="warn">The server is slow to respond. The current {label} status is unknown.</Notice>}
      {live && status && status.timeout_seconds > 0 && stageSeconds >= status.timeout_seconds &&
        <Notice tone="warn">This stage has reached its time limit. Waiting for the server to report the outcome.</Notice>}
      {live && status && !status.timeout_seconds && idleSeconds >= 60 &&
        <Notice tone="warn">Mycelium is responding, but there’s been no new progress for {duration(idleSeconds)}. A large file can take a while.</Notice>}
      {!waiting && ready && !pause && <Notice>This build was ready for review. Check whether the preview is still available.</Notice>}
      {!waiting && (!ready || pause) && <Notice tone={pause ? 'warn' : 'info'}><span>{pause || 'Status checks are paused.'} {publishing
        ? 'Publishing may continue on the server. Resume checks to see the result without sending another publish request.'
        : 'The build may still be running. Resume checks to see the result without starting another build.'}</span></Notice>}
    </section>
  );
}

function SitePreview({ buildId, pages }: { buildId: string; pages: string[] }) {
  const [page, setPage] = useState(pages.includes('index.html') ? 'index.html' : pages[0]);
  const base = API + '/build/' + enc(buildId);
  return (
    <section aria-label="Review website">
      <div className="row gap-sm wrap">
        <h3 className="grow">Static preview</h3>
        <a className="btn sm" href={base + '/download'} download>Download site ZIP</a>
      </div>
      <p className="muted small">Choose a page below. Scripts are disabled. The preview and ZIP expire after 30 minutes or when another build starts.</p>
      {page && <>
        <label className="field"><span>Preview page</span>
          <select className="input" value={page} onChange={e => setPage(e.target.value)}>
            {pages.map(path => <option key={path}>{path}</option>)}
          </select>
        </label>
        <iframe key={page} title="Website preview" sandbox="" referrerPolicy="no-referrer"
          src={base + '/preview?path=' + enc(page)}
          style={{ width: '100%', height: 'min(60vh, 500px)', border: '1px solid var(--line)', borderRadius: 'var(--r-md)' }} />
      </>}
    </section>
  );
}

const LONG_LIST = { maxHeight: '15rem', overflow: 'auto', overflowWrap: 'anywhere' } as const;

function DocumentChanges({ guides }: { guides: GuideChanges }) {
  const { same_text: same, other_pages: pages, missing } = guides;
  const groups = ([['New', guides.new], ['Changed', guides.changed], ['Removed', guides.removed]] as const)
    .filter(([, items]) => items.length > 0);
  return <>
    <p><strong>{groups.map(([label, items]) => `${items.length} ${label.toLowerCase()}`).join(' · ') || 'No new, changed or removed documents'}</strong></p>
    {groups.map(([label, items]) => <details key={label} className="small" open={items.length <= 20}>
      <summary>{label} ({items.length})</summary>
      <ul style={LONG_LIST}>{items.map(item => <li key={item.url + item.locale}>
        {item.title} <span className="muted">({item.locale})</span><br /><code>{item.url}</code>
        {item.previous_url && <><br />Moved from <code>{item.previous_url}</code></>}
      </li>)}</ul>
    </details>)}
    {same > 0 && <p className="small">{same} more {same === 1 ? 'document has' : 'documents have'} the same text. Only the page around it changed, such as the menu, design or a caption.</p>}
    {!!pages.length && <details className="small"><summary>Other website pages that change ({pages.length})</summary>
      <ul style={LONG_LIST}>{pages.map(path => <li key={path}><code>{path}</code></li>)}</ul></details>}
    {!!missing.length && <Notice tone="warn">No page in the right language was found for: {missing.join(', ')}. Their live addresses will not be saved.</Notice>}
    <p className="hint">Publishing also saves each document’s live address.</p>
  </>;
}

function TransferSummary({ plan, destination }: { plan: Plan; destination: Destination }) {
  const uploads = plan.added + plan.changed;
  const retained = Object.entries(plan.retained);
  return <>
    {plan.incomplete && <Notice tone="warn">The previous publish did not finish. This plan includes the remaining work.</Notice>}
    {plan.guides && <DocumentChanges guides={plan.guides} />}
    <p><strong>{plan.guides && 'Files: '}{plan.added} added · {plan.changed} updated · {plan.removed} removed</strong><br />
      {plan.needs_publish && <>
        {plan.full ? 'Full upload' : 'Upload'} {size(uploads, plan.upload_bytes)} · {plan.files - uploads} reused<br />
      </>}
      <span className="small">Complete site · {size(plan.files, plan.bytes)} · {destination.name} · <code>{target(destination)}</code>
        {plan.commit && <><br />Commit <code>{plan.commit}</code></>}</span></p>
    {!plan.needs_publish && <Notice tone="success">This build matches the last upload. No files or caches need updating.</Notice>}
    <p className="hint">Mycelium compares its upload records. It cannot detect changes made directly in the bucket.</p>
    {([['Files to add', plan.additions], ['Files to update', plan.updates], ['Files to remove', plan.removals],
      [plan.cache_paths.includes('/*') ? 'Refresh all CloudFront paths' : 'CloudFront paths to refresh', plan.cache_paths]] as const).map(([label, paths]) =>
      paths.length > 0 && <details key={label} className="small"><summary>{label} ({paths.length})</summary>
        <ul style={{ maxHeight: '15rem', overflow: 'auto', overflowWrap: 'anywhere' }}>{paths.map(path => <li key={path}><code>{path}</code></li>)}</ul>
      </details>)}
    {!!plan.unplaced?.length && <details className="small">
      <summary>Documents without a website page ({plan.unplaced.length})</summary>
      <p>This build leaves them out. To include one, open it under Documents and give it a page path.</p>
      <ul style={{ maxHeight: '15rem', overflow: 'auto' }}>{plan.unplaced.map((title, i) => <li key={i}>{title}</li>)}</ul>
    </details>}
    {!!retained.length && <details className="small">
      <summary>Older assets kept for cached pages ({retained.length})</summary>
      <p>These files stay at their public URLs until removed from storage. Dates show when each file left the active site.</p>
      <ul style={{ maxHeight: '15rem', overflow: 'auto', overflowWrap: 'anywhere' }}>{retained.map(([path, date]) =>
        <li key={path}><code>{path}</code> · {date ? formatDate(date) : 'This release'}</li>)}</ul>
    </details>}
  </>;
}

function PublishSite({ destination: d, revision, receipt, astroEnabled, disabled, setBusy, onUpload, resume: saved, remember, incomplete }: {
  destination: Destination; revision: number; receipt?: Receipt; astroEnabled: boolean; incomplete?: boolean;
  disabled: boolean; setBusy: (busy: boolean) => void; onUpload: () => void;
  resume?: SavedJob; remember: (job: JobRef | null) => void;
}) {
  const [file, setFile] = useState<File | null>(null);
  const [full, setFull] = useState(false);
  const chooser = useRef<HTMLInputElement>(null);
  const [review, setReview] = useState<Review | null>(null);
  const plan = review?.plan;
  const resume = saved?.id === review?.buildId ? undefined : saved;
  const closeReview = () => { if (review?.buildId) remember(null); setReview(null); };
  const [update, setUpdate] = useState<JobUpdate | null>(null);
  const [pause, setPause] = useState('');
  const polling = useRef<AbortController | null>(null);
  useEffect(() => () => polling.current?.abort(), []);
  const [pending, setPending] = useState<JobKind | 'check' | 'plan' | 'resume' | ''>('');
  const kind = pending === 'build' || pending === 'publish' ? pending : resume?.kind;
  const watching = !!kind && !!pending;
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const bundle = d.renderer === 'bundle';
  const astro = d.renderer === 'astro';
  const choose = (chosen?: File) => {
    const tooLarge = chosen && chosen.size > MAX_ZIP;
    if (chooser.current && (tooLarge || !chosen)) chooser.current.value = '';
    setFile(tooLarge ? null : chosen ?? null); setReview(null); setMessage('');
    setError(tooLarge ? 'Choose a ZIP file of 32 MiB or less.' : '');
  };

  // Store the lookup ID before sending anything. A lost response can then be
  // recovered by GET alone, even after reloading or losing the local ZIP.
  const watch = async (kind: JobKind, id: string, start?: (signal: AbortSignal) => Promise<Build | Publication>) => {
    if (start) remember({ kind, id });
    const controller = new AbortController();
    polling.current = controller;
    const windowLimit = AbortSignal.timeout(15 * 60 * 1000);
    const waiting = AbortSignal.any([controller.signal, windowLimit]);
    const publishing = kind === 'publish';
    setPause('');
    for (;;) {
      const seconds = start && publishing && bundle ? ZIP_REQUEST_SECONDS : REQUEST_SECONDS;
      const requestLimit = AbortSignal.timeout(seconds * 1000);
      const signal = AbortSignal.any([waiting, requestLimit]);
      let status: Build | Publication;
      try {
        signal.throwIfAborted();
        status = start ? await start(signal) : await getJSON<Build | Publication>(API + '/' + kind + '/' + enc(id), signal);
        if (status?.id !== id || !(publishing ? 'receipt' in status : 'plan' in status)) {
          throw new Error('The server returned an invalid status.');
        }
      } catch (e) {
        if (!start && e instanceof HttpError && e.status === 409) {
          remember(null); setUpdate(null);
          if (publishing) setFull(false);
          setError(publishing ? 'Publication status is unavailable. The request may not have arrived or its status may have expired. ' + PUBLISH_RECOVERY
            : 'This build is unavailable. It may never have started, expired or been replaced. Choose Build and review to start again.');
        } else if (!start) {
          setPause(controller.signal.aborted ? 'Stopped waiting.'
            : windowLimit.aborted ? 'Status checks paused after 15 minutes.'
            : requestLimit.aborted ? `No response from the server within ${seconds}s.`
            : errorMessage(e));
        } else if (e instanceof HttpError && e.status > 0 && e.status < 500 && e.status !== 408) {
          remember(null);
          setError(errorMessage(e));
        } else {
          const delay = requestLimit.aborted ? ` within ${seconds}s` : '';
          setPause(`The server did not confirm ${publishing ? 'publication' : 'the build'}${delay}. The request may not have arrived.`);
        }
        return;
      }
      if (status.error || ('plan' in status ? status.plan : status.receipt)) {
        setUpdate(null);
        remember(!status.error && 'plan' in status ? { kind, id, ready: true } : null);
        if (status.error) {
          setError('receipt' in status
            ? `Publishing failed. ${status.error} ${PUBLISH_RECOVERY} ${uploadCounts(status)}`.trim()
            : `Build failed. ${status.error}`);
        } else if ('plan' in status && status.plan) {
          setFull(status.plan.full);
          setReview({ buildId: status.id, plan: status.plan });
        } else if ('receipt' in status && status.receipt) {
          onUpload();
          setFull(false);
          setMessage(plan?.guides ? 'Publishing complete. The live addresses are saved.'
            : plan ? 'Publishing complete. Verify the public pages and media before recording publication.'
            : 'Publishing complete. Check the public pages and media.');
        }
        return;
      }
      start = undefined;
      setUpdate({ status, received: Date.now() });
      await new Promise<void>(resolve => {
        const next = () => { clearTimeout(timer); waiting.removeEventListener('abort', next); resolve(); };
        const timer = setTimeout(next, 1000);
        waiting.addEventListener('abort', next);
      });
    }
  };

  const run = async (action: 'check' | 'plan' | 'publish' | 'resume') => {
    if (disabled || (resume && action !== 'resume') || (action === 'publish' && !plan?.needs_publish)
      || ((action === 'plan' || action === 'publish') && bundle && !file)) return;
    const operation = action === 'plan' && astro ? 'build' : action;
    const limit = operation === 'check' || operation === 'plan'
      ? AbortSignal.timeout((operation === 'check' ? 60 : 120) * 1000) : undefined;
    setBusy(true); setPending(operation); setError(''); setMessage('');
    if (action !== 'check' || !review?.buildId) setReview(null);
    try {
      if (action === 'resume') {
        if (resume) await watch(resume.kind, resume.id);
        return;
      }
      if (action === 'check') {
        const result = await postJSON<{ message: string }>(API + '/check', { name: d.name, revision }, limit);
        setMessage(result.message);
        return;
      }
      const id = operation === 'build' || operation === 'publish' ? operationId() : '';
      if (operation === 'build') {
        const path = API + '/build?operation_id=' + id + (full ? '&full=true' : '');
        await watch('build', id, signal => postJSON<Build>(path, { name: d.name, revision }, signal));
        return;
      }
      const query = new URLSearchParams({ name: d.name, revision: String(revision) });
      if (full) query.set('full', 'true');
      if (action === 'publish' && plan) {
        query.set('operation_id', id);
        query.set('background', 'true');
        query.set('digest', plan.digest);
        if (review?.buildId) query.set('build_id', review.buildId);
      }
      const path = `${API}/${action}?${query}`;
      const send = <T,>(signal?: AbortSignal) => bundle && file
        ? uploadRaw<T>('POST', path, file.slice(0, file.size, 'application/zip'), signal)
        : postJSON<T>(path, {}, signal);
      if (action === 'plan') setReview({ plan: await send<Plan>(limit) });
      else await watch('publish', id, send<Publication>);
    } catch (e) {
      setError(limit?.aborted
        ? (operation === 'check' ? 'Access check timed out after one minute.' : 'Review timed out after two minutes. Nothing was published.')
        : errorMessage(e));
    }
    finally { polling.current = null; setBusy(false); setPending(''); }
  };

  return (
    <section className="subcard" aria-label="Website publishing">
      <h3>{d.public_url}</h3>
      <div className="small">{PROVIDERS[d.provider]} · <code>{target(d)}</code> · {d.region} · {d.connection}</div>
      <p className="muted small">{d.profile} · {FORMATS[d.renderer]}{astro && <> · <code>{d.repository}@{d.ref}</code></>}{d.distribution_id && ' · CloudFront ' + d.distribution_id}</p>
      {astro && !astroEnabled && <AstroSetup />}
      {incomplete && !watching && <Notice tone="warn">A publish is in progress or stopped before completion. Last uploaded may be outdated. Check the publication status or review changes before publishing again.</Notice>}
      {receipt && <details className="small">
        <summary>Last uploaded {formatDate(receipt.published_at)} · {size(receipt.files, receipt.bytes)}</summary>
        <p>{receipt.public_url} · Published by {receipt.published_by}<br />
          {receipt.uploaded != null && receipt.upload_bytes != null && <>Transferred {size(receipt.uploaded, receipt.upload_bytes)}<br /></>}
          {receipt.commit && <>Commit <code>{receipt.commit}</code><br /></>}Release <code>{receipt.digest}</code></p>
      </details>}
      <fieldset disabled={disabled || !!kind} hidden={!!kind}>
        {bundle && <div className="field">
          <label className="field-label" htmlFor="website-zip">Built website ZIP</label>
          <div className="row gap-sm wrap">
            <input id="website-zip" ref={chooser} type="file" className="input grow" accept=".zip,application/zip" onChange={e => choose(e.target.files?.[0])} />
            {file && <button className="btn ghost sm" onClick={() => choose()}>Clear ZIP</button>}
          </div>
          <span className="hint">Choose the ZIP created with <code>scripts/package_docs_site.py</code> from your trusted build. Maximum size is 32 MiB.</span>
        </div>}
        {(receipt || plan?.incomplete || full) && <>
          <label className="check small"><input type="checkbox" checked={full} onChange={e => { setFull(e.target.checked); closeReview(); setMessage(''); }} />Upload all files for this release</label>
          <p className="hint">Use after a rollback or manual bucket changes. Normally only new and changed files are uploaded.</p>
        </>}
        <div className="row gap-sm wrap">
          <button className="btn sm" onClick={() => void run('check')}>{pending === 'check' ? 'Testing…' : 'Test access'}</button>
          <button className="btn sm" disabled={(bundle && !file) || (astro && !astroEnabled)} onClick={() => void run('plan')}>
            {astro ? 'Build and review' : pending === 'plan' ? 'Reviewing…' : 'Review changes'}
          </button>
        </div>
        {plan && <>
          <TransferSummary plan={plan} destination={d} />
          {review?.buildId && <SitePreview buildId={review.buildId} pages={plan.pages} />}
          {plan.needs_publish && <Notice tone="warn"><span>{!receipt && 'No completed upload is recorded for this location. Keep a backup before the first publish. '}Publishing to <b>{d.public_url}</b> can overwrite existing files at matching paths. Only files tracked by Mycelium can be removed.</span></Notice>}
          <div className="row gap-sm wrap">
            {plan.needs_publish && <button className="btn primary sm" onClick={() => void run('publish')}>Confirm publish</button>}
            <button className="btn ghost sm" onClick={closeReview}>{plan.needs_publish ? 'Cancel' : 'Close review'}</button>
          </div>
        </>}
      </fieldset>
      {kind && <JobProgress key={pending} kind={kind} update={update} waiting={watching} pause={pause} ready={resume?.ready}
        known={pending === 'resume' || !!update} sendingZip={bundle && pending === 'publish' && !update} stop={() => polling.current?.abort()} />}
      {resume && !watching && <button className="btn sm" disabled={disabled} onClick={() => void run('resume')}>
        {resume.ready ? 'Resume review' : 'Resume status checks'}
      </button>}
      {error && <Notice tone="error">{error}</Notice>}
      {message && <Notice tone="success">{message}</Notice>}
    </section>
  );
}
