# Spec: Real-time Compliance Monitor

> Status: Consensus Baseline (v0.1 — Pending Detailed Scenario Expansion)

## 1. Overview
定义通话过程中的实时合规检查与风险预警机制，确保客服不触碰辱骂客户、违规承诺等业务红线。

## 2. Core Requirements
- **R1 (快慢双路并行)**：系统 MUST 在流式 ASR 输出阶段同时并行触发：
  - **快路径**：基于内存关键词引擎（如 AC 自动机）实时扫描辱骂词、违规红线词（消费流式中间结果，目标 `< 300ms`）。
  - **慢路径**：异步调用内部大模型结合规章制度知识库（RAG）进行语义合规复核与隐性违规识别（总延迟 MUST `<= 8s`，目标 `<= 800ms ~ 2s`）。
- **R2 (快慢结果关联与纠偏)**：快慢两路结果 MUST 通过统一的 `utterance_id` 关联，支持前端先预警、后经大模型语境复核确认升级或消警，降低否定语境下的误报率。
- **R3 (MVP Mock 规则与词库)**：MVP 阶段 MUST 内置可配置的 Mock 规章制度文档与 Mock 辱骂/违规关键词库，便于演示与闭环验证。
