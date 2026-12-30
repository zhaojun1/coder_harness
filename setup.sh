#!/usr/bin/env bash
# 新环境一键安装依赖：后端按 uv.lock、前端按 pnpm-lock.yaml，版本锁定可复现。
# 只装依赖，不改配置、不写密钥；在任意目录执行都定位到仓库根目录。
set -euo pipefail
cd "$(dirname "$0")"

need() {
  command -v "$1" >/dev/null 2>&1 || { echo "缺少 $1，请先安装（版本见 README.md）" >&2; exit 1; }
}

need uv
need pnpm
need python3
need node

echo "== 后端依赖（uv.lock）=="
uv sync --frozen --project backend

echo "== 前端依赖（pnpm-lock.yaml）=="
pnpm --dir frontend install --frozen-lockfile

echo "完成。配置与启动命令见 README.md。"
