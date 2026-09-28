#!/bin/bash
# 双击启动：网关 + Cloudflare 隧道 + 回调自测
cd "$(dirname "$0")" || exit 1
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
PY=".venv/bin/python"
if [[ ! -x "$PY" ]]; then
  PY="python3"
fi
echo "========================================"
echo " AI微信客服 · 启动开发环境"
echo "========================================"
"$PY" scripts/dev_up.py
code=$?
echo ""
echo "按任意键关闭窗口…"
read -n 1 -s -r
exit "$code"
