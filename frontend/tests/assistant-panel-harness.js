// Actual SFC setup/template; controlled lifecycle and HTTP, no browser DOM.
import fs from 'node:fs';
import { parse as parseSfc } from '@vue/compiler-sfc';
import { compile } from '@vue/compiler-dom';
import { parse as parseScript } from '@babel/parser';
import * as Vue from 'vue';
import { renderToString } from '@vue/server-renderer';
import { AssistantTask } from '../src/assistant-task.js';
import { AssistantHistory } from '../src/assistant-history.js';
import { sameWorkspace } from '../src/workspace-selection.js';

const { descriptor } = parseSfc(fs.readFileSync(new URL('../src/components/AssistantPanel.vue', import.meta.url), 'utf8'));
let source = descriptor.scriptSetup.content;
const imports = parseScript(source, { sourceType: 'module' }).program.body.filter(n => n.type === 'ImportDeclaration');
const names = imports.flatMap(n => n.specifiers.map(s => s.local.name));
for (const n of imports.slice().reverse()) source = source.slice(0, n.start) + source.slice(n.end);
const instantiate = new Function('deps', 'defineProps', 'defineEmits', 'localStorage', 'setInterval', 'clearInterval',
  `const {${names.join(',')}} = deps;\n${source}\nreturn { task, job, start, refresh, load, running, loadHistory, openHistory, historyState,
    busy, message, error, foreign, names, tools, failureReasons, historyOpen, historyError, historyDate, cancel,
    evidenceInfo, evidenceOpen, candidateStatus, evidenceFor, viewEvidence, requiredTargets, targetStatuses };`);
const template = new Function('Vue', compile(descriptor.template.content, { mode: 'function', prefixIdentifiers: true }).code)(Vue);

export function panel(request, initial = {}, options = {}) {
  const mounts = [], events = [], values = new Map(Object.entries(initial)), calls = [];
  const localStorage = { getItem: k => values.get(k) ?? null, setItem: (k, v) => values.set(k, v), removeItem: k => values.delete(k) };
  const props = Vue.reactive({ api: { request: async (path, method = 'GET', body) => {
    calls.push({ path, method, body }); return request(path, method, body, values);
  } }, root: options.root || 'D:/new-project', capabilities: { assistant_cloud: true, assistant_history: true }, disabled: false });
  const deps = { ...Vue, onMounted: fn => mounts.push(fn), onUnmounted: () => {}, AssistantTask, AssistantHistory, sameWorkspace };
  const state = instantiate(deps, () => props, () => (...args) => events.push(args), localStorage, () => 0, () => {});
  return { ...state, props, events, calls, mount: async () => { for (const fn of mounts) await fn(); await Vue.nextTick(); } };
}

export async function renderPanel(state) {
  const app = Vue.createSSRApp({ props: ['api', 'root', 'capabilities', 'disabled'], setup: () => state, render: template }, state.props);
  app.config.warnHandler = message => { throw new Error(message); };
  return renderToString(app);
}
