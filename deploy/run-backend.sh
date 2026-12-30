#!/usr/bin/env bash
# 一条命令起后端服务（F-49）：8000 直连，起完打印 /api/health。
# 工作区按宿主原路径挂载：后端经 docker socket 起沙箱容器时，用的是宿主路径。
# 工作区与数据目录必须对 UID 1000 可写（沙箱容器与后端容器都以 UID 1000 运行）。
set -euo pipefail

WORKSPACE_ROOT="${WCA_WORKSPACE_ROOT:-$(pwd)}"
DATA_DIR="${WCA_DATA_DIR:-$(pwd)/data}"
PORT="${WCA_SERVER_PORT:-8000}"
IMAGE="${WCA_BACKEND_IMAGE:-wca-backend:latest}"
NAME="${WCA_BACKEND_NAME:-wca-backend}"

mkdir -p "$DATA_DIR"
# 递归授权：容器以 UID 1000 运行，宿主机上以 root 跑过服务会留下 root 属主的日志目录
chown -R 1000:1000 "$DATA_DIR" 2>/dev/null || true

# 镜像里没有 config.toml（构建期已排除），模型配置只能走环境变量；未设置就不传
ENV_ARGS=(
  -e WCA_SERVER_PORT=8000
  -e WCA_LOG_DIR=/data/logs
  -e "WCA_WORKSPACE_ALLOWED_ROOTS=[\"${WORKSPACE_ROOT}\"]"
)
if [ -n "${WCA_PROVIDER_BASE_URL:-}" ]; then
  ENV_ARGS+=(-e "WCA_PROVIDER_BASE_URL=${WCA_PROVIDER_BASE_URL}")
fi
if [ -n "${WCA_PROVIDER_MODEL:-}" ]; then
  ENV_ARGS+=(-e "WCA_PROVIDER_MODEL=${WCA_PROVIDER_MODEL}")
fi
if [ -n "${WCA_PROVIDER_API_KEY:-}" ]; then
  ENV_ARGS+=(-e "WCA_PROVIDER_API_KEY=${WCA_PROVIDER_API_KEY}")
fi

docker rm -f "$NAME" >/dev/null 2>&1 || true
docker run -d --name "$NAME" \
  -p "${PORT}:8000" \
  -v "${WORKSPACE_ROOT}:${WORKSPACE_ROOT}" \
  -v "${DATA_DIR}:/data" \
  -v /var/run/docker.sock:/var/run/docker.sock:ro \
  --group-add "$(stat -c '%g' /var/run/docker.sock)" \
  "${ENV_ARGS[@]}" \
  "$IMAGE" >/dev/null

for _ in $(seq 1 30); do
  if curl -fsS "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
    curl -sS "http://127.0.0.1:${PORT}/api/health"
    echo
    exit 0
  fi
  sleep 1
done

echo "健康检查超时" >&2
docker logs --tail 20 "$NAME" >&2
exit 1
