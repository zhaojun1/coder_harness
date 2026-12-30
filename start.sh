#!/usr/bin/env bash
# 前后端服务管理脚本：start（默认）/ stop / restart / status / logs / help。
# 服务以后台独立进程组常驻，PID 存 data/logs/*.pid，日志存 data/logs/*.log。
set -euo pipefail
cd "$(dirname "$0")"

PORT="${WCA_SERVER_PORT:-8000}"
FRONTEND_PORT=5173
LOG_DIR=data/logs
BACKEND_PID_FILE="$LOG_DIR/backend.pid"
FRONTEND_PID_FILE="$LOG_DIR/frontend.pid"
BACKEND_LOG="$LOG_DIR/backend.log"
FRONTEND_LOG="$LOG_DIR/frontend.log"

usage() {
  cat <<'EOF'
用法: ./start.sh [命令]
  start     启动前后端（默认；已运行则跳过，首次自动装依赖）
  stop      停止前后端
  restart   重启前后端
  status    查看前后端运行状态与后端健康
  logs      实时查看日志（可选 backend / frontend）
  help      显示本帮助
EOF
}

need() {
  command -v "$1" >/dev/null 2>&1 || { echo "缺少 $1，请先安装（版本见 README.md）" >&2; exit 1; }
}

# PID 文件可能残留旧进程号；只在确为活进程时才认定服务在运行
pid_of() {
  local pid
  [ -f "$1" ] || return 1
  pid=$(cat "$1" 2>/dev/null || true)
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  [ "$pid" -ne 1 ] && [ "$pid" -ne "$$" ] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  printf '%s' "$pid"
}

running() { pid_of "$1" >/dev/null; }

launch_service() {
  local name=$1 pid_file=$2 log_file=$3 dir=$4 pid
  shift 4
  rm -f "$pid_file"
  # setsid 独立进程组，stop 时整组回收；子进程自己写 PID，避免 setsid fork 导致拿错 PID
  setsid bash -c 'echo $$ > "$1"; cd "$2"; shift 2; exec "$@"' _ "$pid_file" "$dir" "$@" \
    >"$log_file" 2>&1 </dev/null &
  for _ in $(seq 1 20); do
    if pid=$(pid_of "$pid_file"); then
      echo "${name} 已启动 (PID ${pid})"
      return 0
    fi
    sleep 0.1
  done
  echo "${name} 启动失败，日志见 ${log_file}：" >&2
  tail -20 "$log_file" >&2 || true
  return 1
}

stop_service() {
  local name=$1 pid_file=$2 pid
  if ! pid=$(pid_of "$pid_file"); then
    rm -f "$pid_file"
    echo "${name}：未运行"
    return 0
  fi
  echo "停止 ${name} (PID ${pid})..."
  kill -TERM "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true
  for _ in $(seq 1 10); do
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.5
  done
  if kill -0 "$pid" 2>/dev/null; then
    kill -KILL "-$pid" 2>/dev/null || kill -KILL "$pid" 2>/dev/null || true
  fi
  rm -f "$pid_file"
}

start_all() {
  need uv
  need pnpm
  need python3
  need node
  need curl
  need setsid

  if [ ! -d backend/.venv ] || [ ! -d frontend/node_modules ]; then
    echo "== 首次启动，安装依赖 =="
    ./setup.sh
  fi

  mkdir -p "$LOG_DIR"
  # 仓库根的 config.toml 是本地配置（gitignore）；未显式指定就带上，避免模型配置丢失
  if [ -f config.toml ] && [ -z "${WCA_CONFIG:-}" ]; then
    export WCA_CONFIG="$PWD/config.toml"
  fi

  if running "$BACKEND_PID_FILE"; then
    echo "后端已在运行 (PID $(pid_of "$BACKEND_PID_FILE"))"
  else
    launch_service backend "$BACKEND_PID_FILE" "$BACKEND_LOG" backend \
      uv run --frozen python -m app.server || return 1
  fi

  if running "$FRONTEND_PID_FILE"; then
    echo "前端已在运行 (PID $(pid_of "$FRONTEND_PID_FILE"))"
  else
    if ! launch_service frontend "$FRONTEND_PID_FILE" "$FRONTEND_LOG" frontend \
      ./node_modules/.bin/vite --host 0.0.0.0; then
      stop_service backend "$BACKEND_PID_FILE"
      return 1
    fi
  fi

  for _ in $(seq 1 30); do
    if curl -fsS "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
      echo "后端已就绪：http://127.0.0.1:${PORT}"
      echo "前端已启动：http://127.0.0.1:${FRONTEND_PORT}（远程访问用服务器 IP:${FRONTEND_PORT}）"
      echo "日志：${LOG_DIR}/{backend,frontend}.log；./start.sh status 查看状态，./start.sh stop 停止"
      return 0
    fi
    running "$BACKEND_PID_FILE" || break
    sleep 1
  done

  echo "后端未就绪，日志见 ${BACKEND_LOG}：" >&2
  tail -20 "$BACKEND_LOG" >&2 || true
  stop_all
  return 1
}

stop_all() {
  stop_service frontend "$FRONTEND_PID_FILE"
  stop_service backend "$BACKEND_PID_FILE"
}

status_all() {
  local rc=0 name file pid
  for entry in "backend:$BACKEND_PID_FILE" "frontend:$FRONTEND_PID_FILE"; do
    name="${entry%%:*}"
    file="${entry#*:}"
    if pid=$(pid_of "$file"); then
      echo "${name}: 运行中 (PID ${pid})"
    else
      echo "${name}: 未运行"
      rc=1
    fi
  done
  if running "$BACKEND_PID_FILE" && curl -fsS "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
    echo "后端健康检查: 正常 (http://127.0.0.1:${PORT})"
  else
    echo "后端健康检查: 异常"
    rc=1
  fi
  return "$rc"
}

restart_all() {
  stop_all
  start_all
}

show_logs() {
  mkdir -p "$LOG_DIR"
  case "${1:-}" in
    ""|all) exec tail -n 100 -f "$BACKEND_LOG" "$FRONTEND_LOG" ;;
    backend) exec tail -n 100 -f "$BACKEND_LOG" ;;
    frontend) exec tail -n 100 -f "$FRONTEND_LOG" ;;
    *) echo "未知服务: $1（可用 backend / frontend）" >&2; exit 2 ;;
  esac
}

case "${1:-start}" in
  start) start_all ;;
  stop) stop_all ;;
  restart) restart_all ;;
  status) status_all ;;
  logs) shift; show_logs "${1:-}" ;;
  -h|--help|help) usage ;;
  *) echo "未知命令: $1" >&2; usage >&2; exit 2 ;;
esac
