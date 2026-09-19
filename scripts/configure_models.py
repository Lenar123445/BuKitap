#!/usr/bin/env python3
"""Create two lightweight aliases over the same downloaded Qwen weights."""
import argparse
import json
from pathlib import Path
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
BASE = "qwen3.5:4b"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gpu-layers", type=int, default=16)
    parser.add_argument("--pull", action="store_true", help="Download the base weights first")
    args = parser.parse_args()

    def post(endpoint, payload):
        request = urllib.request.Request("http://127.0.0.1:11434/api/" + endpoint,
            data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=1800) as response:
            result = json.load(response)
        if result.get("error"):
            raise RuntimeError(result["error"])
        return result

    if args.pull:
        print(f"Downloading {BASE} (about 3.4 GB)...", flush=True)
        post("pull", {"model": BASE, "stream": False})
    for role, source in (("reader", "reader"), ("dev", "development")):
        system = (ROOT / "prompts" / f"{source}-system.txt").read_text().strip()
        parameters = {"num_ctx": 4096, "num_thread": 8, "num_gpu": args.gpu_layers,
                      "num_batch": 128, "num_predict": 1024, "temperature": .2,
                      "top_p": .9, "top_k": 20, "repeat_penalty": 1.05}
        name = f"kitapbu-{role}"
        post("create", {"model": name, "from": BASE, "system": system,
                        "parameters": parameters, "stream": False})
        print(f"Created {name}: {args.gpu_layers} GPU layers, 4096 context, 8 CPU threads")


if __name__ == "__main__":
    main()
