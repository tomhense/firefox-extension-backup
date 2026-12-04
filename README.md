# Firefox extension backup

Interactive CLI for backing up, restoring, and inspecting Firefox and LibreWolf extension data. Requires Python 3.9+ and a curses-capable terminal; on Windows, install `windows-curses`.

Run from this directory:

```sh
python3 -m firefox_extension_backup backup
python3 -m firefox_extension_backup restore backup.zip
python3 -m firefox_extension_backup decode backup.zip
```

Alternatively, install with `python3 -m pip install .` and use `firefox-extension-backup`. The older `python3 firefox_backup.py` entry point also works. Navigate with the arrow keys, select with Space, toggle all with `a`, continue with Enter, or cancel with `q`/Esc. The profile chooser finds Firefox and LibreWolf profiles or accepts a manual path. `backup` and `decode` support `-o`; existing output files are never overwritten.

## Backup

Close Firefox or LibreWolf before and during backup. The tool checks profile locks on POSIX when available, but cannot detect an active profile on every platform.

The ZIP includes extension metadata, XPIs, disabled states, and supported extension data: IndexedDB databases (including WALs and blobs), legacy data, and relevant shared settings and sync databases. Shared files may contain records for other extensions. Missing XPIs stop the backup; missing UUIDs are reported. Backups use owner-only permissions and may contain private data. They contain native Firefox files, not portable extension exports; data outside supported profile locations is omitted.

## Restore

**Use restore only with a clean, newly created Firefox profile. It may mangle profile data or overwrite existing extension data; its safety with profiles that already contain data is not guaranteed.**

Choose a profile, extensions to install, and which ones should receive backed-up data. Keep the browser closed. Packages are staged for Firefox's next start, with disabled states preserved. Firefox may reject an extension or require approval. The target must have `addonStartup.json.lz4`; if it does not, start and close Firefox once. Older backups need `userDisabled` metadata.

Restore writes extension-origin directories, legacy data, permissions, and supported localStorage and `storage.sync` rows. It does not restore shared extension settings/stores or legacy `storage-sync.sqlite`. Install-only extensions keep their existing data. The backed-up UUID is reused, and old target origin directories remain. Conflicts or unsupported SQLite schemas stop restore. Write errors trigger rollback, but interruption can leave a partial restore. Keep the original backup.

## Decode IndexedDB

Decoding needs optional [dfIndexedDB](https://github.com/google/dfindexeddb) and python-snappy. Install in a virtual environment:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/python -m pip install --no-deps dfindexeddb==20260210
.venv/bin/python -m pip install 'python-snappy>=0.7,<0.8'
```

The `--no-deps` step avoids dfIndexedDB's older pinned Snappy and Zstandard dependencies. Backup and restore do not need these optional packages. Decoding one database produces JSON; multiple databases produce a ZIP. Use `.json` or `.zip` for `-o` accordingly. Some JavaScript types are unsupported and some uBlock cache strings remain encoded; failed records include errors and return status 2. Decoded output may contain private data and uses owner-only permissions.

For example: `.venv/bin/python -m firefox_extension_backup decode backup.zip -o decoded.zip`.
