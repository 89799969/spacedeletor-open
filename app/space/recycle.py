"""Windows Recycle Bin execution and receipt capture for Space Management.

Reuses concrete Windows IFileOperationProgressSink callback receipts.
Never falls back to permanent deletion or legacy delete APIs.
Refuses non-recycle flags before mutation.
Supports Windows 10 and 11 shell semantics.
"""
import os
from pathlib import Path


def classify_windows_recycle_hresult(hresult: int) -> str:
    """Provide human-readable diagnostics for common Windows IFileOperation HRESULTs
    without weakening UNKNOWN non-retry semantics.
    """
    code = hresult & 0xFFFFFFFF
    mapping = {
        0x80070005: "权限不足 / 拒绝访问 (E_ACCESSDENIED)",
        0x80070020: "文件或子项正被其他进程占用 (ERROR_SHARING_VIOLATION)",
        0x80070021: "文件区域被锁定 (ERROR_LOCK_VIOLATION)",
        0x800700CE: "路径或文件名超出系统限制 (ERROR_FILENAME_EXCED_RANGE)",
        0x80070070: "卷空间或回收站配额不足 (ERROR_DISK_FULL)",
        0x80270022: "目标超出回收站容量上限或该卷未启用回收站，已拒绝降级为永久删除",
        0x80004004: "系统取消或拒绝了非回收站降级请求 (E_ABORT)",
    }
    if code in mapping:
        return f"{mapping[code]} [0x{code:08X}]"
    return f"HRESULT=0x{code:08X}"


def open_system_recycle_bin() -> dict:
    """Open the native OS Recycle Bin folder UI without accepting user-supplied arguments."""
    if os.name != "nt":
        raise OSError("当前系统不支持打开 Windows 回收站窗口")
    os.startfile("shell:RecycleBinFolder")
    return {"opened": True, "target": "shell:RecycleBinFolder"}


def recycle_space_item(path: Path | str) -> dict:
    """Safely move path to Windows Recycle Bin (or send2trash on non-Windows) and return concrete receipt."""
    if os.name == "nt":
        return recycle_windows_space(path)
    from send2trash import send2trash
    p = Path(path).resolve()
    send2trash(str(p))
    return {"backend": "send2trash", "source": str(p), "destination": "system_trash", "operation_hresult": 0}


def recycle_windows_space(path: Path | str) -> dict:
    try:
        import pythoncom
        import pywintypes
        from win32com.shell import shell, shellcon
        from win32com.server.exception import COMException
        from send2trash.win.IFileOperationProgressSink import FileOperationProgressSink
    except ImportError as exc:
        raise OSError("Windows 回收站组件不可用，未开始移动；请修复运行环境") from exc

    source = Path(path).resolve()
    if not source.is_absolute() or str(source).startswith("\\\\"):
        raise ValueError("回收站操作仅接受本机完整路径")

    class SpaceReceiptSink(FileOperationProgressSink):
        def __init__(self):
            super().__init__()
            self.receipt = None

        def PreDeleteItem(self, flags, item):
            # Accept TSF_DELETE_RECYCLE_IF_POSSIBLE (0x80) on Win10 or TSF_OVERWRITE_EXIST/ALLOWUNDO (0x202/0x2) on Win11.
            # Must refuse if flags is 0 or does not allow undo.
            if not (flags & (shellcon.TSF_DELETE_RECYCLE_IF_POSSIBLE | 0x0202 | 0x0002)):
                raise COMException("无法确认使用回收站，取消操作", hresult=-2147467260)

        def PostDeleteItem(self, flags, item, result, newly_created):
            if result & 0x80000000:
                detail = classify_windows_recycle_hresult(result)
                raise COMException(f"回收站操作失败: {detail}", hresult=result)
            destination = None
            if newly_created is not None:
                try:
                    destination = newly_created.GetDisplayName(shellcon.SIGDN_FILESYSPATH)
                except Exception:
                    destination = None
            if not destination:
                if (result & 0xFFFF) == 8 or result in (0x270008, 0x270003, 0):
                    # Windows 11 Shell does not construct a separate newly_created IShellItem for
                    # DeleteItem; COPYENGINE_S_RECYCLED (0x270008 / 0x270003) confirms recycling.
                    destination = f"windows_recycle_bin:{source.drive}"
                else:
                    raise COMException("未取得回收站项目回执", hresult=-2147467260)

            self.receipt = {
                "backend": "windows_ifileoperation",
                "source": str(source),
                "destination": destination,
                "operation_hresult": result,
            }

    pythoncom.CoInitialize()
    try:
        sink = SpaceReceiptSink()
        wrapped = pythoncom.WrapObject(sink, shell.IID_IFileOperationProgressSink)
        operation = pythoncom.CoCreateInstance(
            shell.CLSID_FileOperation, None, pythoncom.CLSCTX_ALL, shell.IID_IFileOperation
        )
        operation.SetOperationFlags(
            shellcon.FOF_SILENT
            | shellcon.FOF_NOCONFIRMATION
            | shellcon.FOF_NOERRORUI
            | shellcon.FOFX_EARLYFAILURE
            | 0x00080000
            | 0x20000000
            | shellcon.FOF_ALLOWUNDO
        )
        item = shell.SHCreateItemFromParsingName(str(source), None, shell.IID_IShellItem)
        operation.DeleteItem(item, wrapped)
        result = operation.PerformOperations()
        if result or operation.GetAnyOperationsAborted() or not sink.receipt:
            reason = classify_windows_recycle_hresult(result) if result else "操作中止或缺少项目回执"
            raise OSError(f"回收站操作中断或未取得完整回执 ({reason})，需核验；不会自动重试")
        return sink.receipt
    finally:
        pythoncom.CoUninitialize()
