#!/usr/bin/env bash
# ComfyUI 守护循环（只监听内网 8188，不占平台反代的 6006/6008）。
# 复用 docs/model/autodl_comfyui_qwen21_h3_setup.py 的 launch()：
#   - 端口上已有 ComfyUI 就复用，不会起第二个进程（幂等）
#   - 模型目录走数据盘软链，重启不重复下载
set -uo pipefail

APP_ROOT="${DLAB_APP_ROOT:-/root/director-lab}"
if [ -f "$APP_ROOT/deploy/autodl/dlab.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$APP_ROOT/deploy/autodl/dlab.env"
  set +a
fi
LOG_DIR="${DLAB_LOG_DIR:-/root/autodl-tmp/logs}"
COMFY_INSTALL_DIR="${COMFY_INSTALL_DIR:-/root/ComfyUI}"
COMFY_MODELS_DIR="${COMFY_MODELS_DIR:-/root/autodl-tmp/ComfyUI-models}"
COMFY_PORT="${COMFY_PORT:-8188}"
COMFY_PY="${COMFY_PY:-python3}"

mkdir -p "$LOG_DIR" "$COMFY_MODELS_DIR"
LOG="$LOG_DIR/comfyui.log"
SETUP_DIR="$APP_ROOT/docs/model"

if [ ! -f "$COMFY_INSTALL_DIR/main.py" ]; then
  echo "[$(date '+%F %T')] ComfyUI 未安装（$COMFY_INSTALL_DIR/main.py），退出守护" >>"$LOG_DIR/comfyui-daemon.log"
  exit 1
fi

export COMFY_INSTALL_DIR COMFY_MODELS_DIR COMFY_PORT
export COMFY_WORK_DIR="$(dirname "$COMFY_MODELS_DIR")"

while true; do
  if curl -fsS -m 3 "http://127.0.0.1:${COMFY_PORT}/system_stats" >/dev/null 2>&1; then
    sleep 20
    continue
  fi
  echo "[$(date '+%F %T')] starting ComfyUI on :$COMFY_PORT" >>"$LOG"
  "$COMFY_PY" -u -c "
import sys
sys.path.insert(0, r'$SETUP_DIR')
import autodl_comfyui_qwen21_h3_setup as cs
cs.launch(port=$COMFY_PORT, wait=True, timeout=900, tunnel='none')
" >>"$LOG" 2>&1
  echo "[$(date '+%F %T')] launch() returned (code=$?)，30s 后复查" >>"$LOG"
  sleep 30
done
