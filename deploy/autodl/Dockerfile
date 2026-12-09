# Director-Lab 通用镜像（可选路径）
#
# AutoDL 上**不需要**这个文件：AutoDL 不支持导入自定义镜像，正确做法是在实例里
# 跑 deploy/autodl/prepare_instance.sh 然后「保存镜像」。本 Dockerfile 是给
# 自建服务器 / 其他云 / 本地调试用的，只装工作台（ComfyUI 另行部署并填地址）。
#
#   docker build -f deploy/autodl/Dockerfile -t director-lab:latest .
#   docker run -d --name director-lab -p 6006:6006 \
#     -v /srv/director-lab:/data \
#     -e DLAB_HOME=/data \
#     -e DLAB_COMFY_URL=http://<comfyui-host>:8188 \
#     director-lab:latest
#
# 构建上下文是仓库根目录，所以 frontend 会在这里现建，不带 node_modules 进镜像。

FROM node:20-bookworm AS web
WORKDIR /src/frontend
COPY frontend/package.json frontend/package-lock.json* ./
RUN npm ci --no-audit --no-fund --registry=https://registry.npmmirror.com || npm install --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.11-slim-bookworm
ENV PYTHONUNBUFFERED=1 \
    LANG=C.UTF-8 \
    DLAB_APP_ROOT=/opt/director-lab \
    DLAB_HOME=/data \
    DLAB_PORT=6006

RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/director-lab
COPY backend/ ./backend/
COPY deploy/ ./deploy/
COPY --from=web /src/frontend/dist ./frontend/dist

RUN pip install --no-cache-dir -e ./backend

VOLUME ["/data"]
EXPOSE 6006

HEALTHCHECK --interval=30s --timeout=5s --start-period=90s \
  CMD curl -fsS "http://127.0.0.1:${DLAB_PORT}/api/health" || exit 1

CMD ["sh", "-c", "exec python -u deploy/autodl/dlab_server.py"]
