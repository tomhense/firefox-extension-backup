import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from firefox_extension_backup import decode as backup_decode, cli
from firefox_extension_backup.restore import read_backup

U1 = '11111111-2222-3333-4444-555555555555'
U2 = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'


def fake_records(database):
    with contextlib.closing(sqlite3.connect(database)) as conn:
        name, origin = conn.execute('SELECT name, origin FROM database').fetchone()
        for value in conn.execute('SELECT value FROM object_data ORDER BY value'):
            row = {'database_name': name, 'origin': origin, 'key': value[0], 'status': 'decoded'}
            if value[0] == 'with-blob':
                row['blob'] = (database.with_suffix('.files') / '7').read_text()
            yield row


class DecodeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.archive = self.root / 'backup.zip'
        one = {'id': 'one@example', 'uuid': U1, 'package': 'extensions/one@example.xpi',
               'metadata': {'userDisabled': False}, 'data_files': []}
        two = {'id': 'two@example', 'uuid': U2, 'package': 'extensions/two@example.xpi',
               'metadata': {'userDisabled': False}, 'data_files': []}
        empty = {'id': 'empty@example', 'uuid': None, 'package': 'extensions/empty@example.xpi',
                 'metadata': {}, 'data_files': []}
        manifest = {'format': 'firefox-extension-backup', 'format_version': 1,
                    'extensions': [one, two, empty], 'shared_files': []}
        connections = []
        with zipfile.ZipFile(self.archive, 'w') as z:
            for item in manifest['extensions']:
                z.writestr(item['package'], b'package')
            for item, name, suffix in [(one, 'local.sqlite', '^userContextId=4294967295'),
                                       (one, 'cache.sqlite', ''), (two, 'only.sqlite', '')]:
                origin = 'moz-extension+++' + item['uuid'] + suffix
                directory = self.root / item['id'] / origin / 'idb'
                directory.mkdir(parents=True, exist_ok=True)
                dbfile = directory / name
                db = sqlite3.connect(dbfile)
                connections.append(db)
                db.execute('PRAGMA journal_mode=WAL')
                db.execute('CREATE TABLE database (name TEXT, origin TEXT)')
                db.execute('CREATE TABLE object_data (value TEXT)')
                db.execute('INSERT INTO database VALUES (?, ?)', (name, origin))
                db.commit()
                db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                db.execute('INSERT INTO object_data VALUES (?)', ('with-blob' if name == 'local.sqlite' else name,))
                db.commit()
                # The inserted record is deliberately only in the WAL.
                prefix = 'profile/storage/default/' + origin + '/idb/'
                for f in (dbfile, Path(str(dbfile) + '-wal')):
                    member = prefix + f.name
                    z.write(f, member)
                    item['data_files'].append(member)
                if name == 'local.sqlite':
                    member = prefix + 'local.files/7'
                    z.writestr(member, 'external-data')
                    item['data_files'].append(member)
            z.writestr('manifest.json', json.dumps(manifest))
        for db in connections:
            db.close()
        self.manifest = read_backup(self.archive)
        self.one, self.two, self.empty = self.manifest['extensions']
        self.patch = patch.object(backup_decode, 'decoder_records', return_value=fake_records)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_single_database_json_and_wal(self):
        out = self.root / 'out.json'
        result = backup_decode.decode_backup(self.archive, self.manifest, [self.two], out)
        decoded = json.loads(out.read_text())
        self.assertEqual(result, backup_decode.DecodeResult(1, 1, 0))
        self.assertEqual(decoded['extension_id'], 'two@example')
        self.assertEqual(decoded['records'][0]['key'], 'only.sqlite')
        self.assertIn(U2, decoded['records'][0]['origin'])
        self.assertEqual(out.stat().st_mode & 0o777, 0o600)

    def test_two_origin_databases_zip_and_external_blob(self):
        out = self.root / 'out.zip'
        result = backup_decode.decode_backup(self.archive, self.manifest, [self.one], out)
        self.assertEqual(result, backup_decode.DecodeResult(2, 2, 0))
        with zipfile.ZipFile(out) as z:
            self.assertEqual(len(z.namelist()), 2)
            docs = [json.loads(z.read(name)) for name in z.namelist()]
        local = next(x for x in docs if x['source_database'].endswith('local.sqlite'))
        self.assertEqual(local['records'][0]['blob'], 'external-data')
        self.assertTrue(local['records'][0]['origin'].endswith('^userContextId=4294967295'))

    def test_multiple_extensions_produce_separate_files(self):
        out = self.root / 'all.zip'
        result = backup_decode.decode_backup(self.archive, self.manifest, [self.one, self.two], out)
        self.assertEqual(result.database_count, 3)
        with zipfile.ZipFile(out) as z:
            self.assertEqual(len(z.namelist()), 3)
            self.assertTrue(any(name.startswith('extensions/one@example/') for name in z.namelist()))
            self.assertTrue(any(name.startswith('extensions/two@example/') for name in z.namelist()))

    def test_missing_indexeddb_rejected_before_any_output(self):
        out = self.root / 'out.zip'
        with self.assertRaisesRegex(backup_decode.DecodeError, 'empty@example'):
            backup_decode.decode_backup(self.archive, self.manifest, [self.one, self.empty], out)
        self.assertFalse(out.exists())

    def test_error_records_are_retained_and_reported(self):
        out = self.root / 'out.json'
        with patch.object(backup_decode, 'decoder_records', return_value=lambda p: iter([{'status': 'error', 'error': 'unsupported'}])):
            result = backup_decode.decode_backup(self.archive, self.manifest, [self.two], out)
        self.assertEqual(result, backup_decode.DecodeResult(1, 0, 1))
        self.assertEqual(json.loads(out.read_text())['records'][0]['error'], 'unsupported')

    def test_output_extension_and_no_overwrite(self):
        with self.assertRaisesRegex(backup_decode.DecodeError, 'end in .zip'):
            backup_decode.decode_backup(self.archive, self.manifest, [self.one], self.root / 'out.json')
        existing = self.root / 'existing.json'
        existing.write_bytes(b'keep')
        with self.assertRaises(FileExistsError):
            backup_decode.decode_backup(self.archive, self.manifest, [self.two], existing)
        self.assertEqual(existing.read_bytes(), b'keep')

    def test_sqlite_failure_leaves_no_output(self):
        out = self.root / 'out.json'
        def failed(_):
            raise sqlite3.DatabaseError('invalid database')
        with patch.object(backup_decode, 'decoder_records', return_value=failed):
            with self.assertRaisesRegex(sqlite3.DatabaseError, 'invalid database'):
                backup_decode.decode_backup(self.archive, self.manifest, [self.two], out)
        self.assertFalse(out.exists())

    def test_altered_selection_rejected(self):
        item = dict(self.two, id='injected@example')
        with self.assertRaisesRegex(backup_decode.DecodeError, 'do not match'):
            backup_decode.decode_backup(self.archive, self.manifest, [item], self.root / 'out.json')

    def test_decode_command_selects_and_writes(self):
        output = self.root / 'cli.zip'
        with patch.object(cli.ui, 'choose_extensions', return_value=[self.one]) as chooser, \
             contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(cli.main(['decode', str(self.archive), '-o', str(output)]), 0)
        self.assertEqual(chooser.call_args.args[0], self.manifest['extensions'])
        self.assertIn('2 databases, 2 decoded records, 0 errors', stdout.getvalue())
        self.assertTrue(zipfile.is_zipfile(output))

    def test_decode_command_cancellation_and_partial_errors(self):
        output = self.root / 'cli.json'
        with patch.object(cli.ui, 'choose_extensions', return_value=None), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(['decode', str(self.archive), '-o', str(output)]), 0)
        self.assertFalse(output.exists())
        with patch.object(cli.ui, 'choose_extensions', return_value=[self.two]), \
             patch.object(backup_decode, 'decoder_records', return_value=lambda p: iter([{'status': 'error'}])), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(['decode', str(self.archive), '-o', str(output)]), 2)
        self.assertTrue(output.exists())


if __name__ == '__main__':
    unittest.main()
