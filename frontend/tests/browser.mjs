import assert from 'node:assert/strict';
import { chromium } from 'playwright';

const url = process.argv[2];
const browser = await chromium.launch();
const page = await browser.newPage({ baseURL: url });
page.setDefaultTimeout(8000);
const errors = [];
page.on('pageerror', e => errors.push(e.message));
let discard = true;
page.on('dialog', dialog => discard ? dialog.accept() : dialog.dismiss());
const go = path => page.goto('/ui/#/' + path);
const button = name => page.getByRole('button', { name, exact: true });
const post = async (path, data) => {
  const response = await page.request.post(path, { data, failOnStatusCode: true });
  return response.json();
};

async function reviewDraft() {
  const { draft_id } = await post('/open-draft', { title: 'Export workflow' });
  const queued = await post('/upsert-entity', { draft_id, name: 'Invoice export', description: 'An export.' });
  await go('drafts/' + draft_id);
  await button('Approve and apply').waitFor();
  await page.request.patch('/api/drafts/' + draft_id + '/ops/' + queued.operation_ref, {
    data: { payload: { name: 'Workspace export', description: 'An export.' } }, failOnStatusCode: true,
  });
  await button('Approve and apply').click();
  await page.getByText(/Review the latest version/).waitFor();
  await page.locator('.ops').getByText(/Workspace export/).first().waitFor();
  await page.locator('.ops').getByRole('button', { name: 'Edit', exact: true }).click();
  const local = JSON.stringify({ name: 'Workspace export', description: 'An export.' });
  const editor = page.locator('.ops textarea');
  await editor.fill(local);
  await page.route('**/ui/assets/*.js', route => route.abort());
  await button('Show graph').click();
  await page.getByText(/The graph could not load/).waitFor();
  await page.unroute('**/ui/assets/*.js');
  assert.equal(await editor.inputValue(), local);
  await button('Hide graph').click();
  await page.request.patch('/api/drafts/' + draft_id + '/ops/' + queued.operation_ref, {
    data: { payload: { name: 'Workspace export', description: 'Concurrent edit' } }, failOnStatusCode: true,
  });
  await button('Save payload').click();
  await page.locator('.ops pre').filter({ hasText: 'Concurrent edit' }).waitFor();
  assert.equal(await editor.inputValue(), local);
  await button('Save over latest payload').click();
  await page.locator('.ops').getByText('An export.', { exact: true }).waitFor();
  await button('Approve and apply').click();
  await page.getByText(/The operations were applied/).waitFor();
  await page.getByRole('link', { name: /Open entity/ }).click();
  await page.getByText('Workspace export', { exact: true }).first().waitFor();
}

async function ingestAndReview() {
  const submit = async (title, name) => {
    const { draft_id } = await post('/open-draft', { title });
    await post('/upsert-entity', { draft_id, name, description: 'Updated export.' });
    await post('/api/drafts/' + draft_id + '/submit', {});
    return draft_id;
  };
  const next = await submit('Next draft', 'Billing export');
  await go('ingest');
  await page.getByLabel('Run title').fill('Export update');
  await page.getByLabel('Text to ingest').fill('Workspace export has changed.');
  await button('Extract to draft').click();
  await button('Retry extraction').waitFor();
  await go('drafts');
  await page.reload();
  await go('ingest');
  await button('Retry extraction').click();
  const open = page.getByRole('link', { name: /Open draft/ });
  await open.waitFor();
  await page.getByRole('link', { name: 'Export update', exact: true }).click();
  await page.waitForURL('**/ingest?run=*');
  await page.reload();
  await page.getByText('Extraction completed with warnings').waitFor();
  await page.getByText(/Inspect warnings/).click();
  await page.getByText(/Relationship dropped/).waitFor();
  const first = await open.locator('.rc-id').textContent();
  await post('/api/drafts/' + first + '/submit', {});
  await page.reload();
  await open.click();
  await page.locator('.review-change').getByText(/An export\./).waitFor();
  await page.locator('.review-change').getByText(/Updated export\./).waitFor();
  await button('Approve and next →').click();
  await page.waitForURL('**/drafts/' + next);
  await page.getByRole('heading', { name: 'Next draft' }).waitFor();
}

async function focusedReads() {
  const { statement_id } = await post('/upsert-statement', { kind: 'event', text: 'Workspace exports include invoices.', links: [] });
  assert(statement_id);
  const dumps = [];
  const check = request => { if (new URL(request.url()).pathname === '/api/data') dumps.push(request.url()); };
  page.on('request', check);
  await go('find?mode=grep&q=export');
  await page.reload();
  await page.locator('.entity-strip').getByText('Workspace export', { exact: true }).waitFor();
  await page.locator('.r-text').filter({ hasText: /invoices/ }).first().waitFor();
  let asks = 0;
  await page.route(url + '/ask', route => { asks++; return route.fulfill({ json: {
    outcome: 'answered', answer: 'Yes, invoices are included.', confidence: 'high',
    interpretation: { as_asked: 'Do exports include invoices?' }, provenance: [statement_id], gaps: [],
  } }); });
  await go('ask?q=Do+exports+include+invoices');
  await page.locator('.pv-title').filter({ hasText: /Workspace exports/ }).waitFor();
  await page.locator('.prov-item').first().click();
  await page.locator('.stmt-head').waitFor();
  await page.goBack();
  await page.locator('.pv-title').filter({ hasText: /Workspace exports/ }).waitFor();
  assert.equal(asks, 1);
  await page.reload();
  await page.getByText(/previous answer is no longer available/).waitFor();
  assert.equal(asks, 1);
  await button('Ask again').click();
  await page.locator('.pv-title').filter({ hasText: /Workspace exports/ }).waitFor();
  assert.equal(asks, 2);
  await go('documentation?tab=runs');
  await page.getByText('Recent generation runs').first().waitFor();
  page.off('request', check);
  assert.deepEqual(dumps, []);
}

async function generateAndRecover() {
  await go('documentation?tab=generate');
  await page.getByLabel('Document locale').fill('en-GB');
  await page.getByLabel('What should be documented?').fill('Write an invoice export guide.');
  await button('Generate document').click();
  await page.getByText(/The writer was unavailable/).first().waitFor();
  await go('');
  await page.getByRole('link', { name: 'Jobs needing attention' }).click();
  await page.getByRole('heading', { name: 'Background work' }).waitFor();
  assert.equal(await page.getByLabel('Task status').inputValue(), 'attention');
  await page.getByRole('link', { name: 'Review and retry' }).click();
  const failed = page.url();
  await button('Retry').click();
  await button('Read saved revision 1').waitFor();
  await go('health');
  await page.getByLabel('Task status').selectOption('recovered');
  await page.waitForURL(/health.*status=recovered/);
  await page.getByLabel('Task type').selectOption('documentation');
  await page.waitForURL(/health.*kind=documentation.*status=recovered/);
  await page.getByRole('cell', { name: 'Recovered', exact: true }).waitFor();
  assert.equal(await page.getByRole('link', { name: 'Review and retry' }).count(), 0);
  await page.goto(failed);
  await page.getByRole('link', { name: 'Open replacement run' }).click();
  await button('Read saved revision 1').click();
  await page.getByRole('heading', { name: 'Invoice export guide' }).first().waitFor();
  await page.getByText('Sources and review', { exact: true }).click();
  await page.locator('.docw-sources').filter({ hasText: 'Workspace exports' }).waitFor();
  await page.route('**/api/documentation/options', route => route.fulfill({ status: 503 }), { times: 1 });
  await go('documentation?tab=runs');
  const search = page.getByRole('searchbox', { name: /Search prompts/ });
  await search.fill('invoice');
  await search.press('Enter');
  await page.getByRole('search').getByText('Clear').waitFor();
  await page.getByLabel('Run status').selectOption('failed');
  await page.waitForURL(/status=failed/);
  const refused = page.locator('.docw-list button').filter({ hasText: 'Write an invoice' });
  await refused.click();
  await page.getByText(/Could not load writing options/).waitFor();
  await page.getByRole('link', { name: 'Open replacement run' }).waitFor();
  await page.goBack();
  await refused.waitFor();
  assert.equal(await search.inputValue(), 'invoice');
  assert.equal(await page.getByLabel('Run status').inputValue(), 'failed');
  await go('documentation');
  await page.getByLabel('Document status').selectOption('unpublished');
  await page.locator('.docw-list').getByText('Invoice export guide').click();
  await button('← Back to documents').click();
  assert.equal(await page.getByLabel('Document status').inputValue(), 'unpublished');
  await page.locator('.docw-list').getByText('Invoice export guide').click();
  await page.locator('article[lang="en-GB"]').waitFor();
  await page.getByRole('combobox', { name: 'Action', exact: true }).selectOption('translate');
  await page.getByLabel('Document locale').fill('nl-NL');
  await page.getByLabel('Translation instructions').fill('Translate this guide.');
  await button('Generate translation').click();
  await button('Read saved revision 1').click();
  await page.locator('article[lang="nl-NL"]').getByText('De export bevat facturen.').waitFor();
  await page.getByRole('link', { name: 'source revision 1' }).click();
  await page.locator('article[lang="en-GB"]').waitFor();
  await button('← Back to documents').click();
  await page.getByLabel('Find a document').fill('nl-NL');
  await page.locator('.docw-list').getByText('Facturen exporteren').waitFor();
  assert.equal(await page.locator('.docw-list button').count(), 1);
}

async function reviseLegacyDocument() {
  const { entities } = await post('/search-entities', { query: 'Workspace export', k: 8, literal: true });
  const concept = entities.find(entity => entity.name === 'Workspace export');
  const profile = 'help', template = 'how-to';
  await page.route('**/api/documentation/options', async route => {
    const response = await route.fetch();
    const options = await response.json();
    await route.fulfill({ response, json: { ...options, guideline_sets: { [profile]: [template] }, profile_locales: { [profile]: 'nl-NL' } } });
  }, { times: 1 });
  await page.route('**/api/documentation/documents', route => route.fulfill({ json: { documents: [{
    id: 'legacy', title: 'Legacy guide', current_revision: 1, locale: null,
    guideline_set: profile, document_type: template, anchor_entity_id: concept.id,
  }] } }), { times: 1 });
  await go('health');
  await go('documentation?tab=generate');
  await page.getByRole('combobox', { name: 'Writing profile' }).selectOption(profile);
  await page.getByLabel('Document template').selectOption(template);
  await page.getByLabel('About concept').fill(concept.name);
  await page.getByRole('link', { name: /Legacy guide/ }).waitFor();
  await page.getByLabel('What should be documented?').fill('Update this guide.');
  assert.ok(await button('Generate next revision').isEnabled());
}

async function editTwoOperations() {
  const { draft_id } = await post('/open-draft', { title: 'Two changes' });
  for (const name of ['First', 'Second']) await post('/upsert-entity', { draft_id, name, description: name });
  await post('/api/drafts/' + draft_id + '/submit', {});
  await page.route('**/api/drafts/' + draft_id + '?preview=true', async route => {
    const response = await route.fetch();
    const data = await response.json();
    data.draft.review_assessment = {
      run_id: 'held', status: 'completed', application: 'held', label: 'changes_suggested', questions: [],
      corrections: [{ operation_ref: data.draft.ops[0].operation_ref, action: 'edit', description: 'Corrected' }],
    };
    await route.fulfill({ response, json: data });
  }, { times: 1 });
  let accepted = 0;
  await page.route('**/api/drafts/' + draft_id + '/review/accept', route => {
    accepted++;
    return route.fulfill({ json: {} });
  });
  await go('drafts/' + draft_id);
  const ops = page.locator('.ops .op');
  await button('Show graph').click();
  await page.locator('.draft-graph canvas').waitFor();
  await button('Hide graph').click();
  for (const index of [0, 1]) {
    const op = ops.nth(index);
    await op.getByRole('button', { name: 'Edit', exact: true }).click();
    const editor = op.getByRole('textbox');
    const payload = JSON.parse(await editor.inputValue());
    await editor.fill(JSON.stringify({ ...payload, description: 'Changed ' + index }));
  }
  await button('Apply 1 correction and approve').click();
  await page.getByText(/Save or cancel your operation edits/).waitFor();
  assert.equal(accepted, 0);
  discard = false;
  await page.getByRole('button', { name: /^entities/ }).click();
  const confirmFilter = page.waitForEvent('dialog');
  await page.getByRole('button', { name: /^names/ }).click();
  assert.match((await confirmFilter).message(), /Discard unsaved/);
  discard = true;
  await ops.first().getByRole('button', { name: 'Save payload' }).click();
  await ops.first().getByText('Changed 0', { exact: true }).waitFor();
  await button('Approve and apply').click();
  await page.getByText(/Save or cancel your operation edits/).waitFor();
  await button('Approve and next →').click();
  assert.equal(JSON.parse(await ops.nth(1).getByRole('textbox').inputValue()).description, 'Changed 1');
  await ops.nth(1).getByRole('button', { name: 'Cancel' }).click();
  await button('Approve and apply').click();
  await page.getByText(/The operations were applied/).waitFor();
}

async function retryDataRefresh() {
  const { statement_id } = await post('/upsert-statement', { kind: 'event', text: 'Reports include totals.', links: [] });
  await go('s/' + statement_id);
  await page.reload();
  await button('+ add mention').click();
  await button('new entity').click();
  await page.getByLabel('Entity name', { exact: true }).fill('Reports');
  await button('Create entity').click();
  await page.route('**/api/graph/neighbourhood*', route => route.fulfill({ status: 503 }), { times: 1 });
  await button('Reload data').click();
  const error = page.getByText(/Could not reload data/);
  await error.waitFor();
  const retry = page.waitForResponse('**/api/graph/neighbourhood*');
  await button('Reload data').click();
  assert.equal((await retry).status(), 200);
  await error.waitFor({ state: 'hidden' });
}

async function browseAndReturn() {
  const dumps = [];
  const check = request => { if (new URL(request.url()).pathname === '/api/data') dumps.push(request.url()); };
  page.on('request', check);
  await go('activity');
  await page.reload();
  await page.locator('.col-title').last().click();
  await page.locator('.activity-context').waitFor();
  await go('drafts?filter=all');
  const draftSearch = page.getByRole('searchbox', { name: /Search by title/ });
  await draftSearch.fill('Next draft');
  await draftSearch.press('Enter');
  await page.locator('.list-row').filter({ hasText: 'Next draft' }).click();
  await page.getByRole('heading', { name: 'Next draft' }).waitFor();
  await page.goBack();
  await page.locator('.list-row').filter({ hasText: 'Next draft' }).waitFor();
  assert.equal(await draftSearch.inputValue(), 'Next draft');
  await go('browse');
  await page.getByRole('tab', { name: /Entities/ }).click();
  const search = page.getByRole('searchbox', { name: 'Search records' });
  await search.fill('workspace');
  await search.press('Enter');
  await page.getByRole('row').filter({ hasText: 'Workspace export' }).first().click();
  await page.locator('.entity-name').waitFor();
  await page.goBack();
  await page.getByRole('tab', { name: /Entities/, selected: true }).waitFor();
  assert.equal(await search.inputValue(), 'workspace');
  page.off('request', check);
  assert.deepEqual(dumps, []);
  const { statement_id } = await post('/upsert-statement', { kind: 'event', text: 'Transfers support deposits.', links: [] });
  await go('find?mode=grep&q=deposits&kind=retired&system=ent_missing');
  await page.getByText('0 matching statements').waitFor();
  assert.equal(await page.getByLabel('Statement kind', { exact: true }).inputValue(), 'retired');
  assert.equal(await page.getByLabel('Statement system', { exact: true }).inputValue(), 'ent_missing');
  await button('Clear filters').click();
  await page.getByText('1 matching statement').waitFor();
  await page.getByLabel('Statement kind', { exact: true }).selectOption('event');
  await page.getByLabel('Statement system', { exact: true }).selectOption('main');
  await page.getByText('1 matching statement').waitFor();
  const query = page.getByLabel('Find query');
  await query.fill('Transfers');
  await query.press('Enter');
  await page.waitForURL('**/find?q=Transfers&mode=grep&kind=event&system=main');
  await page.locator('.r-text').filter({ hasText: 'deposits' }).click();
  await page.waitForURL('**/s/' + statement_id);
  await page.locator('.stmt-head').filter({ hasText: 'deposits' }).waitFor();
  await button('Report a gap').click();
  const report = page.getByLabel('What is missing or incorrect in this statement?');
  await report.fill('Check the supported transfer types.');
  discard = false;
  await page.getByRole('link', { name: 'Home', exact: true }).click();
  await page.waitForURL('**/s/' + statement_id);
  assert.equal(await report.inputValue(), 'Check the supported transfer types.');
  discard = true;
  await button('File gap report').click();
  await page.getByRole('link', { name: 'Open report' }).click();
  await button('Propose correction').click();
  await page.getByText('Current wording — Transfers support deposits.').waitFor();
  await page.getByLabel('Replacement text').waitFor();
}

async function reviewImpact() {
  const statement = text => post('/upsert-statement', { text, kind: 'event', links: [] });
  const { statement_id: target } = await statement('Invoices are exported.');
  const { statement_id: id } = await post('/upsert-statement', { text: 'Reports are generated.', kind: 'event',
    links: [{ link_type: 'contains', to_id: target }] });
  const { draft_id } = await post('/open-draft', { title: 'Update reports' });
  await post('/upsert-statement', { draft_id, id, text: 'Reports are ready.', kind: 'event', links: [] });
  await go('drafts/' + draft_id);
  await page.locator('.op-link-line').filter({ hasText: 'Remove' }).getByText(/Invoices are exported/).waitFor();
  await post('/replace-text', { id, text: 'Reports include returns.' });
  await button('Approve and apply').click();
  await page.getByText(/affected knowledge changed/).waitFor();
  await page.locator('.review-change').getByText(/Reports include returns/).waitFor();
  assert.equal((await post('/get-statements', { ids: [id] })).statements[0].text, 'Reports include returns.');
  await button('Approve and apply').click();
  await page.getByText(/The operations were applied/).waitFor();
}

async function recoverSession() {
  const { statement_id: id } = await post('/upsert-statement', { text: 'Notes can be attached.', kind: 'event', links: [] });
  await go('s/' + id);
  await page.locator('.stmt-head .stmt-edit-btn').click();
  const input = page.getByLabel('Statement text', { exact: true });
  await input.fill('Notes can be attached to a report.');
  let saves = 0;
  await page.route('**/replace-text', route => {
    saves++;
    return saves === 1 ? route.fulfill({ status: 401 }) : saves === 2 ? route.fulfill({ status: 403 }) : route.abort();
  });
  await button('Save').click();
  await button('Resume session').waitFor();
  await page.route('**/api/me', route => route.fulfill({ json: { id: 'other', role: 'writer' } }), { times: 1 });
  await button('Resume session').click();
  await page.getByText(/account or access has changed/).waitFor();
  await button('Resume session').click();
  await button('Resume session').waitFor({ state: 'hidden' });
  assert.equal(saves, 1);
  assert.equal(await input.inputValue(), 'Notes can be attached to a report.');
  await button('Save').click();
  await page.getByText(/need write access to edit statements/).waitFor();
  assert.equal(await button('Resume session').count(), 0);
  await button('Save').click();
  await page.getByText(/did not confirm the request/).waitFor();
  assert.equal(saves, 3);
  await page.unroute('**/replace-text');
  await button('Save').click();
  await page.locator('.stmt-text').filter({ hasText: 'attached to a report' }).waitFor();
}

async function protectForms() {
  for (const [view, label] of [['media', 'Alt text'], ['settings/documentation', 'Profile name'], ['settings/prompts', 'Behavioural instructions']]) {
    await go(view);
    if (label === 'Profile name') await button('New profile').click();
    const field = page.getByRole('textbox', { name: label }).first();
    await field.fill('Keep this edit');
    discard = false;
    const dialog = page.waitForEvent('dialog');
    await page.evaluate(() => { location.hash = '/browse'; });
    assert.match((await dialog).message(), /Discard unsaved/);
    assert.equal(await field.inputValue(), 'Keep this edit');
    discard = true;
    await go('');
    await page.locator('.attention-card').first().waitFor();
  }
}

async function safeEditing() {
  const { statement_id: id } = await post('/upsert-statement', { kind: 'event', text: 'Reports include fees.', links: [] });
  await go('find?mode=grep&q=Reports');
  const input = page.getByLabel('Statement text', { exact: true });
  await page.locator('.res').filter({ hasText: 'Reports include fees.' }).locator('.stmt-edit-btn').click();
  await input.fill('My unsaved edit.');
  discard = false;
  const leaveSearch = page.waitForEvent('dialog');
  await page.locator('.res').filter({ hasText: 'Reports include totals.' }).locator('.r-id a').click();
  assert.match((await leaveSearch).message(), /Discard unsaved/);
  assert.equal(await input.inputValue(), 'My unsaved edit.');
  discard = true;
  await button('Cancel').click();
  await go('s/' + id);
  await page.reload();
  await page.locator('.stmt-head .stmt-edit-btn').click();
  await input.fill('Reports include discounts.');
  discard = false;
  const dialog = page.waitForEvent('dialog');
  await page.evaluate(() => { location.hash = '/browse'; });
  assert.match((await dialog).message(), /Discard unsaved/);
  discard = true;
  await page.waitForURL('**/s/' + id);
  await post('/replace-text', { id, text: 'Reports include taxes.' });
  await button('Save').click();
  await page.getByText(/Current text · Reports include taxes/).waitFor();
  assert.equal(await input.inputValue(), 'Reports include discounts.');
  await input.fill('Reports include taxes and discounts.');
  await page.route('**/get-statements', route => route.fulfill({ status: 503 }), { times: 1 });
  await button('Save over current text').click();
  await button('Retry reload').waitFor();
  assert.equal((await post('/get-statements', { ids: [id] })).statements[0].text, 'Reports include taxes and discounts.');
  await post('/replace-text', { id, text: 'Another update arrived.' });
  await button('Retry reload').click();
  await page.locator('.stmt-text').filter({ hasText: 'Another update arrived.' }).waitFor();

  await button('Propose as draft').click();
  await page.locator('.stmt-head .stmt-edit-btn').click();
  await input.fill('My proposal.');
  discard = false;
  const confirmMode = page.waitForEvent('dialog');
  await button('Write live').click();
  assert.match((await confirmMode).message(), /Discard unsaved/);
  assert.equal(await input.inputValue(), 'My proposal.');
  discard = true;
  await button('Cancel').click();
  await button('Write live').click();
  const { draft_id } = await post('/open-draft', { title: 'Revised proposal' });
  for (const text of ['First proposal.', 'Revised proposal.']) {
    await post('/replace-text', { id, draft_id, text, expected_text: 'Another update arrived.' });
  }
  await go('drafts/' + draft_id);
  await button('Approve and apply').click();
  await page.getByText(/The operations were applied/).waitFor();
  assert.equal((await post('/get-statements', { ids: [id] })).statements[0].text, 'Revised proposal.');
}

async function readerAndDegradedSearch() {
  const { draft_id } = await post('/open-draft', { title: 'Review controls' });
  await post('/upsert-entity', { draft_id, name: 'Terms', description: 'Payment terms.' });
  await page.addInitScript(() => {
    for (const name of ['sessionStorage', 'localStorage']) Object.defineProperty(window, name, {
      get() { throw new DOMException('Storage blocked', 'SecurityError'); },
    });
  });
  await page.route('**/api/me', route => route.fulfill({ json: {
    id: 'readonly', role: 'reader', type: 'human', name: 'Reader', auth_enabled: true,
  } }));
  await go('drafts/' + draft_id);
  await page.reload();
  await page.locator('.ops .op').first().waitFor();
  assert.equal(await button('Approve and apply').count(), 0);
  assert.equal(await button('Edit').count(), 0);
  assert.equal(await button('Withdraw').count(), 0);
  assert.equal(await page.getByRole('link', { name: 'Agent tasks' }).count(), 0);
  await page.route('**/search-statements', route => route.fulfill({ json: [
    { id: 'stm_example', text: 'Example result', kind: 'event', retrieval: 'keyword', score: 0.5 },
  ] }));
  await page.route('**/search-entities', route => route.fulfill({ status: 503 }), { times: 1 });
  await go('settings/account');
  await page.getByRole('navigation', { name: 'Settings sections' }).waitFor();
  assert.equal(await page.getByRole('link', { name: 'Members & invites' }).count(), 0);
  await go('documentation');
  await page.getByRole('heading', { name: 'Saved documents' }).waitFor();
  assert.equal(await button('Generate document').count(), 0);
  await go('find?mode=semantic&q=example');
  await page.getByText(/Showing keyword matches/).waitFor();
  await page.locator('.r-text').filter({ hasText: 'Example result' }).waitFor();
  assert.equal(await page.locator('.stmt-edit-btn').count(), 0);
  await button('Retry search').click();
  await page.locator('.r-text').filter({ hasText: 'Example result' }).waitFor();
  await button('Retry search').waitFor({ state: 'hidden' });
  await page.route('**/search-statements', route => route.fulfill({ json: [] }), { times: 1 });
  await page.route('**/search-entities', route => route.fulfill({ status: 503 }), { times: 1 });
  await go('find?mode=semantic&q=missing');
  await button('Report a gap').click();
  const report = page.getByLabel('Gap report');
  await report.fill('Missing data');
  discard = false;
  await button('Retry search').click();
  assert.equal(await report.inputValue(), 'Missing data');
  discard = true;
  await button('Retry search').click();
  await page.locator('.r-text').filter({ hasText: 'Example result' }).waitFor();
}

async function gapDecision() {
  await go('gaps');
  await button('Report a gap').click();
  const report = page.getByRole('textbox', { name: 'Gap report', exact: true });
  await report.fill('Missing exchange rate');
  const filed = page.waitForResponse('**/report-knowledge-gap');
  await button('File gap report').click();
  const { gap_id } = await (await filed).json();
  await button('Report another gap').click();
  assert.equal(await report.inputValue(), '');
  await button('Cancel').click();
  await page.getByLabel('Search gaps').fill('exchange rate');
  await button('Search').click();
  await button('Clear').waitFor();
  await page.getByRole('link', { name: 'Open report' }).click();
  await page.waitForURL('**/gaps/' + gap_id + '?q=*');
  await button('Propose correction').click();
  const correction = page.getByLabel('New statement', { exact: true });
  await correction.waitFor();
  const pending = Promise.withResolvers();
  await page.route('**/api/knowledge-gaps?*', route => pending.resolve(route), { times: 1 });
  await button('Refresh').click();
  const refresh = await pending.promise;
  assert(await correction.isDisabled());
  await refresh.continue();
  await page.getByRole('combobox', { name: 'Statement kind' }).selectOption('state');
  await correction.fill('The exchange rate is fixed.');
  await button('Stage correction').click();
  await page.getByRole('link', { name: 'Review staged correction' }).waitFor();
  await page.getByLabel('Closing reason').fill('Tracked in the billing guide');
  await button('Dismiss').click();
  await page.getByText(/dismissed .*Tracked in the billing guide/).waitFor();
  await button('Reopen').click();
  await button('Resolve').waitFor();
}

async function recoverScreenDownload() {
  await page.setViewportSize({ width: 375, height: 812 });
  await go('');
  await page.locator('.attention-card').first().waitFor();
  await page.route('**/ui/assets/*.js', route => route.abort(), { times: 1 });
  await button('Open navigation').click();
  await page.getByRole('link', { name: 'Names & aliases' }).click();
  await button('Reload app').click();
  await page.getByRole('navigation', { name: 'Names workspace' }).waitFor();
  await page.setViewportSize({ width: 1280, height: 800 });
}

async function externalWork() {
  await page.setViewportSize({ width: 375, height: 812 });
  await page.route('**/api/model-settings', async route => {
    const response = await route.fetch();
    const settings = await response.json();
    for (const action of settings.actions) action.external_agent = true;
    await route.fulfill({ json: settings });
  });
  await page.route('**/api/documentation/options', async route => {
    const response = await route.fetch();
    const options = await response.json();
    options.default_provider = 'agent';
    options.models.push({ provider: 'agent', label: 'External agent', available: true });
    options.guideline_sets = { Billing: ['Guide', 'Reference'] };
    await route.fulfill({ json: options });
  });
  await go('');
  await page.reload();
  await page.getByText(/For a cited answer/).waitFor();
  assert.equal(await page.getByRole('button', { name: /Ask/ }).count(), 0);
  const query = page.getByLabel('Find query');
  await query.fill('Unrecorded subject');
  await query.press('Enter');
  await page.waitForURL('**/find?q=Unrecorded+subject&mode=grep');
  await button('Report a gap').click();
  assert.match(await page.getByLabel('Gap report').inputValue(), /Unrecorded subject/);
  assert((await query.boundingBox()).width > 100);
  await button('Open navigation').click();
  const tasks = page.getByRole('link', { name: 'Agent tasks' });
  await tasks.click();
  assert.equal(await page.getByLabel('Task status').inputValue(), 'agent');
  const job = page.locator('.jobs tr').filter({ hasText: 'alias discovery' });
  await job.getByText('Waiting for an external agent').waitFor();
  assert(await page.evaluate(() => document.body.scrollWidth <= innerWidth));
  await page.getByRole('link', { name: /out-of-date documents/ }).click();
  assert.equal(await page.getByLabel('Document status').inputValue(), 'outdated');
  await button('Generate').click();
  await page.getByText(/Review uses the paid Claude API/).waitFor();
  await page.getByLabel('What should be documented?').fill('Invoice fields');
  assert(await button('Generate document').isDisabled());
  await page.getByRole('combobox', { name: 'Writing profile' }).selectOption('Billing');
  await page.getByLabel('Document template').selectOption('Guide');
  assert(await button('Generate document').isEnabled());
  assert(await page.evaluate(() => document.body.scrollWidth <= innerWidth));
  await go('ingest');
  await page.getByText(/Extraction waits for an external agent/).first().waitFor();
  await page.getByLabel('Text to ingest').fill('Still writing');
  await button('Open navigation').click();
  await page.getByRole('link', { name: 'Home', exact: true }).click();
  await page.getByRole('link', { name: 'Ingest text & past runs' }).click();
  assert.equal(await page.getByLabel('Text to ingest').inputValue(), 'Still writing');
  await page.getByLabel('Text to ingest').fill('');
  await page.unroute('**/api/model-settings');
  await page.unroute('**/api/documentation/options');
  await page.setViewportSize({ width: 1280, height: 800 });
  await page.reload();
}

async function homeRetry() {
  await page.route('**/api/queue-summary*', route => route.fulfill({ status: 503 }), { times: 1 });
  await go('');
  await page.getByText(/Could not load the review queue/).waitFor();
  assert.equal(await page.locator('.attention-card.write').count(), 0);
  await button('Retry').click();
  await page.locator('.attention-card.write').waitFor();
}

try {
  await homeRetry();
  await recoverScreenDownload();
  await reviewDraft();
  await ingestAndReview();
  await focusedReads();
  await generateAndRecover();
  await reviseLegacyDocument();
  await editTwoOperations();
  await retryDataRefresh();
  await safeEditing();
  await reviewImpact();
  await browseAndReturn();
  await recoverSession();
  await protectForms();
  await gapDecision();
  await externalWork();
  await readerAndDegradedSearch();
  assert.deepEqual(errors, []);
  console.log('Browser journeys passed');
} catch (error) {
  console.error(errors, (await page.locator('body').innerText()).slice(-1200));
  throw error;
} finally {
  await browser.close();
}
