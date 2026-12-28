#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
echo "正在拉取最新映像並重建寵物監控容器..."
docker compose pull
docker compose up -d --build
echo "更新完成！"
