# Realtime Voice Copilot — 金融实时语音坐席副驾驶 (MVP)

> **定位**：面向金融综合客服 / 贷后与分期咨询场景的**实时语音 AI 副驾驶工作台**（全新独立项目，严格遵循 SDD / OpenSpec 规范驱动开发）。
> **核心理念**：以人工客服为主导（强制伴随、默认静默旁听、弱耦合非阻塞），在通话过程中并行提供**三维度实时合规风控**与**基于内部知识库（RAG）的防胡编业务辅助**，全链路日志与审计数据自动沉淀并反哺自建五维 Benchmark。

---

## 一、30 秒一键启动与验收（零外部依赖，Python 3.10+ 开箱即用）

无需安装任何第三方依赖，克隆仓库后即可直接运行完整前后端闭环、自动化验收与五维评测：

```bash
# 1. 启动端到端 MVP Demo（HTTP + 原生 WebSocket + SQLite 五表审计 + 结构化 JSONL 日志）
./demo/start.sh
# 浏览器打开: http://127.0.0.1:8765

# 2. 运行五维 Benchmark 评测套件（直连真实后端引擎与 SQLite 审计库，共 46 项门禁校验）
python3 -m benchmark.run_benchmark

# 3. 运行 11 项自动化验收测试（8 项 PRD 红线 + 3 项 HTTP/WS 安全、断线续传与僵尸会话回收 E2E，严格检查零资源泄漏）
python3 -W error::ResourceWarning -m unittest discover -s tests -v
```

---

## 二、1 分钟接入真实 ASR API 与公司内部大模型 API（BYOM 隐私优先）

项目默认内置零密钥本地引擎以便开箱演示；**只需复制 `.env.example` 为 `.env` 并填入接口参数，无需改一行代码即可立刻切换至真实语音识别与真实内部大模型**：

```bash
cp .env.example .env
```

- **接入内部大模型（OpenAI-Compatible，如私有部署 vLLM / SGLang `Qwen2.5-14B-Instruct`）**：
  - 填写 `LLM_BASE_URL`、`LLM_API_KEY`、`LLM_MODEL`。
  - 接入后自动启用：**真 SSE 流式推卡（`stream=true`）** + **20 轮多轮上下文注入** + **大模型合规语义 JSON 复核**，超时（`<= 4s`）自动熔断降级，绝不阻塞通话。
- **接入实时 ASR API（如私有化 FunASR 网关或公司内部 ASR 服务）**：
  - 填写 `ASR_API_URL`、`ASR_API_KEY`、`ASR_MODEL`。
  - 后端 `PlugInAsrAdapter` 与 WebSocket `audio.chunk` 通道自动将实时音频流转写送入双声道引擎。

---

## 三、核心架构与业务闭环能力

| 模块 | 实现位置 | 核心能力 |
| :--- | :--- | :--- |
| **OpenSpec SDD 规范** | `openspec/` | 完整 PRD 共识（`proposal.md`）、前沿架构与内存治理（`design.md`）、5 份领域 Spec 与任务清单（`tasks.md`） |
| **实时引擎与三维度合规** | `src/backend/engine/call_session.py` | 左右声道物理隔离（客户骂人零误扣）、`关键词`/`大模型`/`语气`三路并行叠加 + 单维度/12s 时间窗防抖、0 分单向静音 + AI 播报 + 10s 转接倒计时 |
| **防胡编 RAG 与业务辅助** | `src/backend/adapters/interfaces.py` | 简化口语核实、家人代接严格禁推产品、RAG 允许/禁止/相似度 `< 0.55` 硬兜底防幻觉、反复提问只增不删 |
| **隐私脱敏与安全护栏** | `src/backend/pipeline/redactor.py` | 口语数字 ITN 规整 + 手机号/身份证/银行卡脱敏 + Prompt Injection 注入拦截 + 禁止坐席关闭 AI 助手 |
| **全链路审计与结构化日志** | `src/backend/storage/` & `src/backend/runtime/logger.py` | 异步非阻塞 SQLite 5 张表全量入库（含 5 类 `call_end_reason` 枚举）+ 每日轮转结构化 JSONL 日志（`data/logs/`）+ `/api/calls/{id}` 实时查询 |
| **高可用与内存治理** | `src/backend/server.py` & `src/backend/runtime/memory_guard.py` | WebSocket 断线 `session.resume` 无损恢复（保留旧卡与分数）、掉线丢帧不补跑、20 轮滑窗与 10s 音频缓冲、Worker `draining` 优雅回收、Prometheus `/metrics` |
| **坐席工作台前端** | `src/frontend/index.html` | 获批 v1.3 视觉规范：低饱和度三区分色、50/50 布局、麦克风权限与电平、默认展开扣分明细、可见滚动条与自动滚底 |

---

## 四、日志反哺 Benchmark 飞轮（Bad-Case 持续演进）

线上或演示过程中产生的每一通通话都会完整落盘至 SQLite（`data/audit.db`）和结构化日志（`data/logs/copilot_YYYYMMDD.jsonl`），支持一键将 Bad Case 导出为标准 Benchmark 回归测试集：

```bash
# 方式 1：命令行批量导出低分/异常通话为 Benchmark JSONL 测试集
python3 -m benchmark.export_badcases --max-score 80

# 方式 2：通过 HTTP API 导出指定通话
curl http://127.0.0.1:8765/api/calls/<CALL_ID>/export-benchmark
```

### 当前五维 Benchmark 实测结果（直连真实后端引擎）
完整报告见 [benchmark/reports/latest_report.md](benchmark/reports/latest_report.md)：
- **正确性 (Correctness)**：`15/15 PASS (100.0%)`
- **安全性与隐私 (Safety & Privacy)**：`8/8 PASS (100.0%)`
- **鲁棒性 (Robustness)**：`8/8 PASS (100.0%)`
- **异常处理与容错 (Exception Handling)**：`8/8 PASS (100.0%)`
- **稳定性与内存治理 (Stability & Memory Soak)**：`7/7 PASS (100.0%)`（120 并发通话，残留 Task 增量 `0`，堆内存收敛）

---

## 五、目录结构

```text
realtime-voice-copilot/
├── openspec/                  # SDD 核心规范（config.yaml / specs / changes）
├── data/mock/                 # 金融规章制度、红线词库、产品话术、政策 KB、CRM 与 3 套剧本
├── src/
│   ├── backend/               # 实时引擎、BYOM LLM/ASR 适配器、脱敏、内存治理、SQLite 审计与 WS 服务端
│   └── frontend/index.html    # 对接真实 WebSocket 的 v1.3 坐席工作台
├── prototype/index.html       # 独立单文件交互原型基线 (v1.3)
├── demo/start.sh              # 一键启动脚本
├── tests/                     # 8 项 PRD 红线自动化验收测试
├── benchmark/                 # 五维 Benchmark 套件、数据集、内存压测与日志 Bad-Case 导出工具
└── .env.example               # 公司内部大模型与 ASR API 接入配置模板
```
