#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

echo "============================================================"
echo "  Realtime Voice Copilot — MVP Demo 启动中..."
echo "  访问地址: http://${COPILOT_HOST:-127.0.0.1}:${COPILOT_PORT:-8765}"
echo "  指标监控: http://${COPILOT_HOST:-127.0.0.1}:${COPILOT_PORT:-8765}/metrics"
echo "  审计记录: http://${COPILOT_HOST:-127.0.0.1}:${COPILOT_PORT:-8765}/api/calls"
echo "============================================================"

exec python3 -m src.backend.server
