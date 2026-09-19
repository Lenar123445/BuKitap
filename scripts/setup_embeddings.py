#!/usr/bin/env python3
"""Explicit download; inference itself never downloads embedding weights."""
from pathlib import Path

from huggingface_hub import snapshot_download

ROOT = Path(__file__).resolve().parents[1]
REVISION = "836121a0533e5664b21c7aacc5d22951f2b8b25b"

if __name__ == "__main__":
    print(snapshot_download("sentence-transformers/LaBSE", revision=REVISION,
        local_dir=ROOT / ".runtime/models/LaBSE", allow_patterns=["*.json", "*.txt", "*.safetensors"],
        ignore_patterns=["onnx/*", "openvino/*"], max_workers=2))
