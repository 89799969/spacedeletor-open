/**
 * Task runner for asynchronous Space operations (scanning, recognition, analysis, preview, execution).
 * Respects backend CANCELLING non-terminal state, preserves uncertainty on transient 404/503 or
 * lost cancel responses, and blocks older in-flight polls from overwriting newer cancel acknowledgments.
 */
const TERMINAL_STATUSES = new Set(['COMPLETED', 'FAILED', 'CANCELLED', 'INTERRUPTED']);
const PREVIEW_POLL_FAILURE_LIMIT = 3;
const PREVIEW_POLL_TIMEOUT_MS = 3000;

export class SpaceTaskRunner {
  constructor(api, { onStatus = () => {}, pollInterval = 250 } = {}) {
    this.api = api;
    this.onStatus = onStatus;
    this.pollInterval = pollInterval;
    this.activeJobId = null;
    this._stopped = false;
    this._cancelAckSeq = 0;
    this._pollSeq = 0;
    this.lastKnownJob = null;
  }

  async runJob(jobPromise) {
    this._stopped = false;
    const initial = await jobPromise;
    this.lastKnownJob = initial;
    const jobId = initial?.id || initial?.job_id;
    if (initial && jobId) {
      initial.id = jobId;
      this.onStatus(initial);
      if (TERMINAL_STATUSES.has(initial.status)) {
        return initial;
      }
      return this.attachJob(jobId, initial.operation);
    }
    return initial || { status: 'FAILED', error: { message: '无法启动任务' } };
  }

  async attachJob(jobId, operation) {
    if (!jobId) {
      return { status: 'FAILED', error: { message: '缺少任务 ID' } };
    }
    this._stopped = false;
    this.activeJobId = jobId;
    let consecutiveFailures = 0;

    const pollOnce = async () => {
      const targetId = this.activeJobId;
      if (!targetId) return null;
      const myPollSeq = ++this._pollSeq;
      const cancelSeqAtStart = this._cancelAckSeq;

      let current;
      try {
        const options = operation === 'preview' ? { timeout: PREVIEW_POLL_TIMEOUT_MS } : undefined;
        current = await this.api.getJob(targetId, options);
        if (!current?.status) throw new Error('服务未返回任务状态');
        consecutiveFailures = 0;
      } catch {
        if (this.activeJobId !== targetId || operation !== 'preview' || ++consecutiveFailures < PREVIEW_POLL_FAILURE_LIMIT) {
          return null;
        }
        current = {
          id: targetId,
          operation,
          status: 'UNKNOWN',
          error: { message: '连续查询核验状态失败，请同步原任务状态。' },
        };
      }
      if (this._stopped || this.activeJobId !== targetId) return null;
      if (current.job_id && !current.id) current.id = current.job_id;

      // Prevent an older in-flight non-terminal poll (e.g. RUNNING) from overwriting
      // a newer acknowledged CANCELLING/terminal state from cancel().
      if (this._cancelAckSeq > cancelSeqAtStart && !TERMINAL_STATUSES.has(current.status)) {
        return null;
      }
      if (myPollSeq < this._pollSeq && !TERMINAL_STATUSES.has(current.status)) {
        return null;
      }

      this.lastKnownJob = current;
      this.onStatus(current);
      if (TERMINAL_STATUSES.has(current.status) || current.status === 'UNKNOWN') {
        this.activeJobId = null;
        this._stopped = true;
        return current;
      }
      return null;
    };

    while (!this._stopped && this.activeJobId === jobId) {
      const done = await pollOnce();
      if (done) return done;
      if (!this._stopped && this.activeJobId === jobId) {
        await new Promise(r => setTimeout(r, this.pollInterval));
      }
    }

    const terminal = this.lastKnownJob ? { ...this.lastKnownJob } : { id: jobId, status: 'UNKNOWN' };
    return terminal;
  }

  async cancel() {
    const targetId = this.activeJobId;
    if (!targetId) {
      return this.lastKnownJob || { status: 'CANCELLED' };
    }

    try {
      const res = await this.api.cancelJob(targetId);
      if (this.activeJobId !== targetId) return this.lastKnownJob;
      const normalized = res ? { ...res } : { id: targetId, status: 'CANCELLING' };
      if (normalized.job_id && !normalized.id) normalized.id = normalized.job_id;

      this._cancelAckSeq = this._pollSeq + 1;
      this.lastKnownJob = normalized;
      this.onStatus(normalized);

      if (TERMINAL_STATUSES.has(normalized.status)) {
        // Backend already reached an actual terminal status (e.g. CANCELLED or COMPLETED before cancel)
        this._stopped = true;
        this.activeJobId = null;
      }
      // If status is CANCELLING (non-terminal), keep activeJobId & polling until terminal!
      return normalized;
    } catch (err) {
      if (this.activeJobId !== targetId) return this.lastKnownJob;
      // Lost cancel response: cannot confirm remote stop, stop polling loop with UNKNOWN uncertainty.
      this._cancelAckSeq = this._pollSeq + 1;
      this._stopped = true;
      this.activeJobId = null;
      const uncertain = {
        id: targetId,
        status: 'UNKNOWN',
        cancelUncertain: true,
        error: { message: `取消请求响应丢失，无法确认远端任务已停止（${err.message}）` },
      };
      this.lastKnownJob = uncertain;
      this.onStatus(uncertain);
      return uncertain;
    }
  }

  async pause() {
    if (this.activeJobId) {
      const res = await this.api.pauseJob(this.activeJobId);
      if (res) {
        this.lastKnownJob = res;
        this.onStatus(res);
      }
      return res;
    }
    return null;
  }

  async resume() {
    if (this.activeJobId) {
      const res = await this.api.resumeJob(this.activeJobId);
      if (res) {
        this.lastKnownJob = res;
        this.onStatus(res);
      }
      return res;
    }
    return null;
  }
}
