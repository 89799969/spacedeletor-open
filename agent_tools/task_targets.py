"""Exact opt-in artifact targets; no natural-language inference or file access."""
import os

SCOPE = 'Explicit artifact paths returned with complete scan facts; not general task semantics or cleanup authorization.'


def target_key(value):
    return os.path.normcase(value) if os.name == 'nt' else value


def normalize_targets(values):
    if not isinstance(values, (list, tuple)) or len(values) > 10:
        raise ValueError('Invalid required artifact paths')
    result, seen = [], set()
    for value in values:
        if (not isinstance(value, str) or not 1 <= len(value) <= 512 or value != value.strip()
                or any(ord(c) < 32 for c in value) or ':' in value):
            raise ValueError('Invalid required artifact paths')
        value = value.replace('\\', '/')
        if value.startswith('/'):
            raise ValueError('Invalid required artifact paths')
        parts = value.split('/')
        if any(part == '..' or part != part.strip() for part in parts):
            raise ValueError('Invalid required artifact paths')
        path = '/'.join(part for part in parts if part and part != '.')
        key = target_key(path)
        if not path or key in seen:
            raise ValueError('Invalid required artifact paths')
        seen.add(key); result.append(path)
    return result


def target_coverage(required, verified=None):
    required = normalize_targets(required)
    if not required:
        return {'status': 'NOT_REQUESTED', 'required_count': 0, 'complete_count': 0, 'targets': [], 'scope': SCOPE}
    rows = {target_key(c['relative_path']): c for c in verified['candidates']} if verified is not None else {}
    targets = []
    for path in required:
        row = rows.get(target_key(path))
        status = ('UNVERIFIED' if verified is None else 'NOT_REPORTED' if row is None
                  else 'COMPLETE' if row['size_exact'] is True else 'PARTIAL')
        targets.append({'relative_path': path, 'status': status})
    complete = sum(item['status'] == 'COMPLETE' for item in targets)
    return {'status': 'SATISFIED' if complete == len(required) else 'INCOMPLETE' if verified is not None else 'UNVERIFIED',
            'required_count': len(required), 'complete_count': complete, 'targets': targets, 'scope': SCOPE}
