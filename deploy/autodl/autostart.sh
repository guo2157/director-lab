#!/usr/bin/env bash
# AutoDL 应用「开机启动命令」入口。
#
# 在 AutoDL Art 发布应用时，把启动命令填成：
#     bash /root/director-lab/deploy/autodl/autostart.sh
#
# 本脚本只做三件事，且**幂等**（AutoDL 可能重复执行启动命令）：
#   1. 拉起 ComfyUI（本机 8188，只在内网给 Director-Lab 用）
#   2. 拉起 Director-Lab Web 工作台（0.0.0.0:6006 → 平台自定义服务）
#   3. 等健康检查通过后立刻返回，两个服务各自用 setsid 守护循环托底
set -uo pipefail

APP_ROOT="${DLAB_APP_ROOT:-/root/director-lab}"

# 载入 prepare_instance.sh 生成的本地覆盖配置（端口、ComfyUI 路径等）。
# 必须 set -a：这些值要 export 给 exec 出来的守护脚本，否则子进程只看得到默认值。
if [ -f "$APP_ROOT/deploy/autodl/dlab.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$APP_ROOT/deploy/autodl/dlab.env"
  set +a
fi

DATA_ROOT="${DLAB_HOME:-/root/autodl-tmp/director-lab-data}"
LOG_DIR="${DLAB_LOG_DIR:-/root/autodl-tmp/logs}"
PORT="${DLAB_PORT:-6006}"

mkdir -p "$DATA_ROOT/data/media" "$LOG_DIR"
LOG="$LOG_DIR/autostart.log"
log() { echo "[$(date '+%F %T')] $*" | tee -a "$LOG"; }

log "===== autostart begin (APP_ROOT=$APP_ROOT PORT=$PORT) ====="

if curl -fsS -m 3 "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
  log "Director-Lab 已在 ${PORT} 端口运行，跳过拉起"
else
  log "启动 Director-Lab 守护进程（日志 $LOG_DIR/dlab.log）"
  setsid nohup bash "$APP_ROOT/deploy/autodl/dlab_daemon.sh" \
    >>"$LOG_DIR/dlab-daemon.log" 2>&1 </dev/null &
fi

if [ -f /root/ComfyUI/main.py ] || [ -f "${COMFY_INSTALL_DIR:-/root/ComfyUI}/main.py" ]; then
  if curl -fsS -m 3 "http://127.0.0.1:${COMFY_PORT:-8188}/system_stats" >/dev/null 2>&1; then
    log "ComfyUI 已在运行，跳过拉起"
  else
    log "启动 ComfyUI 守护进程（日志 $LOG_DIR/comfyui.log）"
    setsid nohup bash "$APP_ROOT/deploy/autodl/comfyui_daemon.sh" \
      >>"$LOG_DIR/comfyui-daemon.log" 2>&1 </dev/null &
  fi
else
  log "未发现 ComfyUI（${COMFY_INSTALL_DIR:-/root/ComfyUI}/main.py），只启动工作台；"
  log "需要出图/出片时先执行：bash $APP_ROOT/deploy/autodl/prepare_instance.sh --only-comfyui"
fi

# 等工作台健康（最多 120s），让平台侧「开机启动命令」有个明确的成功信号
for i in $(seq 1 60); do
  if curl -fsS -m 3 "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
    log "Director-Lab 健康检查通过（$((i * 2)) 秒内），地址：http://127.0.0.1:${PORT}/"
    break
  fi
  sleep 2
done

if ! curl -fsS -m 3 "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
  log "警告：120s 内未通过健康检查，看 $LOG_DIR/dlab.log 的报错"
fi

log "===== autostart done ====="
exit 0
