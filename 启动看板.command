#!/usr/bin/env bash
set -euo pipefail

export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

DIR="$(cd "$(dirname "$0")" && pwd)"
PORT="${RADAR_PORT:-8765}"
URL="http://127.0.0.1:${PORT}"

if lsof -iTCP:"${PORT}" -sTCP:LISTEN -t >/dev/null 2>&1; then
  echo "Radar 看板已在运行，正在打开浏览器：${URL}"
  open "${URL}"
  exit 0
fi

cd "${DIR}"
echo "正在启动 Radar 看板（关闭此窗口或按 Ctrl+C 即可停止）..."
exec python3 "${DIR}/server.py" --port "${PORT}" --open
