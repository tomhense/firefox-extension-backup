"""Restore selected extensions from a firefox_backup.py archive."""

from contextlib import closing
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import stat
import tempfile
import uuid
import zipfile

from .backup import BackupError, extension_uuids, profile_lock, safe_id
from . import moz_lz4

UUID_PREF = 'extensions.webextensions.uuids'
PREF_PATTERN = re.compile(r'^user_pref\("extensions\.webextensions\.uuids",\s*("(?:[^"\\]|\\.)*")\s*\);', re.MULTILINE)
PENDING_PATTERN = re.compile(r'''^[ \t]*user_pref\s*\(\s*["']extensions\.pendingOperations["']\s*,\s*(true|false)\s*\);''', re.MULTILINE)
AREAS = ('default', 'permanent', 'temporary')


def read_backup(path):
    """Read and validate the manifest and every path it references."""
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise BackupError('Backup contains duplicate ZIP entries')
        try:
            manifest = json.loads(archive.read('manifest.json'))
        except (KeyError, ValueError) as exc:
            raise BackupError('Backup has an invalid or missing manifest') from exc
        if not isinstance(manifest, dict) or manifest.get('format') != 'firefox-extension-backup' or manifest.get('format_version') != 1:
            raise BackupError('Unsupported backup format')
        items = manifest.get('extensions')
        if not isinstance(items, list):
            raise BackupError('Invalid extension list in backup')
        seen_ids, seen_uuids = set(), set()
        for item in items:
            if not isinstance(item, dict):
                raise BackupError('Invalid extension entry')
            if not isinstance(item.get('metadata', {}), dict):
                raise BackupError('Invalid extension metadata')
            if 'uuid' not in item:
                raise BackupError('Extension entry has no UUID field')
            if item.get('user_disabled') is not None and not isinstance(item['user_disabled'], bool):
                raise BackupError('Invalid user-disabled state')
            addon_id = safe_id(item.get('id'))
            if addon_id in seen_ids:
                raise BackupError(f'Duplicate extension in backup: {addon_id}')
            seen_ids.add(addon_id)
            if item.get('package') != f'extensions/{addon_id}.xpi':
                raise BackupError(f'Invalid package path for {addon_id}')
            require_file(archive, item['package'])
            ext_uuid = item.get('uuid')
            if ext_uuid is not None:
                try:
                    if str(uuid.UUID(ext_uuid)) != ext_uuid or ext_uuid in seen_uuids:
                        raise ValueError()
                except (TypeError, ValueError, AttributeError) as exc:
                    raise BackupError(f'Invalid or duplicate UUID for {addon_id}') from exc
                seen_uuids.add(ext_uuid)
            if (not isinstance(item.get('data_files'), list) or
                    not all(isinstance(name, str) for name in item['data_files']) or
                    len(set(item['data_files'])) != len(item['data_files'])):
                raise BackupError(f'Invalid data file list for {addon_id}')
            for name in item['data_files']:
                require_file(archive, name)
                data_root(item, name)
        shared = manifest.get('shared_files', [])
        if not isinstance(shared, list):
            raise BackupError('Invalid shared file list')
        for name in shared:
            require_file(archive, name)
        return manifest


def require_file(archive, name):
    if not isinstance(name, str) or '\\' in name or '\x00' in name:
        raise BackupError(f'Invalid archive path: {name!r}')
    path = PurePosixPath(name)
    if path.is_absolute() or any(part in ('..', '.') for part in path.parts) or path.as_posix() != name:
        raise BackupError(f'Invalid archive path: {name!r}')
    try:
        entry = archive.getinfo(name)
    except KeyError as exc:
        raise BackupError(f'Missing archive file: {name}') from exc
    mode = entry.external_attr >> 16
    if entry.is_dir() or stat.S_ISLNK(mode):
        raise BackupError(f'Not a regular archive file: {name}')
    return entry


def data_root(item, name):
    """Return the relative destination root for a permitted extension file."""
    parts = PurePosixPath(name).parts
    addon_id, ext_uuid = item['id'], item['uuid']
    if len(parts) >= 4 and parts[:3] == ('profile', 'browser-extension-data', addon_id):
        return Path('browser-extension-data') / addon_id
    if len(parts) >= 5 and parts[:2] == ('profile', 'storage') and parts[2] in AREAS and ext_uuid:
        prefix = 'moz-extension+++' + ext_uuid
        if parts[3] == prefix or parts[3].startswith(prefix + '^'):
            return Path('storage') / parts[2] / parts[3]
    raise BackupError(f'Invalid data path for {addon_id}: {name}')


def copy_entry(archive, name, destination):
    require_file(archive, name)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'wb') as target, archive.open(name) as source:
        shutil.copyfileobj(source, target, 1024 * 1024)


def check_xpi(path, addon_id):
    try:
        with zipfile.ZipFile(path) as xpi:
            if xpi.testzip() is not None:
                raise BackupError(f'Corrupt XPI for {addon_id}')
            manifest = json.loads(xpi.read('manifest.json'))
            settings = manifest.get('browser_specific_settings') or manifest.get('applications') or {}
            gecko = settings.get('gecko') or {}
            actual = gecko.get('id')
            if actual and actual != addon_id:
                raise BackupError(f'XPI ID does not match {addon_id}')
            version = manifest.get('version')
            if not isinstance(version, str) or not version:
                raise BackupError(f'XPI version is missing for {addon_id}')
            return version
    except (zipfile.BadZipFile, KeyError, ValueError, AttributeError, TypeError) as exc:
        raise BackupError(f'Invalid XPI for {addon_id}: {exc}') from exc


def saved_user_disabled(item):
    """Recover the user's choice without overriding browser-enforced blocks."""
    value = item.get('user_disabled')
    if isinstance(value, bool):
        return value
    metadata = item.get('metadata', {})
    value = metadata.get('userDisabled')
    if isinstance(value, bool):
        return value
    raise BackupError(f'Backup has no user-disabled state for {item["id"]}')


def stage_startup_state(profile, packages):
    startup = safe_target(profile, Path('addonStartup.json.lz4'))
    if not startup.is_file():
        raise BackupError('Target has no addonStartup.json.lz4; start and close Firefox once before restoring')
    try:
        state = moz_lz4.decode_json(startup.read_bytes())
        if not isinstance(state, dict):
            raise ValueError('expected an object')
        location = state.setdefault('app-profile', {'addons': {}, 'staged': {}, 'path': str(profile / 'extensions')})
        if not isinstance(location, dict) or not isinstance(location.get('addons'), dict):
            raise ValueError('invalid app-profile state')
        staged = location.setdefault('staged', {})
        if not isinstance(staged, dict):
            raise ValueError('invalid staged extension state')
        for item, version in packages:
            staged[item['id']] = {'id': item['id'], 'version': version,
                                  'userDisabled': saved_user_disabled(item)}
        return moz_lz4.encode_json(state)
    except (ValueError, TypeError, UnicodeError) as exc:
        raise BackupError(f'Cannot update Firefox add-on startup state: {exc}') from exc


def mark_pending_operations(profile, prefs):
    user_js = safe_target(profile, Path('user.js'))
    if user_js.is_file():
        matches = PENDING_PATTERN.findall(user_js.read_text(encoding='utf-8'))
        if matches and matches[-1] == 'false':
            raise BackupError('user.js disables extensions.pendingOperations; remove that override before restoring')
    text = prefs.decode('utf-8')
    text = PENDING_PATTERN.sub('', text).rstrip() + '\nuser_pref("extensions.pendingOperations", true);\n'
    return text.encode('utf-8')


def update_uuids(profile, data_items):
    prefs = profile / 'prefs.js'
    safe_target(profile, Path('prefs.js'))
    if not prefs.is_file():
        raise BackupError('Target profile has no prefs.js')
    user_js = safe_target(profile, Path('user.js'))
    uuid_override = re.compile(r'''^[ \t]*user_pref\s*\(\s*["']extensions\.webextensions\.uuids["']''', re.MULTILINE)
    if user_js.is_file() and uuid_override.search(user_js.read_text(encoding='utf-8')):
        raise BackupError('user.js overrides the extension UUID mapping; remove that override before restoring data')
    text = prefs.read_text(encoding='utf-8')
    mapping = extension_uuids(profile)
    old_uuids = {}
    for item in data_items:
        if not item['uuid']:
            raise BackupError(f'No source UUID for {item["id"]}; its extension data cannot be restored reliably')
        old_uuids[item['id']] = mapping.get(item['id'])
        mapping[item['id']] = item['uuid']
    inverse = {}
    for addon_id, value in mapping.items():
        try:
            normalized = str(uuid.UUID(value))
        except (TypeError, ValueError, AttributeError) as exc:
            raise BackupError(f'Invalid UUID in target for {addon_id}') from exc
        if normalized in inverse and inverse[normalized] != addon_id:
            raise BackupError(f'UUID conflict between {addon_id} and {inverse[normalized]}')
        inverse[normalized] = addon_id
    line = 'user_pref(' + json.dumps(UUID_PREF) + ', ' + json.dumps(json.dumps(mapping, separators=(',', ':'))) + ');'
    matches = list(PREF_PATTERN.finditer(text))
    if matches:
        # Keep only one effective mapping even if the preference appeared twice.
        text = PREF_PATTERN.sub('', text).rstrip() + '\n' + line + '\n'
    else:
        text = text.rstrip() + '\n' + line + '\n'
    return text.encode('utf-8'), old_uuids


def staged_sqlite(source, tempdir):
    """Create a WAL-aware snapshot from a database outside the target profile."""
    tempdir.mkdir(parents=True, exist_ok=True)
    copy = tempdir / 'input.sqlite'
    shutil.copyfile(source, copy)
    wal = Path(str(source) + '-wal')
    if wal.is_file():
        shutil.copyfile(wal, str(copy) + '-wal')
    output = tempdir / 'snapshot.sqlite'
    with closing(sqlite3.connect(copy)) as db, closing(sqlite3.connect(output)) as result:
        db.backup(result)
        if result.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise BackupError(f'SQLite integrity check failed: {source}')
    os.chmod(output, 0o600)
    return output


def merge_legacy_storage(archive, manifest, profile, relative, data_items, old_uuids, tempdir):
    name = 'profile/' + relative.as_posix()
    if name not in manifest.get('shared_files', []):
        return None
    source = tempdir / 'source.sqlite'
    copy_entry(archive, name, source)
    target = profile / relative
    result = staged_sqlite(target, tempdir / 'target') if target.is_file() else staged_sqlite(source, tempdir / 'target')
    selected = [x['uuid'][::-1] + '.:moz-extension' for x in data_items]
    previous = [v[::-1] + '.:moz-extension' for v in old_uuids.values() if isinstance(v, str)]
    with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(result)) as dest:
        columns = ('originAttributes', 'originKey', 'scope', 'key', 'value')
        for connection in (src, dest):
            if not set(columns) <= {r[1] for r in connection.execute('PRAGMA table_info(webappsstore2)')}:
                raise BackupError(f'Unsupported legacy localStorage database: {relative}')
        if not target.is_file():
            dest.execute('DELETE FROM webappsstore2')
        else:
            for origin in set(selected + previous):
                dest.execute('DELETE FROM webappsstore2 WHERE originKey=?', (origin,))
        for origin in selected:
            rows = src.execute('SELECT originAttributes, originKey, scope, key, value FROM webappsstore2 WHERE originKey=?', (origin,))
            dest.executemany('INSERT INTO webappsstore2 (originAttributes, originKey, scope, key, value) VALUES (?,?,?,?,?)', rows)
        dest.commit()
    return result


def merge_preferences(archive, manifest, profile, data_items):
    name = 'profile/extension-preferences.json'
    if name not in manifest.get('shared_files', []):
        return None
    try:
        source = json.loads(archive.read(name))
        target_path = profile / 'extension-preferences.json'
        target = json.loads(target_path.read_text(encoding='utf-8')) if target_path.exists() else {}
        if not isinstance(source, dict) or not isinstance(target, dict):
            raise ValueError('expected JSON objects')
        for item in data_items:
            if item['id'] in source:
                target[item['id']] = source[item['id']]
            else:
                target.pop(item['id'], None)
        return (json.dumps(target, ensure_ascii=True, indent=2) + '\n').encode()
    except (ValueError, OSError) as exc:
        raise BackupError(f'Cannot merge extension permissions: {exc}') from exc


def merge_sync_storage(archive, manifest, profile, relative, data_items, tempdir):
    """Merge current Firefox storage.sync values, leaving the target sync mirror intact."""
    name = 'profile/' + relative.as_posix()
    shared = manifest.get('shared_files', [])
    if name not in shared:
        return None
    source = tempdir / relative.name
    copy_entry(archive, name, source)
    if name + '-wal' in shared:
        copy_entry(archive, name + '-wal', Path(str(source) + '-wal'))
    source_snapshot = staged_sqlite(source, tempdir / 'source')
    target = safe_target(profile, relative)
    target_exists = target.is_file()
    result = staged_sqlite(target if target_exists else source_snapshot, tempdir / 'target')
    with closing(sqlite3.connect(source_snapshot)) as src, closing(sqlite3.connect(result)) as dest:
        for connection in (src, dest):
            tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
            if tables != {'storage_sync_data', 'storage_sync_mirror', 'meta'}:
                raise BackupError(f'Unsupported storage.sync schema: {relative}')
            columns = {r[1] for r in connection.execute('PRAGMA table_info(storage_sync_data)')}
            mirror_columns = {r[1] for r in connection.execute('PRAGMA table_info(storage_sync_mirror)')}
            if not {'ext_id', 'data', 'sync_change_counter'} <= columns or 'ext_id' not in mirror_columns:
                raise BackupError(f'Unsupported storage.sync schema: {relative}')
        if not target_exists:
            for table in ('storage_sync_data', 'storage_sync_mirror', 'meta'):
                dest.execute(f'DELETE FROM {table}')
        for item in data_items:
            addon_id = item['id']
            row = src.execute('SELECT data FROM storage_sync_data WHERE ext_id=?', (addon_id,)).fetchone()
            value = row[0] if row else None
            has_mirror = dest.execute('SELECT 1 FROM storage_sync_mirror WHERE ext_id=?', (addon_id,)).fetchone()
            if value is None and not has_mirror:
                dest.execute('DELETE FROM storage_sync_data WHERE ext_id=?', (addon_id,))
            else:
                dest.execute('INSERT INTO storage_sync_data(ext_id, data, sync_change_counter) VALUES (?, ?, 1) '
                             'ON CONFLICT(ext_id) DO UPDATE SET data=excluded.data, '
                             'sync_change_counter=storage_sync_data.sync_change_counter+1', (addon_id, value))
        dest.commit()
    return result


def safe_target(profile, relative):
    if relative.is_absolute() or any(part in ('..', '.', '') for part in relative.parts):
        raise BackupError(f'Invalid target path: {relative}')
    path = profile
    for part in relative.parts:
        path = path / part
        if path.is_symlink():
            raise BackupError(f'Refusing to follow target symlink: {path}')
    return path


def commit_operations(profile, work, operations):
    """Install staged files with rollback on ordinary exceptions."""
    applied = []
    created_dirs = []
    try:
        for index, (relative, staged) in enumerate(operations):
            target = safe_target(profile, relative)
            missing = []
            parent = target.parent
            while parent != profile and not parent.exists():
                missing.append(parent)
                parent = parent.parent
            for directory in reversed(missing):
                directory.mkdir()
                created_dirs.append(directory)
            old = work / 'old' / str(index)
            old.parent.mkdir(exist_ok=True)
            had_old = target.exists()
            if had_old:
                os.replace(target, old)
            applied.append((target, old if had_old else None))
            if staged is not None:
                os.replace(staged, target)
    except BaseException as exc:
        errors = []
        for target, old in reversed(applied):
            try:
                if target.is_dir():
                    shutil.rmtree(target)
                elif target.exists():
                    target.unlink()
                if old is not None:
                    os.replace(old, target)
            except OSError as rollback_error:
                errors.append(str(rollback_error))
        for directory in reversed(created_dirs):
            try:
                directory.rmdir()
            except OSError:
                pass
        if errors:
            raise BackupError(f'Restore failed; rollback is incomplete. Recovery files are in {work}: {errors}') from exc
        raise


def restore_backup(path, manifest, profile, install_items, data_items):
    selected = {item['id'] for item in install_items}
    if not {item['id'] for item in data_items} <= selected:
        raise BackupError('Data can only be restored for extensions selected for installation')
    known = {item['id']: item for item in manifest['extensions']}
    if any(known.get(item['id']) != item for item in install_items + data_items):
        raise BackupError('Selected extension does not match the backup manifest')
    profile = profile.resolve(strict=True)
    work = None
    preserve_work = False
    with profile_lock(profile, exclusive=True):
        work = Path(tempfile.mkdtemp(prefix='.firefox-extension-restore-', dir=profile))
        try:
            operations = []
            with zipfile.ZipFile(path) as archive:
                # Revalidate after interaction, so a changed archive cannot redirect writes.
                if read_backup(path) != manifest:
                    raise BackupError('Backup changed during selection')
                existing = json.loads(safe_target(profile, Path('extensions.json')).read_text(encoding='utf-8')).get('addons', [])
                for addon in existing:
                    if addon.get('id') in selected and (addon.get('location') or '') != 'app-profile':
                        raise BackupError(f'{addon["id"]} is already installed outside this profile')
                packages = []
                for index, item in enumerate(install_items):
                    staged = work / 'packages' / (str(index) + '.xpi')
                    copy_entry(archive, item['package'], staged)
                    version = check_xpi(staged, item['id'])
                    packages.append((item, version))
                    operations.append((Path('extensions') / 'staged' / (item['id'] + '.xpi'), staged))
                if packages:
                    startup = stage_startup_state(profile, packages)
                    staged_startup = work / 'addonStartup.json.lz4'
                    staged_startup.write_bytes(startup)
                    os.chmod(staged_startup, 0o600)
                    operations.append((Path('addonStartup.json.lz4'), staged_startup))
                    if data_items:
                        prefs, old_uuids = update_uuids(profile, data_items)
                    else:
                        prefs = safe_target(profile, Path('prefs.js')).read_bytes()
                    staged_prefs = work / 'prefs.js'
                    staged_prefs.write_bytes(mark_pending_operations(profile, prefs))
                    os.chmod(staged_prefs, 0o600)
                    operations.append((Path('prefs.js'), staged_prefs))
                if data_items:
                    for index, item in enumerate(data_items):
                        roots = {}
                        for name in item['data_files']:
                            root = data_root(item, name)
                            roots.setdefault(root, []).append(name)
                        legacy_root = Path('browser-extension-data') / item['id']
                        if legacy_root not in roots:
                            roots[legacy_root] = []
                        for area in AREAS:
                            area_dir = safe_target(profile, Path('storage') / area)
                            if area_dir.is_dir():
                                prefix = 'moz-extension+++' + item['uuid']
                                for candidate in area_dir.iterdir():
                                    if candidate.name == prefix or candidate.name.startswith(prefix + '^'):
                                        rel = Path('storage') / area / candidate.name
                                        roots.setdefault(rel, [])
                        # A UUID belonging to this extension is safe to replace; otherwise
                        # do not overwrite pre-existing orphan origin data.
                        old = old_uuids[item['id']]
                        if old != item['uuid']:
                            for root in roots:
                                if root.parts[0] == 'storage' and safe_target(profile, root).exists():
                                    raise BackupError(f'Source UUID already has data in target: {root}')
                        for root, files in roots.items():
                            staged = None
                            if files:
                                staged = work / 'data' / str(index) / str(len(operations))
                                staged.mkdir(parents=True)
                                archive_root = PurePosixPath('profile') / PurePosixPath(root.as_posix())
                                for name in files:
                                    tail = PurePosixPath(name).relative_to(archive_root)
                                    copy_entry(archive, name, staged / Path(*tail.parts))
                            operations.append((root, staged))
                    for relative in (Path('webappsstore.sqlite'), Path('storage/ls-archive.sqlite')):
                        safe_target(profile, relative)
                        safe_target(profile, Path(str(relative) + '-wal'))
                        safe_target(profile, Path(str(relative) + '-shm'))
                        staged = merge_legacy_storage(archive, manifest, profile, relative, data_items, old_uuids, work / 'legacy' / relative.name)
                        if staged is not None:
                            operations.append((relative, staged))
                            for suffix in ('-wal', '-shm'):
                                sidecar = Path(str(relative) + suffix)
                                if safe_target(profile, sidecar).exists():
                                    operations.append((sidecar, None))
                    for relative in (Path('storage-sync-v2.sqlite'), Path('storage-sync2.sqlite')):
                        safe_target(profile, Path(str(relative) + '-wal'))
                        safe_target(profile, Path(str(relative) + '-shm'))
                        staged = merge_sync_storage(archive, manifest, profile, relative, data_items, work / 'sync' / relative.name)
                        if staged is not None:
                            operations.append((relative, staged))
                            for suffix in ('-wal', '-shm'):
                                sidecar = Path(str(relative) + suffix)
                                if safe_target(profile, sidecar).exists():
                                    operations.append((sidecar, None))
                    safe_target(profile, Path('extension-preferences.json'))
                    merged = merge_preferences(archive, manifest, profile, data_items)
                    if merged is not None:
                        staged = work / 'extension-preferences.json'
                        staged.write_bytes(merged)
                        os.chmod(staged, 0o600)
                        operations.append((Path('extension-preferences.json'), staged))
                # Resolve every path and detect symlinks before the first mutation.
                for relative, _ in operations:
                    safe_target(profile, relative)
                try:
                    commit_operations(profile, work, operations)
                except BackupError as exc:
                    if 'rollback is incomplete' in str(exc):
                        preserve_work = True
                    raise
        finally:
            if work is not None and not preserve_work:
                shutil.rmtree(work)
