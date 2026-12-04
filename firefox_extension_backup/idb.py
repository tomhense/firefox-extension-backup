#!/usr/bin/env python3
"""Decode Firefox IndexedDB records from an extracted uBlock backup to JSON."""

import argparse
from contextlib import closing
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys

try:
    from dfindexeddb.indexeddb import types
    from dfindexeddb.indexeddb.firefox import gecko
except ImportError as exc:
    raise ImportError('IndexedDB decoding requires dfindexeddb and python-snappy; see the README for installation.') from exc


def json_value(value, active=None):
    """Convert supported JavaScript values without silently changing types."""
    if active is None:
        active = set()
    if value is None or isinstance(value, (bool, str, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError('non-finite number cannot be represented as JSON')
        return value
    if isinstance(value, types.Null):
        return None
    if isinstance(value, types.Undefined):
        return {'$type': 'undefined'}
    if id(value) in active:
        raise ValueError('cyclic value cannot be represented as JSON')
    active.add(id(value))
    try:
        if isinstance(value, types.JSArray):
            if value.properties:
                raise ValueError('array has non-index properties')
            return [json_value(item, active) for item in value.values]
        if isinstance(value, list):
            return [json_value(item, active) for item in value]
        if isinstance(value, dict):
            if not all(isinstance(key, str) for key in value):
                raise ValueError('object has a non-string key')
            return {key: json_value(item, active) for key, item in value.items()}
    finally:
        active.remove(id(value))
    raise ValueError(f'unsupported JavaScript value type: {type(value).__name__}')


def serialized_value(database, data, file_ids):
    if isinstance(data, bytes):
        return data
    # In this profile, 2^32 indicates an out-of-line structured clone, and
    # .N points to its compressed data. Refuse unknown file reference layouts.
    if data == 1 << 32 and isinstance(file_ids, str) and re.fullmatch(r'\.[1-9][0-9]*', file_ids):
        return (database.with_suffix('.files') / file_ids[1:]).read_bytes()
    raise ValueError(f'unsupported out-of-line data reference: {data!r}, {file_ids!r}')


def iter_records(database):
    uri = database.resolve(strict=True).as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        row = conn.execute('SELECT name, origin FROM database').fetchone()
        if row is None:
            raise ValueError(f'no IndexedDB metadata in {database}')
        db_name, origin = row
        query = ('SELECT s.name, d.key, d.data, d.file_ids FROM object_data d '
                 'JOIN object_store s ON s.id = d.object_store_id ORDER BY s.id, d.key')
        for store, raw_key, raw_value, file_ids in conn.execute(query):
            item = {'database_file': database.name, 'database_name': db_name,
                    'origin': origin, 'object_store': store}
            try:
                item['key'] = json_value(gecko.IDBKey.FromBytes(raw_key).value)
                encoded = serialized_value(database, raw_value, file_ids)
                item['value'] = json_value(gecko.JSStructuredCloneDecoder.FromBytes(encoded))
                item['status'] = 'decoded'
            except Exception as exc:  # Keep decoding other records on unsupported data.
                item['status'] = 'error'
                item['key_hex'] = raw_key.hex() if isinstance(raw_key, bytes) else None
                item['file_ids'] = file_ids
                item['error'] = f'{type(exc).__name__}: {exc}'
            yield item


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path, help='extracted idb directory or IndexedDB .sqlite file')
    parser.add_argument('-o', '--output', type=Path, default=Path('ublock-decoded.json'), help='output JSON (must not exist)')
    args = parser.parse_args()
    try:
        source = args.input.resolve(strict=True)
        databases = sorted(source.glob('*.sqlite')) if source.is_dir() else [source]
        if not databases or any(not p.is_file() or p.suffix != '.sqlite' for p in databases):
            raise ValueError('no IndexedDB .sqlite files found')
        output = args.output.resolve()
        if output in databases:
            raise ValueError('output cannot be an input database')
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        decoded = failed = 0
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as out:
                out.write('{"format":"firefox-indexeddb-decoded-v1","records":[\n')
                first = True
                for database in databases:
                    for item in iter_records(database):
                        if not first:
                            out.write(',\n')
                        first = False
                        json.dump(item, out, ensure_ascii=True, allow_nan=False)
                        if item['status'] == 'decoded':
                            decoded += 1
                        else:
                            failed += 1
                out.write('\n]}\n')
        except BaseException:
            output.unlink(missing_ok=True)
            raise
        print(f'Wrote {output}: {decoded} decoded, {failed} failed')
        return 2 if failed else 0
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f'Decoding failed: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
