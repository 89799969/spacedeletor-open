"""Keep physical scan provenance consistent with human source-family labels."""
import ntpath
import posixpath
import unicodedata


def canonical_group(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('来源分组名称必须是非空字符串')
    value = unicodedata.normalize('NFKC', value).strip().casefold()
    if any(ord(c) < 32 for c in value):
        raise ValueError('来源分组名称不能含控制字符')
    return value


def normalize_groups(records):
    """Normalization does not certify independence; reject known contradictions."""
    families, normalized = {}, []
    for row in records:
        result = dict(row)
        if 'group' not in row:
            normalized.append(result)
            continue
        group = canonical_group(row['group'])
        result['group'] = group
        for field in ('scan_root', 'original_group', 'scan_id'):
            value = row.get(field)
            if value is None:
                continue
            if not isinstance(value, str) or not value.strip():
                raise ValueError('扫描来源标识必须是非空字符串')
            # Windows path separators and letter casing must not create new
            # sources. No filesystem access or path resolution is performed.
            if field == 'scan_id':
                key = value.strip()
            elif ntpath.splitdrive(value)[0] or '\\' in value:
                key = ntpath.normcase(ntpath.normpath(value))
            else:
                key = posixpath.normpath(value)
            identity = (field, key)
            previous = families.setdefault(identity, group)
            if previous != group:
                raise ValueError('同一扫描来源被拆成多个分组；请合并同源候选后再训练或评测')
        normalized.append(result)
    return normalized
