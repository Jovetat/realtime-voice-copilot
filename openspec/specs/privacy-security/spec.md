# Spec: Privacy, Security & Internal Model Integration

> Status: Consensus Baseline (v0.1 — Pending Detailed Scenario Expansion)

## 1. Overview
定义企业级隐私保护、内部模型解耦接入及高并发推理性能基准规范。

## 2. Core Requirements
- **R1 (内部模型解耦 / BYOM)**：系统 MUST 支持接入公司内部私有化模型或公司自有管理 API（OpenAI-Compatible 接口），禁止强绑定外部公有云封闭模型。
- **R2 (高并发性能基准)**：基准大模型与推理引擎（如 vLLM/SGLang + Prefix Caching）选型 MUST 满足高并发场景下的吞吐与延迟要求。
- **R3 (PII 脱敏与传输加密)**：WebRTC 媒体流 MUST 强制加密（DTLS-SRTP）；进入模型前的文本 SHOULD 经过 ITN（口语数字规整）及敏感信息脱敏处理。
- **R4 (防幻觉合规兜底)**：产品政策与合规话术输出 SHOULD 严格溯源内部知识库，防止大模型编造违规承诺。
