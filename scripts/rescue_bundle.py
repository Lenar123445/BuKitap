#!/usr/bin/env python3
"""Pack source, an online SQLite backup, and local OCR/morphology for a spare laptop."""
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.config import settings


def main():
    target = ROOT / ".runtime/backups/kitapbu-rescue.tar.gz"
    target.parent.mkdir(parents=True, exist_ok=True)
    sources = ["app", "fixtures", "prompts", "scripts", "deploy", "docs", "data/seeds",
               "schema.sql", "morph_rules.tsv", "seed_lexicon.py", "seed_morph_rules.py",
               "README.md", "SPEC.md", "Makefile", ".env.example", ".gitignore",
               "data/tessdata", ".runtime/apertium", ".runtime/root"]
    sources += [path.name for path in ROOT.glob("requirements*.txt")]
    def clean(member):
        if "__pycache__" in Path(member.name).parts or member.name.endswith((".pyc", ".pyo")):
            return None
        return member
    with tempfile.TemporaryDirectory(prefix="kitapbu-rescue-") as temporary:
        backup = Path(temporary) / "app.db"
        with sqlite3.connect(settings.db_path) as source, sqlite3.connect(backup) as destination:
            source.backup(destination)
            if destination.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RuntimeError("Backup integrity check failed")
        backup.chmod(0o600)
        pending = target.with_suffix(".part")
        with open(pending, "wb", opener=lambda p, flags: os.open(p, flags, 0o600)) as output:
            with tarfile.open(fileobj=output, mode="w:gz", compresslevel=5) as archive:
                for relative in sources:
                    path = ROOT / relative
                    if path.exists():
                        archive.add(path, arcname=f"KITAPBU/{relative}", filter=clean)
                archive.add(backup, arcname="KITAPBU/data/app.db")
                for name in ("schema.sql", "morph_rules.tsv"):
                    archive.add(ROOT / name, arcname=f"KITAPBU/data/{name}")
                info = json.dumps({"created_utc": datetime.now(timezone.utc).isoformat(),
                    "mode": "offline demo; dependencies must be installed on the laptop first",
                    "native_runtime": "Ubuntu 24.04 / WSL2 x86_64",
                    "excluded": [".env", "session signing secret", "SSH keys", ".venv", "Ollama", "LLM and LaBSE weights"]}, indent=2).encode()
                entry = tarfile.TarInfo("KITAPBU/RESCUE.json")
                entry.size = len(info)
                archive.addfile(entry, io.BytesIO(info))
        pending.replace(target)
    target.chmod(0o600)
    with target.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    target.with_name(target.name + ".sha256").write_text(f"{digest}  {target.name}\n")
    print(f"{target}\n{target.stat().st_size / 1024 / 1024:.1f} MiB; SHA-256 {digest}")


if __name__ == "__main__":
    main()
