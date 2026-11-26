/**
 * Frontend tests for SpaceApi and SpaceTaskRunner (SC-22, SC-23).
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { SpaceApi } from '../src/space-api.js';
import { SpaceTaskRunner } from '../src/space-task.js';

test('SpaceApi lists volumes and creates session with token', async () => {
  const calls = [];
  const fakeWorkspaceApi = {
    token: 'test-session-token',
    fetcher: async (url, options) => {
      calls.push({ url, options });
      if (url.endsWith('/volumes')) {
        return {
          ok: true,
          json: async () => ({ volumes: [{ drive: 'D:\\', free_bytes: 1000, total_bytes: 5000 }] }),
        };
      }
      if (url.endsWith('/sessions')) {
        return {
          ok: true,
          json: async () => ({ id: 'sess_123', root_path: 'D:\\' }),
        };
      }
      return { ok: true, json: async () => ({}) };
    },
  };

  const spaceApi = new SpaceApi({ workspaceApi: fakeWorkspaceApi });
  const vols = await spaceApi.listVolumes();
  assert.equal(vols.volumes.length, 1);
  assert.equal(vols.volumes[0].drive, 'D:\\');

  const sess = await spaceApi.createSession('req-1', 'D:\\');
  assert.equal(sess.id, 'sess_123');
  assert.equal(calls[1].options.headers['X-Workspace-Session'], 'test-session-token');

  const sessList = await spaceApi.listSessions();
  assert.ok(sessList);

  const delRes = await spaceApi.deleteSession('sess_123');
  assert.ok(delRes);
  assert.equal(calls[3].options.method, 'DELETE');
});

test('SpaceTaskRunner handles undefined or malformed job gracefully without TypeError', async () => {
  const runner = new SpaceTaskRunner({}, { pollInterval: 10 });
  const res1 = await runner.runJob(Promise.resolve(null));
  assert.equal(res1.status, 'FAILED');

  const res2 = await runner.runJob(Promise.resolve(undefined));
  assert.equal(res2.status, 'FAILED');

  const res3 = await runner.attachJob(null);
  assert.equal(res3.status, 'FAILED');
});

test('SpaceTaskRunner polls until COMPLETED and supports cancellation', async () => {
  let pollCount = 0;
  const statuses = [];
  const fakeApi = {
    getJob: async (jobId) => {
      pollCount++;
      const st = pollCount >= 3 ? 'COMPLETED' : 'RUNNING';
      return { id: jobId, status: st, metrics: { count: pollCount } };
    },
    cancelJob: async (jobId) => {
      return { id: jobId, status: 'CANCELLED' };
    },
  };

  const runner = new SpaceTaskRunner(fakeApi, {
    pollInterval: 10,
    onStatus: (job) => statuses.push(job.status),
  });

  const finalJob = await runner.runJob(Promise.resolve({ id: 'job_test', status: 'QUEUED' }));
  assert.equal(finalJob.status, 'COMPLETED');
  assert.ok(statuses.includes('RUNNING'));
  assert.ok(statuses.includes('COMPLETED'));
});

test('SpaceTaskRunner cancel stops polling cleanly', async () => {
  let pollCount = 0;
  const fakeApi = {
    getJob: async (jobId) => {
      pollCount++;
      return { id: jobId, status: 'RUNNING' };
    },
    cancelJob: async (jobId) => ({ id: jobId, status: 'CANCELLED' }),
  };

  const runner = new SpaceTaskRunner(fakeApi, { pollInterval: 10 });
  const runPromise = runner.runJob(Promise.resolve({ id: 'job_cancel', status: 'QUEUED' }));
  await new Promise(r => setTimeout(r, 25));
  const cancelRes = await runner.cancel();
  const runRes = await runPromise;
  assert.ok(pollCount >= 1);
  assert.equal(runner.activeJobId, null);
  assert.equal(cancelRes.status, 'CANCELLED');
  assert.equal(runRes.status, 'CANCELLED');
});
