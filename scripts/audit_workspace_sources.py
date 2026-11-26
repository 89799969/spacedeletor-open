"""Read bounded root manifests and Git directory pointers; never read remotes."""
import argparse
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import tomllib
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.workspace.scanner import PROJECT_MARKERS, is_link
from app.workspace.triage import LOCK_NAMES
from scripts.review_workspace_labels import load_source


def plain_path(path, scope):
    path = Path(os.path.abspath(path))
    if not path.is_relative_to(scope):
        raise ValueError('元数据指向授权范围外；不继续读取')
    for part in (path, *path.parents):
        if part.is_relative_to(scope) and is_link(part):
            raise ValueError('元数据路径含链接；不继续读取')
    return path


def bounded_read(path, scope, maximum):
    path = plain_path(path, scope)
    if not path.is_file() or path.stat().st_size > maximum:
        raise ValueError('元数据不是普通文件或超过读取上限')
    with path.open('rb') as stream:
        data = stream.read(maximum + 1)
    if len(data) > maximum:
        raise ValueError('元数据超过读取上限')
    return data


def repository_common_dir(root, scope):
    for parent in (root, *root.parents):
        if parent == scope or not parent.is_relative_to(scope):
            break
        marker = parent / '.git'
        if not marker.exists():
            continue
        marker = plain_path(marker, scope)
        if marker.is_dir():
            gitdir = marker
        else:
            pointer = bounded_read(marker, scope, 4096).decode('utf-8-sig').strip()
            if not pointer.startswith('gitdir: '):
                raise ValueError('无法识别 Git 指针')
            gitdir = plain_path(parent / pointer[8:], scope)
        if not gitdir.is_dir():
            raise ValueError('Git 指针目标不存在')
        common = gitdir / 'commondir'
        if common.exists():
            pointer = bounded_read(common, scope, 4096).decode('utf-8-sig').strip()
            if not pointer:
                raise ValueError('Git 公共目录指针为空')
            gitdir = plain_path(gitdir / pointer, scope)
        if not gitdir.is_dir():
            raise ValueError('Git 公共元数据目录不存在')
        return str(gitdir)
    return None


def manifest_identity(name, data):
    if name == 'package.json':
        parsed = json.loads(data.decode('utf-8-sig'))
        if not isinstance(parsed, dict):
            raise ValueError('清单根结构不是对象')
        value = parsed.get('name')
    elif name == 'pyproject.toml':
        project = tomllib.loads(data.decode('utf-8-sig')).get('project', {})
        value = project.get('name') if isinstance(project, dict) else None
    elif name == 'pom.xml':
        tree = ET.fromstring(data)
        value = next((child.text for child in tree if child.tag.rsplit('}', 1)[-1] == 'artifactId'), None)
    elif name == 'Cargo.toml':
        package = tomllib.loads(data.decode('utf-8-sig')).get('package', {})
        value = package.get('name') if isinstance(package, dict) else None
    else:
        value = None
    return value.strip()[:200] if isinstance(value, str) and value.strip() else None


def audit(source, scope):
    rows, source_hash = load_source(source)
    scope = Path(os.path.abspath(scope))
    roots = sorted({r['scan_root'] for r in rows if not r['candidate']['eligible']})
    sources = []
    for raw in roots:
        root = Path(os.path.abspath(raw))
        if root == scope or not root.is_relative_to(scope):
            raise ValueError('候选根目录超出授权范围')
        info = {'root': str(root), 'repository_common_dir': None, 'root_manifests': {}, 'identities': [], 'errors': []}
        try:
            plain_path(root, scope)
        except (OSError, ValueError) as exc:
            info['errors'].append({'kind': 'root', 'error_type': type(exc).__name__})
            sources.append(info)
            continue
        try:
            info['repository_common_dir'] = repository_common_dir(root, scope)
        except (OSError, ValueError, UnicodeError) as exc:
            info['errors'].append({'kind': 'git_metadata', 'error_type': type(exc).__name__})
        for name in sorted(PROJECT_MARKERS | LOCK_NAMES):
            path = root / name
            if not path.exists():
                continue
            try:
                raw_manifest = bounded_read(path, scope, 1024 * 1024)
                info['root_manifests'][name] = hashlib.sha256(raw_manifest).hexdigest()
                # Dependency list hashes do not establish project identity.
                identity = manifest_identity(name, raw_manifest)
                if identity:
                    info['identities'].append({'manifest': name, 'name': identity})
            except (OSError, ValueError, UnicodeError, ET.ParseError) as exc:
                info['errors'].append({'kind': name, 'error_type': type(exc).__name__})
        sources.append(info)
    by_repository, by_signature, by_identity = defaultdict(list), defaultdict(list), defaultdict(list)
    for info in sources:
        if info['repository_common_dir']:
            by_repository[os.path.normcase(info['repository_common_dir'])].append(info['root'])
        if info['root_manifests'] and not info['errors']:
            signature = json.dumps(info['root_manifests'], sort_keys=True)
            by_signature[signature].append(info['root'])
        for identity in info['identities']:
            by_identity[(identity['manifest'], identity['name'].casefold())].append(info['root'])
    relationships = []
    for kind, groups, confidence in [('SHARED_GIT_METADATA', by_repository, 'KNOWN_SHARED_REPOSITORY'),
                                      ('IDENTICAL_ROOT_MANIFESTS', by_signature, 'HINT_ONLY'),
                                      ('SHARED_DECLARED_NAME', by_identity, 'HINT_ONLY')]:
        for members in groups.values():
            members = sorted(set(members))
            if len(members) > 1:
                relationships.append({'kind': kind, 'confidence': confidence, 'roots': members})
    return {'schema_version': 1, 'captured_at': datetime.now(timezone.utc).isoformat(),
            'source_dataset_sha256': source_hash, 'authorized_scope': str(scope),
            'operation': 'read_only_bounded_project_metadata', 'sources': sources, 'relationships': relationships,
            'summary': {'advice_roots': len(sources),
                        'roots_with_git_metadata': sum(bool(s['repository_common_dir']) for s in sources),
                        'roots_without_git_metadata': sum(not s['repository_common_dir'] for s in sources),
                        'roots_with_metadata_errors': sum(bool(s['errors']) for s in sources),
                        'known_shared_repository_sets': sum(r['confidence'] == 'KNOWN_SHARED_REPOSITORY' for r in relationships),
                        'possible_same_source_sets': sum(r['confidence'] == 'HINT_ONLY' for r in relationships),
                        'independent_groups_certified': 0},
            'limits': {'manifest_bytes': 1024 * 1024, 'git_pointer_bytes': 4096},
            'notes': ['未读取 Git remote/config、提交内容或源码；根目录清单内容只用于哈希和项目名称，未发送外部。',
                      '共享 Git 公共目录不能当作独立来源；相同清单或项目名称只是待核验线索。',
                      '没有发现同源信号不证明项目独立；手动拷贝和无 Git 项目仍需人工确认。',
                      '嵌套依赖包清单被排除，不用共同依赖制造同源结论。',
                      '这是当前元数据采样，不回填原始扫描或人工标签。']}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('--scope', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists() or args.output.resolve() == args.source.resolve():
        parser.error('不能覆盖已有审计或原始快照')
    report = audit(args.source, args.scope)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(report['summary'], ensure_ascii=False))
