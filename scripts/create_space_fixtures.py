"""Script to generate reproducible artificial fixtures and independent ground truth for SpaceDeletor.

Follows SPACE_COMPARISON_TEST_PLAN.md.
Writes only to .runtime/space-acceptance/<run_id>/fixtures/ and .runtime/space-acceptance/<run_id>/golden.json.
Never touches real user files or real D: disk contents.
"""
import argparse
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import random
import sys
import time

ROOT = Path(__file__).resolve().parents[1]

EXTENSIONS = [
    ('.txt', 'Document'),
    ('.pdf', 'Document'),
    ('.docx', 'Document'),
    ('.xlsx', 'Document'),
    ('.mp4', 'Media'),
    ('.mkv', 'Media'),
    ('.mp3', 'Media'),
    ('.jpg', 'Media'),
    ('.png', 'Media'),
    ('.zip', 'Archive'),
    ('.7z', 'Archive'),
    ('.tar.gz', 'Archive'),
    ('.iso', 'DiskImage'),
    ('.exe', 'Executable'),
    ('.msi', 'Installer'),
]


def make_sparse(path: Path, logical_size: int, end_byte: bytes = b'\x01') -> None:
    """Create a Windows sparse file with given logical size."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'wb') as f:
        if os.name == 'nt':
            import msvcrt
            FSCTL_SET_SPARSE = 0x000900C4
            kernel32 = ctypes.windll.kernel32
            handle = msvcrt.get_osfhandle(f.fileno())
            bytes_returned = wintypes.DWORD()
            kernel32.DeviceIoControl(
                handle, FSCTL_SET_SPARSE, None, 0, None, 0,
                ctypes.byref(bytes_returned), None
            )
        if logical_size > 0:
            f.seek(logical_size - len(end_byte))
            f.write(end_byte)


def compute_golden(root: Path) -> dict:
    """Calculate independent ground-truth oracle for a fixture tree.
    Traverses purely with standard os.walk to compute bottom-up aggregates.
    """
    entries = {}
    dir_files = {}
    dir_dirs = {}
    dir_bytes = {}

    root = root.resolve()
    walk_root = ('\\\\?\\' + str(root)) if (os.name == 'nt' and not str(root).startswith('\\\\?\\')) else str(root)
    for dirpath, dirnames, filenames in os.walk(walk_root, topdown=False):
        clean_dirpath = dirpath[4:] if dirpath.startswith('\\\\?\\') else dirpath
        d_p = Path(clean_dirpath)
        try:
            d_rel = d_p.relative_to(root).as_posix()
        except ValueError:
            d_rel = ''
        if d_rel == '.':
            d_rel = ''

        f_count = len(filenames)
        f_bytes = 0
        for fname in filenames:
            raw_fp = os.path.join(dirpath, fname)
            try:
                st = os.stat(raw_fp)
                sz = st.st_size
                f_bytes += sz
                file_rel = f"{d_rel}/{fname}" if d_rel else fname
                entries[file_rel] = {
                    'kind': 'file',
                    'size': sz,
                    'parent': d_rel
                }
            except OSError:
                pass

        sub_files = f_count
        sub_dirs = len(dirnames)
        sub_bytes = f_bytes

        for dname in dirnames:
            child_rel = f"{d_rel}/{dname}" if d_rel else dname
            sub_files += dir_files.get(child_rel, 0)
            sub_dirs += dir_dirs.get(child_rel, 0)
            sub_bytes += dir_bytes.get(child_rel, 0)

        dir_files[d_rel] = sub_files
        dir_dirs[d_rel] = sub_dirs
        dir_bytes[d_rel] = sub_bytes

        if d_rel:
            parent_rel = d_p.parent.relative_to(root).as_posix() if d_p != root else ''
            if parent_rel == '.':
                parent_rel = ''
            entries[d_rel] = {
                'kind': 'dir',
                'size': 0,
                'parent': parent_rel
            }

    root_agg = {
        'total_files': dir_files.get('', 0),
        'total_dirs': dir_dirs.get('', 0),
        'total_logical_bytes': dir_bytes.get('', 0),
        'dir_aggregates': {
            d: {'file_count': dir_files[d], 'dir_count': dir_dirs[d], 'logical_bytes': dir_bytes[d]}
            for d in dir_files
        },
        'entries_count': len(entries)
    }
    return root_agg


def generate_f1(target_dir: Path, rng: random.Random) -> dict:
    """F1: Normal files fixture (2,000 files, diverse categories/depths, no project manifests)."""
    target_dir.mkdir(parents=True, exist_ok=True)
    subdirs = [
        'Documents/Personal', 'Documents/Work/Archive', 'Documents/Receipts/2026',
        'Media/Photos/2025/Vacation', 'Media/Photos/2026/Spring', 'Media/Videos/Clips',
        'Media/Music/Albums/ArtistA', 'Downloads/Installers', 'Downloads/Packages',
        'Backups/Local', 'Data/Exports', 'Data/Reports', 'EmptyFolders/Deep/Sub'
    ]
    for sd in subdirs:
        (target_dir / sd).mkdir(parents=True, exist_ok=True)

    all_dirs = [target_dir] + [target_dir / sd for sd in subdirs]
    file_count = 2000

    for i in range(file_count):
        d = rng.choice(all_dirs)
        ext, _ = rng.choice(EXTENSIONS)
        fname = f"item_{i:04d}{ext}"
        fp = d / fname
        if i % 50 == 0:
            # Empty file
            fp.write_bytes(b'')
        else:
            sz = rng.randint(10, 8192)
            content = f"Item {i} content ".encode('utf-8') * (sz // 16 + 1)
            fp.write_bytes(content[:sz])

    return compute_golden(target_dir)


def generate_f2(target_dir: Path, rng: random.Random) -> tuple[dict, list[dict]]:
    """F2: Boundary-dense fixture (20 supported units, 1,000 small files each, ~20,000 total files).
    8 npm projects, 6 python venvs, 6 tool caches.
    """
    target_dir.mkdir(parents=True, exist_ok=True)
    expected_units = []

    # 1. 8 npm projects
    for p_idx in range(8):
        proj_dir = target_dir / f"npm_project_{p_idx}"
        proj_dir.mkdir(parents=True, exist_ok=True)
        # package.json
        pkg_json = {
            'name': f"project-{p_idx}",
            'version': '1.0.0',
            'description': 'Test project for boundary aggregation',
            'dependencies': {'dep-a': '^1.0.0'}
        }
        (proj_dir / 'package.json').write_text(json.dumps(pkg_json, indent=2), encoding='utf-8')
        (proj_dir / 'src').mkdir(exist_ok=True)
        (proj_dir / 'src/index.js').write_text("console.log('hello');", encoding='utf-8')

        expected_units.append({
            'relative_path': proj_dir.relative_to(target_dir).as_posix(),
            'category': 'project',
            'rule_id': 'npm_project'
        })

        # node_modules boundary
        nm_dir = proj_dir / 'node_modules'
        nm_dir.mkdir(exist_ok=True)
        expected_units.append({
            'relative_path': nm_dir.relative_to(target_dir).as_posix(),
            'category': 'dependency',
            'rule_id': 'node_modules_dep'
        })

        # 1000 small files inside node_modules
        for f_idx in range(998):
            pkg_sub = nm_dir / f"pkg_{f_idx % 20}"
            pkg_sub.mkdir(exist_ok=True)
            (pkg_sub / f"file_{f_idx:03d}.js").write_text(f"module.exports = {f_idx};", encoding='utf-8')

    # 2. 6 Python venvs
    for v_idx in range(6):
        venv_dir = target_dir / f"python_venv_{v_idx}"
        venv_dir.mkdir(parents=True, exist_ok=True)
        cfg_content = "home = C:\\Python312\ninclude-system-site-packages = false\nversion = 3.12.10\n"
        (venv_dir / 'pyvenv.cfg').write_text(cfg_content, encoding='utf-8')
        (venv_dir / 'Scripts').mkdir(exist_ok=True)
        (venv_dir / 'Scripts/python.exe').write_bytes(b'MZFAKEPYTHON')
        (venv_dir / 'Lib/site-packages').mkdir(parents=True, exist_ok=True)

        expected_units.append({
            'relative_path': venv_dir.relative_to(target_dir).as_posix(),
            'category': 'venv',
            'rule_id': 'python_venv'
        })

        sp_dir = venv_dir / 'Lib/site-packages'
        for f_idx in range(998):
            mod_dir = sp_dir / f"pkg_{f_idx % 25}"
            mod_dir.mkdir(exist_ok=True)
            (mod_dir / f"mod_{f_idx:03d}.py").write_text(f"# Python mod {f_idx}\nx = {f_idx}\n", encoding='utf-8')

    # 3. 6 Tool caches
    for c_idx in range(6):
        cache_dir = target_dir / f"tool_cache_{c_idx}"
        cache_dir.mkdir(parents=True, exist_ok=True)
        tag_content = (
            "Signature: 8a477f597d28d172789f06886806bc55\n"
            "# This file is a cache directory tag created by SpaceDeletor test.\n"
        )
        (cache_dir / 'CACHEDIR.TAG').write_text(tag_content, encoding='utf-8')

        expected_units.append({
            'relative_path': cache_dir.relative_to(target_dir).as_posix(),
            'category': 'cache',
            'rule_id': 'cachedir_tag'
        })

        for f_idx in range(999):
            sub = cache_dir / f"bucket_{f_idx % 20}"
            sub.mkdir(exist_ok=True)
            (sub / f"cached_obj_{f_idx:03d}.bin").write_bytes(f"cache data {f_idx}".encode('utf-8'))

    golden = compute_golden(target_dir)
    return golden, expected_units


def generate_f3(target_dir: Path, rng: random.Random) -> tuple[dict, list[dict]]:
    """F3: Mixed conflict fixture (valid tags, fake names, oversized manifests, manual files)."""
    target_dir.mkdir(parents=True, exist_ok=True)
    expected_units = []

    # 1. Fake node_modules (directory named node_modules with no package.json in parent)
    fake_nm = target_dir / 'unrelated_folder/node_modules'
    fake_nm.mkdir(parents=True, exist_ok=True)
    (fake_nm / 'readme.txt').write_text('Not a real dependency, just a directory name', encoding='utf-8')

    # 2. Oversized manifest (>64 KiB package.json)
    oversized_proj = target_dir / 'oversized_project'
    oversized_proj.mkdir(parents=True, exist_ok=True)
    big_dict = {'name': 'oversized', 'dependencies': {f"dep_{i}": "1.0.0" for i in range(3000)}}
    (oversized_proj / 'package.json').write_text(json.dumps(big_dict, indent=2), encoding='utf-8')

    # 3. Valid project with manual user files inside node_modules
    valid_proj = target_dir / 'mixed_project'
    valid_proj.mkdir(parents=True, exist_ok=True)
    (valid_proj / 'package.json').write_text(json.dumps({'name': 'mixed'}), encoding='utf-8')
    expected_units.append({
        'relative_path': valid_proj.relative_to(target_dir).as_posix(),
        'category': 'project',
        'rule_id': 'npm_project'
    })
    nm = valid_proj / 'node_modules'
    nm.mkdir(exist_ok=True)
    expected_units.append({
        'relative_path': nm.relative_to(target_dir).as_posix(),
        'category': 'dependency',
        'rule_id': 'node_modules_dep'
    })
    (nm / 'user_important_notes.txt').write_text('DO NOT DELETE - MANUAL NOTE', encoding='utf-8')
    (nm / 'dep1').mkdir(parents=True, exist_ok=True)
    (nm / 'dep1/index.js').write_text('console.log("dep1");', encoding='utf-8')

    # 4. Unknown sibling directories beside boundaries
    (target_dir / 'mixed_project/custom_data').mkdir(exist_ok=True)
    (target_dir / 'mixed_project/custom_data/data.csv').write_text('a,b,c\n1,2,3\n', encoding='utf-8')

    golden = compute_golden(target_dir)
    return golden, expected_units


def generate_f4_wide(target_dir: Path) -> dict:
    """F4: Ultra-wide fixture (120,000 1-byte files in a single directory)."""
    target_dir.mkdir(parents=True, exist_ok=True)
    count = 120000
    b = b'X'
    # Generate files in batches to minimize syscall overhead
    for i in range(count):
        (target_dir / f"f_{i:06d}.dat").write_bytes(b)

    return compute_golden(target_dir)


def generate_f5_deep(target_dir: Path) -> dict:
    """F5: Deep tree fixture (32-level and 128-level small directory chains)."""
    target_dir.mkdir(parents=True, exist_ok=True)

    # 32-level
    curr32 = target_dir / 'chain32'
    for lvl in range(32):
        curr32 = curr32 / f"l{lvl}"
        curr32.mkdir(parents=True, exist_ok=True)
        (curr32 / f"file_{lvl}.txt").write_text(f"level {lvl}", encoding='utf-8')

    # 128-level: use \\?\ on Windows for long path support
    abs_base = str(target_dir.resolve())
    if os.name == 'nt' and not abs_base.startswith('\\\\?\\'):
        abs_base = '\\\\?\\' + abs_base

    curr128_str = os.path.join(abs_base, 'c128')
    os.makedirs(curr128_str, exist_ok=True)
    for lvl in range(128):
        curr128_str = os.path.join(curr128_str, 'd')
        try:
            os.makedirs(curr128_str, exist_ok=True)
            if lvl % 4 == 0:
                with open(os.path.join(curr128_str, f"f{lvl}.txt"), 'w', encoding='utf-8') as f:
                    f.write(f"lvl {lvl}")
        except OSError:
            break

    return compute_golden(target_dir)


def generate_f6_special(target_dir: Path) -> dict:
    """F6: Special objects (Chinese, spaces, symlink/junction, hardlink)."""
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / '中文 目录 With Spaces').mkdir(parents=True, exist_ok=True)
    (target_dir / '中文 目录 With Spaces/测试 文件.txt').write_text('中文内容', encoding='utf-8')

    # Hardlink
    target_file = target_dir / 'original_file.bin'
    target_file.write_bytes(b'ORIGINAL DATA')
    hl_file = target_dir / 'hardlink_file.bin'
    try:
        os.link(target_file, hl_file)
    except OSError:
        pass

    # Junction / Symlink if permitted
    link_dir = target_dir / 'symlink_target'
    link_dir.mkdir(exist_ok=True)
    (link_dir / 'inner.txt').write_text('inside link target', encoding='utf-8')
    try:
        os.symlink(link_dir, target_dir / 'symlink_ptr', target_is_directory=True)
    except OSError:
        pass

    return compute_golden(target_dir)


def generate_f7_large(target_dir: Path) -> dict:
    """F7: Large files fixture (3 GiB sparse file, >8 GiB sparse counterexample)."""
    target_dir.mkdir(parents=True, exist_ok=True)

    # 3 GiB file = 3 * 1024 * 1024 * 1024 = 3,221,225,472 bytes
    f3g = target_dir / 'artificial_3gib_file.dat'
    make_sparse(f3g, 3 * 1024 * 1024 * 1024, b'\x07')

    # 8.5 GiB counterexample = 8.5 * 1024 * 1024 * 1024 = 9,126,805,504 bytes
    f8g = target_dir / 'artificial_8_5gib_file.dat'
    make_sparse(f8g, int(8.5 * 1024 * 1024 * 1024), b'\x08')

    return compute_golden(target_dir)


def generate_f8_dynamic(target_dir: Path) -> dict:
    """F8: Small dynamic / interrupt test tree."""
    target_dir.mkdir(parents=True, exist_ok=True)
    for i in range(50):
        (target_dir / f"dynamic_{i:02d}.tmp").write_text(f"Dynamic content {i}", encoding='utf-8')
    (target_dir / 'sub_dir').mkdir(exist_ok=True)
    for i in range(50):
        (target_dir / 'sub_dir' / f"item_{i:02d}.dat").write_bytes(f"Item {i}".encode('utf-8'))

    return compute_golden(target_dir)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id', required=True, help='Unique run identifier for isolation')
    parser.add_argument('--profile', default='core', help='Profile: core (F1,F2,F3,F8), wide (F4), deep (F5), special (F6), large (F7), or all')
    parser.add_argument('--seed', type=int, default=20261114, help='PRNG seed for reproducible generation')
    args = parser.parse_args()

    base_dir = ROOT / '.runtime/space-acceptance' / args.run_id
    if base_dir.exists():
        parser.error(f"Run directory already exists: {base_dir}. Use a new --run-id.")

    fixtures_dir = base_dir / 'fixtures'
    fixtures_dir.mkdir(parents=True, exist_ok=False)

    rng = random.Random(args.seed)
    profiles = [p.strip().lower() for p in args.profile.split(',')]
    do_all = 'all' in profiles
    do_core = do_all or 'core' in profiles

    manifest = {
        'run_id': args.run_id,
        'profile': args.profile,
        'seed': args.seed,
        'generated_at_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        'fixtures': {}
    }
    golden = {
        'run_id': args.run_id,
        'fixtures': {}
    }

    print(f"Generating fixtures in {fixtures_dir} (profile: {args.profile}, seed: {args.seed})...", flush=True)

    if do_core or 'f1' in profiles:
        print("  Generating F1 (Normal files: 2,000 files)...", flush=True)
        f1_dir = fixtures_dir / 'F1'
        f1_golden = generate_f1(f1_dir, rng)
        manifest['fixtures']['F1'] = {'path': str(f1_dir), 'description': '2,000 normal files across categories'}
        golden['fixtures']['F1'] = f1_golden

    if do_core or 'f2' in profiles:
        print("  Generating F2 (Boundary dense: 20 units, ~20,000 files)...", flush=True)
        f2_dir = fixtures_dir / 'F2'
        f2_golden, f2_units = generate_f2(f2_dir, rng)
        manifest['fixtures']['F2'] = {'path': str(f2_dir), 'description': '20 supported units with ~20,000 files'}
        golden['fixtures']['F2'] = {**f2_golden, 'expected_units': f2_units}

    if do_core or 'f3' in profiles:
        print("  Generating F3 (Mixed conflict)...", flush=True)
        f3_dir = fixtures_dir / 'F3'
        f3_golden, f3_units = generate_f3(f3_dir, rng)
        manifest['fixtures']['F3'] = {'path': str(f3_dir), 'description': 'Mixed conflict, fake names, oversized manifests'}
        golden['fixtures']['F3'] = {**f3_golden, 'expected_units': f3_units}

    if do_core or 'f8' in profiles:
        print("  Generating F8 (Dynamic / Interrupt)...", flush=True)
        f8_dir = fixtures_dir / 'F8'
        f8_golden = generate_f8_dynamic(f8_dir)
        manifest['fixtures']['F8'] = {'path': str(f8_dir), 'description': 'Small dynamic and interrupt fixture'}
        golden['fixtures']['F8'] = f8_golden

    if do_all or 'wide' in profiles or 'f4' in profiles:
        print("  Generating F4 (Ultra-wide: 120,000 files)...", flush=True)
        f4_dir = fixtures_dir / 'F4'
        f4_golden = generate_f4_wide(f4_dir)
        manifest['fixtures']['F4'] = {'path': str(f4_dir), 'description': '120,000 1-byte files in single dir'}
        golden['fixtures']['F4'] = f4_golden

    if do_all or 'deep' in profiles or 'f5' in profiles:
        print("  Generating F5 (Deep tree: 32 & 128 levels)...", flush=True)
        f5_dir = fixtures_dir / 'F5'
        f5_golden = generate_f5_deep(f5_dir)
        manifest['fixtures']['F5'] = {'path': str(f5_dir), 'description': '32-level and 128-level small directory chains'}
        golden['fixtures']['F5'] = f5_golden

    if do_all or 'special' in profiles or 'f6' in profiles:
        print("  Generating F6 (Special objects: unicode, spaces, links)...", flush=True)
        f6_dir = fixtures_dir / 'F6'
        f6_golden = generate_f6_special(f6_dir)
        manifest['fixtures']['F6'] = {'path': str(f6_dir), 'description': 'Unicode, spaces, hardlinks, reparse points'}
        golden['fixtures']['F6'] = f6_golden

    if do_all or 'large' in profiles or 'f7' in profiles:
        print("  Generating F7 (Large files: 3 GiB & 8.5 GiB sparse)...", flush=True)
        f7_dir = fixtures_dir / 'F7'
        f7_golden = generate_f7_large(f7_dir)
        manifest['fixtures']['F7'] = {'path': str(f7_dir), 'description': '3 GiB and 8.5 GiB artificial sparse files'}
        golden['fixtures']['F7'] = f7_golden

    (base_dir / 'manifest.json').write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding='utf-8')
    (base_dir / 'golden.json').write_text(json.dumps(golden, indent=2, ensure_ascii=False), encoding='utf-8')
    print(f"Fixture generation complete! Manifest and golden truth saved in {base_dir}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
