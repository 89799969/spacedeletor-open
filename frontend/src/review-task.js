// Checkpoints live on the server. Storage holds only a recovery pointer.
// Transport failures query state; they never automatically replay a mutation.
export class ReviewTask {
  constructor({ api, storage, scanId, candidateId, onState = () => {}, uuid = () => crypto.randomUUID() }) {
    Object.assign(this, { api, storage, scanId, candidateId, onState, uuid });
    this.key = `workspaceReview:${scanId}:${candidateId}`;
    this.state = null;
  }

  update(state) {
    if (state.scan_id !== this.scanId || state.candidate_id !== this.candidateId) {
      throw new Error('核验记录与当前候选项不一致，请重新检查。');
    }
    if (this.state?.id === state.id && this.state.revision > state.revision) return this.state;
    this.state = state;
    this.storage.setItem(this.key, state.id);
    this.onState(state);
    return state;
  }

  async restore() {
    const id = this.storage.getItem(this.key);
    if (!id) return null;
    if (!/^review_[0-9a-f]{32}$/.test(id)) {
      this.storage.removeItem(this.key);
      return null;
    }
    try { return this.update(await this.api.request('/reviews/' + id)); }
    catch (error) {
      if (error.status === 404) { this.storage.removeItem(this.key); return null; }
      throw error;
    }
  }

  async start() {
    if (this.state) return this.state;
    if (await this.restore()) return this.state;
    const requestId = this.uuid();
    const id = 'review_' + requestId.replaceAll('-', '');
    this.storage.setItem(this.key, id);
    try {
      return this.update(await this.api.request('/reviews', 'POST', {
        scan_id: this.scanId, candidate_id: this.candidateId, request_id: requestId,
      }));
    } catch (error) {
      if (error.status && error.status < 500) { this.storage.removeItem(this.key); throw error; }
      const restored = await this.restore();
      if (restored) return restored;
      throw new Error('本次核验未保存，请重新开始。');
    }
  }

  async refresh() { return this.restore(); }

  async command(action, context) {
    await this.start();
    try {
      return this.update(await this.api.request(`/reviews/${this.state.id}/${action}`, 'POST', {
        command_id: this.uuid(), expected_revision: this.state.revision, ...context,
      }, action === 'explain' ? 75000 : 40000));
    } catch (error) {
      // Recover the committed revision on both conflicts and lost responses.
      try { await this.refresh(); } catch { /* Keep the recovery pointer. */ }
      throw error;
    }
  }

  async collect() {
    await this.start();
    // Three tools is the global allowlist; the extra step covers a recovered node.
    for (let step = 0; step < 4 && ['READY', 'INTERRUPTED'].includes(this.state.status); step++) {
      await this.command('advance');
    }
    return this.state;
  }
}
