import assert from 'node:assert/strict';
import test from 'node:test';
import { ReviewTask } from '../src/review-task.js';

const requestId = '00000000-0000-4000-8000-000000000001';
const id = 'review_' + requestId.replaceAll('-', '');
const key = 'workspaceReview:scan:candidate';
const state = (status = 'READY', revision = 1) => ({ id, status, revision, scan_id: 'scan',
  candidate_id: 'candidate', context: { usage: 'unknown', manual_changes: 'unknown' }, report: null });
function storage(initial = {}) {
  const values = new Map(Object.entries(initial));
  return { getItem: key => values.get(key) || null, setItem: (key, value) => values.set(key, value),
    removeItem: key => values.delete(key) };
}
function task(request, options = {}) {
  return new ReviewTask({ api: { request }, storage: storage(), scanId: 'scan', candidateId: 'candidate',
    uuid: () => requestId, ...options });
}

test('save deterministic recovery ID before create; recover a lost response without POST replay', async () => {
  const saved = storage();
  let posts = 0, gets = 0;
  const t = task(async (path, method) => {
    assert.equal(saved.getItem(key), id);
    if (method === 'POST') { posts++; throw new Error('lost response'); }
    gets++;
    return state();
  }, { storage: saved });
  await t.start();
  assert.equal(posts, 1);
  assert.equal(gets, 1);
  assert.equal(t.state.id, id);
});

test('reload restores the same review and never sends cloud or local commands', async () => {
  const seen = [];
  const t = task(async (path, method) => { seen.push([path, method]); return state('WAITING_CONTEXT', 5); },
    { storage: storage({ [key]: id }) });
  await t.restore();
  assert.equal(t.state.revision, 5);
  assert.deepEqual(seen, [['/reviews/' + id, undefined]]);
});

test('collect checkpoints advances until waiting; repeated collect performs no extra steps', async () => {
  let steps = 0;
  const t = task(async (path, method, body) => {
    if (path === '/reviews') return state();
    steps++;
    assert.equal(body.expected_revision, steps === 1 ? 1 : 3);
    return steps === 1 ? state('READY', 3) : state('WAITING_CONTEXT', 5);
  });
  await t.collect();
  await t.collect();
  assert.equal(steps, 2);
});

test('a lost explain response queries state and never repeats the model request', async () => {
  let posts = 0;
  const t = task(async (path, method) => {
    if (method === 'POST') { posts++; throw new Error('response lost'); }
    return state('WAITING_CONTEXT', 7);
  }, { storage: storage({ [key]: id }) });
  await t.restore();
  await assert.rejects(t.command('explain'), /response lost/);
  assert.equal(posts, 1);
  assert.equal(t.state.revision, 7);
});

test('conflicts recover current revision, old responses cannot overwrite it', async () => {
  const t = task(async (path, method) => {
    if (method === 'POST') throw Object.assign(new Error('conflict'), { status: 409 });
    return state('COMPLETED', 9);
  });
  t.update(state());
  await assert.rejects(t.command('context', { usage: 'active', manual_changes: 'no' }), /conflict/);
  t.update(state('READY', 2));
  assert.equal(t.state.status, 'COMPLETED');
  assert.equal(t.state.revision, 9);
});

test('reject foreign candidate binding and drop missing or malformed recovery pointers', async () => {
  const t = task(async () => ({ ...state(), candidate_id: 'foreign' }), { storage: storage({ [key]: id }) });
  await assert.rejects(t.restore(), /不一致/);
  assert.equal(t.state, null);
  const missing = task(async () => { throw Object.assign(new Error('missing'), { status: 404 }); },
    { storage: storage({ [key]: id }) });
  assert.equal(await missing.restore(), null);
  assert.equal(missing.storage.getItem(key), null);
  const malformed = task(async () => assert.fail('invalid ID reached API'), { storage: storage({ [key]: '../foreign' }) });
  assert.equal(await malformed.restore(), null);
});
