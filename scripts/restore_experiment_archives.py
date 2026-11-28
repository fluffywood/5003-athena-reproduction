#!/usr/bin/env python3
"""Verify and restore the group's private experiment archives without replacing different files."""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import shutil
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / 'artifacts/archives.json'


def digest(path):
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(block)
    return value.hexdigest()


def safe_target(member):
    relative = PurePosixPath(member)
    if relative.is_absolute() or '..' in relative.parts or '\\' in member or ':' in member:
        raise ValueError(f'Unsafe archive path: {member}')
    allowed = ('Athena-repro-job256/run/', 'Athena-repro-job256/online/',
               'Athena-repro-job256/online-repeat-2/', 'Athena-repro-job256/online-repeat-3/',
               'Athena-repro-job256/budget-online/', 'Athena-repro-job256/budget-2-online/',
               'Athena-repro-job256/budget-smoke/', 'Athena/local-job/results/')
    if not member.startswith(allowed):
        raise ValueError(f'Unexpected evidence location: {member}')
    target = ROOT.joinpath(*relative.parts)
    if not target.resolve().is_relative_to(ROOT):
        raise ValueError(f'Path leaves repository: {member}')
    return target


def main():
    registry = json.loads(REGISTRY.read_text(encoding='utf-8'))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive-dir', required=True, type=Path,
                        help='Directory containing the three private release ZIP assets')
    parser.add_argument('--only', action='append', choices=[a['name'] for a in registry['archives']])
    parser.add_argument('--check-only', action='store_true', help='Verify integrity and conflicts without extracting')
    args = parser.parse_args()
    archives = [a for a in registry['archives'] if not args.only or a['name'] in args.only]
    seen = set()
    plans = []
    # Validate every selected archive before writing any evidence files.
    for item in archives:
        path = args.archive_dir / item['name']
        if not path.is_file():
            raise FileNotFoundError(f'Missing {path}. Download the private release assets first.')
        if path.stat().st_size != item['bytes'] or digest(path) != item['sha256']:
            raise ValueError(f'Archive checksum mismatch: {item["name"]}')
        with zipfile.ZipFile(path) as archive:
            members = archive.infolist()
            if len(members) != item['files'] or sum(m.file_size for m in members) != item['uncompressed_bytes']:
                raise ValueError(f'Archive manifest mismatch: {item["name"]}')
            bad = archive.testzip()
            if bad:
                raise ValueError(f'Corrupt ZIP entry: {bad}')
            for member in members:
                if member.is_dir():
                    raise ValueError(f'Unexpected directory member: {member.filename}')
                key = member.filename.casefold()
                if key in seen:
                    raise ValueError(f'Duplicate evidence path: {member.filename}')
                seen.add(key)
                target = safe_target(member.filename)
                exists = target.exists()
                if exists:
                    if not target.is_file() or target.stat().st_size != member.file_size:
                        raise ValueError(f'Existing file differs: {target}')
                    h = hashlib.sha256()
                    with archive.open(member) as stream:
                        for block in iter(lambda: stream.read(1024 * 1024), b''):
                            h.update(block)
                    if h.hexdigest() != digest(target):
                        raise ValueError(f'Existing file differs: {target}')
                plans.append((path, member.filename, target, exists))
        print(f'Verified {item["name"]}: {item["files"]} files', flush=True)
    if args.check_only:
        print(f'Checked {len(plans)} evidence files; no files written.')
        return
    created = 0
    for item in archives:
        path = args.archive_dir / item['name']
        with zipfile.ZipFile(path) as archive:
            for archive_path, member, target, exists in plans:
                if archive_path != path or exists:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                # Exclusive creation preserves any file created since preflight.
                with archive.open(member) as source, target.open('xb') as output:
                    shutil.copyfileobj(source, output, 1024 * 1024)
                created += 1
    print(f'Restored {created} files; {len(plans) - created} identical existing files retained.')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, zipfile.BadZipFile) as error:
        sys.exit(str(error))
