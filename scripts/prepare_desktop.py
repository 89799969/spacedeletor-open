"""Stage an isolated Windows runtime using installed, locked distributions only."""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata as metadata
import json
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
DEST = ROOT / "frontend/src-tauri/desktop-runtime"


def locked_requirements(path):
    return [tuple(line.split("==")) for line in path.read_text(encoding="utf-8").splitlines()
            if line and not line.startswith("#")]


def stage(root=ROOT, destination=DEST):
    root, destination = root.resolve(), destination.resolve()
    # This script owns exactly one staging folder, never a caller-selected tree.
    if destination != root / "frontend/src-tauri/desktop-runtime":
        raise ValueError("Unexpected runtime staging path")
    if destination.is_symlink() or destination.is_junction():
        raise ValueError("Runtime staging directory must not be a link")
    runtime = root / ".runtime/python"
    if not (runtime / "python.exe").is_file():
        raise RuntimeError("Windows Python 3.12 embeddable runtime is required at .runtime/python")
    packages = locked_requirements(root / "requirements-runtime.lock.txt")
    distributions = []
    for name, version in packages:
        dist = metadata.distribution(name)
        if dist.version != version:
            raise RuntimeError(f"{name}: installed {dist.version}, expected {version}")
        distributions.append(dist)
    if destination.exists():
        # Verify every path before recursive removal (Windows junctions included).
        for path in destination.rglob("*"):
            if path.is_symlink() or path.is_junction() or not path.resolve().is_relative_to(destination):
                raise ValueError(f"Linked staging resource: {path.name}")
        shutil.rmtree(destination)
    destination.mkdir(parents=True)
    python_dir = destination / "python"
    shutil.copytree(runtime, python_dir, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (python_dir / "python312._pth").write_text(
        "python312.zip\n.\n../site-packages\n../site-packages/win32\n"
        "../site-packages/win32/lib\n..\nimport site\n", encoding="utf-8")
    site = destination / "site-packages"
    site.mkdir()
    for dist in distributions:
        for relative in dist.files or []:
            relative = Path(str(relative))
            # Wheel scripts installed outside site-packages are not runtime imports.
            if ".." in relative.parts or relative.suffix == ".pyc" or "__pycache__" in relative.parts:
                continue
            source = dist.locate_file(relative)
            target = site / relative
            if source.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
    shutil.copytree(root / "app", destination / "app",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copytree(root / "agent_tools", destination / "agent_tools",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copytree(root / "artifact_tools", destination / "artifact_tools",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (destination / 'scripts').mkdir()
    shutil.copy2(root / 'scripts/read_npm_cache.mjs', destination / 'scripts/read_npm_cache.mjs')
    shutil.copy2(root / "desktop_entry.py", destination)
    shutil.copy2(root / "managed_cargo_entry.py", destination)
    shutil.copy2(root / "requirements-runtime.lock.txt", destination)
    # Verify imports in the staged interpreter, isolated from the project's venv.
    subprocess.run([str(python_dir / "python.exe"), "-B", "-c",
                    "import app.desktop, app.main, app.space.service, app.space.api, httpx, send2trash, pythoncom; "
                    "from win32com.shell import shell; print('Isolated runtime imports OK')"],
                   cwd=destination, check=True)
    manifest = {"python": "3.12", "packages": dict(packages), "files": []}
    for path in sorted(destination.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            manifest["files"].append({"path": path.relative_to(destination).as_posix(),
                                      "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                                      "bytes": path.stat().st_size})
    (destination / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    config = root / "frontend/src-tauri/tauri.bundle.json"
    config.write_text(json.dumps({"bundle": {"resources": {"desktop-runtime/": "desktop-runtime/"}}}, indent=2), encoding="utf-8")
    print(f"Staged {len(manifest['files'])} files, {sum(p['bytes'] for p in manifest['files']):,} bytes")
    return manifest


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__).parse_args()
    stage()
