export class WorkspaceApi {
  constructor({ fetcher = (...args) => globalThis.fetch(...args), onConnection = () => {}, base = 'http://127.0.0.1:8000/api/v1/workspace', resolveBase } = {}) {
    this.fetcher = fetcher;
    this.onConnection = onConnection;
    this.base = base;
    this.resolveBase = resolveBase;
    this.token = '';
    this.connecting = null;
    this.capabilities = {};
  }

  async fetchJson(path, options = {}, timeout = 15000) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeout);
    let response;
    try {
      response = await this.fetcher(this.base + path, { ...options, signal: controller.signal });
      const data = await response.json();
      if (!response.ok) {
        const error = new Error(typeof data.detail === 'string' ? data.detail : '请求参数无效，请检查输入');
        error.status = response.status;
        throw error;
      }
      return data;
    } catch (error) {
      if (!error.status) {
        this.onConnection(false);
        throw new Error(error.name === 'AbortError'
          ? (path.endsWith('/execute')
            ? '等待服务响应超时。清理操作可能仍在进行，请刷新回执确认结果。'
            : path === '/plans' && options.method === 'POST'
              ? '计划内容仍可能在核验，请先查看最近计划，不要重复提交。'
              : '等待服务响应超时。检查可能仍在进行，请稍后重试或缩小工作区。')
          : '无法连接本地服务。请启动后端，再点击重新连接。');
      }
      throw error;
    } finally {
      clearTimeout(timer);
    }
  }

  async connect() {
    if (this.connecting) return this.connecting;
    this.connecting = Promise.resolve().then(async () => {
      if (this.resolveBase) this.base = await this.resolveBase();
      return this.fetchJson('/session');
    }).then(data => {
      this.token = data.session_token;
      this.capabilities = data.capabilities || {};
      this.onConnection(true);
      return data;
    }).catch(error => {
      this.onConnection(false);
      throw error;
    }).finally(() => { this.connecting = null; });
    return this.connecting;
  }

  async request(path, method = 'GET', body, timeout = 15000, refreshed = false) {
    if (!this.token) await this.connect();
    try {
      const data = await this.fetchJson(path, {
        method,
        headers: { 'Content-Type': 'application/json', 'X-Workspace-Session': this.token },
        ...(body === undefined ? {} : { body: JSON.stringify(body) }),
      }, timeout);
      this.onConnection(true);
      return data;
    } catch (error) {
      // A 403 from the session guard occurs before the operation. Renew once.
      // Transport failures and other errors never replay a mutation.
      if (error.status === 403) {
        this.token = '';
        this.onConnection(false);
        if (!refreshed) {
          await this.connect();
          return this.request(path, method, body, timeout, true);
        }
      }
      throw error;
    }
  }
}
