"""Scope, volume identity, link resolution, and path protection."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import sys
from typing import Optional

from app.space.models import ProtectionViolation, ValidationError

SYSTEM_PROTECTED_DIR_NAMES = {
    "system volume information",
    "$recycle.bin",
    "windows",
    "program files",
    "program files (x86)",
    "programdata",
    "recovery",
    "boot",
    "msocache",
}

# File attributes where NTFS/ReFS physical allocation may diverge from logical st_size:
# SPARSE (0x200), COMPRESSED (0x800), OFFLINE (0x1000), RECALL_ON_OPEN (0x40000),
# UNPINNED (0x100000), RECALL_ON_DATA_ACCESS (0x400000).
SPECIAL_ALLOCATION_ATTRIBUTES = 0x0200 | 0x0800 | 0x1000 | 0x00040000 | 0x00100000 | 0x00400000
ALLOCATION_SYSCALL_SIZE_THRESHOLD = 1024 * 1024  # 1 MiB (catches WOF-compressed binaries)

_GetCompressedFileSizeW = None
if os.name == "nt":
    try:
        _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        _GetCompressedFileSizeW = _k32.GetCompressedFileSizeW
        _GetCompressedFileSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
        _GetCompressedFileSizeW.restype = wintypes.DWORD
    except Exception:
        _GetCompressedFileSizeW = None


def _to_extended_win_path(path: Path) -> str:
    raw = str(path)
    if os.name == "nt" and len(raw) >= 248 and not raw.startswith(("\\\\?\\", "\\\\.\\")):
        if raw.startswith("\\\\"):
            return "\\\\?\\UNC\\" + raw[2:]
        return "\\\\?\\" + raw
    return raw


def get_allocated_bytes(
    path: Path,
    *,
    st_attrs: Optional[int] = None,
    logical_size: Optional[int] = None,
    force_syscall: bool = False,
) -> Optional[int]:
    """Return physical allocated disk bytes for a file without reading file content.

    On Windows NTFS, uncompressed/non-sparse/pinned local files report GetCompressedFileSizeW
    equal to st_size; checking cached DirEntry st_file_attributes avoids redundant kernel calls
    on millions of small normal files while accurately querying sparse, compressed, offline,
    cloud-placeholder, and >=1 MiB files. Set force_syscall=True for single-file detail checks.
    """
    if os.name == "nt":
        if not force_syscall and logical_size is not None and st_attrs is not None:
            if logical_size == 0:
                return 0
            if (st_attrs & SPECIAL_ALLOCATION_ATTRIBUTES) == 0 and logical_size < ALLOCATION_SYSCALL_SIZE_THRESHOLD:
                return logical_size
        if _GetCompressedFileSizeW is None:
            return None
        try:
            high = wintypes.DWORD(0)
            ctypes.set_last_error(0)
            low = _GetCompressedFileSizeW(_to_extended_win_path(path), ctypes.byref(high))
            if low == 0xFFFFFFFF:
                err = ctypes.get_last_error()
                if err != 0:
                    return None
            return (int(high.value) << 32) | int(low)
        except Exception:
            return None

    try:
        st = path.stat(follow_symlinks=False)
        blocks = getattr(st, "st_blocks", None)
        if blocks is not None:
            return int(blocks) * 512
    except OSError:
        pass
    return None


def normalize_root_path(raw_path: str) -> Path:
    """Validate and normalize a local session root path.
    Rejects device namespaces, UNC, ADS, and nonexistent paths.
    """
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValidationError("根目录路径不能为空")

    clean = raw_path.strip()
    # Reject device paths and UNC
    if clean.startswith(("\\\\.\\", "\\\\?\\", "//./", "//?/")):
        raise ValidationError("拒绝设备命名空间路径")
    if clean.startswith(("\\\\", "//")):
        raise ValidationError("拒绝 UNC / 网络共享路径")
    # Reject ADS
    if ":" in clean[2:]:
        raise ValidationError("拒绝备用数据流 (ADS) 路径")

    # Reject invalid characters or trailing dot/space in path components
    p = Path(clean).resolve()
    for part in p.parts[1:]:  # skip drive root like 'D:\\'
        if part.endswith((".", " ")):
            raise ValidationError(f"路径组件 '{part}' 包含非法尾部空格或句点")
        if any(c in part for c in '<>:"/\\|?*'):
            raise ValidationError(f"路径组件 '{part}' 包含非法文件名字符")

    if not p.exists():
        raise ValidationError(f"路径不存在: {clean}")
    if not p.is_dir():
        raise ValidationError(f"目标必须是目录或盘符: {clean}")

    return p


def get_volume_identity(path: Path) -> Optional[str]:
    """Retrieve stable volume identity (GUID or serial number) on Windows."""
    if os.name != "nt":
        try:
            return f"dev:{path.stat().st_dev}"
        except OSError:
            return None

    try:
        kernel32 = ctypes.windll.kernel32
        drive = os.path.splitdrive(str(path.resolve()))[0] + "\\"
        serial_number = wintypes.DWORD()
        max_component_len = wintypes.DWORD()
        flags = wintypes.DWORD()
        vol_name = ctypes.create_unicode_buffer(261)
        fs_name = ctypes.create_unicode_buffer(261)

        ok = kernel32.GetVolumeInformationW(
            ctypes.c_wchar_p(drive),
            vol_name,
            len(vol_name),
            ctypes.byref(serial_number),
            ctypes.byref(max_component_len),
            ctypes.byref(flags),
            fs_name,
            len(fs_name),
        )
        if ok:
            sn = serial_number.value
            return f"win_vol_sn:{sn:08X}"
    except Exception:
        pass

    try:
        return f"dev:{path.stat().st_dev}"
    except OSError:
        return None


def get_volume_info(path: Path) -> dict:
    """Retrieve filesystem type and volume info."""
    info = {"fs_name": "UNKNOWN", "serial_number": None, "identity": None}
    if os.name != "nt":
        try:
            info["identity"] = f"dev:{path.stat().st_dev}"
            info["fs_name"] = "POSIX"
        except OSError:
            pass
        return info

    try:
        kernel32 = ctypes.windll.kernel32
        drive = os.path.splitdrive(str(path.resolve()))[0] + "\\"
        serial_number = wintypes.DWORD()
        max_component_len = wintypes.DWORD()
        flags = wintypes.DWORD()
        vol_name = ctypes.create_unicode_buffer(261)
        fs_name = ctypes.create_unicode_buffer(261)

        ok = kernel32.GetVolumeInformationW(
            ctypes.c_wchar_p(drive),
            vol_name,
            len(vol_name),
            ctypes.byref(serial_number),
            ctypes.byref(max_component_len),
            ctypes.byref(flags),
            fs_name,
            len(fs_name),
        )
        if ok:
            sn = serial_number.value
            info["serial_number"] = f"{sn:08X}"
            info["identity"] = f"win_vol_sn:{sn:08X}"
            info["fs_name"] = fs_name.value
    except Exception:
        pass
    return info


def get_file_or_root_identity(path: Path) -> dict:
    """Retrieve file or directory identity for execution-time re-verification."""
    try:
        st = path.stat(follow_symlinks=False)
        return {
            "st_dev": st.st_dev,
            "st_ino": st.st_ino,
            "st_size": st.st_size,
            "st_mtime": st.st_mtime,
            "st_ctime": st.st_ctime,
        }
    except OSError as e:
        return {"error": str(e)}


def is_reparse_point(path: Path, entry: Optional[os.DirEntry] = None) -> bool:
    """Check if entry or path is a Windows reparse point (symlink, junction, cloud)."""
    if entry is not None:
        try:
            if entry.is_symlink():
                return True
        except OSError:
            pass

    if os.name == "nt":
        try:
            attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))
            if attrs not in (-1, 0xFFFFFFFF) and (attrs & 0x400):  # FILE_ATTRIBUTE_REPARSE_POINT
                return True
        except Exception:
            pass

    try:
        return path.is_symlink()
    except OSError:
        return False


def normalize_rel_key(rel_path: str) -> str:
    """Normal comparison key (lowercase, normalized forward slashes) for Windows matching."""
    norm = os.path.normpath(rel_path).replace("\\", "/")
    if norm in (".", "/"):
        return ""
    return norm.lower()


def is_path_within(parent: Path, child: Path) -> bool:
    """Verify child path is strictly inside parent directory."""
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def check_root_identity_and_reparse(
    root: Path | str,
    stored_identity: Optional[dict] = None,
    stored_volume_identity: Optional[str] = None,
) -> Path:
    """Verify lexical root and its ancestors are not reparse points, and root identity matches.
    Resolving first must not erase link evidence.
    Returns resolved root Path if valid.
    """
    raw_root = Path(root)
    # Check lexical root existence
    if not raw_root.exists():
        raise ValidationError(f"根目录不存在: {raw_root}")
    if not raw_root.is_dir():
        raise ValidationError(f"目标必须是目录: {raw_root}")

    # 1. Check all lexical ancestors and root itself for reparse points
    if is_reparse_point(raw_root):
        raise ProtectionViolation(f"会话根目录属于符号链接或重解析点: {raw_root}")
    parts = raw_root.parts
    if parts:
        curr = Path(parts[0])
        for part in parts[1:]:
            curr = curr / part
            if is_reparse_point(curr):
                raise ProtectionViolation(f"会话根目录或其祖先路径包含重解析点或链接: {curr}")

    # 2. Check stored root identity (st_ino, st_dev)
    if stored_identity:
        curr_id = get_file_or_root_identity(raw_root)
        if curr_id.get("error"):
            raise ProtectionViolation(f"无法获取根目录身份: {curr_id.get('error')}")
        if stored_identity.get("st_ino") is not None and curr_id.get("st_ino") != stored_identity.get("st_ino"):
            raise ProtectionViolation("根目录文件系统标识 (inode/file_id) 发生变动，疑似目录被替换或重定向")
        if stored_identity.get("st_dev") is not None and curr_id.get("st_dev") != stored_identity.get("st_dev"):
            raise ProtectionViolation("根目录设备标识 (st_dev) 发生变动，拒绝执行")

    # 3. Check volume identity
    if stored_volume_identity and stored_volume_identity.startswith(("win_vol_sn:", "dev:")):
        curr_vol = get_volume_identity(raw_root)
        if curr_vol and curr_vol != stored_volume_identity:
            raise ProtectionViolation(f"根目录所在卷标识已改变 ({curr_vol} != {stored_volume_identity})")

    return raw_root.resolve()


def check_protection(
    session_root: Path,
    target_path: Path,
    keep_paths: list[str],
    exclude_paths: list[str],
    runtime_dirs: list[Path] = ()
) -> None:
    """Verify target path is not protected or disallowed for disposal.
    Raises ProtectionViolation if target cannot be disposed.
    """
    raw_root = Path(session_root)
    raw_target = Path(target_path)

    # 0. Check lexical root and all its ancestors for reparse points / links
    if is_reparse_point(raw_root):
        raise ProtectionViolation(f"扫描会话根目录属于符号链接或重解析点: {raw_root}")
    if raw_root.parts:
        curr = Path(raw_root.parts[0])
        for part in raw_root.parts[1:]:
            curr = curr / part
            if is_reparse_point(curr):
                raise ProtectionViolation(f"扫描会话根目录祖先路径包含符号链接或重解析点: {curr}")

    # 0b. Check lexical target path relative to lexical root before resolving
    try:
        lex_rel = raw_target.relative_to(raw_root)
        curr = raw_root
        for part in lex_rel.parts:
            curr = curr / part
            if is_reparse_point(curr):
                raise ProtectionViolation(f"目标路径包含符号链接或重解析点: {curr}")
    except ValueError:
        pass  # If not lexically relative, will be caught after resolve

    root_res = raw_root.resolve()
    target_res = raw_target.resolve()

    # 1. Target cannot be session root itself or drive root
    if target_res == root_res or raw_target == raw_root:
        raise ProtectionViolation("禁止将扫描会话根目录或盘符本身作为回收目标")
    if target_res.parent == target_res or raw_target.parent == raw_target:
        raise ProtectionViolation("禁止将驱动器根目录作为回收目标")

    # 2. Target must be within session root
    try:
        rel = target_res.relative_to(root_res)
        rel_key = normalize_rel_key(rel.as_posix())
    except ValueError:
        raise ProtectionViolation(f"目标超出当前会话根目录范围: {target_path}")

    # Check for symlink / reparse point in target or its path under root (after resolve as well)
    if is_reparse_point(raw_target) or is_reparse_point(target_res):
        raise ProtectionViolation("目标属于符号链接或重解析点，受保护不可处置")
    curr = root_res
    for part in rel.parts:
        curr = curr / part
        if is_reparse_point(curr):
            raise ProtectionViolation("目标路径包含符号链接或重解析点，受保护不可处置")

    # 3. Check OS drive-root protected system directories (e.g. C:\Windows, D:\$Recycle.Bin),
    # without false-positiving on nested user project folders like D:\app\src\windows or recovery.
    for candidate_p in (raw_target, target_res):
        c_parts = candidate_p.parts
        if len(c_parts) >= 2 and c_parts[1].lower() in SYSTEM_PROTECTED_DIR_NAMES:
            raise ProtectionViolation(f"目标包含受保护的系统目录: {c_parts[1]}")

    # 4. Check program runtime / database self-protection
    for rd in runtime_dirs:
        try:
            runtime = Path(rd).resolve()
            if target_res == runtime or is_path_within(runtime, target_res) or is_path_within(target_res, runtime):
                raise ProtectionViolation("目标属于或包含程序自身运行时或数据库目录，受保护不可处置")
        except ProtectionViolation:
            raise
        except Exception:
            pass

    # 5. Check user keep paths (both exact and subpath)
    for kp in keep_paths:
        kp_norm = normalize_rel_key(kp)
        if not kp_norm:
            continue
        if rel_key == kp_norm or rel_key.startswith(kp_norm + "/"):
            raise ProtectionViolation(f"目标属于用户保留 (keep) 范围: {kp}")
        if kp_norm.startswith(rel_key + "/"):
            raise ProtectionViolation(f"目标内部包含受用户保护的后代条目 (keep): {kp}，祖先目录无法绕过保护")


def check_lexical_link_descendant_protection(
    session_root: Path,
    verified_parent_dir: Path,
    entry_name: str,
    keep_paths: list[str],
    runtime_dirs: list[Path] = (),
) -> None:
    """Validate a reparse-point child entry inside an already-verified directory tree
    using strictly lexical paths (never resolving or following the link target).
    """
    root_res = Path(session_root).resolve()
    parent_res = Path(verified_parent_dir).resolve()
    lex_entry = parent_res / entry_name
    if len(lex_entry.parts) == 2 and entry_name.lower() in SYSTEM_PROTECTED_DIR_NAMES:
        raise ProtectionViolation(f"目录内部链接命中受保护系统目录: {entry_name}")
    try:
        rel = lex_entry.relative_to(root_res)
        rel_key = normalize_rel_key(rel.as_posix())
    except ValueError:
        raise ProtectionViolation(f"目录内部链接超出当前会话范围: {lex_entry}")

    for rd in runtime_dirs:
        try:
            runtime_rel = Path(rd).resolve().relative_to(root_res)
            rt_key = normalize_rel_key(runtime_rel.as_posix())
            if rt_key and (rel_key == rt_key or rel_key.startswith(rt_key + "/") or rt_key.startswith(rel_key + "/")):
                raise ProtectionViolation("目录内部链接触及程序运行时或数据库目录，受保护不可处置")
        except ProtectionViolation:
            raise
        except ValueError:
            pass

    for kp in keep_paths:
        kp_norm = normalize_rel_key(kp)
        if not kp_norm:
            continue
        if rel_key == kp_norm or rel_key.startswith(kp_norm + "/"):
            raise ProtectionViolation(f"目录内部链接属于用户保留 (keep) 范围: {kp}")
        if kp_norm.startswith(rel_key + "/"):
            raise ProtectionViolation(f"目录内部链接包含受用户保护的后代路径 (keep): {kp}")
