import assert from 'node:assert/strict';
import test from 'node:test';
import { AssistantHistory } from '../src/assistant-history.js';
const root = 'D:/人工项目';
const row = n => ({ id: 'assistant_' + n.toString(16).padStart(32, '0'), task_preview: '人工需求', status: 'INCOMPLETE', created_at: n });
const page = (jobs, next_cursor = null, selected = root) => ({ root: selected, jobs, next_cursor, execution_authorization: false });

test('history pages use reads, encode root, and replace a bounded page', async () => {
  const calls = [];
  const history = new AssistantHistory({ api: { request: async (path, method = 'GET') => {
    calls.push({ path, method });
    return calls.length === 1 ? page(Array.from({ length: 10 }, (_, i) => row(i + 1)), 'cursor-a')
      : page(Array.from({ length: 10 }, (_, i) => row(i + 11)));
  } } });
  await history.load(root);
  await history.load(root, true);
  assert.equal(history.items.length, 10);
  assert.equal(history.items[0].id, row(11).id);
  assert.ok(calls.every(call => call.method === 'GET'));
  const query = new URL('http://localhost' + calls[1].path).searchParams;
  assert.equal(query.get('root_path'), root);
  assert.equal(query.get('limit'), '10');
  assert.equal(query.get('cursor'), 'cursor-a');
});

test('late history response cannot fill another root or clear its loading state', async () => {
  const pending = [];
  const history = new AssistantHistory({ api: { request: () => new Promise(resolve => pending.push(resolve)) } });
  const old = history.load(root);
  history.reset('D:/new');
  const current = history.load('D:/new');
  pending[0](page([row(1)]));
  await old;
  assert.equal(history.root, 'D:/new');
  assert.equal(history.busy, true);
  assert.deepEqual(history.items, []);
  pending[1](page([row(2)], null, 'D:/new'));
  await current;
  assert.equal(history.items[0].id, row(2).id);
  assert.equal(history.busy, false);
});

test('foreign, duplicate and oversized history pages are rejected', async () => {
  for (const bad of [page([row(1)], null, 'D:/foreign'), page([row(1), row(1)]),
    page(Array.from({ length: 11 }, (_, i) => row(i + 1))), { ...page([row(1)]), execution_authorization: true }]) {
    const history = new AssistantHistory({ api: { request: async () => bad } });
    await assert.rejects(history.load(root));
    assert.deepEqual(history.items, []);
    assert.equal(history.busy, false);
  }
});

test('nonadvancing continuation is rejected and preserves previous page', async () => {
  const history = new AssistantHistory({ api: { request: async () => page([row(1)], 'same-cursor') } });
  await history.load(root);
  await assert.rejects(history.load(root, true));
  assert.equal(history.items[0].id, row(1).id);
  assert.equal(history.nextCursor, 'same-cursor');
});
