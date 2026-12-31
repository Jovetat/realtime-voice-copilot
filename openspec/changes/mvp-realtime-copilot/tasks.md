# Tasks & Acceptance Checklist: MVP Realtime Voice Copilot

> Status: Ready for Execution (Self-Contained SDD Plan)
> Scope: 仅凭 `openspec/`（`config.yaml` + `specs/` + `proposal.md` + `design.md` + 本文件）即可驱动 AI 或研发团队完整实现、测试并验收 MVP 闭环。
> Last Updated: 2026-12-31

---

## Phase 0: 金融业务 Mock 数据集与规则配置（`data/mock/`）
> 目标：构建结构化、可热更新的金融综合客服 Mock 资产，作为合规计分、RAG 检索与演示剧本的唯一数据源。

- [x] **T0.1 创建 Mock 公司规章制度与扣分表** (`data/mock/compliance_rules.json`)
  - 包含：制度编号、条款名称、所属维度（`keyword` / `llm` / `tone`）、扣分值（一般 `10~15` 分，严重 `20~30` 分，确保单通 `100` 分初始分不会因一句话直接扣光）。
  - 覆盖条款：辱骂/人身贬损、威胁联系单位/第三方、语气恶劣/怒吼、未做开场口语确认即透露账务、违规承诺洗白征信、非本人接听推销产品。
- [x] **T0.2 创建 Mock 红线关键词库与产品触发词库** (`data/mock/keywords.json`)
  - 红线词库（供 AC 自动机毫秒级扫描）：辱骂词、威胁词（如“打给你单位”、“听不懂人话”等）。
  - 产品触发词库（如“利率”、“分期”、“周转紧”、“月供”）。
- [x] **T0.3 创建 Mock 金融分期产品库与标准话术库** (`data/mock/products_and_scripts.json`)
  - 包含「安心 6 期」「优享 12 期」等产品参数（期数、参考月费率、年化单利区间、提前结清政策）及对应推荐话术、降温致歉话术、家人代接保护话术、RAG 无依据兜底话术。
- [x] **T0.4 创建 Mock 内部制度知识文档（供 RAG 检索）** (`data/mock/policy_kb.json`)
  - 必须显式包含三类对比条目：
    1. **明确允许**：《贷后宽限期管理办法》第 2.1 条（首次轻度逾期可申请 3 天免息宽限期）；提前结清免违约金。
    2. **明确禁止**：《征信合规管理红线》第 1.4 条（严禁人工删除/修改征信记录或口头承诺洗白）。
    3. **故意留白区**（用于验证防胡编）：不包含“免息延期 3 年”等非常规政策。
- [x] **T0.5 创建 3 套标准演示剧本事件流** (`data/mock/scenarios/*.jsonl`)
  - `scenario_a_conversion.jsonl`：正常高转化（口语核实 $\rightarrow$ 制度允许 3 天宽限期 $\rightarrow$ 推荐安心 6 期 $\rightarrow$ 客户 10s 无声解锁挂断）。
  - `scenario_b_policy_boundary.jsonl`：制度边界检验（制度允许 vs 制度禁止 vs 无依据兜底 + AI 掉线重连）。
  - `scenario_c_violation_transfer.jsonl`：合规失控（三维度叠加扣分至 `0` 分 $\rightarrow$ 单向静音 + AI 播报 + 10s 倒计时转接）。
- [x] **T0.6 准备客户 CRM 画像 Mock 数据** (`data/mock/crm_profiles.json`)
  - 包含客户姓名、脱敏手机号（`138****3921`）、在贷总额、本期应还、账期状态、消费倾向、历史产品、还款意愿。

**Phase 0 验收标准**：所有 JSON/JSONL 文件通过 Schema 校验脚本，无语法错误，且能被后端模块热加载。

---

## Phase 1: 全链路审计存库层（`src/backend/storage/`）
> 目标：实现 [logging-benchmark/spec.md](../../specs/logging-benchmark/spec.md) 要求的全过程持久化存库（MVP 默认 SQLite 零依赖启动，通过 SQLAlchemy/接口无缝切换生产 PostgreSQL）。

- [x] **T1.1 设计并实现数据库表结构** (`src/backend/storage/models.py`)
  - `calls`：`call_id`、`agent_id`、`customer_id`、`started_at`、`ended_at`、`final_score`、`identity_status`、`call_end_reason`（严格枚举：`CUSTOMER_SILENCE_10S_AGENT_HANGUP` / `CUSTOMER_HANGUP_NORMAL` / `CUSTOMER_HANGUP_DURING_TRANSFER` / `TRANSFER_COMPLETED` / `SYSTEM_ERROR_OR_FORCE_CLOSE`）、`audio_uri`。
  - `asr_utterances`：`utterance_id`、`call_id`、`channel`（`left_agent` / `right_customer`）、`is_final`、`text`、`timestamp_ms`。
  - `compliance_deductions`：`id`、`call_id`、`utterance_id`、`dimension`（`keyword` / `llm` / `tone`）、`rule_id`、`rule_title`、`points`、`latency_ms`、`created_at`。
  - `assist_cards`：`card_id`、`call_id`、`card_type`、`title`、`content`、`verdict`（`allow` / `deny` / `fallback` / `null`）、`latency_ms`、`created_at`。
  - `ai_inference_logs`：`id`、`call_id`、`stage`（`asr` / `presidio` / `rag` / `llm` / `tone`）、`input_redacted`、`output_summary`、`latency_ms`、`error`。
- [x] **T1.2 实现异步非阻塞写入队列** (`src/backend/storage/audit_writer.py`)
  - 使用独立有界 `asyncio.Queue` 批量异步落盘，数据库写慢或异常时 **MUST NOT** 阻塞实时语音与推送链路。
- [x] **T1.3 实现录音存储抽象层** (`src/backend/storage/audio_store.py`)
  - MVP 落盘本地加密目录，生产接口对接 MinIO（AES-256）。

**Phase 1 验收标准**：模拟完成一通通话后，5 张表均有完整关联记录，`call_end_reason` 准确无误，且模拟数据库延迟 500ms 时主推送延迟增加 `< 5ms`。

---

## Phase 2: 后端实时引擎、三路并行与内存治理（`src/backend/`）
> 目标：严格落地 [design.md](./design.md) 的可替换适配器架构、三维度并行计分、RAG 防胡编与 5 项内存治理机制。

- [x] **T2.1 定义核心可替换接口层** (`src/backend/adapters/interfaces.py`)
  - `AudioTransportAdapter`（LiveKit WebRTC / WebSocket 模拟双轨）
  - `AsrAdapter`（FunASR 流式 / Mock）
  - `ToneAdapter`（SenseVoice-Small / Mock）
  - `LlmAdapter`（公司内部 OpenAI-Compatible API，读取 `.env` 中 `LLM_BASE_URL`、`LLM_API_KEY`、`LLM_MODEL`；无密钥时自动降级本地规则模拟引擎，确保零配置可跑通 Demo）
  - `RagAdapter`（Qdrant 混合检索 / 本地内存 BM25+向量检索）
- [x] **T2.2 实现隐私脱敏与 ITN 管线** (`src/backend/pipeline/redactor.py`)
  - 口语数字规整（ITN）$\rightarrow$ 裁剪版 Presidio / 中国手机号、身份证、银行卡正则脱敏（`<PHONE_1>` 等占位符）$\rightarrow$ 本地内存映射表还原。
- [x] **T2.3 实现三维度并行合规计分引擎** (`src/backend/engine/call_session.py`)
  - **严格左声道隔离**：仅 `channel == left_agent` 允许进入扣分流程；右声道（客户）绝不扣客服分。
  - **三路并行扇出（`asyncio.gather` / `create_task`）**：
    1. `关键词`（内存级高速扫描，消费流式 Interim & Final，`< 5ms`）。
    2. `大模型`（异步调用内部 LLM + RAG 规章制度复核）。
    3. `语气`（独立语气模型检测）。
  - **单维度防抖（Debounce）**：同一 `utterance_id` 在同一维度内最多扣 1 次分；语气维度额外加 `10~15s` 时间窗防抖。
  - **分扣完处置（`score <= 0`）**：立即下发 `agent_mute` 指令、触发预合成转接语音播报事件、启动 10 秒倒计时与 UI 模拟通知组长事件。
- [x] **T2.4 实现实时业务辅助引擎（右声道 + RAG）** (`src/backend/engine/call_session.py`)
  - **身份状态机**：监听开场白及客户口头确认（“是/本人” $\rightarrow$ `VERIFIED`）；识别家人/第三方代接（`FAMILY_PROXY` $\rightarrow$ 立即拦截一切产品推荐并推送代接保护话术）。
  - **RAG 制度核查与防胡编**：命中明确制度输出 `allow` / `deny` 结论与依据；检索相似度 `< 0.55` 时**硬拦截大模型自由生成**，直接返回标准兜底卡。
  - **流式推送协议**：推送 `card.thinking` $\rightarrow$ `card.delta`（流式打字机）$\rightarrow$ `card.done` 事件，不合并重复提问、不自动删除旧卡。
- [x] **T2.5 实现右声道 10 秒客户无声检测器** (`src/backend/engine/call_session.py`)
  - 基于右声道 VAD 状态持续计时，连续 `>= 10s` 无声时向前端推送 `hangup.unlocked = true`；客户一旦重新开口立即归零重新锁定（转接倒计时期间强制锁定）。
- [x] **T2.6 实现内存增长 5 项专项治理与健康指标** (`src/backend/runtime/memory_guard.py`)
  - 有界环形音频缓冲（单路 `<= 10s`）与滑窗上下文（`<= 20 轮`）。
  - 背压丢帧：队列积压 `> 500ms` 自动丢弃旧帧并记录 `dropped_frames` 指标。
  - 挂断/新通话重置：强制 `cancel()` 该 `call_id` 下全部关联 `asyncio.Task` 并释放引用。
  - Worker 回收钩子：累计处理达 `MAX_CALLS_PER_WORKER`（默认 200）或 RSS 达阈值（默认 75%）时标记 `draining` 并在空载时优雅退出。
  - 暴露 `/metrics`（Prometheus 格式：各链路延迟直方图、活跃连接数、RSS 内存、丢帧数）。

**Phase 2 验收标准**：后端单元测试全部通过；单句三路并行模拟延迟：关键词 `< 50ms`，模拟/内部 LLM 首字 `< 800ms`，超时熔断 `<= 4s` 自动降级不阻塞。

---

## Phase 3: 前端坐席工作台与真实 WebSocket/WebRTC 联调（`src/frontend/` & `demo/`）
> 目标：以 [prototype/index.html](../../../prototype/index.html)（v1.3）为 UI 视觉基线，对接真实后端服务，打造可运行 MVP Demo。

- [x] **T3.1 对齐 v1.3 视觉规范构建工作台前端** (`src/frontend/index.html`)
  - 保持低饱和度三区色彩划分（左侧可伸缩演练栏 `#ECEFF5`、中间主通话区 + 暖米 CRM `#FAF9F5`、右侧灰蓝 AI Agent 容器 `#EAF0F9` + 凹槽滑动窗口 `#E3EAF5`）。
  - 保持 `50% / 50%` 左右均衡比例、坐席与客户 SVG 插画头像、紧凑对话流与底部语音工具栏。
  - 右侧合规区：三维度简称与专属 Icon（`关键词`/`大模型`/`语气`）、默认展开可隐藏扣分明细、独立可见滚动条 + 流式打字机 + 自动滚底与「↓ 回到最新建议」浮标。
- [x] **T3.2 接入浏览器麦克风权限与实时通信** (`src/backend/server.py` & `src/frontend/index.html`)
  - 进入页面弹出真实麦克风权限申请（`getUserMedia` + Web Audio 实时声波电平，拒绝可无缝降级模拟模式）。
  - 对接后端原生 RFC 6455 WebSocket（`/ws/call`），实时接收 `asr.update`、`score.deduct`、`card.thinking/delta/done`、`silence.progress`、`transfer.start`、`ai.status` 事件。
- [x] **T3.3 实现前端容错与跨通话状态隔离**
  - **强制伴随**：界面绝不渲染任何关闭/挂断 AI 助手的按钮。
  - **指数退避重连**：断线后按 `2s -> 4s -> 8s -> 10s -> 10s` 最多重连 5 次，保留已有卡片不清空，状态栏提示「AI 助手正在重连」，5 次失败降级为「暂时离线 + 手动重试」。
  - **新通话全量重置**：接通新通话瞬间清空右侧卡片流、总分归 `100`、CRM 账务重新脱敏、重置静音计时与身份状态。
- [x] **T3.4 封装一键可运行 MVP Demo 启动入口** (`demo/start.sh` & `.env.example`)
  - 提供 `.env.example`（清晰标注如何配置公司内部模型 `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL`）与一键启动脚本 `./demo/start.sh`，支持**不填外部 Key 直接本地跑通完整闭环**，也支持**填入内部模型 Key 体验真实大模型推理**。

**Phase 3 验收标准**：本地一键启动后，浏览器打开即可完成 3 套随机剧本联调与麦克风交互，所有状态流转与 v1.3 原型 100% 一致，且后端数据库真实落盘审计记录。

---

## Phase 4: 严格自动化验收测试（Given / When / Then）与自建 Benchmark（`benchmark/`）
> 目标：用可重复运行的自动化测试与离线回放 Benchmark 验证所有 PRD 红线与内存稳定性。

- [x] **T4.1 编写 8 个核心业务与边界红线自动化测试** (`tests/test_prd_acceptance.py`)
  1. **声道隔离**：*Given* 右声道（客户）说出辱骂词，*When* 经过合规引擎，*Then* 客服合规总分 MUST 保持 `100` 不扣分。
  2. **三维度叠加 + 单维度防抖**：*Given* 左声道同一 `utterance_id` 触发 2 次临时转写 + 1 次定稿且命中关键词/大模型/语气，*When* 计分完成，*Then* 三个维度各最多扣 1 次分（总计 3 条记录），不得出现单维度重复扣分。
  3. **分扣光处置闭环**：*Given* 客服总分扣至 `<= 0`，*When* 触发处置引擎，*Then* 立即输出坐席单向静音事件、AI 转接播报事件、10 秒倒计时、锁定挂断按钮，且结束入库状态为 `TRANSFER_COMPLETED`。
  4. **10 秒静音解锁挂断**：*Given* 正常通话中右声道静音 `9s`，*When* 客服尝试挂断，*Then* 挂断被拒绝；*When* 右声道连续静音达 `10s`，*Then* 挂断解锁且结束入库状态为 `CUSTOMER_SILENCE_10S_AGENT_HANGUP`。
  5. **家人代接禁推产品**：*Given* 客户表明“我是他爱人/家人”，*When* 后续问及分期产品或利率，*Then* 产品推荐卡片推送数 MUST 为 `0`，仅输出代接保护话术，CRM 金额保持脱敏。
  6. **RAG 防胡编兜底**：*Given* 客户询问制度库不存在的“免息延期 3 年”，*When* RAG 相似度 `< 0.55`，*Then* MUST 输出标准兜底卡（禁止自由编造承诺）。
  7. **AI 掉线容错**：*Given* 右侧已有 2 张卡片且 AI 连接断开，*When* 处于重连期，*Then* 左侧通话持续正常、右侧 2 张旧卡不被清空、退避重连最多 5 次、重连后不补跑掉线期间音频。
  8. **跨通话零串数据**：*Given* 上一通通话剩 `45` 分且有 4 张卡片，*When* 新通话接通，*Then* 总分重置为 `100`、右侧卡片清空、身份状态重置为 `UNVERIFIED`、旧通话 Task 全部取消。
- [x] **T4.2 搭建离线回放五维 Benchmark 评测套件** (`benchmark/run_benchmark.py` & `benchmark/datasets/*.jsonl`)
  - 已完成 4 类结构化测试集（共 39 条核心场景用例）：`correctness.jsonl`（15 条）、`safety_security.jsonl`（8 条）、`robustness.jsonl`（8 条）、`exception_handling.jsonl`（8 条）。
  - 支持通过统一 `AgentUnderTest` 接口无缝对接 `ReferenceBaselineAgent` 或后续真实后端服务，自动输出 Markdown/JSON 报告（含 P50/P95/P99/Max 延迟与硬红线 `<= 8000ms` 门禁）。
- [x] **T4.3 编写稳定性与内存治理压测脚本（Soak Test）** (`benchmark/soak_memory_test.py`)
  - 模拟高频并发建连 $\rightarrow$ 双声道推流 $\rightarrow$ 混合正常挂断/10s 静音挂断/0 分转接/异常强断循环，内置 7 项硬断言（零幽灵 `asyncio.Task` 泄漏、有界 20 轮滑窗与 10s 音频缓冲、>500ms 背压丢帧、Traced Heap 收敛、Worker `draining` 优雅回收）。

**Phase 4 验收标准**：`pytest` 8/8 红线用例全部通过；Benchmark 报告成功生成；Soak Test 内存曲线收敛通过。

---

## Phase 5: 交付物核验与 OpenSpec 归档
- [x] **T5.1 核验交付物完整性**：已全面核验 `openspec/`、`prototype/index.html`、`demo/start.sh`、`src/`、`tests/`（含 `test_prd_acceptance.py` 与 `test_server_e2e.py`）、`benchmark/`（含 `backend_adapter.py` 与 `export_badcases.py`）与 `README.md` 全部对齐且安全加固完成。
- [x] **T5.2 诚实记录已验证项与待接入实测项**：
  - **已充分验证**：后端真实引擎三维度并行计分与防抖、左右声道隔离、0 分静音与转接闭环、10s 静音解锁挂断、家人代接禁推、RAG 防胡编兜底、ITN+PII 脱敏与多轮上下文零明文、Prompt Injection 防御、WS `session.resume` 无损重连、1MB 帧防 DoS 与 TTL 僵尸会话回收、SQLite 五表非阻塞审计落盘、结构化 JSONL 日志、五维 Benchmark 46 项门禁与内存收敛压测。
  - **待填入线上凭据/接入真实线路后实测**：公司内部真实大模型 QPS/TTFT 压测、真实 8kHz 电信窄带录音 FunASR 识别率（WER/CER）、SenseVoice-Small 真实声学语气误报率、LiveKit WebRTC 真实双声道媒体流压测。
- [ ] **T5.3 归档变更**：待线上实测通过后将本变更规范合并归档至 `openspec/changes/archive/`。
