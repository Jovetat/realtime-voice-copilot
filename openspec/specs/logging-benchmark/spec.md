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
- **R3 (自建 Benchmark 评测体系 — 纳入正式技术落地计划)**：
  - 项目 MUST 基于沉淀的真实/模拟日志与录音数据，建设可重复运行的离线回放 Benchmark 套件。
  - Benchmark MUST 量化评测以下核心指标，作为模型替换、Prompt 迭代与架构调优的准入依据：
    1. **端到端延迟分布**：P50 / P95 / P99（验证严格满足 `<= 8s` 红线与 `<= 800ms` 工程目标）。
    2. **三维度合规准确率**：关键词/大模型/语气维度的召回率（Recall）、误报率（False Positive Rate）与防抖有效性。
    3. **RAG 推荐质量与防幻觉率**：制度命中准确率与无依据时的拒答兜底率。
    4. **高并发与内存稳定性**：长时多路回放压测（Soak Test）下的吞吐量与 RSS 内存收敛情况。
