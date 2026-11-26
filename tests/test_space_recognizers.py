"""Unit tests for PurposeRecognizer and boundary aggregation (SC-08, SC-09)."""
import json
from pathlib import Path
import pytest

from app.space.models import PolicyRecord, Session, UnitCategory, UnitStatus
from app.space.recognizers import PurposeRecognizer
from app.space.scanner import SpaceScanner
from app.space.sources import NativeDirectorySource
from app.space.store import SpaceStore

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def store(tmp_path):
    return SpaceStore(tmp_path / "space_rec.sqlite")


def test_sc09_recognizer_counterexamples(tmp_path, store):
    """SC-09: Fake directory names and oversized manifests handled safely."""
    target = tmp_path / "edge_cases"
    target.mkdir()

    # 1. Fake node_modules without package.json
    fake_nm = target / "fake_dir/node_modules"
    fake_nm.mkdir(parents=True)
    (fake_nm / "some_file.js").write_text("console.log(1);")

    # 2. Oversized package.json (> 64 KiB)
    big_proj = target / "big_project"
    big_proj.mkdir()
    huge_deps = {f"dep_{i}": "1.0.0" for i in range(4000)}
    (big_proj / "package.json").write_text(json.dumps(huge_deps))
    assert (big_proj / "package.json").stat().st_size > 64 * 1024

    # 3. Valid venv
    venv_dir = target / "valid_venv"
    venv_dir.mkdir()
    (venv_dir / "pyvenv.cfg").write_text("home = C:\\Python\nversion = 3.12.0\n")

    sess = Session("s_edge", str(target), None, {}, None, 1, "2026-11-15T00:00:00Z", "2026-11-15T00:00:00Z")
    pol = PolicyRecord("s_edge", 1, [], [], "2026-11-15T00:00:00Z")
    store.create_session(sess, pol)

    # Scan metadata first
    scanner = SpaceScanner(store, NativeDirectorySource())
    scanner.scan("s_edge", 1, target)

    # Run recognizer
    rec = PurposeRecognizer(store)
    metrics = rec.run_recognition("s_edge", 1, mode="full_recognition")

    units = store.list_units("s_edge", 1)
    unit_map = {u.node_id: u for u in units}

    # Verify fake node_modules was NOT marked verified dependency
    nm_node = store.get_node_by_path("s_edge", 1, "fake_dir/node_modules")
    assert nm_node is not None
    assert nm_node.id in unit_map
    nm_unit = unit_map[nm_node.id]
    assert nm_unit.category == UnitCategory.UNKNOWN
    assert nm_unit.status == UnitStatus.HINT

    # Verify valid venv was marked VERIFIED_IDENTITY
    venv_node = store.get_node_by_path("s_edge", 1, "valid_venv")
    assert venv_node is not None
    assert venv_node.id in unit_map
    assert unit_map[venv_node.id].category == UnitCategory.VENV
    assert unit_map[venv_node.id].status == UnitStatus.VERIFIED_IDENTITY


def test_sc08_r1_vs_r2_boundary_aggregation(tmp_path, store):
    """SC-08: R2 boundary aggregation reduces recognizer calls within boundary."""
    f2_dir = ROOT / ".runtime/space-acceptance/test-m0-core/fixtures/F2"
    golden_path = ROOT / ".runtime/space-acceptance/test-m0-core/golden.json"
    if not f2_dir.exists() or not golden_path.exists():
        pytest.skip("F2 fixture not yet generated")

    sess = Session("s_f2", str(f2_dir), "vol_f2", {}, None, 1, "2026-11-15T00:00:00Z", "2026-11-15T00:00:00Z")
    pol = PolicyRecord("s_f2", 1, [], [], "2026-11-15T00:00:00Z")
    store.create_session(sess, pol)

    # Scan once
    scanner = SpaceScanner(store, NativeDirectorySource())
    scanner.scan("s_f2", 1, f2_dir)

    rec = PurposeRecognizer(store)
    # R1: full recognition
    r1_metrics = rec.run_recognition("s_f2", 1, mode="full_recognition")

    # R2: boundary aggregation
    r2_metrics = rec.run_recognition("s_f2", 1, mode="semantic_boundary")

    # R2 recognizer calls should be substantially less than R1 because R2 does not
    # inspect subdirectories inside recognized boundaries (like Lib/site-packages, tool_cache buckets)
    assert r2_metrics["recognizer_calls"] < r1_metrics["recognizer_calls"]
    assert r2_metrics["marker_bytes_read"] <= r1_metrics["marker_bytes_read"]
    assert r2_metrics["units_found"] >= 20  # All 20 units recognized


def test_recognizer_progress_and_pause(tmp_path, store):
    """Verify PurposeRecognizer accepts on_progress and is_paused callbacks."""
    target = tmp_path / "rec_prog"
    target.mkdir()
    (target / "venv1").mkdir()
    (target / "venv1/pyvenv.cfg").write_text("home = C:\\Python\nversion = 3.12.0\n")

    sess = Session("s_prog", str(target), None, {}, None, 1, "2026-11-15T00:00:00Z", "2026-11-15T00:00:00Z")
    pol = PolicyRecord("s_prog", 1, [], [], "2026-11-15T00:00:00Z")
    store.create_session(sess, pol)

    scanner = SpaceScanner(store, NativeDirectorySource())
    scanner.scan("s_prog", 1, target)

    rec = PurposeRecognizer(store)
    progress_updates = []
    def on_prog(metrics):
        progress_updates.append(metrics)

    metrics = rec.run_recognition("s_prog", 1, mode="semantic_boundary", on_progress=on_prog)
    assert len(progress_updates) > 0
    assert metrics["units_found"] >= 1


def test_project_convergence_derived_dirs_and_size_descending_filter(tmp_path):
    """Verify project convergence attaches internal top-level derived dirs, avoids nested spam, and sorts/filters by size."""
    from app.space.service import SpaceService

    workspace = tmp_path / "disk_root"
    workspace.mkdir()

    # 1. Small standalone venv created first (smaller node_id)
    small_venv = workspace / "a_small_venv"
    small_venv.mkdir()
    (small_venv / "pyvenv.cfg").write_text("home = C:\\Python\nversion = 3.12.0\n")
    (small_venv / "tiny.bin").write_bytes(b"x" * 200)

    # 2. Monorepo project with .venv, Cargo target, frontend subproject + node_modules + dist + nested node_modules
    proj = workspace / "m_heavy_app"
    (proj / "src/deep/module").mkdir(parents=True)
    (proj / "Cargo.toml").write_text("[package]\nname = 'heavy'\nversion = '0.1.0'\n")
    (proj / "src/deep/module/main.rs").write_bytes(b"fn main() {}" * 10)

    (proj / "target/debug").mkdir(parents=True)
    (proj / "target/debug/app.exe").write_bytes(b"B" * 50000)

    (proj / ".venv/Lib/site-packages").mkdir(parents=True)
    (proj / ".venv/pyvenv.cfg").write_text("home = C:\\Python\nversion = 3.12.0\n")
    (proj / ".venv/Lib/site-packages/pkg.py").write_bytes(b"P" * 20000)

    (proj / "frontend/node_modules/foo/node_modules/bar").mkdir(parents=True)
    (proj / "frontend/package.json").write_text('{"name": "heavy-ui"}')
    (proj / "frontend/node_modules/foo/index.js").write_bytes(b"J" * 30000)
    (proj / "frontend/node_modules/foo/node_modules/bar/sub.js").write_bytes(b"S" * 1000)
    (proj / "frontend/dist").mkdir(parents=True)
    (proj / "frontend/dist/bundle.js").write_bytes(b"D" * 10000)

    # 3. Large standalone venv created last (larger node_id, must still rank ahead of small_venv!)
    big_venv = workspace / "z_huge_venv"
    big_venv.mkdir()
    (big_venv / "pyvenv.cfg").write_text("home = C:\\Python\nversion = 3.12.0\n")
    (big_venv / "weights.bin").write_bytes(b"W" * 80000)

    svc = SpaceService(tmp_path / "svc_runtime")
    try:
        sess = svc.create_session("req-conv", str(workspace))
        svc.scanner.scan(sess.id, 1, workspace)
        svc.recognizer.run_recognition(sess.id, 1, mode="semantic_boundary")

        # Converged top-level view: m_heavy_app (~110KB) > z_huge_venv (80KB) > a_small_venv (0.2KB)
        conv = svc.query_units(sess.id, generation=1, converge_projects=True)
        assert conv["converged"] is True
        top_paths = [u["relative_path"] for u in conv["units"]]
        assert top_paths == ["m_heavy_app", "z_huge_venv", "a_small_venv"]

        # Nested frontend project & derived dirs are converged inside m_heavy_app, NOT spammed at top level
        heavy = conv["units"][0]
        derived_paths = [d["relative_path"] for d in heavy["derived_units"]]
        assert derived_paths == [
            "m_heavy_app/target",
            "m_heavy_app/frontend/node_modules",
            "m_heavy_app/.venv",
            "m_heavy_app/frontend/dist",
        ]
        # Nested node_modules inside node_modules was NOT emitted in R2
        assert not any("foo/node_modules" in p for p in derived_paths)
        assert heavy["derived_logical_bytes"] >= 50000 + 31000 + 20000 + 10000

        # Server-side category='venv' surfaces all venvs (standalone + inside project) sorted largest-first!
        venvs = svc.query_units(sess.id, generation=1, category="venv", converge_projects=True)
        assert [u["relative_path"] for u in venvs["units"]] == [
            "z_huge_venv",
            "m_heavy_app/.venv",
            "a_small_venv",
        ]

        # Server-side keyword search q='target'
        searched = svc.query_units(sess.id, generation=1, query="target", converge_projects=True)
        assert any(u["relative_path"] == "m_heavy_app/target" for u in searched["units"])
    finally:
        svc.close()


def test_global_tool_and_model_cache_recognizers_require_structural_layout(tmp_path, store):
    """Global pnpm, HuggingFace, and Ollama caches are recognized only when structural layout matches."""
    root = tmp_path / "global_caches"
    (root / "pnpm-store/v3/files/00").mkdir(parents=True)
    (root / "pnpm-store/v3/files/00/blob").write_bytes(b"P" * 1024)
    (root / "huggingface/hub/models--demo").mkdir(parents=True)
    (root / ".ollama/models/blobs").mkdir(parents=True)
    (root / ".ollama/models/manifests").mkdir(parents=True)
    # Plain 'models' folder without ollama parent/layout must NOT false-positive as cache
    (root / "my_business_data/models").mkdir(parents=True)
    (root / "my_business_data/models/important.pt").write_bytes(b"M" * 512)

    sess = Session("s_gcache", str(root), None, {}, None, 1, "2026-11-26T00:00:00Z", "2026-11-26T00:00:00Z")
    store.create_session(sess, PolicyRecord("s_gcache", 1, [], [], "2026-11-26T00:00:00Z"))
    SpaceScanner(store, NativeDirectorySource()).scan("s_gcache", 1, root)

    metrics = PurposeRecognizer(store).run_recognition("s_gcache", 1, mode="semantic_boundary")
    enriched = store.list_enriched_units("s_gcache", 1)
    by_path = {u["relative_path"]: u for u in enriched}

    assert "pnpm-store" in by_path and by_path["pnpm-store"]["rule_id"] == "pnpm_store_cache"
    assert "huggingface/hub" in by_path and by_path["huggingface/hub"]["rule_id"] == "hf_model_cache"
    assert ".ollama/models" in by_path and by_path[".ollama/models"]["rule_id"] == "ollama_model_cache"
    assert "my_business_data/models" not in by_path
    # R2 did NOT recurse into pnpm-store/v3/files/00
    assert not any(p.startswith("pnpm-store/") for p in by_path)



