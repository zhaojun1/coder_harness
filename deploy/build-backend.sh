#!/usr/bin/env bash
# 构建后端镜像（F-49）。
# 构建机在 TLS 中间人后面时，用 WCA_BUILD_CA 指定宿主 CA bundle（规划文档 15.1）：
#   WCA_BUILD_CA=/etc/ssl/certs/ca-certificates.crt deploy/build-backend.sh
set -euo pipefail
cd "$(dirname "$0")/.."

if [ -n "${WCA_BUILD_CA:-}" ]; then
  cp "$WCA_BUILD_CA" deploy/.ca/extra-ca.crt
fi

docker build -f deploy/Dockerfile.backend -t "${WCA_BACKEND_IMAGE:-wca-backend:latest}" .
