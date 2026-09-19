#!/usr/bin/env python3
"""Consistent online SQLite backup, including committed WAL transactions."""
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import ROOT, settings

if __name__ == "__main__":
    target = ROOT / ".runtime/backups" / f"app-{datetime.now(timezone.utc):%Y%m%dT%H%M%S%fZ}.db"
    target.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(settings.db_path) as source, sqlite3.connect(target) as backup:
        source.backup(backup)
    target.chmod(0o600)
    print(target)
