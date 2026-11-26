"""Embed the verified portable payload in a Windows GUI bootstrapper (no downloads)."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]


def payload_manifest(package):
    """Only accept the shipped, manifest-bound files; never embed local config/data."""
    build = json.loads((ROOT / 'reports/desktop_build.json').read_text(encoding='utf-8'))
    digest = hashlib.sha256(package.read_bytes()).hexdigest()
    if digest != build['sha256']:
        raise ValueError('Portable ZIP does not match desktop_build.json')
    with zipfile.ZipFile(package) as archive:
        names = archive.namelist()
        if len(names) != len(set(n.casefold() for n in names)):
            raise ValueError('Duplicate payload names')
        manifest = json.loads(archive.read('desktop-runtime/manifest.json'))
        expected = {'SpaceDeletor.exe', 'README.txt', 'desktop-runtime/manifest.json'} | {
            'desktop-runtime/' + row['path'] for row in manifest['files']}
        if set(names) != expected:
            raise ValueError('Portable ZIP contains unexpected or missing files')
        files = []
        for name in names:
            path = PurePosixPath(name)
            if path.is_absolute() or any(p in {'', '.', '..'} or p.endswith(('.', ' ')) for p in path.parts) or ':' in name or '\\' in name:
                raise ValueError('Unsafe payload path')
            # certifi's public CA roots are a runtime dependency, not a private key.
            public_ca = name == 'desktop-runtime/site-packages/certifi/cacert.pem'
            if path.name.casefold().startswith('.env') or (path.suffix.casefold() in {'.sqlite', '.db', '.key', '.pem'} and not public_ca):
                raise ValueError('Local configuration or database in payload')
            data = archive.read(name)
            files.append({'path': name, 'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()})
        by_path = {row['path']: row for row in files}
        for row in manifest['files']:
            actual = by_path['desktop-runtime/' + row['path']]
            if actual['sha256'] != row['sha256'] or actual['bytes'] != row['bytes']:
                raise ValueError('Runtime manifest mismatch')
        for folder in ('app', 'agent_tools', 'artifact_tools'):
            for source in (ROOT / folder).rglob('*.py'):
                if '__pycache__' not in source.parts and source.read_bytes() != archive.read(
                        'desktop-runtime/' + source.relative_to(ROOT).as_posix()):
                    raise ValueError('Portable production sources differ from worktree')
        helper = 'scripts/read_npm_cache.mjs'
        if (ROOT / helper).read_bytes() != archive.read('desktop-runtime/' + helper):
            raise ValueError('Portable cache helper differs from worktree')
    if len(files) > 5000 or sum(row['bytes'] for row in files) > 256 * 1024 * 1024:
        raise ValueError('Payload exceeds launcher limits')
    return {'payload_sha256': digest, 'files': files}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / 'SpaceDeletor.exe')
    args = parser.parse_args()
    output = args.output.resolve()
    if output != ROOT / 'SpaceDeletor.exe' and output.parent != (ROOT / 'releases').resolve():
        parser.error('Output must be root SpaceDeletor.exe or directly within releases')
    if output.exists():
        parser.error('Preserve existing EXE; choose a new filename')
    package = ROOT / 'releases/SpaceDeletor-0.2.0-windows-x64.zip'
    manifest = payload_manifest(package)
    compiler = Path(os.environ.get('WINDIR', r'C:\Windows')) / 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
    if not compiler.is_file():
        parser.error('Existing Windows .NET Framework compiler is required; no installation performed')
    work = ROOT / '.runtime/single-exe-build'
    work.mkdir(parents=True, exist_ok=True)
    metadata = work / 'bundle.json'
    metadata.write_text(json.dumps(manifest, separators=(',', ':')), encoding='utf-8')
    source = ROOT / 'desktop/launcher/Program.cs'
    command = [str(compiler), '/nologo', '/target:winexe', '/platform:x64', '/optimize+', '/codepage:65001',
               '/r:System.IO.Compression.dll', '/r:System.Web.Extensions.dll',
               '/r:System.Windows.Forms.dll', '/r:System.Drawing.dll',
               '/win32icon:' + str(ROOT / 'frontend/src-tauri/icons/icon.ico'),
               '/win32manifest:' + str(ROOT / 'desktop/launcher/app.manifest'),
               '/resource:' + str(package) + ',Payload.zip', '/resource:' + str(metadata) + ',Bundle.json',
               '/out:' + str(output), str(source)]
    subprocess.run(command, cwd=ROOT, check=True, timeout=90)
    report = {'status': 'BUILT', 'artifact': output.relative_to(ROOT).as_posix(),
        'bytes': output.stat().st_size, 'sha256': hashlib.sha256(output.read_bytes()).hexdigest(),
        'payload_sha256': manifest['payload_sha256'], 'payload_files': len(manifest['files']),
        'payload_logical_bytes': sum(row['bytes'] for row in manifest['files']),
        'source_sha256': {p.relative_to(ROOT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                          for p in (source, ROOT / 'desktop/launcher/app.manifest', Path(__file__))},
        'compiler': 'Existing Windows .NET Framework x64 csc; GUI subsystem',
        'credentials_embedded': False, 'runtime_backend_changed': False, 'signed': False,
        'acceptance': 'PENDING', 'scope': 'Single EXE bootstrapper embedding the unchanged verified portable ZIP. '
            'First launch prepares per-user files; warm starts validate/reuse them. Not an installer or zero-disk-extraction binary.'}
    (ROOT / 'reports/single_exe_build.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({k: report[k] for k in ('status', 'artifact', 'bytes', 'payload_files')}))


if __name__ == '__main__':
    main()
