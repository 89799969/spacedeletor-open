/**
 * Task runner for asynchronous Space operations (scanning, recognition, analysis, preview, execution).
 * Respects backend CANCELLING non-terminal state, preserves uncertainty on transient 404/503 or
 * lost cancel responses, and blocks older in-flight polls from overwriting newer cancel acknowledgments.
 */
const TERMINAL_STATUSES = new Set(['COMPLETED', 'FAILED', 'CANCELLED', 'INTERRUPTED']);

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
      return this.attachJob(jobId);
    }
    return initial || { status: 'FAILED', error: { message: '无法启动任务' } };
  }

  async attachJob(jobId) {
    if (!jobId) {
      return { status: 'FAILED', error: { message: '缺少任务 ID' } };
    }
    this._stopped = false;
    this.activeJobId = jobId;

    const pollOnce = async () => {
      const targetId = this.activeJobId;
      if (!targetId) return null;
      const myPollSeq = ++this._pollSeq;
      const cancelSeqAtStart = this._cancelAckSeq;

      const current = await this.api.getJob(targetId);
      if (!current || this._stopped) return null;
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
      if (TERMINAL_STATUSES.has(current.status)) {
        this.activeJobId = null;
        this._stopped = true;
        return current;
      }
      return null;
    };

    try {
      const done = await pollOnce();
      if (done) return done;
    } catch {
      // Transient read errors (404/503/network) do not fabricate terminal failure; keep polling.
    }

    while (!this._stopped && this.activeJobId) {
      await new Promise(r => setTimeout(r, this.pollInterval));
      if (this._stopped || !this.activeJobId) {
        break;
      }
      try {
        const done = await pollOnce();
        if (done) return done;
      } catch {
        // Transient read errors (404/503/network) keep job attached and preserve uncertainty.
      }
    }

    const terminal = this.lastKnownJob ? { ...this.lastKnownJob } : { id: jobId, status: 'UNKNOWN' };
    this.activeJobId = null;
    this.onStatus(terminal);
    return terminal;
  }

  async cancel() {
    const targetId = this.activeJobId;
    if (!targetId) {
      return this.lastKnownJob || { status: 'CANCELLED' };
    }

    try {
      const res = await this.api.cancelJob(targetId);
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
