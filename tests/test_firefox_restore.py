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

from firefox_extension_backup import backup, restore, moz_lz4, cli

U1 = '11111111-2222-3333-4444-555555555555'
U2 = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
OLD = 'aaaaaaaa-1111-2222-3333-444444444444'


def prefs(path, mapping):
    path.write_text('user_pref("extensions.webextensions.uuids", ' + json.dumps(json.dumps(mapping)) + ');\n')


def write_addons(path, addons):
    path.write_text(json.dumps({'addons': addons}))


def sync_db(path, rows):
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        db.executescript('CREATE TABLE storage_sync_data (ext_id TEXT PRIMARY KEY, data TEXT, sync_change_counter INTEGER NOT NULL DEFAULT 1);'
                         'CREATE TABLE storage_sync_mirror (guid TEXT PRIMARY KEY, ext_id TEXT UNIQUE, data TEXT);'
                         'CREATE TABLE meta (key TEXT PRIMARY KEY, value NOT NULL) WITHOUT ROWID;')
        db.executemany('INSERT INTO storage_sync_data VALUES (?, ?, 1)', rows)


def legacy_db(path, rows):
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE webappsstore2 (originAttributes TEXT, originKey TEXT, scope TEXT, key TEXT, value TEXT)')
        db.executemany('INSERT INTO webappsstore2 VALUES (?, ?, ?, ?, ?)', rows)


class RestoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / 'source'
        self.target = self.root / 'target'
        self.source.mkdir()
        self.target.mkdir()
        (self.source / 'extensions').mkdir()
        (self.target / 'extensions').mkdir()
        addons = [{'id': n, 'type': 'extension', 'location': 'app-profile',
                   'userDisabled': i == 1, 'defaultLocale': {'name': n}}
                  for i, n in enumerate(('one@example', 'two@example'))]
        write_addons(self.source / 'extensions.json', addons)
        write_addons(self.target / 'extensions.json', [])
        prefs(self.source / 'prefs.js', {'one@example': U1, 'two@example': U2})
        prefs(self.target / 'prefs.js', {'keep@example': OLD})
        (self.target / 'addonStartup.json.lz4').write_bytes(moz_lz4.encode_json({
            'app-profile': {'path': str(self.target / 'extensions'), 'addons': {}, 'staged': {}}
        }))
        for addon, ext_uuid in zip(addons, (U1, U2)):
            with zipfile.ZipFile(self.source / 'extensions' / (addon['id'] + '.xpi'), 'w') as z:
                z.writestr('manifest.json', json.dumps({'name': addon['id'], 'version': '1.0', 'browser_specific_settings': {'gecko': {'id': addon['id']}}}))
            folder = self.source / 'storage/default' / ('moz-extension+++' + ext_uuid + '^userContextId=4294967295')
            folder.mkdir(parents=True)
            (folder / 'state').write_text('source-' + addon['id'])
        (self.source / 'extension-preferences.json').write_text(json.dumps({'one@example': {'permissions': ['one']}, 'two@example': {'permissions': ['two']}}))
        (self.target / 'extension-preferences.json').write_text(json.dumps({'keep@example': {'permissions': ['keep']}, 'two@example': {'permissions': ['existing']}}))
        sync_db(self.source / 'storage-sync-v2.sqlite', [('one@example', '{"one":1}'), ('two@example', '{"two":2}')])
        sync_db(self.target / 'storage-sync-v2.sqlite', [('one@example', '{"old":true}'), ('two@example', '{"keep":true}')])
        legacy_db(self.source / 'webappsstore.sqlite', [('', U1[::-1]+'.:moz-extension', '', 'value', 'new'), ('', U2[::-1]+'.:moz-extension', '', 'value', 'two')])
        legacy_db(self.target / 'webappsstore.sqlite', [('', U1[::-1]+'.:moz-extension', '', 'value', 'old'), ('', U2[::-1]+'.:moz-extension', '', 'value', 'keep'), ('', 'moc.elpmaxe.:https', '', 'website', 'site')])
        self.archive = self.root / 'backup.zip'
        backup.create_backup(self.source, self.archive)
        self.manifest = restore.read_backup(self.archive)
        self.items = self.manifest['extensions']

    def test_selective_data_and_packages_preserve_unselected_state(self):
        restore.restore_backup(self.archive, self.manifest, self.target, self.items, [self.items[0]])
        for addon in ('one@example', 'two@example'):
            self.assertTrue((self.target / 'extensions/staged' / (addon + '.xpi')).is_file())
        staged = moz_lz4.decode_json((self.target / 'addonStartup.json.lz4').read_bytes())['app-profile']['staged']
        self.assertFalse(staged['one@example']['userDisabled'])
        self.assertTrue(staged['two@example']['userDisabled'])
        self.assertEqual(backup.extension_uuids(self.target), {'keep@example': OLD, 'one@example': U1})
        one = self.target / 'storage/default' / ('moz-extension+++' + U1 + '^userContextId=4294967295/state')
        two = self.target / 'storage/default' / ('moz-extension+++' + U2 + '^userContextId=4294967295/state')
        self.assertEqual(one.read_text(), 'source-one@example')
        self.assertFalse(two.exists())
        permissions = json.loads((self.target / 'extension-preferences.json').read_text())
        self.assertEqual(permissions['one@example']['permissions'], ['one'])
        self.assertEqual(permissions['two@example']['permissions'], ['existing'])
        with contextlib.closing(sqlite3.connect(self.target / 'storage-sync-v2.sqlite')) as db:
            rows = dict(db.execute('select ext_id, data from storage_sync_data'))
            self.assertEqual(rows['one@example'], '{"one":1}')
            self.assertEqual(rows['two@example'], '{"keep":true}')
        with contextlib.closing(sqlite3.connect(self.target / 'webappsstore.sqlite')) as db:
            rows = dict(db.execute('SELECT originKey, value FROM webappsstore2'))
            self.assertEqual(rows[U1[::-1]+'.:moz-extension'], 'new')
            self.assertEqual(rows[U2[::-1]+'.:moz-extension'], 'keep')
            self.assertEqual(rows['moc.elpmaxe.:https'], 'site')

    def test_install_only_keeps_target_data_and_uuid(self):
        before = backup.extension_uuids(self.target)
        restore.restore_backup(self.archive, self.manifest, self.target, [self.items[0]], [])
        self.assertEqual(backup.extension_uuids(self.target), before)
        self.assertIn('user_pref("extensions.pendingOperations", true);', (self.target / 'prefs.js').read_text())
        with contextlib.closing(sqlite3.connect(self.target / 'storage-sync-v2.sqlite')) as db:
            self.assertEqual(db.execute('select data from storage_sync_data where ext_id=?', ('one@example',)).fetchone()[0], '{"old":true}')

    def test_older_archive_uses_saved_metadata_state(self):
        item = dict(self.items[1])
        item.pop('user_disabled')
        self.assertTrue(restore.saved_user_disabled(item))
        item['metadata'] = {'active': False, 'appDisabled': True}
        with self.assertRaisesRegex(backup.BackupError, 'no user-disabled state'):
            restore.saved_user_disabled(item)

    def test_other_staged_installs_are_preserved(self):
        path = self.target / 'addonStartup.json.lz4'
        state = moz_lz4.decode_json(path.read_bytes())
        state['app-profile']['staged']['other@example'] = {'version': '2', 'userDisabled': True}
        path.write_bytes(moz_lz4.encode_json(state))
        restore.restore_backup(self.archive, self.manifest, self.target, [self.items[0]], [])
        staged = moz_lz4.decode_json(path.read_bytes())['app-profile']['staged']
        self.assertEqual(staged['other@example'], {'version': '2', 'userDisabled': True})
        self.assertFalse(staged['one@example']['userDisabled'])

    def test_missing_startup_cache_fails_before_modifying_target(self):
        (self.target / 'addonStartup.json.lz4').unlink()
        before = (self.target / 'prefs.js').read_bytes()
        with self.assertRaisesRegex(backup.BackupError, 'start and close Firefox'):
            restore.restore_backup(self.archive, self.manifest, self.target, [self.items[0]], [])
        self.assertEqual((self.target / 'prefs.js').read_bytes(), before)
        self.assertFalse((self.target / 'extensions/staged/one@example.xpi').exists())

    def test_user_js_override_cannot_cancel_pending_restore(self):
        (self.target / 'user.js').write_text("  user_pref('extensions.pendingOperations', false);\n")
        with self.assertRaisesRegex(backup.BackupError, 'user.js disables'):
            restore.restore_backup(self.archive, self.manifest, self.target, [self.items[0]], [])
        self.assertFalse((self.target / 'extensions/staged/one@example.xpi').exists())

    def test_new_sync_database_contains_only_selected_data(self):
        (self.target / 'storage-sync-v2.sqlite').unlink()
        restore.restore_backup(self.archive, self.manifest, self.target, self.items, [self.items[0]])
        with contextlib.closing(sqlite3.connect(self.target / 'storage-sync-v2.sqlite')) as db:
            self.assertEqual(db.execute('select ext_id, data from storage_sync_data').fetchall(), [('one@example', '{"one":1}')])
            self.assertEqual(db.execute('select count(*) from storage_sync_mirror').fetchone()[0], 0)

    def test_reject_data_for_unselected_extension(self):
        with self.assertRaisesRegex(backup.BackupError, 'only be restored'):
            restore.restore_backup(self.archive, self.manifest, self.target, [self.items[0]], [self.items[1]])
        self.assertFalse((self.target / 'extensions/staged/one@example.xpi').exists())

    def test_uuid_collision_is_rejected_without_changes(self):
        prefs(self.target / 'prefs.js', {'keep@example': U1})
        with self.assertRaisesRegex(backup.BackupError, 'UUID conflict'):
            restore.restore_backup(self.archive, self.manifest, self.target, [self.items[0]], [self.items[0]])
        self.assertFalse((self.target / 'extensions/staged/one@example.xpi').exists())
        self.assertEqual(backup.extension_uuids(self.target), {'keep@example': U1})

    def test_existing_extension_with_different_uuid_keeps_old_origin(self):
        prefs(self.target / 'prefs.js', {'one@example': OLD})
        old_dir = self.target / 'storage/default' / ('moz-extension+++' + OLD)
        old_dir.mkdir(parents=True)
        (old_dir / 'state').write_text('old data')
        restore.restore_backup(self.archive, self.manifest, self.target, [self.items[0]], [self.items[0]])
        self.assertEqual(backup.extension_uuids(self.target)['one@example'], U1)
        self.assertEqual((old_dir / 'state').read_text(), 'old data')
        new_dir = self.target / 'storage/default' / ('moz-extension+++' + U1 + '^userContextId=4294967295')
        self.assertEqual((new_dir / 'state').read_text(), 'source-one@example')

    @unittest.skipUnless(os.name == 'posix', 'POSIX profile locking')
    def test_locked_target_is_rejected(self):
        lock = self.target / '.parentlock'
        lock.touch()
        script = 'import fcntl,sys; f=open(sys.argv[1],"r+"); fcntl.lockf(f,fcntl.LOCK_EX); print("locked",flush=True); sys.stdin.read()'
        proc = subprocess.Popen([sys.executable, '-c', script, str(lock)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(proc.stdout.readline().strip(), 'locked')
            with self.assertRaisesRegex(backup.BackupError, 'in use'):
                restore.restore_backup(self.archive, self.manifest, self.target, [self.items[0]], [])
            self.assertFalse((self.target / 'extensions/staged/one@example.xpi').exists())
        finally:
            proc.stdin.close()
            proc.wait(timeout=5)
            proc.stdout.close()

    def test_rolls_back_failed_commit(self):
        before = (self.target / 'prefs.js').read_bytes()
        prior = self.target / 'extensions/staged/one@example.xpi'
        prior.parent.mkdir()
        prior.write_bytes(b'original package')
        actual = os.replace
        calls = 0
        def fail_once(src, dst):
            nonlocal calls
            calls += 1
            if calls == 4:
                raise OSError('simulated write failure')
            return actual(src, dst)
        with patch.object(restore.os, 'replace', side_effect=fail_once):
            with self.assertRaisesRegex(OSError, 'simulated'):
                restore.restore_backup(self.archive, self.manifest, self.target, self.items, [self.items[0]])
        self.assertEqual(prior.read_bytes(), b'original package')
        self.assertEqual((self.target / 'prefs.js').read_bytes(), before)
        self.assertFalse((self.target / 'extensions/staged/two@example.xpi').exists())

    def test_chooser_and_cancel_have_only_final_confirmation(self):
        out = io.StringIO()
        with patch.object(backup, 'find_profiles', return_value=[('target', self.target)]), \
             patch.object(cli.ui, 'choose_profile', return_value=self.target), \
             patch.object(cli.ui, 'choose_extensions', side_effect=[[self.items[0]], [self.items[0]]]) as choose, \
             patch.object(cli.ui, 'confirm_restore', return_value=False) as confirm, \
             contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(['restore', str(self.archive)]), 0)
        self.assertEqual(choose.call_count, 2)
        self.assertEqual(choose.call_args_list[1].args[0], [self.items[0]])
        confirm.assert_called_once_with(self.target, [self.items[0]], [self.items[0]])
        self.assertFalse((self.target / 'extensions/staged/one@example.xpi').exists())
        self.assertIn('Cancelled.', out.getvalue())

    def test_traversal_in_manifest_is_rejected(self):
        bad = self.root / 'bad.zip'
        altered = json.loads(json.dumps(self.manifest))
        altered['extensions'][0]['data_files'] = ['profile/storage/default/../../outside']
        with zipfile.ZipFile(self.archive) as src, zipfile.ZipFile(bad, 'w') as dest:
            for name in src.namelist():
                if name != 'manifest.json':
                    dest.writestr(name, src.read(name))
            dest.writestr('profile/storage/default/../../outside', 'bad')
            dest.writestr('manifest.json', json.dumps(altered))
        with self.assertRaisesRegex(backup.BackupError, 'Invalid archive path'):
            restore.read_backup(bad)


if __name__ == '__main__':
    unittest.main()
