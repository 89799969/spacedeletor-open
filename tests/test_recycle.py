"""Callback failures exercise the OS boundary without moving real files."""
import sys
from pathlib import Path

import pytest

from app.workspace.recycle import recycle_windows


@pytest.fixture
def windows_api(monkeypatch, tmp_path):
    pythoncom = pytest.importorskip('pythoncom')
    from win32com.shell import shell, shellcon
    from win32com.server.exception import COMException
    events = []
    state = {'flags': shellcon.TSF_DELETE_RECYCLE_IF_POSSIBLE, 'hresult': 0x270008,
             'item': True, 'destination': str(tmp_path / 'bin-item'), 'aborted': False}
    class Item:
        def GetDisplayName(self, kind):
            assert kind == shellcon.SIGDN_FILESYSPATH
            return state['destination']
    class Operation:
        def SetOperationFlags(self, flags):
            assert flags & 0x00080000  # FOFX_RECYCLEONDELETE
            assert flags & shellcon.FOFX_EARLYFAILURE
        def DeleteItem(self, item, sink):
            self.sink = sink
            events.append('queued')
        def PerformOperations(self):
            try:
                self.sink.PreDeleteItem(state['flags'], Item())
                events.append('mutation')
                self.sink.PostDeleteItem(state['flags'], Item(), state['hresult'],
                                         Item() if state['item'] else None)
            except COMException:
                state['aborted'] = True
            return 0
        def GetAnyOperationsAborted(self):
            return state['aborted']
    monkeypatch.setattr(pythoncom, 'CoInitialize', lambda: events.append('init'))
    monkeypatch.setattr(pythoncom, 'CoUninitialize', lambda: events.append('uninit'))
    monkeypatch.setattr(pythoncom, 'WrapObject', lambda sink, iid: sink)
    monkeypatch.setattr(pythoncom, 'CoCreateInstance', lambda *args: Operation())
    monkeypatch.setattr(shell, 'SHCreateItemFromParsingName', lambda *args: Item())
    return state, events, tmp_path / 'cache'


def test_positive_shell_success_retains_specific_bin_item(windows_api):
    state, events, source = windows_api
    receipt = recycle_windows(str(source))
    assert receipt == {'backend': 'windows_ifileoperation', 'source': str(source),
                       'destination': state['destination'], 'operation_hresult': 0x270008}
    assert events == ['init', 'queued', 'mutation', 'uninit']


@pytest.mark.parametrize('failure', ['missing_item', 'failed_hresult', 'empty_destination', 'aborted'])
def test_no_complete_bin_receipt_is_never_reported_as_success(windows_api, failure):
    state, events, source = windows_api
    if failure == 'missing_item':
        state['item'] = False
    elif failure == 'failed_hresult':
        state['hresult'] = 0x80004005
    elif failure == 'empty_destination':
        state['destination'] = ''
    else:
        state['aborted'] = True
    with pytest.raises(OSError):
        recycle_windows(str(source))
    assert events[-1] == 'uninit'


def test_callback_refuses_non_recycle_before_mutation(windows_api):
    state, events, source = windows_api
    state['flags'] = 0
    with pytest.raises(OSError):
        recycle_windows(str(source))
    assert 'mutation' not in events and events[-1] == 'uninit'


def test_missing_windows_dependency_has_no_legacy_fallback(windows_api, monkeypatch):
    _, events, source = windows_api
    monkeypatch.setitem(sys.modules, 'pythoncom', None)
    with pytest.raises(OSError, match='组件不可用'):
        recycle_windows(str(source))
    assert events == []


@pytest.mark.parametrize('path', ['relative/cache', '\\\\server\\share\\cache'])
def test_relative_and_network_paths_never_queue_delete(windows_api, path):
    _, events, _ = windows_api
    with pytest.raises(ValueError):
        recycle_windows(path)
    assert events == []
