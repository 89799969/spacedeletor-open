"""Package the optional adapter sources only; no runtime, ledger or credentials."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import zipfile

ROOT = Path(__file__).resolve().parents[1]
FILES = ('agent_entry.py', 'agent_tools/__init__.py', 'agent_tools/bridge.py', 'agent_tools/mcp_server.py',
         'requirements-agent.txt', 'requirements-agent.lock.txt', 'docs/AGENT_TOOLS.md', 'docs/ADAPTIVE_SCAN.md',
         'docs/PLAN_CONTENT_BINDING.md',
         'docs/EVIDENCE_READ_LIMITS.md',
         'examples/codex-mcp.example.toml')


def main():
    output = ROOT / 'releases/SpaceDeletor-agent-tools-0.3.3.zip'
    output.parent.mkdir(exist_ok=True)
    manifest = {'component': 'optional_mcp_adapter_sources', 'version': '0.3.3',
        'recorded_at_utc': datetime.now(timezone.utc).isoformat(), 'interpreter_included': False,
        'sdk_dependencies_included': False,
        'required_backend_capabilities': ['adaptive_scan', 'content_bound_plans'],
        'files': {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in FILES}}
    temporary = output.with_suffix('.zip.partial')
    with zipfile.ZipFile(temporary, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for name in FILES:
            archive.write(ROOT / name, name)
        archive.writestr('manifest.json', json.dumps(manifest, indent=2))
        archive.writestr('README.txt',
            'SpaceDeletor optional MCP adapter / source package\n'
            'Install a full Python interpreter and requirements-agent.lock.txt first.\n'
            'Requires a separately running, trusted SpaceDeletor HTTP backend.\n'
            'See docs/AGENT_TOOLS.md; replace executable and workspace paths in the example.\n'
            'Eight domain tools; separate discovery, continuation and required-ID refinement. No approval, execution or restoration.\n'
            'No Python runtime, SDK dependencies, ledger or credentials are included.\n'
            'Some repository report links in the documentation refer to the full source checkout.\n')
    temporary.replace(output)
    with zipfile.ZipFile(output) as archive:
        assert archive.testzip() is None
        assert all(hashlib.sha256(archive.read(name)).hexdigest() == digest
                   for name, digest in manifest['files'].items())
    report = {'artifact': output.relative_to(ROOT).as_posix(), 'bytes': output.stat().st_size,
              'sha256': hashlib.sha256(output.read_bytes()).hexdigest(), **manifest}
    (ROOT / 'reports/evidence_agent_build_20261023.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({key: report[key] for key in ('artifact', 'bytes', 'sha256')}))


if __name__ == '__main__':
    main()
