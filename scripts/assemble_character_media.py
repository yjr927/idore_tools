#!/usr/bin/env python3
"""Reassemble approved November 30 character exports without re-encoding."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import tempfile


PLAN = 'material-upload-parts/20261130/import.json'
PART_PREFIX = 'material-upload-parts/20261130'
ARCHIVE_PREFIX = 'material-archive/2026-11-30'
MAX_PART = 18_000_000
MAX_VIDEO = 90 * 1024 * 1024
MAX_PLAN = 64 * 1024
CHUNK = 1024 * 1024
HASH = re.compile(r'[a-f0-9]{64}')
ROLES = {'Mori', 'Lumen', 'Jett', 'Noah', 'Jiho', 'Kai', 'Ren', 'Elio', 'Leo', 'Matthew', 'Chen', 'Zen'}


class ImportStopped(Exception):
    pass


def safe_path(root, value):
    """Reject traversal, aliases and symlinks, including existing parent links."""
    if (not isinstance(value, str) or not value or len(value) > 600 or '\\' in value
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ImportStopped('Unsafe archive path.')
    parts = value.split('/')
    if any(p in ('', '.', '..') for p in parts) or PurePosixPath(value).is_absolute():
        raise ImportStopped('Unsafe archive path.')
    result = root
    for index, part in enumerate(parts):
        result = result / part
        try:
            mode = result.lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(mode) or (index < len(parts) - 1 and not stat.S_ISDIR(mode)):
            raise ImportStopped('Archive paths must not contain symbolic links or non-directories.')
    return result


def integer(value, minimum, maximum):
    return type(value) is int and minimum <= value <= maximum


def digest(path, expected_size, output=None, check_mp4=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise ImportStopped('A planned source file is missing.') from None
    if not stat.S_ISREG(info.st_mode) or info.st_size != expected_size:
        raise ImportStopped('A source file type or size does not match its plan.')
    checksum, length, prefix = hashlib.sha256(), 0, b''
    with path.open('rb') as source:
        while True:
            block = source.read(CHUNK)
            if not block:
                break
            length += len(block)
            if length > expected_size:
                raise ImportStopped('A source file grew while reading.')
            if len(prefix) < 24:
                prefix += block[:24 - len(prefix)]
            checksum.update(block)
            if output is not None:
                output.write(block)
    if length != expected_size:
        raise ImportStopped('A source file changed while reading.')
    if check_mp4 and (len(prefix) < 24 or prefix[4:8] != b'ftyp'
                      or not 16 <= int.from_bytes(prefix[:4], 'big') <= expected_size):
        raise ImportStopped('The reconstructed original is not an MP4 file.')
    return checksum.hexdigest()


def read_plan(root, plan_path=PLAN):
    if plan_path != PLAN:
        raise ImportStopped('This importer only accepts the approved November 30 plan.')
    path = safe_path(root, plan_path)
    try:
        size = path.lstat().st_size
        if not stat.S_ISREG(path.lstat().st_mode) or not 0 < size <= MAX_PLAN:
            raise ImportStopped('Import plan exceeds its bounds.')
        document = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        raise ImportStopped('Import plan is unavailable or invalid.') from None
    if (not isinstance(document, dict) or set(document) != {'schema_version', 'items'}
            or type(document['schema_version']) is not int or document['schema_version'] != 1
            or not isinstance(document['items'], list) or not 1 <= len(document['items']) <= len(ROLES)):
        raise ImportStopped('Import plan schema is not supported.')
    outputs, part_paths = set(), set()
    for item in document['items']:
        if not isinstance(item, dict) or set(item) != {'path', 'sha256', 'bytes', 'parts'}:
            raise ImportStopped('Invalid planned output.')
        safe_path(root, item['path'])
        output_parts = item['path'].split('/')
        if (len(output_parts) != 5 or '/'.join(output_parts[:2]) != ARCHIVE_PREFIX
                or output_parts[2] not in ROLES or output_parts[3] != '引导视频'
                or not re.fullmatch(r'[A-Za-z0-9_\-\u4e00-\u9fff]{1,180}\.mp4', output_parts[4])
                or item['path'] in outputs or not isinstance(item['sha256'], str)
                or not HASH.fullmatch(item['sha256']) or not integer(item['bytes'], 24, MAX_VIDEO)
                or not isinstance(item['parts'], list) or not 1 <= len(item['parts']) <= 6):
            raise ImportStopped('Output is outside the approved character archive.')
        outputs.add(item['path'])
        total = 0
        for part in item['parts']:
            if not isinstance(part, dict) or set(part) != {'path', 'sha256', 'bytes'}:
                raise ImportStopped('Invalid source part.')
            safe_path(root, part['path'])
            expected = re.escape(PART_PREFIX + '/' + item['sha256'] + '/') + r'\d{3}\.part'
            if (not re.fullmatch(expected, part['path']) or part['path'] in part_paths
                    or not isinstance(part['sha256'], str) or not HASH.fullmatch(part['sha256'])
                    or not integer(part['bytes'], 1, MAX_PART)):
                raise ImportStopped('Source part is outside its approved hash directory.')
            total += part['bytes']
            part_paths.add(part['path'])
        if total != item['bytes']:
            raise ImportStopped('Part sizes do not equal the planned original size.')
    return document['items']


def assemble(root, plan_path=PLAN, remove_parts=False):
    root = Path(root).resolve()
    items = read_plan(root, plan_path)
    staged, remaining_parts, created = [], [], []
    try:
        # Validate all records and create temporary files first. A bad second
        # file must not leave a partially imported first file in the archive.
        for item in items:
            destination = safe_path(root, item['path'])
            if destination.exists():
                if digest(destination, item['bytes'], check_mp4=True) != item['sha256']:
                    raise ImportStopped('An existing original differs; it will not be overwritten.')
            else:
                temporary = tempfile.NamedTemporaryFile(prefix='idore-material-', suffix='.mp4',
                                                        dir=root, delete=False)
                temp_path = Path(temporary.name)
                staged.append((temp_path, destination, item))
                with temporary:
                    for part in item['parts']:
                        source = safe_path(root, part['path'])
                        if digest(source, part['bytes'], temporary) != part['sha256']:
                            raise ImportStopped('A source part failed its SHA-256 check.')
                if digest(temp_path, item['bytes'], check_mp4=True) != item['sha256']:
                    raise ImportStopped('The reconstructed original failed its SHA-256 check.')
            # Correct originals allow safe reruns after source parts are gone.
            # Any parts still present must be authentic before they are removed.
            for part in item['parts']:
                source = safe_path(root, part['path'])
                if source.exists():
                    if digest(source, part['bytes']) != part['sha256']:
                        raise ImportStopped('A source part changed; it will not be removed.')
                    remaining_parts.append(part['path'])
        for temporary, destination, item in staged:
            safe_path(root, item['path'])
            destination.parent.mkdir(parents=True, exist_ok=True)
            # Exclusive linking publishes complete bytes without replacing an
            # original that may have appeared since validation.
            try:
                os.link(temporary, destination)
            except FileExistsError:
                if digest(destination, item['bytes'], check_mp4=True) != item['sha256']:
                    raise ImportStopped('An original appeared concurrently; import stopped.') from None
            else:
                created.append(item['path'])
        if remove_parts:
            for relative in remaining_parts:
                safe_path(root, relative).unlink()
        return {'outputs': [item['path'] for item in items], 'created': created,
                'removed_parts': remaining_parts if remove_parts else []}
    finally:
        for temporary, _, _ in staged:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan', default=PLAN)
    parser.add_argument('--stage', action='store_true', help='Remove verified parts and stage only the planned files.')
    args = parser.parse_args()
    try:
        result = assemble(Path.cwd(), args.plan, remove_parts=args.stage)
        if args.stage:
            # -A records only these verified files and the corresponding part
            # removals. The audit plan and unrelated files are never staged.
            subprocess.run(['git', 'add', '-A', '--', *result['outputs'], *result['removed_parts']], check=True)
        print(json.dumps({'created': len(result['created']), 'verified': len(result['outputs']),
                          'removed_parts': len(result['removed_parts'])}))
    except (ImportStopped, OSError, subprocess.CalledProcessError) as exc:
        raise SystemExit(str(exc)) from None


if __name__ == '__main__':
    main()
