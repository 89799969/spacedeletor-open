"""Unit tests for content binding, SHA-256 integrity, same-length rewrite, and 3 GiB file (SC-15, SC-18)."""
import os
from pathlib import Path
import stat
from types import SimpleNamespace
import pytest

from app.space.bindings import (
    BindingBudgetExceeded,
    ContentBindingVerifier,
)
from app.space.models import METADATA_BINDING_TREE_V1, METADATA_BINDING_TREE_V2, StaleError
from scripts.create_space_fixtures import make_sparse

ROOT = Path(__file__).resolve().parents[1]


def test_sc15_same_length_rewrite_with_restored_mtime(tmp_path):
    """SC-15: Same-length rewrite with restored timestamp MUST be detected by SHA-256 verification."""
    target_file = tmp_path / "sensitive_document.txt"
    target_file.write_bytes(b"ORIGINAL SECRET 1234")
    original_st = target_file.stat()

    verifier = ContentBindingVerifier()
    binding = verifier.bind_file(target_file)
    assert binding["size_bytes"] == len(b"ORIGINAL SECRET 1234")

    # Tamper with file: overwrite with different content of EXACT same length
    target_file.write_bytes(b"TAMPERED DATA 567890")
    # Restore original mtime and atime
    os.utime(target_file, (original_st.st_atime, original_st.st_mtime))

    tampered_st = target_file.stat()
    assert tampered_st.st_size == original_st.st_size
    assert abs(tampered_st.st_mtime - original_st.st_mtime) < 0.01

    # Re-verification MUST catch the modification and raise StaleError
    with pytest.raises(StaleError, match="内容已被篡改或改写"):
        verifier.verify_file(target_file, binding)


def test_sc15_directory_tree_content_binding(tmp_path):
    """SC-15: Directory tree binding detects file addition, deletion, or modification."""
    tree_dir = tmp_path / "my_tree"
    tree_dir.mkdir()
    (tree_dir / "sub").mkdir()
    (tree_dir / "sub/f1.txt").write_bytes(b"data 1")
    (tree_dir / "f2.txt").write_bytes(b"data 2")

    verifier = ContentBindingVerifier()
    binding = verifier.bind_tree(tree_dir, tmp_path, keep_paths=[], exclude_paths=[])
    assert binding["file_count"] == 2
    assert binding["dir_count"] == 1

    # Verify succeeds initially
    verifier.verify_tree(tree_dir, binding, tmp_path, keep_paths=[], exclude_paths=[])

    # Add a file into the tree
    (tree_dir / "sneaky_new_file.txt").write_bytes(b"new")
    with pytest.raises(StaleError, match="结构或内容已在预览后发生变动"):
        verifier.verify_tree(tree_dir, binding, tmp_path, keep_paths=[], exclude_paths=[])


def test_sc18_3gib_artificial_file_binding(tmp_path):
    """SC-18: 3 GiB artificial file can generate content binding and verify within budget."""
    f3g = tmp_path / "test_3gib.dat"
    # Create 3 GiB sparse file
    make_sparse(f3g, 3 * 1024 * 1024 * 1024, b"\x42")
    assert f3g.stat().st_size == 3 * 1024 * 1024 * 1024

    verifier = ContentBindingVerifier()
    binding = verifier.bind_file(f3g)
    assert binding["size_bytes"] == 3 * 1024 * 1024 * 1024
    assert binding["sha256"] is not None

    # Re-verify
    verifier.verify_file(f3g, binding)


def test_sc18_counterexample_budget_exceeded(tmp_path):
    """SC-18: Counterexample: File exceeding 8 GiB budget fails binding with clear error."""
    f9g = tmp_path / "test_9gib.dat"
    # 9 GiB file
    make_sparse(f9g, int(9 * 1024 * 1024 * 1024), b"\x99")

    verifier = ContentBindingVerifier()
    with pytest.raises(BindingBudgetExceeded, match="超出共享内容读取预算"):
        verifier.bind_file(f9g)


def test_metadata_bindings_skip_content_io_and_detect_nested_changes(tmp_path, monkeypatch):
    tree = tmp_path / "candidate"
    file = tree / "nested" / "file.txt"
    file.parent.mkdir(parents=True)
    file.write_bytes(b"baseline")
    verifier = ContentBindingVerifier(max_bytes=0)
    with monkeypatch.context() as patch:
        def unexpected_open(*args, **kwargs):
            pytest.fail("Metadata verification opened a file body")

        patch.setattr("app.space.bindings.open", unexpected_open, raising=False)
        file_binding = verifier.bind_file_metadata(file)
        tree_binding = verifier.bind_tree_metadata(tree, tmp_path, [], [])
        verifier.verify_file(file, file_binding)
        verifier.verify_tree(tree, tree_binding, tmp_path, [], [])
    assert verifier.total_bytes_read == 0

    old = file.stat()
    os.utime(file, ns=(old.st_atime_ns, old.st_mtime_ns + 10_000_000_000))
    with pytest.raises(StaleError, match="元数据"):
        verifier.verify_file(file, file_binding)
    with pytest.raises(StaleError, match="目录子项"):
        verifier.verify_tree(tree, tree_binding, tmp_path, [], [])

    tree_binding = verifier.bind_tree_metadata(tree, tmp_path, [], [])
    (tree / "nested" / "new.txt").write_bytes(b"unselected child")
    with pytest.raises(StaleError, match="目录子项"):
        verifier.verify_tree(tree, tree_binding, tmp_path, [], [])


def test_directory_size_variation_does_not_invalidate_new_metadata_plans(tmp_path, monkeypatch):
    tree = tmp_path / "candidate"
    child = tree / "nested"
    child.mkdir(parents=True)
    (child / "sample.txt").write_bytes(b"same content")
    real_stat = ContentBindingVerifier._metadata_stat
    vary_directory_size = False
    reads = {}

    def directory_stat(path):
        value = real_stat(path)
        if not stat.S_ISDIR(value.st_mode):
            return value
        reads[path] = reads.get(path, 0) + 1
        fields = {
            name: getattr(value, name, 0) for name in (
                "st_dev", "st_ino", "st_mode", "st_mtime_ns", "st_ctime_ns",
                "st_file_attributes", "st_reparse_tag",
            )
        }
        size = 0 if vary_directory_size and reads[path] % 2 == 0 else 4096
        return SimpleNamespace(**fields, st_size=size)

    monkeypatch.setattr(ContentBindingVerifier, "_metadata_stat", staticmethod(directory_stat))
    verifier = ContentBindingVerifier(max_bytes=0)
    previous = verifier.bind_tree_metadata(tree, tmp_path, [], [], include_directory_size=True)
    assert previous["format"] == METADATA_BINDING_TREE_V1
    verifier.verify_tree(tree, previous, tmp_path, [], [])

    vary_directory_size = True
    current = verifier.bind_tree_metadata(tree, tmp_path, [], [])
    assert current["format"] == METADATA_BINDING_TREE_V2
    assert current["total_size_bytes"] == len(b"same content")
    verifier.verify_tree(tree, current, tmp_path, [], [])
    with pytest.raises(StaleError, match="目录在核验期间已发生变动"):
        verifier.verify_tree(tree, previous, tmp_path, [], [])


def test_directory_with_internal_junction_and_symlink_binds_without_following_targets(tmp_path, monkeypatch):
    """pnpm/venv directories containing internal junctions or symlinks bind safely without traversing targets,
    detect link retargeting as StaleError, and still enforce lexical keep_paths.
    """
    import app.space.bindings as bindings_mod
    from app.space.models import ProtectionViolation

    external_store = tmp_path / "external_pnpm_store"
    external_store.mkdir()
    ext_pkg = external_store / "pkg_a"
    ext_pkg.mkdir()
    (ext_pkg / "heavy_external.bin").write_bytes(b"E" * (2 * 1024 * 1024))  # 2 MiB outside target tree
    ext_pkg_2 = external_store / "pkg_b"
    ext_pkg_2.mkdir()

    session_root = tmp_path / "workspace"
    nm_tree = session_root / "node_modules"
    (nm_tree / ".bin").mkdir(parents=True)
    (nm_tree / "local_meta.json").write_bytes(b'{"lockfileVersion": 9}')

    link_dir = nm_tree / "linked_pkg"
    created_native_link = False
    synthetic_target = {"val": str(ext_pkg)}
    try:
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(ext_pkg.resolve()), str(link_dir))
            created_native_link = True
        else:
            link_dir.symlink_to(ext_pkg, target_is_directory=True)
            created_native_link = True
    except (PermissionError, OSError):
        # Fallback in restricted AppContainer sandboxes that block FSCTL_SET_REPARSE_POINT:
        # _winapi.CreateJunction creates the empty dir before FSCTL_SET_REPARSE_POINT fails.
        link_dir.mkdir(exist_ok=True)
        (link_dir / "must_not_be_hashed.bin").write_bytes(b"X" * (2 * 1024 * 1024))
        orig_is_reparse = bindings_mod.is_reparse_point
        monkeypatch.setattr(
            bindings_mod,
            "is_reparse_point",
            lambda p, entry=None: True if Path(p).name == "linked_pkg" else orig_is_reparse(p, entry),
        )
        monkeypatch.setattr(
            ContentBindingVerifier,
            "_safe_readlink_token",
            staticmethod(lambda p: synthetic_target["val"] if Path(p).name == "linked_pkg" else ""),
        )

    try:
        verifier = ContentBindingVerifier()
        binding = verifier.bind_tree(nm_tree, session_root, keep_paths=[], exclude_paths=[])
        assert binding["link_count"] == 1
        assert binding["file_count"] == 1
        # Must NOT have traversed or read the 2 MiB file inside the junction/reparse directory!
        assert verifier.total_bytes_read == len(b'{"lockfileVersion": 9}')

        # Unchanged verification passes
        verifier2 = ContentBindingVerifier()
        verifier2.verify_tree(nm_tree, binding, session_root, keep_paths=[], exclude_paths=[])
        if created_native_link:
            metadata_binding = verifier2.bind_tree_metadata(nm_tree, session_root, [], [])
            assert metadata_binding["total_size_bytes"] == len(b'{"lockfileVersion": 9}')
            verifier2.verify_tree(nm_tree, metadata_binding, session_root, [], [])

        # Lexical keep_paths on internal link must still raise ProtectionViolation
        with pytest.raises(ProtectionViolation, match="keep"):
            ContentBindingVerifier().bind_tree(
                nm_tree, session_root, keep_paths=["node_modules/linked_pkg"], exclude_paths=[]
            )

        # Retargeting the internal junction between preview and execute MUST raise StaleError
        if created_native_link:
            if os.name == "nt":
                os.rmdir(str(link_dir))
                import _winapi
                _winapi.CreateJunction(str(ext_pkg_2.resolve()), str(link_dir))
            else:
                link_dir.unlink()
                link_dir.symlink_to(ext_pkg_2, target_is_directory=True)
        else:
            synthetic_target["val"] = str(ext_pkg_2)

        with pytest.raises(StaleError, match="结构或内容已在预览后发生变动"):
            ContentBindingVerifier().verify_tree(nm_tree, binding, session_root, keep_paths=[], exclude_paths=[])
        if created_native_link:
            with pytest.raises(StaleError, match="变动"):
                ContentBindingVerifier().verify_tree(nm_tree, metadata_binding, session_root, [], [])
    finally:
        if created_native_link and (link_dir.exists() or link_dir.is_symlink()):
            try:
                if os.name == "nt":
                    os.rmdir(str(link_dir))
                else:
                    link_dir.unlink()
            except OSError:
                pass

