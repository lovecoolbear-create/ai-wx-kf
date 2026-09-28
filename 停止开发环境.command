#!/bin/bash
# 双击停止：网关 + Cloudflare 临时隧道
cd "$(dirname "$0")" || exit 1
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
PY=".venv/bin/python"
if [[ ! -x "$PY" ]]; then
  PY="python3"
fi
"$PY" scripts/dev_down.py
echo ""
echo "按任意键关闭窗口…"
read -n 1 -s -r
