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

# 默认走官方 PyPI：GitHub Actions 等海外构建环境可直连，不必绕镜像站。
# 本地构建访问不了官方源时，用 --build-arg 换成镜像站：
#   docker build -t aegra:latest . \
#     --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
ARG PIP_INDEX_URL=https://pypi.org/simple

# 用 uv 按锁文件安装依赖；--no-install-project 只装依赖，
# 不把本项目当包安装（项目本身只是配置 + 图代码，复制到 /app 即可）。
COPY pyproject.toml uv.lock README.md ./

# uv.lock 里每个包的下载地址是写死的（uv sync --frozen 不会重新解析），
# 所以换源只改 --default-index 没用，必须同步改写锁文件里的 URL。
# 仓库里的 uv.lock 保持官方源（给 CI 用），改写只发生在镜像层：
#   registry  https://pypi.org/simple        -> ${index}/simple
#   wheel     https://files.pythonhosted.org -> ${index}
# 只支持路径结构与 PyPI 一致的镜像站（清华 / 阿里 / 腾讯 / 中科大等）。
RUN set -eu; \
    index="${PIP_INDEX_URL%/}"; \
    index="${index%/simple}"; \
    if [ "${index}" = "https://pypi.org" ]; then \
        echo "使用官方 PyPI 源，无需改写 uv.lock"; \
    else \
        case "${index}" in \
            *[!A-Za-z0-9.:/_-]*) \
                echo "PIP_INDEX_URL 含不支持的字符，无法改写锁文件: ${index}" >&2; \
                exit 1 ;; \
        esac; \
        echo "改写 uv.lock 源为 ${index}"; \
        sed -i \
            -e "s|https://pypi.org/simple|${index}/simple|g" \
            -e "s|https://files.pythonhosted.org|${index}|g" \
            uv.lock; \
    fi

RUN pip install --index-url "$PIP_INDEX_URL" uv \
    && uv sync --frozen --no-dev --no-install-project

COPY aegra.json article_graph.py music_graph.py ./
COPY agent/ ./agent/

EXPOSE 2026

CMD ["aegra", "serve", "--host", "0.0.0.0", "--port", "2026", "--config", "aegra.json"]
