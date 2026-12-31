# Technical Design & Stack Selection: Realtime Voice Copilot (MVP)

> Status: v1.1 Implemented & Audited (Aligned with PRD v1.0, Prototype v1.3 & Runnable MVP)
> Last Updated: 2026-12-31

## 1. 设计目标与硬性约束
- **延迟目标**：业务绝对红线 **$\le 8$ 秒**；工程目标为快路径关键词告警 **`< 300ms`**，慢路径（RAG + 内部大模型首字流式输出）**`<= 800ms ~ 1.5s`**。
- **安全性与隐私**：全链路私有化可部署，WebRTC 强制加密（DTLS-SRTP），模型层完全解耦（BYOM，仅调用公司内部模型或自有 API），全量录音与日志加密入库。
- **稳定性与高并发**：旁路弱耦合不阻塞主通话；高并发基准模型 + 分级漏斗 + 熔断降级 + **内存增长专项治理**。
- **前沿技术选型**：选用 2025–2026 社区最活跃、中文语音与多模态效果领先的开源基础设施。

---

## 2. 推荐技术选型全景表

| 层级 | 推荐选型（前沿开源 / 私有化） | 选型理由（延迟 / 效果 / 安全稳定） |
| :--- | :--- | :--- |
| **WebRTC 媒体底座** | **LiveKit Server**（Go 开源 SFU） | 工业级抗弱网（Opus FEC/PLC）；原生左右声道/独立音轨分离；内置 TURN/TLS 443 与 **UDP Mux 单端口穿透**企业防火墙；DataChannel 毫秒级推送卡片；支持坐席单向静音与转接语音注入。 |
| **AI 实时编排层** | **LiveKit Python SDK (`livekit-rtc`) + 显式 `asyncio` 三路扇出**（或 `Pipecat` + `LiveKitTransport`） | 相比重型黑盒框架，显式 `asyncio` 三路并行扇出对**有界队列、背压丢帧、协程取消与内存泄漏**拥有 100% 掌控力；天然解耦内部模型 API。 |
| **流式 ASR + VAD + ITN** | **FunASR**（`Paraformer-streaming` / `Fun-ASR-8K` + `FSMN-VAD` + `ITN`） | 阿里开源工业级中文流式识别（150~250ms 出字）；`FSMN-VAD` 同步支撑**右声道客户 10 秒无声检测（解锁挂断）**；内置 `ITN` 把口语数字转阿拉伯数字，为脱敏打基础。 |
| **独立语气识别（维度三）** | **SenseVoice-Small**（ONNX / C++ 私有化） | 阿里开源非自回归多模态语音模型，推理仅需数十毫秒，原生输出 **愤怒/中性/开心等声学情绪标签**，专门作用于左声道（坐席）切片，配合 10~15s 防抖实现语气扣分。 |
| **快路径关键词（维度一）** | **`pyahocorasick`**（C 扩展 AC 自动机） | 纯内存微秒级扫描红线辱骂词与产品触发词（`< 5ms`），直接消费流式中间结果（Interim）。 |
| **隐私脱敏网关** | **裁剪版 Microsoft Presidio + 中文定制正则** | 接在 ITN 之后，仅启用中国手机号/身份证/银行卡/姓名规则，延迟 `< 15ms`；出网占位脱敏、本地内存反脱敏。 |
| **大模型与推理引擎（维度二 & 支招）** | **公司内部 LLM（基准推荐 Qwen3 / Qwen2.5-14B-Instruct，FP8/AWQ）** + **SGLang / vLLM** | 14B 级别兼顾金融制度理解与高并发吞吐；推理引擎强制开启 **Prefix Caching（前缀缓存）**，复用多轮通话上下文，把 TTFT 首字延迟压在 `150~250ms`。 |
| **RAG 混合检索知识库** | **Qdrant**（Rust）+ **BGE-M3** + **BGE-Reranker-v2-m3** | 毫秒级 Dense + BM25 混合检索（`< 50ms`）；配置相似度硬阈值（如 `< 0.55`），未命中制度依据直接触发代码层兜底卡，**从根源杜绝大模型胡编**。 |
| **转接语音播报（TTS）** | **预合成高保真音频（CosyVoice 离线生成 Opus/WAV）** | 平时静默无需实时 TTS；仅分扣光触发转接时从内存直接推流预合成音频，**0ms 延迟、零算力波动、100% 稳定**。 |
| **全链路存库与对象存储** | **PostgreSQL + MinIO（AES-256 加密）+ Redis** | PG 存结构化通话记录、`call_end_reason` 枚举、ASR、扣分明细、卡片推送与耗时日志；MinIO 存完整双声道录音；Redis 支撑 LiveKit 集群与状态缓存。 |
| **前端坐席工作台** | **React 19 + TypeScript + Vite + LiveKit Client SDK** | 落地 v1.3 低饱和度视觉基线（左控音+暖色 CRM+紧凑 ASR，右灰蓝 AI Agent 容器+可见滚动条流式打字机卡片）。 |

---

## 3. 核心架构与三路并行数据流

```text
[坐席浏览器 WebRTC] ──(左声道: 坐席)──┐
                                      ▼
                             [LiveKit SFU 集群] ◄──(右声道: 客户 / SIP)── [客户通话端]
                             (DTLS-SRTP / UDP Mux)
                                      │ (旁路无阻塞订阅双轨)
                                      ▼
                    [AI Worker (有界环形缓冲 + 背压丢帧)]
                    ├── 左声道(坐席) ──► FunASR(流式ASR+ITN) ──► 显式三路并行扇出：
                    │                     ├── 路1(快路径 <50ms):  AC自动机红线词 ──► 计分引擎
                    │                     ├── 路2(慢路径 <700ms): 脱敏 -> Qdrant制度 -> 内部LLM ──► 计分引擎
                    │                     └── 路3(独立模型 <400ms): SenseVoice语气切片(防抖) ──► 计分引擎
                    │                                                   │
                    │                     [计分 <= 0] ──► LiveKit API 单向静音坐席 + 注入转接音频 + 10s倒计时
                    │
                    └── 右声道(客户) ──► FSMN-VAD(10s无声检测解锁挂断) + FunASR(流式ASR)
                                          └──► 身份口语状态机 / 家人代接保护
                                          └──► 关键词 + Qdrant(制度/产品库) -> 内部LLM流式输出 -> DataChannel推送卡片
                                      │
                                      ▼ (异步队列批量落盘，绝不阻塞实时链路)
                     [PostgreSQL 全链路审计日志] + [MinIO 加密录音] ──► [离线 Benchmark 评测套件]
```

---

## 4. 800ms 工程目标 & 8s 绝对红线延迟拆解

| 业务链路 | 环节拆解与预算 | 预期端到端耗时 | 达标结论 |
| :--- | :--- | :--- | :--- |
| **快路径：关键词违规告警** | WebRTC(40ms) + FunASR 增量出字(180ms) + AC 自动机(5ms) + DataChannel(20ms) | **`~245ms`** | 远低于 800ms & 8s |
| **独立路径：语气扣分** | 音频切片(300ms窗) + SenseVoice-Small(60ms) + 防抖校验(5ms) + 推送(20ms) | **`~385ms`** | 远低于 800ms & 8s |
| **慢路径：RAG + 大模型支招/制度核查** | WebRTC+ASR终稿(300ms) + ITN/脱敏(20ms) + Qdrant(45ms) + 内部14B LLM TTFT(200ms) + 推送(25ms) | **首字 `~590ms`；完整流式输出 `~1.5s - 2.5s`** | 首字 `< 800ms`，完整 `< 3s`（留足 5s 安全冗余给 8s 红线） |

---

## 5. 企业安全性、鲁棒性与内存增长专项治理

### 5.1 企业级安全与隐私
1. **传输与权限**：WebRTC 强制 DTLS-SRTP + WSS TLS 1.3；坐席与 AI Worker 加入房间均使用短效 JWT（绑定 `call_id` 与最小权限，AI 正常状态下无 `canPublish` 音频权，仅 `score <= 0` 时由服务端临时签发播报权）。
2. **防火墙穿透**：企业内网优先放行 **1 个 UDP Mux 端口（7882）** 保最低延迟；外网/严格代理环境自动降级 **TURN over TLS 443** 保 99.9% 连通率。
3. **数据脱敏与防幻觉**：ITN + 裁剪版 Presidio 脱敏；RAG 相似度低于阈值直接走兜底卡，严禁模型编造制度或免息政策。

### 5.2 高可用与鲁棒性
1. **旁路解耦与超时熔断**：AI 侧任何异常不影响主通话；内部 LLM API 超时（如 `> 4s`）触发熔断降级，保底运行 L1 关键词 + L2 向量检索。
2. **指数退避重连**：AI 断线按 `2s -> 4s -> 8s -> 10s -> 10s` 最多重试 5 次；保留前端已有卡片，掉线音频直接丢弃不补跑。

### 5.3 内存增长专项治理（核心工程红线）
针对 LiveKit Agents（Rust FFI / Room 对象）、Pipecat 及 FunASR 在 GitHub 上的已知内存增长 Issue，落地 5 项硬性控制：
1. **有界环形缓冲区（Bounded Ring Buffer）**：每路音轨音频缓存硬限制 `<= 10 秒`（约 320KB），对话上下文滑窗硬限制最近 `20 轮`。
2. **背压丢帧（Backpressure Drop）**：单路待处理音频积压超过 `500ms` 时，直接丢弃队列头部过期帧，杜绝队列无限膨胀。
3. **显式任务取消与引用释放**：监听 `participant_disconnected` / `call_ended` 事件，强制 `cancel()` 所有关联 `asyncio.Task`，清空本地 dict/session 引用并显式关闭音频句柄。
4. **Worker 定期优雅回收（Worker Recycling）**：K8s 多副本部署，每个 AI Worker 限制并发上限（如单进程 20 路）；累计处理满 `200 通` 或进程 RSS 超过 `75%` 阈值时，停止接收新房间，待存量通话结束后**自动优雅退出由 K8s 重建**，从根源清除底层 C/Rust FFI 不可见微漏。
5. **长时压测准入（Soak Test）**：发版前必须执行 4 小时连续模拟多路建连/挂断压测，验证 RSS 内存曲线稳定收敛，无单调上涨趋势。

---

## 6. 自建 Benchmark 评测体系规划
依托 PostgreSQL + MinIO 沉淀的全链路日志与双声道录音，在 `benchmark/` 下建设自动化离线回放评测套件：
1. **延迟基线**：回放标准测试集，输出各链路 P50 / P95 / P99 耗时报告（卡点：`P95 <= 800ms` 首字、`Max <= 8s`）。
2. **三维度准确率**：独立统计关键词 / 大模型 / 语气三个维度的 Recall、误报率（FPR）及单维度防抖有效性。
3. **RAG 质量**：统计制度“允许/不允许”判断准确率与无依据问题拒答兜底率（目标 `100%` 不胡编）。
4. **并发与内存稳定性**：压测不同基准模型（如 Qwen 7B vs 14B）在高并发下的 QPS 与 Worker RSS 曲线，作为模型迭代升级的客观依据。

---

## 7. MVP 零依赖可运行实现映射与 API 契约

为支持无需复杂基础设施即可在任意 Python 3.10+ 环境一键验收与二次接入，当前 MVP 在严格保持生产可替换适配器边界的前提下落地如下：

| 生产目标组件 | MVP 当前实现位置 | 切换至生产环境方式 |
| :--- | :--- | :--- |
| LiveKit WebRTC SFU | `src/backend/server.py`（原生 Asyncio RFC 6455 WebSocket + `session.resume` + 1MB 帧防 DoS + TTL 僵尸会话回收） | 挂载 `LiveKitTransport`，事件协议保持 100% 一致 |
| FunASR 流式 ASR | `PlugInAsrAdapter`（`src/backend/adapters/interfaces.py`） | 在 `.env` 配置 `ASR_API_URL` / `ASR_API_KEY` 即刻生效 |
| 内部 vLLM/SGLang LLM | `OpenAICompatibleLlmAdapter`（真 SSE `stream=true` + 20 轮脱敏上下文 + JSON 合规复核 + 零密钥降级） | 在 `.env` 配置 `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` 即刻生效 |
| Qdrant + BGE-M3 RAG | `LocalRagAdapter`（基于 `data/mock/policy_kb.json` + `< 0.55` 兜底阈值） | 替换 `RagAdapter.search()` 对接 Qdrant 混合检索 |
| PostgreSQL + MinIO | `AsyncAuditWriter`（有界队列异步写 SQLite 5 表）+ `LocalAudioStore` + `StructuredLogger`（每日 JSONL 日志） | 替换数据库连接与 MinIO SDK |

### 核心 HTTP & WebSocket 接口清单
- `GET /`：v1.3 坐席工作台前端页面（`src/frontend/index.html`）
- `WS /ws/call[?call_id=<id>]`：全双工实时事件流（支持断线携带 `call_id` 走 `call.resumed` 无损恢复）
- `GET /api/health`：运行健康态、LLM/ASR 接入模式、活跃通话数与 `draining` 状态
- `GET /api/scenarios`：3 套标准金融演示剧本与 CRM 画像
- `GET /api/calls` & `GET /api/calls/<call_id>`：SQLite 五张审计表实时聚合查询
- `GET /api/calls/<call_id>/export-benchmark`：一键导出指定通话为 Benchmark JSONL Bad-Case 用例
- `GET /api/logs/recent`：最近 100 条结构化 JSONL 运行日志查询
- `GET /metrics`：Prometheus 格式指标（活跃会话、丢帧数、RSS 内存、活跃协程数、滚动延迟）
