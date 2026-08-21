#!/usr/bin/env bash
# 一键启动：后端(FastAPI :8000) + 前端(Vite :5173)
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

trap "kill $BACK_PID $FRONT_PID 2>/dev/null" EXIT
wait
