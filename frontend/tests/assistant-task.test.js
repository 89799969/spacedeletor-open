import assert from 'node:assert/strict';
import test from 'node:test';
import { AssistantTask } from '../src/assistant-task.js';
const uuid = '00000000-0000-4000-8000-000000000001';
const id = 'assistant_' + uuid.replaceAll('-', '');
function storage(initial = {}) {
  const values = new Map(Object.entries(initial));
  return { getItem: k => values.get(k) ?? null, setItem: (k, v) => values.set(k, String(v)), removeItem: k => values.delete(k) };
}

test('target-bound uncertain submission retains identity and never replays the paid request', async () => {
  const saved=storage(), calls=[];
  const task=new AssistantTask({storage:saved,uuid:()=>uuid,api:{request:async(path,method='GET',body)=>{
    calls.push({method,body});
    if(method==='POST') throw new Error('Lost response');
    return {id,root:'D:/synthetic',status:'INCOMPLETE',required_targets:['dist']};
  }}});
  await task.start('D:/synthetic','Inspect directory',['dist']); await task.refresh();
  assert.deepEqual(calls[0].body.required_targets,['dist']);
  assert.deepEqual(calls.map(c=>c.method),['POST','GET','GET']);
  assert.equal(saved.getItem('workspaceAssistantId'),id);
});
test('uncertain assistant submission and temporary 404 retain the identity across reload without another POST', async () => {
  const saved = storage(), calls = [];
  let visible = false;
  const api = { request: async (path, method = 'GET') => {
    calls.push({ path, method });
    assert.equal(saved.getItem('workspaceAssistantId'), id);
    if (method === 'POST') throw new Error('Artificial lost response');
    if (!visible) throw Object.assign(new Error('Not visible yet'), { status: 404 });
    return { id, status: 'RUNNING', root: 'D:/synthetic' };
  } };
  const first = new AssistantTask({ api, storage: saved, uuid: () => uuid });
  await first.start('D:/synthetic', 'Inspect cache');
  assert.equal(first.active, true);
  const restored = new AssistantTask({ api, storage: saved });
  await restored.restore();
  assert.equal(restored.active, true);
  visible = true;
  await restored.refresh();
  assert.equal(restored.job.status, 'RUNNING');
  assert.equal(calls.filter(c => c.method === 'POST').length, 1);
});
test('known input rejection allows an explicit fresh task and clears only its pointer', async () => {
  const saved = storage();
  const task = new AssistantTask({ storage: saved, uuid: () => uuid,
    api: { request: async () => { throw Object.assign(new Error('Rejected'), { status: 409 }); } } });
  await assert.rejects(task.start('D:/synthetic', 'Inspect cache'));
  assert.equal(saved.getItem('workspaceAssistantId'), null);
  assert.equal(task.active, false);
});
test('late polling response cannot undo acknowledged cancellation', async () => {
  let release;
  const task = new AssistantTask({ storage: storage(), api: { request: (path, method) => method === 'POST'
    ? Promise.resolve({ id, status: 'CANCELLING', updated_at: 3 })
    : new Promise(resolve => { release = resolve; }) } });
  task.update({ id, status: 'RUNNING', updated_at: 1 });
  const pending = task.refresh();
  await task.cancel();
  release({ id, status: 'RUNNING', updated_at: 2 });
  await pending;
  assert.equal(task.job.status, 'CANCELLING');
});
test('lost cancellation response is only reconciled by reads', async () => {
  const calls = [];
  const task = new AssistantTask({ storage: storage(), api: { request: async (path, method = 'GET') => {
    calls.push(method);
    if (method === 'POST') throw new Error('Lost response');
    return { id, status: 'CANCELLED', updated_at: 2 };
  } } });
  task.update({ id, status: 'RUNNING', updated_at: 1 });
  await assert.rejects(task.cancel());
  await task.refresh();
  assert.deepEqual(calls, ['POST', 'GET']);
  assert.equal(task.active, false);
});

test('opening a durable job from empty browser state saves a validated pointer using GET only', async () => {
  const saved = storage(), calls = [];
  const job = { id, root: 'D:/project', status: 'INCOMPLETE' };
  const task = new AssistantTask({ storage: saved, api: { request: async (path, method = 'GET') => { calls.push({ path, method }); return job; } } });
  await task.open(id, 'D:/project');
  assert.equal(saved.getItem('workspaceAssistantId'), id);
  assert.equal(saved.getItem('workspaceAssistantRoot'), job.root);
  assert.equal(task.job, job);
  assert.deepEqual(calls, [{ path: '/assistant-jobs/' + id, method: 'GET' }]);
});

test('history selection cannot overwrite unknown active requests or mismatched detail responses', async () => {
  const saved = storage({ workspaceAssistantId: 'retained' });
  let calls = 0;
  const task = new AssistantTask({ storage: saved, api: { request: async () => { calls++; return { id, root: 'D:/foreign', status: 'COMPLETED' }; } } });
  task.update({ id: 'retained', status: 'RECOVERING' });
  await task.open(id, 'D:/project');
  assert.equal(calls, 0);
  task.update(null);
  await assert.rejects(task.open(id, 'D:/project'));
  assert.equal(saved.getItem('workspaceAssistantId'), 'retained');
  assert.equal(task.job, null);
});

test('root change during history selection keeps the old pointer and never starts a replacement', async () => {
  let resolve, current = true;
  const saved = storage({ workspaceAssistantId: 'retained' });
  const task = new AssistantTask({ storage: saved, api: { request: () => new Promise(done => { resolve = done; }) } });
  const pending = task.open(id, 'D:/project', () => current);
  await task.start('D:/project', 'Do not send');
  current = false;
  resolve({ id, root: 'D:/project', status: 'COMPLETED' });
  await pending;
  assert.equal(saved.getItem('workspaceAssistantId'), 'retained');
  assert.equal(task.job, null);
});
