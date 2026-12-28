# syntax=docker/dockerfile:1
# ============================================================
# Stock Analyzer — member of a private monorepo (workspace name stays local)
# Build context: the monorepo root (see .dockerignore)
# 数据目录（data/ 内三个 DB）不进镜像，运行时由宿主机 bind mount 共享
# ============================================================

# ---------- Stage 1: 前端构建（产物进 src/web/static，FastAPI 直接托管） ----------
FROM node:24-slim AS frontend

ARG PNPM_REGISTRY=https://registry.npmmirror.com

WORKDIR /build

# 先装依赖（利用缓存层）
COPY apps/stock-analyzer/frontend/package.json apps/stock-analyzer/frontend/pnpm-lock.yaml apps/stock-analyzer/frontend/pnpm-workspace.yaml ./frontend/
RUN corepack enable \
    && cd frontend \
    && pnpm install --frozen-lockfile --registry=${PNPM_REGISTRY}

# 再拷贝源码并构建
COPY apps/stock-analyzer/frontend/ ./frontend/
RUN cd frontend && pnpm build
# vite outDir 为 '../src/web/static' → 产物位于 /build/src/web/static

# ---------- Stage 2: Python 运行时 ----------
FROM python:3.13-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Shanghai \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir uv \
    && mkdir -p /app/apps/stock-analyzer/{data,output,logs}

WORKDIR /app

# uv workspace 元数据 + stock-analyzer 依赖树所需源码（仅本 member）
COPY pyproject.toml uv.lock ./
COPY libs/investkit_utils/ ./libs/investkit_utils/
COPY apps/stock-analyzer/pyproject.toml ./apps/stock-analyzer/
COPY apps/stock-analyzer/src/ ./apps/stock-analyzer/src/
# investkit_utils 已内联进 stock-analyzer（见 pyproject packages.find include = ["investkit_utils*"]），
# 单仓部署必需；缺此层会导致容器内 import investkit_utils 失败（sector/market-timing 等接口 500）。
COPY apps/stock-analyzer/investkit_utils/ ./apps/stock-analyzer/investkit_utils/
COPY apps/stock-analyzer/scripts/ ./apps/stock-analyzer/scripts/
# data_tools（拉取/ETL 后台任务，供 WEB_ENABLE_UPDATE=1 时页面「拉取最新数据」按钮调用；
# 仅进本地镜像，不随公开 GitHub 仓库分发。这一层只对 monorepo/本地构建有效，
# 单独克隆本仓库请改用 Dockerfile.standalone（不 COPY 此目录）。
COPY apps/stock-analyzer/data_tools/ ./apps/stock-analyzer/data_tools/

WORKDIR /app/apps/stock-analyzer
RUN uv sync --frozen --extra web --extra ml --no-dev --no-cache

# 前端静态产物（git 已提交的旧 build 会被此层覆盖为最新）
COPY --from=frontend /build/src/web/static ./src/web/static

EXPOSE 8001

HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=5 \
    CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8001/api/enabled',timeout=5)"

# 数据路径由 compose 注入（/app/apps/stock-analyzer/data 挂载宿主 data/）
CMD ["uv", "run", "stock-analyzer", "web", "--host", "0.0.0.0", "--port", "8001"]
