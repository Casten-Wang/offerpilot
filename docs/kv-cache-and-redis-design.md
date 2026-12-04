# OfferPilot KV-Cache 优化与 Redis 架构设计

> 适用范围：`interview_agent/`（模型适配、工作台 ReAct 编排、综合模拟面试、知识库检索、Langfuse 观测）与 `web/deploy_mode.py`（公网展示限流）。
> 设计目标：在不破坏 OfferPilot 本机零配置启动、数据隐私边界与既有接口契约的前提下，显著提升多步 ReAct 与多轮面试的推理前缀缓存（KV-Cache）命中率、降低 TTFT 与输入 Token 成本，并为多实例/高并发扩展建立可平滑降级的 Redis 协同与缓存层。

---

## 1. 现状诊断：为什么需要 KV-Cache 优化与 Redis 层

### 1.1 现有 LLM 调用链的 4 大 KV-Cache 痛点

通过对现有代码的逐行审计，识别出 4 个导致 Prefill 前缀缓存大面积失效的根因：

| 痛点 | 源码位置 | 失效机制 | 影响面 |
| --- | --- | --- | --- |
| **1. 静态 Schema 放在动态输入之后** | `interview_agent/model_adapter.py` (`use_json_object`) | 在 `ci_plan`、`ci_debrief` 及 `json_schema` 400 降级到 `json_object` 时，将完全静态的 `精确输出 Schema（JSON）` 追加为最后一条 `user` 消息，排在动态业务数据之后 | 每次调用都要对数千字符的 Schema 重新 Prefill，无法跨请求命中 |
| **2. 动态计时器前置击穿整场面试缓存** | `interview_agent/comprehensive_policy.py` (`build_sliding_window_context`) | `session.active_elapsed_seconds` / `remaining_seconds` 排在 `job_summary`、`claims_index`、`external_refs_preview` 之前；只要时间推进 1 秒，后面数千 Token 的静态岗位、简历事实与历史对话前缀全部失效 | 综合模拟面试 15~30 轮长对话中，每轮均几乎 0% 复用历史前缀 |
| **3. 经典滑动窗口每轮淘汰首条导致缓存雪崩** | `interview_agent/comprehensive_policy.py` (`turns[-window_turns:]`) | 超过 6 轮后，第 7、8、9、10 轮每轮都会丢弃窗口最左侧 1 条对话，使 `recent_turns` 从第 1 字节起整体前移 | 第 7 轮之后历史区每轮 100% 失效，KV-Cache 仅剩静态 Brief |
| **4. ReAct 循环动态字段与静态目录混排 + 缺乏 Usage 观测** | `interview_agent/workbench.py` (`language_decision`)、`model_stream.py`、`langfuse_monitor.py` | 静态不变的 `tools`、`capabilities` 排在 `turn_context` 之后；流式响应直接跳过 `usage` 帧，Langfuse 未上报 `cached_tokens` 与命中率 | 12 步 ReAct 内步间复用率低，且线上/评测无法量化前缀缓存收益 |

### 1.2 现有存储与并发协调的局限

| 现状组件 | 当前实现 | 扩展瓶颈 |
| --- | --- | --- |
| 模型调用限流 (`web/deploy_mode.py`) | 进程内 `dict + threading.Lock` | 容器多 worker / 重启后计数清零，无法跨实例共享配额 |
| 会话互斥锁 (`workbench.py`, `comprehensive_graph.py`) | 进程内 `asyncio.Lock` | 多实例部署时无法防止同一会话并发写冲突 |
| 幂等事件校验 (`processed` / `processed_events`) | 全量存入 SQLite / LangGraph Checkpoint | 每次重复回调均需加载完整状态快照 |
| 知识库检索 (`knowledge.py`) | 每次直查 SQLite FTS5 | 不可变快照（`ksnap_*`）的重复静默检索缺乏热读缓存 |
| SSE 实时流 (`live_text` / `signals` / `versions`) | 进程内内存字典与 `asyncio.Event` | 无法跨进程广播事件或实现多标签页热恢复 |
| KV-Cache 指标统计 | 缺失 | 无法从 `/health` 或监控面板实时观测各阶段命中率与节省 Token |

---

## 2. KV-Cache 全链路优化设计

### 2.1 四层前缀分层协议（Four-Tier Prefix Layout）

推理引擎（vLLM Automatic Prefix Caching、SGLang RadixAttention、StepFun/DeepSeek/OpenAI/Qwen Context Caching）均基于 **Token 序列最长公共前缀** 复用 KV 张量。核心原则是：**按变化频率从低到高严格排序，任何易变字段绝不允许出现在稳定字段之前**。

```mermaid
flowchart LR
    T0["Tier 0: Global Static Prefix\n(messages[0] role=system)\n角色 + 阶段指令 + 静态工具目录 + JSON Schema"]
    T1["Tier 1: Session-Stable Prefix\n(messages[1] 首部)\n岗位/Brief/已确认经历/知识引用\n会话内字节级恒定"]
    T2["Tier 2: Append-Only Trajectory\n(messages[1] 中部 · 增量顺序键)\n对话历史 / 板块摘要 / ReAct observations\n仅尾部追加，前序元素零改动"]
    T3["Tier 3: Volatile Tail\n(messages[1] 末尾)\n当前计时器 / workspace_progress / 临时指令"]
    T0 --> T1 --> T2 --> T3
```

关键工程决策：

1. **单 `system` + 单 `user` 结构兼容性**：
   - 将所有 Tier 0 全局静态内容（含 `json_object` 模式的精确输出 Schema、以及 `workbench_decide` 的静态 `tools`/`capabilities` 目录）合并至唯一的 `messages[0]`（`role="system"`）。
   - 避免多条连续 `system` 或多条连续 `user` 消息在某些严格模板网关（如 DeepSeek Reasoner / 部分 OpenAI 代理）触发 HTTP 400。
2. **有序合法 JSON + 递归 Canonical 序列化**：
   - `messages[1]` 始终输出合法紧凑 JSON（无额外标题噪声，兼容 `json.loads()` 契约），顶层键严格按 `Tier 1 -> Tier 2 -> Tier 3` 顺序排列，内部嵌套字典递归按 key 排序并使用 `separators=(",", ":")`，彻底消除键顺序漂移与空白字符差异。
3. **Append-Only 增量列表前缀复用**：
   - Tier 2 的增量列表（`messages`、`recent_turns`、`observations`）位于静态段之后、易变段之前；当末尾新增第 `k+1` 条记录时，前 `k` 条元素的完整序列化字节**零改动**，最长公共前缀直接覆盖至第 `k` 条末尾。
4. **分阶段字段编排矩阵**：

| 阶段 | Tier 0 (Global Static) | Tier 1 (Session-Stable) | Tier 2 (Append-Only) | Tier 3 (Volatile Tail) |
| --- | --- | --- | --- | --- |
| `workbench_decide` | Role + Instruction + `tools` + `capabilities` + (Schema) | `job`, `material_id`, `profile_confirmed`, `resume_version_id`, `interview_id`, `note_link_references` | `messages` → `turn_context` → `observations` | `artifacts`, `workspace_progress` |
| `ci_next_move` | Role + Instruction + (Schema) | `rules_text`, `session_static`(`session_id/role_family/round/duration_minutes`), `job_summary`, `claims_index`, `external_refs_preview`, `source_conflicts` | `completed_section_summaries` → `recent_turns` | `current_section`, `current_question`, `current_question_state`, `retrieved_evidence`, `session_timer`(`active_elapsed_seconds/remaining_seconds/enter_qa_window`), `stream_intent`, `forced_move` |
| `workbench_draft` / `review` / `review_reason` | Role + Instruction + (Schema) | `job`, `confirmed_claims`, `evidence`, `profile` | `previous_bullets` / `draft` | `instruction` |
| `workbench_jd_summary` | Role + Instruction + (Schema) | `reference_material` | — | `turn_context` |
| `plan` / `intent` / `observation` / `hint` | Role + Instruction | `session`, `material`, `question` | `history` / `recent_turns` | `answer`, `event`, `user_text` |
| `prepare` / `prepare_experience` / `profile_*` | Role + Instruction | 源码/简历原文证据与固定元信息 | — | 其余字段 |

### 2.2 Cache-Aligned 分片滑动窗口（Epoch Compaction）

综合模拟面试（`comprehensive_policy.py`）中，传统 `turns[-6:]` 在第 7 轮后每轮都弹出队首，导致 `recent_turns` 前缀每轮 100% 失效。改为 **Cache-Aligned 分片滑动窗口**（默认 `window_turns=6, cache_stride=4`）：

- 窗口上限为 `window_turns + cache_stride = 10` 轮；
- 起始索引 `epoch_start` 仅以 `cache_stride` 为步长整块前移：
  - 第 1~10 轮：`start = 0`（连续 10 轮严格 Append-Only）
  - 第 11~14 轮：`start = 4`（第 11 轮完成 1 次规划压缩，第 12~14 轮连续 3 次 100% 命中前序历史 KV-Cache）
  - 第 15~18 轮：`start = 8`（以此类推）
- 收益：在将上下文严格控制在有界长度（≤ 10 轮）的同时，将后期轮次的历史前缀命中率从 **0%** 提升至 **75%**。

### 2.3 Provider 协议自适应与自动降级

`ModelAdapter` 支持主流推理平台的 KV-Cache 协议，同时保证对任意 OpenAI 兼容端点零破坏：

| 特性 | 触发策略 | 400 自动降级 |
| --- | --- | --- |
| **四层前缀编排** | 始终启用（环境变量 `INTERVIEW_KV_CACHE_MODE=off` 可关闭） | 无需降级（纯 Prompt 结构优化） |
| **流式 Usage 采集** (`stream_options: {"include_usage": true}`) | `stream=True` 时自动附加 | 遇到 HTTP 400 且尚未降级时自动置 `stream_options_fallback=True` 并无损重试（不消耗校验修复重试额度） |
| **路由缓存键** (`prompt_cache_key`) | `INTERVIEW_KV_CACHE_MODE=openai` 或 `INTERVIEW_PROMPT_CACHE_KEY=1` 或 `api.openai.com` 端点启用；值为 `op:{stage}:{session_prefix_sha256[:16]}`（不含任何原文隐私） | 遇到 HTTP 400 自动置 `cache_key_fallback=True` 并无损重试 |
| **显式缓存断点** (`cache_control: {"type": "ephemeral"}`) | `INTERVIEW_KV_CACHE_MODE=anthropic` 时启用，对 Tier 0 System 块与 Tier 1 Session 块打点 | 遇到 HTTP 400 自动退回纯文本消息 |

### 2.4 Usage 解析与 Langfuse 无隐私观测

- **多厂商 Usage 统一归一化**（`kv_cache.extract_usage_metrics`）：
  - `cached_tokens` 依次兼容：
    1. OpenAI / StepFun / Qwen：`usage.prompt_tokens_details.cached_tokens`
    2. DeepSeek：`usage.prompt_cache_hit_tokens`
    3. Anthropic：`usage.cache_read_input_tokens`
    4. 通用字段：`usage.cached_tokens`
  - 同步提取 `prompt_tokens`、`completion_tokens`、`total_tokens`、`cache_creation_tokens`，计算 `cache_hit_ratio = cached_tokens / prompt_tokens` 与 `prefix_ratio = stable_prefix_chars / total_prompt_chars`。
- **流式 Usage 捕获**：`model_stream.py` 的 `read_completion` 不再丢弃无 `choices` 的末尾 usage 帧，而是收集 `packet["usage"]` 透传回 `ModelAdapter`。
- **Langfuse 安全上报**：`AgentTrace.finish(..., cache_metrics=...)` 与 `LangfuseTrace.finish(...)` 仅上报纯数值统计与 16 位前缀哈希，并记录 `kv_cache_hit_ratio`、`kv_prefix_ratio` 两个评估分，严禁泄露任何简历、源码或对话正文。

---

## 3. Redis 架构设计

### 3.1 总体定位与降级架构

OfferPilot 的核心约束是**本机单人零依赖可启动，同时支持容器/多实例横向扩展**。因此 Redis 层遵循 **「SQLite 为权威账本 + Redis 为可插拔加速与协同层 + 自动透明内存降级」** 架构：

```mermaid
flowchart TB
    subgraph Web["web/ (HTTP 外壳 · 8766 / 7860)"]
        DM["deploy_mode.RateLimiter"]
    end
    subgraph Engine["interview_agent/ (FastAPI + LangGraph · 18747/18748)"]
        MA["ModelAdapter\n(KV-Cache + 可选只读缓存 + 指标上报)"]
        WB["WorkbenchWorkflow / ComprehensiveWorkflow\n(会话锁 / 幂等护栏 / SSE 广播)"]
        KB["KnowledgeService\n(不可变快照检索缓存)"]
    end
    subgraph StoreLayer["interview_agent/redis_store.py (RedisService)"]
        RS["RedisService Facade\n(熔断保护 · 30s 冷却恢复)"]
        RC["Real Redis Client\n(redis-py · 连接池 · Lua 原子脚本)"]
        MB["MemoryRedisLike\n(进程内线程安全 TTL / Lock / PubSub 降级实现)"]
        RS -->|"OFFERPILOT_REDIS_URL 可用"| RC
        RS -->|"未配置 / 未安装依赖 / 连接故障"| MB
    end
    SQLite[("SQLite (Source of Truth)\ninterview.db · checkpoints.db · knowledge.db")]

    DM --> RS
    MA --> RS
    WB --> RS
    KB --> RS
    WB --> SQLite
    KB --> SQLite
```

### 3.2 统一 Keyspace 命名与数据结构规范

所有 Key 遵循 `op:{env}:{domain}:{owner_hash}:...` 分层命名：
- `{env}`：`deploy`（当 `OFFERPILOT_DEPLOY=1`）或 `local`（可通过 `OFFERPILOT_REDIS_PREFIX` 自定义）；
- `{owner_hash}`：`sha256(owner)[:16]`，隔离多用户数据且不在 Key 中暴露明文用户名/路径；
- 禁止无过期时间的常驻热缓存 Key，所有 Key 均配置显式 TTL（防止内存无限膨胀），推荐 Redis 实例配置 `maxmemory-policy allkeys-lru`。

| 编号 | 能力模块 | Key 模式 | 数据结构 | 默认 TTL | 一致性与淘汰策略 |
| --- | --- | --- | --- | --- | --- |
| 1 | **分布式模型调用限流** | `op:{env}:rl:c:{client_hash}:{bucket}`<br>`op:{env}:rl:g:{bucket}` | `STRING` (Lua 原子校验+`INCR`+`EXPIRE`) | `WINDOW_SECONDS` (600s) | 单次 Lua 脚本同时判断单来源上限与全站上限，超限时**不自增计数**，杜绝竞态与超卖 |
| 2 | **会话级分布式互斥锁** | `op:{env}:lock:{owner_hash}:{scope}:{sid}` | `STRING` (`SET key token NX PX ms`) | 60s（可配置） | 释放时执行 Lua Compare-and-Delete，仅允许持锁 token 释放，防误删他人锁 |
| 3 | **请求幂等护栏** | `op:{env}:idem:{owner_hash}:{scope}:{sid}:{event_id}` | `STRING` (JSON `{payload_sha256, status, ref}`) | 86400s (24h) | 相同 `event_id` + 相同 `payload_sha256` 幂等返回；`payload_sha256` 变更立即抛出冲突 (409) |
| 4 | **不可变知识库读缓存** | `op:{env}:kb:{owner_hash}:search:{query_sha256}`<br>`op:{env}:kb:{owner_hash}:snap:{snapshot_id}` | `STRING` (JSON) | search: 1800s (30m)<br>snap: 21600s (6h) | `ksnap_*` 内容寻址不可变（含 `INDEX_VERSION`），天然无缓存失效脏读；缓存 Miss 回源 SQLite FTS5 |
| 5 | **GitHub 固定版本文件/树缓存** | `op:{env}:gh:{owner_hash}:file:{repo_hash}:{commit}:{path_hash}`<br>`op:{env}:gh:{owner_hash}:tree:{repo_hash}:{page}` | `STRING` (JSON) | file: 86400s (24h)<br>tree: 300s (5m) | 固定 `commit` 文件内容不可变；仓库列表/目录树短 TTL 兼顾新鲜度与 API 限额 |
| 6 | **SSE 实时文本与事件广播** | `op:{env}:sse:ch:{owner_hash}:{sid}`<br>`op:{env}:sse:live:{owner_hash}:{sid}`<br>`op:{env}:sse:ver:{owner_hash}:{sid}` | `Pub/Sub` + `STRING` + `INCR` | live: 300s<br>ver: 86400s | 仅存放经 `redact()` 脱敏的公开流式文本与版本号；支持多 worker 间 SSE 推送唤醒 |
| 7 | **KV-Cache 指标实时聚合** | `op:{env}:metrics:kv:{stage}`<br>`op:{env}:metrics:kv:total` | `HASH` (`HINCRBY`) | 604800s (7d) | 原子累加 `calls`、`prompt_tokens`、`cached_tokens`、`completion_tokens`、`stable_chars`、`total_chars`，零锁争用 |
| 8 | **只读幂等 LLM 精确缓存（可选）** | `op:{env}:llm:{stage}:{model_hash}:{prompt_sha256}` | `STRING` (JSON) | 3600s (1h) | 默认关闭（`OFFERPILOT_LLM_CACHE=1` 开启），仅允许纯函数只读白名单阶段（`workbench_jd_summary`、`profile_outline`、`profile_entity`、`ci_retrieve`） |

### 3.3 关键 Lua 原子脚本设计

1. **双维度限流脚本（单客户端 + 全站同时判定）**：
   ```lua
   -- KEYS[1] = client_key, KEYS[2] = global_key
   -- ARGV[1] = per_client_limit, ARGV[2] = global_limit, ARGV[3] = ttl_seconds
   local c = tonumber(redis.call('GET', KEYS[1]) or '0')
   local g = tonumber(redis.call('GET', KEYS[2]) or '0')
   if c >= tonumber(ARGV[1]) or g >= tonumber(ARGV[2]) then
     return 0
   end
   local nc = redis.call('INCR', KEYS[1])
   if nc == 1 then redis.call('EXPIRE', KEYS[1], tonumber(ARGV[3])) end
   local ng = redis.call('INCR', KEYS[2])
   if ng == 1 then redis.call('EXPIRE', KEYS[2], tonumber(ARGV[3])) end
   return 1
   ```
2. **安全锁释放脚本（防超时后误释放他人锁）**：
   ```lua
   -- KEYS[1] = lock_key, ARGV[1] = token
   if redis.call('GET', KEYS[1]) == ARGV[1] then
     return redis.call('DEL', KEYS[1])
   end
   return 0
   ```

### 3.4 高可用、熔断降级与安全红线

1. **熔断与自愈（Circuit Breaker）**：
   - Redis 读写超短超时（`socket_connect_timeout=0.5s`, `socket_timeout=0.5s`），绝不阻塞推理或 HTTP 请求。
   - 发生连接/超时异常时进入 `degraded` 状态，自动切换 `MemoryRedisLike` 兜底，并设置 30 秒冷却窗口避免每次请求重复超时重试；冷却期满自动探活恢复。
2. **安全与隐私红线**：
   - `OFFERPILOT_REDIS_URL` 仅接受 `redis://`、`rediss://`、`unix://` 协议；`health()` 接口永不输出密码或凭据。
   - **禁止写入共享 Redis 的数据**：API Key、GitHub Token、`private_profile` 联系方式（电话/邮箱/微信）、未脱敏原始草稿、LangGraph 完整私有状态。
   - 写入 LLM 精确缓存前仅限只读白名单阶段，且 Key 包含 `model` + `provider` + 完整规范化 Prompt SHA-256，防止跨模型/跨版本串数据。

### 3.5 容量估算（参考：单容器 / 100 并发访客展示部署）

| 数据类 | 单条估算 | 活跃规模 | 内存估算 |
| --- | --- | --- | --- |
| 限流计数 (`rl:*`) | ~80 B | 500 活跃 IP × 2 窗口 | < 100 KB |
| 分布式锁 + 幂等 (`lock:*`, `idem:*`) | ~250 B | 2,000 活跃事件 | ~500 KB |
| 知识库检索缓存 (`kb:*:search:*`) | ~4 KB | 1,000 热查询 | ~4 MB |
| SSE 实时状态 (`sse:live:*`) | ~4 KB | 200 活跃流 | ~800 KB |
| KV-Cache 指标 (`metrics:kv:*`) | ~512 B | 25 阶段 Hash | < 20 KB |
| 可选只读 LLM 缓存 (`llm:*`) | ~6 KB | 1,000 条 | ~6 MB |
| **合计（含 Redis 结构开销 ×2）** | — | — | **~25 MB（64~128 MB 实例即可充裕承载）** |

---

## 4. 配置项一览（环境变量）

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `INTERVIEW_KV_CACHE_MODE` | `auto` | `auto`（四层前缀+流式 usage 采集）/ `prefix_only` / `openai`（额外发 `prompt_cache_key`）/ `anthropic`（额外发 `cache_control`）/ `off` |
| `INTERVIEW_PROMPT_CACHE_KEY` | `0` | 设为 `1`/`true` 时在 OpenAI 兼容请求中附带脱敏 `prompt_cache_key` |
| `OFFERPILOT_REDIS_URL` | `""`（未配置） | 如 `redis://127.0.0.1:6379/0` 或 `rediss://...`；为空或连接失败自动透明降级到本地内存 |
| `OFFERPILOT_REDIS_PREFIX` | `op:local` / `op:deploy` | Redis Key 统一命名空间前缀 |
| `OFFERPILOT_REDIS_TIMEOUT_MS` | `500` | Redis 连接与单次命令超时（毫秒），超时即熔断降级 |
| `OFFERPILOT_LLM_CACHE` | `0` | 设为 `1`/`true` 时启用只读白名单阶段的精确响应缓存（基于 `RedisService`） |
| `OFFERPILOT_LLM_CACHE_TTL` | `3600` | 只读 LLM 精确缓存 TTL（秒） |

---

## 5. 接入清单与验证标准

### 5.1 核心代码模块

- `interview_agent/kv_cache.py`：四层前缀构建、Epoch 窗口对齐计算、多厂商 Usage 解析、前缀指纹与指标聚合。
- `interview_agent/redis_store.py`：`RedisService`、`MemoryRedisLike` 透明降级后端、Lua 原子限流与分布式锁、幂等护栏、知识库/LLM 缓存、SSE Pub/Sub、KV-Cache 指标聚合。
- `interview_agent/model_adapter.py` & `interview_agent/model_stream.py`：接入四层前缀构建、Schema 前置、流式 `usage` 采集与 400 自动降级、KV-Cache 指标上报与可选只读缓存。
- `interview_agent/comprehensive_policy.py`：升级 `build_sliding_window_context` 支持 Cache-Aligned 分片滑动窗口与静态前置排序。
- `interview_agent/observability.py` & `interview_agent/langfuse_monitor.py`：上报非敏感 KV-Cache Token 统计与 `kv_cache_hit_ratio` / `kv_prefix_ratio` 评分。
- `interview_agent/knowledge.py` & `interview_agent/api.py`：不可变知识库检索接入 `RedisService` 读缓存，`/health` 追加只读 `kv_cache` 与 `redis` 状态字段。
- `web/deploy_mode.py`：`RateLimiter` 支持注入/自动挂载 `RedisService` 实现分布式原子限流，零配置时自动回退内存实现。

### 5.2 自动化验收标准

1. **前缀稳定性断言**：工作台 ReAct 连续多步调用、`ci_next_move` 计时器递增与多轮对话、以及 `json_object` 模式 Schema 前置均保持 Tier 0 + Tier 1 字节级 100% 一致；Epoch 窗口在步长周期内保持历史区严格 Append-Only。
2. **协议与观测断言**：覆盖 OpenAI / DeepSeek / Anthropic / 流式 SSE 四种 `usage` 格式解析；验证 `stream_options` / `prompt_cache_key` / `json_schema` 遇到 HTTP 400 无损降级且不消耗业务修复额度；验证 Langfuse 上报包含 `kv_cache_hit_ratio` 且零隐私泄露。
3. **Redis 与降级断言**：验证未配置 Redis 与 Redis 故障熔断时自动切换 `MemoryRedisLike`；验证 Lua 原子限流（单 IP & 全站）、分布式锁防误释放、幂等冲突 409、知识库读缓存命中与回源、KV-Cache 指标聚合、白名单只读 LLM 缓存隔离。
4. **全量回归**：原有 `interview_agent/tests` 与 `tests` 保持 100% 通过。


---

## 6. Reflection：申请草稿「核验 → 改稿」闭环

### 6.1 背景

原有流程是**只拦截、不改稿**：`workbench_draft` 生成后经确定性闸门与语义核对，一旦不通过就把原因返回给用户（`needs_input`），核对意见没有回传给生成模型。

### 6.2 流程

```mermaid
flowchart TD
    G["workbench_draft 生成"] --> NF{"new_facts 非空?"}
    NF -->|"首轮"| U1["请用户补充材料（原逻辑）"]
    NF -->|"改稿轮"| R["改稿失败：沿用上一轮核对结论拒绝"]
    NF -->|"否"| V["verify_draft\n确定性闸门 → 场景核验 → 语义核对"]
    V -->|"通过"| OK["生成 artifact\nreview.self_revisions / revision_trace"]
    V -->|"不通过"| C{"可改稿且未超次数?"}
    C -->|"否"| REJ["事实核对未通过（注明已自动修改 N 次）"]
    C -->|"是"| FB["revision_guidance 结构化反馈\n+ draft_revising 事件"]
    FB --> G
```

### 6.3 关键设计

| 项 | 说明 |
| --- | --- |
| 结构化核对结论 | `draft_issue(section, problem, message, excerpt, claim_ids, detail, revisable)`：`message` 面向用户（文案与原版一致），其余字段供改稿使用 |
| 问题分类 | 确定性：`unknown_claim` / `unsupported_number` / `contact_info` / `role_inflation` / `job_scenario`；语义：`job_only` / `unsupported` / `uncertain` / `job_mismatch` / `unverified_excerpt` |
| 不改稿的情况 | 核对服务异常（`review_unavailable`、`scenario_check_unavailable`）与核对器无法定位问题（`unlocated`）：没有可执行的反馈，不做盲目重写 |
| 改稿输入 | 在原请求末尾追加 `rejected_draft`、`revision_feedback`（section / problem / excerpt / claim_ids / guidance）、`revision_round`；`job` / `confirmed_claims` / `profile` / `previous_bullets` / `instruction` 与首轮字节级一致，复用 KV-Cache 前缀 |
| 改稿约束 | 指令要求只能删减、收紧或改回原句，禁止补充事实；改稿轮若输出 `new_facts`，视为改稿失败 |
| 次数上限 | `WorkbenchWorkflow(draft_revisions=1)`，默认最多自动改 1 次（共 2 次生成）；设为 `0` 即关闭闭环。改稿在单次工具调用内完成，不占 ReAct 12 步配额 |
| 兜底 | 每一轮改稿都重新走完整的确定性闸门与语义核对，闭环不会放宽任何校验 |
| 可观测 | 事件 `draft_revising`（只含段落位置与问题类型）；artifact `review.self_revisions` 与 `revision_trace`；成功提示附「已按事实核对意见自动修改 N 次」；失败提示保持 `事实核对未通过。` 前缀，兼容前端已有的重试按钮解析 |

### 6.4 验收

`interview_agent/tests/test_workbench_revision.py` 覆盖：确定性问题回传并修复、语义核对摘录驱动改稿、持续问题在上限后拒绝、服务异常不重写、改稿冒出新事实仍按原结论拒绝、`draft_revisions=0` 关闭闭环、改稿请求复用首轮 KV-Cache 前缀。


---

## 7. Reflection 扩展：工具失败反思、写前自审与会话级经验记录

在「核验 → 改稿」闭环基础上，工作台 Agent 补齐了其余三项受限 Reflection 机制，全部遵循**确定性兜底优先、隐私脱敏、不破坏 KV-Cache 前缀**原则。

### 7.1 三项机制速览

| 机制 | 触发条件 | 契约 / 护栏 | 退出与防死循环 |
| --- | --- | --- | --- |
| **工具失败反思步** (`workbench_reflect`) | 工具返回 `recoverable=True` 的失败或空结果（业务桥接非 200 且非 401/403、`search_jobs` / `recommend_jobs` 0 命中或全被风险拦截） | `ToolReflection`：`diagnosis`、`verdict` (`retry_adjusted` / `switch_strategy` / `ask_user`)、`next_guidance`、`user_question`、`lesson` | 默认每轮最多反思 1 次（`tool_reflections=1`），计入原 12 步上限；反思服务异常时安全回退原 `needs_input` |
| **写前轻量自审** (`workbench_precheck`) | 首次执行写类业务工具（`BUSINESS_TOOLS[action][2] == "write"`，已幂等去重命中的重复调用跳过） | **第一层确定性护栏**（0 模型开销）：拦截用户「先别/暂不」指令、缺本机笔记链接、风险阻断岗位入队、未知简历版本/邮件编号；<br>**第二层轻量模型自审**（`WritePrecheck`）：核对意图对齐、参数真实性与范围克制 | 未通过直接降级为 `ask`（`waiting_input`），不进入 `committing`、不调用底层写接口；模型异常采用 **Fail-Closed** 拦截并请用户确认；`write_precheck=None` 时对 `live_model` 自动开启，可通过 `OFFERPILOT_WORKBENCH_PRECHECK=0/1` 控制 |
| **会话级经验记录** (`data["lessons"]`) | 草稿事实核对问题、工具失败反思提炼的 `lesson`、写前自审拦截原因 | 写入前统一经 `redact()` 脱敏并截断至 160 字，按 `(source, action, problem, lesson)` 去重，滑动保留最近 8 条 | 单轮开始时冻结快照 `run_lessons` 并注入 KV-Cache **Tier 2**（位于 `job` 之后、`messages`/`observations` 之前），既支持跨轮避坑，又保证同轮 ReAct 与草稿改稿的前缀零抖动 |

### 7.2 验收

`interview_agent/tests/test_workbench_reflection.py` 覆盖：空搜索反思换词自愈、单轮反思上限防死循环、业务 HTTP 400 反思转提问与 403 不反思、反思服务异常安全回退、确定性写前护栏（暂缓词/风险阻断岗位/缺失简历版本）、模型写前自审拦截/放行/Fail-Closed、以及会话经验脱敏/去重/上限/跨轮注入与 KV-Cache 键序断言。
