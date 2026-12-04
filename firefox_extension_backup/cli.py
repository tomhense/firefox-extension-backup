"""Command line entry point for the Firefox extension backup tool."""

import argparse
from datetime import datetime
from pathlib import Path
import sqlite3
import sys
import zipfile

from . import backup, decode, restore
from . import ui


def make_parser():
    parser = argparse.ArgumentParser(description='Back up and restore Firefox and LibreWolf extensions.')
    sub = parser.add_subparsers(dest='command', required=True)
    cmd = sub.add_parser('backup', help='choose a profile and back up its extensions')
    cmd.add_argument('-o', '--output', type=Path, help='output ZIP file')
    cmd = sub.add_parser('restore', help='restore selected extensions from a backup')
    cmd.add_argument('archive', type=Path, help='backup ZIP file')
    cmd = sub.add_parser('decode', help='decode selected extensions’ IndexedDB data from a backup')
    cmd.add_argument('archive', type=Path, help='backup ZIP file')
    cmd.add_argument('-o', '--output', type=Path, help='output JSON or ZIP file')
    return parser


def main(argv=None):
    args = make_parser().parse_args(argv)
    try:
        if args.command == 'decode':
            manifest = restore.read_backup(args.archive)
            selected = ui.choose_extensions(manifest['extensions'], 'Select extensions to decode')
            if selected is None:
                print('Cancelled.')
                return 0
            if not selected:
                print('Nothing selected.')
                return 0
            count = decode.count_databases(selected)
            suffix = '.json' if count == 1 else '.zip'
            timestamp = datetime.now().strftime('%Y%m%d-%H%M%S')
            output = args.output or Path(f'firefox-indexeddb-{timestamp}{suffix}')
            result = decode.decode_backup(args.archive, manifest, selected, output)
            print(f'Wrote {output}: {result.database_count} databases, '
                  f'{result.decoded_records} decoded records, {result.failed_records} errors')
            return 2 if result.failed_records else 0
        if args.command == 'restore':
            manifest = restore.read_backup(args.archive)
            profile = ui.choose_profile(backup.find_profiles())
            if profile is None:
                print('Cancelled.')
                return 0
            install = ui.choose_extensions(manifest['extensions'], 'Select extensions to install')
            if install is None:
                print('Cancelled.')
                return 0
            data = ui.choose_extensions(install, 'Select extensions whose data should be restored')
            if data is None or not ui.confirm_restore(profile, install, data):
                print('Cancelled.')
                return 0
            if not install:
                print('Nothing selected.')
                return 0
            restore.restore_backup(args.archive, manifest, profile, install, data)
            print('Restore prepared. Start Firefox or LibreWolf to register the extensions.')
            return 0
        profile = ui.choose_profile(backup.find_profiles())
        if profile is None:
            print('Cancelled.')
            return 0
        print('Firefox must be closed while the backup is created.')
        timestamp = datetime.now().strftime('%Y%m%d-%H%M%S')
        output = args.output or Path(f'firefox-extensions-{timestamp}.zip')
        count = backup.create_backup(profile, output)
        print(f'Wrote {output}: {count} extensions')
        return 0
    except (OSError, RuntimeError, ValueError, sqlite3.Error, zipfile.BadZipFile, backup.BackupError, EOFError, KeyboardInterrupt) as exc:
        print(f'{args.command.capitalize()} failed: {exc or "cancelled"}', file=sys.stderr)
        return 1
