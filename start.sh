#!/usr/bin/env bash
# 一键启动：后端(FastAPI :8000) + 前端(Vite :5173) + 抖音下载工具(:8001, 链接导入fallback)
# 用法: bash start.sh   然后浏览器打开 http://127.0.0.1:5173
set -e
cd "$(dirname "$0")"

PY="C:/Users/Administrator/.workbuddy/binaries/python/envs/default/Scripts/python.exe"
NODE="C:/Users/Administrator/.workbuddy/binaries/node/versions/22.22.2/node.exe"

echo "🚀 启动后端 (http://127.0.0.1:8000) ..."
(cd backend && "$PY" run.py) &
BACK_PID=$!

echo "🚀 启动前端 (http://127.0.0.1:5173) ..."
(cd frontend && "$NODE" node_modules/vite/bin/vite.js --port 5173 --host 127.0.0.1) &
FRONT_PID=$!

# 抖音下载工具（douyin-downloader REST 模式，链接导入兜底；已在运行则跳过）
DD="tools/douyin-downloader"
DL_PID=""
if [ -f "$DD/.venv/Scripts/python.exe" ]; then
  if curl -s -m 2 http://127.0.0.1:8001/api/v1/health >/dev/null 2>&1; then
    echo "✅ 抖音下载工具已在运行 (http://127.0.0.1:8001)"
  else
    echo "🚀 启动抖音下载工具 (http://127.0.0.1:8001) ..."
    (cd "$DD" && ./.venv/Scripts/python.exe -m cli.main --serve --serve-host 127.0.0.1 --serve-port 8001 --config config.yml > serve.log 2>&1) &
    DL_PID=$!
  fi
else
  echo "⚠️ 抖音下载工具未安装（tools/douyin-downloader 缺失），链接导入将无兜底"
fi

trap "kill $BACK_PID $FRONT_PID $DL_PID 2>/dev/null" EXIT
wait
