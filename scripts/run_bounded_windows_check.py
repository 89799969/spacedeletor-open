"""Run one noninteractive Windows check with a deadline and optional stop signal.

Choose a fresh cancel-file path for each check. Creating that file stops only
the process tree launched by this runner. It does not cancel an IDE conversation.
The runner returns 124 for a deadline, 130 for a stop, and 125 for a setup error.
"""

import argparse
import ctypes
from ctypes import wintypes
import math
import os
from pathlib import Path
import subprocess
import sys
import time


JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
PROCESS_SET_QUOTA = 0x0100
PROCESS_TERMINATE = 0x0001


class BasicLimits(ctypes.Structure):
    _fields_ = [
        ("process_time", ctypes.c_longlong),
        ("job_time", ctypes.c_longlong),
        ("flags", wintypes.DWORD),
        ("minimum_working_set", ctypes.c_size_t),
        ("maximum_working_set", ctypes.c_size_t),
        ("active_process_limit", wintypes.DWORD),
        ("affinity", ctypes.c_size_t),
        ("priority_class", wintypes.DWORD),
        ("scheduling_class", wintypes.DWORD),
    ]


class ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("basic", BasicLimits),
        ("io_counters", ctypes.c_ulonglong * 6),
        ("process_memory", ctypes.c_size_t),
        ("job_memory", ctypes.c_size_t),
        ("peak_process_memory", ctypes.c_size_t),
        ("peak_job_memory", ctypes.c_size_t),
    ]


def run_check(command, seconds, cancel_file):
    if cancel_file and cancel_file.exists():
        print("Stopped before launch: cancel signal already exists.", file=sys.stderr)
        return 130

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = (
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD
    )
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())

    child = None
    try:
        limits = ExtendedLimits()
        limits.basic.flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(
            job, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            raise ctypes.WinError(ctypes.get_last_error())

        # Gate startup until Windows takes ownership of the whole process tree.
        # EOF lets the bootstrap exit without ever starting the actual command.
        bootstrap = (
            "import subprocess, sys\n"
            "if sys.stdin.buffer.read(1) == b'1':\n"
            "    raise SystemExit(subprocess.call(sys.argv[1:], stdin=subprocess.DEVNULL))\n"
        )
        child = subprocess.Popen(
            [sys.executable, "-B", "-c", bootstrap, *command], stdin=subprocess.PIPE
        )
        access = PROCESS_SET_QUOTA | PROCESS_TERMINATE
        process = kernel.OpenProcess(access, False, child.pid)
        if not process:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not kernel.AssignProcessToJobObject(job, process):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel.CloseHandle(process)

        if cancel_file and cancel_file.exists():
            print("Stopped before launch: cancel signal received.", file=sys.stderr)
            return 130
        child.stdin.write(b"1")
        child.stdin.close()
        deadline = time.monotonic() + seconds
        while child.poll() is None:
            if cancel_file and cancel_file.exists():
                print("Stopped by cancel signal.", file=sys.stderr)
                return 130
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                print(f"Check exceeded {seconds:g} seconds.", file=sys.stderr)
                return 124
            time.sleep(min(remaining, 0.1))
        return child.returncode
    finally:
        if child and not child.stdin.closed:
            child.stdin.close()
        kernel.CloseHandle(job)
        if child:
            child.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", required=True, type=float, help="deadline in seconds")
    parser.add_argument("--cancel-file", type=Path, help="fresh path to watch for a stop signal")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command or not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("Supply a command and a positive finite timeout.")
    if os.name != "nt":
        parser.error("This runner requires Windows.")
    try:
        return run_check(command, args.timeout, args.cancel_file)
    except KeyboardInterrupt:
        return 130
    except OSError as exc:
        print(f"Unable to run check in its Windows job: {exc}", file=sys.stderr)
        return 125


if __name__ == "__main__":
    raise SystemExit(main())
