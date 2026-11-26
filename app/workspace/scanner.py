from __future__ import annotations

import hashlib
import json
import os
import stat
from collections import deque
import copy
from pathlib import Path
from app.workspace.progress import ScanControl
from app.workspace.evidence_io import EvidenceReader, EvidenceReadLimit, EvidenceChanged, decode_json

ARTIFACT_NAMES = {"node_modules", "__pycache__", "target", "dist", "build", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
PROJECT_MARKERS = {"package.json", "Cargo.toml", "pyproject.toml", "setup.py", "requirements.txt", "pom.xml", "go.mod"}
MAX_ENTRIES = 100_000


class EvidenceError(ValueError):
    pass


class ScanLimitExceeded(EvidenceError):
    partial = None


class ScanSlice:
    """A fair per-candidate allowance sharing the measured global budget."""
    def __init__(self, parent, limit):
        self.parent, self.limit = parent, limit
        self.visited = self.enumerated = 0
        self.progress = parent.progress
        self.evidence_budget = parent.evidence_budget
        self.context_hashes = parent.context_hashes

    def checkpoint(self):
        self.parent.checkpoint()

    def phase(self, *args):
        self.parent.phase(*args)

    def emit(self, **kwargs):
        self.parent.emit(**kwargs)

    def visit(self, *args, **kwargs):
        if self.visited >= self.limit:
            raise ScanLimitExceeded('本目录已达到本轮分配额度，可按需深入检查')
        self.parent.visit(*args, **kwargs)
        self.visited += 1

    def enumerate(self):
        if self.enumerated >= self.limit:
            raise ScanLimitExceeded('本目录已达到本轮分配额度，可按需深入检查')
        self.parent.enumerate()
        self.enumerated += 1


def directory_entries(directory, control=None):
    # Stream enumeration, checking cancellation between entries rather than
    # materializing an entire large directory before a cancellation checkpoint.
    with os.scandir(directory) as entries:
        for entry in entries:
            if control:
                control.checkpoint()
                control.enumerate()
            yield Path(entry.path)


def is_link(path: Path, info=None) -> bool:
    info = path.lstat() if info is None else info
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def environment_boundary(path: Path) -> bool:
    """Do not infer disposable project artifacts from installed Python packages."""
    return path.name.casefold() == 'site-packages' or (path / 'pyvenv.cfg').is_file()


def checked_path(root: Path, raw: str | Path) -> Path:
    """Check every component before resolution, including Windows junctions."""
    path = Path(os.path.abspath(raw))
    if not path.is_relative_to(root) or path == root:
        raise EvidenceError("目标必须位于所选工作区内，且不能是工作区本身")
    for part in [root, *reversed(list(path.parents)) , path]:
        if part == root or part.is_relative_to(root):
            if is_link(part):
                raise EvidenceError("目标路径包含符号链接或目录联接，需手动处理")
    return path


def validate_root(raw: str | Path) -> Path:
    root = Path(os.path.abspath(raw))
    if not root.is_dir():
        raise EvidenceError("请选择存在的开发工作区目录")
    for part in [root, *root.parents]:
        if is_link(part):
            raise EvidenceError("工作区路径不能包含符号链接或目录联接")
        if environment_boundary(part):
            raise EvidenceError("请选择项目根目录；虚拟环境与 site-packages 安装目录不参与清理扫描")
    if root == Path(root.anchor):
        raise EvidenceError("请选择具体项目目录，不支持整盘清理")
    for variable in ("WINDIR", "ProgramFiles", "ProgramFiles(x86)"):
        value = os.environ.get(variable)
        if value and root.is_relative_to(Path(os.path.abspath(value))):
            raise EvidenceError("系统与程序安装目录不属于开发工作区")
    return root


def snapshot(root: Path, target: Path, control=None, *, count_entries=True) -> dict:
    target = checked_path(root, target)
    rows, total_size, file_count = [], 0, 0
    stack = [iter([target])]
    try:
        while stack:
            try:
                path = next(stack[-1])
            except StopIteration:
                stack.pop()
                continue
            if control:
                control.checkpoint()
            info = path.lstat()
            if is_link(path, info):
                raise EvidenceError("目标包含链接，无法证明可以安全重建")
            if control and count_entries and path != target:
                control.visit(path, file_size=info.st_size if stat.S_ISREG(info.st_mode) else None)
            rows.append([str(path.relative_to(target)), info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino])
            if len(rows) > MAX_ENTRIES:
                raise ScanLimitExceeded("目标超过单次完整快照额度")
            if stat.S_ISDIR(info.st_mode):
                if path.name == ".git":
                    raise EvidenceError("目标包含 Git 仓库，可能有本地修改")
                stack.append(directory_entries(path, control))
            elif stat.S_ISREG(info.st_mode):
                total_size += info.st_size
                file_count += 1
            else:
                raise EvidenceError("目标包含非普通文件")
    except ScanLimitExceeded as exc:
        exc.partial = {'size_bytes': total_size, 'file_count': file_count}
        raise
    finally:
        for iterator in stack:
            if hasattr(iterator, 'close'):
                iterator.close()
    digest = hashlib.sha256(json.dumps(sorted(rows), ensure_ascii=False).encode()).hexdigest()
    return {"fingerprint": digest, "size_bytes": total_size, "file_count": file_count}


def project_for(root: Path, target: Path) -> Path | None:
    for parent in target.parents:
        if parent != root and not parent.is_relative_to(root):
            break
        if any((parent / name).is_file() for name in PROJECT_MARKERS):
            return parent
    return None


def evidence_for(root: Path, target: Path, control=None, *, registry=None, snap=None, evidence_budget=None) -> dict:
    """Only positively established caches can enter executable plans."""
    project = project_for(root, target)
    reader = EvidenceReader(evidence_budget if evidence_budget is not None else getattr(control,'evidence_budget',None),control)
    evidence = []
    kind, eligible = target.name, False
    if project:
        evidence.append(f"所属项目：{project}")
    owned_record = registry.get(target) if registry else None
    owned_digest = None
    if owned_record:
        try:
            owned_digest, receipt = registry.verify(target, snap, control)
            if Path(receipt['project']) != project or not Path(receipt['project']).is_relative_to(root):
                raise EvidenceError('受管理构建记录不属于所选项目范围')
            eligible = True
            evidence.append('受管理 Cargo 构建成功；输出目录、完整内容哈希与清单记录均已核验')
            evidence.append('构建缓存含编译产物；确认前请另存需要保留或发布的文件')
        except (OSError, ValueError, KeyError, TypeError) as exc:
            eligible = False
            evidence.append(f'受管理构建记录不能放行：{exc}')
    elif project and kind == "__pycache__":
        for path in directory_entries(target, control):
            if not (path.is_file() and path.suffix == ".pyc"
                    and (target.parent / (path.name.split(".")[0] + ".py")).is_file()):
                eligible = False
                break
            eligible = True
        evidence.append("字节码对应的源文件均存在；运行代码时可重新生成" if eligible else "存在非字节码、嵌套内容或缺失源文件，保留")
    elif project and kind in {".pytest_cache", ".mypy_cache", ".ruff_cache"}:
        marker = {".pytest_cache": "pytest", ".mypy_cache": "mypy", ".ruff_cache": "ruff"}[kind]
        tag = target / "CACHEDIR.TAG"
        prefix = b'Signature: 8a477f597d28d172789f06886806bc55'
        eligible = tag.is_file() and reader.prefix(checked_path(root,tag),len(prefix))==prefix
        evidence.append(f"{marker} 缓存标识已核验" if eligible else "缺少有效缓存标识，保留")
    elif project and kind == "node_modules" and target.parent == project:
        manifest = project / "package.json"
        locks = [name for name in ("package-lock.json", "pnpm-lock.yaml", "yarn.lock") if (project / name).is_file()]
        if manifest.is_file():
            try:
                data = decode_json(reader.read_bytes(checked_path(root,manifest)))
            except RecursionError:
                raise EvidenceError('项目清单嵌套过深，保留') from None
            if not isinstance(data,dict) or any(not isinstance(data.get(k,{}),dict)
                    for k in ('dependencies','devDependencies','optionalDependencies')):
                raise EvidenceError('项目依赖清单结构无效，保留')
            deps = {**data.get("dependencies", {}), **data.get("devDependencies", {}), **data.get("optionalDependencies", {})}
            local = any(str(v).startswith(("file:", "link:", "workspace:")) for v in deps.values())
            evidence += [f"锁文件：{', '.join(locks) or '未找到'}", "存在本地依赖" if local else "未声明本地依赖"]
        evidence.append("无法从清单证明依赖目录没有手动修改，需人工核验；当前仅保留建议")
    elif project and kind == "target" and target.parent == project:
        if (project / 'Cargo.toml').is_file():
            tool = 'Cargo'
        elif (project / 'pom.xml').is_file():
            tool = 'Maven'
        else:
            tool = '项目'
        evidence.append(f"{tool} 构建目录；尚未核验自定义输出与手工文件，需人工核验")
    elif project:
        evidence.append("目录名不足以证明内容可重建，需人工核验")
    else:
        evidence.append("未找到所属项目清单，保留")
    # Freeze manifests and lock files as well as the artifact itself.
    context = {}
    if project:
        for name in sorted(PROJECT_MARKERS | {"package-lock.json", "pnpm-lock.yaml", "yarn.lock", "Cargo.lock"}):
            path = project / name
            if path.is_file():
                checked_path(root, path)
                # Only scan controls carry observations. Plan execution passes
                # no control and must re-read every item's context in full.
                context[str(path)] = reader.hash_file(path,observations=getattr(control,'context_hashes',None))
    if owned_digest and eligible:
        context['$owned_build'] = owned_digest
    return {"eligible": eligible, "project": str(project) if project else None, "evidence": evidence, "context": context,
            **({'owned_build_digest': owned_digest} if owned_digest and eligible else {})}


def inspect_candidate(root: Path, target: Path, control=None, *, registry=None, evidence_budget=None) -> dict:
    if control:
        control.phase("snapshot", target)
    snap = snapshot(root, target, control)
    if control:
        control.phase("evidence", target)
    try:
        evidence = evidence_for(root, target, control, registry=registry, snap=snap, evidence_budget=evidence_budget)
    except EvidenceReadLimit as exc:
        limited=ScanLimitExceeded(str(exc))
        limited.partial=snap
        limited.reason_code=exc.code
        raise limited from None
    except EvidenceChanged as exc:
        raise EvidenceError(str(exc)) from None
    except ScanLimitExceeded as exc:
        exc.partial = snap
        raise
    return {"path": str(target), "kind": target.name, **snap, **evidence}


def _remaining(control):
    return max(0, min(control.max_entries - control.progress['entries_checked'],
                      control.max_entries - control.progress['entries_enumerated']))


def _inspect_budgeted(root, target, control, quota, registry):
    allowance = ScanSlice(control, quota)
    try:
        candidate = inspect_candidate(root, target, allowance, registry=registry)
        candidate['size_exact'] = True
        candidate['scan_detail'] = {'status': 'COMPLETE', 'allowance': quota}
    except ScanLimitExceeded as exc:
        observed = exc.partial or {'size_bytes': 0, 'file_count': 0}
        project = project_for(root, target)
        candidate = {'path': str(target), 'kind': target.name,
                     'size_bytes': observed['size_bytes'], 'file_count': observed['file_count'],
                     'fingerprint': None, 'context': {}, 'eligible': False,
                     'project': str(project) if project else None,
                     'evidence': ['本轮仅完成部分检查；大小为已观察下界，需按需深入检查后再判断清理资格',str(exc)],
                     'size_exact': False, 'scan_detail': {'status': 'PARTIAL', 'allowance': quota,
                         'reason':getattr(exc,'reason_code','ENTRY_LIMIT')}}
    candidate['candidate_id'] = hashlib.sha256(str(target).encode()).hexdigest()[:24]
    return candidate


def _coverage(result, control):
    frontier = result.get('discovery_frontier', [])
    deferred = sum(not c.get('size_exact', True) for c in result['candidates'])
    result.update(scanned_entries=control.progress['entries_checked'],
                  eligible_bytes=sum(c['size_bytes'] for c in result['candidates'] if c['eligible']),
                  coverage={'status': 'PARTIAL' if frontier or deferred else 'COMPLETE',
                            'discovery_complete': not frontier, 'pending_directories': len(frontier),
                            'can_continue_discovery': any(c['offset'] < control.max_entries for c in frontier),
                            'deferred_candidates': deferred, 'entry_budget': control.max_entries,
                            'entries_enumerated': control.progress['entries_enumerated'],
                            'evidence_bytes_read':control.evidence_budget.used,
                            'evidence_byte_budget':control.evidence_budget.limit,
                            'context_hash_cache_hits':control.context_hashes.hits,
                            'context_hash_cache_misses':control.context_hashes.misses})
    return result


def _directory_stamp(path):
    info = path.stat()
    return [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns]


def refine_scan(scan, candidate_id, control, *, registry=None):
    root = validate_root(scan['root'])
    result = copy.deepcopy(scan)
    for index, candidate in enumerate(result['candidates']):
        if candidate['candidate_id'] == candidate_id:
            target = checked_path(root, candidate['path'])
            result['candidates'][index] = _inspect_budgeted(root, target, control, _remaining(control), registry)
            return _coverage(result, control)
    raise EvidenceError('候选项不属于该扫描记录')


def scan_workspace(raw: str | Path, control=None, *, registry=None, seed=None) -> dict:
    control = control or ScanControl(max_entries=MAX_ENTRIES)
    control.checkpoint()
    root = validate_root(raw)
    candidates = copy.deepcopy(seed['candidates']) if seed else []
    skipped = copy.deepcopy(seed['skipped']) if seed else []
    frontier = deque(copy.deepcopy(seed.get('discovery_frontier', [])) if seed else
                     [{'path': str(root), 'offset': 0, 'stamp': _directory_stamp(root)}])
    blocked, found = [], []
    known = {c['path'] for c in candidates}
    discovery_allowance = max(1, control.max_entries // 3)
    discovered = 0
    while frontier:
        cursor = frontier.popleft()
        directory = Path(cursor['path'])
        if directory != root:
            checked_path(root, directory)
        if cursor['offset'] >= control.max_entries:
            blocked.append(cursor)
            continue
        control.phase("discover", directory)
        position = 0
        iterator = None
        try:
            stamp = _directory_stamp(directory)
            if cursor['offset'] and cursor['stamp'] != stamp:
                raise EvidenceError('待继续的目录已变化，请重新检查该工作区')
            iterator = directory_entries(directory, control)
            for path in iterator:
                if position < cursor['offset']:
                    position += 1
                    continue
                # This entry has already paid its enumeration cost. It can
                # still consume the last metadata slot when enumeration is
                # exhausted; otherwise the cursor sticks at max_entries - 1.
                if discovered >= discovery_allowance or control.progress['entries_checked'] >= control.max_entries:
                    frontier.appendleft({'path': str(directory), 'offset': position, 'stamp': stamp})
                    break
                control.visit(path)
                position += 1
                discovered += 1
                info = path.lstat()
                if is_link(path, info):
                    skipped.append({"path": str(path), "reason": "链接或目录联接"})
                    continue
                if not stat.S_ISDIR(info.st_mode) or path.name in {".git", ".venv", "venv", ".runtime"}:
                    continue
                if environment_boundary(path):
                    skipped.append({"path": str(path), "reason": "虚拟环境或 Python 安装目录；不作为项目构建产物"})
                    continue
                if path.name in ARTIFACT_NAMES:
                    if str(path) not in known:
                        found.append(path)
                        known.add(str(path))
                else:
                    frontier.append({'path': str(path), 'offset': 0, 'stamp': None})
        except ScanLimitExceeded:
            frontier.appendleft({'path': str(directory), 'offset': position, 'stamp': stamp})
        except OSError as exc:
            skipped.append({"path": str(directory), "reason": str(exc)})
        finally:
            if iterator is not None:
                iterator.close()
        if discovered >= discovery_allowance or not _remaining(control):
            break
    # Give small, positively identifiable caches first use of a fair allowance.
    found.sort(key=lambda p: (p.name not in {'__pycache__', '.pytest_cache', '.mypy_cache', '.ruff_cache'}, str(p)))
    for index, path in enumerate(found):
        control.checkpoint()
        quota = min(10_000, _remaining(control) // (len(found) - index))
        try:
            candidate = _inspect_budgeted(root, path, control, quota, registry)
            candidates.append(candidate)
            control.progress['candidate_count'] = len(candidates)
            control.emit(force=True)
        except (EvidenceError, OSError, ValueError) as exc:
            skipped.append({'path': str(path), 'reason': str(exc)})
    return _coverage({'root': str(root), 'candidates': candidates, 'skipped': skipped,
                      'discovery_frontier': list(frontier) + blocked}, control)
