// UI scope comparison only; the backend remains responsible for path security.
export function sameWorkspace(left, right) {
  const normalize = value => {
    const path = String(value || '').trim();
    if (/^[a-z]:[\\/]/i.test(path) || /^[\\/]{2}/.test(path)) {
      return path.replaceAll('\\', '/').replace(/\/+$/, '').toLowerCase();
    }
    return path.replace(/\/+$/, '') || (path === '/' ? '/' : '');
  };
  return normalize(left) === normalize(right);
}

export class WorkspaceSelection {
  constructor({ storage, href, replaceUrl }) {
    Object.assign(this, { storage, replaceUrl });
    this.url = new URL(href);
    const saved = storage.getItem('workspaceRoot') || '';
    const requested = this.url.searchParams.get('workspace')?.trim();
    this.root = requested || saved;
    if (requested) this.persist(requested, !sameWorkspace(requested, saved));
  }

  persist(root, changed = false) {
    this.root = root.trim();
    this.storage.setItem('workspaceRoot', this.root);
    if (changed) {
      this.storage.removeItem('workspaceScanResultId');
      this.storage.removeItem('workspaceScanResultRoot');
      this.storage.removeItem('workspaceIntentJobId');
    }
    return this.root;
  }

  choose(root) {
    this.persist(root, !sameWorkspace(root, this.root));
    // Consume the launch override, retaining unrelated query parameters and hash.
    // Never publish the newly selected local path in URL history.
    if (this.url.searchParams.has('workspace')) {
      this.url.searchParams.delete('workspace');
      this.replaceUrl(this.url.href);
    }
    return this.root;
  }

  observeJob(job) {
    const bound = this.storage.getItem('workspaceIntentJobId');
    if (!job || ['FAILED', 'CANCELLED', 'INTERRUPTED'].includes(job.status)) {
      this.storage.removeItem('workspaceIntentJobId');
      return null;
    }
    if (!job.root || (this.root && !sameWorkspace(job.root, this.root) && bound !== job.id)) return null;
    if (['RECOVERING', 'QUEUED', 'RUNNING', 'CANCELLING'].includes(job.status)) {
      this.storage.setItem('workspaceIntentJobId', job.id);
    }
    return this.persist(job.root);
  }

  acceptSnapshot(snapshot, job = null) {
    if (!snapshot?.id || !snapshot.root) return false;
    if (job?.root && !sameWorkspace(job.root, snapshot.root)) return false;
    const bound = job?.id && this.storage.getItem('workspaceIntentJobId') === job.id;
    if (this.root && !sameWorkspace(this.root, snapshot.root) && !bound) return false;
    this.persist(snapshot.root);
    this.storage.setItem('workspaceScanResultId', snapshot.id);
    this.storage.setItem('workspaceScanResultRoot', snapshot.root);
    if (job) this.storage.removeItem('workspaceIntentJobId');
    return true;
  }

  cachedScanId() {
    const cachedRoot = this.storage.getItem('workspaceScanResultRoot');
    if (cachedRoot && this.root && !sameWorkspace(cachedRoot, this.root)) return null;
    return this.storage.getItem('workspaceScanResultId');
  }
}
