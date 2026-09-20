#!/usr/bin/env python3
"""Install the matching Qwen 3.5 tokenizer without downloading model weights."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REVISION = "851bf6e806efd8d0a36b00ddf55e13ccb7b8cd0a"


def main():
    from huggingface_hub import hf_hub_download
    from tokenizers import Tokenizer
    directory = ROOT / ".runtime/models/qwen3.5-tokenizer"
    path = hf_hub_download("Qwen/Qwen3.5-4B", "tokenizer.json", revision=REVISION, local_dir=directory)
    Tokenizer.from_file(path)
    (directory / "revision.txt").write_text(REVISION + "\n")
    print(f"OLLAMA_TOKENIZER_PATH={path}")
    print("Set this path in .env for Qwen 3.5 models, then make restart. No downloads happen on reading requests.")


if __name__ == "__main__":
    main()
