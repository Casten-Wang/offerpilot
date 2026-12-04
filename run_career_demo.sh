#!/bin/sh
# macOS / Linux 完整启动脚本：启动工作台（8766）+ 双本机引擎（18747 / 18748）。
# 首次使用可执行：sh run_career_demo.sh --install（自动创建 .venv 并安装全部依赖）。
# 其余参数（如 --knowledge-only）会安全透传给 tools/run_career_demo.py。
set -eu
cd "$(dirname "$0")"

INSTALL=0
for arg in "$@"; do
  if [ "$arg" = "--install" ]; then
    INSTALL=1
  fi
done

if [ "$INSTALL" -eq 1 ] || [ ! -x .venv/bin/python ]; then
  if [ ! -x .venv/bin/python ]; then
    if [ "$INSTALL" -ne 1 ]; then
      echo "未找到 .venv/bin/python；首次使用请先运行：" >&2
      echo "  sh run_career_demo.sh --install" >&2
      echo "或按 README 手动创建虚拟环境并安装依赖。" >&2
      exit 1
    fi
    echo "[OfferPilot] 正在创建虚拟环境 .venv ..."
    python3 -m venv .venv
  fi
  echo "[OfferPilot] 正在安装工作台与引擎依赖 ..."
  .venv/bin/python -m pip install --upgrade pip
  .venv/bin/python -m pip install -r requirements-offerpilot.txt -r interview_agent/requirements.lock.txt
fi

if ! command -v node >/dev/null 2>&1; then
  echo "[提示] 未检测到 Node.js。工作台与 AI 对话可正常使用，但采集/发招呼语需要 Node.js >= 22。" >&2
else
  NODE_MAJOR=$(node -v 2>/dev/null | sed 's/^v//' | cut -d. -f1)
  if [ -n "$NODE_MAJOR" ] && [ "$NODE_MAJOR" -lt 22 ] 2>/dev/null; then
    echo "[提示] 当前 Node.js 版本低于 22（$(node -v)），采集/发招呼语需要 Node.js >= 22。" >&2
  fi
fi

# 过滤掉 --install，保留其余参数的原始引号边界
first=1
for arg in "$@"; do
  if [ "$first" -eq 1 ]; then
    set --
    first=0
  fi
  if [ "$arg" != "--install" ]; then
    set -- "$@" "$arg"
  fi
done
if [ "$first" -eq 1 ]; then
  set --
fi

export NO_PROXY=127.0.0.1,localhost
exec .venv/bin/python -X utf8 -B tools/run_career_demo.py --engine-root . "$@"
