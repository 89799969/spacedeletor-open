"""Launch the local workspace backend and web/native frontend."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import json
import queue
import signal
import threading


def select_python(root):
    candidates = [root / ".runtime/python/python.exe", root / ".venv/Scripts/python.exe", Path(sys.executable)]
    required = 'import fastapi, uvicorn, send2trash'
    if os.name == 'nt':
        required += '; import pythoncom; from win32com.shell import shell'
    for candidate in candidates:
        if candidate.exists():
            try:
                probe = subprocess.run([str(candidate), '-B', '-c', required],
                                       capture_output=True, timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                continue
            if probe.returncode == 0:
                return str(candidate)
    raise RuntimeError('Install requirements-runtime.lock.txt into .venv; web and recycling components are required')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--web", action="store_true")
    parser.add_argument("--backend-only", action="store_true")
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    processes = []
    try:
        if args.web or args.backend_only:
            python = select_python(root)
            backend = subprocess.Popen([python, "-B", str(root / "desktop_entry.py"), "--data-dir",
                                        str(root / ".runtime"), "--port", "8000"], cwd=root,
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            processes.append(backend)
            ready = queue.Queue()
            threading.Thread(target=lambda: ready.put(backend.stdout.readline()), daemon=True).start()
            try:
                message = json.loads(ready.get(timeout=20))
                if message["protocol"] != 1 or backend.poll() is not None:
                    raise RuntimeError("Backend failed to start")
            except (queue.Empty, ValueError, KeyError) as exc:
                raise RuntimeError("Backend startup failed. Check the diagnostic output and port 8000.") from exc
            print("Workspace backend ready: http://127.0.0.1:8000", flush=True)
        if not args.backend_only:
            npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
            if not npm:
                raise RuntimeError("Node.js / npm is required for the frontend")
            command = [npm, "run", "dev"] if args.web else [npm, "run", "tauri", "dev"]
            processes.append(subprocess.Popen(command, cwd=root / "frontend", shell=os.name == "nt",
                             creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0))
        if not args.backend_only:
            print("Web UI: http://localhost:1420" if args.web else "Desktop owns its local backend lifecycle.", flush=True)
        while all(process.poll() is None for process in processes):
            try:
                processes[0].wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
    except KeyboardInterrupt:
        pass
    finally:
        for process in reversed(processes):
            if process.poll() is None:
                if process.stdin:
                    process.stdin.close()
                elif os.name == "nt":
                    process.send_signal(signal.CTRL_BREAK_EVENT)
                else:
                    process.terminate()
                try:
                    process.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    if os.name == "nt" and not process.stdin:
                        # Only the process tree spawned above, never a port lookup.
                        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True)
                    else:
                        process.kill()
                    process.wait()


if __name__ == "__main__":
    main()
