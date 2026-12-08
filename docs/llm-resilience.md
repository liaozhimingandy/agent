# LLM 调用失败恢复设计

面向 `agent/common/llm.py`。说明当前重试做了什么、为什么原样重试解决不了
「模型返回空内容」、以及分层恢复的具体策略与业界对照。

## 1. 故障复盘：为什么会出现「模型返回空内容」

线上日志（music 图 `music_prompt` 节点）：

```
POST https://llm.alsoapp.com/v1/chat/completions "HTTP/1.1 200 OK"
ValueError: 模型返回空内容
```

HTTP 200，但 `content` 是空字符串。原因是推理模型（`aim-1`）的
**reasoning token 计入 `max_tokens`**：

```python
# 实测：max_tokens=64，让它「先推理再输出」
content = ''                      # 正文一个字都没有
finish_reason = 'length'          # 预算耗尽
usage_metadata.output_tokens = 64
usage_metadata.output_token_details.reasoning = 63   # 63/64 花在思考上
```

`max_tokens` 已经顶到网关硬上限 16384（32768 直接 400），所以「把预算调大」
这条路走不通。

## 2. 旧实现的三个问题

| 问题 | 后果 |
| --- | --- |
| `ValueError("模型返回空内容")` 被 `_is_transient()` 判为**不可重试** | 这类最高频的失败**一次都不会重试**，直接冒到 Aegra 变 Run failed |
| 即使重试，也是**原样重发**（同 prompt、同 max_tokens、同温度） | 确定性失败必然复现，白烧一次 16k token 的思考预算 |
| 内层 openai SDK 默认 `max_retries=2`，外层再重试 3 次 | 最坏 9 次请求；trace 里 `llm.attempts` 也失真 |

另外退避是 `min(2**n, 8) + uniform(0, 0.3)`，抖动幅度只有 0.3s —— article 一次
并发 4 路、7 个字段，同时撞限流时几乎会同时重试。

## 3. 分层恢复（当前实现）

三层各管各的，**每层只做自己能解决的事**：

### L1 传输层 —— 可重试的瞬态错误

- 分类：`429 / 408 / 409 / 425 / 5xx / 连接 / 超时` 重试；
  `400 / 401 / 403 / 404 / 422` 立即抛（重试只会放大账单）。
- 退避：**Full Jitter**，`uniform(0, min(cap, base * 2**n))`。
- 优先服从服务端 `Retry-After`（上限 `cap * 2`）。
- 受 `LLM_RETRY_DEADLINE`（默认 180s）总时限约束 —— 读超时 300s × 3 次 = 900s
  会长时间占住工作线程。
- 关掉 SDK 内层重试（`max_retries=0`），重试只由本层负责，次数才可观测。

### L2 语义层 —— 200 但输出不可用

按 `finish_reason` 与 reasoning 占比决定动作，而不是盲目重试：

| 现象 | 处理 | 理由 |
| --- | --- | --- |
| `finish_reason=length` 且 `reasoning_tokens > 0` | **关思考重试一次**（`extra_body.enable_thinking=false`） | 改参数才可能改变结果；实测 aim-1 关思考后 reasoning 归零、正文正常输出 |
| `finish_reason=length` 且已关思考 | 抛 `LLMTruncatedError`，信息含 token 明细 | 说明输出本身超出 16384，必须拆任务或缩短输入，再重试无意义 |
| `finish_reason=stop` 但 `content` 为空 | 按瞬态重试（退避） | 网关抖动/空响应，重发通常就好了 |
| `finish_reason=content_filter` | 直接抛 | 换措辞才有用，属业务决策 |

`require_complete=True`（默认）时，**内容非空但 `finish_reason=length` 也算失败**
—— 被截断的 JSON 下游必然解析报错，不如在 LLM 层就恢复。

### L3 修复层 —— JSON 解析失败

把「上次输出 + 解析错误」回灌给模型，要求只输出一个合法 JSON 对象，最多一次：

```python
messages = [system, user, AIMessage(坏输出), HumanMessage(纠错指令)]
```

对应 `LLM_JSON_REPAIR`。这是 `OutputFixingParser` / Instructor 校验回灌的思路：
错误信息本身给了模型修正方向，比原样重发有效得多。

### 观测

一次 `invoke` 只产生**一个** `llm.invoke` span，每次尝试记 event：

- `retry`（`reason=transport|empty_content`，带 `delay`、`error`）
- `thinking_fallback`（带 `finish=length out=64 reasoning=63 in=91`）

span 属性记最终生效的 `llm.calls`、`llm.tokens.reasoning`、`llm.finish_reason`。
排查「为什么这次慢/为什么失败」时不用再猜。

## 4. 配置

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `LLM_RETRIES` | 2 | L1 重试次数 |
| `LLM_RETRY_DEADLINE` | 180 | 单次调用重试总时限（秒） |
| `LLM_RETRY_BASE_DELAY` | 1.0 | Full Jitter 基数 |
| `LLM_RETRY_MAX_DELAY` | 20.0 | 单次等待上限 |
| `LLM_THINKING_FALLBACK` | true | 截断时自动关思考；网关不认 `enable_thinking` 时置 false |
| `LLM_JSON_REPAIR` | true | JSON 解析失败时回灌修复一次 |
| `LLM_MAX_TOKENS` | 16384 | 网关硬上限 |

## 5. 业界做法对照

| 方案 | 机制 | 对本项目的取舍 |
| --- | --- | --- |
| openai-python | 默认 `max_retries=2`，只重试 408/409/429/5xx，读 `x-should-retry` 与 `retry-after` | 机制正确，但只覆盖传输层；**空内容不在其视野内**。本项目关掉它、自己实现同类策略，避免双层叠加 |
| LangChain `Runnable.with_retry` | `retry_if_exception_type` + `wait_exponential_jitter` + `stop_after_attempt` | 与 L1 等价；但拿不到 `finish_reason`，做不了 L2 |
| LangChain `OutputFixingParser` | 解析失败把错误回灌模型重生成 | 本项目的 L3 就是它的手写版（不引额外依赖） |
| LangGraph `RetryPolicy` | 节点级 `add_node(retry_policy=RetryPolicy(retry_on=..., max_attempts=..., backoff_factor=..., jitter=...))` | **粗粒度**：整节点重跑，节点里 7 次 LLM 调用会全部重做。适合作为最后一道兜底（如 ace_step HTTP），不适合替代 L1 |
| tenacity | `wait_random_exponential` + `retry_if_exception` | 通用，但要自己写分类与语义恢复；本层逻辑已足够，不引依赖 |
| AWS Builders' Library | Full Jitter / Decorrelated Jitter + 重试预算（token bucket） | 采用 Full Jitter；重试预算在单进程内价值有限（Aegra 已限制并发），暂不做 |
| Google SRE | 重试预算 ≤ 10% 流量、客户端退避 | 同上，规模化后再考虑 |
| Instructor / OpenAI Structured Outputs | 用 JSON Schema 约束解码，从根上避免非法 JSON | 网关未暴露 `response_format=json_schema`，暂不可用；若将来支持，L3 可退化为兜底 |
| 关思考 / 调 `reasoning_effort` | OpenAI o 系 `reasoning_effort=low`、Anthropic `thinking.budget_tokens` | 实测本网关：`reasoning_effort=low` **无效**（reasoning 仍 199），`minimal` 偶发 400，`enable_thinking=false` 7/7 稳定 |

## 6. 还需要注意

- **拆任务优于加重试**：article 的多平台输出已按 7 个字段并发拆分，这是根治；
  music 的 `music_prompt` 若持续截断，同样应该拆（歌词 / 风格提示 / 时长参数分次要）。
- **重试不是幂等保证**：LLM 调用无副作用，但下游若有落库/发消息，重试要在那一层去重。
- **别在节点里再写 try/except 重试**：会和本层叠加，且绕开 trace。
- 结构化输出优先：网关若支持 `response_format={"type":"json_object"}`，应打开，
  能从源头消掉大部分 L3。

## 7. 排障

| 现象 | 看什么 |
| --- | --- |
| `LLMTruncatedError` | 日志里的 `finish=length out=16384 reasoning=...`；`reasoning` 占比高说明该阶段该关思考或拆任务 |
| 一直 `模型返回空内容` | `finish_reason` 是不是 `stop`；是则查网关侧（限流/降级/内容审核） |
| 重试次数比预期多 | trace 里 `llm.calls` 与 `retry` event；`max_retries=0` 已关掉 SDK 内层重试 |
| 关思考后 400 | 网关不认 `enable_thinking`，设 `LLM_THINKING_FALLBACK=false` |
