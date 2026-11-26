import assert from 'node:assert/strict';
import test from 'node:test';
import { WorkspaceApi } from '../src/workspace-api.js';

test('default transport preserves the browser global receiver', async () => {
  const original = globalThis.fetch;
  globalThis.fetch = function () {
    assert.equal(this, globalThis, 'WebView fetch must receive its browser global');
    return Promise.resolve({ ok: true, json: async () => ({ session_token: 'fixture', capabilities: {} }) });
  };
  try {
    const api = new WorkspaceApi();
    await api.connect();
    assert.equal(api.token, 'fixture');
  } finally {
    globalThis.fetch = original;
  }
});

test('native reconnect resolves the owned service address and shares startup', async () => {
  let starts = 0;
  const urls = [];
  const client = new WorkspaceApi({
    resolveBase: async () => `http://127.0.0.1:${9000 + ++starts}/api/v1/workspace`,
    fetcher: async url => { urls.push(url); return response(200, { session_token: 'native' }); },
  });
  await Promise.all([client.connect(), client.connect()]);
  assert.equal(starts, 1);
  await client.connect();
  assert.equal(starts, 2);
  assert.equal(urls[0], 'http://127.0.0.1:9001/api/v1/workspace/session');
  assert.equal(urls[1], 'http://127.0.0.1:9002/api/v1/workspace/session');
});

test('native startup failure is shown without falling back to a foreign service', async () => {
  let requests = 0;
  const client = new WorkspaceApi({ resolveBase: async () => { throw new Error('服务启动失败'); },
    fetcher: async () => { requests++; } });
  await assert.rejects(client.connect(), /服务启动失败/);
  assert.equal(requests, 0);
});

const response = (status, body) => ({ ok: status < 400, status, json: async () => body });

test('backend restart renews the session once after guard rejection', async () => {
  const calls = [], connections = [];
  let sessions = 0;
  const client = new WorkspaceApi({ onConnection: value => connections.push(value), fetcher: async (url, options) => {
    calls.push([url, options.headers?.['X-Workspace-Session']]);
    if (url.endsWith('/session')) return response(200, { session_token: 'session-' + ++sessions });
    return options.headers['X-Workspace-Session'] === 'session-1'
      ? response(403, { detail: 'session expired' }) : response(200, { id: 'plan' });
  } });
  assert.equal((await client.request('/plans', 'POST', { candidate_ids: ['one'] })).id, 'plan');
  assert.equal(sessions, 2);
  assert.equal(calls.length, 4);
  assert.equal(connections.at(-1), true);
});

test('lost execution response never replays a mutation', async () => {
  let executions = 0;
  const connected = [];
  const client = new WorkspaceApi({ onConnection: value => connected.push(value), fetcher: async url => {
    if (url.endsWith('/session')) return response(200, { session_token: 'valid' });
    executions++;
    throw new TypeError('lost response after effect');
  } });
  await assert.rejects(client.request('/plans/one/execute', 'POST', { approval_token: 'receipt' }), /无法连接/);
  assert.equal(executions, 1);
  assert.equal(connected.at(-1), false);
});

test('concurrent first requests share the handshake', async () => {
  let sessions = 0;
  const client = new WorkspaceApi({ fetcher: async url => {
    if (url.endsWith('/session')) { sessions++; return response(200, { session_token: 'valid' }); }
    return response(200, {});
  } });
  await Promise.all([client.request('/plans'), client.request('/plans/two')]);
  assert.equal(sessions, 1);
});

test('business conflict is displayed without retry', async () => {
  let mutations = 0;
  const client = new WorkspaceApi({ fetcher: async url => {
    if (url.endsWith('/session')) return response(200, { session_token: 'valid' });
    mutations++;
    return response(409, { detail: '计划已过期' });
  } });
  await assert.rejects(client.request('/plans/one/approval', 'POST', { approved: true }), /计划已过期/);
  assert.equal(mutations, 1);
});

test('timeout aborts transport and reports that the receipt must be checked', async () => {
  const client = new WorkspaceApi({ fetcher: async (url, options) => {
    if (url.endsWith('/session')) return response(200, { session_token: 'valid' });
    return new Promise((resolve, reject) => options.signal.addEventListener('abort',
      () => reject(Object.assign(new Error('aborted'), { name: 'AbortError' }))));
  } });
  await assert.rejects(client.request('/plans/one/execute', 'POST', {}, 10), /可能仍在进行/);
});

test('preview timeout directs recovery to recent plans without replaying the write', async () => {
  let posts = 0;
  const client = new WorkspaceApi({ fetcher: async (url, options) => {
    if (url.endsWith('/session')) return response(200, { session_token: 'valid' });
    posts++;
    return new Promise((resolve, reject) => options.signal.addEventListener('abort',
      () => reject(Object.assign(new Error('aborted'), { name: 'AbortError' }))));
  } });
  await assert.rejects(client.request('/plans', 'POST', {}, 10), /最近计划.*不要重复提交/);
  assert.equal(posts, 1);
});
