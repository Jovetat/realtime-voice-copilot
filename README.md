# Realtime Voice Copilot

实时语音客服助手（MVP）—— 基于 **SDD（Spec-Driven Development）** 与 **OpenSpec** 规范驱动开发架构构建。

## 项目定位
- **业务演进**：从异步通话分析向客服与客户实时通话房间内的“半实时副驾驶”延伸。
- **核心支柱**：
  1. **合规支持与监控**：实时监控通话红线与风险预警。
  2. **实时业务辅助**：话术支持、产品推荐、业务知识实时检索与解释。
- **交互模式**：人工客服主导 + 静默模式（Silent Mode）按需介入。
- **容错底线**：弱耦合、非阻塞，AI 故障不影响正常通话链路。

## 目录结构

```text
.
├── openspec/                  # OpenSpec 规范驱动开发（SDD）核心目录
│   ├── config.yaml            # OpenSpec 全局配置与上下文定义
│   ├── specs/                 # 系统基线规范（Source of Truth）
│   │   ├── room-audio-pipeline/spec.md
│   │   ├── compliance-monitor/spec.md
│   │   ├── agent-assist/spec.md
│   │   └── privacy-security/spec.md
│   └── changes/               # 变更提案与增量规范（含 archive/）
├── prototype/                 # 产品交互原型（用于评审与可视化展示）
├── demo/                      # 可运行的 MVP 演示应用（HTML / Web）
└── src/                       # 核心业务代码目录（严格依据 openspec/ 规范实现）
    ├── backend/
    └── frontend/
```

## SDD / OpenSpec 工作流
1. 在 `openspec/changes/<change-name>/` 下编写 `proposal.md`、增量 `specs/`、`design.md` 与 `tasks.md`。
2. 评审通过后，严格依据规范生成 `prototype/`、`demo/` 与 `src/` 实现。
3. 验收完成后将变更归档至 `openspec/changes/archive/`，并将规范合并入 `openspec/specs/`。
