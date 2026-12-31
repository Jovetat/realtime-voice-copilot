# Realtime Voice Copilot

实时语音客服助手（全新绿地项目 / MVP）—— 基于 **SDD（Spec-Driven Development）** 与 **OpenSpec** 规范驱动开发架构构建。

## 项目定位
- **全新独立项目**：面向客服与客户实时通话场景从零构建的实时语音 AI 助手（AI Agent）。
- **核心链路**：通过 **WebRTC** 获取通话实时语音 $\rightarrow$ **流式 ASR** $\rightarrow$ **关键词检索** 与 **大模型 + 内部知识库（RAG）** 并行处理 $\rightarrow$ 实时向客服输出合规预警与业务辅助建议。
- **两大业务支柱**：
  1. **合规支持与监控**：实时检查辱骂客户、违规行为等红线风险并及时预警。
  2. **实时业务辅助**：话术建议、合适时机的产品推荐、业务知识检索与解释。
- **交互模式**：人工客服主导（半实时副驾驶）+ 静默模式（Silent Mode）按需介入。
- **容错底线**：弱耦合、非阻塞，AI 异常不影响正常通话。

## 目录结构

```text
.
├── openspec/                                  # OpenSpec 规范驱动开发（SDD）核心目录
│   ├── config.yaml                            # OpenSpec 全局配置、核心共识与约束规则
│   ├── specs/                                 # 系统基线规范（Source of Truth）
│   │   ├── room-audio-pipeline/spec.md        # WebRTC 接入、流式 ASR、容错与内存增长治理规范
│   │   ├── compliance-monitor/spec.md         # 实时合规检查、关键词+大模型并行与 Mock 制度规范
│   │   ├── agent-assist/spec.md               # 实时话术、产品推荐、RAG 知识检索与流式卡片规范
│   │   ├── privacy-security/spec.md           # 内部模型 API 解耦、PII 脱敏与企业安全规范
│   │   └── logging-benchmark/spec.md          # 全链路存库、通话结束状态枚举与自建 Benchmark 规范
│   └── changes/                               # 变更提案与共识演进记录（含 archive/）
│       └── mvp-realtime-copilot/
│           ├── proposal.md                    # MVP 共识文档（做什么 / 不做什么 / 重点关注与风险治理）
│           ├── design.md                      # 前沿技术选型、三路并行架构、延迟预算与内存治理设计
│           └── tasks.md                       # 完整可执行开发与验收任务清单（含 Benchmark 与 8 条红线断言）
├── prototype/                                 # 产品交互原型（用于评审与可视化展示）
├── demo/                                      # 可运行的 MVP 演示应用（HTML / Web）
└── src/                                       # 核心业务代码目录（严格依据 openspec/ 规范实现）
    ├── backend/
    └── frontend/
```

## SDD 持续维护原则
1. 所有沟通达成的共识（**做什么、不做什么、重点关注项、风险治理方案**）必须第一时间沉淀到 `openspec/` 中。
2. `openspec/` 必须保持自洽与严格，确保仅凭 `openspec/` 即可驱动 AI 完整跑通项目闭环。
