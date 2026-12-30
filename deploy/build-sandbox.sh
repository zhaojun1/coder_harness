#!/usr/bin/env bash
# 构建沙箱镜像：预装常用开发工具链（C/C++、Python、Node.js、jq 等）。
# 不注入私有 CA：沙箱运行期禁外联，包管理器只在构建期用系统默认 CA。
# 构建上下文是仓库根目录。
set -euo pipefail
cd "$(dirname "$0")/.."

docker build -f deploy/Dockerfile.sandbox -t "${WCA_SANDBOX_IMAGE:-wca-sandbox:latest}" .
