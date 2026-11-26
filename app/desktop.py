"""Owned local service: one ready message on stdout, stdin EOF requests shutdown.

The desktop host holds stdin open. Closing/crashing the host closes the pipe,
so the backend drains requests and cancels background scans without an HTTP
shutdown endpoint. Uvicorn diagnostics go to stderr, separate from the protocol.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from pathlib import Path
import socket
import sys
import threading
from contextlib import contextmanager

import uvicorn


class OwnedServer(uvicorn.Server):
    async def startup(self, sockets=None):
        await super().startup(sockets)
        if self.started:
            port = sockets[0].getsockname()[1]
            print(json.dumps({"protocol": 1, "base_url": f"http://127.0.0.1:{port}/api/v1/workspace"}), flush=True)


@contextmanager
def own_data_directory(directory):
    # SQLite is shared by tasks, but startup recovery assumes one service owner.
    with (directory / "backend.lock").open("a+b") as lock:
        if lock.seek(0, 2) == 0:
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("Application data is already in use by another backend") from exc
        try:
            yield
        finally:
            if os.name == "nt":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock, fcntl.LOCK_UN)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    args.data_dir.mkdir(parents=True, exist_ok=True)
    os.environ["SPACEDELETOR_DATA_DIR"] = str(args.data_dir.resolve())
    # Bind before readiness is announced; never attach to an unrelated service.
    with own_data_directory(args.data_dir), socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", args.port))
        listener.listen(128)
        listener.setblocking(False)
        server = OwnedServer(uvicorn.Config(
            "app.main:app", host="127.0.0.1", port=args.port,
            access_log=False, log_level="info",
            # Leave time for application teardown if a request never completes.
            timeout_graceful_shutdown=5,
        ))
        owner_fd = sys.stdin.fileno()
        def watch_owner():
            try:
                # A blocked daemon must not own a BufferedReader lock when a
                # console interrupt ends the interpreter before owner EOF.
                while os.read(owner_fd, 1):
                    pass
            finally:
                server.should_exit = True
                logging.getLogger("uvicorn.error").info("Desktop owner input ended; requesting shutdown")
        threading.Thread(target=watch_owner, name="desktop-owner", daemon=True).start()
        try:
            asyncio.run(server.serve(sockets=[listener]))
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
