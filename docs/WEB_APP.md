# The web app

Mycelium's browser app is served at `/ui/` by `mycelium-http`. It is one React
and TypeScript application built from `frontend/ui/`; the build is committed in
`src/mycelium/webui/`, so running the server needs no Node. See SETUP.md §6 to
change it.

`/cockpit` was a second app until it was merged into this one. `/cockpit`,
`/cockpit/` and anything under it redirect permanently to `/ui/`. The browser
keeps the `#…` part across the redirect, and the app maps both former apps'
addresses to the current ones (table below).

## Recovering an edit

If a session expires, leave the editor open. Sign in in the new tab and choose
**Resume session** in the original tab with the same account and role. A
permission denial leaves you signed in. If the connection drops during a save,
check the saved record before retrying. The app never replays the write for you.
A refresh error after a confirmed save only requires reloading the record.

After a reload, Ask waits for **Ask again** before repeating a previously
started question. Answers are cached in memory in this tab only.

The document generator keeps the same request ID when you resubmit unchanged
input after a lost response in the same form. Agents can pass their own
`request_id` to `request_documentation` and `revise_document`. Replaying a retry
opens the replacement run. Retry the replacement if that attempt also failed.
With external writing selected, retries go to the agent queue. Choose external
review separately to keep the review off the provider API too.

## Where things are

The sidebar groups screens by what you are doing. Ask and Find are not in the
sidebar: the command bar at the top of every screen runs them, and ⌘K / Ctrl-K
focuses it. It starts in **Find → Grep** for literal text, aliases and IDs.
Semantic and Survey use the configured embedding service. **Ask** uses a paid
model. When Ask is external, use your own connected agent for research. The
web app keeps Find and queues no question.

| Group | Screen | Address | What it is for |
|---|---|---|---|
| | Home | `#/` | Search, review queues, document updates, recent work, totals and the admin setup checklist |
| | Ask | `#/ask?q=…` | A reasoned answer with confidence, gaps, provenance and a trace; report a gap from it |
| | Find | `#/find?q=…&mode=semantic\|grep\|survey` | Raw scored statements, plus entities whose names match. A pasted statement id comes first, marked exact id |
| Explore | Browse | `#/browse` | Every statement, entity and name as a table; statements filter by kind and, once any statement has one, by system |
| | Statement | `#/s/<id>` | Text (editable), system (the app or platform it belongs to; writers pick an entity or clear it, and a drafter's change is staged in their draft), mentions, connections graph or list, conditions, lineage, audiences with their label's source and reason (curators override; a curator label whose text changed since the decision is flagged to confirm or hand back to AI; a curator confirms or rejects an external grant waiting for confirmation; a relabel after an edit that narrowed the audiences shows why), media (writers upload, edit, label and detach; readers see it) |
| | Entity | `#/e/<id>` | Aliases, mentioning statements, statements whose system it is, entity links, media |
| | Statement graph | `#/graph?focus=<id>` | Force-directed graph of statements and entities around a picked concept or statement; `?all=1` shows everything |
| | Entity map | `#/entities?focus=<id>` | Entities and their links, framed on a picked concept; `?all=1` without one; add and remove entity links |
| | Documents | `#/documentation` | Plan which documents a profile's audience needs, then approve or dismiss each proposal, or see the AI reviewer's decision and reason on each ([Documentation planning](DOCUMENTATION_PLANNING.md)); see the statements no document of the profile cites, dismiss those it should never document and undo a dismissal; see what failed AI work was retried or given up, and why; generate (optionally about a concept; the form says whether it revises an existing document), review and publish documents; see each pull request's state; see which documents are out of date with their sources and revise them; under **Updates** (counted on the Documents badge), see documents revised automatically since your last visit and those waiting on someone, with what changed and the new revision's diff ([Documentation maintenance](DOCUMENTATION_MODELS.md#keeping-documents-up-to-date)); read a document's sources as statement text linked to each statement; retry a run that wrote nothing, or see why the review refused it and retry it with those notes briefed to the writer, also from the plan; follow a run as it works and see what it spent (turns, duration, tokens, statements retrieved and cited, gaps filed) on the run and in the generation history, and read the statements a run cited, written or refused |
| Add knowledge | Ingest text | `#/ingest` | Paste prose, optionally naming the system (app or platform) it is about; return from any tab to check your recent extractions, retry failures and open drafts |
| Curate | Drafts | `#/drafts`, `#/drafts/<id>` | Filter by questions or suggested corrections, compare edits, approve and advance, or open applied records. Edit, submit, reject or withdraw drafts; reopen a rejected draft, the automatic reviewer's rejections included, with a reason; see who decided each draft (a person or an agent), with their reason, evidence and corrections, under **Decisions**; answer the reviewer's questions; accept, untick or edit the corrections a reviewer suggests and approve with them. A draft from CI links its pull request, merge commit and workflow run; a draft reviewed in parts lists each part's assessment. Each operation shows the evidence its creator attached (location, excerpt and claim; a URL opens). Approving is all-or-nothing: if any statement is refused (the phrasing linter), nothing is applied and each refusal is listed with its reasons. Applying a draft resolves the gaps reported about it |
| | Knowledge health | `#/health`, `#/health/<list>` | Counts of what needs a curator, each opening its list: isolated statements, statements naming no concept, concepts without a description or without statements, statements without an audience label, open gaps, out-of-date documents, statements no document of a profile cites (per profile), old media, drafts awaiting a decision (with those still open with their authors). Statements per system: our product, then each app or platform, opening its entity. Connect the next N isolated or unnamed statements with AI, or a selected batch, as a reviewed draft. Per curation list (including duplicates and concepts without a description or statements), which agents hold work, how many items were looked at and with what outcome; an admin releases an agent's claims. Stopped automations, with their reasons; an admin retries them ([Knowledge health](KNOWLEDGE_HEALTH.md)) |
| | Agent tasks | `#/health?status=agent` | Admin shortcut to Background work in Knowledge health. Filter by task type or status and open the relevant run, draft or plan |
| | Media | `#/media`, `#/media?show=unattached\|no_alt_text\|unlabelled\|old` | The screenshot and recording library: upload, filter, edit alt text and caption, replace, label for audiences, attach to a statement or concept by id, detach; admins delete ([Media](MEDIA.md)) |
| | Knowledge gaps | `#/gaps`, `#/gaps/<id>` | Search reports and their references, follow document links and share individual gaps. Writers can propose a new statement or replacement in their open draft, then separately resolve or dismiss the report with a reason. Reopening clears the decision. |
| | Names & aliases | `#/names` | Curate a concept's names; merge or dismiss possible duplicate concepts, and restore dismissed pairs; decide AI alias suggestions |
| | Glossary | `#/glossary` | Statement kinds and link types |
| | Activity | `#/activity` | The audit log of every change |
| | Settings | `#/settings/<section>` | Everything configured, below |

Statement edits compare the original wording at save time. If another edit
wins, compare both versions before saving over it. Retry reload fetches the
latest text without repeating a successful write. The browser asks before
leaving changed text, draft payloads, reviewer answers or document prompts.

Draft actions carry the revision you saw. If another person or an agent
changed the operations, review the updated draft before trying again.
Approval invalidates the browser's cached knowledge. If Home cannot load
its queue or totals, it offers a retry.

The sidebar badges count open and submitted drafts, open gaps and document
updates. Home links directly to the drafts with questions or current suggested
corrections and to **Documents → Updates**. Queue counts refresh every minute
while Home is visible. The **Waiting for an agent** and **Jobs needing
attention** shortcuts open separate filters for admins.

Anyone can report a gap from Knowledge gaps, a statement, a Find search
without statement matches or an incomplete Ask answer. Use **Open report**
to share its address. Reports from a statement link back to it. A writer or
admin can choose **Propose correction** from the list or the report to stage
replacement text or a new statement of a kind from the glossary. Staging
leaves the gap open. Review the draft before resolving the report.

## Settings

One screen, one section per task. `#/settings` opens Account & tokens.

| Group | Section | Address | Contents |
|---|---|---|---|
| You | Account & tokens | `#/settings/account` | Your name, role and auth state; create and revoke MCP tokens |
| | Appearance | `#/settings/appearance` | Theme, density and answer typeface, saved in this browser |
| Instance | Set up Mycelium | `#/settings/setup` | Admins: the setup checklist (see below) |
| People | Members & invites | `#/settings/members` | Admins: roles, suspension, invites, service accounts and their tokens |
| AI | Models | `#/settings/models` | The model catalog (which models can be chosen, per provider); provider, model and reasoning effort per action |
| | Prompts | `#/settings/prompts` | Each action's instructions, with history; marks edited prompts behind the shipped default |
| | Draft review | `#/settings/review` | Automatic review mode, where it runs (Claude, OpenAI or External agent), reviewer, model, whether reviews may apply and whether only clean approvals apply automatically, whether the reviewer decides alias suggestions, answers its own questions from the knowledge base, and rejects drafts refused before an external agent's review; review the backlog oldest first until none is waiting, with pause, resume and the tokens it used |
| | Limits | `#/settings/limits` | Token, time and operation limits per action that stop a runaway run; concurrent runs; the quiet period and daily cap for automatic document revisions; the switches for AI decisions on edited audience labels and for the AI curation pass (connect automatically, duplicates, concept descriptions, gaps) |
| | AI usage | `#/settings/usage` | Admins: tokens used in the last 7, 30 or 90 days per day, action and model, with totals and the runs that used the most linked to their run, plan or draft. Mycelium keeps no prices and sets no budget; spend and spend limits are on each provider's billing dashboard. See [AI usage](AI_MODELS.md#ai-usage) |
| Publishing | Documentation | `#/settings/documentation` | [Website deployments](WEBSITE_DEPLOYMENT.md) for administrators, GitHub connection (disconnecting asks first), publishing destinations, writing profiles, their audience, maintenance and planning policies, who decides plan items (a person or an AI reviewer), whether failed AI work waits for a person or is retried, who delivers their documents (people, also agents over MCP, or also automatically after review, with the repository for new documents), which destinations they publish to, and templates; **Download as a website** on a profile gives an administrator its documents as a zip of static pages ([Download as a website](DOCUMENTATION_MODELS.md#download-as-a-website)); [profile examples](profile-examples/) hold texts to paste into a new profile |
| | Audiences | `#/settings/audiences` | Who documents are written for and which audiences each includes; per audience, visible and unlabelled statements; labelling status, backfill progress and tokens used; statements by audience and label state, including curator labels whose text changed since the decision; external grants waiting for confirmation, grouped by concept, confirmed or rejected one by one, per concept, or by reviewing a random sample and accepting the rest (counted on the Audiences link); recently edited statements whose confirmed external grant stayed in force, with old and new text, to confirm or narrow. See [Audiences](AUDIENCES.md) |

What a person can change depends on their role; sections say so where it
applies. A save in any settings section reloads the other settings shown on
the page and the banners, so a value saved in one card shows in the next
without a page reload. A card with unsaved edits keeps them.

Model fields are choices from the model catalog on **Settings → Models**. The
catalog checks IDs against their provider: the Claude list refuses an OpenAI
model ID and the other way round. A model an action uses cannot
be removed until the action is moved to another one.

### Setup checklist

Until every step is done or dismissed, admins see a **Set up Mycelium** card
on Home listing the open steps; **Settings → Set up Mycelium** shows them all.
Each step links to the section that completes it:

| Step | Done when |
|---|---|
| AI provider credentials | The providers of the actions in use (Draft review only when it is on) have credentials on the server |
| Models for each AI action | Every action in use has a model ID |
| Audiences reviewed and statements labelled | An audience has been edited and every statement has a label |
| A writing profile with an audience | A profile names an audience explicitly |
| GitHub connection and destination (optional) | A publishing destination exists, outside quarantine (which refuses GitHub delivery) |
| Draft review mode | Review settings were saved, or review is on |

Statuses are read from saved settings and counts; credentials are checked for
presence only, never with a provider request. A dismissed step can be restored
from the Settings section. `GET /api/setup` returns the checklist and
`PUT /api/setup/steps/{step}` with `{"dismissed": true|false}` dismisses or
restores a step; both are admin-only.

### Banners

Banners above every screen report conditions that last until an operator acts:

- **Quarantine**: the server was started with `--quarantine`; background AI
  work, draft review and GitHub publishing are off. See
  [Opening a copy of production data](DEPLOYMENT.md#opening-a-copy-of-production-data).
- **Partial restore**: startup found databases missing beside a populated
  knowledge base.

An open tab rechecks these two every minute while it is visible, and when it
regains focus, so a server restart shows without reloading the page.
- **Background AI work is waiting** (admins): automatic draft review, audience
  labelling or automatic document revision is on but its provider has no
  credentials. Those workers wait without starting runs until credentials are
  configured.

## Propose as draft

Writers and admins have a **Propose as draft** toggle in the top bar. While it
is on, their edits to statements, links, concepts, names and the glossary stage
on their own open draft instead of changing the knowledge base: each such
request carries an `x-mycelium-propose: draft` header, and the server treats a
real writer or admin who sends it as a drafter for that request, exactly as a
`drafter`-scoped token does. The header narrows only; from a reader or drafter
it changes nothing. A banner above every screen shows the open draft's change
count with a link to it (`GET /api/me/draft`). Review and submit the draft from
its page; it is then reviewed like any other ([Draft review](DRAFT_REVIEW.md)).
**Write live** in the banner, or the toggle, switches it off.

The Names & aliases editor lands live, so it reads as a drafter's while the
mode is on, without edit controls; propose names from a statement's **add
mention** instead. Curation (deciding drafts, audiences, gaps, media) and
settings are not knowledge writes and are unaffected. The choice is kept per
browser. Ingest drafts as always, into a draft of its own.

## Older addresses

Bookmarks from either former app still open the right screen. The address bar
is rewritten to the current form.

| Older address | Opens |
|---|---|
| `/cockpit/…` | `/ui/…` |
| `#/b/<id>` | `#/s/<id>` |
| `#/draft/<id>` | `#/drafts/<id>` |
| `#/search?q=…` | `#/find?q=…&mode=grep` |
| `#/coverage` | `#/gaps` |
| `#/mentions`, `#/pending` | `#/names` |
| `#/documentation?tab=settings`, `?tab=profiles` | `#/settings/documentation` (GitHub's install flow returns here) |
| `#/settings` | `#/settings/account` |

## Data the app loads

Home reads only its own endpoints, so it opens without the substrate: its
counts come from `GET /api/substrate-counts`. Neither graph opens on the whole
substrate, which on a real knowledge base is an unreadable clump: without a
focus both show a concept picker from `GET /api/graph/concepts`, and the
statement graph around a focus loads only that neighbourhood from
`GET /api/graph/neighbourhood?focus=<id>`. Find uses statement search and server-side
entity search, including literal alias matches in grep mode. Ask loads citation
titles in one batch from `POST /get-statements`. Following a citation and going Back restores the
answer from this tab's last 20 answers. Ask again starts a fresh request.
Browse and Drafts fetch 50 results per page. Browse remembers the search,
table, filters, page and scroll position when you go back. Drafts searches
titles, authors, statuses, operation contents and assigned record IDs within
the chosen queue. The URL keeps the search, queue and page. **Approve and next**
stays within that search and queue.

Record pages request a fresh neighbourhood including containment, systems and
conditions. Drafts fetch the affected records. Activity loads labels for the
visible events and neighbours for the selected event. Documents load their own
sources and concept suggestions. The full graphs and focused entity map still
share the index from `GET /api/data`. Approval invalidates it for the next
screen that needs it.

Find filters statements by kind and system. Grep gives a complete count and
pages through 80 literal and alias matches at a time, with an exact ID first.
Semantic and Survey return ranked selections. Going back from a result restores
the filters, page and position. A new query in Find keeps the selected kind
and system and starts on page one.

Find explains when a semantic request used keyword matching. An unavailable
entity lookup offers a retry and leaves statement results visible. Read-only
accounts can inspect records and drafts without seeing curator actions.

Generation history searches prompts, document titles, profiles and IDs in
pages of 50. Filter for active external work, unsuccessful runs or publication
failures. The library separates outdated documents and unpublished changes. Knowledge
health opens **Out of date** directly, and each uncovered count opens that
profile’s plan. When an external writer needs a template, choose a profile
and template until there is only one possible match. The form shows whether
the reviewer is another agent task or a paid model.
Updates includes all outstanding work plus the last 30 days of activity.
The browser remembers the server timestamp for each account.

Knowledge health counts on the server. Admins can inspect the most recent
successful pass of each periodic worker since startup. A failed pass will be
retried on schedule. A stopped worker needs investigation in the server logs. Admins can refresh Background work and filter by task type and status in
pages of 30 jobs. The overview combines ingestion, document generation and
planning, draft review and external agent tasks, including recovered attempts.
Waiting tasks need an agent connected over MCP with writer or admin access.
See [Agent tasks](AGENT_TASKS.md). Follow a run to review the error and retry, or open a draft to request
review. Stopped automations have their own Retry action. Configuration problems
link to model settings.

Ingest shows your runs in pages of 20, newest update first. Give a run a title to find it later. Select a title to open its private link, inspect warnings and see the draft.
**All ingestions** returns to the same history page. The composer keeps
unsubmitted text across in-app navigation and warns before a reload. Existing runs may lack a summary. Server extraction keeps the
pasted text in the drafts database while pending or failed so you can retry it.
That database is included in exports. Completing the run clears its copy of
the text. External tasks keep their existing inputs under the agent task policy.
A restart interrupts local extraction. If a draft already exists, inspect it for
missing changes. Otherwise you can retry from Ingest using current model settings.

The build's bundles under `/ui/assets/` are named after their content, so
they are served without a session and cached for a year
(`public, immutable`). Every other file under `/ui/` is revalidated on each
load (`no-cache, private`), so a deploy shows at once and a shared cache such
as a CDN never keeps a gated page. Of those, only the fonts under
`/ui/fonts/` are served without a session, for the public `/connect` page.

## Design system

One token set in `frontend/ui/styles/tokens.css`, dark first with a light
variant. Colour encodes the activity: green (`--bio`) for Ask, cyan (`--cyan`)
for Find and entities, violet (`--write`) for drafts and ingest, amber
(`--warn`) for conditions and gaps. `base.css` holds the shared components
(buttons, fields, cards, notices, chips, tables, tabs, page header);
`shell.css` the sidebar and command bar; `screens.css` and the remaining files
the individual screens.
