"""Unit tests for Content Understanding, extractors, cloud explanation, and drafts."""
from io import BytesIO
import json
import os
from pathlib import Path
import pytest
import time
import zipfile

from app.space.analysis import (
    checked_target,
    decode_text,
    detect_binary_signature,
    explain,
    inspect_node,
    sensitive,
)
from app.space.models import NodeKind, NodeRecord, PolicyRecord, Session, ValidationError
from app.space.scanner import SpaceScanner
from app.space.service import SpaceService
from app.space.sources import NativeDirectorySource
from app.space.store import SpaceStore


@pytest.fixture
def test_env(tmp_path):
    root = tmp_path / "analysis_root"
    root.mkdir()

    # 1. Project with package.json, README.md, node_modules
    pkg_json = {"name": "sample-project", "scripts": {"build": "vite build"}, "version": "1.0.0"}
    (root / "package.json").write_text(json.dumps(pkg_json), encoding="utf-8")
    (root / "package-lock.json").write_text("{}", encoding="utf-8")
    (root / "README.md").write_text("# Sample Project\nThis is a sample project for testing.\n", encoding="utf-8")
    nm = root / "node_modules"
    nm.mkdir()
    (nm / "dep.js").write_text("console.log('dep');", encoding="utf-8")

    # 2. Log file with head and tail
    log_file = root / "app.log"
    lines = ["2026-11-24 10:00:00 [INFO] System started"]
    lines.extend([f"2026-11-24 10:00:{i:02d} [ERROR] Failed to connect to service {i}" for i in range(1, 40)])
    lines.extend(["2026-11-24 10:01:00 [INFO] Processing normal traffic"] * 400)
    lines.append("2026-11-24 10:05:00 [FATAL] Critical failure at tail")
    log_file.write_text("\n".join(lines), encoding="utf-8")

    # 3. Zip archive with items
    zip_path = root / "bundle.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("archive_file1.txt", "archive text 1")
        zf.writestr("sub/archive_file2.txt", "archive text 2")

    # 4. Unknown binary
    bin_path = root / "custom.bin"
    bin_path.write_bytes(b"\x00\x01\x02\x03\xff\xfe\x00\x00custom_binary_payload")

    # 5. Known signature binary (e.g. SQLite or PE)
    db_path = root / "data.sqlite"
    db_path.write_bytes(b"SQLite format 3\x00" + b"\x00" * 200)

    # 6. Sensitive file
    env_file = root / ".env"
    env_file.write_text("SECRET_KEY=supersecret123\n", encoding="utf-8")

    store = SpaceStore(tmp_path / "space_test.sqlite")
    sess = Session(
        id="s_cu",
        root_path=str(root),
        volume_identity="vol_cu",
        root_identity={},
        goal_bytes=None,
        policy_revision=1,
        created_at="2026-11-24T00:00:00Z",
        updated_at="2026-11-24T00:00:00Z",
    )
    pol = PolicyRecord("s_cu", 1, [], [], "2026-11-24T00:00:00Z")
    store.create_session(sess, pol)

    scanner = SpaceScanner(store, NativeDirectorySource())
    scanner.scan("s_cu", generation=1, root_path=root)

    service = SpaceService(tmp_path / "space_runtime")
    # Point service store to the test store
    service.store = store
    service.analysis_service.store = store
    service.job_manager.store = store

    return root, store, service


def test_content_extraction_directory_and_manifest(test_env):
    root, store, service = test_env
    root_node = store.get_node_by_path("s_cu", 1, "")
    assert root_node is not None

    details = service.get_node_details("s_cu", root_node.id)
    assert details["category"] == "project"
    assert "package.json" in str(details["facts"])
    assert details["project"]["name"] == "sample-project"
    assert any("README.md" in p["name"] for p in details["previews"])
    assert any(c["name"] == "node_modules" for c in details["children"])
    assert details["recommendation"] in {"NEEDS_REVIEW", "KEEP", "CONSIDER_CLEANUP", "ARCHIVE_FIRST"}


def test_content_extraction_dependency_node_modules(test_env):
    root, store, service = test_env
    nm_node = store.get_node_by_path("s_cu", 1, "node_modules")
    assert nm_node is not None

    details = service.get_node_details("s_cu", nm_node.id)
    assert details["category"] == "dependency"
    assert "依赖" in details["summary"]
    assert "重新安装" in details["cleanup_impact"]
    assert any("package.json" in f["text"] for f in details["facts"])
    assert details["execution_authorization"] is False


def test_content_extraction_log_file_head_and_tail(test_env):
    root, store, service = test_env
    log_node = store.get_node_by_path("s_cu", 1, "app.log")
    assert log_node is not None

    details = service.get_node_details("s_cu", log_node.id)
    assert details["category"] == "log"
    assert len(details["previews"]) >= 1
    # Check error patterns notice
    facts_text = " ".join(f["text"] for f in details["facts"])
    assert "错误关键词" in facts_text
    assert "不是全文件错误率" in facts_text


def test_content_extraction_zip_bounded(test_env):
    root, store, service = test_env
    zip_node = store.get_node_by_path("s_cu", 1, "bundle.zip")
    assert zip_node is not None

    details = service.get_node_details("s_cu", zip_node.id)
    assert details["category"] == "archive"
    assert "archive_entries" in details
    entries = [e["name"] for e in details["archive_entries"]]
    assert "archive_file1.txt" in entries
    assert "sub/archive_file2.txt" in entries
    facts_text = " ".join(f["text"] for f in details["facts"])
    assert "未解压或读取条目正文" in facts_text


def test_content_extraction_unknown_binary_and_signature(test_env):
    root, store, service = test_env

    # 1. Custom unknown binary
    bin_node = store.get_node_by_path("s_cu", 1, "custom.bin")
    details = service.get_node_details("s_cu", bin_node.id)
    assert details["category"] == "binary"
    assert "二进制" in details["summary"]
    assert any("无法通过静态抽样" in u or "无法确认" in u or "需人工核对" in u for u in details["unknowns"])

    # 2. SQLite signature binary
    db_node = store.get_node_by_path("s_cu", 1, "data.sqlite")
    db_details = service.get_node_details("s_cu", db_node.id)
    assert db_details["category"] == "binary"
    facts_text = " ".join(f["text"] for f in db_details["facts"])
    assert "SQLite" in facts_text


def test_sensitive_file_skipped(test_env):
    root, store, service = test_env
    env_node = store.get_node_by_path("s_cu", 1, ".env")
    details = service.get_node_details("s_cu", env_node.id)
    # Sensitive file should NOT have its secret content extracted into previews
    assert not any("supersecret123" in p.get("text", "") for p in details["previews"])
    assert any("敏感配置" in w for w in details["warnings"])


def test_cloud_explanation_disabled_by_default(test_env):
    root, store, service = test_env
    log_node = store.get_node_by_path("s_cu", 1, "app.log")
    details = service.get_node_details("s_cu", log_node.id)

    # Cloud authorized = False (default)
    res = explain(details, cloud_authorized=False)
    assert res["status"] == "DISABLED"
    assert res["requests"] == 0
    assert res["total_tokens"] is None


def test_cloud_explanation_synthetic_provider(test_env):
    root, store, service = test_env
    log_node = store.get_node_by_path("s_cu", 1, "app.log")
    details = service.get_node_details("s_cu", log_node.id)

    fact_id = details["facts"][0]["id"]

    # Synthetic mock provider turn
    def synthetic_turn(messages):
        return {
            "choices": [{
                "message": {
                    "content": json.dumps({
                        "summary": "该文件是应用的运行日志，记录了启动与错误信息。",
                        "origin": "由主服务进程在运行时产生。",
                        "cleanup_impact": "清理后将失去历史排障记录，但不影响当前进程启动。",
                        "recovery": "删除后不可重新生成已丢失的历史日志。",
                        "recommendation": "CONSIDER_CLEANUP",
                        "unknowns": ["尚未核实是否有外部监控工具正在轮询该日志。"],
                        "evidence_refs": [fact_id]
                    }, ensure_ascii=False)
                }
            }],
            "usage": {"total_tokens": 128}
        }

    res = explain(details, question="日志重要吗？", cloud_authorized=True, turn=synthetic_turn)
    assert res["status"] == "COMPLETED"
    assert res["requests"] == 1
    assert res["total_tokens"] == 128
    expl = res["explanation"]
    assert expl["recommendation"] == "CONSIDER_CLEANUP"
    assert fact_id in expl["evidence_refs"]


def test_analysis_job_idempotency_and_conflict(test_env):
    root, store, service = test_env
    log_node = store.get_node_by_path("s_cu", 1, "app.log")

    # Start analysis job
    j1 = service.start_analysis_job("s_cu", "req-cu-1", log_node.id, cloud_mode="disabled")
    time.sleep(0.05)

    # Same request_id + same payload -> idempotent return
    j2 = service.start_analysis_job("s_cu", "req-cu-1", log_node.id, cloud_mode="disabled")
    assert j1.id == j2.id

    # Same request_id + different payload -> Conflict 409
    from app.space.models import Conflict
    with pytest.raises(Conflict, match="携带了不同参数"):
        service.start_analysis_job("s_cu", "req-cu-1", log_node.id, cloud_mode="content")


def test_draft_selection_and_parent_child_deduplication(test_env):
    root, store, service = test_env
    root_node = store.get_node_by_path("s_cu", 1, "")
    nm_node = store.get_node_by_path("s_cu", 1, "node_modules")
    log_node = store.get_node_by_path("s_cu", 1, "app.log")

    # Select both parent (node_modules) and a file under root (app.log)
    d1 = service.save_decisions("s_cu", "req-d1", "select", [nm_node.id, log_node.id])
    assert d1["effective_items_count"] == 2

    # Now select root_node (which is parent of both node_modules and app.log)
    d2 = service.save_decisions("s_cu", "req-d2", "select", [root_node.id])
    # Root subsumes node_modules and app.log!
    items = {it["node_id"]: it for it in d2["items"]}
    assert items[root_node.id]["effective"] is True
    assert items[nm_node.id]["effective"] is False
    assert items[nm_node.id]["subsumed_by"] == ""  # root path is empty string
    assert items[log_node.id]["effective"] is False
    assert d2["effective_items_count"] == 1
    assert d2["effective_bytes"] == items[root_node.id]["size_bytes"]


def test_bootstrap_session_route_unauthenticated():
    from fastapi import HTTPException, Request
    from app.local_session import SESSION_TOKEN, origin_guard
    from app.space.api import get_space_session

    # 1. Allowed origin passes origin_guard without session token
    req_allowed = Request({"type": "http", "headers": [(b"origin", b"http://127.0.0.1:1420")]})
    origin_guard(req_allowed)

    # 2. Disallowed origin is rejected with 403
    req_foreign = Request({"type": "http", "headers": [(b"origin", b"http://evil.com")]})
    with pytest.raises(HTTPException) as exc_info:
        origin_guard(req_foreign)
    assert exc_info.value.status_code == 403

    # 3. get_space_session endpoint returns the token
    sess_res = get_space_session()
    assert sess_res["session_token"] == SESSION_TOKEN


def test_analysis_job_post_route_and_timestamps(test_env):
    root, store, service = test_env
    log_node = store.get_node_by_path("s_cu", 1, "app.log")

    from app.space.api import StartAnalysisRequest, start_analysis_job

    req = StartAnalysisRequest(
        request_id="req-post-ana",
        node_id=log_node.id,
        cloud_mode="disabled",
        question="此日志可否安全清理？"
    )

    job = start_analysis_job(session_id="s_cu", req=req, service=service)
    assert job.id
    assert job.session_id == "s_cu"
    assert job.operation == "analysis"
    assert hasattr(job, "timestamps")
    assert isinstance(job.timestamps, dict)
    assert "queued_at" in job.timestamps or "created_at" in job.timestamps


def test_save_decisions_rejects_foreign_and_stale_node_ids(test_env):
    root, store, service = test_env
    log_node = store.get_node_by_path("s_cu", 1, "app.log")

    # Create a foreign session with a node using service
    foreign_sess = service.create_session("req-foreign", str(root))
    foreign_node_id = store.insert_node(
        NodeRecord(
            id=0,
            session_id=foreign_sess.id,
            generation=1,
            parent_id=None,
            relative_path="foreign.txt",
            name="foreign.txt",
            kind=NodeKind.FILE,
            file_identity=None,
            size_bytes=100,
            mtime=time.time(),
            ctime=time.time(),
            attributes={},
            observation_status="VALID"
        )
    )

    # Attempting to save decisions for s_cu with foreign_node_id must raise ValidationError
    with pytest.raises(ValidationError, match="不属于当前会话"):
        service.save_decisions("s_cu", "req-f1", "select", [foreign_node_id])

    # Create an old-generation node in s_cu (generation=0 while latest is 1)
    stale_node_id = store.insert_node(
        NodeRecord(
            id=0,
            session_id="s_cu",
            generation=0,
            parent_id=None,
            relative_path="old.txt",
            name="old.txt",
            kind=NodeKind.FILE,
            file_identity=None,
            size_bytes=50,
            mtime=time.time(),
            ctime=time.time(),
            attributes={},
            observation_status="VALID"
        )
    )

    # Attempting to save decisions with stale node_id must raise ValidationError
    with pytest.raises(ValidationError, match="不属于当前最新代际"):
        service.save_decisions("s_cu", "req-f2", "select", [stale_node_id])


def test_run_explanation_strips_raw_samples_before_storage(test_env):
    root, store, service = test_env
    log_node = store.get_node_by_path("s_cu", 1, "app.log")

    job_res = service.analysis_service.run_explanation(
        session_id="s_cu",
        node_id=log_node.id,
        cloud_authorized=False
    )

    # Must contain structured analysis and status
    assert job_res["node_id"] == log_node.id
    assert "analysis" in job_res
    assert "summary" in job_res["analysis"]
    assert "origin" in job_res["analysis"]
    assert "cleanup_impact" in job_res["analysis"]

    # Raw samples (previews, file texts) MUST NOT be present in job return value!
    assert "previews" not in job_res
    assert "previews" not in job_res["analysis"]
    assert "children" not in job_res
    assert "archive_entries" not in job_res


def test_persisted_analysis_staleness_handling(test_env):
    root, store, service = test_env
    log_node = store.get_node_by_path("s_cu", 1, "app.log")

    # Persist an analysis result associated with older generation 0
    store.save_analysis_result("s_cu", 0, log_node.id, {
        "summary": "旧版本的日志分析结论",
        "origin": "旧系统",
        "cleanup_impact": "低",
        "recovery": "无",
        "recommendation": "KEEP",
        "unknowns": [],
        "evidence_refs": [],
        "cloud": {"status": "COMPLETED", "model": "test-old", "total_tokens": 100}
    })

    # Fetching details for current generation 1 should detect staleness!
    details = service.get_node_details("s_cu", log_node.id)
    assert details.get("analysis_stale") is True
    assert "[历史解释-待复核]" in details["summary"]
    assert any("已标记为过期" in w for w in details.get("warnings", []))


def test_generation_parameters_non_thinking():
    from app.runtime.config import get_generation_parameters

    deepseek_params = get_generation_parameters("https://api.deepseek.com/v1", "deepseek-chat")
    assert deepseek_params["thinking"] == {"type": "disabled"}
    assert deepseek_params["temperature"] == 0

    mimo_params = get_generation_parameters("https://api.xiaomimimo.com/v1", "mimo-v2-flash")
    assert mimo_params["thinking"] == {"type": "disabled"}
    assert mimo_params["temperature"] == 0


def test_successful_provider_explanation_and_persisted_evidence_refs(test_env):
    """Successful synthetic model turn persists evidence_refs without KeyError and strips raw samples."""
    root, store, service = test_env
    log_node = store.get_node_by_path("s_cu", 1, "app.log")

    def mock_model_turn(messages):
        # Return a valid JSON explanation referencing observed evidence E1
        content = json.dumps({
            "summary": "这是应用运行时产生的文本日志文件。",
            "origin": "应用程序启动及运行期间的标准输出记录。",
            "cleanup_impact": "清理后将丢失近期的诊断信息，不影响系统功能。",
            "recovery": "只能从回收站还原。",
            "recommendation": "CONSIDER_CLEANUP",
            "unknowns": ["是否仍有第三方监控程序在读取此文件。"],
            "evidence_refs": ["E1"]
        })
        return {
            "choices": [{"message": {"role": "assistant", "content": content}}],
            "usage": {"total_tokens": 128}
        }

    job_res = service.analysis_service.run_explanation(
        session_id="s_cu",
        node_id=log_node.id,
        cloud_authorized=True,
        turn=mock_model_turn
    )

    assert job_res["status"] == "COMPLETED"
    assert job_res["analysis"]["recommendation"] == "CONSIDER_CLEANUP"
    assert job_res["analysis"]["evidence_refs"] == ["E1"]
    assert job_res["cloud"]["status"] == "COMPLETED"
    assert job_res["cloud"]["total_tokens"] == 128
    assert "previews" not in job_res["analysis"]

    # Details inspection must retrieve persisted explanation with evidence_refs
    details = service.get_node_details("s_cu", log_node.id)
    assert details["analysis_stale"] is False
    assert details["recommendation"] == "CONSIDER_CLEANUP"
    assert details["evidence_refs"] == ["E1"]
    assert "运行时产生的文本日志" in details["summary"]


def test_content_modification_staleness_without_rescan(test_env):
    """Modifying sampled content on disk without rescanning marks explanation stale in same generation."""
    root, store, service = test_env
    log_node = store.get_node_by_path("s_cu", 1, "app.log")
    log_file = root / "app.log"

    def mock_model_turn(messages):
        return {
            "choices": [{"message": {"role": "assistant", "content": json.dumps({
                "summary": "原始日志分析",
                "origin": "应用输出",
                "cleanup_impact": "低",
                "recovery": "回收站",
                "recommendation": "CONSIDER_CLEANUP",
                "unknowns": [],
                "evidence_refs": ["E1"]
            })}}],
            "usage": {"total_tokens": 100}
        }

    service.analysis_service.run_explanation(
        session_id="s_cu",
        node_id=log_node.id,
        cloud_authorized=True,
        turn=mock_model_turn
    )

    # Immediately fetch details: not stale
    d_initial = service.get_node_details("s_cu", log_node.id)
    assert d_initial["analysis_stale"] is False
    assert d_initial["recommendation"] == "CONSIDER_CLEANUP"

    # Modify file content on disk without rescanning
    time.sleep(0.05)
    with open(log_file, "a", encoding="utf-8") as f:
        f.write("\n2026-11-24 12:00:00 [CRITICAL] Database corruption detected\n")

    # Fetch details again in the same generation: MUST detect staleness
    d_after = service.get_node_details("s_cu", log_node.id)
    assert d_after["analysis_stale"] is True
    assert "[历史解释-待复核]" in d_after["summary"]
    # Persisted recommendation MUST NOT overwrite current observation
    assert d_after["recommendation"] == "NEEDS_REVIEW"
    assert d_after.get("historical_recommendation") == "CONSIDER_CLEANUP"
    # Local facts and previews must stay preserved
    assert len(d_after["facts"]) > 0
    assert len(d_after["previews"]) > 0


def test_large_zip_central_directory_budgeted_without_reading_payload(tmp_path):
    """Multi-MiB ZIP (> 1 MiB old full-file limit) lists archive_entries by reading ONLY EOCD + Central Directory,
    and rejects oversized Central Directory byte/entry budgets cleanly.
    """
    from app.space.analysis import ZipCentralDirectoryLimit, inspect_zip_central_directory
    from app.workspace.evidence_io import EvidenceReadBudget, EvidenceReader

    root = tmp_path / "zip_root"
    root.mkdir()
    big_zip = root / "backup_3mb.zip"
    with zipfile.ZipFile(big_zip, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("payload_large.bin", b"Z" * (3 * 1024 * 1024))  # 3 MiB uncompressed payload
        zf.writestr("docs/readme_中文.txt", "备份说明".encode("utf-8"))

    assert big_zip.stat().st_size > 3 * 1024 * 1024

    store = SpaceStore(tmp_path / "zip_test.sqlite")
    sess = Session("s_zip", str(root), None, {}, None, 1, "2026-11-26T00:00:00Z", "2026-11-26T00:00:00Z")
    store.create_session(sess, PolicyRecord("s_zip", 1, [], [], "2026-11-26T00:00:00Z"))
    SpaceScanner(store, NativeDirectorySource()).scan("s_zip", 1, root)

    znode = store.get_node_by_path("s_zip", 1, "backup_3mb.zip")
    detail = inspect_node(store, "s_zip", znode.id)
    assert detail["category"] == "archive"
    names = [e["name"] for e in detail["archive_entries"]]
    assert "payload_large.bin" in names
    assert "docs/readme_中文.txt" in names
    # Read budget consumed must be only tail window (< 80 KiB), NEVER the 3 MiB payload!
    assert detail["bytes_read"] < 96 * 1024

    # Enforce Central Directory byte budget and entry-count budget
    reader = EvidenceReader(EvidenceReadBudget(1024 * 1024))
    with pytest.raises(ZipCentralDirectoryLimit, match="中央目录体积"):
        inspect_zip_central_directory(big_zip, big_zip.stat().st_size, reader, max_cd_bytes=10)
    with pytest.raises(ZipCentralDirectoryLimit, match="条目总数"):
        inspect_zip_central_directory(big_zip, big_zip.stat().st_size, reader, max_total_entries=1)


def test_explain_passes_rich_context_and_persists_empty_unknowns(test_env):
    """explain() forwards relative_path, top_children, recognized_unit, and project context,
    normalizes #E1 refs, and AnalysisService preserves empty unknowns=[].
    """
    from app.space.recognizers import PurposeRecognizer

    root, store, service = test_env
    PurposeRecognizer(store).run_recognition("s_cu", 1, mode="semantic_boundary")

    root_node = store.get_node_by_path("s_cu", 1, "")
    nm_node = store.get_node_by_path("s_cu", 1, "node_modules")
    assert root_node is not None and nm_node is not None

    nm_detail = service.get_node_details("s_cu", nm_node.id)
    assert nm_detail["recognized_unit"] is not None
    assert nm_detail["recognized_unit"]["rule_id"] == "node_modules_dep"

    captured_payloads = []

    def capture_turn(messages):
        user_payload = json.loads(messages[1]["content"])
        captured_payloads.append(user_payload)
        first_id = user_payload["valid_evidence_ids"][0]
        return {
            "choices": [{
                "message": {
                    "content": json.dumps({
                        "summary": "这是前端工程 sample-project 的第三方依赖目录，装有 npm 下载的库文件。",
                        "origin": "根据路径 node_modules 及上级 package.json、package-lock.json 识别。",
                        "cleanup_impact": "移入回收站后该项目暂时无法运行，直到重新执行 npm install。",
                        "recovery": "在项目根目录运行 npm ci 或 npm install 即可完整恢复。",
                        "recommendation": "CONSIDER_CLEANUP",
                        "unknowns": [],
                        "evidence_refs": [f"#{first_id}"],
                    }, ensure_ascii=False)
                }
            }],
            "usage": {"total_tokens": 210},
        }

    run_res = service.analysis_service.run_explanation(
        "s_cu", nm_node.id, question="这是什么软件产生的？", cloud_authorized=True, turn=capture_turn
    )
    assert run_res["status"] == "COMPLETED"
    assert len(captured_payloads) == 1
    sent = captured_payloads[0]
    assert sent["relative_path"] == "node_modules"
    assert sent["recognized_unit"]["rule_id"] == "node_modules_dep"
    assert sent["project"]["name"] == "sample-project"
    assert isinstance(sent["top_children"], list) and len(sent["top_children"]) >= 1

    persisted_detail = service.get_node_details("s_cu", nm_node.id)
    assert persisted_detail["unknowns"] == []
    assert persisted_detail["evidence_refs"] == [nm_detail["facts"][0]["id"]]




