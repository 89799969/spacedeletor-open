/**
 * Space API client for Unified Space Management.
 * Reuses WorkspaceApi session token or acquires /api/v1/space/session directly.
 */
export class SpaceApi {
  constructor({ workspaceApi, base, resolveBase, fetcher, onConnection } = {}) {
    this.workspaceApi = workspaceApi || null;
    this._explicitBase = base;
    this._resolveBase = resolveBase;
    this._fetcher = fetcher || (typeof fetch !== 'undefined' ? (...args) => globalThis.fetch(...args) : null);
    this.onConnection = typeof onConnection === 'function' ? onConnection : () => {};
    this.token = (workspaceApi && typeof workspaceApi.token === 'string' && workspaceApi.token) || null;
    this._handshaken = Boolean(this.token);
    this._connecting = null;
  }

  get base() {
    if (this._explicitBase) return this._explicitBase;
    if (this.workspaceApi && this.workspaceApi.base) {
      const wBase = this.workspaceApi.base.replace(/\/+$/, '');
      if (/\/api\/v1\/workspace$/.test(wBase)) {
        return wBase.replace(/\/api\/v1\/workspace$/, '/api/v1/space');
      }
      return wBase.replace(/\/workspace$/, '/space');
    }
    return '/api/v1/space';
  }

  async getBase() {
    if (this._explicitBase) return this._explicitBase;
    if (this._resolveBase) {
      const resolved = await this._resolveBase();
      if (!resolved || typeof resolved !== 'string' || !resolved.trim()) {
        throw new Error('Native address resolution returned empty address');
      }
      const trimmed = resolved.trim().replace(/\/+$/, '');
      if (/\/api\/v1\/workspace$/.test(trimmed)) {
        return trimmed.replace(/\/api\/v1\/workspace$/, '/api/v1/space');
      }
      if (/\/workspace$/.test(trimmed)) {
        return trimmed.replace(/\/workspace$/, '/space');
      }
      if (/\/api\/v1\/space$/.test(trimmed) || /\/space$/.test(trimmed)) {
        return trimmed;
      }
      if (/\/api\/v1$/.test(trimmed)) {
        return `${trimmed}/space`;
      }
      return `${trimmed}/api/v1/space`;
    }
    return this.base;
  }

  get fetcher() {
    if (this.workspaceApi && this.workspaceApi.fetcher) {
      return this.workspaceApi.fetcher;
    }
    return this._fetcher;
  }

  _extractToken(result) {
    if (typeof result === 'string' && result.trim()) {
      return result.trim();
    }
    if (result && typeof result === 'object' && typeof result.session_token === 'string' && result.session_token.trim()) {
      return result.session_token.trim();
    }
    if (this.workspaceApi && typeof this.workspaceApi.token === 'string' && this.workspaceApi.token.trim()) {
      return this.workspaceApi.token.trim();
    }
    return '';
  }

  _invalidateToken() {
    this.token = null;
    this._handshaken = false;
    if (this.workspaceApi && typeof this.workspaceApi === 'object' && 'token' in this.workspaceApi) {
      this.workspaceApi.token = '';
    }
  }

  async connect() {
    if (typeof this.token === 'string' && this.token) {
      return this.token;
    }
    if (this._connecting) {
      return this._connecting;
    }

    this._connecting = Promise.resolve().then(async () => {
      if (this.workspaceApi && typeof this.workspaceApi.connect === 'function') {
        const res = await this.workspaceApi.connect();
        const extracted = this._extractToken(res);
        if (!extracted) {
          throw new Error('未能从工作区客户端获取有效的会话令牌');
        }
        this.token = extracted;
        this._handshaken = true;
        this.onConnection(true);
        return this.token;
      }

      const resolvedBase = await this.getBase();
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 15000);
      try {
        const resp = await this.fetcher(resolvedBase + '/session', {
          method: 'GET',
          signal: controller.signal,
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) {
          const err = new Error(typeof data?.detail === 'string' ? data.detail : `连接本地服务失败 (${resp.status})`);
          err.status = resp.status;
          throw err;
        }
        const tok = this._extractToken(data);
        this.token = tok || '';
        this._handshaken = true;
        this.onConnection(true);
        return this.token;
      } catch (err) {
        if (!err.status) {
          this.onConnection(false);
          if (err.name === 'AbortError') {
            const timeoutErr = new Error('连接本地服务超时，请确认后端运行状态后重试。');
            timeoutErr.isTimeout = true;
            throw timeoutErr;
          }
          if (err.message && /Native|empty address|未能|无效/.test(err.message)) {
            throw err;
          }
          const netErr = new Error('无法连接本地服务，请启动后端后重试。');
          netErr.isNetworkError = true;
          throw netErr;
        }
        throw err;
      } finally {
        clearTimeout(timer);
      }
    }).catch((err) => {
      this.onConnection(false);
      throw err;
    }).finally(() => {
      this._connecting = null;
    });

    return this._connecting;
  }

  _buildTimeoutError(path) {
    let msg = '等待本地服务响应超时，请稍后重试。';
    if (path.includes('/execution-jobs')) {
      msg = '执行提交响应超时。清理操作可能仍在进行，请通过刷新或查看回执核对结果，切勿盲目重复提交。';
    } else if (path.includes('/preview-jobs')) {
      msg = '生成回收计划超时。核验任务可能仍在后台进行，请稍后刷新查看，不要重复提交。';
    } else if (path.includes('/analysis-jobs')) {
      msg = '内容理解请求超时。后台分析可能仍在进行，请稍后重新查看详情，避免重复触发调用。';
    } else if (path.includes('/scan-jobs')) {
      msg = '发起扫描请求超时。任务可能已在后台启动，请先检查运行中任务。';
    }
    const err = new Error(msg);
    err.name = 'AbortError';
    err.isTimeout = true;
    return err;
  }

  async _request(path, method = 'GET', body = null, timeout = 15000, retriedAuth = false, externalSignal = null) {
    if (!this.token && this.workspaceApi && typeof this.workspaceApi.token === 'string' && this.workspaceApi.token) {
      this.token = this.workspaceApi.token;
      this._handshaken = true;
    }
    if (!this.token && !this._handshaken) {
      await this.connect();
    }

    const upperMethod = String(method || 'GET').toUpperCase();
    const resolvedBase = await this.getBase();

    const controller = new AbortController();
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, timeout);
    const onExternalAbort = () => controller.abort();
    if (externalSignal) {
      if (externalSignal.aborted) {
        clearTimeout(timer);
        const cancelErr = new Error('请求已取消');
        cancelErr.isCancelled = true;
        throw cancelErr;
      }
      externalSignal.addEventListener('abort', onExternalAbort, { once: true });
    }

    const headers = {
      'X-Workspace-Session': this.token,
      'X-Space-Session': this.token,
    };
    if (body !== null && body !== undefined) {
      headers['Content-Type'] = 'application/json';
    }

    try {
      const resp = await this.fetcher(resolvedBase + path, {
        method: upperMethod,
        headers,
        body: body !== null && body !== undefined ? JSON.stringify(body) : null,
        signal: controller.signal,
      });

      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        if (resp.status === 403) {
          this._invalidateToken();
          this.onConnection(false);
          // Only safe idempotent GET reads renew session and retry once; writes never blindly replay.
          if (upperMethod === 'GET' && !retriedAuth) {
            await this.connect();
            return this._request(path, upperMethod, body, timeout, true, externalSignal);
          }
          const detail = typeof data?.detail === 'string' ? data.detail : '会话授权已失效，请重试（未重放写入操作）';
          const authErr = new Error(detail);
          authErr.status = 403;
          authErr.isAuthError = true;
          throw authErr;
        }
        const err = new Error(typeof data?.detail === 'string' ? data.detail : `请求失败 (${resp.status})`);
        err.status = resp.status;
        err.detail = data?.detail;
        throw err;
      }

      this.onConnection(true);
      if (data && typeof data === 'object' && data.job_id && !data.id) {
        data.id = data.job_id;
      }
      return data;
    } catch (err) {
      if (err && err.status) {
        throw err;
      }
      if (externalSignal && externalSignal.aborted && !timedOut) {
        const cancelErr = new Error('请求已取消');
        cancelErr.isCancelled = true;
        throw cancelErr;
      }
      if (err && err.name === 'AbortError') {
        throw this._buildTimeoutError(path);
      }
      this.onConnection(false);
      const netErr = new Error('无法连接本地服务，请确认后端已启动或稍后重试。');
      netErr.isNetworkError = true;
      netErr.cause = err;
      throw netErr;
    } finally {
      clearTimeout(timer);
      if (externalSignal) {
        externalSignal.removeEventListener('abort', onExternalAbort);
      }
    }
  }

  async listVolumes() {
    return this._request('/volumes');
  }

  async listSessions() {
    return this._request('/sessions');
  }

  async getSession(sessionId) {
    return this._request(`/sessions/${sessionId}`);
  }

  async deleteSession(sessionId) {
    return this._request(`/sessions/${sessionId}`, 'DELETE', null, 30000);
  }

  async createSession(requestId, rootPath, goalBytes = null) {
    return this._request('/sessions', 'POST', {
      request_id: requestId,
      root_path: rootPath,
      goal_bytes: goalBytes,
    });
  }

  async startScanJob(sessionId, requestId, mode = 'full_metadata') {
    return this._request(`/sessions/${sessionId}/scan-jobs`, 'POST', {
      request_id: requestId,
      mode,
    });
  }

  async getJob(jobId, { timeout } = {}) {
    const job = await this._request(`/jobs/${jobId}`, 'GET', null, timeout);
    if (job && typeof job === 'object' && job.metrics && !job.result) {
      job.result = job.metrics;
    }
    return job;
  }

  async getJobByRequest(sessionId, requestId, { operation = null } = {}) {
    const params = new URLSearchParams();
    if (operation) params.set('operation', operation);
    const qs = params.toString() ? `?${params.toString()}` : '';
    const job = await this._request(`/sessions/${sessionId}/jobs/by-request/${requestId}${qs}`);
    if (job && typeof job === 'object' && job.metrics && !job.result) {
      job.result = job.metrics;
    }
    return job;
  }

  async getActiveJobs() {
    const data = await this._request('/jobs/active');
    if (data && Array.isArray(data.jobs)) {
      for (const job of data.jobs) {
        if (job && typeof job === 'object' && job.metrics && !job.result) {
          job.result = job.metrics;
        }
      }
    }
    return data;
  }

  async cancelAllJobs() {
    return this._request('/jobs/cancel-all', 'POST');
  }

  async cancelJob(jobId) {
    return this._request(`/jobs/${jobId}/cancel`, 'POST');
  }

  async pauseJob(jobId) {
    return this._request(`/jobs/${jobId}/pause`, 'POST');
  }

  async resumeJob(jobId) {
    return this._request(`/jobs/${jobId}/resume`, 'POST');
  }

  async getOverview(sessionId, generation = null) {
    const q = generation != null ? `?generation=${generation}` : '';
    return this._request(`/sessions/${sessionId}/overview${q}`);
  }

  async listEntries(
    sessionId,
    {
      generation = null,
      parentId = null,
      kind = null,
      sort = 'size_desc',
      q = null,
      cursor = null,
      limit = 50,
      signal = null,
    } = {}
  ) {
    const params = new URLSearchParams();
    if (generation != null) params.set('generation', generation);
    if (parentId != null) params.set('parent_id', parentId);
    if (kind) params.set('kind', kind);
    if (sort) params.set('sort', sort);
    if (q && String(q).trim()) params.set('q', String(q).trim());
    if (cursor) params.set('cursor', cursor);
    if (limit) params.set('limit', limit);
    return this._request(`/sessions/${sessionId}/entries?${params.toString()}`, 'GET', null, 15000, false, signal);
  }

  async startRecognitionJob(sessionId, requestId, mode = 'semantic_boundary', generation = null) {
    return this._request(`/sessions/${sessionId}/recognition-jobs`, 'POST', {
      request_id: requestId,
      mode,
      generation,
    });
  }

  async listUnits(
    sessionId,
    {
      generation = null,
      offset = 0,
      limit = 50,
      category = null,
      q = null,
      convergeProjects = false,
      signal = null,
    } = {}
  ) {
    const params = new URLSearchParams();
    if (generation != null) params.set('generation', generation);
    if (offset) params.set('offset', offset);
    if (limit) params.set('limit', limit);
    if (category && category !== 'all') params.set('category', category);
    if (q && String(q).trim()) params.set('q', String(q).trim());
    if (convergeProjects) params.set('converge_projects', 'true');
    return this._request(`/sessions/${sessionId}/units?${params.toString()}`, 'GET', null, 15000, false, signal);
  }

  async updatePolicy(sessionId, { requestId, expectedRevision, addExclude = [], removeExclude = [], addKeep = [], removeKeep = [] }) {
    return this._request(`/sessions/${sessionId}/policy`, 'POST', {
      request_id: requestId,
      expected_revision: expectedRevision,
      add_exclude: addExclude,
      remove_exclude: removeExclude,
      add_keep: addKeep,
      remove_keep: removeKeep,
    });
  }

  async getNodeDetails(sessionId, nodeId, { signal = null } = {}) {
    return this._request(`/sessions/${sessionId}/nodes/${nodeId}/details`, 'GET', null, 15000, false, signal);
  }

  async startAnalysisJob(sessionId, { requestId, nodeId, cloudMode = 'disabled', question = '' }) {
    return this._request(`/sessions/${sessionId}/analysis-jobs`, 'POST', {
      request_id: requestId,
      node_id: nodeId,
      cloud_mode: cloudMode,
      question,
    });
  }

  async getDraft(sessionId) {
    return this._request(`/sessions/${sessionId}/draft`);
  }

  async saveDecisions(sessionId, { requestId, action, nodeIds = [] }) {
    return this._request(`/sessions/${sessionId}/decisions`, 'POST', {
      request_id: requestId,
      action,
      node_ids: nodeIds,
    });
  }

  async createPreviewJob(sessionId, { requestId, generation, nodeIds, policyRevision, budgetGib = null, background = false }) {
    return this._request(`/sessions/${sessionId}/preview-jobs`, 'POST', {
      request_id: requestId,
      generation,
      node_ids: nodeIds,
      policy_revision: policyRevision,
      authorization: 'user_selection',
      budget_gib: budgetGib,
      background,
    }, 30000);
  }

  async listSessionPlans(sessionId, limit = 20) {
    return this._request(`/sessions/${sessionId}/plans?limit=${limit}`);
  }

  async getPlan(planId) {
    return this._request(`/plans/${planId}`);
  }

  async approvePlan(planId, { requestId, expectedRevision }) {
    return this._request(`/plans/${planId}/approval`, 'POST', {
      request_id: requestId,
      expected_revision: expectedRevision,
      approved: true,
    });
  }

  async executePlan(planId, { requestId, approvalToken, expectedRevision, simulateRecycler = false, background = false }) {
    return this._request(`/plans/${planId}/execution-jobs`, 'POST', {
      request_id: requestId,
      approval_token: approvalToken,
      expected_revision: expectedRevision,
      simulate_recycler: simulateRecycler,
      background,
    }, 30000);
  }

  async cancelPlan(planId) {
    return this._request(`/plans/${planId}/cancel`, 'POST');
  }

  async openRecycleBin() {
    return this._request('/recycle-bin/open', 'POST');
  }
}
