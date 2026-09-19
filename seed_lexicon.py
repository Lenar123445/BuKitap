#!/usr/bin/env python3
"""Compatibility entry point; implementation lives under scripts/."""
from pathlib import Path
import runpy

if __name__ == "__main__":
    runpy.run_path(str(Path(__file__).resolve().parent / "scripts" / 'seed_lexicon.py'), run_name="__main__")
