"""Decode selected extensions' Firefox IndexedDB databases from a backup ZIP.

The Firefox structured clone decoder dependencies are imported only when decoding.
"""

from dataclasses import dataclass
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import tempfile
import zipfile

from .backup import BackupError
from .restore import read_backup, copy_entry


class DecodeError(BackupError):
    """An extension's IndexedDB cannot be decoded from this backup."""


@dataclass(frozen=True)
class DecodeResult:
    database_count: int
    decoded_records: int
    failed_records: int


def databases_for(item):
    """List Firefox IndexedDB SQLite paths recorded for one extension."""
    databases = []
    for name in item['data_files']:
        parts = PurePosixPath(name).parts
        if (len(parts) == 6 and parts[0] == 'profile' and parts[1] == 'storage'
                and parts[2] in ('default', 'temporary', 'permanent')
                and parts[3].startswith('moz-extension+++') and parts[4] == 'idb'
                and parts[5].endswith('.sqlite')):
            databases.append(name)
    return sorted(databases)


def count_databases(items):
    """Count output files for selected extensions; fail on empty selections."""
    if not items:
        raise DecodeError('No extensions selected for decoding')
    missing = [item['id'] for item in items if not databases_for(item)]
    if missing:
        raise DecodeError('No IndexedDB databases in backup for: ' + ', '.join(missing))
    return sum(len(databases_for(item)) for item in items)


def output_name(item, database):
    """Produce a safe unique output name retaining its Firefox origin."""
    parts = PurePosixPath(database).parts
    return (PurePosixPath('extensions') / item['id'] / parts[2] / parts[3] /
            (PurePosixPath(parts[5]).stem + '.json')).as_posix()


def decoder_records():
    """Load optional libraries only when the command is actually executed."""
    try:
        # Decoding is optional; backup and restore need only the standard library.
        import dfindexeddb  # noqa: F401
        import snappy  # noqa: F401
        from .idb import iter_records
    except (ImportError, SystemExit) as exc:
        raise DecodeError('IndexedDB decoder dependencies are not installed; see README for setup') from exc
    return iter_records


def extract_database(archive, item, database, temp):
    """Extract only the selected SQLite DB, its WAL and its blob files."""
    relative = PurePosixPath(database)
    database_path = temp / relative.name
    files = set(item['data_files'])
    copy_entry(archive, database, database_path)
    for suffix in ('-wal', '-shm'):
        member = database + suffix
        if member in files:
            copy_entry(archive, member, Path(str(database_path) + suffix))
    blob_prefix = str(relative.with_suffix('.files')) + '/'
    for name in sorted(files):
        if name.startswith(blob_prefix):
            subpath = PurePosixPath(name).relative_to(relative.with_suffix('.files'))
            if not subpath.parts:
                raise DecodeError(f'Invalid IndexedDB blob path: {name}')
            copy_entry(archive, name, database_path.with_suffix('.files') / Path(*subpath.parts))
    return database_path


def write_json(path, item, source, database, iter_records):
    """Stream a JSON file so large filter lists need not be kept in memory."""
    count = failed = 0
    header = {'format': 'firefox-indexeddb-decoded-v1',
              'extension_id': item['id'], 'source_database': source}
    with path.open('w', encoding='utf-8') as output:
        output.write('{')
        for key, value in header.items():
            json.dump(key, output)
            output.write(':')
            json.dump(value, output, ensure_ascii=True, allow_nan=False)
            output.write(',')
        output.write('"records":[\n')
        first = True
        for row in iter_records(database):
            if not first:
                output.write(',\n')
            first = False
            json.dump(row, output, ensure_ascii=True, allow_nan=False)
            if row.get('status') == 'decoded':
                count += 1
            else:
                failed += 1
        output.write('\n]}\n')
    return count, failed


def decode_backup(backup, manifest, items, output):
    """Write one JSON file per database, using ZIP when there is more than one.

    `manifest` must be the result of firefox_restore.read_backup, and `items`
    are its selected extension objects. Partial record decoding is reported in
    DecodeResult and each failed record is retained with its error in the JSON.
    """
    number_files = count_databases(items)
    known = {item['id']: item for item in manifest['extensions']}
    if len({item['id'] for item in items}) != len(items):
        raise DecodeError('Duplicate selected extension')
    if any(known.get(item['id']) != item for item in items):
        raise DecodeError('Selected extensions do not match the backup manifest')
    if read_backup(backup) != manifest:
        raise DecodeError('Backup changed during selection')
    output = Path(output).resolve()
    expected_extension = '.json' if number_files == 1 else '.zip'
    if output.suffix.lower() != expected_extension:
        raise DecodeError(f'Output filename must end in {expected_extension} for {number_files} database(s)')
    if output.exists():
        raise FileExistsError(f'Output already exists: {output}')
    iter_records = decoder_records()
    with tempfile.TemporaryDirectory(prefix='firefox-idb-decode-') as tmp:
        work = Path(tmp)
        files = []
        decoded = failed = 0
        with zipfile.ZipFile(backup) as archive:
            for item in items:
                for source in databases_for(item):
                    index = len(files)
                    db_dir = work / str(index)
                    db_dir.mkdir()
                    database = extract_database(archive, item, source, db_dir)
                    result = db_dir / 'decoded.json'
                    good, errors = write_json(result, item, source, database, iter_records)
                    files.append((output_name(item, source), result))
                    decoded += good
                    failed += errors
        # Reserve the final output exclusively only after all decoding succeeds.
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, 'wb') as dest:
                if len(files) == 1:
                    with files[0][1].open('rb') as source:
                        shutil.copyfileobj(source, dest, 1024 * 1024)
                else:
                    with zipfile.ZipFile(dest, 'w', zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
                        for name, source in files:
                            archive.write(source, name)
        except BaseException:
            output.unlink(missing_ok=True)
            raise
    return DecodeResult(number_files, decoded, failed)
