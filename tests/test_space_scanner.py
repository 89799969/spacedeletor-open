"""Unit tests for SpaceScanner and metadata sources (SC-01, SC-02, SC-03, SC-05, SC-06, SC-10)."""
import json
import os
from pathlib import Path
import pytest
from uuid import uuid4

from app.space.models import CoverageStatus, NodeKind, Session, PolicyRecord
from app.space.paths import normalize_root_path, check_protection, ValidationError, ProtectionViolation
from app.space.scanner import SpaceScanner
from app.space.sources import NativeDirectorySource
from app.space.store import SpaceStore

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def temp_store(tmp_path):
    return SpaceStore(tmp_path / "space_test.sqlite")


def test_sc01_normalize_root_path(tmp_path):
    """SC-01: Accept local scan root, reject device paths, UNC, ADS."""
    # Valid
    valid_p = normalize_root_path(str(tmp_path))
    assert valid_p == tmp_path.resolve()

    # Device namespace rejected
    with pytest.raises(ValidationError, match="拒绝设备命名空间路径"):
        normalize_root_path(r"\\.\C:")

    # UNC rejected
    with pytest.raises(ValidationError, match="拒绝 UNC"):
        normalize_root_path(r"\\server\share")

    # ADS rejected
    with pytest.raises(ValidationError, match="拒绝备用数据流"):
        normalize_root_path(str(tmp_path) + r":secret_stream")


def test_sc10_path_normalization_and_protection(tmp_path):
    """SC-10 & SC-16: Rejection of trailing dots/spaces, ancestor bypassing protection."""
    # Trailing dot/space in component rejected
    with pytest.raises(ValidationError, match="包含非法尾部空格或句点"):
        normalize_root_path(str(tmp_path / "bad_component. "))

    root_dir = tmp_path / "session_root"
    root_dir.mkdir()
    child_dir = root_dir / "child"
    child_dir.mkdir()
    keep_target = child_dir / "protected_file.txt"
    keep_target.write_text("keep me")

    # Trying to dispose the session root itself must be rejected
    with pytest.raises(ProtectionViolation, match="禁止将扫描会话根目录或盘符本身作为回收目标"):
        check_protection(root_dir, root_dir, [], [])

    # Ancestor directory cannot bypass protected descendant
    with pytest.raises(ProtectionViolation, match="祖先目录无法绕过保护"):
        check_protection(root_dir, child_dir, ["child/protected_file.txt"], [])

    # Nested user project folders named 'windows' or 'recovery' must NOT false-positive as OS root dirs
    nested_win = child_dir / "windows"
    nested_win.mkdir()
    check_protection(root_dir, nested_win, [], [])
    if os.name == "nt":
        drive_root = Path(os.path.splitdrive(str(root_dir.resolve()))[0] + "\\")
        if (drive_root / "$Recycle.Bin").exists():
            with pytest.raises(ProtectionViolation, match="受保护的系统目录"):
                check_protection(drive_root, drive_root / "$Recycle.Bin", [], [])


def test_sc02_sc03_scanner_correctness_and_zero_content_read(tmp_path, temp_store):
    """SC-02 & SC-03: Scanner matches golden truth exactly, and reads ZERO content bytes."""
    # Build a small deterministic test fixture
    fixture_root = tmp_path / "test_fixture"
    fixture_root.mkdir()
    (fixture_root / "d1").mkdir()
    (fixture_root / "d1/f1.txt").write_bytes(b"hello world")
    (fixture_root / "d1/f2.bin").write_bytes(b"\x00" * 100)
    (fixture_root / "d2/nested").mkdir(parents=True)
    (fixture_root / "d2/nested/f3.dat").write_bytes(b"nested content")
    (fixture_root / "root_file.log").write_bytes(b"log line\n")

    expected_files = 4
    expected_bytes = len(b"hello world") + 100 + len(b"nested content") + len(b"log line\n")
    expected_dirs = 3  # d1, d2, d2/nested

    source = NativeDirectorySource()
    scanner = SpaceScanner(temp_store, source)

    sess = Session(
        id="s1",
        root_path=str(fixture_root),
        volume_identity="test_vol",
        root_identity={},
        goal_bytes=None,
        policy_revision=1,
        created_at="2026-11-15T00:00:00Z",
        updated_at="2026-11-15T00:00:00Z"
    )
    pol = PolicyRecord("s1", 1, [], [], "2026-11-15T00:00:00Z")
    temp_store.create_session(sess, pol)

    metrics = scanner.scan("s1", generation=1, root_path=fixture_root)

    # SC-03: zero content bytes read
    assert metrics["content_bytes_read"] == 0
    assert source.content_bytes_read == 0

    # SC-02: exact match on files and bytes
    assert metrics["files_count"] == expected_files
    assert metrics["dirs_count"] == expected_dirs
    assert metrics["logical_bytes"] == expected_bytes
    assert metrics["coverage"] == CoverageStatus.COMPLETE.value

    # Check root aggregate in store
    overview = temp_store.get_overview("s1", generation=1)
    assert overview["total_files"] == expected_files
    assert overview["total_dirs"] == expected_dirs
    assert overview["logical_bytes"] == expected_bytes
    assert overview["coverage_status"] == "COMPLETE"


def test_sc06_exclude_scan(tmp_path, temp_store):
    """SC-06: exclude_scan paths are not enumerated."""
    root = tmp_path / "exclude_test"
    root.mkdir()
    (root / "normal").mkdir()
    (root / "normal/a.txt").write_bytes(b"normal")
    (root / "skip_me").mkdir()
    (root / "skip_me/b.txt").write_bytes(b"should not be counted")

    sess = Session("s2", str(root), None, {}, None, 1, "2026-11-15T00:00:00Z", "2026-11-15T00:00:00Z")
    pol = PolicyRecord("s2", 1, ["skip_me"], [], "2026-11-15T00:00:00Z")
    temp_store.create_session(sess, pol)

    scanner = SpaceScanner(temp_store, NativeDirectorySource())
    metrics = scanner.scan("s2", generation=1, root_path=root, exclude_scan=["skip_me"])

    assert metrics["files_count"] == 1
    assert metrics["logical_bytes"] == len(b"normal")
    node = temp_store.get_node_by_path("s2", 1, "skip_me/b.txt")
    assert node is None


def test_unreadable_directory_keeps_visible_results_and_marks_partial(tmp_path, temp_store):
    root = tmp_path / "partial"
    root.mkdir()
    (root / "unreadable").mkdir()
    (root / "visible.txt").write_bytes(b"visible")
    timestamp = "2026-11-25T00:00:00Z"
    sess = Session("s_partial", str(root), None, {}, None, 1, timestamp, timestamp)
    temp_store.create_session(sess, PolicyRecord(sess.id, 1, [], [], timestamp))

    class SourceWithUnreadableDirectory(NativeDirectorySource):
        def scandir(self, path):
            if path.name == "unreadable":
                raise PermissionError("synthetic directory ACL")
            return super().scandir(path)

    metrics = SpaceScanner(temp_store, SourceWithUnreadableDirectory()).scan(sess.id, 1, root)
    overview = temp_store.get_overview(sess.id, 1)
    unreadable = temp_store.get_node_by_path(sess.id, 1, "unreadable")
    assert metrics["coverage"] == overview["coverage_status"] == "PARTIAL"
    assert metrics["metadata_errors"] == overview["metadata_errors_count"] == 1
    assert overview["total_files"] == 1 and overview["logical_bytes"] == 7
    assert unreadable.observation_status == "ERROR" and unreadable.error


def test_sc02_against_generated_f1_fixture(temp_store):
    """SC-02: Validate scanner against generated F1 fixture and independent golden truth."""
    f1_dir = ROOT / ".runtime/space-acceptance/test-m0-core/fixtures/F1"
    golden_path = ROOT / ".runtime/space-acceptance/test-m0-core/golden.json"
    if not f1_dir.exists() or not golden_path.exists():
        pytest.skip("F1 fixture not yet generated")

    golden = json.loads(golden_path.read_text(encoding="utf-8"))["fixtures"]["F1"]
    source = NativeDirectorySource()
    scanner = SpaceScanner(temp_store, source)

    sess = Session("s_f1", str(f1_dir), "vol_f1", {}, None, 1, "2026-11-15T00:00:00Z", "2026-11-15T00:00:00Z")
    pol = PolicyRecord("s_f1", 1, [], [], "2026-11-15T00:00:00Z")
    temp_store.create_session(sess, pol)

    metrics = scanner.scan("s_f1", generation=1, root_path=f1_dir)

    assert metrics["files_count"] == golden["total_files"]
    assert metrics["dirs_count"] == golden["total_dirs"]
    assert metrics["logical_bytes"] == golden["total_logical_bytes"]
    assert metrics["content_bytes_read"] == 0
    assert metrics["coverage"] == "COMPLETE"


def test_sc02_memory_id_batch_throughput_and_hierarchy(tmp_path, temp_store):
    """Validate in-memory node ID allocation, batch commits, and exact directory aggregation."""
    root = tmp_path / "speed_fixture"
    root.mkdir()
    for d in range(50):
        dp = root / f"sub_{d}"
        dp.mkdir()
        for f in range(20):
            (dp / f"data_{f}.bin").write_bytes(b"x" * 16)

    # System reserved path that must be auto-skipped
    sys_dir = root / "$Recycle.Bin"
    sys_dir.mkdir()
    (sys_dir / "trash.dat").write_bytes(b"trash")

    sess = Session("s_speed", str(root), None, {}, None, 1, "2026-11-15T00:00:00Z", "2026-11-15T00:00:00Z")
    pol = PolicyRecord("s_speed", 1, [], [], "2026-11-15T00:00:00Z")
    temp_store.create_session(sess, pol)

    scanner = SpaceScanner(temp_store, NativeDirectorySource())
    m = scanner.scan("s_speed", generation=1, root_path=root)

    assert m["files_count"] == 1000
    assert m["dirs_count"] == 50
    assert m["logical_bytes"] == 1000 * 16
    assert m["db_commit_count"] <= 3  # Batched in very few commits, NOT 50+ commits!

    # Ensure $Recycle.Bin was auto-skipped
    assert temp_store.get_node_by_path("s_speed", 1, "$Recycle.Bin/trash.dat") is None

    # Check root aggregate matches exactly
    overview = temp_store.get_overview("s_speed", generation=1)
    assert overview["total_files"] == 1000
    assert overview["total_dirs"] == 50
    assert overview["logical_bytes"] == 16000
    assert overview["allocated_bytes"] == 16000


def test_sparse_allocated_bytes_rollup_and_detail_inspection(tmp_path, temp_store):
    """Scanner and inspect_node accurately distinguish logical bytes from physical allocated bytes."""
    import ctypes
    import os
    from app.space.analysis import inspect_node

    root = tmp_path / "alloc_fixture"
    root.mkdir()
    regular = root / "normal.bin"
    regular.write_bytes(b"A" * 8192)
    sparse = root / "sparse.dat"

    made_native_sparse = False
    if os.name == "nt":
        import msvcrt
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        FSCTL_SET_SPARSE = 0x000900C4
        with open(sparse, "wb") as f:
            ret = wintypes.DWORD(0)
            ok = k32.DeviceIoControl(
                msvcrt.get_osfhandle(f.fileno()),
                FSCTL_SET_SPARSE,
                None, 0, None, 0,
                ctypes.byref(ret), None,
            )
            f.seek(8 * 1024 * 1024 - 1)
            f.write(b"\x01")
            made_native_sparse = bool(ok)
    if not made_native_sparse:
        sparse.write_bytes(b"\x00" * (8 * 1024 * 1024))

    class SyntheticSparseSource(NativeDirectorySource):
        def get_allocated_bytes(self, path, st_attrs=None, logical_size=None):
            if not made_native_sparse and path.name == "sparse.dat":
                return 4096
            return super().get_allocated_bytes(path, st_attrs=st_attrs, logical_size=logical_size)

    sess = Session("s_alloc", str(root), None, {}, None, 1, "2026-11-26T00:00:00Z", "2026-11-26T00:00:00Z")
    temp_store.create_session(sess, PolicyRecord("s_alloc", 1, [], [], "2026-11-26T00:00:00Z"))
    scanner = SpaceScanner(temp_store, SyntheticSparseSource())
    metrics = scanner.scan("s_alloc", 1, root)
    assert metrics["content_bytes_read"] == 0

    ov = temp_store.get_overview("s_alloc", 1)
    assert ov["logical_bytes"] == 8 * 1024 * 1024 + 8192
    assert ov["allocated_bytes"] is not None
    assert ov["allocated_bytes"] < 256 * 1024  # << 8 MiB logical size

    items, _ = temp_store.list_entries_page("s_alloc", 1, kind_filter="file", sort_by="size_desc")
    assert items[0]["name"] == "sparse.dat"
    assert items[0]["size_bytes"] == 8 * 1024 * 1024
    assert items[0]["allocated_bytes"] < 256 * 1024

    if made_native_sparse:
        detail = inspect_node(temp_store, "s_alloc", items[0]["id"])
        assert detail["allocated_bytes"] < 256 * 1024
        assert any("磁盘实际仅分配" in w for w in detail["warnings"])


def test_entries_server_search_wildcard_escape_and_mtime_asc_pagination(tmp_path, temp_store):
    """list_entries_page supports literal '_'/'%' search escaping and deterministic mtime_asc cold-data paging."""
    import os

    root = tmp_path / "cold_search_root"
    (root / "sub").mkdir(parents=True)
    f_old = root / "sub/backup_v1_0.iso"
    f_mid = root / "sub/backupXv1X0.iso"  # Must NOT match literal 'v1_0'
    f_new = root / "fresh.log"
    f_old.write_bytes(b"O" * 100)
    f_mid.write_bytes(b"M" * 200)
    f_new.write_bytes(b"N" * 300)
    os.utime(f_old, (1700000000, 1700000000))
    os.utime(f_mid, (1710000000, 1710000000))
    os.utime(f_new, (1720000000, 1720000000))

    sess = Session("s_cold", str(root), None, {}, None, 1, "2026-11-26T00:00:00Z", "2026-11-26T00:00:00Z")
    temp_store.create_session(sess, PolicyRecord("s_cold", 1, [], [], "2026-11-26T00:00:00Z"))
    SpaceScanner(temp_store, NativeDirectorySource()).scan("s_cold", 1, root)

    # 1. Literal '_' search does not treat '_' as SQL single-char wildcard
    matched, _ = temp_store.list_entries_page("s_cold", 1, kind_filter="file", query_text="v1_0")
    assert [m["name"] for m in matched] == ["backup_v1_0.iso"]

    # 2. mtime_asc pagination returns oldest file first across cursor pages
    p1, cur1 = temp_store.list_entries_page("s_cold", 1, kind_filter="file", sort_by="mtime_asc", limit=2)
    assert [m["name"] for m in p1] == ["backup_v1_0.iso", "backupXv1X0.iso"]
    assert cur1 is not None
    p2, cur2 = temp_store.list_entries_page("s_cold", 1, kind_filter="file", sort_by="mtime_asc", cursor=cur1, limit=2)
    assert [m["name"] for m in p2] == ["fresh.log"]
    assert cur2 is None




