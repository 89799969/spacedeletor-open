import { sameWorkspace } from './workspace-selection.js';
const ACTIVE = new Set(['RECOVERING', 'QUEUED', 'RUNNING', 'CANCELLING']);
const KEY = 'workspacePackageAnalysis';

// One recoverable request pointer. Never replay an uncertain submission.
export class PackageTask {
  constructor({ api, storage, scope, onChange = () => {}, uuid = () => crypto.randomUUID() }) {
    Object.assign(this, { api, storage, scope, onChange, uuid });
    this.state = { job: null, inventory: null, evidence: {}, message: '' };
    this.binding = null;
  }
  get active() { return ACTIVE.has(this.state.job?.status) || (this.state.job?.status === 'COMPLETED'
    && this.own && this.loaded !== this.state.job.id); }
  get own() { return this.binding && this.binding.scan_id === this.scope.scan_id
    && this.binding.candidate_id === this.scope.candidate_id && sameWorkspace(this.binding.root, this.scope.root); }
  emit() { if (!this.disposed) this.onChange({ ...this.state }); }
  dispose() { this.disposed = true; }
  async restore() {
    const raw = this.storage.getItem(KEY);
    if (!raw || this.binding) return;
    try {
      const saved = JSON.parse(raw);
      if (!/^packagejob_[0-9a-f]{32}$/.test(saved.id) || !saved.root || !saved.scan_id || !saved.candidate_id) throw new Error();
      this.binding = saved;
      this.state.job = { id: saved.id, status: 'RECOVERING', root: saved.root };
    } catch { this.storage.removeItem(KEY); return; }
    this.emit();
    await this.refresh();
  }
  async start(unit = null) {
    if (this.submitting || this.active || this.disposed) return;
    this.submitting = true;
    try {
      if (!this.binding) await this.restore();
      if (this.active || this.disposed) return;
      const inventory = this.state.inventory;
      if (unit && (!inventory || !inventory.units.some(row => row.unit_id === unit.unit_id))) {
        throw new Error('包不属于当前已观察页，请重新读取列表。');
      }
      const requestId = this.uuid(), id = 'packagejob_' + requestId.replaceAll('-', '');
      this.binding = { ...this.scope, id, inventory_id: unit ? inventory.id : null, unit_id: unit?.unit_id || null };
      this.storage.setItem(KEY, JSON.stringify(this.binding));
      this.state.job = { id, root: this.scope.root, status: 'RECOVERING' };
      this.state.message = '';
      this.emit();
      try {
        const job = await this.api.request('/package-jobs', 'POST', { request_id: requestId,
          scan_id: this.scope.scan_id, candidate_id: this.scope.candidate_id,
          inventory_id: this.binding.inventory_id, unit_id: this.binding.unit_id });
        if (this.disposed) return;
        this.acceptJob(job);
      } catch (error) {
        if (this.disposed) return;
        if (error.status && error.status < 500) {
          this.storage.removeItem(KEY); this.binding = null; this.state.job = null; this.emit();
          throw error;
        }
        this.state.message = '提交结果暂不确定，已保留原请求；只查询，不重发。';
      }
      await this.refresh();
    } finally { this.submitting = false; }
  }
  acceptJob(job) {
    const b = this.binding;
    if (!b || job.id !== b.id || !sameWorkspace(job.root, b.root)
        || job.scan_id !== b.scan_id || job.candidate_id !== b.candidate_id
        || (job.inventory_id || null) !== b.inventory_id || (job.unit_id || null) !== b.unit_id) {
      throw new Error('包分析记录与原请求范围不匹配。');
    }
    if (this.state.job?.id === job.id && this.state.job.updated_at > job.updated_at) return false;
    this.state.job = job; this.emit();
    return true;
  }
  async refresh() {
    if (this.refreshing) return this.refreshing;
    this.refreshing = this._refresh().finally(() => { this.refreshing = null; });
    return this.refreshing;
  }
  async _refresh() {
    if (!this.binding || this.disposed) return;
    const b = this.binding;
    let job;
    try { job = await this.api.request('/package-jobs/' + b.id); }
    catch (error) {
      if (error.status !== 404) throw error;
      this.state.message = '原请求暂未查到，仍保留查询标识，不自动重新提交。';
      this.emit(); return;
    }
    if (this.disposed || this.binding !== b) return;
    if (!this.acceptJob(job)) return;
    this.state.message = '';
    if (!this.own) {
      this.state.message = '这是其他扫描范围的原记录；已保留当前选择，完成后可开始当前分析。';
      this.emit(); return;
    }
    if (job.status !== 'COMPLETED' || this.loaded === b.id) return;
    const result = await this.api.request('/package-jobs/' + b.id + '/result');
    if (this.disposed || this.binding !== b) return;
    if (!sameWorkspace(result.root, this.scope.root) || result.scan_id !== this.scope.scan_id
        || result.candidate_id !== this.scope.candidate_id || result.cleanup_authorization !== false) {
      throw new Error('包分析结果范围或权限不匹配。');
    }
    if (b.unit_id) {
      if (result.inventory_id !== b.inventory_id || result.unit_id !== b.unit_id) throw new Error('包证据与原单元不匹配。');
      if (!this.state.inventory) await this.page(0, b.inventory_id);
      if (this.disposed) return;
      this.state.evidence = { ...this.state.evidence, [b.unit_id]: result };
    } else {
      this.acceptPage(result);
      this.state.evidence = {};
    }
    this.loaded = b.id; this.emit();
  }
  acceptPage(page) {
    if (!sameWorkspace(page.root, this.scope.root) || page.scan_id !== this.scope.scan_id
        || page.candidate_id !== this.scope.candidate_id || page.cleanup_authorization !== false
        || !Array.isArray(page.units) || new Set(page.units.map(row => row.unit_id)).size !== page.units.length) {
      throw new Error('包列表不属于当前候选。');
    }
    this.state.inventory = page;
  }
  async page(offset, inventoryId = this.state.inventory?.id) {
    if (!inventoryId || this.disposed) return;
    const page = await this.api.request('/package-inventories/' + inventoryId + '?offset=' + offset + '&limit=20');
    if (this.disposed) return;
    if (page.id !== inventoryId) throw new Error('发现记录标识不匹配。');
    this.acceptPage(page); this.emit();
  }
  async cancel() {
    if (!this.binding || !this.active || this.state.job?.status === 'RECOVERING') return;
    const job = await this.api.request('/package-jobs/' + this.binding.id + '/cancel', 'POST');
    if (!this.disposed) this.acceptJob(job);
  }
}
