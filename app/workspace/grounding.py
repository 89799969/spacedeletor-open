"""Verify model-selected field/value claims; render prose from trusted templates.

Equality establishes consistency with a bounded tool observation, never the
truth of arbitrary prose, completeness of inspection, or cleanup authority.
"""
from __future__ import annotations

from copy import deepcopy

from app.workspace.scanner import ARTIFACT_NAMES

SCHEMA_VERSION = 2
MAX_CLAIMS = 8
CLAIM_FIELDS = {
    'scan': ('kind', 'size_bytes', 'file_count', 'eligible'),
    'project_manifest': ('status', 'inspected_manifest', 'build_declared', 'build_verified',
                         'custom_output', 'local_dependencies'),
    'dependency_locks': ('status', 'lock_names', 'reinstall_verified'),
    'bytecode_sources': ('status', 'entries', 'matched_sources', 'missing_sources', 'other_entries',
                         'source_versions_verified'),
}
MANIFESTS = {'package.json', 'Cargo.toml', 'pom.xml', 'pyproject.toml'}
LOCKS = {'package-lock.json', 'pnpm-lock.yaml', 'yarn.lock', 'Cargo.lock'}
BOOL_TEXT = {
    'eligible': ('程序已取得计划资格证据；执行仍需单独确认。', '程序尚未取得计划资格证据。'),
    'build_declared': ('已观察到构建入口声明；尚不能据此证明当前产物可重建。',
                       '本工具未找到构建入口声明；不代表项目无法构建。'),
    'build_verified': ('工具记录了重建验证结果。', '尚未验证当前产物可重建。'),
    'custom_output': ('在已解析清单中观察到自定义构建设置。', '在已检查的清单字段中未观察到自定义构建设置。'),
    'local_dependencies': ('在已检查的依赖声明中观察到本地依赖。',
                           '在已检查的依赖声明中未观察到本地依赖；未验证安装恢复。'),
    'reinstall_verified': ('工具记录了安装恢复验证结果。', '尚未验证依赖安装恢复。'),
    'source_versions_verified': ('工具记录了源码版本验证结果。', '尚未验证源码与字节码的版本对应关系。'),
}
COUNTS = {'size_bytes': '扫描时目录大小为 {} 字节。', 'file_count': '扫描时文件数为 {}。',
          'entries': '字节码工具检查了 {} 个直接条目。', 'matched_sources': '{} 项有原位置源码；版本尚未核对。',
          'missing_sources': '{} 项缺失原位置源码。', 'other_entries': '{} 项属于其他内容。'}


def _same_value(left, right):
    # In Python True == 1 and False == 0. Evidence claims must preserve types.
    if type(left) is not type(right):
        return False
    if type(left) is list:
        return len(left) == len(right) and all(_same_value(a, b) for a, b in zip(left, right))
    return left == right


def _render(tool, field, value, observed):
    if field == 'status':
        options = {'UNAVAILABLE': '本项工具证据未取得，不能据此推断可重建。'}
        if tool == 'project_manifest':
            options.update(OBSERVED='已完成受限项目清单检查。', NO_PROJECT='本工具未定位到所属项目清单。')
        elif tool == 'bytecode_sources':
            options.update(OBSERVED='已完成受限字节码源码对应检查。', NOT_APPLICABLE='字节码检查不适用于该目录。')
        if type(value) is not str or value not in options:
            raise ValueError('不支持的证据状态')
        return options[value]
    if field == 'inspected_manifest':
        if value is None:
            return '未解析受支持的项目清单。'
        if type(value) is not str or value not in MANIFESTS:
            raise ValueError('不支持的清单名称')
        return f'已解析受限清单 {value}；没有执行其中的命令。'
    if field in BOOL_TEXT:
        if value is None and field in {'local_dependencies', 'custom_output'}:
            return '本工具尚未核对本地依赖声明。' if field == 'local_dependencies' else '本工具尚未核对自定义构建设置。'
        if type(value) is not bool:
            raise ValueError('证据布尔值类型不允许')
        if field == 'local_dependencies' and observed.get('inspected_manifest') != 'package.json':
            raise ValueError('本工具未检查此类清单的本地依赖')
        if field == 'custom_output' and observed.get('inspected_manifest') not in {'Cargo.toml', 'pom.xml'}:
            raise ValueError('本工具未检查此类清单的自定义构建设置')
        return BOOL_TEXT[field][0 if value else 1]
    if field in COUNTS:
        if type(value) is not int or value < 0:
            raise ValueError('证据计数类型不允许')
        return COUNTS[field].format(value)
    if field == 'lock_names':
        if type(value) is not list or any(type(v) is not str or v not in LOCKS for v in value):
            raise ValueError('不支持的锁文件名称')
        return ('已观察到锁文件：' + '、'.join(value) + '；未验证安装恢复。') if value else '未发现本工具支持的依赖锁文件。'
    if field == 'kind' and type(value) is str and value in ARTIFACT_NAMES:
        return f'扫描记录的目录类型为 {value}；类型本身不证明可清理。'
    raise ValueError('不支持的证据字段')


def grounded_output(output, facts, missing):
    required, allowed = {'decision', 'claims', 'questions'}, {'decision', 'claims', 'questions', 'citations'}
    if (type(output) is not dict or not required.issubset(output) or not set(output).issubset(allowed)
            or output['decision'] != 'REVIEW'):
        raise ValueError('模型必须返回结构化声明，不能返回自由文本结论')
    claims, questions = output['claims'], output['questions']
    if type(claims) is not list or not 1 <= len(claims) <= MAX_CLAIMS:
        raise ValueError('模型声明数量不允许')
    if type(questions) is not list or len(questions) > 2 or any(type(q) is not str or q not in missing for q in questions):
        raise ValueError('模型问题不符合已知背景')
    by_id = {f['id']: f for f in facts}
    if len(by_id) != len(facts):
        raise ValueError('事实 ID 存在歧义')
    seen, rendered = set(), []
    for claim in claims:
        if type(claim) is not dict or set(claim) != {'fact_id', 'field', 'value'}:
            raise ValueError('声明格式不允许')
        fact_id, field = claim['fact_id'], claim['field']
        if type(fact_id) is not str or type(field) is not str or fact_id not in by_id or (fact_id, field) in seen:
            raise ValueError('声明引用不存在或重复')
        fact = by_id[fact_id]
        if field not in CLAIM_FIELDS.get(fact['tool'], ()) or field not in fact['value']:
            raise ValueError('声明字段未被此工具观察到')
        actual = fact['value'][field]
        if not _same_value(claim['value'], actual):
            raise ValueError('声明值与工具观察不一致')
        text = _render(fact['tool'], field, actual, fact['value'])
        seen.add((fact_id, field))
        rendered.append({'fact_id': fact_id, 'field': field, 'value': deepcopy(actual), 'text': text})
    citations = list(dict.fromkeys(c['fact_id'] for c in rendered))
    if 'citations' in output:
        declared = output['citations']
        if type(declared) is not list or any(type(c) is not str for c in declared) or set(declared) != set(citations):
            raise ValueError('引用必须对应实际声明')
    return {'schema_version': SCHEMA_VERSION, 'grounding_status': 'VERIFIED_TOOL_VALUES',
            'claims': rendered, 'reason': ' '.join(c['text'] for c in rendered), 'citations': citations,
            'questions': list(dict.fromkeys(questions + missing)),
            'scope': '声明逐项匹配工具记录，文字由程序生成；不证明工具检查范围外的事实，也不授予清理资格。'}


def public_report(report):
    """Hide legacy unverified prose without rewriting historical stored data."""
    if report and report.get('model_explanation') and report['model_explanation'].get('schema_version') != SCHEMA_VERSION:
        return {**report, 'model_explanation': None, 'legacy_model_explanation_hidden': True}
    return report
