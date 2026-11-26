"""Prepare the isolated backend and build the Windows NSIS installer."""
import argparse
import os
import shutil
import subprocess
import json
import zipfile
import hashlib
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.prepare_desktop import ROOT, stage


def portable_archive():
    runtime = ROOT / "frontend/src-tauri/desktop-runtime"
    manifest = json.loads((runtime / "manifest.json").read_text(encoding="utf-8"))
    output = ROOT / "releases/SpaceDeletor-0.2.0-windows-x64.zip"
    output.parent.mkdir(exist_ok=True)
    executable = ROOT / "frontend/src-tauri/target/release/frontend.exe"
    partial = output.with_suffix(".zip.partial")
    with zipfile.ZipFile(partial, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.write(executable, "SpaceDeletor.exe")
        archive.write(runtime / "manifest.json", "desktop-runtime/manifest.json")
        archive.writestr("README.txt", "SpaceDeletor 0.2.0 / Windows x64\n\n"
                         "Extract the entire archive, then run SpaceDeletor.exe.\n"
                         "Keep desktop-runtime next to the executable.\n"
                         "Python is included. WebView2 is required.\n"
                         "Optional managed Cargo builds also require an installed Cargo toolchain.\n"
                         "From this folder, run desktop-runtime/python/python.exe -B "
                         "desktop-runtime/managed_cargo_entry.py PROJECT --database LEDGER --cargo CARGO.\n"
                         "Use the running app's workspace.sqlite, usually under "
                         "%LOCALAPPDATA%/com.yanghaoyv.frontend. Never use a copied workspace receipt.\n"
                         "Native UI acceptance is scoped to the tested runtime version.\n"
                         "Read-only runtime checks and native UI/OS execution checks have separate acceptance scopes.\n"
                         "Native UI retest is pending for runtime updates.\n"
                         "Restore UI and clean-machine acceptance have not been completed.\n"
                         "This build is unsigned and has not been validated on a clean machine.\n"
                         "No user data or cloud credentials are included.\n")
        for item in manifest["files"]:
            path = runtime / item["path"]
            if hashlib.sha256(path.read_bytes()).hexdigest() != item["sha256"]:
                raise RuntimeError(f"Runtime changed after preparation: {item['path']}")
            archive.write(path, "desktop-runtime/" + item["path"])
    partial.replace(output)
    report = {"artifact": str(output.relative_to(ROOT)), "bytes": output.stat().st_size,
              "sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
              "format": "portable_zip", "runtime_files": len(manifest["files"]),
              "installer": "NOT_BUILT", "clean_machine_acceptance": "NOT_RUN", "signed": False}
    (ROOT / "reports/desktop_build.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"Portable archive: {output} ({output.stat().st_size:,} bytes)")
    return output

def build(*, portable=False, no_bundle=False):
    node = shutil.which("node.exe" if os.name == "nt" else "node")
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    cargo = shutil.which("cargo.exe" if os.name == "nt" else "cargo")
    if not node or not npm or not cargo:
        raise RuntimeError("Node.js, npm and Cargo must be installed and available before staging the desktop runtime")
    cli = ROOT / "frontend/node_modules/@tauri-apps/cli/tauri.js"
    if not cli.is_file():
        raise RuntimeError("Tauri CLI missing; run npm ci in frontend before building")
    # Launch the installed JS entry directly, without an extra command shell.
    # Preserve explicit Cargo homes/offline settings and normalize PATH casing.
    environment = {k: v for k, v in os.environ.items() if k.casefold() != 'path'}
    directories = list(dict.fromkeys(str(Path(tool).parent) for tool in (node, npm, cargo)))
    environment['PATH'] = os.pathsep.join([*directories, os.environ.get('PATH', '')])
    command = [node, str(cli), "build", "--config", "src-tauri/tauri.bundle.json"]
    command += ["--no-bundle"] if no_bundle or portable else ["--bundles", "nsis"]
    stage()
    subprocess.run(command, cwd=ROOT / "frontend", shell=False, env=environment, check=True)
    if portable:
        portable_archive()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-bundle", action="store_true", help="Build the executable without an installer")
    parser.add_argument("--portable", action="store_true", help="Build a zip containing the executable and runtime")
    args = parser.parse_args()
    build(portable=args.portable, no_bundle=args.no_bundle)
