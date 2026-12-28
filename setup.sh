#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if ! command -v python3 >/dev/null 2>&1; then
  echo "[錯誤] 找不到 python3，請先安裝 Python 3.10+。"
  exit 1
fi

python3 scripts/wizard.py
