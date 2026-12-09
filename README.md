# agent

统一管理的 Aegra / LangGraph 图工程，当前包含两个图：

| 图 ID | 入口文件 | 图包 | 说明 |
| --- | --- | --- | --- |
| `article` | `article_graph.py` | `agent/article/` | 文章生成工作流 |
| `music` | `music_graph.py` | `agent/music/` | 音乐生成工作流（策划 → 歌词 → 润色 → 提示词 → 音频生成） |

两个图共用同一套 `aegra.json`、`serve_local.py`、依赖与镜像，调用时通过图 ID 区分。

**怎么调接口**：见 [`docs/api.md`](docs/api.md)（线上地址、assistant_id、输入输出字段、
人工审核断点的 resume 写法、流式事件格式、错误码）。

**链路追踪**：见 [`docs/tracing.md`](docs/tracing.md)（可替换的追踪抽象层、LangSmith 适配器、
换 Langfuse/OTel/Phoenix 的改动量、采样与额度策略、历史数据迁移）。默认关闭，
`TRACE_EXPORTERS=langsmith,jsonl` 开启；业务节点不需要写任何追踪代码。

## 代码结构

```
agent/
├── common/     公共基础层（两个图共用，只维护一份）
│   ├── logger.py     日志出口（复用 Aegra 的 structlog）
│   ├── settings.py   配置基类（LLM_* / AP_* 字段、DSN 组装）
│   ├── llm.py        LLM 同步调用（懒加载、重试、JSON 解析）
│   ├── saver.py      Checkpointer 三级降级（Postgres/SQLite/Memory）
│   ├── builder.py    StateGraph 装配、编译单例与双入口
│   ├── runtime.py    分段执行、断点探测、resume、一键跑完
│   └── service.py    GraphService 门面基类
├── article/    文章图包：提示词、状态、节点、边 + 公共层薄适配
└── music/      音乐图包：提示词、状态、节点、边、provider + 公共层薄适配
```

公共模块通过依赖注入接受各图的配置、日志、状态构造器与节点，不 import 具体图包；
各图包保留 `logger/settings/saver/builder/runtime/service` 六个薄适配层，对外 API
与原来自包含版本一致。新增图时继承公共基类、只写业务部分即可。

### 依赖原则

`pyproject.toml` 只声明**代码直接 import 的包**，不声明纯传递依赖。当前直接依赖
14 个，全部有实际用途；曾被怀疑"重复"的几项经核对属于上游分工，不能删：

| 包 | 结论 |
| --- | --- |
| `httpx2` + `httpx` | OpenAI SDK（新版）用 `httpx2`，`langchain-openai` 内部仍用 `httpx`，两者并存是上游分工。我们与 SDK 保持一致用 `httpx2`，传错类型会在调用时失败 |
| `structlog` | Aegra 自带，图包日志直接复用，不再额外装 loguru（原 loguru 已移除） |
| `jinja2` | 直接用于音乐提示词渲染；同时被 fastapi / aegra-cli 依赖 |
| `psycopg-pool` | 直接建 PG 连接池；由 `langgraph-checkpoint-postgres` 传递安装，显式声明防上游变动 |
| `langgraph-checkpoint-{postgres,sqlite}` | langgraph 主包不含持久化后端，Postgres 生产 / SQLite 降级各需一个 |
| `langchain-core` / `pydantic` / `uvicorn` | 代码直接 import，故显式声明，不依赖上游永远保留它们 |

不直接 import 的运行时依赖（`psycopg`、`tenacity`、`python-dotenv`、`orjson`、`requests`
等）一律不重复声明。

## 本地开发

```bash
uv run python serve_local.py              # 北京时间日志，默认端口 2026
PORT=2126 uv run python serve_local.py    # 端口被占用时换端口
```

`serve_local.py` 只是把 Aegra 硬编码的 UTC 日志时间戳替换为 `+08:00`，其余启动行为与 `uv run aegra serve` 一致；启动前会校验端口是否已被占用并给出提示。完整启动 Aegra Server **必须配置 `DATABASE_URL`**（Postgres），否则 Aegra 在 lifespan 阶段就会因连不上库而退出；单独调试图逻辑不需要数据库，checkpointer 会自动降级为内存。

### LLM 与检查点配置

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `LLM_TLS_VERIFY` | `true` | TLS 证书校验默认开启；显式设 `false` 才关闭（仅本地代理调试） |
| `LLM_CA_CERT` | `root.crt` | CA 证书路径，默认读取图包根目录 `agent/root.crt`（已随镜像打包）；留空改用系统 CA；找不到文件直接报错，不静默降级 |
| `LLM_READ_TIMEOUT` | `300` | LLM 读超时（秒），有限值避免工作线程永久挂起 |
| `LLM_RETRIES` | `2` | 仅对瞬态错误（429/5xx/连接超时）重试，指数退避 |
| `AP_DATABASE_URL` / `AP_PG_*` | 空 | Postgres 检查点；未配置时按下面顺序降级 |
| `AP_CHECKPOINT_SQLITE` | 空 | SQLite 检查点文件路径（PG 不可用时也会尝试） |

检查点后端优先级：**Postgres → SQLite → 内存**。降级到内存时断点在进程重启后丢失，日志会告警；从 checkpoint 续跑前可通过各图 saver 的 `backend` 属性确认当前后端。

### 音乐图配置

音乐图只声明自身所需的环境变量。未配置 `.env` 时会回退读取同级目录
`../music/ace-step-studio/backend/.env` 复用原后端密钥；TLS/CA 配置与文章图一致，
相对证书路径也会在原后端目录查找以兼容旧配置。音频产物默认写到本工程 `data/music/outputs/<thread_id>/<run_id>/music/`（按线程 + 执行两级隔离，同一 thread 多次 run 互不覆盖）。

零网络调试（合成 8 秒 WAV，不调用 LLM 与 ACE-Step）：

```bash
MUSIC_STUDIO_MOCK=true uv run python serve_local.py
```

## 容器部署

```bash
# 方式一：compose 直接构建（已含 build 段）
docker compose up -d --build

# 方式二：先构建再启动
docker build -f Dockerfile -t aegra:latest .
docker compose up -d
```

容器必须提供 `DATABASE_URL`（外部 Postgres），否则启动即退出。音乐产物挂载到
宿主机 `${MUSIC_DATA_DIR:-./data}:/app/data`，容器重建不丢失。健康检查用
`/live`（不依赖 DB），监听容器内 2026 端口。

### 连不上数据库？

Aegra **不读 `.env` 文件**（`EnvBase` 没有 `env_file` 配置），只认容器内的进程环境变量。
`DATABASE_URL` 为空时它会回退到 `POSTGRES_HOST`（默认 `localhost`）+ `POSTGRES_PORT`
（默认 `5432`），日志表现为：

```
Could not connect to PostgreSQL error="... ('::1', 5432 ...), ('127.0.0.1', 5432)"
```

**这不是端口写死，是变量没注入**。按顺序排查：

```bash
# 1) 容器里到底有没有这个变量
docker exec prod-oa-agent-api-01 env | grep -E "DATABASE_URL|POSTGRES_"

# 2) compose 解析出的值（确认 .env 被读到、变量名没拼错）
docker compose config | grep -A2 DATABASE_URL

# 3) 改了 .env 却没重建容器 —— 最常见原因
docker compose up -d --force-recreate
```

`docker compose restart` 和容器已存在时的 `up -d` 都**不会**重读 `env_file`，只有重建容器
才会注入新环境变量。

`host.docker.internal` 在 Linux 上不是内置的，compose 里已配
`extra_hosts: host.docker.internal:host-gateway`；也可以直接把宿主机 IP 写进 DSN。
若 6432 是 pgbouncer，注意用 **session** 池模式——asyncpg 依赖 prepared statements，
transaction 模式会报 `prepared statement ... already exists`。

构建时代理：容器内直连 PyPI 会超时，传入宿主机代理：

```bash
docker build -f Dockerfile -t aegra:latest . \
  --build-arg HTTP_PROXY=http://host.docker.internal:端口 \
  --build-arg HTTPS_PROXY=http://host.docker.internal:端口
```

### PyPI 源

镜像默认走**官方源**（`PIP_INDEX_URL=https://pypi.org/simple`），CI 与海外环境可直连。
本地访问不了官方源时，构建时指定镜像站，Dockerfile 会同步改写 `uv.lock` 里的下载地址：

```bash
docker build -f Dockerfile -t aegra:latest . \
  --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
```

原因：`uv sync --frozen` 不重新解析，每个包的 URL 都取自 `uv.lock`，只换
`--default-index` 不会生效。仓库里的 `uv.lock` 始终保持官方源（给 CI 用），
改写只发生在镜像层，不落盘、不影响本地开发。换源后若必须重新生成锁文件：

```bash
uv lock --default-index https://pypi.org/simple   # 仓库里保持官方源
```

## CI（GitHub Actions）

`.github/workflows/build-images.yml` 负责构建并推送 `<命名空间>/agent` 镜像：

| 阶段 | 触发 | 做什么 |
| --- | --- | --- |
| 图加载校验 | 所有触发 | `uv sync --frozen` 后按 `aegra.json` 的两个入口 import 并 `compile(checkpointer=False)`，不连数据库 |
| 构建并推送 | push 到 `main`/`develop`、`v*` tag、手动触发 | 上下文 = **仓库根目录**（不是 `backend/`）；只推已配置账号的仓库 |
| 冒烟测试 | 同上 | 起 Postgres service，把刚推的 `sha-` 镜像跑起来探测 `/live`（容器内 2026） |

`push` 有路径过滤（`agent/**`、`pyproject.toml`、`uv.lock`、`Dockerfile`、`.dockerignore`、
`aegra.json`、两个图入口、`docker-compose.yml`）；`pull_request` 只跑校验不构建镜像。
路径过滤对 tag 推送不生效，所以打 tag 一定会发版。

需要在 Settings → Secrets and variables → Actions 配置：

| 名称 | 类型 | 作用 |
| --- | --- | --- |
| `DOCKERHUB_USERNAME` / `DOCKERHUB_PASSWORD` | Secret | 不配则跳过 Docker Hub |
| `ALIYUN_USERNAME` / `ALIYUN_PASSWORD` | Secret | 阿里云 ACR 账号 |
| `ALIYUN_REGISTRY` / `ALIYUN_NAMESPACE` | Secret 或 Variable | 二者与用户名齐了才推 ACR |
| `IMAGE_NAME` | Variable | 镜像名，默认 `agent`（与 compose 的 `AEGRA_IMAGE` 对应） |
| `DOCKERHUB_NAMESPACE` | Variable | 默认取仓库 owner |
| `DOCKER_PLATFORMS` | Variable | 默认 `linux/amd64`；ARM 服务器填 `linux/amd64,linux/arm64` |

两个仓库都没配时构建会以「未配置任何镜像仓库」直接失败，这是有意的——避免产生
`/aegra` 这类非法镜像名。

`uv.lock` 记录的是官方源 URL，CI 从官方源下载；本地构建用上面的 `PIP_INDEX_URL`
换镜像站（见「PyPI 源」）。

