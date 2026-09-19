#!/usr/bin/env python3
"""Measure real Tatar generation, sequentially, without changing app settings."""
import argparse
import json
from pathlib import Path
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="qwen3.5:4b")
    parser.add_argument("--gpu-layers", nargs="+", type=int, default=[0, 12, 16, 20])
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--output", type=Path, default=ROOT / "artifacts/ollama-benchmark.json")
    args = parser.parse_args()
    results = []
    for layers in args.gpu_layers:
        for attempt in range(args.repeats):
            body = {"model": args.model, "think": False, "stream": False, "keep_alive": "30m",
                "messages": [{"role": "system", "content": (ROOT / "prompts/simplify-system.txt").read_text()},
                             {"role": "user", "content": "Forbidden lemmas: гаять\nAllowed substitutions: гаять -> бик\nSource: Бу гаять зур китап. Әминә аны китапханәдән алды."}],
                "options": {"num_ctx": 4096, "num_gpu": layers, "num_thread": 8, "num_batch": 128,
                            "num_predict": 128, "temperature": 0, "seed": 42}}
            start = time.perf_counter()
            try:
                request = urllib.request.Request("http://127.0.0.1:11434/api/chat", data=json.dumps(body).encode(),
                                                 headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(request, timeout=180) as response:
                    result = json.load(response)
                row = {"gpu_layers_requested": layers, "attempt": attempt,
                       "wall_seconds": round(time.perf_counter() - start, 3),
                       "tokens_per_second": round(result["eval_count"] / max(result["eval_duration"] / 1e9, .001), 2),
                       **{key: result.get(key) for key in ("load_duration", "prompt_eval_count", "prompt_eval_duration",
                                                          "eval_count", "done_reason", "message")}}
            except Exception as error:
                row = {"gpu_layers_requested": layers, "attempt": attempt, "error": str(error)}
            results.append(row)
            print(json.dumps(row, ensure_ascii=False), flush=True)
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
