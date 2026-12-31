# Spec: Room Audio Pipeline, WebRTC & Memory Governance

> Status: Consensus Baseline (v0.1 — Pending Detailed Scenario Expansion)

## 1. Overview
定义实时通话房间的 WebRTC 音频接入、流式 ASR 管线、静默旁听（Silent Mode）、弱耦合容错以及**内存增长治理**的核心规范。

## 2. Core Requirements
- **R1 (WebRTC 实时接入)**：系统 MUST 通过 WebRTC 接入实时通话音频，并支持客服与客户双声道（或独立音轨）分离，以明确区分说话人角色。
- **R2 (Silent Mode 静默旁听)**：AI Agent 进入通话房间后 MUST 默认保持静默（不向客户输出音频），仅通过数据通道（DataChannel / WebSocket）向客服端推送结构化辅助信息。
- **R3 (弱耦合与非阻塞)**：AI 管线 MUST 以旁路方式运行；当 ASR、RAG 或大模型出现超时、异常或宕机时，核心通话 MUST 不受任何影响。
- **R4 (延迟红线)**：端到端响应延迟 MUST 绝不超过 **8 秒**；工程优化目标为快路径 `< 300ms`、慢路径首字响应 `<= 800ms`。
- **R5 (内存增长治理)**：
  - 系统 MUST 对音频缓冲队列与上下文窗口设置硬性内存/长度上限。
  - 当单路积压超过背压阈值时，系统 MUST 丢弃过期旧帧以防止内存雪崩。
  - 会话断开时 MUST 显式取消所有关联异步任务并释放资源引用。
  - 生产 Worker MUST 支持按处理会话数或内存水位线自动优雅重启回收底层 FFI/原生内存。
