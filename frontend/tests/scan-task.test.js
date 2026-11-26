import assert from 'node:assert/strict';
import test from 'node:test';
import { ScanTask } from '../src/scan-task.js';

const requestId = '00000000-0000-4000-8000-000000000001';
const id = 'scanjob_' + requestId.replaceAll('-', '');
const job = (status, updated_at = 1) => ({ id, status, updated_at, progress: { entries_checked: 25 } });
function storage(initial = {}) {
  const values = new Map(Object.entries(initial));
  return { getItem: key => values.get(key) || null, setItem: (key, value) => values.set(key, value),
    removeItem: key => values.delete(key) };
}
function task(api, options = {}) {
  return new ScanTask({ api, storage: storage(), uuid: () => requestId, ...options });
}

test('completed job exposes its result once, then clears pending storage', async () => {
  let results = 0, submits = 0;
  const output = { id: 'scan-result', candidates: [{ eligible: true }] };
  const state = task({ request: async (path, method) => {
    if (method === 'POST') { submits++; return job('QUEUED'); }
    return path.endsWith('/result') ? output : job('COMPLETED', 2);
  } }, { onResult: result => { results++; assert.equal(result, output); } });
  await state.start('D:/project');
  await state.refresh();
  assert.equal(results, 1);
  assert.equal(submits, 1);
  assert.equal(state.active, false);
  assert.equal(state.storage.getItem('workspaceScanJobId'), null);
});

test('lost submission response queries the pre-saved ID without another POST', async () => {
  let posts = 0, gets = 0;
  const saved = storage();
  const state = task({ request: async (path, method, body) => {
    if (method === 'POST') {
      posts++;
      assert.equal(saved.getItem('workspaceScanJobId'), id);
      assert.equal(body.request_id, requestId);
      throw new Error('submission response lost');
    }
    gets++;
    assert.equal(path, '/scans/' + id);
    return job('RUNNING', 2);
  } }, { storage: saved });
  await state.start('D:/project');
  assert.equal(posts, 1);
  assert.equal(gets, 1);
  assert.equal(state.active, true);
});

test('page reload restores a running job without submitting a replacement', async () => {
  const saved = storage({ workspaceScanJobId: id });
  const seen = [];
  const state = task({ request: async (path, method) => {
    assert.equal(method, undefined);
    assert.equal(path, '/scans/' + id);
    return job('RUNNING');
  } }, { storage: saved, onJob: value => seen.push(value.status) });
  await state.restore();
  assert.deepEqual(seen, ['RECOVERING', 'RUNNING']);
  assert.equal(state.active, true);
});

test('restart interruption never exposes partial candidates', async () => {
  let results = 0, calls = 0;
  const state = task({ request: async () => { calls++; return { ...job('INTERRUPTED'), error: 'restart' }; } },
    { storage: storage({ workspaceScanJobId: id }), onResult: () => results++ });
  await state.restore();
  assert.equal(results, 0);
  assert.equal(calls, 1);
  assert.equal(state.active, false);
  assert.equal(state.storage.getItem('workspaceScanJobId'), null);
});

test('lost cancellation response is reconciled by GET, never replayed', async () => {
  let cancels = 0, results = 0;
  const state = task({ request: async (path, method) => {
    if (method === 'POST') { cancels++; throw new Error('cancel response lost'); }
    return job('CANCELLED', 3);
  } }, { onResult: () => results++ });
  state.update(job('RUNNING'));
  state.storage.setItem('workspaceScanJobId', id);
  await assert.rejects(state.cancel(), /cancel response lost/);
  await state.refresh();
  assert.equal(cancels, 1);
  assert.equal(results, 0);
  assert.equal(state.active, false);
});

test('temporary result download failure keeps recovery active and retries only reads', async () => {
  let downloads = 0, results = 0, posts = 0;
  const state = task({ request: async (path, method) => {
    if (method === 'POST') { posts++; return job('QUEUED'); }
    if (path.endsWith('/result')) {
      if (++downloads === 1) throw new Error('download interrupted');
      return { id: 'complete-result' };
    }
    return job('COMPLETED', 2);
  } }, { onResult: () => results++ });
  await assert.rejects(state.start('D:/project'), /download interrupted/);
  assert.equal(state.active, true);
  assert.equal(state.storage.getItem('workspaceScanJobId'), id);
  await state.refresh();
  assert.equal(state.active, false);
  assert.equal(results, 1);
  assert.equal(posts, 1);
});

test('overlapping refreshes share result delivery and preserve user selection', async () => {
  let downloads = 0, results = 0;
  const state = task({ request: async path => {
    if (path.endsWith('/result')) { downloads++; return { id: 'result' }; }
    return job('COMPLETED', 2);
  } }, { onResult: () => results++ });
  state.update(job('RUNNING'));
  await Promise.all([state.refresh(), state.refresh(), state.refresh()]);
  assert.equal(downloads, 1);
  assert.equal(results, 1);
});

test('older polling response cannot undo acknowledged cancellation', async () => {
  const state = task({ request: async () => job('RUNNING', 1) });
  state.update(job('CANCELLED', 3));
  await state.refresh();
  assert.equal(state.job.status, 'CANCELLED');
  assert.equal(state.active, false);
});

test('missing saved task clears the reference and enables a new check', async () => {
  const state = task({ request: async () => { throw Object.assign(new Error('missing'), { status: 404 }); } },
    { storage: storage({ workspaceScanJobId: id }) });
  await state.restore();
  assert.equal(state.job, null);
  assert.equal(state.active, false);
  assert.equal(state.storage.getItem('workspaceScanJobId'), null);
});

test('server error after submission retains recovery of the committed task', async () => {
  let posts = 0;
  const state = task({ request: async (path, method) => {
    if (method === 'POST') { posts++; throw Object.assign(new Error('server failed after commit'), { status: 500 }); }
    return job('RUNNING', 2);
  } });
  await state.start('D:/project');
  assert.equal(posts, 1);
  assert.equal(state.active, true);
  assert.equal(state.storage.getItem('workspaceScanJobId'), id);
});

test('missing completed result is reported and allows a fresh check', async () => {
  const state = task({ request: async path => {
    if (path.endsWith('/result')) throw Object.assign(new Error('missing result'), { status: 404 });
    return job('COMPLETED', 2);
  } }, { storage: storage({ workspaceScanJobId: id }) });
  await state.restore();
  assert.equal(state.job.status, 'FAILED');
  assert.equal(state.active, false);
  assert.equal(state.storage.getItem('workspaceScanJobId'), null);
});

test('refinement posts the saved scan scope and preserves incomplete coverage in the result', async () => {
  const output = { id: 'refined-scan', candidates: [{ eligible: false, size_exact: false }], coverage: { status: 'PARTIAL' } };
  let submitted, delivered;
  const state = task({ request: async (path, method, body) => {
    if (method === 'POST') { submitted = body; return job('QUEUED'); }
    return path.endsWith('/result') ? output : job('COMPLETED', 2);
  } }, { onResult: value => { delivered = value; } });
  await state.start('D:/project', { source_scan_id: 'previous-scan', candidate_id: 'candidate' });
  assert.equal(submitted.source_scan_id, 'previous-scan');
  assert.equal(submitted.candidate_id, 'candidate');
  assert.equal(submitted.root_path, 'D:/project');
  assert.equal(delivered.coverage.status, 'PARTIAL');
  assert.equal(delivered.candidates[0].eligible, false);
});
