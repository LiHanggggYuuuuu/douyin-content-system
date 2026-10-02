#!/usr/bin/env bash
# 一键启动：后端(FastAPI :8000) + 前端(Vite :5173) + 抖音下载工具(:8001, 链接导入fallback)
#
# 用法:
#   bash start.sh          启动全部服务
#   bash start.sh check    只做依赖自检并打印修复路径（不启动任何服务）
#
# ENV-01 修复：旧版本把 Node 路径写死成 .../node/versions/22.22.2/node.exe，
# 而本机实际目录是 22.22.2-3，导致前端静默启动失败。以下一律改为探测式。
set -e
cd "$(dirname "$0")"

# ---------------------------------------------------------------- 运行时探测
pick_python() {
  local cands=(
    "${PYTHON_BIN:-}"
    "C:/Users/Administrator/.workbuddy/binaries/python/envs/default/Scripts/python.exe"
    "C:/Program Files/Python314/python.exe"
    "C:/Program Files/Python313/python.exe"
  )
  local c
  for c in "${cands[@]}"; do
    [ -n "$c" ] && [ -x "$c" ] && { printf '%s' "$c"; return 0; }
  done
  command -v python 2>/dev/null || command -v python3 2>/dev/null
}

pick_node() {
  if [ -n "${NODE_BIN:-}" ] && [ -x "${NODE_BIN}" ]; then
    printf '%s' "$NODE_BIN"; return 0
  fi
  local root="${WORKBUDDY_NODE_ROOT:-$HOME/.workbuddy/binaries/node/versions}"
  if [ -d "$root" ]; then
    # 版本目录按版本号排序取最高（兼容 22.22.2 与 22.22.2-3 这类后缀）
    local v found=""
    for v in $(ls -1 "$root" 2>/dev/null | sort -V); do
      [ -x "$root/$v/node.exe" ] && found="$root/$v/node.exe"
      [ -x "$root/$v/bin/node" ] && found="$root/$v/bin/node"
    done
    [ -n "$found" ] && { printf '%s' "$found"; return 0; }
  fi
  command -v node 2>/dev/null
}

pick_agent_browser() {
  if [ -n "${AGENT_BROWSER_JS:-}" ] && [ -f "${AGENT_BROWSER_JS}" ]; then
    printf '%s' "$AGENT_BROWSER_JS"; return 0
  fi
  local root="${WORKBUDDY_NODE_ROOT:-$HOME/.workbuddy/binaries/node/versions}"
  local found
  found=$(ls -1d "$root"/*/node_modules/agent-browser/bin/agent-browser.js 2>/dev/null | tail -1)
  [ -n "$found" ] && printf '%s' "$found"
}

PY=$(pick_python || true)
NODE=$(pick_node || true)
ABJS=$(pick_agent_browser || true)

# ---------------------------------------------------------------- 依赖自检
missing=0
report() {  # name ok detail fix required
  if [ "$2" = "1" ]; then
    printf '  [OK]   %-16s %s\n' "$1" "$3"
  elif [ "${5:-1}" = "1" ]; then
    printf '  [MISS] %-16s %s\n         -> %s\n' "$1" "$3" "$4"
    missing=$((missing + 1))
  else
    printf '  [WARN] %-16s %s\n         -> %s\n' "$1" "$3" "$4"
  fi
}

check_deps() {
  echo "依赖自检："
  if [ -n "$PY" ]; then report python 1 "$PY" ""
  else report python 0 "未找到" "设置 PYTHON_BIN 指向 python.exe"; fi

  if [ -n "$NODE" ]; then report node 1 "$NODE" ""
  else report node 0 "未找到" "设置 NODE_BIN，或确认 WORKBUDDY_NODE_ROOT 下有版本目录"; fi

  # agent-browser 只影响"粘贴链接自动解析"后备通道，缺失不阻断核心服务
  if [ -n "$ABJS" ]; then report agent_browser 1 "$ABJS" "" 0
  else report agent_browser 0 "未找到" "npm install -g agent-browser && agent-browser install（约 500MB）" 0; fi

  if [ -f "tools/ffmpeg/ffmpeg.exe" ] || command -v ffmpeg >/dev/null 2>&1; then
    report ffmpeg 1 "可用" ""
  else report ffmpeg 0 "未找到" "设置 FFMPEG_BIN，或把 ffmpeg.exe 放进 tools/ffmpeg/"; fi

  if [ -f "tools/ffmpeg/ffprobe.exe" ] || command -v ffprobe >/dev/null 2>&1; then
    report ffprobe 1 "可用" ""
  else report ffprobe 0 "未找到" "设置 FFPROBE_BIN，或把 ffprobe.exe 放进 tools/ffmpeg/"; fi

  if [ -d "frontend/node_modules" ]; then
    report frontend 1 "node_modules 已安装" ""
  else report frontend 0 "缺少 frontend/node_modules" "cd frontend && npm install"; fi
}

if [ "${1:-}" = "check" ]; then
  check_deps
  if [ "$missing" -gt 0 ]; then
    echo "存在 $missing 项必需依赖缺失，已列出修复路径。"
    exit 1
  fi
  echo "依赖自检通过。"
  exit 0
fi

echo "依赖解析结果："
echo "  python = ${PY:-<未找到>}"
echo "  node   = ${NODE:-<未找到>}"
echo "  agent-browser = ${ABJS:-<未找到>}"
echo

if [ -z "$PY" ] || [ -z "$NODE" ]; then
  echo "❌ 必需依赖缺失，启动中止。运行 'bash start.sh check' 查看修复路径。"
  exit 1
fi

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
