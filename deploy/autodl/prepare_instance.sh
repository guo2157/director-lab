#!/usr/bin/env bash
# 在 AutoDL 实例里把「Director-Lab + ComfyUI」环境一次性装好，然后把实例关机
# 「保存镜像」，就能作为应用镜像发布到 AutoDL Art 应用广场。
#
# 用法（实例内 root 执行）：
#   bash /root/director-lab/deploy/autodl/prepare_instance.sh              # 全量
#   bash /root/director-lab/deploy/autodl/prepare_instance.sh --skip-comfyui  # 只装工作台
#   bash .../prepare_instance.sh --only-comfyui                            # 只补 ComfyUI
#   bash .../prepare_instance.sh --skip-frontend                           # 复用已有 frontend/dist
#
# 幂等：重复执行只会补齐缺的部分；不会覆盖已有模型、不会删仓库文件。
# 预计耗时（8 核 / 300Mbps）：依赖 3–6 分钟，ComfyUI + torch 8–20 分钟（不含模型）。
set -uo pipefail

APP_ROOT="${DLAB_APP_ROOT:-/root/director-lab}"
DATA_ROOT="${DLAB_HOME:-/root/autodl-tmp/director-lab-data}"
COMFY_INSTALL_DIR="${COMFY_INSTALL_DIR:-/root/ComfyUI}"
COMFY_MODELS_DIR="${COMFY_MODELS_DIR:-/root/autodl-tmp/ComfyUI-models}"
PIP_MIRROR="${PIP_MIRROR:-https://pypi.tuna.tsinghua.edu.cn/simple}"
NPM_REGISTRY="${NPM_REGISTRY:-https://registry.npmmirror.com}"

DO_SYSTEM=1 DO_BACKEND=1 DO_FRONTEND=1 DO_COMFYUI=1
for arg in "$@"; do
  case "$arg" in
    --skip-system)   DO_SYSTEM=0 ;;
    --skip-backend)  DO_BACKEND=0 ;;
    --skip-frontend) DO_FRONTEND=0 ;;
    --skip-comfyui)  DO_COMFYUI=0 ;;
    --only-comfyui)  DO_SYSTEM=0; DO_BACKEND=0; DO_FRONTEND=0; DO_COMFYUI=1 ;;
    --only-dlab)     DO_COMFYUI=0 ;;
    -h|--help)       sed -n '2,18p' "$0"; exit 0 ;;
    *) echo "未知参数: $arg"; exit 2 ;;
  esac
done

step() { echo; echo "===== $* ====="; }
log()  { echo "[$(date '+%H:%M:%S')] $*"; }
die()  { echo "[错误] $*" >&2; exit 1; }

[ "$(id -u)" = "0" ] || die "请在 root 下执行（AutoDL 实例默认就是 root）"

# 代码不在就自动拉（Gitee 优先，国内比 GitHub 稳；可用 DLAB_REPO_URL 覆盖）
REPO_URL="${DLAB_REPO_URL:-https://gitee.com/gh_ehome/director-lab.git}"
if [ ! -f "$APP_ROOT/backend/pyproject.toml" ]; then
  echo "[0/7] 未发现代码，从 $REPO_URL 克隆到 $APP_ROOT"
  command -v git >/dev/null 2>&1 || { apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq git; }
  rm -rf "${APP_ROOT}.tmp"
  git clone --depth 1 "$REPO_URL" "${APP_ROOT}.tmp" || die "克隆失败，请手动把仓库放到 $APP_ROOT"
  mkdir -p "$APP_ROOT"
  cp -a "${APP_ROOT}.tmp/." "$APP_ROOT/"
  rm -rf "${APP_ROOT}.tmp"
fi
[ -f "$APP_ROOT/backend/pyproject.toml" ] || die "找不到 $APP_ROOT/backend/pyproject.toml"

step "0/7 检查环境"
log "磁盘："
df -h "$APP_ROOT" /root/autodl-tmp 2>/dev/null | sed 's/^/    /'
log "CPU: $(nproc) 核，内存: $(free -g | awk '/^Mem:/{print $2"GB"}')"
if command -v nvidia-smi >/dev/null 2>&1; then
  log "GPU: $(nvidia-smi --query-gpu=name,memory.total --format=csv,noheader | head -1)"
else
  log "GPU: 未检测到 nvidia-smi（无卡模式下也能装完，但生成链路要真卡）"
fi

# ---------------------------------------------------------------------------
# 1. 系统依赖
# ---------------------------------------------------------------------------
if [ "$DO_SYSTEM" = "1" ]; then
  step "1/7 系统依赖（git / ffmpeg / 编译工具）"
  if ! command -v ffmpeg >/dev/null 2>&1 || ! command -v git >/dev/null 2>&1; then
    log "换源后 apt 安装（AutoDL 默认源在国内也慢，先切阿里云）"
    if grep -qE 'archive.ubuntu.com|security.ubuntu.com' /etc/apt/sources.list 2>/dev/null; then
      cp -n /etc/apt/sources.list /etc/apt/sources.list.bak.dlab || true
      sed -i 's|http://archive.ubuntu.com|http://mirrors.aliyun.com|g; s|http://security.ubuntu.com|http://mirrors.aliyun.com|g' /etc/apt/sources.list
    fi
    apt-get update -qq -o Acquire::http::Timeout=30 -o Acquire::Retries=2 \
      || log "apt-get update 失败，继续（多半已装好依赖）"
    log "依赖下载/安装中（apt 无输出属正常，约 1–3 分钟）"
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq git curl wget unzip ffmpeg \
      build-essential libgl1 libglib2.0-0 >/dev/null || log "apt 安装有失败项，稍后自检会暴露"
  fi
  command -v ffmpeg >/dev/null 2>&1 && log "ffmpeg: $(ffmpeg -version | head -1)" || log "警告：仍没有 ffmpeg，成片合成会失败"
else
  step "1/7 跳过系统依赖"
fi

# ---------------------------------------------------------------------------
# 2. Python 3.11+（后端运行环境）
# ---------------------------------------------------------------------------
pick_python() {
  local c
  for c in python3.13 python3.12 python3.11 python3; do
    command -v "$c" >/dev/null 2>&1 || continue
    if "$c" -c 'import sys; sys.exit(0 if sys.version_info[:2] >= (3,11) else 1)' 2>/dev/null; then
      command -v "$c"
      return 0
    fi
  done
  return 1
}

step "2/7 后端 Python 环境"
PY_FOR_VENV="$(pick_python || true)"
if [ -z "${PY_FOR_VENV}" ]; then
  log "系统 Python 低于 3.11，用 uv 装一个 3.11"
  command -v uv >/dev/null 2>&1 || {
    python3 -m pip install -q -U uv -i "$PIP_MIRROR" || die "uv 安装失败，请手动装 Python 3.11"
  }
  uv python install 3.11 || die "uv python install 3.11 失败（网络受限可手工装）"
  PY_FOR_VENV="$(uv python find 3.11)"
fi
log "使用解释器: $PY_FOR_VENV ($("$PY_FOR_VENV" -V 2>&1))"

if [ "$DO_BACKEND" = "1" ]; then
  cd "$APP_ROOT/backend" || die "进不去 backend"

  # Debian/Ubuntu 的精简镜像常缺 ensurepip（python3-venv 包），
  # 直接 python -m venv 会报 "ensurepip is not available" 并留下半成品目录。
  create_venv() {
    rm -rf .venv
    "$PY_FOR_VENV" -m venv .venv >/dev/null 2>&1 && [ -x .venv/bin/python ] && return 0
    log "venv 创建失败（多为缺 python3-venv / ensurepip），补包后重试"
    if command -v apt-get >/dev/null 2>&1; then
      DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-venv python3-pip >/dev/null 2>&1 || true
    fi
    rm -rf .venv
    "$PY_FOR_VENV" -m venv .venv >/dev/null 2>&1 || true
    [ -x .venv/bin/python ]
  }

  if [ ! -x .venv/bin/python ]; then
    log "创建 backend/.venv"
    if command -v uv >/dev/null 2>&1; then
      uv venv --python "$PY_FOR_VENV" .venv
    else
      create_venv || die "创建 .venv 失败：请先 apt install python3-venv 或安装 uv"
    fi
  fi

  if command -v uv >/dev/null 2>&1; then
    log "安装后端依赖（uv）"
    VIRTUAL_ENV="$APP_ROOT/backend/.venv" uv pip install -q -e "$APP_ROOT/backend" \
      --index-url "$PIP_MIRROR" || die "后端依赖安装失败"
  else
    # venv 里没有 pip 时先自举（ensurepip 可用则补上，不可用则退回 uv）
    if ! .venv/bin/python -m pip --version >/dev/null 2>&1; then
      log "venv 内没有 pip，尝试 ensurepip"
      .venv/bin/python -m ensurepip --upgrade >/dev/null 2>&1 || true
    fi
    if .venv/bin/python -m pip --version >/dev/null 2>&1; then
      log "安装后端依赖（pip）"
      .venv/bin/python -m pip install -q -U pip -i "$PIP_MIRROR" || true
      .venv/bin/python -m pip install -q -e "$APP_ROOT/backend" -i "$PIP_MIRROR" || die "后端依赖安装失败"
    else
      log "venv 内仍无 pip，改用 uv 安装"
      command -v uv >/dev/null 2>&1 || command -v curl >/dev/null 2>&1 || die "既没有 pip 也没有 uv/curl，无法安装依赖"
      if ! command -v uv >/dev/null 2>&1; then
        curl -LsSf https://astral.sh/uv/install.sh | sh || die "uv 安装失败"
        export PATH="$HOME/.local/bin:$PATH"
      fi
      VIRTUAL_ENV="$APP_ROOT/backend/.venv" uv pip install -q -e "$APP_ROOT/backend" \
        --index-url "$PIP_MIRROR" || die "后端依赖安装失败（uv 兜底）"
    fi
  fi
  .venv/bin/python -c "import fastapi, uvicorn, sqlalchemy, alembic; print('  依赖自检 OK')" || die "依赖自检失败"
else
  step "2/7 跳过后端依赖"
fi

# ---------------------------------------------------------------------------
# 3. Node 20 + 前端构建产物
# ---------------------------------------------------------------------------
node_major() { node -v 2>/dev/null | sed 's/^v\([0-9]*\).*/\1/'; }

step "3/7 前端构建（frontend/dist）"
if [ "$DO_FRONTEND" = "1" ]; then
  if ! command -v node >/dev/null 2>&1 || [ "$(node_major || echo 0)" -lt 20 ]; then
    log "安装 Node 20 到 /opt/node20（走 npmmirror）"
    NODE_VER="v20.19.0"
    mkdir -p /opt
    if [ ! -x /opt/node20/bin/node ]; then
      ( cd /tmp && curl -fsSL -o node20.tar.xz "https://registry.npmmirror.com/-/binary/node/${NODE_VER}/node-${NODE_VER}-linux-x64.tar.xz" \
        && tar -xJf node20.tar.xz && rm -rf /opt/node20 && mv "node-${NODE_VER}-linux-x64" /opt/node20 ) \
        || die "Node 20 下载失败"
    fi
    export PATH="/opt/node20/bin:$PATH"
  fi
  log "node $(node -v) / npm $(npm -v)"

  cd "$APP_ROOT/frontend" || die "进不去 frontend"
  if [ -f package-lock.json ]; then
    npm ci --registry="$NPM_REGISTRY" --no-audit --no-fund >/dev/null 2>&1 \
      || npm install --registry="$NPM_REGISTRY" --no-audit --no-fund || die "npm 安装失败"
  else
    npm install --registry="$NPM_REGISTRY" --no-audit --no-fund || die "npm 安装失败"
  fi
  npm run build || die "前端构建失败（vue-tsc / vite）"
  [ -f dist/index.html ] || die "构建结束但没有 frontend/dist/index.html"
  log "构建产物: $(du -sh dist | cut -f1)  $(find dist -type f | wc -l) 个文件"
  # 镜像里不需要 node_modules（301MB），后端只托管 dist
  rm -rf node_modules
  log "已清理 node_modules（部署不需要）"
else
  [ -f "$APP_ROOT/frontend/dist/index.html" ] || die "跳过了构建但 frontend/dist 不存在"
  log "复用已有 frontend/dist"
fi

# ---------------------------------------------------------------------------
# 4. ComfyUI + 运行时依赖
# ---------------------------------------------------------------------------
COMFY_PY="$(pick_python || echo python3)"
step "4/7 ComfyUI（$COMFY_INSTALL_DIR）"
if [ "$DO_COMFYUI" = "1" ]; then
  mkdir -p "$COMFY_MODELS_DIR" /root/autodl-tmp/logs
  export COMFY_INSTALL_DIR COMFY_MODELS_DIR COMFY_WORK_DIR="/root/autodl-tmp"

  if ! "$COMFY_PY" -c "import torch; print('torch', torch.__version__, 'cuda', torch.version.cuda)" 2>/dev/null; then
    log "当前解释器没有 torch，安装 CUDA 12.1 版（约 2.5GB，10 分钟左右）"
    "$COMFY_PY" -m pip install -q torch torchvision torchaudio \
      --index-url https://download.pytorch.org/whl/cu121 || die "torch 安装失败"
  else
    "$COMFY_PY" -c "import torch; print('  torch', torch.__version__, 'cuda', torch.version.cuda)"
  fi

  log "克隆/复用 ComfyUI + 装依赖（复用镜像自带的 /root/ComfyUI）"
  DLAB_APP_ROOT="$APP_ROOT" "$COMFY_PY" -u - <<'PY' || die "ComfyUI 准备失败"
import os
import sys
sys.path.insert(0, os.environ.get("DLAB_APP_ROOT", "/root/director-lab") + "/docs/model")
import autodl_comfyui_qwen21_h3_setup as cs
cs.check_env()
cs.ensure_comfyui()
cs.install_requirements()
# Qwen3-TTS 自定义节点（缺失时工作流报 missing_node_type）
try:
    cs.ensure_qwen3_tts_node()
except Exception as exc:  # noqa: BLE001
    print("[警告] Qwen3-TTS 节点安装失败（TTS 生成会不可用）:", exc)
print("[完成] ComfyUI 就绪:", cs.COMFY_DIR)
PY
else
  step "4/7 跳过 ComfyUI"
fi

# ---------------------------------------------------------------------------
# 5. 数据目录 + 本地覆盖配置
# ---------------------------------------------------------------------------
step "5/7 数据目录与配置"
mkdir -p "$DATA_ROOT/data/media" "$DATA_ROOT/logs" /root/autodl-tmp/logs
cat > "$APP_ROOT/deploy/autodl/dlab.env" <<EOF
# 由 prepare_instance.sh 生成（每次执行都会刷新），可手工微调
DLAB_APP_ROOT=$APP_ROOT
DLAB_HOME=$DATA_ROOT
DLAB_PORT=6006
COMFY_INSTALL_DIR=$COMFY_INSTALL_DIR
COMFY_MODELS_DIR=$COMFY_MODELS_DIR
COMFY_PORT=8188
COMFY_PY=$COMFY_PY
EOF
log "写入 $APP_ROOT/deploy/autodl/dlab.env"
log "数据目录: $DATA_ROOT（数据盘，重启保留；不进镜像）"

# ---------------------------------------------------------------------------
# 6. 一键模型准备脚本（首次开机跑一次）
# ---------------------------------------------------------------------------
cat > /root/下载模型.sh <<EOF
#!/usr/bin/env bash
# 首次开机下载 H3 / Qwen-Image / TTS 模型（优先从 AutoDL 公共模型库软链，缺的才下）
# 大约 60–70GB，落在数据盘 $COMFY_MODELS_DIR
set -uo pipefail
export COMFY_INSTALL_DIR=$COMFY_INSTALL_DIR
export COMFY_MODELS_DIR=$COMFY_MODELS_DIR
export COMFY_WORK_DIR=/root/autodl-tmp
exec $COMFY_PY -u $APP_ROOT/docs/model/autodl_comfyui_qwen21_h3_setup.py download --groups h3 qwen tts "\$@"
EOF
chmod +x /root/下载模型.sh
log "已生成 /root/下载模型.sh（首次开机执行一次，约 60–70GB）"

# ---------------------------------------------------------------------------
# 7. 自检
# ---------------------------------------------------------------------------
step "6/7 自检"
"$APP_ROOT/backend/.venv/bin/python" -c "
import sys
print('  后端 python  :', sys.version.split()[0])
import fastapi, uvicorn, sqlalchemy, alembic
print('  fastapi     :', fastapi.__version__)
" || log "后端自检失败"
[ -f "$APP_ROOT/frontend/dist/index.html" ] && log "前端 dist  : OK" || log "前端 dist  : 缺失"
[ -f "$COMFY_INSTALL_DIR/main.py" ] && log "ComfyUI     : $COMFY_INSTALL_DIR" || log "ComfyUI     : 未安装"
"$COMFY_PY" -c "import torch;print('  torch       :', torch.__version__, '| cuda', torch.cuda.is_available())" 2>/dev/null || true
ffmpeg -version >/dev/null 2>&1 && log "ffmpeg      : $(ffmpeg -version | head -1 | cut -d' ' -f1-3)" || log "ffmpeg      : 缺失"

step "7/7 完成，下一步"
cat <<'EOF'
  1. 冒烟启动（前台，Ctrl-C 退出）：
       bash /root/director-lab/deploy/autodl/autostart.sh
       curl -s localhost:6006/api/health
  2. 关闭冒烟进程（在实例里 kill 掉 uvicorn / ComfyUI 即可）
  3. 关机 → 更多操作 → 保存镜像（只保存系统盘，数据盘不进镜像）
  4. AutoDL Art 点「+」发布应用：
       应用版本   = 刚保存的镜像
       开机启动命令 = bash /root/director-lab/deploy/autodl/autostart.sh
       默认端口   = 6006
     文案与字段见 deploy/autodl/market_listing.md
EOF
