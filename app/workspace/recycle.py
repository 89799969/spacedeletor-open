"""Windows recycling requires the Shell's concrete Recycle Bin item receipt.

No Windows fallback to the legacy delete API: a missing COM dependency fails
before queuing any mutation. Other platforms retain Send2Trash's adapter.
"""
import os
from pathlib import Path


def recycle(path):
    if os.name == 'nt':
        return recycle_windows(path)
    from send2trash import send2trash
    send2trash(path)
    return {'backend': 'send2trash', 'source': str(path)}


def recycle_windows(path):
    try:
        import pythoncom
        import pywintypes
        from win32com.shell import shell, shellcon
        from win32com.server.exception import COMException
        from send2trash.win.IFileOperationProgressSink import FileOperationProgressSink
    except ImportError as exc:
        raise OSError('Windows 回收站组件不可用，未开始移动；请修复运行环境') from exc

    source = Path(path)
    if not source.is_absolute() or str(source).startswith('\\\\'):
        raise ValueError('回收站操作仅接受本机完整路径')

    class ReceiptSink(FileOperationProgressSink):
        def __init__(self):
            super().__init__()
            self.receipt = None

        def PreDeleteItem(self, flags, item):
            if not flags & shellcon.TSF_DELETE_RECYCLE_IF_POSSIBLE:
                # Raising propagates an HRESULT through pywin32's COM gateway;
                # returning an integer alone is not reliable for a void wrapper.
                raise COMException('无法确认使用回收站，取消操作', hresult=-2147467260)

        def PostDeleteItem(self, flags, item, result, newly_created):
            # Shell success codes can be positive (for example a recycled-item
            # success code). HRESULT failure is the high bit, not nonzero.
            if result & 0x80000000 or newly_created is None:
                raise COMException('未取得回收站项目回执', hresult=-2147467260)
            destination = newly_created.GetDisplayName(shellcon.SIGDN_FILESYSPATH)
            if not destination:
                raise COMException('回收站项目没有文件系统路径', hresult=-2147467260)
            self.receipt = {'backend': 'windows_ifileoperation', 'source': str(source),
                            'destination': destination, 'operation_hresult': result}

    pythoncom.CoInitialize()
    operation = wrapped = item = None
    try:
        sink = ReceiptSink()
        wrapped = pythoncom.WrapObject(sink, shell.IID_IFileOperationProgressSink)
        operation = pythoncom.CoCreateInstance(shell.CLSID_FileOperation, None,
                                                pythoncom.CLSCTX_ALL, shell.IID_IFileOperation)
        # Windows 8+: explicit recycle, undo record and stop on error. Never
        # request a permanent delete or use an automatic legacy fallback.
        operation.SetOperationFlags(shellcon.FOF_SILENT | shellcon.FOF_NOCONFIRMATION
                                    | shellcon.FOF_NOERRORUI | shellcon.FOFX_EARLYFAILURE
                                    | 0x00080000 | 0x20000000)
        item = shell.SHCreateItemFromParsingName(str(source), None, shell.IID_IShellItem)
        operation.DeleteItem(item, wrapped)
        result = operation.PerformOperations()
        if result or operation.GetAnyOperationsAborted() or not sink.receipt:
            raise OSError('回收站操作中断或未取得完整回执，需核验；不会自动重试')
        return sink.receipt
    except pywintypes.com_error as exc:
        raise OSError('Windows 回收站操作未取得完整回执，需核验；不会自动重试') from exc
    finally:
        operation = wrapped = item = None
        pythoncom.CoUninitialize()
