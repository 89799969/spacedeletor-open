// Execute the actual SFC setup with Vue reactivity and controlled lifecycle/HTTP.
// This is integration behavior coverage, not a DOM/native-window rendering test.
import fs from 'node:fs';
import { parse as parseSfc } from '@vue/compiler-sfc';
import { parse as parseScript } from '@babel/parser';
import { computed, nextTick, ref, watch } from 'vue';
import { WorkspaceApi } from '../src/workspace-api.js';
import { ScanTask } from '../src/scan-task.js';

const source = fs.readFileSync(new URL('../src/components/WorkspacePanel.vue', import.meta.url), 'utf8');
const { descriptor } = parseSfc(source);
let setup = descriptor.scriptSetup.content;
const imports = parseScript(setup, { sourceType: 'module' }).program.body.filter(node => node.type === 'ImportDeclaration');
const names = imports.flatMap(node => node.specifiers.map(specifier => specifier.local.name));
for (const node of imports.slice().reverse()) setup = setup.slice(0, node.start) + setup.slice(node.end);
const helperUrl = new URL('../src/workspace-selection.js', import.meta.url);
const helpers = fs.existsSync(helperUrl) ? await import(helperUrl.href) : {};
const instantiate = new Function('deps', 'window', 'localStorage', 'setInterval', 'clearInterval',
  `const { ${names.join(', ')} } = deps;\n${setup}\nreturn { root, scan, plan, startScan, inspectMore, scanJob, selected, handled, statusNames, canExecute,
    loadAssistantResult, assistantCandidateIds, assistantOnly, visible, page, chooseWorkspace };`);

export function memoryStorage(initial = {}) {
  const values = new Map(Object.entries(initial));
  return { getItem: key => values.get(key) ?? null, setItem: (key, value) => values.set(key, String(value)),
    removeItem: key => values.delete(key) };
}

export function panel({ href = 'http://127.0.0.1:1420/', storage = memoryStorage(), request }) {
  const mounts = [], calls = [], replacements = [];
  const window = { location: { href, search: new URL(href).search },
    history: { state: { retained: true }, replaceState(state, title, value) {
      replacements.push(value);
      window.location.href = new URL(value, window.location.href).href;
      window.location.search = new URL(window.location.href).search;
    } } };
  class TestApi extends WorkspaceApi {
    constructor(options) {
      super({ ...options, fetcher: async (url, options) => {
        const path = new URL(url, window.location.href).pathname;
        calls.push({ path, method: options.method || 'GET' });
        const result = await request(path, options);
        return { status: result.status || 200, ok: !result.status || result.status < 400,
          json: async () => result.data };
      } });
    }
  }
  const deps = { computed, nextTick, ref, watch, onMounted: fn => mounts.push(fn), onUnmounted: () => {},
    isTauri: () => false, invoke: () => { throw new Error('Native interaction is disabled in this harness'); },
    EvidenceReview: {}, AssistantPanel: {}, PackageAnalysis: {}, WorkspaceApi: TestApi, ScanTask, ...helpers };
  for (const name of names) if (!(name in deps)) throw new Error('Harness dependency missing: ' + name);
  const state = instantiate(deps, window, storage, () => 0, () => {});
  return { ...state, storage, window, calls, replacements, mount: async () => { for (const fn of mounts) await fn(); } };
}

export const session = { data: { session_token: 'artificial-session', capabilities: {
  scan_jobs: true, review_sessions: true, content_bound_plans: true } } };
