"""Exercise the real compiled GUI bootstrapper in its explicit no-window verification mode."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def owned_fixture():
    directory = (ROOT / '.runtime' / ('single-exe-check-' + uuid4().hex)).resolve()
    assert directory.is_relative_to((ROOT / '.runtime').resolve())
    directory.mkdir()
    try:
        yield directory
    except BaseException as error:
        (directory / 'failure.json').write_text(json.dumps({'status': 'FAILED', 'error_type': type(error).__name__}), encoding='utf-8')
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error('Use a new report path')
    build = json.loads((ROOT / 'reports/single_exe_build.json').read_text(encoding='utf-8'))
    exe = ROOT / build['artifact']
    binary = exe.read_bytes()
    assert hashlib.sha256(binary).hexdigest() == build['sha256']
    pe = struct.unpack_from('<I', binary, 0x3c)[0]
    assert binary[pe:pe + 4] == b'PE\0\0'
    assert struct.unpack_from('<H', binary, pe + 4)[0] == 0x8664
    assert struct.unpack_from('<H', binary, pe + 24 + 68)[0] == 2  # GUI subsystem.
    environment = {k: v for k, v in os.environ.items() if not k.endswith('API_KEY') and k != 'LLM_PROVIDER'}
    environment['SPACEDELETOR_ENABLE_CLOUD'] = '0'
    results = []
    with owned_fixture() as base:
        cache = base / 'cache with spaces'

        def start(name, cache=cache, config=None, enable_cloud=False):
            report = base / (name + '.json')
            command = [str(exe), '--verify-only', '--cache-root', str(cache), '--report', str(report)]
            env = dict(environment)
            if config:
                command += ['--config', str(config)]
            if enable_cloud:
                env.pop('SPACEDELETOR_ENABLE_CLOUD', None)
            process = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       creationflags=subprocess.CREATE_NO_WINDOW)
            return process, report

        def finish(handle):
            process, report = handle
            try:
                stdout, stderr = process.communicate(timeout=45)
            except subprocess.TimeoutExpired:
                process.kill(); process.communicate(timeout=5)
                raise AssertionError('Launcher verification process timed out') from None
            assert process.returncode == 0, 'Launcher failed; see local verification report'
            assert not stdout and not stderr, 'GUI bootstrapper wrote unexpected console output'
            result = json.loads(report.read_text(encoding='utf-8'))
            assert result['status'] == 'PASSED' and not result['native_window_started']
            assert result['provider_requests'] == 0 and result['payload_sha256'] == build['payload_sha256']
            results.append({k: v for k, v in result.items() if k != 'cache_directory'})
            return result

        first = finish(start('first'))
        assert first['reused'] is False and first['files'] == build['payload_files']
        prepared = Path(first['cache_directory'])
        assert prepared.is_relative_to(cache)
        marker_time = (prepared / '.complete').stat().st_mtime_ns
        warm = finish(start('warm'))
        assert warm['reused'] and warm['cache_directory'] == first['cache_directory']
        assert (prepared / '.complete').stat().st_mtime_ns == marker_time

        # Same-sized corruption must not be reused; original damaged data is preserved.
        changed = prepared / 'desktop-runtime/app/workspace/package_analysis.py'
        before = changed.read_bytes(); changed.write_bytes(bytes([before[0] ^ 1]) + before[1:])
        damaged_hash = hashlib.sha256(changed.read_bytes()).hexdigest()
        repaired = finish(start('repair'))
        assert repaired['reused'] is False and repaired['cache_directory'] != first['cache_directory']
        assert hashlib.sha256(changed.read_bytes()).hexdigest() == damaged_hash
        assert (Path(repaired['cache_directory']) / changed.relative_to(prepared)).read_bytes() == before
        repaired_warm = finish(start('repaired-warm'))
        assert repaired_warm['reused'] and repaired_warm['cache_directory'] == repaired['cache_directory']

        # Two real processes sharing an empty cache must publish one complete version.
        concurrent = base / 'concurrent'
        one = start('concurrent-one', concurrent)
        two = start('concurrent-two', concurrent)
        a, b = finish(one), finish(two)
        assert a['cache_directory'] == b['cache_directory']
        assert sorted([a['reused'], b['reused']]) == [False, True]

        interrupted = base / 'interrupted'
        partial = interrupted / build['payload_sha256'][:20]
        partial.mkdir(parents=True)
        (partial / 'partial.txt').write_text('Artificial interrupted preparation')
        recovery = finish(start('interrupted', interrupted))
        assert recovery['reused'] is False and recovery['cache_directory'] != str(partial)
        assert (partial / 'partial.txt').read_text() == 'Artificial interrupted preparation'

        config = base / ('config \u4e2d\u6587 with spaces.env')
        config.write_text('DEEPSEEK_API_KEY="artificial-launcher-key"\nDEEPSEEK_MODEL=deepseek-flash\n'
                          'UNRELATED_SECRET=not-forwarded\n', encoding='utf-8')
        configured = finish(start('configuration', config=config, enable_cloud=True))
        assert configured['configuration_keys_loaded'] == ['DEEPSEEK_API_KEY', 'DEEPSEEK_MODEL']
        assert configured['cloud_enabled'] is True
        assert 'artificial-launcher-key' not in (base / 'configuration.json').read_text()

        long_cache = base / ('long-cache-' + 'x' * 90)
        long_first = finish(start('long-path-first', long_cache))
        long_warm = finish(start('long-path-warm', long_cache))
        assert long_warm['reused'] and long_first['cache_directory'] == long_warm['cache_directory']
        assert max(len(str(Path(long_first['cache_directory']) / row['path'])) for row in
                   json.loads((ROOT / '.runtime/single-exe-build/bundle.json').read_text())['files']) > 260

    # Verify the actual local API key bytes are absent without printing or saving them.
    from dotenv import dotenv_values
    local = dotenv_values(ROOT / '.env', interpolate=False)
    checked = 0
    for key, value in local.items():
        if key.endswith('API_KEY') and value and len(value) >= 8 and value != 'your_api_key_here':
            assert value.encode('utf-8') not in binary, 'Local key unexpectedly embedded in EXE'
            checked += 1
    report = {'status': 'PASSED', 'artifact_sha256': build['sha256'],
        'payload_sha256': build['payload_sha256'], 'actual_launcher_runs': len(results), 'runs': results,
        'checks': {'pe_x64_gui_subsystem': True, 'first_preparation': True, 'warm_reuse': True,
            'same_size_corruption_detected': True, 'damaged_copy_preserved': True, 'repaired_copy_reused': True,
            'concurrent_prepare_single_publication': True, 'interrupted_copy_preserved': True,
            'quoted_unicode_configuration_path': True, 'configuration_allowlist': True,
            'long_paths_over_260_characters': True,
            'no_credentials_in_report': True, 'local_key_bytes_not_embedded': checked > 0},
        'provider_requests': 0, 'native_ui_acceptance': 'NOT_RUN', 'clean_machine_acceptance': 'NOT_RUN',
        'verifier_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'scope': 'Real compiled bootstrapper, named mutex, ZIP resource extraction and hash verification in owned '
            'artificial cache directories; actual bundled Python dotenv helper with artificial configuration. '
            'No native window, user ledger, provider, model quality or OS recycle operation. Timings are observations, not speedup claims.'}
    args.output.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({'status': report['status'], 'launcher_runs': len(results), 'checks': report['checks']}))


if __name__ == '__main__':
    main()
