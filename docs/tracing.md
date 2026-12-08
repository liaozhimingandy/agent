# 链路追踪设计（可替换组件）

> 目标：现在用 LangSmith，将来可能换 Langfuse / OpenTelemetry / Phoenix。
> **换后端时只改一个适配器文件 + 一个环境变量，图业务代码零改动。**

代码位置：`agent/common/tracing/`（约 1200 行，含注释）。

---

## 0. 一句话结论

追踪层是**自己的**一层，不是 LangSmith 的薄包装：

```
图节点（业务）  →  common.tracing 抽象  →  Exporter 适配器  →  LangSmith / Langfuse / OTLP
                  ↑ 采样、脱敏、额度、熔断、属性注入都在这一层
```

业务代码只允许 `from common.tracing import span, trace_run`。
`langsmith` / `langfuse` / `opentelemetry` 的 import 全部锁在 `exporters/` 目录内，
`grep -rn "langsmith" agent/` 的结果里不应该出现 `article/` 或 `music/`。

---

## 1. 分层与职责

| 模块 | 职责 | 谁会用 |
| --- | --- | --- |
| `contract.py` | `TraceData` / `SpanData` / `Exporter` 协议，与厂商无关 | 适配器实现者 |
| `context.py` | 从 `RunnableConfig` 提取 thread_id / user / 优先级 / 强制标记 | 注入点 |
| `session.py` | span 树累积、trace 快照、空闲收尾 | 内核 |
| `policy.py` | head + tail 采样、额度守卫、上报熔断 | 内核 |
| `sanitize.py` | 键名黑名单、值模式脱敏、长文本截断 | 内核 |
| `reporter.py` | 有界队列 + 单后台线程，永不阻塞业务 | 内核 |
| `exporters/` | noop / jsonl / langsmith / otel | 换后端时只动这里 |
| `instrument.py` | 节点包装器 + 函数式 API | 图装配、业务 |

### 注入点只有 3 个（这是"零侵入"的关键）

| 位置 | 拿到什么 | 改动量 |
| --- | --- | --- |
| `common/builder.py` | 每个图节点包一层 `instrument_node` | 1 行（已改） |
| `common/llm.py` | 每次 LLM 调用一个 `llm.invoke` span（含 token 用量） | 1 处（已改） |
| `common/runtime.py` | 显式 `trace_run` 边界（脚本/worker 路径） | 1 处（已改） |

外部 IO 想单独一个 span（如 ACE-Step），在**调用处**写一行 `with span(...)` 即可 ——
它调用的仍是抽象层，不是 `@traceable`。目前只有 `music/nodes.py` 一处。

---

## 2. ① 抽象接口

### 2.1 数据契约

```python
@dataclass(slots=True)
class SpanData:
    span_id: str; parent_id: str | None
    name: str; kind: str                    # node / llm / http / tool / review / run
    start_ns: int; end_ns: int
    status: str                             # ok / error / interrupted / cancelled
    attributes: dict[str, Any]              # 指标与元数据，已脱敏（→ extra.metadata）
    inputs: dict[str, Any] | None           # 输入内容，已脱敏 + 预算裁剪
    outputs: dict[str, Any] | None          # 输出内容，已脱敏 + 预算裁剪
    events: list[dict[str, Any]]
    error: str | None

@dataclass(slots=True)
class TraceData:
    trace_id: str; key: str; name: str; status: str
    started_ns: int; ended_ns: int
    run_id: str; thread_id: str; user_id: str; graph_id: str; env: str
    tags: list[str]; spans: list[SpanData]
    inputs: dict[str, Any] | None           # 由 span 推导：入口输入 / 出口输出
    outputs: dict[str, Any] | None
    sampled: bool; sample_reason: str; forced: bool; dropped_spans: int
```

**属性与 IO 是两类东西，不要混**：

| | `attributes` | `inputs` / `outputs` |
| --- | --- | --- |
| 内容 | token 数、模型名、状态码、节点名 | state、提示词、模型回复、响应体 |
| 特征 | 扁平、小、可聚合、可建索引 | 结构化、大、需脱敏与预算控制 |
| LangSmith | `extra.metadata` | `inputs` / `outputs` |
| OTel | span attributes | `input.value` / `output.value` |

混在一起会导致两个后果：指标被大文本淹没（聚合查询变慢），或者大文本被当成标签建索引（额度爆炸）。

`trace_id` 的取值有讲究：**run_id 是 UUID 时直接复用其 32 位十六进制**。
这样换到 OTel / Langfuse 后，按 run_id 派生的 trace 与本层 trace 是同一个 id，
历史数据可以跨系统关联（Aegra 的 `RunIdAwareIdGenerator` 也是这个规则）。

### 2.2 后端契约

```python
class Exporter(Protocol):
    name: str
    def export(self, trace: TraceData) -> None: ...
    def flush(self, timeout: float | None = None) -> None: ...
    def close(self) -> None: ...
```

三条硬约定：

1. `export` 可以在任意线程被调用，**不要依赖调用方线程状态**；
2. 失败**直接抛**，由上报器统一计数并熔断 —— 适配器自己吞异常会让"上报挂了"变成静默事故；
3. 适配器**不做重试**，重试/退避/熔断属于上报器，换后端时行为一致。

### 2.3 业务侧 API（全部就这些）

```python
from common.tracing import span, trace_run

# 1) 给外部 IO 打一个 span（可选，非必须）
with span("ace_step.generate", kind="http", duration=30) as sp:
    sp.set_attribute("music.task_id", task_id)   # 指标
    sp.set_inputs({"prompt": style, "lyrics": lyrics})   # 内容（可选）
    sp.set_outputs(result)

# 2) 自己控制执行边界时（CLI / worker），显式界定一条 trace
with trace_run("batch.run", graph_id="article", thread_id=tid):
    ...
```

节点 span、LLM span **不需要业务写任何代码**，由注入点自动产生（节点的 `state`
与返回的 update、LLM 的 messages 都会自动落到 `inputs` / `outputs`）。

---

## 3. ② LangSmith 适配器

实现：`exporters/langsmith.py`，约 130 行。

### 3.1 为什么是"收尾后重建"而不是"边跑边发"

本层要做 tail-based 采样：只有 error / interrupt 才翻案上报。
边跑边发等于先付流量再决定要不要，所以先缓冲，收尾时重建调用树一次性投递：

```python
root = RunTree(id=uuid(trace.trace_id), name=trace.name, run_type="chain",
               inputs=trace.inputs, client=client, project_name=project,
               extra={"metadata": trace.attributes()})
for span in trace.spans:                       # 已按 start_ns 排序
    parent = nodes.get(span.parent_id) or root
    child = parent.create_child(name=span.name, run_type=..., run_id=uuid(span.span_id),
                                inputs=span.inputs, extra={"metadata": span.attributes})
    child.end(outputs=span.outputs, error=span.error, events=..., status=...)
root.end(outputs=trace.outputs)
root.post(exclude_child_runs=False)            # 递归投递，一条 trace 一次往返
```

要点：

- 用 `RunTree.create_child` 建树，**不手写 `dotted_order`**（内部格式，升级易坏）；
- `auto_batch_tracing=False`：批量语义由本层上报线程负责，避免 SDK 再起一条队列；
- `timeout_ms=10_000` + **关闭 SDK 自带重试**（`Retry(total=False)`）：
  后端不可达时单条 trace 会立刻失败并交给熔断器，而不是被 SDK 拖着重试几十秒、
  堵死唯一的上报线程；
- 字段映射：`kind=llm → run_type=llm`，`http/tool → tool`，其余 `chain`；
  所有属性进 `extra.metadata`，`thread_id` / `user_id` 同时写 `langfuse_*` 前缀字段，
  将来导入 Langfuse 时可直接提升为 trace 级字段。

### 3.2 字段映射（对齐官方 run data format）

参考 <https://docs.langchain.com/langsmith/run-data-format>。一个 run 的关键字段：

| LangSmith 字段 | 本层来源 | 说明 |
| --- | --- | --- |
| `id` | `trace.trace_id`（根）/ `span.span_id`（子） | **必须显式传**，否则 SDK 按 start_time 生成 UUID7，与 OTel/归档对不上 |
| `name` | `trace.name` / `span.name` | 根 run 形如 `article.run` |
| `run_type` | `kind` | `chain` / `llm` / `tool` |
| `inputs` | `trace.inputs` / `span.inputs` | 根：入口 state；节点：节点看到的 state |
| `outputs` | `trace.outputs` / `span.outputs` | 根：出口输出；节点：返回的 update |
| `extra.metadata` | `attributes` | 会**继承给所有子 run**，所以 `thread_id` 在任意节点都能过滤 |
| `events` | `span.events` | 映射为 `{name, time, kwargs}` |
| `error` / `status` | `span.error` / `status` | `interrupted` 走 `status`，不算失败 |

`trace_id` 的规则：根 run 的 `id` 就是 `trace_id`，因此**必须**把 `trace.trace_id`
当 `id` 传进去，否则 LangSmith 里的 trace id 是随机的，和 run_id / OTel trace 全部脱钩。

`span_id` 是本层 16 位十六进制（与 OTel 64-bit span_id 同源），转 UUID 时左补零到
32 位 —— 低 16 位保持不变，两个后端可以互相定位。直接用 `uuid.UUID(hex=16位)`
会抛 `ValueError`（以前静默退回随机 UUID，等于 id 全丢）。

### 3.3 LLM run 的四个硬要求

官方 `Log LLM calls` 明确要求，缺一项 UI 上就少一块信息：

| 要求 | 不做的后果 | 本层做法 |
| --- | --- | --- |
| `run_type="llm"` | 没有对话渲染、没有 token/成本列 | `kind=llm → run_type=llm` |
| inputs/outputs 用 messages 格式 | 只能看到一团 JSON | `{"messages": [{"role","content"}]}` |
| `metadata.ls_provider` + `ls_model_name` | 模型列空、成本算不出来 | 由 `llm.model` 属性 + `LANGSMITH_PROVIDER` 生成 |
| outputs 里带 `usage_metadata` | token 数、成本全空 | 由 `llm.tokens.*` 属性还原 |

实际落库的样子（本地实测）：

```jsonc
// inputs
{"messages": [
  {"role": "system", "content": "你是资深编辑……"},
  {"role": "user",   "content": "写一篇关于 AI 写作的文章"}
]}
// outputs
{"messages": [{"role": "assistant", "content": "……"}],
 "usage_metadata": {"input_tokens": 120, "output_tokens": 40, "total_tokens": 160},
 "llm_output": {"token_usage": {"prompt_tokens": 120, "completion_tokens": 40, "total_tokens": 160},
                "model_name": "aim-1"}}
// extra.metadata
{"llm.model": "aim-1", "ls_model_name": "aim-1", "ls_provider": "openai",
 "usage_metadata": {...}, "thread_id": "…", "user_id": "…", "graph_id": "article"}
```

> `content` 必须是**字符串**。一旦把 content 写成 dict（比如结构化摘要），
> LangSmith 的消息渲染和 Playground 复跑都会失效 —— 所以关闭捕获时用的是
> `[not captured] 1234 chars sha256:abcd…` 这种占位字符串，而不是结构化摘要。

### 3.4 已知取舍

| 取舍 | 影响 | 缓解 |
| --- | --- | --- |
| 节点 IO 记的是**整份 state**（不是增量） | 单 span 体积随 state 增长 | `TRACE_MAX_TEXT` 限单值、`TRACE_MAX_IO_CHARS` 限单 span 总量，超预算按比例压缩且不丢键 |
| 一条 trace 一次 `post` | 长 trace 首次可见有延迟 | 上报在后台线程，不影响业务；LangSmith 侧本就异步入库 |
| 不做流式 patch | 运行中的 trace 在 UI 上看不到中间态 | 需要"实时看"时用 Aegra 原生 OTel 链路（见 §4.3） |
| 根 run 之外可能多一层 `graph.step` | 显式边界的 trace 会多一张卡片 | 命名可区分（`article.run` vs `graph.step`），且它带的是精确的段边界信息 |

---

## 4. ③ 换 Langfuse / OTel / Phoenix 的改动量

### 4.1 改动点（业务代码始终为 0）

| 目标 | 要做的事 | 代码改动 | 工作量 |
| --- | --- | --- | --- |
| LangSmith | 已有 `exporters/langsmith.py` | — | — |
| Langfuse（OTLP 接入） | 填 `TRACE_OTLP_ENDPOINT` + header，`TRACE_EXPORTERS=otel` | 0 行 | 0.5 天（联调 + 字段核对） |
| Langfuse（SDK 接入） | 新增 `exporters/langfuse.py`（`Langfuse.start_span` + `generation`） | ~150 行 | 1–2 天 |
| Phoenix | 同 OTLP（Phoenix 原生收 OTLP） | 0 行 | 0.5 天 |
| 任意 OTLP（Tempo/Jaeger/Datadog） | 同上 | 0 行 | 0.5 天 |
| 自建（ClickHouse/ES） | 新增 `exporters/xxx.py`，从 `TraceData` 直接落库 | ~100 行 | 1–2 天 |

`exporters/otel.py` 已经写好：自定义 `IdGenerator` 把本层 trace_id / span_id 原样注入，
父子关系用 `set_span_in_context` 传递，属性统一转 OTel 类型，`None` 丢弃。
所以 **Langfuse / Phoenix 这条线现在是"改环境变量"级别**，不是"改代码"级别。

### 4.2 风险清单（按严重度排序）

| 风险 | 说明 | 应对 |
| --- | --- | --- |
| **采样语义不一致** | LangSmith 没有 head/tail 概念，Langfuse 有 sampling；两边各采一次会出现"上报了但后端又丢" | 采样只在本层做；后端采样配置一律关掉（`OTEL_TRACES_SAMPLER=always_on`） |
| **双份上报** | Aegra 自带 OTel 自动埋点（`OTEL_TARGETS`），与本层同时开会各发一份 | 二选一：本层负责业务语义时关 Aegra 的 `OTEL_TARGETS`；需要 LangGraph 原生 span 时只开一边并只做归档 |
| **字段映射差异** | `interrupted` 在 LangSmith 是 `status`，OTel 只能降级成属性 | 已用 `agent.status` 属性兜底；迁移时写映射表（见 §6.3） |
| **trace_id 冲突** | 两家都用 32 位 hex，规则不同会串 | 统一用 run_id 派生；迁移脚本按 `trace_id` 去重 |
| **评估数据格式** | LangSmith 的 `dataset/experiment/feedback` 与 Langfuse 的 `dataset item/score` 不是一一对应 | 先落中立 JSONL（§6.2），再写导入器 |
| **SDK 版本升级** | `RunTree` / `Langfuse` 的 API 偶有破坏性变更 | 适配器是唯一接触点，升级只影响一个文件；升级前跑自检脚本 |

### 4.3 与 Aegra 原生 OTel 的关系（重要）

Aegra 0.13 已内置 `aegra_api/observability/`：`OTEL_TARGETS=LANGFUSE,PHOENIX,OTLP`
即可把 **LangGraph 原生 span**（节点、LLM、checkpoint）导到这些后端，
并且用 `LangChainInstrumentor` 自动埋点。

所以有两条可选路线：

| 路线 | 谁产生 span | 适合 |
| --- | --- | --- |
| A（当前）| 本层（业务语义强：thread/user/优先级/采样/脱敏） | 需要统一采样、脱敏、额度控制 |
| B | Aegra 原生 OTel | 只想尽快看到调用树，不关心业务属性 |

两者同时开会**双份成本**。建议：先 A；将来若要 LangGraph 原生细节，
把本层 exporter 切成 `jsonl` 归档，打开 Aegra 的 `OTEL_TARGETS`，
用 `OTEL_TRACE_ID_FROM_RUN_ID=true` 让两边 trace_id 对齐，在同一个 trace 下看。

---

## 5. ④ 为什么禁止 `@traceable` / `tracing_context` 散落在节点

| 问题 | 具体后果 |
| --- | --- |
| 厂商耦合 | 换后端要改 N 个文件，且很难 grep 干净（有人用 `traceable`，有人用 `RunTree`） |
| 采样不可控 | `@traceable` 一执行就建 run，采样只能靠环境变量，做不到"error 才上报" |
| 脱敏无处统一 | 每个节点自己决定传什么，必然漏 |
| 失败会传染 | LangSmith SDK 的异常/阻塞会直接进节点，业务被可观测性拖死 |
| 上下文漂移 | `tracing_context` 是线程/协程绑定的，LangGraph 的线程池里容易串 trace |
| 测试困难 | 单测一个节点要 mock langsmith |

**允许的写法**（就两种）：

```python
from common.tracing import span          # 需要额外语义时
with span("外部接口", kind="http", **{"http.url": url}):
    ...
```

以及框架自动注入的节点/LLM span —— 业务代码里不出现任何追踪字样。

---

## 6. ⑤ 采样、强制、兜底、属性注入

> 环境判定默认按 **prod**（采样率生效）：只有显式 `TRACE_ENV=dev` 或
> `ENV_MODE=development` 才全量上报。反过来默认 dev 会让"线上忘配环境变量"
> 变成全量上报，成本失控。

### 6.1 判定顺序（一次 trace 的生命周期）

```
节点开始
  └─ 从 config 取 thread_id / run_id / user_id / priority / trace_force
      └─ head 判定：forced > priority=high > dev 全量 > prod 比例
          └─ 额度闸门：熔断中 / 每小时 trace 数 / 每日字节数
              └─ 未命中且 TRACE_TAIL_SAMPLING=true → 仍然缓冲（不占额度）
                  └─ 节点结束 / 异常 / interrupt
                      └─ tail 判定：error → 上报；interrupted → 上报；否则丢弃
                          └─ 入队（满则丢）→ 后台线程 → Exporter
```

为什么必须两段：**错误和 interrupt 是事后才知道的**。head-only 采样会漏掉最该看的那条；
全量 tail 又要缓冲所有 trace 的完整 payload，成本不可接受。所以默认只缓冲"骨架"
（名称、耗时、属性摘要，不含提示词原文），单条上限 256 个 span。

### 6.2 强制追踪的三个入口

| 入口 | 写法 | 场景 |
| --- | --- | --- |
| 客户端标记 | `POST /threads/{id}/runs` 的 `config.metadata.trace_force = true` | 用户报障时复现 |
| 标签 | `config.tags` 含 `trace:force` | 压测/回归批次 |
| 优先级 | `metadata.priority = "high"` | VIP / 付费任务 |

三者都进 `TraceContext.force`，head 阶段直接命中，额度满时仍优先（只受熔断约束）。

### 6.3 异常兜底（四层）

| 层 | 兜什么 | 行为 |
| --- | --- | --- |
| `span()` / `instrument_node` | 业务异常、`GraphInterrupt` | 记 `error` / `interrupted`，**不吞异常**，原样抛回 |
| `Reporter` | 队列满 | `put_nowait` 失败即丢，计数 + 每 100 条一条 warning |
| `Reporter` | 后端异常 | 后台线程吞掉，`on_export_fail()` 计数 |
| `BudgetGuard` | 连续失败 ≥5 | 熔断 60s，翻倍至 900s，一次成功即复位 |

任何情况下都不向业务抛异常、不阻塞业务线程（唯一同步点是 `flush_traces`，仅退出/测试用）。

### 6.4 属性注入（一次取，全局继承）

从 `RunnableConfig` 提取，写进 `TraceContext`（contextvars），子 span 自动继承：

| 属性 | 来源 | 说明 |
| --- | --- | --- |
| `thread_id` | `configurable.thread_id` | Aegra 注入；同时写 `langfuse_session_id` |
| `run_id` | `configurable.run_id` | 同时用于派生 `trace_id` |
| `user_id` | `configurable.user_id` → `metadata.user_id` → `metadata.user_identity` | 无鉴权时为空，可客户端传 |
| `graph_id` | `configurable.graph_id` | 区分 article / music |
| `priority` / `trace_force` | `metadata.*` / `tags` | 见 §6.2 |

### 6.5 脱敏规则与 IO 预算

- 键名黑名单（带边界匹配）：`api_key` / `access_token` / `password` / `authorization` / `cookie` / `dsn` …
  → 整值 `[redacted]`。注意 `llm.tokens.total` 这类用量指标**不会**被误伤（边界匹配，`tokens` ≠ `token`）。
- 值模式：`sk-xxx`、`Bearer xxx`、JWT、手机号、邮箱、身份证、银行卡 → 局部替换。
- 长文本：单值截断到 `TRACE_MAX_TEXT`（默认 4000）并标注被截长度。
- 单 span 的 IO 总量受 `TRACE_MAX_IO_CHARS`（默认 16000）约束：超预算时**按比例压缩
  每个字符串、不丢键**，再不行才退化为摘要（`{"_io": {...}}`）。
- **默认捕获原文**（`TRACE_CAPTURE_IO=true`）：脱敏后落 `inputs` / `outputs`，
  这样 LangSmith 上能看到真实的提示词与 state。需要"只看形状不看内容"时置 `false`，
  此时 IO 变成 `{"_io": {"captured": false, "keys": [...], "chars": N, "sha256": "…"}}`
  —— 仍然能看出"这个节点收到了什么形状的输入、两次调用是否同一份"，
  而不是一片空白（空白无法区分"没采集"和"确实是空"）。

处理顺序是 **先脱敏再截断**：反过来的话，一个被截断的密钥前半段会原样留在上报里。

### 6.6 额度与降级

| 配置 | 默认 | 超限行为 |
| --- | --- | --- |
| `TRACE_MAX_SPANS_PER_MINUTE` | 6000 | 后续 span 不记录（trace 变部分上报） |
| `TRACE_MAX_TRACES_PER_HOUR` | 2000 | 新 trace 丢弃 |
| `TRACE_MAX_BYTES_PER_DAY` | 200 MB | 新 trace 丢弃 |
| `TRACE_FAILURE_THRESHOLD` | 5 | 熔断，冷却 60s→900s |
| `TRACE_QUEUE_SIZE` | 1024 | 队列满即丢 |

监控口径（`trace_stats()` 返回值，建议每 5 分钟抓一次打点）：

```
exported_traces / dropped_traces / dropped_spans
failed_exports / tripped / breaker_open
active_sessions（异常增长说明有空闲会话没收尾）
queue_dropped
```

告警建议：`breaker_open=1` 持续 >5 分钟、`failed_exports` 5 分钟增速 >10、
`active_sessions` > 并发数 × 2。

---

## 7. ⑥ 历史 trace 与评估数据迁移

### 7.1 先解决"数据在谁手里"

厂商导出能力不可依赖（字段裁剪、限流、停服）。所以本层**默认开启 JSONL 归档**
（`TRACE_EXPORTERS=langsmith,jsonl`），每天一个文件，字段就是 `TraceData` 归一化结果：

```
data/traces/2026-12-08.jsonl     # 一行一条 trace，含全部 span
```

这份数据与厂商无关，任何后端都能重新导入。**这是迁移方案的地基**。

### 7.2 trace 迁移（LangSmith → Langfuse / OTLP）

```
1. 导出：langsmith.Client().list_runs(project_name=..., start_time=...) 分页拉取
   （或用 §7.1 的 JSONL，字段更干净，推荐）
2. 归一化：统一成 TraceData 形状（span 树 + 属性 + 状态）
3. 去重：以 trace_id 为唯一键（= run_id 32 位 hex），支持断点续传
4. 导入：
   - Langfuse：POST /api/public/ingestion，batch 100 条，event.type=trace-create / span-create
   - OTLP：写一个 Collector 或直接用 exporters/otel.py 重放
5. 校验：抽样 100 条比对 span 数、耗时、状态、token 用量
```

工作量：一次性脚本 ~200 行，1–2 天（含联调）。风险点：

- **时间戳**：LangSmith 存 ISO8601，Langfuse 收 ISO8601，OTel 收纳秒 → 统一以纳秒为准；
- **状态映射**：`interrupted` 在 OTel 没有对应值，落成 `agent.status` 属性；
- **token 用量**：LangSmith 在 `outputs.usage_metadata`，Langfuse 在 `usage` → 需显式映射；
- **顺序**：父 span 必须先于子 span 写入，否则后端建树失败（按 `start_ns` 排序即可）。

### 7.3 评估数据迁移

LangSmith 的评估三件套是 `dataset → example → experiment run + feedback`，
Langfuse 是 `dataset → dataset item → dataset run + score`。对应关系：

| LangSmith | Langfuse | 迁移方式 |
| --- | --- | --- |
| Dataset | Dataset | 1:1 |
| Example (inputs/outputs) | DatasetItem (input/expected_output) | 字段改名 |
| Experiment | DatasetRun | 按 experiment 分组 |
| Feedback (key, score, comment) | Score (name, value, comment) | 1:1，`score` 需归一化到 0–1 |
| Run（被评估的 trace） | Trace（`dataset_run_id` 关联） | 靠 `trace_id` 关联 |

建议：**评估数据先落自己的表**（`eval_cases` / `eval_results`），厂商只是展示层。
否则每换一次厂商就要重跑一次历史评估。

### 7.4 双写期的建议

迁移不是"切开关"，而是并行一段：

1. 先 `TRACE_EXPORTERS=langsmith,jsonl` 跑两周，确认归档完整；
2. 切 `TRACE_EXPORTERS=langfuse,jsonl`，LangSmith 保留只读，观察 3–7 天；
3. 对比两边 trace 数、span 数、耗时分布（用 JSONL 做基准）；
4. 确认无差异后摘掉旧后端。

回滚成本 = 改一个环境变量 + 重启，**没有代码回滚**。

---

## 8. 上线与运维

### 8.1 开启步骤

```bash
# 1) 只归档，先验证不打扰业务
TRACE_EXPORTERS=jsonl
TRACE_ENV=prod
TRACE_SAMPLE_RATE=0.1

# 2) 确认 data/traces/*.jsonl 有数据、字段正确、无敏感信息
grep -c . data/traces/$(date +%F).jsonl
grep -i "sk-\|Bearer\|@.*\.com" data/traces/*.jsonl | head    # 应该为空

# 3) 接 LangSmith
TRACE_EXPORTERS=langsmith,jsonl
LANGSMITH_API_KEY=lsv2_...
LANGSMITH_PROJECT=agent-prod

# 4) 灰度：先只让高优先级任务强制上报
#    客户端传 config.metadata.priority = "high"
```

### 8.2 排障手册

| 现象 | 先看什么 | 常见原因 |
| --- | --- | --- |
| 完全没数据 | `trace_stats().enabled` | 没配 `TRACE_EXPORTERS`；或 key 为空被跳过（启动日志有 warning） |
| 只有 error 的 trace | `sample_reason` | 生产采样率过低，属预期 |
| trace 里缺 span | `dropped_spans` / `active_sessions` | 撞到每分钟 span 额度，或 trace 被空闲提前收尾 |
| 上报时好时坏 | `breaker_open` / `failed_exports` | 后端限流或网络抖动，熔断中 |
| 有敏感信息 | `TRACE_CAPTURE_IO` | 打开了原文捕获；先关掉再排查脱敏规则 |
| **inputs/outputs 是空的** | ① 启动日志的 `capture_io=` ② IO 里有没有 `_io.captured=false` | ① `TRACE_CAPTURE_IO=false`（只记摘要，属配置）② 该 span 本身没调 `set_inputs`，或节点返回 `{}`（空 dict 不上报） |
| 模型列/token/成本是空的 | llm run 的 `extra.metadata` | 缺 `ls_model_name`（由 `llm.model` 属性生成）或 `usage_metadata`（由 `llm.tokens.*` 属性生成）—— 检查是不是绕过了 `LLMInvoker` 直接调模型 |
| trace id 与 run_id 对不上 | 根 run 的 `id` | 老版本没给根 run 传 `id`，SDK 按 start_time 生成了 UUID7 |
| Studio 提示 `Upgrade your agent server for Studio tracing` | `GET /info` 的 `name` / `version` | 这条检查针对**官方 langgraph-api**（要求 ≥0.11.0 且带 session-name tracing）。本项目跑的是 `aegra-api`（`/info` 返回 `name=Aegra`），版本号是它自己的线，与 langgraph-api 无关；Aegra 只在 `run.start` 里收下 `langsmith_tracer` 参数，并未实现该链路。**属预期，不影响 Studio 的图/状态/时间轴**，本层上报已覆盖（按 `metadata.thread_id` 筛） |

### 8.3 性能开销（实测口径）

- 关闭时：`instrument_node` 直接返回原函数，`span()` 返回空对象，**无可测量开销**；
- 开启且未采样：每节点 1 次 dict 写 + 1 次排序，单条 trace < 1 ms CPU；
- 开启且采样：多一次 JSONL 落盘（后台线程）+ 一次 HTTP（后台线程），业务线程无感。

---

## 9. 设计取舍备忘

| 决策 | 备选 | 为什么这么选 |
| --- | --- | --- |
| 自建抽象而非直接用 LangSmith SDK | 直接 `@traceable` | 换后端成本从"N 个文件"降到"1 个文件"；采样/脱敏/额度有统一落点 |
| 缓冲后重建（tail-based） | 边跑边发（head-only） | 用户要求"异常/中断强制整条上报"，head-only 做不到 |
| 空闲收尾 60s | 精确 run 结束事件 | Aegra 直接调图，拿不到生命周期；60s 延迟对可观测性可接受，error/interrupt 是立即收尾 |
| 默认捕获 IO（脱敏+预算） | 默认关闭 | trace 里看不到输入输出等于没用；风险用脱敏 + `TRACE_MAX_TEXT` + `TRACE_MAX_IO_CHARS` 控制，需要时一个开关关掉 |
| 默认 JSONL 归档 | 只依赖厂商 | 迁移时数据在自己手里，厂商导出能力不可依赖 |
