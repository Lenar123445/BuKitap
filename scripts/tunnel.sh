#!/usr/bin/env bash
set -euo pipefail
: "${REMOTE_HOST:?укажите REMOTE_HOST=user@host}"
: "${REMOTE_PORT:=8080}"
: "${LOCAL_PORT:=8080}"
if command -v autossh >/dev/null; then
  tunnel=(autossh -M 0)
else
  tunnel=(ssh)
fi
exec "${tunnel[@]}" -N \
  -o ServerAliveInterval=15 \
  -o ServerAliveCountMax=3 \
  -o ExitOnForwardFailure=yes \
  -o StrictHostKeyChecking=accept-new \
  -L "127.0.0.1:${LOCAL_PORT}:127.0.0.1:${REMOTE_PORT}" \
  "${REMOTE_HOST}"
