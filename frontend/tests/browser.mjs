import assert from 'node:assert/strict';
import { chromium } from 'playwright';

const url = process.argv[2];
const browser = await chromium.launch();
const page = await browser.newPage({ baseURL: url });
page.setDefaultTimeout(8000);
const errors = [];
page.on('pageerror', e => errors.push(e.message));
page.on('dialog', dialog => dialog.accept());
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
  await button('Approve and apply').click();
  await page.getByText(/The operations were applied/).waitFor();
  const { entities } = await (await page.request.get('/api/data')).json();
  const saved = entities.find(entity => entity.name === 'Workspace export');
  assert(saved);
  await go('e/' + saved.id);
  await page.getByText('Workspace export', { exact: true }).first().waitFor();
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
  await reviewDraft();
  assert.deepEqual(errors, []);
  console.log('Browser journeys passed');
} catch (error) {
  console.error(errors, (await page.locator('body').innerText()).slice(-1200));
  throw error;
} finally {
  await browser.close();
}
