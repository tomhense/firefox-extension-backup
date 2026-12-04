#!/usr/bin/env python3
"""Interactively back up Firefox extension packages and profile data."""

import configparser
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile
import uuid
import zipfile


class BackupError(Exception):
    pass


def find_profiles(cwd=None):
    """Find profiles registered with common Firefox variants and in the cwd."""
    home = Path.home()
    roots = [home / '.mozilla/firefox', home / '.librewolf',
             home / '.var/app/org.mozilla.firefox/.mozilla/firefox',
             home / 'snap/firefox/common/.mozilla/firefox',
             home / 'Library/Application Support/Firefox',
             home / 'Library/Application Support/LibreWolf']
    if os.environ.get('APPDATA'):
        roots += [Path(os.environ['APPDATA']) / 'Mozilla/Firefox',
                  Path(os.environ['APPDATA']) / 'LibreWolf']
    found = {}

    def add(path, name):
        path = path.expanduser().resolve()
        if path.is_dir() and (path / 'extensions.json').is_file():
            found.setdefault(path, name)

    for root in roots:
        ini = root / 'profiles.ini'
        if not ini.is_file():
            continue
        config = configparser.ConfigParser(interpolation=None)
        try:
            config.read(ini, encoding='utf-8-sig')
            for section in config.sections():
                if not re.fullmatch(r'Profile\d+', section):
                    continue
                entry = config[section]
                if 'Path' not in entry:
                    continue
                path = Path(entry['Path'])
                if entry.get('IsRelative', '1') == '1':
                    path = ini.parent / path
                add(path, entry.get('Name', path.name))
        except (configparser.Error, OSError, UnicodeError) as exc:
            print(f'Could not read {ini}: {exc}', file=sys.stderr)
    cwd = (cwd or Path.cwd()).resolve()
    add(cwd, cwd.name)
    for child in sorted(cwd.iterdir()):
        if child.is_dir():
            add(child, child.name)
    return sorted(((name, path) for path, name in found.items()), key=lambda p: (p[0].casefold(), str(p[1])))


def safe_id(addon_id):
    if not isinstance(addon_id, str) or not addon_id or addon_id in ('.', '..') or '/' in addon_id or '\\' in addon_id or '\x00' in addon_id:
        raise BackupError(f'Invalid extension ID: {addon_id!r}')
    return addon_id


def extension_uuids(profile):
    prefs_file = profile / 'prefs.js'
    if not prefs_file.is_file():
        return {}
    text = prefs_file.read_text(encoding='utf-8')
    pattern = r'^user_pref\("extensions\.webextensions\.uuids",\s*("(?:[^"\\]|\\.)*")\s*\);'
    matches = re.findall(pattern, text, re.MULTILINE)
    if not matches:
        return {}
    try:
        result = json.loads(json.loads(matches[-1]))
    except (ValueError, TypeError) as exc:
        raise BackupError('Invalid extension UUID mapping in prefs.js') from exc
    if not isinstance(result, dict):
        raise BackupError('Invalid extension UUID mapping in prefs.js')
    return result


def installed_extensions(profile):
    try:
        metadata = json.loads((profile / 'extensions.json').read_text(encoding='utf-8'))
        addons = metadata['addons']
        if not isinstance(addons, list):
            raise ValueError('addons must be a list')
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise BackupError(f'Could not read extensions.json: {exc}') from exc
    mappings = extension_uuids(profile)
    installed = []
    seen = set()
    seen_uuids = set()
    for addon in addons:
        if not isinstance(addon, dict) or addon.get('type') != 'extension':
            continue
        location = addon.get('location') or ''
        if (location.startswith(('app-builtin', 'app-system-')) or
                addon.get('isSystem') is True or addon.get('isBuiltin') is True):
            continue
        addon_id = safe_id(addon.get('id'))
        if addon_id in seen:
            raise BackupError(f'Duplicate extension ID in extensions.json: {addon_id}')
        seen.add(addon_id)
        extension_uuid = mappings.get(addon_id)
        if extension_uuid is not None:
            try:
                extension_uuid = str(uuid.UUID(extension_uuid))
            except (ValueError, TypeError, AttributeError) as exc:
                raise BackupError(f'Invalid UUID for {addon_id}') from exc
            if extension_uuid in seen_uuids:
                raise BackupError(f'Duplicate extension UUID for {addon_id}')
            seen_uuids.add(extension_uuid)
        installed.append((addon, extension_uuid))
    return installed


def package_source(profile, addon):
    addon_id = safe_id(addon['id'])
    # Profile-local packages take precedence over stale paths from copied profiles.
    candidates = [profile / 'extensions' / (addon_id + '.xpi'), profile / 'extensions' / addon_id]
    if addon.get('location') != 'app-profile' and isinstance(addon.get('path'), str):
        candidates.append(Path(addon['path']))
    for path in candidates:
        if path.is_dir():
            return path
        if path.is_file() and path.suffix.lower() == '.xpi':
            if not zipfile.is_zipfile(path):
                raise BackupError(f'Invalid XPI for {addon_id}: {path}')
            return path
        if path.is_file() and path.name == addon_id:
            try:
                target = Path(path.read_text(encoding='utf-8').strip())
            except UnicodeError as exc:
                raise BackupError(f'Invalid extension pointer: {path}') from exc
            if target.is_absolute() and (target.is_dir() or (target.is_file() and zipfile.is_zipfile(target))):
                return target
    raise BackupError(f'XPI or unpacked files for {addon_id} could not be found')


def add_tree(archive, root, arc_root):
    if root.is_symlink():
        raise BackupError(f'Symlink in extension data: {root}')
    if not root.exists():
        return []
    saved = []
    if root.is_file():
        archive.write(root, arc_root)
        return [str(arc_root)]
    for folder, dirs, files in os.walk(root, followlinks=False):
        directory = Path(folder)
        dirs.sort()
        files.sort()
        for name in dirs + files:
            if (directory / name).is_symlink():
                raise BackupError(f'Symlink in extension data: {directory / name}')
        for name in files:
            source = directory / name
            if not source.is_file():
                raise BackupError(f'Unsupported file in extension data: {source}')
            target = arc_root / source.relative_to(root)
            archive.write(source, target.as_posix())
            saved.append(target.as_posix())
    return saved


def add_package(archive, source, name):
    if source.is_file():
        archive.write(source, name)
        return
    # Package an unpacked extension into an XPI without changing the source.
    with tempfile.TemporaryFile() as temp:
        with zipfile.ZipFile(temp, 'w', zipfile.ZIP_DEFLATED) as xpi:
            for folder, dirs, files in os.walk(source, followlinks=False):
                directory = Path(folder)
                dirs.sort()
                files.sort()
                for item in dirs + files:
                    if (directory / item).is_symlink():
                        raise BackupError(f'Symlink in unpacked extension: {directory / item}')
                for item in files:
                    path = directory / item
                    if not path.is_file():
                        raise BackupError(f'Unsupported file in unpacked extension: {path}')
                    xpi.write(path, path.relative_to(source).as_posix())
        temp.seek(0)
        with archive.open(name, 'w') as destination:
            while True:
                chunk = temp.read(1024 * 1024)
                if not chunk:
                    break
                destination.write(chunk)


def add_legacy_storage(archive, profile, relative, extension_uuids):
    """Save only extension rows from Firefox's shared legacy localStorage DB."""
    source = profile / relative
    if not source.is_file():
        return None
    with tempfile.TemporaryDirectory(prefix='firefox-extension-backup-') as temp:
        copied = Path(temp) / source.name
        shutil.copyfile(source, copied)
        wal = Path(str(source) + '-wal')
        if wal.is_file():
            shutil.copyfile(wal, str(copied) + '-wal')
        snapshot = Path(temp) / 'filtered.sqlite'
        with closing(sqlite3.connect(copied)) as db, closing(sqlite3.connect(snapshot)) as dest:
            db.backup(dest)
            columns = {row[1] for row in dest.execute('PRAGMA table_info(webappsstore2)')}
            if not {'originAttributes', 'originKey', 'scope', 'key', 'value'} <= columns:
                raise BackupError(f'Unrecognized legacy localStorage schema: {source}')
            # Gecko's storage origin key is the reversed hostname, a dot,
            # and a colon followed by the scheme.
            origins = [extension_uuid[::-1] + '.:moz-extension' for extension_uuid in extension_uuids]
            if origins:
                placeholders = ','.join('?' for _ in origins)
                dest.execute(f'DELETE FROM webappsstore2 WHERE originKey NOT IN ({placeholders}) OR originKey IS NULL', origins)
            else:
                dest.execute('DELETE FROM webappsstore2')
            dest.commit()
            dest.execute('VACUUM')
            if dest.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise BackupError(f'Legacy localStorage integrity check failed: {source}')
        target = (Path('profile') / relative).as_posix()
        archive.write(snapshot, target)
        return target


@contextmanager
def profile_lock(profile, exclusive=False):
    """On POSIX, lock against Firefox and other cooperating operations."""
    lock = profile / '.parentlock'
    if os.name != 'posix' or not lock.is_file():
        yield
        return
    import fcntl
    with lock.open('r+b' if exclusive else 'rb') as stream:
        try:
            fcntl.lockf(stream, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BackupError('Profile is in use. Close Firefox or LibreWolf before continuing.') from exc
        try:
            yield
        finally:
            fcntl.lockf(stream, fcntl.LOCK_UN)


def create_backup(profile, output):
    profile = profile.resolve(strict=True)
    output = output.resolve()
    if not profile.is_dir():
        raise BackupError('Profile is not a directory')
    if output == profile or profile in output.parents:
        raise BackupError('Backup must be written outside the profile')
    with profile_lock(profile):
        extensions = installed_extensions(profile)
        warnings = [f'No UUID found for {addon["id"]}; extension-origin storage could not be identified.'
                    for addon, extension_uuid in extensions if extension_uuid is None]
        # Validate sources before creating any output.
        sources = [package_source(profile, addon) for addon, _ in extensions]
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, 'wb') as stream, zipfile.ZipFile(stream, 'w', zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as archive:
                items = []
                for (addon, extension_uuid), source in zip(extensions, sources):
                    addon_id = addon['id']
                    package = f'extensions/{addon_id}.xpi'
                    add_package(archive, source, package)
                    saved = []
                    legacy = Path('browser-extension-data') / addon_id
                    saved.extend(add_tree(archive, profile / legacy, Path('profile') / legacy))
                    if extension_uuid:
                        for area in ('default', 'permanent', 'temporary'):
                            area_dir = profile / 'storage' / area
                            if not area_dir.is_dir():
                                continue
                            prefix = 'moz-extension+++' + extension_uuid
                            for origin in sorted(area_dir.iterdir()):
                                if origin.name == prefix or origin.name.startswith(prefix + '^'):
                                    relative = origin.relative_to(profile)
                                    saved.extend(add_tree(archive, origin, Path('profile') / relative))
                    items.append({'id': addon_id, 'uuid': extension_uuid, 'package': package,
                                  'user_disabled': addon.get('userDisabled') if isinstance(addon.get('userDisabled'), bool) else None,
                                  'metadata': addon, 'data_files': saved})
                shared = []
                for name in ('extension-preferences.json', 'extension-settings.json',
                             'extension-store', 'extension-store-menus',
                             'storage-sync.sqlite', 'storage-sync.sqlite-wal', 'storage-sync.sqlite-shm',
                             'storage-sync-v2.sqlite', 'storage-sync-v2.sqlite-wal', 'storage-sync-v2.sqlite-shm',
                             'storage-sync2.sqlite', 'storage-sync2.sqlite-wal', 'storage-sync2.sqlite-shm'):
                    shared.extend(add_tree(archive, profile / name, Path('profile') / name))
                uuids = [value for _, value in extensions if value]
                for path in (Path('webappsstore.sqlite'), Path('storage/ls-archive.sqlite')):
                    legacy = add_legacy_storage(archive, profile, path, uuids)
                    if legacy:
                        shared.append(legacy)
                manifest = {'format': 'firefox-extension-backup', 'format_version': 1,
                            'created_utc': datetime.now(timezone.utc).isoformat(),
                            'profile_name': profile.name, 'extensions': items, 'shared_files': shared,
                            'warnings': warnings}
                archive.writestr('manifest.json', json.dumps(manifest, ensure_ascii=True, indent=2) + '\n')
        except BaseException:
            output.unlink(missing_ok=True)
            raise
    for warning in warnings:
        print(f'Warning: {warning}', file=sys.stderr)
    return len(extensions)


