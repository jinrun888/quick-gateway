#!/usr/bin/env bash
# start_gateway.sh —— Linux / macOS 启动脚本
set -euo pipefail

cd "$(dirname "$0")"

PORT="${PORT:-8820}"
CONNS="${CONNS:-2}"
PY="${PY:-python3}"

# 依赖检查
if ! "$PY" -c "import cbor2, requests" 2>/dev/null; then
  echo "缺少依赖，先装："
  echo "  pip3 install -r requirements.txt"
  echo "（Ubuntu/Debian 若没有 pip：apt-get install -y python3-pip）"
  exit 1
fi

# 账号池
ACC="${QUICK_ACCOUNTS:-accounts.json}"
if [ ! -f "$ACC" ]; then
  echo "找不到账号池: $ACC"
  echo "格式见 docs/ACCOUNTS.md"
  exit 1
fi

# 停掉旧实例
pkill -f "proto_gateway2.py" 2>/dev/null || true
sleep 1
rm -f gateway.lock

export PYTHONWARNINGS=ignore
export TOOL_SPEC_ONCE="${TOOL_SPEC_ONCE:-0}"
export AUTO_REFRESH="${AUTO_REFRESH:-1}"
export REFRESH_MIN="${REFRESH_MIN:-8}"

# node 可选：没有 node 自动刷新会降级（网关照常工作）
if ! command -v node >/dev/null 2>&1; then
  echo "提示: 未检测到 node，凭据自动刷新将不可用（网关仍可运行）"
  echo "      要启用：apt-get install -y nodejs npm && npm i playwright"
fi

if [ -n "${FALLBACK_BASE:-}" ] && [ -n "${FALLBACK_KEY:-}" ]; then
  echo "备用上游: $FALLBACK_BASE"
fi

nohup "$PY" proto_gateway2.py "$PORT" --conns "$CONNS" \
  > _pgw2.log 2>&1 &
GW_PID=$!
echo "网关 PID: $GW_PID"

sleep 6
echo "--- /health ---"
curl -s --max-time 5 "http://127.0.0.1:$PORT/health" || echo "(无响应，看 _pgw2.log)"
echo
echo "--- 日志 ---"
head -12 _pgw2.log || true
