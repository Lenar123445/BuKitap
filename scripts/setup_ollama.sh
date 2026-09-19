#!/usr/bin/env bash
# Manual, pinned installation; no remote install script is executed.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
version=0.34.2
checksum=e155b83589986d2c581fdbf1381ea3ebdb16549883679cd5a0627f7cdc05b12b
archive=".runtime/downloads/ollama-${version}-linux-amd64.tar.zst"
[[ $(uname -m) == x86_64 ]] || { echo 'This installer targets Linux x86_64.' >&2; exit 1; }
command -v zstd >/dev/null || { echo 'Install zstd first: sudo apt install zstd' >&2; exit 1; }
mkdir -p .runtime/downloads .runtime/ollama
if [[ ! -f "$archive" ]]; then
  curl --fail --location --retry 3 --output "$archive" "https://github.com/ollama/ollama/releases/download/v${version}/ollama-linux-amd64.tar.zst"
fi
printf '%s  %s\n' "$checksum" "$archive" | sha256sum --check --status
tar --zstd -xf "$archive" -C .runtime/ollama
printf 'Installed Ollama %s in %s/.runtime/ollama\n' "$version" "$PWD"
printf 'Service configuration: deploy/ollama.service (adjust paths/user on a different machine).\n'
