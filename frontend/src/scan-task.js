const running = new Set(['RECOVERING', 'QUEUED', 'RUNNING', 'CANCELLING']);

// Scan jobs survive a lost submission response and a page reload. Only complete
// results reach the candidate selector. Neither submit nor cancel is replayed
// after a transport failure.
export class ScanTask {
  constructor({ api, storage, onJob = () => {}, onResult = () => {}, onMessage = () => {},
    uuid = () => crypto.randomUUID() }) {
    Object.assign(this, { api, storage, onJob, onResult, onMessage, uuid });
    this.job = null;
    this.loadedResult = null;
  }

  get active() { return running.has(this.job?.status) || !!this.job?.result_pending; }

  update(job) {
    if (this.job?.id === job.id && this.job.updated_at > job.updated_at) return;
    this.job = { ...job, result_pending: job.status === 'COMPLETED' && this.loadedResult !== job.id };
    this.onJob(this.job);
  }

  forget() {
    if (this.storage.getItem('workspaceScanJobId') === this.job?.id) {
      this.storage.removeItem('workspaceScanJobId');
    }
  }

  async start(root, options = {}) {
    if (this.active) return;
    const requestId = this.uuid();
    const id = 'scanjob_' + requestId.replaceAll('-', '');
    this.update({ id, root, status: 'RECOVERING', created_at: Date.now() / 1000, progress: {} });
    this.storage.setItem('workspaceScanJobId', id);
    try {
      this.update(await this.api.request('/scans', 'POST', { root_path: root, request_id: requestId, ...options }));
    } catch (error) {
      if (error.status && error.status < 500) {
        this.forget();
        this.job = null;
        this.onJob(null);
        throw error;
      }
      // The deterministic ID is already saved. Recover by GET instead of POST.
      const recovered = await this.refresh();
      if (!recovered) throw new Error('服务未保存这次检查任务，请重新检查。');
      this.onMessage('提交响应丢失，已恢复保存的检查任务。');
      return;
    }
    await this.refresh();
  }

  async restore() {
    const id = this.storage.getItem('workspaceScanJobId');
    if (!id) return;
    if (!/^scanjob_[0-9a-f]{32}$/.test(id)) {
      this.storage.removeItem('workspaceScanJobId');
      return;
    }
    this.update({ id, status: 'RECOVERING', progress: {} });
    return this.refresh();
  }

  async refresh() {
    if (this.refreshing) return this.refreshing;
    this.refreshing = this._refresh().finally(() => { this.refreshing = null; });
    return this.refreshing;
  }

  async _refresh() {
    if (!this.job) return null;
    const id = this.job.id;
    let job;
    try { job = await this.api.request('/scans/' + id); }
    catch (error) {
      if (error.status === 404 && this.job?.id === id) {
        this.forget();
        this.job = null;
        this.onJob(null);
        this.onMessage('上次检查任务已不存在，可以重新检查。');
        return null;
      }
      throw error;
    }
    if (this.job?.id !== id) return null;
    this.update(job);
    job = this.job;
    if (job.status === 'COMPLETED' && this.loadedResult !== id) {
      let result;
      try { result = await this.api.request('/scans/' + id + '/result'); }
      catch (error) {
        if (error.status === 404 && this.job?.id === id) {
          this.loadedResult = id;
          this.update({ ...this.job, status: 'FAILED', error: '检查结果记录已丢失，请重新检查。' });
          this.forget();
          this.onMessage(this.job.error);
          return this.job;
        }
        throw error;
      }
      if (this.job?.id !== id) return null;
      this.onResult(result);
      this.loadedResult = id;
      this.update({ ...this.job, result_pending: false });
      this.forget();
    } else if (['CANCELLED', 'FAILED', 'INTERRUPTED'].includes(job.status)) {
      this.forget();
      this.onMessage(job.status === 'CANCELLED'
        ? '本次检查已取消，未生成新结果。'
        : (job.error || '检查未完成，请重新检查。'));
    }
    return this.job;
  }

  async cancel() {
    if (!this.active || this.job.status === 'RECOVERING') return;
    const id = this.job.id;
    const job = await this.api.request('/scans/' + id + '/cancel', 'POST');
    if (this.job?.id === id) this.update(job);
    await this.refresh();
  }
}
