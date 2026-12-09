# 接口调用文档

线上服务：**https://api-agent.alsoapp.com**

| 入口 | 地址 |
| --- | --- |
| 交互式文档（Swagger） | https://api-agent.alsoapp.com/docs |
| OpenAPI 规范 | https://api-agent.alsoapp.com/openapi.json |
| 健康检查 | https://api-agent.alsoapp.com/health |

服务基于 [Aegra](https://github.com/aegra-ai/aegra) 0.13.3，遵循 **Agent Protocol**
（LangGraph Platform 的开源同构实现）。所有接口都是 JSON over HTTPS，流式接口用 SSE。

> ⚠️ **当前没有鉴权**。线上 `AUTH_TYPE=noop`，任何拿到域名的人都能创建线程、发起运行，
> 也就等于能消耗你的 LLM 额度和音乐生成额度。至少要在网关层加一层访问控制（IP 白名单 /
> Basic Auth / Cloudflare Access），或按 README 的「鉴权」小节接自定义 auth 模块。

---

## 目录

1. [一分钟跑通](#1-一分钟跑通)
2. [核心概念](#2-核心概念)
3. [三个调用模式](#3-三个调用模式)
4. [article 图（文章生成）](#4-article-图文章生成)
5. [music 图（音乐生成）](#5-music-图音乐生成)
6. [接口清单](#6-接口清单)
7. [关键接口详解](#7-关键接口详解)
8. [错误码与排查](#8-错误码与排查)
9. [客户端示例](#9-客户端示例)
10. [生产环境注意事项](#10-生产环境注意事项)

---

## 1. 一分钟跑通

完整流程只有三步：**建线程 → 发起运行 → 提交审核决定**。

```bash
BASE=https://api-agent.alsoapp.com
ARTICLE=32aed36f-890f-510f-89d2-3657bb96acbd   # article 图的 assistant_id
CA=agent/root.crt                               # 企业自签根证书

# 1) 建线程（每次任务一个）
TID=$(curl -s --cacert $CA -X POST "$BASE/threads" \
  -H 'Content-Type: application/json' -d '{}' | python -c 'import sys,json;print(json.load(sys.stdin)["thread_id"])')
echo "thread_id=$TID"

# 2) 发起运行，同步等到第一个断点（大纲审核）
curl -s --cacert $CA -X POST "$BASE/threads/$TID/runs/wait" \
  -H 'Content-Type: application/json' -d '{
    "assistant_id": "'$ARTICLE'",
    "input": {
      "event_title": "某新能源车企发布固态电池量产计划",
      "event_summary": "该车企宣布2027年实现固态电池小批量装车。",
      "source_contents": ["CTO表示中试线已贯通，2027年小批量装车。"],
      "source_urls": ["https://example.com/news/1"],
      "need_review": true
    }
  }'

# 3) 审核通过，继续跑（command.resume 提交决定）
curl -s --cacert $CA -X POST "$BASE/threads/$TID/runs/wait" \
  -H 'Content-Type: application/json' -d '{
    "assistant_id": "'$ARTICLE'",
    "command": {"resume": {"decision": "pass"}}
  }'
```

第 2 步的返回里会出现 `__interrupt__`，就是"停下来等人"的信号：

```json
{
  "outline": "```markdown\n## 开头段\n- 事件核心：...",
  "event_title": "某新能源车企发布固态电池量产计划",
  "need_review": true,
  "__interrupt__": [
    {
      "id": "786588a50520367a54d83a65e8d62f76",
      "value": {
        "stage": "outline",
        "title": "大纲审核",
        "content": "```markdown\n## 开头段\n...",
        "options": ["pass", "modify", "reject"]
      }
    }
  ]
}
```

第 3 步返回时 `__interrupt__` 换成第二个断点（终审），再 `resume` 一次就结束。
最终返回的 state 里没有 `__interrupt__`，`final_article` 有值。

---

## 2. 核心概念

| 概念 | 说明 | 类比 |
| --- | --- | --- |
| **Assistant** | 一个已注册的图实例，`graph_id` 就是图名（`article` / `music`） | 一个"应用" |
| **Thread** | 一次会话 / 一个任务，所有中间状态（checkpoint）挂在它下面 | 一次"对话" |
| **Run** | 在线程上的一次执行，会跑到结束或断点 | 一次"请求" |
| **State** | 图的全部业务字段，读写都通过它 | 一个"上下文对象" |
| **Interrupt** | 图内 `interrupt()` 主动暂停，把内容交给调用方 | 一个"审批弹窗" |
| **Resume** | 用 `command.resume` 把审核结果送回断点，图继续跑 | "点了确定" |
| **Checkpoint** | 每一步的状态快照，支持回滚、重放、断点续跑 | 一次"存档" |

**关键心智模型**：一次 run 可能返回多次。每遇到 `__interrupt__` 就停一次，你提交决定后
再发一次 run（带 `command`）继续，直到返回里没有 `__interrupt__` 才算真正跑完。

### 两个图

| graph_id | assistant_id | 用途 | 断点 |
| --- | --- | --- | --- |
| `article` | `32aed36f-890f-510f-89d2-3657bb96acbd` | 新闻事件 → 多平台文章 | 大纲审核、终审（2 个） |
| `music` | `d27ed9c9-2dd9-50ad-be68-861197e7f41c` | 创作需求 → 歌词 → 音频 | 歌词确认（1 个，可选） |

两个 ID 是**固定**的（服务首次启动时按 `aegra.json` 自动注册，写进了 Postgres 的
`assistant` 表）。必须传 UUID，**不能用 `graph_id` 当 `assistant_id`**——实测传
`"assistant_id": "article"` 会直接 404。换环境后 ID 可能变，稳妥做法是启动时拉一次：

```bash
curl -s --cacert agent/root.crt https://api-agent.alsoapp.com/assistants \
  | python -c 'import sys,json;[print(a["graph_id"], a["assistant_id"]) for a in json.load(sys.stdin)["assistants"]]'
# article 32aed36f-890f-510f-89d2-3657bb96acbd
# music   d27ed9c9-2dd9-50ad-be68-861197e7f41c
```

---

## 3. 三个调用模式

### 3.1 同步等待 `POST /threads/{thread_id}/runs/wait`

最省事：请求一直挂着，直到图跑完或撞到断点，直接把最终 state 返回。

```bash
POST /threads/{thread_id}/runs/wait
{
  "assistant_id": "...",
  "input": { ... }            # 首次运行
}
# 或
{
  "assistant_id": "...",
  "command": {"resume": {"decision": "pass"}}   # 断点续跑
}
```

- ✅ 返回即结果，无需轮询
- ⚠️ 长任务会占着连接。article 完整跑一次约 5–7 分钟，music 到歌词断点约 5 分钟
- ⚠️ **中途断开连接，服务端会取消这次 run**（`on_disconnect` 默认 `cancel`）。
  用 curl 调试时别 Ctrl+C，超时时间给足

### 3.2 异步 + 轮询 `POST /threads/{thread_id}/runs`

立即返回 `Run` 对象（`status=pending`），自己轮询进度。

```bash
# 发起
POST /threads/{thread_id}/runs
{"assistant_id": "...", "input": {...}}
# → {"run_id": "77490d66-...", "status": "pending", ...}

# 轮询（建议 2–5 秒一次）
GET /threads/{thread_id}/runs/{run_id}
# → {"run_id": "...", "status": "interrupted", "output": {...}, ...}

# 或者看线程当前状态（更直观，含 next / interrupts）
GET /threads/{thread_id}/state
```

`Run.output` 的结构与 `wait` 的返回**完全一致**：中断时是 state + `__interrupt__`，
成功时是最终 state（没有 `__interrupt__`）。

`Run.status` 取值：

| 状态 | 含义 | 下一步 |
| --- | --- | --- |
| `pending` | 已入队 | 继续轮询 |
| `running` | 执行中 | 继续轮询 |
| `interrupted` | 停在断点 | 读 `state.interrupts`，提交 `resume` |
| `success` | 正常结束 | 读 `output` / `state.values` |
| `error` | 执行出错 | 读 `error_message` |
| `timeout` | 超时 | 可 `resume` 或重跑 |

推荐：**前端轮询用这个模式**，避免一个 HTTP 连接挂 8 分钟被中间层（Nginx / Cloudflare）
掐断。

### 3.3 流式 `POST /threads/{thread_id}/runs/stream`

返回 SSE，能实时看到节点进度和中间产物，适合聊天式界面。

```bash
POST /threads/{thread_id}/runs/stream
{
  "assistant_id": "...",
  "input": {...},
  "stream_mode": ["values", "updates"]
}
```

响应（实测）：

```
event: metadata
data: {"run_id":"04cdf81b-7e55-4e8f-8584-12d2d1c36c6e","attempt":1}
id: 04cdf81b-7e55-4e8f-8584-12d2d1c36c6e_event_1

event: values
data: {"event_title":"...","event_summary":"...","need_review":true}
id: 04cdf81b-..._event_2

event: updates
data: {"generate_outline":{"outline":"```markdown\n## 开头段..."}}
id: 04cdf81b-..._event_3

: heartbeat

event: updates
data: {"__interrupt__":[{"id":"591946a6...","value":{"stage":"outline",...}}]}
id: 04cdf81b-..._event_6

event: end
data: {"status":"interrupted"}
id: 04cdf81b-..._event_7
```

| 事件 | data 内容 |
| --- | --- |
| `metadata` | `{"run_id": ..., "attempt": 1}` |
| `values` | 完整 state（每次节点执行后一份） |
| `updates` | 单个节点的增量，键是节点名；断点事件键是 `__interrupt__` |
| `messages` | LLM token 流（需要 `stream_mode: ["messages"]`） |
| `error` | `{"error": ..., "message": ...}` |
| `end` | `{"status": "success" \| "interrupted" \| ...}` |
| `: heartbeat` | 注释行，保活用，忽略即可 |

`stream_mode` 可选：`values` / `updates` / `messages` / `debug` / `custom`，可传数组同时开多个。
每行都有 `id`（`<run_id>_event_<n>`），断线重连时可带 `Last-Event-ID` 续传。

> 流式请求同样受"客户端断开即取消"约束。若只想订阅不想持有长连接，可用
> `GET /threads/{thread_id}/runs/{run_id}/stream` 连一个**已在运行**的 run。

---

## 4. article 图（文章生成）

### 4.1 输入字段

`input` 就是初始 state，字段如下（全部可选，但**前四个决定质量**）：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `event_title` | string | 建议 | 事件标题 |
| `event_summary` | string | 建议 | 事件摘要，1–3 句 |
| `source_contents` | string[] | 建议 | 已采集的正文素材，每项一段 |
| `source_urls` | string[] | 否 | 溯源链接，写进质检环节 |
| `need_review` | bool | 否 | `true` 走人工审核（默认），`false` 全自动 |

```json
{
  "assistant_id": "32aed36f-890f-510f-89d2-3657bb96acbd",
  "input": {
    "event_title": "某新能源车企发布固态电池量产计划",
    "event_summary": "该车企宣布2027年实现固态电池小批量装车，能量密度提升至400Wh/kg。",
    "source_contents": [
      "在今日举行的技术发布会上，该公司CTO表示固态电池中试线已贯通，2027年小批量装车。"
    ],
    "source_urls": ["https://example.com/news/1"],
    "need_review": true
  }
}
```

### 4.2 流程

```
generate_outline        生成大纲
      ↓
human_review_outline    ★ 断点1：大纲审核（pass / modify / reject）
      ↓ pass                    ↓ modify              ↓ reject
generate_draft          re_generate_outline ──┐        结束
      ↓                       ↑_______________|
generate_multi_platform 多平台版本（公众号/百家/头条/小红书/口播/标题/封面）
      ↓
auto_check              自动质检（幻觉、风险）
      ↓
human_final_review      ★ 断点2：终审（pass / reject）
      ↓
     END
```

`need_review=false` 时两个断点都会自动通过，一次跑完。

### 4.3 断点与 resume

**断点 1：大纲审核**

```json
{
  "stage": "outline",
  "title": "大纲审核",
  "content": "<Markdown 格式的大纲>",
  "options": ["pass", "modify", "reject"]
}
```

```json
{"assistant_id": "...", "command": {"resume": {"decision": "pass"}}}
{"assistant_id": "...", "command": {"resume": {"decision": "modify", "suggest": "多加一节成本分析"}}}
{"assistant_id": "...", "command": {"resume": {"decision": "reject", "suggest": "选题不合适"}}}
```

- `pass` → 进入母稿生成
- `modify` → 按 `suggest` 重写大纲，**再次回到本断点**（会收到新的 `__interrupt__`）
- `reject` → 直接结束，`final_article` 为空

**断点 2：终审**

```json
{
  "stage": "final",
  "title": "终审",
  "content": "## 质检报告\n...\n\n---\n\n## 母稿\n...",
  "options": ["pass", "reject"]
}
```

```json
{"assistant_id": "...", "command": {"resume": {"decision": "pass"}}}
{"assistant_id": "...", "command": {"resume": {"decision": "reject"}}}
```

终审只有 `pass` / `reject`；传 `modify` 会被按 `reject` 处理（fail-closed）。
`pass` 时 `final_article` = 母稿。

> `resume` 的值也支持纯字符串（CLI 兼容）：`{"command": {"resume": "pass"}}`。
> 但**任何非法值都会被当成 reject**，前端请务必传 dict 并校验。

### 4.4 输出字段

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `outline` | string | 最终大纲（Markdown） |
| `outline_review` | string | 大纲审核结果：`pass` / `modify` / `reject` |
| `modify_suggest` | string | 修改意见 |
| `draft` | string | 母稿（Markdown 正文） |
| `multi_platform` | object | 多平台版本，见下表 |
| `check_report` | string | 自动质检报告 |
| `final_review` | string | 终审结果 |
| `final_article` | string | **定稿正文**，前端展示/落库用这个 |

`multi_platform` 的键（每个都是 Markdown 字符串，`title_list` 是数组）：

| 键 | 内容 |
| --- | --- |
| `official` | 微信公众号版（1200–2000 字，深度长文） |
| `baijia` | 百家号版（1000–1500 字，搜索适配，短段落） |
| `toutiao` | 今日头条版（900–1400 字，口语化、钩子前置） |
| `xiaohongshu` | 小红书笔记（300 字内，带 emoji 和话题标签） |
| `script` | 短视频口播脚本（60–90 秒） |
| `title_list` | 5 个备选标题（string[]） |
| `cover_prompt` | 封面 AI 绘图提示词 |

---

## 5. music 图（音乐生成）

### 5.1 输入字段

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `user_input` | string | **是** | 创作需求，自然语言描述 |
| `song_id` | string | 否 | 作品标识，只用于日志/展示；**产物目录按 `thread_id` 生成**，不再依赖它 |
| `title` | string | 否 | 初始标题，不给则由模型起名 |
| `instrumental` | bool | 否 | `true` 生成纯音乐，默认 `false` |
| `need_review` | bool | 否 | `true` 在生成音频前暂停确认歌词，默认 `false` |

```json
{
  "assistant_id": "d27ed9c9-2dd9-50ad-be68-861197e7f41c",
  "input": {
    "song_id": "song-2026-001",
    "user_input": "写一首关于南方梅雨季的民谣，温柔、怀旧，副歌要有一句能记住的意象",
    "title": "梅雨",
    "instrumental": false,
    "need_review": true
  }
}
```

### 5.2 流程

```
planning        阶段1：需求解析 → creation_spec（题材/情绪/曲风/结构）
    ↓
lyrics          阶段2：分段歌词
    ↓
polish          阶段3：歌词润色 + 旋律演唱设计
    ↓
human_review    ★ 断点：歌词确认（need_review=true 才有）
    ↓ pass
music_prompt    阶段4：ACE-Step 制作方案（英文 style / 时长 / 模型）
    ↓
music_generation 阶段5：提交生成任务 → 轮询 → 下载音频
    ↓
   END
```

`need_review=false`（默认）时不停，一路生成音频。

### 5.3 断点与 resume

```json
{
  "stage": "review",
  "title": "歌词确认",
  "content": "歌曲：雨巷江南\n\n[前奏]\n...",
  "options": ["pass", "reject"]
}
```

```json
{"assistant_id": "d27ed9c9-...", "command": {"resume": {"decision": "pass"}}}
{"assistant_id": "d27ed9c9-...", "command": {"resume": {"decision": "reject", "suggest": "副歌太弱"}}}
```

- `pass` → 进入制作方案与音频生成（**会真实消耗音乐生成额度**）
- `reject` → 结束，不出音频

### 5.4 输出字段

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `planning` | object | 阶段1 结构化结果，含 `creation_spec` |
| `lyrics` | object | 阶段2 分段歌词，`song` 里是 `{title, lyrics}` |
| `polished` | object | 阶段3 润色结果 |
| `music_plan` | object | 阶段4 制作方案 |
| `review_decision` | string | 审核结果 |
| `music_result` | object | **最终产物**，见下表 |

`music_result`：

| 字段 | 说明 |
| --- | --- |
| `task_id` | ACE-Step 任务 ID |
| `model` | 使用的模型名 |
| `status` | `completed` |
| `audio_url` | 远端音频 URL（可能带签名，会过期） |
| `audio_path` | **容器内**文件路径，如 `/app/data/music/outputs/<thread_id>/<run_id>/music/final_song.wav` |
| `output_key` | 本次运行的目录键，等于 `run_key`（兼容旧字段名） |
| `thread_key` | 会话目录键，等于 `thread_id` |
| `run_key` | 执行目录键，等于本次 `run_id`（Aegra 注入；本地无 run_id 时为随机 12 位） |
| `output_dir` | 产物目录（容器内绝对路径） |
| `duration` | 时长（秒） |
| `title` | 歌曲标题 |
| `prompt` | 实际使用的英文 style 提示词 |

> ⚠️ **音频取不到是当前最大的使用障碍**：`audio_path` 是容器内路径，API 没有下载接口。
> 文件实际落在宿主机 `${MUSIC_DATA_DIR:-./data}/music/outputs/<thread_id>/<run_id>/music/`。
> 目录按 `thread_id` + `run_id` 两级隔离：同一线程多次 run 互不覆盖，即使两次
> 参数不同也不会撞 `music_task.json` 的指纹检查；同一 run 重入仍复用同一目录，
> 断点续跑能力保留。
> 要么由运维从宿主机取，要么给服务加一个静态文件路由（如 `/files/{path}`），
> 要么直接用 `audio_url`（远端地址，但会过期）。需要的话可以补一个下载接口。

---

## 6. 接口清单

### 线程

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/threads` | 创建线程 |
| `GET` | `/threads/{thread_id}` | 线程详情 |
| `PATCH` | `/threads/{thread_id}` | 改 metadata |
| `DELETE` | `/threads/{thread_id}` | 删除线程（含所有 checkpoint） |
| `POST` | `/threads/search` | 条件搜索（分页） |
| `POST` | `/threads/prune` | 批量清理（按时间/状态） |

### 运行

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/threads/{thread_id}/runs` | 发起运行（异步） |
| `POST` | `/threads/{thread_id}/runs/wait` | 发起并等待结果 |
| `POST` | `/threads/{thread_id}/runs/stream` | 发起并流式返回 |
| `GET` | `/threads/{thread_id}/runs` | 该线程的运行列表 |
| `GET` | `/threads/{thread_id}/runs/{run_id}` | 单个运行详情 |
| `GET` | `/threads/{thread_id}/runs/{run_id}/stream` | 订阅运行中的流 |
| `GET` | `/threads/{thread_id}/runs/{run_id}/join` | 等待运行结束 |
| `POST` | `/threads/{thread_id}/runs/{run_id}/cancel` | 取消运行 |

### 状态

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/threads/{thread_id}/state` | 当前状态（含 `next` / `interrupts`） |
| `POST` | `/threads/{thread_id}/state` | 手动改状态（跳过节点/注入值） |
| `GET` | `/threads/{thread_id}/history` | 历史 checkpoint 列表 |
| `GET` | `/threads/{thread_id}/state/{checkpoint_id}` | 指定 checkpoint 的状态 |
| `POST` | `/threads/{thread_id}/state/checkpoint` | 同上（POST 版） |

### 无状态运行（不建线程）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/runs/wait` | 一次性跑完，默认跑完即删线程 |
| `POST` | `/runs/stream` | 同上，流式 |

> 无状态模式**不能做 HITL 审核**（断点后线程就没了）。带 `need_review=true` 的调用
> 必须走 `/threads/{id}/runs/*`。

### Assistant / 运维

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/assistants` | 列出所有图实例 |
| `GET` | `/assistants/{assistant_id}` | 单个详情 |
| `GET` | `/assistants/{assistant_id}/graph` | 图结构（节点/边） |
| `GET` | `/assistants/{assistant_id}/schemas` | 输入输出 JSON Schema |
| `GET` | `/health` | 依赖健康（DB / checkpointer / store） |
| `GET` | `/live` | 存活探测（不依赖 DB） |
| `GET` | `/ready` | 就绪探测 |
| `GET` | `/info` | 服务版本信息 |

---

## 7. 关键接口详解

### 7.1 创建线程

```
POST /threads
```

```json
{
  "metadata": {"user_id": "u_123", "biz_id": "task_456"},
  "threadId": "可选，客户端指定 ID（幂等创建）",
  "ifExists": "raise"
}
```

响应：

```json
{
  "thread_id": "d7d6b117-a447-470d-8fa7-79cdcc576432",
  "status": "idle",
  "metadata": {"owner": "anonymous", "user_id": "u_123", "graph_id": null, "thread_name": ""},
  "user_id": "anonymous",
  "created_at": "2026-12-08T02:46:19.942644Z",
  "updated_at": "2026-12-08T02:46:19.942644Z"
}
```

- `threadId` 自定 ID + `ifExists: "do_nothing"` 可以做**幂等创建**，适合业务侧已有任务 ID 的场景
- `metadata` 可以塞任意业务字段，后续用 `/threads/search` 按 metadata 过滤
- 线程状态：`idle` / `busy` / `interrupted` / `error`

### 7.2 发起运行（异步）

```
POST /threads/{thread_id}/runs
```

```json
{
  "assistant_id": "32aed36f-...",
  "input": {"event_title": "...", "need_review": true},
  "config": {"configurable": {"thread_id": "..."}},
  "multitask_strategy": "reject",
  "webhook": "https://your.app/callback",
  "metadata": {"tenant": "acme"}
}
```

常用参数：

| 参数 | 说明 |
| --- | --- |
| `input` | 初始 state。**续跑时可省略** |
| `command` | 断点续跑：`{"resume": ...}`；或改状态：`{"update": {...}}` |
| `multitask_strategy` | 同线程并发策略：`reject`（默认，报 409）/ `enqueue` / `interrupt` / `rollback` |
| `webhook` | 跑完 POST 回调（需服务端配白名单，否则 422） |
| `metadata` | 写进 OTEL trace 的属性，便于观测 |
| `checkpoint_id` | 从指定 checkpoint 重跑 |
| `durability` | checkpoint 落盘时机：`sync` / `async` / `exit` |

### 7.3 等待运行（同步）

```
POST /threads/{thread_id}/runs/wait
```

请求体同 7.2，**响应是 state 本体**（不是 `Run` 对象）：

```json
{
  "event_title": "...",
  "outline": "...",
  "draft": "...",
  "__interrupt__": [{"id": "...", "value": {...}}]
}
```

- 有 `__interrupt__` → 停在断点，需 `resume`
- 无 `__interrupt__` → 已结束，读业务字段

> ⚠️ **执行出错时 HTTP 仍是 200**，body 变成 `{"__error__": {"error": "Error", "message": "..."}}`。
> 这是 Aegra 的既有行为（run 失败但接口没失败）。前端务必判断：
>
> ```js
> if (data.__error__) throw new Error(data.__error__.message);
> ```
>
> 同理，异步模式要看 `Run.status === "error"` + `Run.error_message`，不能只看 HTTP 码。

### 7.4 断点续跑

```
POST /threads/{thread_id}/runs/wait
```

```json
{
  "assistant_id": "32aed36f-...",
  "command": {"resume": {"decision": "pass", "suggest": ""}}
}
```

注意：

- **不要传 `input`**，传了会被当成新输入
- 线程必须处于 `interrupted` 状态，否则返回 **400** `Cannot resume: thread is not in interrupted state`
- 判断依据：`GET /threads/{id}/state` 的 `interrupts` 非空

### 7.5 查询线程状态

```
GET /threads/{thread_id}/state
```

```json
{
  "values": {"event_title": "...", "outline": "...", "draft": "..."},
  "next": ["generate_multi_platform"],
  "tasks": [{"id": "...", "name": "generate_multi_platform", "interrupts": []}],
  "interrupts": [{"id": "...", "value": {"stage": "outline", "options": ["pass"]}}],
  "metadata": {"step": 3},
  "checkpoint": {"thread_id": "...", "checkpoint_ns": "", "checkpoint_id": "1ef4..."},
  "checkpoint_id": "1ef4...",
  "created_at": "2026-12-08T02:47:01Z"
}
```

| 字段 | 用途 |
| --- | --- |
| `values` | 全部业务字段 |
| `next` | 下一步要执行的节点名（空数组 = 已结束） |
| `interrupts` | **非空 = 正在等人工**，`value` 就是断点内容 |
| `checkpoint_id` | 可用于回滚 / 从历史重跑 |

### 7.6 手动改状态

```
POST /threads/{thread_id}/state
```

```json
{
  "values": {"outline": "我手动写的大纲"},
  "as_node": "generate_outline"
}
```

`as_node` 让服务把这次更新当成"某节点刚执行完"，从而决定下一步走向。适合
**跳过 LLM 直接喂数据**、**修正模型输出**、**恢复异常中断的任务**。

### 7.7 历史与回滚

```
GET /threads/{thread_id}/history?limit=20
```

返回 `ThreadState[]`（每个 checkpoint 一份）。拿到某个 `checkpoint_id` 后：

```json
{"assistant_id": "...", "checkpoint_id": "1ef4...", "input": null}
```

即可从那个点重跑（配合 `command.update` 改掉错误输入）。

### 7.8 取消运行

```
POST /threads/{thread_id}/runs/{run_id}/cancel?action=interrupt
```

`action`：`interrupt`（默认，保留现场，可 resume）/ `cancel`（终止）。

---

## 8. 错误码与排查

响应格式统一：

```json
{"error": "bad_request", "message": "Cannot resume: thread is not in interrupted state", "details": null}
```

| 状态码 | error | 常见原因 |
| --- | --- | --- |
| `400` | `bad_request` | resume 时线程不在断点；`command` 结构不对 |
| `404` | `not_found` | thread_id / run_id / assistant_id 不存在 |
| `409` | `conflict` | 同线程已有 run 在跑（`multitask_strategy=reject`）；thread 已存在且 `ifExists=raise` |
| `422` | `validation_error` | 请求体字段类型不对；`select` 参数暂不支持；webhook 未过白名单 |
| `500` | `internal_error` | 图内节点抛异常，看 `run.error_message` 和容器日志 |
| `503` | `unavailable` | DB / checkpointer 不可用，`GET /health` 会给出具体项 |

**特例**：`/runs/wait` 和 `/runs/stream` 在图执行失败时**不会返回非 2xx**：

- `wait` → HTTP 200，body 为 `{"__error__": {"error": "...", "message": "..."}}`
- `stream` → 先发 `event: error`，再发 `event: end`（`{"status": "error"}`）

### 实测过的坑

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `400 Cannot resume` | 上一次 run 还在跑，或已结束 | 先 `GET /state` 看 `interrupts` 是否非空 |
| run 一直 `running` 不动 | 客户端断开后 run 被取消，但状态未及时刷新；或 LLM 调用卡住 | `cancel` 一次让状态落定；检查 `LLM_READ_TIMEOUT` |
| `wait` 卡住最后超时 | article 全流程 5–7 分钟，中间层默认 60s 超时 | 改异步轮询或流式；Nginx 调 `proxy_read_timeout` |
| music 返回 `audio_path` 但拿不到文件 | 容器内路径，无下载接口 | 见 5.4 的说明 |
| `curl: (60) SSL certificate problem` | 企业自签证书 | 加 `--cacert agent/root.crt` |

---

## 9. 客户端示例

### Python（httpx）

```python
import httpx

BASE = "https://api-agent.alsoapp.com"
ARTICLE = "32aed36f-890f-510f-89d2-3657bb96acbd"
MUSIC = "d27ed9c9-2dd9-50ad-be68-861197e7f41c"

# 企业自签证书：传 CA 文件；公共证书则去掉 verify 参数
client = httpx.Client(base_url=BASE, verify="agent/root.crt", timeout=900)


def start_article(payload: dict) -> tuple[str, dict]:
    """建线程并跑到第一个断点，返回 (thread_id, state)。"""
    tid = client.post("/threads", json={"metadata": {"biz": "article"}}).json()["thread_id"]
    state = client.post(
        f"/threads/{tid}/runs/wait",
        json={"assistant_id": ARTICLE, "input": payload},
    ).json()
    return tid, state


def resume(tid: str, decision: str, suggest: str = "", assistant: str = ARTICLE) -> dict:
    """提交审核决定，返回新的 state（可能又带 __interrupt__）。"""
    return client.post(
        f"/threads/{tid}/runs/wait",
        json={
            "assistant_id": assistant,
            "command": {"resume": {"decision": decision, "suggest": suggest}},
        },
    ).json()


def run_article_to_end(payload: dict) -> dict:
    """自动审核，一路跑到定稿。"""
    tid, state = start_article(payload)
    while state.get("__interrupt__"):
        stage = state["__interrupt__"][0]["value"]["stage"]
        # 这里接人工审核；示例直接通过
        state = resume(tid, "pass")
        print(f"[{stage}] 已通过")
    return state


if __name__ == "__main__":
    final = run_article_to_end({
        "event_title": "某新能源车企发布固态电池量产计划",
        "event_summary": "2027 年小批量装车，能量密度 400Wh/kg。",
        "source_contents": ["CTO 表示中试线已贯通。"],
        "source_urls": ["https://example.com/news/1"],
        "need_review": True,
    })
    print(final["final_article"][:200])
    print(list(final["multi_platform"]))
```

### Python 异步轮询（推荐生产用）

```python
import asyncio
import httpx

async def run_and_poll(client: httpx.AsyncClient, tid: str, payload: dict, assistant: str):
    run = (await client.post(
        f"/threads/{tid}/runs",
        json={"assistant_id": assistant, "input": payload},
    )).json()
    rid = run["run_id"]

    while True:
        await asyncio.sleep(3)
        r = (await client.get(f"/threads/{tid}/runs/{rid}")).json()
        if r["status"] in ("success", "error", "timeout"):
            return r
        if r["status"] == "interrupted":
            st = (await client.get(f"/threads/{tid}/state")).json()
            return {"status": "interrupted", "interrupt": st["interrupts"][0]["value"]}
```

### JavaScript（fetch + SSE）

```javascript
const BASE = "https://api-agent.alsoapp.com";
const ARTICLE = "32aed36f-890f-510f-89d2-3657bb96acbd";

// 建线程
const thread = await fetch(`${BASE}/threads`, {
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: "{}",
}).then((r) => r.json());

// 流式发起（用 fetch 读 SSE，EventSource 不支持 POST）
const resp = await fetch(`${BASE}/threads/${thread.thread_id}/runs/stream`, {
  method: "POST",
  headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
  body: JSON.stringify({
    assistant_id: ARTICLE,
    input: { event_title: "...", event_summary: "...", source_contents: ["..."], need_review: true },
    stream_mode: ["values", "updates"],
  }),
});

const reader = resp.body.getReader();
const decoder = new TextDecoder();
let buf = "";
while (true) {
  const { done, value } = await reader.read();
  if (done) break;
  buf += decoder.decode(value, { stream: true });
  const chunks = buf.split("\n\n");
  buf = chunks.pop() ?? "";
  for (const chunk of chunks) {
    const ev = /^event: (.+)$/m.exec(chunk)?.[1];
    const data = /^data: (.+)$/m.exec(chunk)?.[1];
    if (!ev || !data) continue;
    if (ev === "updates") {
      const payload = JSON.parse(data);
      if (payload.__interrupt__) {
        // 断点：把 payload.__interrupt__[0].value 交给审核 UI
        console.log("待审核：", payload.__interrupt__[0].value);
      }
    }
    if (ev === "end") console.log("结束：", JSON.parse(data));
  }
}

// 提交审核
await fetch(`${BASE}/threads/${thread.thread_id}/runs/wait`, {
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify({ assistant_id: ARTICLE, command: { resume: { decision: "pass" } } }),
});
```

---

## 10. 生产环境注意事项

### 超时

| 环节 | 参考耗时 | 说明 |
| --- | --- | --- |
| article 大纲 | 20–40s | 1 次 LLM |
| article 母稿 | 40–90s | 1 次 LLM |
| article 多平台版本 | 2–3 分钟 | 7 个平台并发调用（每个字段单独一次） |
| article 质检 | 30–60s | 1 次 LLM |
| article 全流程 | 约 5 分钟 | 实测 301s（`need_review=false`） |
| music 到歌词断点 | 约 5 分钟 | 实测 313s，3 次 LLM |
| music 音频生成 | 1–10 分钟 | 取决于 ACE-Step 队列，`MUSIC_TIMEOUT` 默认 1800s |

所以：**不要用同步 `wait` 做前端请求**。前端用「异步 run + 轮询」，或 SSE。

### 连接与并发

- `on_disconnect` 默认 `cancel`：浏览器关页面、curl Ctrl+C 都会取消 run。
  长任务建议传 `"on_disconnect": "continue"`。
- 同一线程同时只允许一个 run。默认 `multitask_strategy=reject` 会返回 409；
  需要排队就传 `enqueue`。
- 反向代理要放开长连接：Nginx `proxy_read_timeout 900s; proxy_buffering off;`
  （SSE 必须关 buffering）。

### 数据

- 线程和 checkpoint 存在 Postgres，**不会自动清理**。生产建议用
  `POST /threads/prune` 定期清，或给 thread 配 `ttl`。
- 若 Postgres 前面是 pgbouncer（6432 端口），必须是 **session 池模式**，
  `transaction` 模式会报 `prepared statement already exists`。
- 音频落在 `data/music/outputs/<thread_id>/<run_id>/music/`（每次 run 一个目录），
  注意磁盘增长；清理时可按 `thread_id` 整目录删除。

### 安全

- 现在**无鉴权**，务必在网关加访问控制。
- `AUTH_TYPE` 只支持 `noop` 和 `custom`（自定义模块，见 Aegra 文档），没有内置 JWT。
- 线程之间没有用户隔离，`metadata.user_id` 只是标签，不是权限边界。多租户场景
  要在网关层做隔离或每租户独立部署。

### 模型输出上限（运维相关）

这条对调用方无感，但改代码/调参时必须知道：

- 网关的 `aim-1` 是**推理模型**，`reasoning_content` 也计入 `max_tokens`。
- 网关硬上限 **16384**（传 32768 直接返回 400 `max_tokens参数非法`），
  而不传时默认额度只有约 1k token。
- `.env` 的 `LLM_MAX_TOKENS` 默认 16384，由 `ChatOpenAI(max_tokens=...)` 显式传入。
- **长输出必须拆多次调用**：一次要求 6000+ 字时，额度会被推理吃光，
  `finish_reason=length` 且 `content` 为空，表现为「模型返回空内容」。
  `multi_platform` 就是拆成 7 个字段各调一次（4 路并发，约 2–3 分钟）。

### 可观测

- `POST /runs` 的 `metadata` 会写进 OTEL trace 属性（`langfuse.trace.metadata.*`），
  适合带 `tenant` / `feature` / `env`。
- 容器日志是 UTC。要看北京时间，`docker logs -f --timestamps` 后自行换算，
  或在 compose 里挂 `TZ=Asia/Shanghai`（仅影响部分库，Aegra 自身日志是硬编码 UTC）。
