# Firefox extension backup

An interactive CLI for backing up, restoring and inspecting Firefox and LibreWolf extension data. Python 3.9 or newer and a terminal with curses support are required. On Windows, install `windows-curses`.

Run directly from this directory:

```sh
python3 -m firefox_extension_backup backup
python3 -m firefox_extension_backup restore backup.zip
python3 -m firefox_extension_backup decode backup.zip
```

Or install the package with `python3 -m pip install .`, then use `firefox-extension-backup` in place of `python3 -m firefox_extension_backup`. The earlier `python3 firefox_backup.py` entry point remains available.

Use the arrow keys to navigate, Space to select, `a` to toggle all, Enter to continue, and `q` or Esc to cancel. The profile chooser finds Firefox and LibreWolf profiles, including `~/.librewolf` on Linux; it also offers manual path entry. `backup` and `decode` accept `-o` to choose an output filename. Existing output files are never overwritten.

## Backup

Close Firefox or LibreWolf before starting, and keep it closed throughout. On POSIX systems the tool checks the profile lock when available; that check cannot guarantee a profile is inactive on every platform.

The ZIP contains non-built-in extension metadata, each extension's XPI, its user-disabled state, and its extension-origin and legacy data. It includes IndexedDB databases, WALs and external blobs, plus Firefox's shared extension settings, stores and sync databases when present. Shared files can include records for other extensions, including built-ins. Legacy shared localStorage databases are filtered to the backed-up extension origins. A missing XPI causes the backup to fail; a missing extension UUID is reported in the manifest and on screen.

Backups are created with owner-only file permissions and may contain private extension data. These are native Firefox files, not a portable extension export; data stored outside the supported profile locations is not included.

## Restore

Use the restore mechanism only with a clean, newly created Firefox profile. It may mangle profile data or overwrite existing extension data, and its safety with profiles that already contain data is not guaranteed.

Choose a profile, the extensions to install, and then which of those extensions should receive their backed-up data. Confirm the final summary to proceed. The browser must remain closed throughout.

Packages are staged for Firefox to install on its next start, preserving each extension's user-disabled state. Firefox still enforces signatures, compatibility and blocklists, and may reject an extension or require approval. Older backups are supported if their metadata contains `userDisabled`. The target must have `addonStartup.json.lz4`; if missing, start and close Firefox once first.

Selected data restores extension-origin directories, legacy extension data, permissions, legacy localStorage rows and current `storage.sync` rows when present. Shared extension-settings and extension-store files and the legacy `storage-sync.sqlite` database are not restored. Data for extensions selected only for installation is left alone. Restoring data reuses the backed-up UUID; a previous target UUID's origin directories remain on disk. Conflicts and unsupported SQLite schemas cause restore to fail. Ordinary write errors trigger rollback; a sudden system interruption can leave a partially restored profile. Keep the original backup.

## Decode IndexedDB

Decoding requires the optional [dfIndexedDB](https://github.com/google/dfindexeddb) Firefox parser and python-snappy. For example, install them into a virtual environment:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/python -m pip install --no-deps dfindexeddb==20260210
.venv/bin/python -m pip install 'python-snappy>=0.7,<0.8'
.venv/bin/python -m firefox_extension_backup decode backup.zip -o decoded.zip
```

The `--no-deps` step avoids dfIndexedDB's older pinned Snappy and Zstandard dependencies; the Firefox decoder uses the newer Snappy package. The package manager may report this version mismatch. Backup and restore do not need these optional dependencies.

Select extensions from the backup. One IndexedDB database produces a JSON file; multiple databases produce a ZIP containing one JSON file per database and origin. When specifying `-o`, use `.json` for one database or `.zip` for multiple databases. Selecting an extension with no IndexedDB database reports an error. Firefox's structured clones and external blobs are decoded, but some JavaScript types are unsupported and some uBlock cache strings retain uBlock's own encoding. Failed records are included with error details and cause exit status 2. Decoded output can contain private data and is created with owner-only permissions.

For tests, run `python3 -m unittest discover -s tests -v`.
