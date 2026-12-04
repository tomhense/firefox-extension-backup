#!/usr/bin/env python3
"""Compatibility entry point; use python -m firefox_extension_backup."""
from firefox_extension_backup.backup import *  # noqa: F401,F403
from firefox_extension_backup.cli import main

if __name__ == '__main__':
    raise SystemExit(main())
