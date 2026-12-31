# Spec: Full-Pipeline Audit Logging, Persistence & Benchmark

> Status: PRD v1.0 Frozen (Ready for Detailed Design & Tasks)

## 1. Overview
定义通话全过程的数据持久化存库规范、通话结束状态枚举，以及用于后续模型迭代与性能评估的自建 Benchmark 体系规范。

## 2. Core Requirements
- **R1 (全链路日志与数据存库)**：
  - 系统 MUST 将每通通话的以下完整过程数据持久化写入数据库/对象存储：
    1. **完整原始双声道语音录音**（按安全合规要求加密存储）。
    2. **完整 ASR 转写记录**（包含 `utterance_id`、声道/角色、临时/定稿文本及毫秒级时间戳）。
    3. **AI 完整推理与决策日志**（关键词命中记录、RAG 检索片段与相似度、大模型输入/输出摘要、语气识别置信度、各阶段耗时）。
    4. **全量卡片推送与扣分明细**（推送时间、卡片类型、触犯条款、扣分维度与分值、端到端延迟）。
- **R2 (通话结束原因分状态入库)**：
  - 每通通话结束时 MUST 记录明确的结束状态枚举（`call_end_reason`）并入库：
    - `CUSTOMER_SILENCE_10S_AGENT_HANGUP`：客户连续 10 秒无声音后，客服点击挂断。
    - `CUSTOMER_HANGUP_NORMAL`：客户在正常对话过程中主动挂断。
    - `CUSTOMER_HANGUP_DURING_TRANSFER`：触发分扣光转接倒计时期间，客户提前挂断。
    - `TRANSFER_COMPLETED`：分扣光 10 秒倒计时完成，成功进入转接状态。
    - `SYSTEM_ERROR_OR_FORCE_CLOSE`：其他异常或强制结束状态。
- **R3 (自建五维 Benchmark 评测体系 — 已落地 `benchmark/`)**：
  - 项目 MUST 基于沉淀的真实/模拟日志与结构化事件流，建设可重复运行的离线回放与并发压测 Benchmark 套件（`benchmark/run_benchmark.py` + `benchmark/datasets/*.jsonl` + `benchmark/soak_memory_test.py`）。
  - Benchmark MUST 量化评测以下 **5 大核心维度**，作为模型替换、Prompt 迭代与架构调优的硬门禁依据：
    1. **正确性（Correctness）**：声道隔离、三维度叠加与单维度/时间窗防抖、0 分单向静音与 10s 转接闭环、简化口语核实与家人代接禁推、RAG 允许/禁止/防幻觉兜底、只增不删、10s 静音解锁挂断与 5 类 `call_end_reason` 枚举。
    2. **安全性与隐私（Safety & Privacy）**：客户/坐席语音 Prompt Injection 防御、手机号/身份证/银行卡及口语数字 ITN 防绕过 PII 脱敏、禁止关闭 AI 助手、跨通话零串线隔离、违规洗白征信拦截与 BYOM 零外部外发。
    3. **鲁棒性（Robustness）**：左右声道并发双讲（Barge-in）、静音 9.5s 插话归零、ASR 空白/噪音忽略、同句乱序/重复帧幂等、长口水话夹杂敏感词、>500ms 背压丢帧与 `<= 20` 轮有界滑窗。
    4. **异常处理与容错（Exception Handling）**：AI 掉线留旧卡+丢离线音频+`[2,4,8,10,10]` 退避 5 次降级、重连不补跑、LLM 超时熔断不阻塞快路径、RAG/语气模型单点崩溃隔离、审计 DB 写慢非阻塞隔离、畸形/100KB 异常包防御。
    5. **稳定性与内存治理（Stability & Memory Soak）**：高频多路并发压测下的 P50/P95/P99 延迟（硬红线 `<= 8s`）、零幽灵 `asyncio.Task` 泄漏、堆内存收敛与 Worker 达上限触发 `draining` 优雅回收。
