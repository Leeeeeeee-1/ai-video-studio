#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"
if [ ! -d .venv ]; then
  echo "首次运行：创建虚拟环境并安装依赖…"
  uv venv --python 3.12 .venv 2>/dev/null || python3 -m venv .venv
  uv pip install --python .venv/bin/python -r requirements.txt 2>/dev/null || .venv/bin/pip install -r requirements.txt
fi
exec .venv/bin/python run.py "$@"
