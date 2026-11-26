"""Grade a finite review rubric separately from field/value grounding.

This measures whether selected claims address named evidence gaps, not whether
the directory is reproducible, the tools are complete, or an explanation helps.
"""
from __future__ import annotations

RUBRIC_VERSION = 1
TOPIC_HINT = {
    'build': ['project_manifest: build_verified (or status when unavailable/no project)',
              'dependency_locks: reinstall_verified (or status when unavailable)',
              'also include observed local_dependencies=true / custom_output=true'],
    'bytecode': ['bytecode_sources: missing_sources, other_entries, source_versions_verified',
                 'or status when the inventory is unavailable'],
}


def explanation_coverage(explanation, facts, kind):
    """Consume already-grounded claims and all mandatory local observations."""
    if explanation is None:
        return None
    selected = {(claim['fact_id'], claim['field']) for claim in explanation['claims']}
    by_tool = {fact['tool']: fact for fact in facts if fact['tool'] != 'scan'}
    checks = []

    def require(topic, text, tool, field):
        fact = by_tool.get(tool)
        fact_id = fact['id'] if fact else None
        # A missing tool/field never counts as covered, even if a caller passes
        # stale claims. The normal caller has already checked exact values.
        covered = bool(fact and field in fact['value'] and (fact_id, field) in selected)
        checks.append({'id': topic, 'text': text, 'fact_id': fact_id,
                       'field': field, 'covered': covered})

    if kind == '__pycache__':
        inventory = by_tool.get('bytecode_sources', {}).get('value', {})
        if inventory.get('status') != 'OBSERVED':
            require('source_inspection', '源码对应检查是否取得证据', 'bytecode_sources', 'status')
        else:
            require('missing_sources', '是否存在缺失原位置源码的条目', 'bytecode_sources', 'missing_sources')
            require('other_entries', '目录是否含有其他内容', 'bytecode_sources', 'other_entries')
            require('source_versions', '源码与字节码版本是否已核对', 'bytecode_sources', 'source_versions_verified')
    else:
        manifest = by_tool.get('project_manifest', {}).get('value', {})
        field = 'status' if manifest.get('status') in {'UNAVAILABLE', 'NO_PROJECT'} else 'build_verified'
        require('build_verification', '当前产物是否已验证重建，或清单证据是否缺失', 'project_manifest', field)
        locks = by_tool.get('dependency_locks', {}).get('value', {})
        field = 'status' if locks.get('status') == 'UNAVAILABLE' else 'reinstall_verified'
        require('dependency_restore', '依赖安装恢复是否已验证，或锁文件证据是否缺失', 'dependency_locks', field)
        if manifest.get('local_dependencies') is True:
            require('local_dependencies', '已观察到的本地依赖是否说明', 'project_manifest', 'local_dependencies')
        if manifest.get('custom_output') is True:
            require('custom_output', '已观察到的自定义构建设置是否说明', 'project_manifest', 'custom_output')

    covered = sum(check['covered'] for check in checks)
    return {'rubric_version': RUBRIC_VERSION, 'status': 'COMPLETE' if covered == len(checks) else 'PARTIAL',
            'covered_count': covered, 'required_count': len(checks), 'checks': checks,
            'scope': '仅检查预定义关键证据点是否被解释提及；不证明可重建、工具完备或用户收益，也不授予清理资格。'}
