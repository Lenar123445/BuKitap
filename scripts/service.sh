#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
action="${1:-status}"
wait_health() {
  for ((attempt=0; attempt<60; attempt++)); do
    if curl --fail --silent --max-time 1 http://127.0.0.1:8000/health; then
      printf '\nKITAPBU: http://127.0.0.1:8000\n'
      return 0
    fi
    sleep 0.5
  done
  journalctl -u kitapbu.service -n 25 --no-pager
  return 1
}
case "$action" in
  start|restart)
    sudo -n /usr/bin/systemctl start ollama.service
    sudo -n /usr/bin/systemctl "$action" kitapbu.service
    wait_health ;;
  stop) sudo -n /usr/bin/systemctl stop kitapbu.service ;;
  ai-start) sudo -n /usr/bin/systemctl start ollama.service ;;
  ai-stop) sudo -n /usr/bin/systemctl stop ollama.service ;;
  ai-restart) sudo -n /usr/bin/systemctl restart ollama.service ;;
  status) systemctl status kitapbu.service ollama.service ssh.service --no-pager ;;
  health) curl --fail --silent --show-error http://127.0.0.1:8000/api/status; printf '\n' ;;
  logs) journalctl -u kitapbu.service -n 80 -f ;;
  logs-ai) journalctl -u ollama.service -n 80 -f ;;
  *) printf 'Unknown action: %s\n' "$action" >&2; exit 2 ;;
esac
