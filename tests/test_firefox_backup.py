import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from firefox_extension_backup import backup

UUID1 = '11111111-2222-3333-4444-555555555555'
UUID2 = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.profile = self.root / 'profile'
        self.profile.mkdir()
        (self.profile / 'extensions').mkdir()
        addons = [
            {'id': 'first@example', 'type': 'extension', 'location': 'app-profile', 'version': '1', 'active': True, 'userDisabled': False},
            {'id': 'second@example', 'type': 'extension', 'location': 'app-profile', 'version': '2', 'active': False, 'userDisabled': True},
            {'id': 'built@mozilla.org', 'type': 'extension', 'location': 'app-builtin-addons'},
            {'id': 'system@mozilla.org', 'type': 'extension', 'location': 'app-system-defaults'},
            {'id': 'theme@example', 'type': 'theme', 'location': 'app-profile'},
        ]
        (self.profile / 'extensions.json').write_text(json.dumps({'addons': addons}))
        mapping = {'first@example': UUID1, 'second@example': UUID2, 'built@mozilla.org': 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'}
        (self.profile / 'prefs.js').write_text('user_pref("extensions.webextensions.uuids", ' + json.dumps(json.dumps(mapping)) + ');\n')
        for addon_id in ('first@example', 'second@example'):
            with zipfile.ZipFile(self.profile / 'extensions' / f'{addon_id}.xpi', 'w') as xpi:
                xpi.writestr('manifest.json', json.dumps({'name': addon_id}))
        self.origin = self.profile / 'storage' / 'default' / ('moz-extension+++' + UUID1 + '^userContextId=4294967295')
        (self.origin / 'idb' / 'sample.files').mkdir(parents=True)
        (self.origin / 'idb' / 'sample.sqlite').write_bytes(b'database')
        (self.origin / 'idb' / 'sample.sqlite-wal').write_bytes(b'wal')
        (self.origin / 'idb' / 'sample.files' / '1').write_bytes(b'blob')
        other = self.profile / 'storage' / 'permanent' / ('moz-extension+++' + UUID2)
        other.mkdir(parents=True)
        (other / 'data').write_bytes(b'other extension')
        legacy = self.profile / 'browser-extension-data' / 'first@example'
        legacy.mkdir(parents=True)
        (legacy / 'storage.js').write_text('{"setting": true}')
        (self.profile / 'extension-settings.json').write_text('{}')
        db = self.profile / 'webappsstore.sqlite'
        with contextlib.closing(sqlite3.connect(db)) as conn, conn:
            conn.execute('CREATE TABLE webappsstore2 (originAttributes TEXT, originKey TEXT, scope TEXT, key TEXT, value TEXT)')
            conn.executemany('INSERT INTO webappsstore2 VALUES (?,?,?,?,?)', [
                ('', UUID1[::-1] + '.:moz-extension', '', 'extension-key', 'extension-value'),
                ('', 'moc.elpmaxe.:https', '', 'site-key', 'site-secret'),
                ('', 'b'*36 + '.:moz-extension', '', 'builtin-key', 'builtin-value'),
            ])
        self.output = self.root / 'backup.zip'

    def test_archive_contains_extensions_and_all_origin_files(self):
        self.assertEqual(backup.create_backup(self.profile, self.output), 2)
        with zipfile.ZipFile(self.output) as z:
            self.assertIsNone(z.testzip())
            manifest = json.loads(z.read('manifest.json'))
            self.assertEqual([e['id'] for e in manifest['extensions']], ['first@example', 'second@example'])
            self.assertEqual(manifest['extensions'][1]['metadata']['active'], False)
            self.assertFalse(manifest['extensions'][0]['user_disabled'])
            self.assertTrue(manifest['extensions'][1]['user_disabled'])
            for addon_id in ('first@example', 'second@example'):
                self.assertEqual(z.read(f'extensions/{addon_id}.xpi'), (self.profile / 'extensions' / f'{addon_id}.xpi').read_bytes())
            for path in self.origin.rglob('*'):
                if path.is_file():
                    self.assertEqual(z.read('profile/' + path.relative_to(self.profile).as_posix()), path.read_bytes())
            self.assertIn('profile/browser-extension-data/first@example/storage.js', z.namelist())
            self.assertIn('profile/storage/permanent/moz-extension+++' + UUID2 + '/data', z.namelist())
            self.assertIn('profile/extension-settings.json', z.namelist())
            saved = self.root / 'filtered.sqlite'
            saved.write_bytes(z.read('profile/webappsstore.sqlite'))
            with contextlib.closing(sqlite3.connect(saved)) as db:
                self.assertEqual(db.execute('select key, value from webappsstore2').fetchall(), [('extension-key', 'extension-value')])
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o600)

    def test_missing_package_fails_without_leaving_archive(self):
        (self.profile / 'extensions/second@example.xpi').unlink()
        with self.assertRaisesRegex(backup.BackupError, 'second@example'):
            backup.create_backup(self.profile, self.output)
        self.assertFalse(self.output.exists())

    def test_output_never_overwrites_existing_file(self):
        self.output.write_bytes(b'keep me')
        with self.assertRaises(FileExistsError):
            backup.create_backup(self.profile, self.output)
        self.assertEqual(self.output.read_bytes(), b'keep me')

    def test_unpacked_extension_is_packaged(self):
        (self.profile / 'extensions/second@example.xpi').unlink()
        folder = self.profile / 'extensions/second@example'
        folder.mkdir()
        (folder / 'manifest.json').write_text('{"name": "unpacked"}')
        backup.create_backup(self.profile, self.output)
        with zipfile.ZipFile(self.output) as z:
            with zipfile.ZipFile(io.BytesIO(z.read('extensions/second@example.xpi'))) as xpi:
                self.assertEqual(json.loads(xpi.read('manifest.json'))['name'], 'unpacked')

    def test_legacy_storage_snapshot_includes_wal(self):
        db = sqlite3.connect(self.profile / 'webappsstore.sqlite')
        try:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('INSERT INTO webappsstore2 VALUES (?,?,?,?,?)',
                       ('', UUID2[::-1] + '.:moz-extension', '', 'wal-key', 'wal-value'))
            db.commit()
            self.assertTrue((self.profile / 'webappsstore.sqlite-wal').exists())
            backup.create_backup(self.profile, self.output)
            with zipfile.ZipFile(self.output) as z:
                snapshot = self.root / 'filtered.sqlite'
                snapshot.write_bytes(z.read('profile/webappsstore.sqlite'))
            with contextlib.closing(sqlite3.connect(snapshot)) as result:
                self.assertIn(('wal-key', 'wal-value'), result.execute('SELECT key, value FROM webappsstore2').fetchall())
        finally:
            db.close()

    @unittest.skipUnless(hasattr(os, 'symlink'), 'symlink support')
    def test_incomplete_archive_is_removed_after_error(self):
        (self.origin / 'idb' / 'bad-link').symlink_to('missing')
        with self.assertRaisesRegex(backup.BackupError, 'Symlink'):
            backup.create_backup(self.profile, self.output)
        self.assertFalse(self.output.exists())

    def test_discovery_finds_librewolf_registered_profile(self):
        librewolf = self.root / '.librewolf'
        librewolf.mkdir()
        (librewolf / 'profiles.ini').write_text('[Profile0]\nName=LibreWolf Test\nIsRelative=0\nPath=' + str(self.profile) + '\n')
        with patch.object(backup.Path, 'home', return_value=self.root):
            found = backup.find_profiles(self.profile)
        self.assertIn(('LibreWolf Test', self.profile), found)

    def test_discovers_local_profile(self):
        with patch.object(backup.Path, 'home', return_value=self.root):
            profiles = backup.find_profiles(self.root)
        self.assertIn(('profile', self.profile), profiles)

    @unittest.skipUnless(os.name == 'posix', 'POSIX profile locking')
    def test_locked_profile_is_rejected(self):
        (self.profile / '.parentlock').touch()
        script = 'import fcntl,sys; f=open(sys.argv[1],"r+"); fcntl.lockf(f,fcntl.LOCK_EX); print("locked",flush=True); sys.stdin.read()'
        proc = subprocess.Popen([sys.executable, '-c', script, str(self.profile / '.parentlock')], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(proc.stdout.readline().strip(), 'locked')
            with self.assertRaisesRegex(backup.BackupError, 'in use'):
                backup.create_backup(self.profile, self.output)
            self.assertFalse(self.output.exists())
        finally:
            proc.stdin.close()
            proc.wait(timeout=5)
            proc.stdout.close()


if __name__ == '__main__':
    unittest.main()
