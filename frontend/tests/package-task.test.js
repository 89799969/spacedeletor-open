import assert from 'node:assert/strict';
import test from 'node:test';
import { PackageTask } from '../src/package-task.js';
const scope = { root: 'D:/project', scan_id: 'scan-a', candidate_id: 'candidate-a' };
const requestId = '00000000-0000-4000-8000-000000000001';
const id = 'packagejob_' + requestId.replaceAll('-', '');
const page = { ...scope, id: 'inventory-a', units: [{ unit_id: 'unit-a', relative_path: 'node_modules/demo' }], cleanup_authorization: false };
function fixture(handler, saved) {
  const values = new Map(saved ? [['workspacePackageAnalysis', JSON.stringify(saved)]] : []), calls = [], changes = [];
  const task = new PackageTask({ scope, uuid: () => requestId, storage: {
    getItem: key => values.get(key), setItem: (key, value) => values.set(key, value), removeItem: key => values.delete(key),
  }, api: { request: async (path, method = 'GET', body) => { calls.push({ path, method, body }); return handler(path, method, body); } },
  onChange: state => changes.push(state) });
  return { task, calls, values, changes };
}
function job(extra = {}) { return { ...scope, id, status: 'COMPLETED', inventory_id: null, unit_id: null, ...extra }; }

test('lost submission and temporary 404 retain the request and never replay a POST', async () => {
  let visible = false;
  const state = fixture((path, method) => {
    if (method === 'POST') throw new Error('Lost response');
    if (!visible) throw Object.assign(new Error('not visible'), { status: 404 });
    return path.endsWith('/result') ? page : job();
  });
  await state.task.start();
  assert.equal(state.task.active, true);
  assert.ok(state.values.has('workspacePackageAnalysis'));
  visible = true; await state.task.refresh();
  assert.equal(state.task.active, false);
  assert.equal(state.task.state.inventory.id, page.id);
  assert.equal(state.calls.filter(c => c.method === 'POST').length, 1);
});

test('result download failure remains recoverable and blocks a fresh submission', async () => {
  let downloadable = false;
  const state = fixture(path => {
    if (!path.endsWith('/result')) return job();
    if (!downloadable) throw new Error('Lost result');
    return page;
  });
  await assert.rejects(state.task.start());
  assert.equal(state.task.active, true);
  await state.task.start();
  assert.equal(state.calls.filter(c => c.method === 'POST').length, 1);
  downloadable = true; await state.task.refresh();
  assert.equal(state.task.active, false);
});

test('foreign request is queried without loading its result or replacing the current scope', async () => {
  const saved = { ...scope, root: 'D:/other', id, inventory_id: null, unit_id: null };
  const state = fixture(() => job({ root: saved.root }), saved);
  await state.task.restore();
  assert.equal(state.task.state.inventory, null);
  assert.equal(state.calls.length, 1);
  assert.deepEqual(state.task.scope, scope);
});

test('unit verification sends observed IDs and preserves independent evidence', async () => {
  const state = fixture((path, method, body) => {
    if (method === 'POST') return job({ inventory_id: body.inventory_id, unit_id: body.unit_id });
    if (path.endsWith('/result')) return { ...scope, id: 'proof-a', inventory_id: page.id,
      unit_id: 'unit-a', cleanup_authorization: false, result: { status: 'MATCHED_CACHE_ARCHIVE' } };
    return job({ inventory_id: page.id, unit_id: 'unit-a' });
  });
  state.task.acceptPage(page);
  await state.task.start(page.units[0]);
  const body = state.calls.find(c => c.method === 'POST').body;
  assert.equal(body.unit_id, 'unit-a'); assert.equal(body.inventory_id, page.id);
  assert.ok(!('path' in body));
  assert.equal(state.task.state.evidence['unit-a'].cleanup_authorization, false);
  await assert.rejects(state.task.start({ unit_id: 'foreign' }));
});

test('mismatched results and late disposed responses never become current inventory', async () => {
  const bad = fixture(path => path.endsWith('/result') ? { ...page, root: 'D:/other' } : job());
  await assert.rejects(bad.task.start(), /范围/);
  assert.equal(bad.task.state.inventory, null);
  let release;
  const late = fixture(path => path.endsWith('/result') ? new Promise(resolve => { release = resolve; }) : job());
  const pending = late.task.start();
  while (!release) await new Promise(resolve => setTimeout(resolve, 0));
  late.task.dispose(); const count = late.changes.length;
  release(page); await pending;
  assert.equal(late.task.state.inventory, null); assert.equal(late.changes.length, count);
});

test('an older poll cannot undo an acknowledged cancellation', async () => {
  let release;
  const state = fixture((path, method) => method === 'POST'
    ? job({ status: 'CANCELLING', updated_at: 3 })
    : new Promise(resolve => { release = resolve; }));
  state.task.binding = { ...scope, id, inventory_id: null, unit_id: null };
  state.task.state.job = job({ status: 'RUNNING', updated_at: 1 });
  const pending = state.task.refresh();
  await state.task.cancel();
  release(job({ status: 'RUNNING', updated_at: 2 }));
  await pending;
  assert.equal(state.task.state.job.status, 'CANCELLING');
  assert.equal(state.task.state.job.updated_at, 3);
});
