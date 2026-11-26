import { sameWorkspace } from './workspace-selection.js';
const validId = value => typeof value === 'string' && /^assistant_[a-f0-9]{32}$/.test(value);
export class AssistantHistory {
  constructor({ api, onChange = () => {} }) {
    Object.assign(this, { api, onChange });
    this.generation = 0;
    this.reset('');
  }
  publish() { this.onChange({ root: this.root, items: [...this.items], nextCursor: this.nextCursor, busy: this.busy }); }
  reset(root) {
    this.generation++; this.root = root; this.items = []; this.nextCursor = null; this.busy = false;
    this.publish();
  }
  async load(root, more = false) {
    root = root.trim();
    if (!root || this.busy) return;
    if (more && (!sameWorkspace(root, this.root) || !this.nextCursor)) return;
    if (!more) this.reset(root);
    const generation = this.generation, cursor = more ? this.nextCursor : null;
    this.busy = true; this.publish();
    try {
      const page = await this.api.request('/assistant-jobs?root_path=' + encodeURIComponent(root)
        + '&limit=10' + (cursor ? '&cursor=' + encodeURIComponent(cursor) : ''));
      if (generation !== this.generation) return;
      if (!sameWorkspace(page.root, root) || page.execution_authorization !== false
        || !Array.isArray(page.jobs) || page.jobs.length > 10
        || !(page.next_cursor == null || typeof page.next_cursor === 'string' && page.next_cursor.length <= 512)
        || page.jobs.some(row => !validId(row.id) || typeof row.task_preview !== 'string'
          || row.task_preview.length > 320 || typeof row.status !== 'string'
          || !Number.isFinite(row.created_at))) {
        throw new Error('历史记录与当前工作区不匹配，请刷新后重试。');
      }
      if (cursor && page.next_cursor === cursor) throw new Error('历史分页未推进，请刷新记录。');
      const items = page.jobs;
      if (new Set(items.map(row => row.id)).size !== items.length) throw new Error('历史分页重复，请刷新记录。');
      this.items = items; this.nextCursor = page.next_cursor; this.publish();
    } finally {
      if (generation === this.generation) { this.busy = false; this.publish(); }
    }
  }
}
