"""Check and extract the delivered ZIP, then smoke its relocated local backend."""
import hashlib
import argparse
import json
from pathlib import Path, PurePosixPath
import tempfile
import zipfile
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.smoke_desktop_runtime import ROOT, main as runtime_smoke


def main(cargo=None, recycle_disposable=False):
    artifact = ROOT / "releases/SpaceDeletor-0.2.0-windows-x64.zip"
    build = json.loads((ROOT / "reports/desktop_build.json").read_text(encoding="utf-8"))
    assert hashlib.sha256(artifact.read_bytes()).hexdigest() == build["sha256"]
    with tempfile.TemporaryDirectory(prefix="portable-acceptance-", dir=ROOT / ".runtime") as temporary:
        destination = Path(temporary).resolve()
        assert destination.is_relative_to((ROOT / ".runtime").resolve())
        with zipfile.ZipFile(artifact) as archive:
            assert archive.testzip() is None
            for item in archive.infolist():
                path = PurePosixPath(item.filename)
                assert not path.is_absolute() and ".." not in path.parts
                assert (destination / item.filename).resolve().is_relative_to(destination)
            archive.extractall(destination)
        executable = (destination / "SpaceDeletor.exe").read_bytes()
        assert executable[:2] == b"MZ"
        pe_offset = int.from_bytes(executable[60:64], "little")
        assert executable[pe_offset:pe_offset + 4] == b"PE\0\0"
        assert int.from_bytes(executable[pe_offset + 4:pe_offset + 6], "little") == 0x8664
        native = "NOT_RUN"
        native_report = ROOT / 'reports/native_gui_acceptance.json'
        if native_report.exists():
            observed = json.loads(native_report.read_text(encoding='utf-8'))
            runtime = destination / 'desktop-runtime'
            manifest_bytes = (runtime / 'manifest.json').read_bytes()
            components_match = (
                observed.get('status') == 'PASSED_READ_ONLY'
                and observed.get('exe_sha256') == hashlib.sha256(executable).hexdigest()
                and observed.get('runtime_manifest_sha256') == hashlib.sha256(manifest_bytes).hexdigest()
                and all(hashlib.sha256((runtime / item['path']).read_bytes()).hexdigest() == item['sha256']
                        for item in json.loads(manifest_bytes)['files'])
            )
            if components_match:
                native = {"status": "PASSED_READ_ONLY_COMPONENT_MATCH",
                          "report": "reports/native_gui_acceptance.json",
                          "tested_artifact_sha256": observed['tested_artifact_sha256'],
                          "scope": "Connection, native folder selection, scan, selection, preview and normal close; no file moves"}
        runtime_smoke(destination / "desktop-runtime")
        helper = 'NOT_RUN'
        if cargo:
            from scripts.smoke_packaged_build import main as helper_smoke
            helper = helper_smoke(destination / 'desktop-runtime', cargo)
        recycled = 'NOT_RUN'
        if recycle_disposable:
            from scripts.smoke_packaged_recycle import main as recycle_smoke
            recycled = recycle_smoke(destination / 'desktop-runtime')
        report = {"zip_integrity": True, "windows_x64_executable": True,
                  "extracted_runtime_scan": "PASSED", "source_environment_required": False,
                  "native_gui_acceptance": native, "clean_machine_acceptance": "NOT_RUN",
                  "managed_build_helper": helper,
                  "disposable_fixture_recycle": recycled,
                  "sha256": build["sha256"]}
        (ROOT / "reports/portable_acceptance.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cargo', help='Also verify the packaged helper with a real offline Cargo build')
    parser.add_argument('--recycle-disposable', action='store_true',
                        help='Also recycle one newly compiled temporary fixture via the packaged HTTP service')
    args = parser.parse_args()
    main(args.cargo, args.recycle_disposable)
