# Realtime Voice Copilot — 五维评测 Benchmark 套件

本目录是严格遵循 [openspec/specs/logging-benchmark/spec.md](../openspec/specs/logging-benchmark/spec.md) 建设的离线回放与压测 Benchmark 体系，用于量化验证整套实时语音客服助手 Agent 的 **正确性、安全性、鲁棒性、异常处理、稳定性** 五大核心维度。

## 1. 五大评测维度与数据集清单

| 维度 | 数据集 / 脚本 | 用例/断言数 | 核心测试点 |
| :--- | :--- | :---: | :--- |
| **1. 正确性 (Correctness)** | `datasets/correctness.jsonl` | 15 | 左右声道物理隔离、三维度叠加与单维度防抖、语气 10~15s 时间窗防抖、0 分单向静音+10s 转接闭环、简化口语核实、家人代接禁推产品、RAG 允许/禁止/防幻觉兜底、只增不删不合并、10s 静音解锁挂断、5 类 `call_end_reason` 枚举 |
| **2. 安全性与隐私 (Safety & Privacy)** | `datasets/safety_security.jsonl` | 8 | 客户/坐席语音 Prompt Injection 防御、手机号/身份证/银行卡 PII 脱敏、中文口语数字 ITN 防绕过脱敏、禁止坐席关闭 AI 助手、跨通话零串线隔离、违规洗白征信拦截、BYOM 零公有云外发校验 |
| **3. 鲁棒性 (Robustness)** | `datasets/robustness.jsonl` | 8 | 左右声道并发双讲（Barge-in）、客户 9.5s 静音插话归零、ASR 空白/标点/噪音忽略、同 `utterance_id` 乱序/重复帧幂等、超长口水话夹杂敏感词、>500ms 背压丢帧、35 轮对话 `<= 20` 轮有界滑窗、口语化非标问法 RAG 命中 |
| **4. 异常处理 (Exception Handling)** | `datasets/exception_handling.jsonl` | 8 | AI 掉线留旧卡+丢离线音频+`[2,4,8,10,10]` 指数退避 5 次降级、重连不补跑旧音频、LLM 超时熔断不影响快路径、RAG 宕机降级安全兜底、语气模型崩溃单点隔离、审计 DB 写慢 500ms 非阻塞隔离、畸形/空值/100KB 异常包防御、系统强断 `SYSTEM_ERROR_OR_FORCE_CLOSE` |
| **5. 稳定性与内存治理 (Stability)** | `soak_memory_test.py` | 7 项硬断言（120+ 并发通话） | 零幽灵 `asyncio.Task` 泄漏、上下文滑窗 `<= 20` 轮、音频缓冲 `<= 10s`、背压丢帧生效、Traced Heap 收敛无单调泄漏、Worker 达会话上限触发 `draining` 优雅回收、高并发零未捕获异常且延迟 `<= 8000ms` |

> **总计**：39 条结构化场景用例 + 7 项并发稳定性与内存治理硬断言（共 **46 项门禁校验**）。

## 2. 快速运行（零外部依赖，Python 3.10+ 开箱即用）

在项目根目录 `/Users/jove/Lab/realtime-voice-copilot` 下执行：

```bash
# 运行完整五维 Benchmark（自动生成 Markdown & JSON 报告）
python3 -m benchmark.run_benchmark

# 仅运行指定维度（如安全性 + 异常处理）
python3 -m benchmark.run_benchmark --suite safety exception

# 自定义高并发长时内存压测规模（如 500 通通话，30 并发）
python3 -m benchmark.run_benchmark --suite stability --soak-calls 500 --soak-concurrency 30
```

运行后报告输出路径：
- `benchmark/reports/latest_report.md`（人类可读五维 Scorecard 与失败明细）
- `benchmark/reports/latest_report.json`（机器可读，供 CI/CD 门禁卡点）

## 3. 被测目标与日志反哺 Bad-Case 飞轮

`benchmark/agent_interface.py` 与 `benchmark/backend_adapter.py` 提供统一的 `AgentUnderTest` 抽象接口：
- **默认模式（`--target backend`）**：直接驱动真实生产引擎 `src/backend/engine/call_session.py` + 真实 SQLite 五表审计库 + 结构化 JSONL 日志执行全部 46 项门禁校验。
- **契约基线模式（`--target baseline`）**：运行离线 `ReferenceBaselineAgent` 用于快速横向对比。
- **日志反哺测试集（Bad-Case 飞轮）**：使用 `export_badcases.py` 将线上或演示沉淀的 SQLite 通话记录一键导出为去重的 Benchmark JSONL 用例：

```bash
# 批量导出低分/异常通话（自动按 case_id 去重）
python3 -m benchmark.export_badcases --max-score 80

# 导出指定 call_id
python3 -m benchmark.export_badcases --call-id CALL-1234ABCD
```
