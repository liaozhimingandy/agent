# =============================================================================
# Aegra 文章 / 音乐生成图服务镜像
# 构建（在本仓库根目录执行）：
#   docker build -f Dockerfile -t aegra:latest .
#
# 容器内布局与本地开发保持一致：
#   /app/aegra.json          配置（graphs: article + music）
#   /app/article_graph.py    文章图入口
#   /app/music_graph.py      音乐图入口
#   /app/agent/article/      文章图包（builder/nodes/prompts/...）
#   /app/agent/music/        音乐图包（builder/nodes/prompts/...）
#   /app/agent/root.crt      LLM 网关 CA 证书（TLS 默认强校验）
#   /app/.venv               uv 按 pyproject.toml + uv.lock 安装的依赖
# =============================================================================

FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_ROOT_USER_ACTION=ignore \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=on \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

# 代理只在构建阶段生效（ARG 不会残留为运行时 ENV）。
# 容器内不能写 127.0.0.1，需指向宿主机：host.docker.internal:7890
ARG HTTP_PROXY
ARG HTTPS_PROXY
ARG NO_PROXY

# 默认走清华 PyPI 镜像；换源：--build-arg PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple

# 用 uv 按锁文件安装依赖；--no-install-project 只装依赖，
# 不把本项目当包安装（项目本身只是配置 + 图代码，复制到 /app 即可）。
COPY pyproject.toml uv.lock README.md ./
RUN pip install --index-url "$PIP_INDEX_URL" uv \
    && uv sync --frozen --no-dev --no-install-project --default-index "$PIP_INDEX_URL"

COPY aegra.json article_graph.py music_graph.py ./
COPY agent/ ./agent/

EXPOSE 2026

CMD ["aegra", "serve", "--host", "0.0.0.0", "--port", "2026", "--config", "aegra.json"]
