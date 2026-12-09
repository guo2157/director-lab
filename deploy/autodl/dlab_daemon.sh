#!/usr/bin/env bash
# Director-Lab 守护循环：进程退出（OOM / 异常）后 10s 自动重启。
# 由 autostart.sh 用 setsid nohup 拉起，不依赖 systemd（AutoDL 容器内没有）。
set -uo pipefail

APP_ROOT="${DLAB_APP_ROOT:-/root/director-lab}"
# 单独手工启动守护时也要拿到 prepare_instance.sh 写的配置
if [ -f "$APP_ROOT/deploy/autodl/dlab.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$APP_ROOT/deploy/autodl/dlab.env"
  set +a
fi
DATA_ROOT="${DLAB_HOME:-/root/autodl-tmp/director-lab-data}"
LOG_DIR="${DLAB_LOG_DIR:-/root/autodl-tmp/logs}"
PORT="${DLAB_PORT:-6006}"
PY="$APP_ROOT/backend/.venv/bin/python"

mkdir -p "$LOG_DIR" "$DATA_ROOT/data/media"
LOG="$LOG_DIR/dlab.log"

if [ ! -x "$PY" ]; then
  echo "[$(date '+%F %T')] 缺少 $PY，先运行 prepare_instance.sh" >>"$LOG_DIR/dlab-daemon.log"
  exit 1
fi

while true; do
  # 已有别的进程占着端口（例如手动起过一个）就等它
  if curl -fsS -m 3 "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
    sleep 15
    continue
  fi
  echo "[$(date '+%F %T')] starting director-lab on :$PORT" >>"$LOG"
  DLAB_APP_ROOT="$APP_ROOT" DLAB_HOME="$DATA_ROOT" DLAB_PORT="$PORT" \
    "$PY" -u "$APP_ROOT/deploy/autodl/dlab_server.py" >>"$LOG" 2>&1
  code=$?
  echo "[$(date '+%F %T')] exited (code=$code)，10s 后重启" >>"$LOG"
  sleep 10
done
