import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { parse as parseSfc } from '@vue/compiler-sfc';
import { parse as parseJs } from '@babel/parser';
import { compile } from '@vue/compiler-dom';
import * as Vue from 'vue';
import { renderToString } from '@vue/server-renderer';

import { formatBytes, formatDateTime, formatNumber } from '../src/utils/format.js';
import {
  getCategoryMeta,
  getCloudStatusMeta,
  getNodeKindMeta,
  getRecommendationMeta,
} from '../src/utils/labels.js';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const fileDetailsPath = path.resolve(__dirname, '../src/components/FileDetails.vue');

const FILE_DETAILS_PROP_KEYS = [
  'node',
  'nodeDetails',
  'isLoadingDetails',
  'isAnalyzing',
  'cloudAuthorized',
  'isInDraft',
  'savedDecision',
];

function mountFileDetails(initialProps) {
  const source = fs.readFileSync(fileDetailsPath, 'utf8');
  const { descriptor } = parseSfc(source);
  const compiled = compile(descriptor.template.content, { mode: 'function', prefixIdentifiers: true });
  const templateFn = new Function('Vue', compiled.code)(Vue);

  let setupBody = descriptor.scriptSetup.content;
  const imports = parseJs(setupBody, { sourceType: 'module' }).program.body.filter(n => n.type === 'ImportDeclaration');
  const importedNames = imports.flatMap(n => n.specifiers.map(s => s.local.name));
  for (const n of imports.slice().reverse()) {
    setupBody = setupBody.slice(0, n.start) + setupBody.slice(n.end);
  }

  const parsedSetup = parseJs(setupBody, { sourceType: 'module' });
  const declaredNames = new Set();
  for (const stmt of parsedSetup.program.body) {
    if (stmt.type === 'VariableDeclaration') {
      for (const decl of stmt.declarations) {
        if (decl.id?.name) declaredNames.add(decl.id.name);
      }
    } else if (stmt.type === 'FunctionDeclaration' && stmt.id?.name) {
      declaredNames.add(stmt.id.name);
    }
  }

  const returnNames = Array.from(new Set([...importedNames, ...declaredNames])).join(', ');
  const deps = {
    ...Vue,
    AppIcon: { props: ['name', 'size'], template: '<svg :data-icon="name"></svg>' },
    formatBytes,
    formatDateTime,
    formatNumber,
    getCategoryMeta,
    getCloudStatusMeta,
    getNodeKindMeta,
    getRecommendationMeta,
  };

  const reactiveProps = Vue.reactive({
    nodeDetails: null,
    isLoadingDetails: false,
    isAnalyzing: false,
    cloudAuthorized: false,
    isInDraft: false,
    savedDecision: null,
    ...initialProps,
  });
  const events = [];
  const instantiate = new Function(
    'deps',
    'defineProps',
    'defineEmits',
    `const { ${importedNames.join(', ')} } = deps;\n${setupBody}\nreturn { ${returnNames} };`
  );

  const setupState = instantiate(
    deps,
    () => reactiveProps,
    () => (...args) => events.push(args)
  );

  async function renderSnapshot() {
    let rootVNode = null;
    const emitListeners = {
      onClose: (...a) => events.push(['close', ...a]),
      onToggleDraft: (...a) => events.push(['toggle-draft', ...a]),
      onSaveDecision: (...a) => events.push(['save-decision', ...a]),
      onRequestAnalysis: (...a) => events.push(['request-analysis', ...a]),
      onEnableCloud: (...a) => events.push(['enable-cloud', ...a]),
    };
    const app = Vue.createSSRApp(
      {
        components: { AppIcon: deps.AppIcon },
        props: FILE_DETAILS_PROP_KEYS,
        emits: ['close', 'toggle-draft', 'save-decision', 'request-analysis', 'enable-cloud'],
        setup: () => setupState,
        render(...args) {
          rootVNode = templateFn.apply(this, args);
          return rootVNode;
        },
      },
      { ...reactiveProps, ...emitListeners }
    );
    const html = await renderToString(app);
    return { html, vnode: rootVNode };
  }

  return {
    props: reactiveProps,
    setupState,
    events,
    renderSnapshot,
    renderHtml: async () => (await renderSnapshot()).html,
  };
}

// Mirrors native <details> visibility: closed <details> only expose their <summary> on first screen.
function extractVisibleFirstScreen(html) {
  return html.replace(/<details\b([^>]*)>([\s\S]*?)<\/details>/g, (full, attrs, inner) => {
    if (/\bopen\b/.test(attrs)) return full;
    const summaryMatch = inner.match(/<summary\b[\s\S]*?<\/summary>/);
    return summaryMatch ? summaryMatch[0] : '';
  });
}

function findVNodes(vnode, predicate, acc = []) {
  if (!vnode || typeof vnode !== 'object') return acc;
  if (Array.isArray(vnode)) {
    for (const child of vnode) findVNodes(child, predicate, acc);
    return acc;
  }
  if (predicate(vnode)) acc.push(vnode);
  if (Array.isArray(vnode.children)) {
    for (const child of vnode.children) findVNodes(child, predicate, acc);
  }
  return acc;
}

function vnodeText(vnode) {
  if (vnode == null) return '';
  if (typeof vnode === 'string' || typeof vnode === 'number') return String(vnode);
  if (Array.isArray(vnode)) return vnode.map(vnodeText).join('');
  if (typeof vnode === 'object') return vnodeText(vnode.children);
  return '';
}

test('FileDetails shows brief summary first above primary actions and collapses details/facts/AI by default', async () => {
  const fullSummary =
    '这是前端项目的依赖包缓存目录，包含 npm 安装的第三方库代码。它通常可以依据同级目录中的 package.json 重新生成，但在离线环境或存在手工补丁时恢复代价较高。此外目录内可能混有本地构建脚本生成的临时文件，清理前需确认当前分支不再使用。';
  const fullImpact =
    '移除后相关子项目在重新安装依赖前将无法启动本地开发服务器或打包。若网络受限或私有仓库不可达，重新安装可能会耗时较长。';

  const { renderHtml, events } = mountFileDetails({
    node: { id: 12, name: 'node_modules', relative_path: 'apps/web/node_modules', kind: 'dir', size_bytes: 2048000 },
    nodeDetails: {
      session_id: 'sess-1',
      generation: 1,
      node_id: 12,
      kind: 'dir',
      size_bytes: 2048000,
      bytes_read: 4096,
      coverage: 'PARTIAL',
      category: 'dependency',
      summary: fullSummary,
      origin: '同级目录存在 package.json 与 package-lock.json',
      cleanup_impact: fullImpact,
      recovery: '在 apps/web 执行 npm ci 尝试恢复',
      recommendation: 'CONSIDER_CLEANUP',
      facts: [
        { id: 'E1', text: '包含 320 个文件' },
        { id: 'E2', text: '同级发现 package-lock.json' },
      ],
      evidence_refs: ['E1', 'E2'],
      previews: [{ name: 'package.json', scope: '文件开头抽样', text: '{"name":"web"}', bytes_read: 14, truncated: false }],
      children: [{ name: '.vite', kind: 'dir', size_bytes: 1024 }],
      cloud: { status: 'COMPLETED', model: 'deepseek-chat', total_tokens: 420, http_status: 200, latency_ms: 810 },
    },
    isLoadingDetails: false,
    isAnalyzing: false,
    cloudAuthorized: false,
    isInDraft: false,
    savedDecision: null,
  });

  const html = await renderHtml();
  const firstScreen = extractVisibleFirstScreen(html);

  // Brief summary appears BEFORE primary actions
  const idxSummary = firstScreen.indexOf('简要总结');
  const idxAction = firstScreen.indexOf('加入待清理');
  assert.ok(idxSummary !== -1 && idxAction !== -1 && idxSummary < idxAction, 'Brief summary must appear above primary actions');

  // First screen shows brief summary, brief impact, Chinese recommendation badge, and compact AI status entry
  assert.ok(firstScreen.includes('这是什么'));
  assert.ok(firstScreen.includes('处理影响'));
  assert.ok(firstScreen.includes('可考虑清理'));
  assert.ok(firstScreen.includes('这是前端项目的依赖包缓存目录'));
  assert.ok(firstScreen.includes('移除后相关子项目在重新安装依赖前将无法启动本地开发服务器或打包'));
  assert.ok(firstScreen.includes('AI 解释与追问') && firstScreen.includes('云端已完成'));
  assert.ok(!firstScreen.includes('清理前需确认当前分支不再使用'), 'Long merged summary tail must not spill onto first screen');
  assert.ok(!firstScreen.includes('若网络受限或私有仓库不可达'), 'Long cleanup impact tail must not spill onto first screen');
  assert.ok(!firstScreen.includes('安全可删'), 'Must never fabricate 安全可删');

  // First screen keeps primary actions and omits detailed/facts/AI technical noise & disabled input
  assert.ok(firstScreen.includes('本次保留') && firstScreen.includes('持续保留'));
  assert.ok(!firstScreen.includes('同级目录存在 package.json 与 package-lock.json'));
  assert.ok(!firstScreen.includes('在 apps/web 执行 npm ci 尝试恢复'));
  assert.ok(!firstScreen.includes('包含 320 个文件'));
  assert.ok(!firstScreen.includes('deepseek-chat'));
  assert.ok(!firstScreen.includes('420'));
  assert.ok(!firstScreen.includes('HTTP：200'));
  assert.ok(!firstScreen.includes('绝不外传文件'));
  assert.ok(!firstScreen.includes('<input'), 'Disabled AI input must not render on first screen');

  // All 3 disclosure panels default collapsed with aria-expanded="false"
  const detailsTags = html.match(/<details\b[^>]*>/g) || [];
  assert.equal(detailsTags.length, 3);
  assert.ok(detailsTags.every(tag => !/\bopen\b/.test(tag)), 'All <details> must be closed by default');
  const ariaAttrs = html.match(/aria-expanded="(true|false)"/g) || [];
  assert.deepEqual(ariaAttrs, ['aria-expanded="false"', 'aria-expanded="false"', 'aria-expanded="false"']);

  // Full original content and technical fields remain preserved inside collapsible panels
  assert.ok(html.includes(fullSummary), 'Full summary must be preserved in expandable area');
  assert.ok(html.includes(fullImpact), 'Full cleanup_impact must be preserved in expandable area');
  assert.ok(html.includes('同级目录存在 package.json 与 package-lock.json'));
  assert.ok(html.includes('在 apps/web 执行 npm ci 尝试恢复'));
  assert.ok(html.includes('包含 320 个文件'));
  assert.ok(html.includes('deepseek-chat'));
  assert.ok(html.includes('420'));
  assert.equal(events.length, 0);
});

test('Expanding disclosure sections updates aria-expanded and emits zero requests or auto-authorization', async () => {
  const { setupState, events, renderSnapshot } = mountFileDetails({
    node: { id: 20, name: 'app.log', relative_path: 'logs/app.log', kind: 'file', size_bytes: 8192 },
    nodeDetails: {
      node_id: 20,
      summary: '应用运行日志。第二句说明记录了启动参数。第三句说明末尾含报错堆栈，完整排查需查看样本。',
      origin: '本地服务输出日志',
      cleanup_impact: '移除后会丢失历史排障上下文。',
      recovery: '只能从回收站恢复',
      recommendation: 'NEEDS_REVIEW',
      facts: [{ id: 'E1', text: '开头样本含 2 行 ERROR' }],
    },
    cloudAuthorized: false,
  });

  const snapBefore = await renderSnapshot();
  const detailsBefore = findVNodes(snapBefore.vnode, n => n.type === 'details');
  assert.equal(detailsBefore.length, 3);
  assert.equal(setupState.briefSummary.value.truncated, true);
  assert.ok(setupState.briefSummary.value.text.length < setupState.summary.value.length);

  // Trigger native toggle handlers directly as browser <details> does
  for (const dNode of detailsBefore) {
    assert.equal(typeof dNode.props.onToggle, 'function');
    dNode.props.onToggle({ target: { open: true } });
  }
  await Vue.nextTick();

  assert.equal(setupState.detailOpen.value, true);
  assert.equal(setupState.factsOpen.value, true);
  assert.equal(setupState.aiOpen.value, true);
  assert.equal(events.length, 0, 'Expanding sections must NEVER emit request-analysis or enable-cloud');

  const { html: htmlOpen } = await renderSnapshot();
  const ariaAttrs = htmlOpen.match(/aria-expanded="(true|false)"/g) || [];
  assert.deepEqual(ariaAttrs, ['aria-expanded="true"', 'aria-expanded="true"', 'aria-expanded="true"']);
  assert.equal((htmlOpen.match(/<details\b[^>]*\bopen\b/g) || []).length, 3);
});

test('Switching node.id or scope resets disclosure and unsent question without flashing old node details; same-node updates keep open sections', async () => {
  const { props, setupState, renderHtml } = mountFileDetails({
    node: { id: 10, name: 'cache', relative_path: 'apps/a/cache', kind: 'dir', size_bytes: 1024 },
    nodeDetails: {
      session_id: 's1',
      generation: 1,
      node_id: 10,
      summary: '旧节点 A 的缓存总结',
      cleanup_impact: '清理后需重新构建',
      recommendation: 'CONSIDER_CLEANUP',
      facts: [{ id: 'E1', text: '旧节点事实' }],
      unknowns: ['旧节点的额外确认事项'],
    },
    cloudAuthorized: true,
  });

  // Expand all sections and type an unsent follow-up question
  setupState.advisoriesOpen.value = true;
  setupState.detailOpen.value = true;
  setupState.factsOpen.value = true;
  setupState.aiOpen.value = true;
  setupState.customQuestion.value = '删除后会丢失本地缓存吗？';

  // Same node analysis update (e.g., cloud analysis completes) must NOT collapse user's open sections
  props.nodeDetails = {
    session_id: 's1',
    generation: 1,
    node_id: 10,
    summary: '旧节点 A 的更新后云端总结。第二句说明可安全重建的依赖条件。第三句补充说明额外细节。',
    cleanup_impact: '清理后需重新构建',
    recommendation: 'CONSIDER_CLEANUP',
    facts: [{ id: 'E1', text: '旧节点事实' }],
    unknowns: ['旧节点的额外确认事项'],
    cloud: { status: 'COMPLETED', model: 'deepseek-chat', total_tokens: 150 },
  };
  await Vue.nextTick();
  assert.equal(setupState.advisoriesOpen.value, true);
  assert.equal(setupState.detailOpen.value, true);
  assert.equal(setupState.factsOpen.value, true);
  assert.equal(setupState.aiOpen.value, true);
  assert.equal(setupState.customQuestion.value, '删除后会丢失本地缓存吗？');

  // Switch to a different node.id while nodeDetails still temporarily holds node 10
  props.node = { id: 11, name: 'notes.txt', relative_path: 'docs/notes.txt', kind: 'file', size_bytes: 256 };
  await Vue.nextTick();

  assert.equal(setupState.advisoriesOpen.value, false, 'Switching node.id must collapse advisory section');
  assert.equal(setupState.detailOpen.value, false, 'Switching node.id must collapse detail section');
  assert.equal(setupState.factsOpen.value, false, 'Switching node.id must collapse facts section');
  assert.equal(setupState.aiOpen.value, false, 'Switching node.id must collapse AI section');
  assert.equal(setupState.customQuestion.value, '', 'Switching node.id must clear unsent follow-up question');

  const htmlMismatched = await renderHtml();
  assert.ok(!htmlMismatched.includes('旧节点 A 的更新后云端总结'), 'Previous node summary must NEVER flash for new node');
  assert.ok(!htmlMismatched.includes('旧节点事实'), 'Previous node facts must NEVER flash for new node');
  assert.ok(htmlMismatched.includes('未读取') && htmlMismatched.includes('暂未获取到该对象的分析摘要'));

  // Load root node id=1 in scope s1, open AI section, then switch scope to s2 with same node id=1
  props.node = { id: 1, name: 'root', relative_path: '', kind: 'dir', size_bytes: 5000 };
  props.nodeDetails = { session_id: 's1', generation: 1, node_id: 1, summary: '作用域 s1 根目录', recommendation: 'KEEP' };
  await Vue.nextTick();
  setupState.aiOpen.value = true;
  setupState.customQuestion.value = '未发送追问';

  props.nodeDetails = { session_id: 's2', generation: 1, node_id: 1, summary: '作用域 s2 根目录', recommendation: 'NEEDS_REVIEW' };
  await Vue.nextTick();
  assert.equal(setupState.aiOpen.value, false, 'Switching scope session_id must reset disclosure state');
  assert.equal(setupState.customQuestion.value, '', 'Switching scope session_id must reset unsent question');
});

test('First screen distinguishes protection, stale analysis, advisory checks and loading/cloud states', async () => {
  const { props, events, renderHtml, renderSnapshot } = mountFileDetails({
    node: { id: 30, name: 'src', relative_path: 'src', kind: 'dir', size_bytes: 4096 },
    nodeDetails: {
      node_id: 30,
      summary: '',
      recommendation: '',
      analysis_stale: true,
      historical_recommendation: 'CONSIDER_CLEANUP',
      blockers: ['命中系统核心源码保护规则'],
      warnings: ['目录在扫描后有修改'],
      unknowns: ['尚未确认是否被其他工程引用', '未检查隐藏配置文件'],
      cloud: { status: 'FAILED', model: 'deepseek-chat', total_tokens: null, http_status: 502, error: '上游网关超时 502' },
    },
    isLoadingDetails: false,
    cloudAuthorized: false,
  });

  const { html, vnode } = await renderSnapshot();
  const firstScreen = extractVisibleFirstScreen(html);

  assert.ok(firstScreen.includes('受保护，不能移入回收站'), 'Blocker alert must appear on first screen');
  assert.ok(firstScreen.includes('历史解释已过期，需复核'), 'Stale alert must appear on first screen');
  assert.ok(firstScreen.includes('清理前建议确认（2 项）'));
  assert.ok(firstScreen.includes('另有 1 条提醒'));
  assert.ok(!firstScreen.includes('尚未确认是否被其他工程引用'));
  assert.ok(firstScreen.includes('暂无用途摘要'), 'Missing summary must show truthful placeholder');
  assert.ok(firstScreen.includes('待核对'), 'Missing recommendation maps to 待核对');
  assert.ok(firstScreen.includes('云端失败'), 'Cloud FAILED status must be visible on AI entry');

  // Detailed blocker list, raw error, HTTP status and historical recommendation stay collapsed inside <details>
  assert.ok(!firstScreen.includes('命中系统核心源码保护规则'));
  assert.ok(!firstScreen.includes('上游网关超时 502'));
  assert.ok(!firstScreen.includes('HTTP：502'));
  assert.ok(html.includes('命中系统核心源码保护规则'));
  assert.ok(html.includes('上游网关超时 502'));
  assert.ok(html.includes('可考虑清理'));

  const [advisories] = findVNodes(vnode, n => n.type === 'details' && n.props?.class.includes('advisory-disclosure'));
  advisories.props.onToggle({ target: { open: true } });
  await Vue.nextTick();
  const expanded = extractVisibleFirstScreen(await renderHtml());
  assert.match(expanded, /清理前建议确认（2 项）[\s\S]*尚未确认是否被其他工程引用[\s\S]*未检查隐藏配置文件[\s\S]*目录在扫描后有修改[\s\S]*actions-row/);
  assert.equal(events.length, 0, 'Reading advisory checks must not trigger requests or modify the draft');

  // Loading state hides summary/actions cleanly
  props.isLoadingDetails = true;
  await Vue.nextTick();
  const loadingHtml = await renderHtml();
  assert.ok(loadingHtml.includes('正在读取受限本地样本与元数据'));
  assert.ok(!loadingHtml.includes('受保护，不能移入回收站'));

  // Cloud unauthorized with no cloud record yet
  props.isLoadingDetails = false;
  props.nodeDetails = { node_id: 30, summary: '本地规则摘要', recommendation: 'KEEP', cloud: null };
  await Vue.nextTick();
  const unauthFirstScreen = extractVisibleFirstScreen(await renderHtml());
  assert.ok(unauthFirstScreen.includes('云端未授权'));
});

test('Explicit AI and primary action controls emit parent-compatible events only on explicit invocation', async () => {
  const { props, setupState, events, renderSnapshot } = mountFileDetails({
    node: { id: 42, name: 'build', relative_path: 'apps/api/build', kind: 'dir', size_bytes: 65536 },
    nodeDetails: {
      node_id: 42,
      summary: '构建输出目录',
      cleanup_impact: '移除后需重新编译',
      recommendation: 'CONSIDER_CLEANUP',
      cloud: null,
    },
    isLoadingDetails: false,
    isAnalyzing: false,
    cloudAuthorized: false,
    isInDraft: false,
    savedDecision: null,
  });

  // Primary action buttons emit expected payloads
  const snap1 = await renderSnapshot();
  const buttons1 = findVNodes(snap1.vnode, n => n.type === 'button');
  const draftBtn = buttons1.find(b => vnodeText(b).includes('加入待清理'));
  const keepOnceBtn = buttons1.find(b => vnodeText(b).includes('本次保留'));
  const keepPathBtn = buttons1.find(b => vnodeText(b).includes('持续保留'));
  const enableCloudBtn = buttons1.find(b => vnodeText(b).includes('开启云端理解'));
  const localRefreshBtn = buttons1.find(b => vnodeText(b).includes('刷新本地分析'));

  draftBtn.props.onClick();
  keepOnceBtn.props.onClick();
  keepPathBtn.props.onClick();
  localRefreshBtn.props.onClick();
  enableCloudBtn.props.onClick();

  // Blocked while cloudAuthorized=false
  setupState.customQuestion.value = '安全吗';
  setupState.handleAskQuestion();
  setupState.handleStartCloudAnalysis();

  assert.deepEqual(events, [
    ['toggle-draft', props.node],
    ['save-decision', { action: 'keep_once', node: props.node }],
    ['save-decision', { action: 'keep_path', node: props.node }],
    ['request-analysis', { nodeId: 42, question: '', cloudMode: 'disabled' }],
    ['enable-cloud'],
  ]);

  // Now authorize cloud and invoke explicit cloud explanation & question
  events.length = 0;
  props.cloudAuthorized = true;
  await Vue.nextTick();

  const snap2 = await renderSnapshot();
  const buttons2 = findVNodes(snap2.vnode, n => n.type === 'button');
  const startCloudBtn = buttons2.find(b => vnodeText(b).includes('生成云端解释'));
  const askBtn = buttons2.find(b => vnodeText(b).includes('提问'));

  startCloudBtn.props.onClick();
  setupState.customQuestion.value = '清理后会影响构建缓存吗？';
  askBtn.props.onClick();

  assert.deepEqual(events, [
    ['request-analysis', { nodeId: 42, question: '', cloudMode: 'content' }],
    ['request-analysis', { nodeId: 42, question: '清理后会影响构建缓存吗？', cloudMode: 'content' }],
  ]);
  assert.equal(setupState.customQuestion.value, '', 'Question input must clear after submit');
  assert.equal(setupState.detailOpen.value, true, 'Triggering cloud explanation auto-opens detailed view');
});

test('FileDetails enforces scrollable container CSS, deduplicates non-truncated prose, and supports quick-question chips', async () => {
  const explorerCss = fs.readFileSync(path.resolve(__dirname, '../src/components/SpaceExplorer.vue'), 'utf8');
  const detailsCss = fs.readFileSync(fileDetailsPath, 'utf8');
  assert.match(explorerCss, /\.details-region\s*\{[^}]*height:\s*100%[^}]*overflow:\s*hidden/s);
  assert.match(detailsCss, /\.details-panel\s*\{[^}]*height:\s*100%[^}]*overflow:\s*hidden/s);
  assert.match(detailsCss, /\.details-scroll\s*\{[^}]*overflow-y:\s*auto[^}]*display:\s*block/s);

  const shortSummary = '这是 pnpm 全局缓存目录，存放共享依赖包副本。';
  const shortImpact = '清理后下次安装前端依赖需重新联网下载。';
  const { setupState, events, renderHtml } = mountFileDetails({
    node: { id: 88, name: 'pnpm-store', relative_path: 'pnpm-store', kind: 'dir', size_bytes: 10485760 },
    nodeDetails: {
      node_id: 88,
      kind: 'dir',
      size_bytes: 10485760,
      allocated_bytes: 10485760,
      summary: shortSummary,
      origin: '识别到 pnpm-store/v3 结构',
      cleanup_impact: shortImpact,
      recovery: '后续执行 pnpm install 会自动重新下载',
      recommendation: 'CONSIDER_CLEANUP',
      unknowns: [],
      warnings: [],
      facts: [{ id: 'E1', text: '占用空间 10.00 MiB' }],
      cloud: { status: 'COMPLETED', model: 'deepseek-flash', total_tokens: 180 },
    },
    cloudAuthorized: true,
  });

  const html = await renderHtml();
  // Equal allocated_bytes does not clutter header with redundant 磁盘分配
  assert.ok(!html.includes('磁盘分配'), 'Equal physical allocation should not repeat size in header');
  // Non-truncated summary is not duplicated inside <dl class="prose-kv">
  assert.ok(!html.includes('<dt>完整说明</dt>'), 'Short summary already shown in brief card must not repeat in Detailed section');
  // Inline AI echo card renders inside AI disclosure so user sees AI output right where they clicked
  assert.ok(html.includes('ai-result-card'));

  // Quick-question chip triggers cloud explanation and opens detail disclosure
  setupState.detailOpen.value = false;
  setupState.handleQuickQuestion('这是哪个软件产生的？');
  assert.equal(setupState.detailOpen.value, true);
  assert.deepEqual(events, [
    ['request-analysis', { nodeId: 88, question: '这是哪个软件产生的？', cloudMode: 'content' }],
  ]);
});
