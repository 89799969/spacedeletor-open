"""Bounded semantic purpose recognition and boundary aggregation (R1, R2)."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Callable, Optional

from app.space.models import (
    NodeKind,
    NodeRecord,
    RECOGNITION_VERSION,
    UnitCategory,
    UnitRecord,
    UnitStatus,
)
from app.space.paths import normalize_rel_key
from app.space.store import SpaceStore

MAX_MARKER_FILE_SIZE = 64 * 1024        # 64 KiB per marker file
MAX_TOTAL_MARKER_BYTES = 16 * 1024 * 1024  # 16 MiB per recognition task
CACHEDIR_TAG_SIGNATURE = "Signature: 8a477f597d28d172789f06886806bc55"

PROJECT_DERIVED_BUILD_DIRS = {
    "target",
    "dist",
    "build",
    ".next",
    ".nuxt",
    ".turbo",
    ".parcel-cache",
    "out",
}
PROJECT_DERIVED_ENV_DIRS = {".venv", "venv", "env"}
PROJECT_DERIVED_CANDIDATE_NAMES = (
    {"node_modules"} | PROJECT_DERIVED_ENV_DIRS | PROJECT_DERIVED_BUILD_DIRS
)
PROJECT_SOURCE_SKIP_DIRS = {
    "src",
    "lib",
    "tests",
    "test",
    "docs",
    "doc",
    "public",
    "assets",
    "scripts",
    ".git",
    ".github",
    ".vscode",
    ".idea",
}


class BoundedMarkerReader:
    """Safely reads small marker files within strict size and quota budgets."""

    def __init__(self, max_single: int = MAX_MARKER_FILE_SIZE, max_total: int = MAX_TOTAL_MARKER_BYTES):
        self.max_single = max_single
        self.max_total = max_total
        self.total_bytes_read = 0
        self.open_count = 0

    def read_text(self, path: Path) -> Optional[str]:
        if not path.is_file():
            return None
        try:
            sz = path.stat(follow_symlinks=False).st_size
        except OSError:
            return None

        if sz > self.max_single or (self.total_bytes_read + sz) > self.max_total:
            return None  # Budget exceeded or file too big

        try:
            self.open_count += 1
            data = path.read_bytes()
            self.total_bytes_read += len(data)
            return data.decode("utf-8", errors="replace")
        except OSError:
            return None


class PurposeRecognizer:
    """Recognizes project, dependency, venv, and cache units."""

    def __init__(self, store: SpaceStore):
        self.store = store

    def run_recognition(
        self,
        session_id: str,
        generation: int,
        mode: str = "semantic_boundary",  # 'full_recognition' (R1) or 'semantic_boundary' (R2)
        is_cancelled: Optional[Callable[[], bool]] = None,
        is_paused: Optional[Callable[[], bool]] = None,
        on_progress: Optional[Callable[[dict], None]] = None,
    ) -> dict:
        session = self.store.get_session(session_id)
        root_path = Path(session.root_path)

        # Query all directories in this generation
        nodes = self.store.get_child_nodes(session_id, generation, None)
        root_node = nodes[0] if nodes else None
        if not root_node:
            return {"units_found": 0, "marker_reads": 0, "marker_bytes": 0}

        reader = BoundedMarkerReader()

        # Query all active dir nodes (parent id < child id by scanner construction)
        with self.store._connect() as conn:
            dir_rows = conn.execute(
                """SELECT * FROM nodes
                   WHERE session_id = ? AND generation = ? AND kind = 'dir'
                     AND observation_status != 'RECYCLED'
                   ORDER BY id ASC""",
                (session_id, generation)
            ).fetchall()

        recognized_units: list[UnitRecord] = []
        # Non-project boundaries (dependency, venv, cache, unknown): never recurse inside in R2
        non_project_prefixes: list[str] = []
        # Non-root project boundaries: (norm_key, node_id, relative_path, rule_id)
        project_boundaries: list[tuple[str, int, str, str]] = []
        root_project_rule: Optional[str] = None
        root_is_cargo_target = (
            root_path.name.lower() == "target"
            and ((root_path / "CACHEDIR.TAG").is_file() or (root_path.parent / "Cargo.toml").is_file())
        )

        metrics = {
            "mode": mode,
            "dirs_inspected": 0,
            "recognizer_calls": 0,
            "marker_opens": 0,
            "marker_bytes_read": 0,
            "units_found": 0,
        }

        total_dirs = len(dir_rows)
        cancelled = False
        for idx, row in enumerate(dir_rows):
            if is_cancelled and is_cancelled():
                cancelled = True
                break

            while is_paused and is_paused():
                import time
                time.sleep(0.1)
                if is_cancelled and is_cancelled():
                    cancelled = True
                    break
            if cancelled:
                break

            node_id = row["id"]
            rel_path = row["relative_path"]
            norm_key = row["norm_path_key"]
            dir_name = row["name"]
            d_lower = dir_name.lower()
            abs_dir = root_path / rel_path if rel_path else root_path

            metrics["dirs_inspected"] += 1

            # Session root itself cannot be recycled; check if root is a project for child context only
            if not rel_path:
                metrics["recognizer_calls"] += 1
                root_unit = self._inspect_directory(
                    node_id, session_id, generation, abs_dir, dir_name, rel_path, reader
                )
                if root_unit and root_unit.category == UnitCategory.PROJECT:
                    root_project_rule = root_unit.rule_id
                continue

            # Identify enclosing boundaries
            outer_project: Optional[tuple[str, int, str, str]] = None
            inner_project: Optional[tuple[str, int, str, str]] = None
            for p_key, p_nid, p_rel, p_rule in project_boundaries:
                if norm_key.startswith(p_key + "/"):
                    if outer_project is None:
                        outer_project = (p_key, p_nid, p_rel, p_rule)
                    inner_project = (p_key, p_nid, p_rel, p_rule)

            effective_inner_rule: Optional[str] = None
            depth_to_inner: Optional[int] = None
            if inner_project is not None:
                rel_to_inner = norm_key[len(inner_project[0]) + 1:]
                depth_to_inner = rel_to_inner.count("/") + 1
                effective_inner_rule = inner_project[3]
            elif root_project_rule is not None:
                depth_to_inner = norm_key.count("/") + 1
                effective_inner_rule = root_project_rule

            if mode == "semantic_boundary":
                # 1. Never inspect inside already-recognized derived/cache/dependency/venv units
                if any(norm_key.startswith(pfx) for pfx in non_project_prefixes):
                    continue
                # 2. Inside a recognized project, only inspect top-level derived candidates or shallow workspace dirs
                if depth_to_inner is not None:
                    is_derived_candidate = d_lower in PROJECT_DERIVED_CANDIDATE_NAMES and depth_to_inner <= 3
                    is_shallow_subproject_candidate = depth_to_inner <= 2 and d_lower not in PROJECT_SOURCE_SKIP_DIRS
                    if not (is_derived_candidate or is_shallow_subproject_candidate):
                        continue

            metrics["recognizer_calls"] += 1
            unit = self._inspect_directory(
                node_id,
                session_id,
                generation,
                abs_dir,
                dir_name,
                rel_path,
                reader,
                inner_project_rule=effective_inner_rule,
                depth_to_inner_project=depth_to_inner,
                root_is_cargo_target=root_is_cargo_target,
            )
            if unit:
                if outer_project is not None:
                    unit.evidence = {
                        **unit.evidence,
                        "parent_project_node_id": outer_project[1],
                        "parent_project_path": outer_project[2],
                    }
                recognized_units.append(unit)
                metrics["units_found"] += 1
                if unit.category == UnitCategory.PROJECT:
                    project_boundaries.append((norm_key, node_id, rel_path, unit.rule_id))
                elif mode == "semantic_boundary" and unit.rule_id not in ("jvm_global_cache", "cargo_global_cache"):
                    non_project_prefixes.append(norm_key + "/")

            if on_progress and (idx % 200 == 0 or idx == total_dirs - 1):
                on_progress({
                    "operation": "recognition",
                    "dirs_inspected": metrics["dirs_inspected"],
                    "dirs_total": total_dirs,
                    "units_found": metrics["units_found"],
                })

        metrics["marker_opens"] = reader.open_count
        metrics["marker_bytes_read"] = reader.total_bytes_read
        if cancelled:
            metrics["cancelled"] = True
            return metrics

        self.store.save_units_batch(recognized_units, session_id=session_id, generation=generation)
        if on_progress:
            on_progress({
                "operation": "recognition",
                "dirs_inspected": metrics["dirs_inspected"],
                "dirs_total": total_dirs,
                "units_found": metrics["units_found"],
            })
        return metrics

    def _inspect_directory(
        self,
        node_id: int,
        session_id: str,
        generation: int,
        dir_path: Path,
        dir_name: str,
        rel_path: str,
        reader: BoundedMarkerReader,
        *,
        inner_project_rule: Optional[str] = None,
        depth_to_inner_project: Optional[int] = None,
        root_is_cargo_target: bool = False,
    ) -> Optional[UnitRecord]:
        d_lower = dir_name.lower()

        # 1. Check Python Venv (pyvenv.cfg)
        cfg_path = dir_path / "pyvenv.cfg"
        if cfg_path.is_file():
            text = reader.read_text(cfg_path)
            if text and ("home" in text or "version" in text):
                return UnitRecord(
                    id=0,
                    session_id=session_id,
                    generation=generation,
                    node_id=node_id,
                    category=UnitCategory.VENV,
                    rule_id="python_venv",
                    rule_version=RECOGNITION_VERSION,
                    evidence={"marker": "pyvenv.cfg", "sample": text[:100]},
                    conflicts=[],
                    status=UnitStatus.VERIFIED_IDENTITY,
                )

        # 2. Check Tool Cache (CACHEDIR.TAG)
        tag_path = dir_path / "CACHEDIR.TAG"
        if tag_path.is_file():
            text = reader.read_text(tag_path)
            if text and CACHEDIR_TAG_SIGNATURE in text:
                return UnitRecord(
                    id=0,
                    session_id=session_id,
                    generation=generation,
                    node_id=node_id,
                    category=UnitCategory.CACHE,
                    rule_id="cachedir_tag",
                    rule_version=RECOGNITION_VERSION,
                    evidence={"marker": "CACHEDIR.TAG", "signature_matched": True},
                    conflicts=[],
                    status=UnitStatus.VERIFIED_IDENTITY,
                )

        # 2b. Check structurally verified global tool & AI model caches (outside project source trees)
        parent_lower = dir_path.parent.name.lower()
        if d_lower in {".pnpm-store", "pnpm-store"} and (
            (dir_path / "v3").is_dir() or (dir_path / "v10").is_dir()
        ):
            return UnitRecord(
                id=0,
                session_id=session_id,
                generation=generation,
                node_id=node_id,
                category=UnitCategory.CACHE,
                rule_id="pnpm_store_cache",
                rule_version=RECOGNITION_VERSION,
                evidence={"cache_kind": "pnpm-store", "layout_verified": True},
                conflicts=[],
                status=UnitStatus.VERIFIED_IDENTITY,
            )

        if (d_lower in {"npm-cache", "_npm"} and (dir_path / "_cacache").is_dir()) or (
            d_lower == "_cacache" and (dir_path / "content-v2").is_dir() and (dir_path / "index-v5").is_dir()
        ):
            return UnitRecord(
                id=0,
                session_id=session_id,
                generation=generation,
                node_id=node_id,
                category=UnitCategory.CACHE,
                rule_id="npm_cacache",
                rule_version=RECOGNITION_VERSION,
                evidence={"cache_kind": "npm_cacache", "layout_verified": True},
                conflicts=[],
                status=UnitStatus.VERIFIED_IDENTITY,
            )

        if d_lower == "registry" and parent_lower == ".cargo":
            return UnitRecord(
                id=0,
                session_id=session_id,
                generation=generation,
                node_id=node_id,
                category=UnitCategory.CACHE,
                rule_id="cargo_cache_subdir",
                rule_version=RECOGNITION_VERSION,
                evidence={"cache_kind": ".cargo/registry", "layout_verified": True},
                conflicts=[],
                status=UnitStatus.VERIFIED_IDENTITY,
            )

        if d_lower == ".cargo" and (dir_path / "registry").is_dir():
            return UnitRecord(
                id=0,
                session_id=session_id,
                generation=generation,
                node_id=node_id,
                category=UnitCategory.CACHE,
                rule_id="cargo_global_cache",
                rule_version=RECOGNITION_VERSION,
                evidence={"cache_kind": "cargo_home", "sub_dir": "registry"},
                conflicts=[],
                status=UnitStatus.HINT,
            )

        if (d_lower == "caches" and parent_lower == ".gradle") or (
            d_lower == "repository" and parent_lower == ".m2"
        ):
            return UnitRecord(
                id=0,
                session_id=session_id,
                generation=generation,
                node_id=node_id,
                category=UnitCategory.CACHE,
                rule_id="jvm_cache_subdir",
                rule_version=RECOGNITION_VERSION,
                evidence={"cache_kind": f"{parent_lower}/{d_lower}", "layout_verified": True},
                conflicts=[],
                status=UnitStatus.VERIFIED_IDENTITY,
            )

        if (d_lower == ".gradle" and (dir_path / "caches").is_dir()) or (
            d_lower == ".m2" and (dir_path / "repository").is_dir()
        ):
            return UnitRecord(
                id=0,
                session_id=session_id,
                generation=generation,
                node_id=node_id,
                category=UnitCategory.CACHE,
                rule_id="jvm_global_cache",
                rule_version=RECOGNITION_VERSION,
                evidence={"cache_kind": d_lower, "sub_dir": "caches" if d_lower == ".gradle" else "repository"},
                conflicts=[],
                status=UnitStatus.HINT,
            )

        if (d_lower == "pip" and ((dir_path / "http-v2").is_dir() or (dir_path / "wheels").is_dir())) or (
            d_lower == "uv" and ((dir_path / "archive-v0").is_dir() or (dir_path / "wheels-v1").is_dir())
        ):
            return UnitRecord(
                id=0,
                session_id=session_id,
                generation=generation,
                node_id=node_id,
                category=UnitCategory.CACHE,
                rule_id="python_pkg_cache",
                rule_version=RECOGNITION_VERSION,
                evidence={"cache_kind": d_lower, "layout_verified": True},
                conflicts=[],
                status=UnitStatus.VERIFIED_IDENTITY,
            )

        if d_lower == "hub" and parent_lower == "huggingface" and (
            (dir_path / "version.txt").is_file() or any(p.name.startswith("models--") for p in dir_path.glob("models--*"))
        ):
            return UnitRecord(
                id=0,
                session_id=session_id,
                generation=generation,
                node_id=node_id,
                category=UnitCategory.CACHE,
                rule_id="hf_model_cache",
                rule_version=RECOGNITION_VERSION,
                evidence={"cache_kind": "huggingface_hub", "note": "AI 模型权重缓存，清理后再次使用需重下"},
                conflicts=[],
                status=UnitStatus.HINT,
            )

        if d_lower == "models" and parent_lower in {".ollama", "ollama"} and (
            (dir_path / "blobs").is_dir() and (dir_path / "manifests").is_dir()
        ):
            return UnitRecord(
                id=0,
                session_id=session_id,
                generation=generation,
                node_id=node_id,
                category=UnitCategory.CACHE,
                rule_id="ollama_model_cache",
                rule_version=RECOGNITION_VERSION,
                evidence={"cache_kind": "ollama_models", "note": "Ollama 本地模型缓存，清理后需重新拉取"},
                conflicts=[],
                status=UnitStatus.HINT,
            )

        # 3. Check Dependencies (node_modules with parent package.json context)
        if d_lower == "node_modules":
            parent_pkg = dir_path.parent / "package.json"
            if parent_pkg.is_file():
                return UnitRecord(
                    id=0,
                    session_id=session_id,
                    generation=generation,
                    node_id=node_id,
                    category=UnitCategory.DEPENDENCY,
                    rule_id="node_modules_dep",
                    rule_version=RECOGNITION_VERSION,
                    evidence={"parent_manifest": "package.json", "layout": "node_modules"},
                    conflicts=[],
                    status=UnitStatus.VERIFIED_IDENTITY,
                )
            else:
                # Fake or isolated node_modules
                return UnitRecord(
                    id=0,
                    session_id=session_id,
                    generation=generation,
                    node_id=node_id,
                    category=UnitCategory.UNKNOWN,
                    rule_id="unverified_node_modules",
                    rule_version=RECOGNITION_VERSION,
                    evidence={"warning": "node_modules 没有父级 package.json 清单"},
                    conflicts=[{"code": "MISSING_PARENT_MANIFEST"}],
                    status=UnitStatus.HINT,
                )

        # 4. Check Projects (package.json, Cargo.toml, pyproject.toml)
        pkg_path = dir_path / "package.json"
        if pkg_path.is_file():
            text = reader.read_text(pkg_path)
            if text:
                try:
                    data = json.loads(text)
                    name = data.get("name", dir_name)
                    return UnitRecord(
                        id=0,
                        session_id=session_id,
                        generation=generation,
                        node_id=node_id,
                        category=UnitCategory.PROJECT,
                        rule_id="npm_project",
                        rule_version=RECOGNITION_VERSION,
                        evidence={"manifest": "package.json", "name": name},
                        conflicts=[],
                        status=UnitStatus.VERIFIED_IDENTITY,
                    )
                except Exception:
                    pass

        cargo_path = dir_path / "Cargo.toml"
        if cargo_path.is_file():
            text = reader.read_text(cargo_path)
            if text and ("[package]" in text or "[workspace]" in text):
                return UnitRecord(
                    id=0,
                    session_id=session_id,
                    generation=generation,
                    node_id=node_id,
                    category=UnitCategory.PROJECT,
                    rule_id="cargo_project",
                    rule_version=RECOGNITION_VERSION,
                    evidence={"manifest": "Cargo.toml"},
                    conflicts=[],
                    status=UnitStatus.VERIFIED_IDENTITY,
                )

        pyproj_path = dir_path / "pyproject.toml"
        if pyproj_path.is_file():
            text = reader.read_text(pyproj_path)
            if text and ("[project]" in text or "[tool.poetry]" in text):
                return UnitRecord(
                    id=0,
                    session_id=session_id,
                    generation=generation,
                    node_id=node_id,
                    category=UnitCategory.PROJECT,
                    rule_id="python_project",
                    rule_version=RECOGNITION_VERSION,
                    evidence={"manifest": "pyproject.toml"},
                    conflicts=[],
                    status=UnitStatus.VERIFIED_IDENTITY,
                )

        gomod_path = dir_path / "go.mod"
        if gomod_path.is_file():
            text = reader.read_text(gomod_path)
            if text and "module " in text:
                return UnitRecord(
                    id=0,
                    session_id=session_id,
                    generation=generation,
                    node_id=node_id,
                    category=UnitCategory.PROJECT,
                    rule_id="go_project",
                    rule_version=RECOGNITION_VERSION,
                    evidence={"manifest": "go.mod"},
                    conflicts=[],
                    status=UnitStatus.VERIFIED_IDENTITY,
                )

        pom_path = dir_path / "pom.xml"
        if pom_path.is_file():
            text = reader.read_text(pom_path)
            if text and "<project" in text:
                return UnitRecord(
                    id=0,
                    session_id=session_id,
                    generation=generation,
                    node_id=node_id,
                    category=UnitCategory.PROJECT,
                    rule_id="maven_project",
                    rule_version=RECOGNITION_VERSION,
                    evidence={"manifest": "pom.xml"},
                    conflicts=[],
                    status=UnitStatus.VERIFIED_IDENTITY,
                )

        # 5. Top-level build output directory directly inside a recognized project
        if (
            inner_project_rule is not None
            and depth_to_inner_project == 1
            and d_lower in PROJECT_DERIVED_BUILD_DIRS
        ):
            return UnitRecord(
                id=0,
                session_id=session_id,
                generation=generation,
                node_id=node_id,
                category=UnitCategory.CACHE,
                rule_id="project_build_dir",
                rule_version=RECOGNITION_VERSION,
                evidence={
                    "dir_name": dir_name,
                    "parent_project_rule": inner_project_rule,
                    "note": "位于已识别工程根下的构建产物候选目录，尚未证明无手工文件",
                },
                conflicts=[],
                status=UnitStatus.HINT,
            )

        # 6. Direct profile directory when scanning a Cargo target directory itself
        if root_is_cargo_target and "/" not in rel_path and d_lower in {"debug", "release"}:
            return UnitRecord(
                id=0,
                session_id=session_id,
                generation=generation,
                node_id=node_id,
                category=UnitCategory.CACHE,
                rule_id="cargo_target_profile",
                rule_version=RECOGNITION_VERSION,
                evidence={"profile": d_lower, "parent_dir": "target"},
                conflicts=[],
                status=UnitStatus.HINT,
            )

        return None
