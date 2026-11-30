#!/usr/bin/env bash
# 一键启动脚本：自动寻找装有依赖的 Python -> 前台运行
# 用法：./run.sh   （Ctrl+C 退出）
set -euo pipefail

cd "$(dirname "$0")"

if [ ! -f .env ]; then
  echo "[错误] 未找到 .env，请先执行：cp .env.example .env 并填写飞书与模型凭证"
  exit 1
fi

# 优先用 .venv（若存在且可用），否则寻找系统里装有依赖的 python3
CHOSEN=""
if [ -x ".venv/bin/python" ] && .venv/bin/python -c "import lark_oapi, openai" >/dev/null 2>&1; then
  CHOSEN=".venv/bin/python"
else
  for PY in "$(command -v python3 || true)" "/Users/qinyzh/.workbuddy/binaries/python/versions/3.13.12/bin/python3"; do
    [ -n "$PY" ] && [ -x "$PY" ] || continue
    if "$PY" -c "import lark_oapi, openai, dotenv, yaml, requests" >/dev/null 2>&1; then
      CHOSEN="$PY"
      break
    fi
  done
fi

if [ -z "$CHOSEN" ]; then
  echo "[错误] 找不到装有依赖的 Python。请先安装依赖："
  echo "  python3 -m pip install -r requirements.txt"
  exit 1
fi

echo "==> 启动机器人（长连接，Ctrl+C 退出）  解释器: $CHOSEN"
exec "$CHOSEN" main.py
