# Muscit Agent 歌曲标题一致性校验优化报告

日期：2026-12-09　状态：**COMPLETE**（待人工验收，未提交）

---

## 1. 现状审计报告（P1，只读）

### 1.1 Agent State 中的标题字段

`agent/music/state.py:20` 定义了唯一的标题字段：

```python
title: str    # 用户提交的初始标题
```

`agent/music/runtime.py:26` 在 `_build_initial_state()` 里从业务输入写入一次：

```python
"title": pick.get("title") or "",
```

**关键发现：此后没有任何节点再写 `state.title`，它既不参与下游比对，也不是事实上的权威来源。**

### 1.2 各节点如何产生/使用标题

| 节点 | 位置 | 行为 | 是否校验 |
|---|---|---|---|
| `planning` | `nodes.py:88-102` | LLM 输出 `creation_spec.basic.title.value` | 只校验 `creation_spec` 非空 |
| `lyrics` | `nodes.py:105-124` | 调 `invoke_json(..., title=state.get("title") or "无名之歌")`，但 `music/config.py:117` 明确 **hints 在真实调用中不参与请求**；标题由模型在 `song.title` 里自行决定 | 只校验歌词非空，**不校验标题** |
| `polish` | `nodes.py:127-157` | 从 lyrics 的 `song` 取标题交给模型，模型再输出 `song.title` | 只校验非空 |
| `music_prompt` | `nodes.py:189-220` | 从 `polished.song.title` 取标题塞进 prompt，模型再输出一次 | **唯一一处校验** |
| `music_generation` | `nodes.py:246-292` | 从 `music_plan.song.title` 取标题写进产物 | 无 |

**结论：标题被 4 个节点各自独立生成（planning / lyrics / polish / music_prompt），存在 4 次漂移机会。**

### 1.3 Validator 当前逻辑（原代码）

```python
if (result.get("song") or {}).get("title") != song["title"]:
    raise ValueError("模型意外修改了歌曲标题")
```

问题：

- 裸字符串比较，`《南城恋意》` 与 `南城恋意` 被误判为不同；
- 错误信息只有一句固定文案，没有 expected / actual / 节点名，无法定位；
- 没有区分「格式差异」「真实修改」「标题缺失」；
- 只检查 `music_prompt` 一处，前面三处漂移不会被发现。

### 1.4 校验失败后的工作流行为

异常向上抛 → LangGraph `arun_with_retry` 未配置 `RetryPolicy` → Aegra `run_executor` 记 `Run failed`，整条 run 终止，没有自动恢复或降级。本次线上日志即：

```
ValueError: 模型意外修改了歌曲标题
During task with name 'music_prompt' ...
```

### 1.5 最小改造方案

1. 复用已有 `state.title` 作为权威字段，**不新增 State 字段、不改图结构**；在 `planning` 阶段确定一次（用户标题优先，否则用策划推断标题）。
2. 新增 `agent/music/title.py`：`normalize_title` + `check_title` + `canonical_title` + `TitleMismatchError`。
3. `lyrics` / `polish` / `music_prompt` 在输出处统一校验并把标题写回权威值；`music_generation` 也引用权威值。
4. 保留严格检测：规范化后仍不同 → 一律失败，不做模糊匹配。

---

## 2. 修改文件及实现说明

| 文件 | 改动 |
|---|---|
| `agent/music/title.py`（新增） | 标题规范化与校验的唯一实现，见 §3 |
| `agent/music/nodes.py` | `planning` 回填权威标题；`lyrics`/`polish`/`music_prompt` 校验并写回；`music_generation` 引用权威标题 |
| `tests/test_music_title.py`（新增） | 18 项单元测试 + 工作流回归 |

未改动：`state.py`（复用 `title`）、`edges.py`、`builder.py`、`config.py`、`provider.py`、任何 prompt 模板、article 图。

### 2.1 权威标题的确定（P2）

`planning` 末尾：

```python
canonical = canonical_title({"title": state.get("title"), "planning": result})
...
title_field["value"] = canonical
return {"planning": result, "title": canonical}
```

- 用户显式给标题 → 用用户的，并把 `creation_spec.basic.title.source` 标为 `user`；
- 用户未给 → 用 planning 推断的标题，规范化后写回 `state.title`；
- 历史 checkpoint 兼容：`canonical_title()` 在 `state.title` 为空时回退读取 planning 结果。

之后所有节点**只读** `state.title`，模型输出的标题不再成为新的权威来源；若节点输出需要携带标题，一律写回 `canonical`。

### 2.2 校验接入点

```python
# lyrics / polish / music_prompt 各自输出处
expected = canonical_title(state)
check_title(expected, produced_title, node="<当前节点>")
produced["title"] = expected
```

`music_prompt` 原来那行裸 `!=` 已删除，改走 `check_title`。

---

## 3. 标题规范化函数（P3）

`agent/music/title.py:52`：

```python
def normalize_title(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value)).strip()
    while len(text) >= 2:
        head, tail = text[0], text[-1]
        for opening, closing in _WRAPPER_PAIRS:
            if head == opening and tail == closing:
                text = text[1:-1].strip()
                break
        else:
            break
    return text
```

处理范围：

- 中文书名号 `《》`、`<>`；中文引号 `「」`、`『』`；
- 英文引号 `""`、`''`（含弯引号 `“”`、`‘’`）、反引号；
- 全角/半角：`（）`、`［］`、`ＡＢＣ`、全角空格 —— 由 NFKC 归一；
- Unicode 兼容字符：`K`→`K`、`ｆｕｌｌ`→`full`、ligature 等 —— 由 NFKC 归一；
- 首尾空白（含全角空格）；
- 成对的外层包装标点，支持多层嵌套（如 `「《南城恋意》」`）。

**不做**模糊匹配、子串匹配、相似度计算；括号出现在中间（`南城恋意（完整版）`）不会被剥离，判为真实修改。

### 3.1 单元测试

`tests/test_music_title.py`，标准库 `unittest`（不新增依赖、不改 `uv.lock`）：

```bash
PYTHONPATH=agent python -m unittest discover -s tests -v
```

---

## 4. 回归测试报告（P5）

**结果：`Ran 18 tests ... OK`（18/18 通过）**

### 4.1 标题规范化与错误分类（13 项）

| # | 用例 | 期望 | 实测 |
|---|---|---|---|
| 1 | `《南城恋意》` / `南城恋意` | format_only | PASS |
| 2 | `「南城恋意」`、`『南城恋意』` / `南城恋意` | format_only | PASS |
| 3 | `"南城恋意"`、`“南城恋意”` / `南城恋意` | format_only | PASS |
| 4 | `ＡＢＣ　南城恋意` / `ABC 南城恋意` | format_only | PASS |
| 5 | `Kｍ 南城恋意` / `Km 南城恋意` | format_only | PASS |
| 6 | 前后空格 / 全角空格 | format_only | PASS |
| 7 | `南城恋意` → `南城恋情` | changed | PASS |
| 8 | `南城恋意` → `北国雪` | changed | PASS |
| 9 | `南城恋意（完整版）`、`南城恋意 - 完整版` | changed | PASS |
| 10 | 标题为空 | missing | PASS |
| 11 | 完全一致 | exact | PASS |
| 12 | 错误信息含 5 字段 + 节点名 | 断言全通过 | PASS |
| 13 | 相似度高的 4 个变体（`南城恋`、`南城恋意啊`、`恋意南城`、`南城恋意2`） | 全部 changed | PASS |

### 4.2 完整工作流回归（5 项）

用桩替换 `invoke_json`（planning/lyrics/polish/music_prompt 四阶段）、provider 与产物目录，真实编译并 `invoke` 完整六节点图（含 HITL 直通分支）：

| # | 用例 | 结果 |
|---|---|---|
| 11 | **lyrics 输出 `《南城恋意》`、music_prompt 输出 `南城恋意`** → 全流程成功，四个阶段标题与最终产物均为 `南城恋意` | PASS |
| 12 | 连续执行 3 次（不同 thread_id），标题始终为 `南城恋意` | PASS |
| 13 | music_prompt 输出 `南城恋情` → `TitleMismatchError(node="music_prompt")`，规范化字段正确 | PASS |
| 14 | 用户输入 `《南城恋意》` 作为权威标题 → 仍归一为 `南城恋意`，优先于策划推断 | PASS |
| 15 | 历史 checkpoint（state.title 空、planning 有 `《南城恋意》`）→ 回退取到 `南城恋意` | PASS |

补充验证：`ruff check agent tests` 全绿；`aegra.json` 两个图按平台入口加载并 `compile()` 成功。

---

## 5. 修改前后行为对比

| 场景 | 修改前 | 修改后 |
|---|---|---|
| lyrics `《南城恋意》` / music_prompt `南城恋意` | `ValueError: 模型意外修改了歌曲标题`，Run failed | PASS；记录"仅格式差异"，写回权威标题 `南城恋意` |
| `「南城恋意」` / `南城恋意` | 同上误报 | PASS |
| `南城恋意` / `南城恋情` | 失败，但只有一句固定文案 | 仍失败；错误信息含 `expected_title`、`actual_title`、`normalized_expected`、`normalized_actual`、`node` |
| 标题缺失 | polish 报"标题为空"、music_prompt 报"意外修改"，口径不一 | 统一 `missing` 分类 + 完整字段 |
| 标题来源 | 4 个节点各自决定，`state.title` 闲置 | planning 确定一次，其余节点只读并写回权威值 |
| 多次执行稳定性 | 模型每次可能换个写法，状态漂移 | 幂等，标题固定 |
| 模糊匹配 | 无 | **仍无**（明确禁止，相似度再高也 FAIL） |

---

## 6. 最终状态

**COMPLETE**

- P1 审计：完成
- P2 权威标题数据源：完成（复用 `state.title`）
- P3 `normalize_title` + 一致性校验：完成
- P4 错误信息分类与字段：完成
- P5 回归测试：18/18 通过，含指定工作流案例

约束核对：未关闭校验、未降低真实修改检测、未改歌词/提示词/音频生成业务逻辑、未改无关节点或接口、State 未新增字段、未依赖 prompt 约束代替程序校验。

改动未提交，等待人工验收。
