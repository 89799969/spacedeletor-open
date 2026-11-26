import { sameWorkspace } from './workspace-selection.js';
// Persist the request identity before POST. Recovery only reads that identity.
const live = new Set(['RECOVERING', 'QUEUED', 'RUNNING', 'CANCELLING']);
export class AssistantTask {
  constructor({ api, storage, onJob = () => {}, onMessage = () => {}, uuid = () => crypto.randomUUID() }) {
    Object.assign(this, { api, storage, onJob, onMessage, uuid });
    this.job = null;
  }
  get active() { return live.has(this.job?.status); }
  update(job) {
    if (job && this.job?.id === job.id && this.job.updated_at > job.updated_at) return;
    this.job = job; this.onJob(job);
  }
  async start(root, task, requiredTargets = []) {
    if (this.active || this.selecting) return;
    const requestId = this.uuid(), id = 'assistant_' + requestId.replaceAll('-', '');
    this.storage.setItem('workspaceAssistantId', id);
    this.storage.setItem('workspaceAssistantRoot', root);
    this.update({ id, root, task, required_targets: requiredTargets, status: 'RECOVERING', request_count: 0 });
    try {
      this.update(await this.api.request('/assistant-jobs', 'POST', {
        root_path: root, task, request_id: requestId, use_cloud: true,
        ...(requiredTargets.length ? { required_targets: requiredTargets } : {}),
      }));
    } catch (error) {
      if (error.status && error.status < 500) {
        this.storage.removeItem('workspaceAssistantId');
        this.storage.removeItem('workspaceAssistantRoot');
        this.update(null);
        throw error;
      }
      this.onMessage('提交响应未确认，正在查询已保存的请求；不会自动重发。');
      await this.refresh();
    }
  }
  async restore() {
    const id = this.storage.getItem('workspaceAssistantId');
    if (!id) return;
    if (!/^assistant_[a-f0-9]{32}$/.test(id)) {
      this.storage.removeItem('workspaceAssistantId');
      return;
    }
    this.update({ id, root: this.storage.getItem('workspaceAssistantRoot') || '', status: 'RECOVERING' });
    return this.refresh();
  }
  async open(id, root, stillCurrent = () => true) {
    if (this.active || this.selecting) return;
    if (!/^assistant_[a-f0-9]{32}$/.test(id)) throw new Error('历史任务标识无效。');
    this.selecting = true;
    try {
      const job = await this.api.request('/assistant-jobs/' + id);
      if (!stillCurrent()) return;
      const statuses = new Set(['QUEUED', 'RUNNING', 'CANCELLING', 'CANCELLED', 'INTERRUPTED', 'INCOMPLETE', 'COMPLETED']);
      if (job.id !== id || !sameWorkspace(job.root, root) || !statuses.has(job.status)) {
        throw new Error('历史任务与所选工作区不匹配，保留当前记录。');
      }
      this.storage.setItem('workspaceAssistantId', id);
      this.storage.setItem('workspaceAssistantRoot', job.root);
      this.update(job);
      return job;
    } finally { this.selecting = false; }
  }
  async refresh() {
    if (this.refreshing) return this.refreshing;
    this.refreshing = this._refresh().finally(() => { this.refreshing = null; });
    return this.refreshing;
  }
  async _refresh() {
    if (!this.job) return;
    const id = this.job.id;
    try {
      const job = await this.api.request('/assistant-jobs/' + id);
      if (this.job?.id === id) this.update(job);
    } catch (error) {
      if (error.status !== 404) throw error;
      this.onMessage('暂未查到原请求，仍保留查询标识；它可能尚未提交，不会自动重发。');
    }
  }
  async cancel() {
    if (!this.active || ['RECOVERING', 'CANCELLING'].includes(this.job.status)) return;
    this.update(await this.api.request('/assistant-jobs/' + this.job.id + '/cancel', 'POST'));
  }
}
