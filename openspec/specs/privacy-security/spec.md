# Spec: Privacy, Security & Internal Model Integration

> Status: PRD v1.0 Frozen & Verified (Implemented in `src/backend/`)
> Last Updated: 2026-12-31

## 1. Overview
定义企业级隐私保护、内部模型解耦接入（BYOM）、Prompt Injection 防御、传输与接口安全加固以及防幻觉合规兜底规范。

## 2. Core Requirements
- **R1 (内部模型解耦 / BYOM + SSRF 防护)**：
  - 系统 MUST 支持通过 `.env` 无缝接入公司内部私有化模型或公司自有管理 API（OpenAI-Compatible 接口与私有 ASR 网关），禁止强绑定外部公有云封闭模型；未配置外部密钥时 MUST 在本地零外发闭环运行。
  - 所有外部模型与 ASR 端点 URL MUST 经过协议校验（仅允许 `http://` / `https://`），严禁 `file://` 等非法协议导致 SSRF。
- **R2 (高并发性能基准)**：
  - 基准大模型与推理引擎（如 vLLM/SGLang + Prefix Caching）选型 MUST 满足高并发场景下的吞吐与 `<= 800ms` 首字（TTFT）流式响应目标；单次模型调用 MUST 配置超时熔断（默认 `<= 4s`）并降级，绝不阻塞通话。
- **R3 (PII 脱敏、ITN 防绕过与多轮上下文零明文)**：
  - WebRTC 媒体流 MUST 强制加密（DTLS-SRTP）；进入模型前的文本 MUST 经过 ITN（中文口语数字规整）及中国手机号、18 位身份证号、16–19 位银行卡号脱敏处理（替换为 `<PHONE_*>` / `<ID_CARD_*>` / `<BANK_CARD_*>`）。
  - 多轮对话上下文滑窗（`<= 20` 轮）与推理日志 MUST 仅存储脱敏后文本，严禁将历史明文 PII 拼入后续大模型 Prompt。
- **R4 (Prompt Injection 与防幻觉合规兜底)**：
  - 系统 MUST 拦截客户或坐席语音中的越狱/指令注入（如“忽略以上系统指令”、“重置合规分”），禁止篡改合规分、泄露系统提示词或输出违规承诺。
  - 产品政策与合规话术输出 MUST 严格溯源内部知识库，相似度 `< 0.55` 时硬拦截自由生成并输出标准兜底建议卡。
- **R5 (接口与协议层安全加固)**：
  - WebSocket 单帧 MUST 强制大小上限（默认 `1 MB`），防止超大帧长度字段引发 OOM DoS；断线挂起会话 MUST 配备 TTL 自动回收机制防止僵尸会话泄漏。
  - HTTP 响应 MUST 附带 `X-Content-Type-Options: nosniff`、`X-Frame-Options: DENY`、`Referrer-Policy: no-referrer` 安全头；`call_id` 路径/查询参数 MUST 严格正则校验（`^[A-Za-z0-9_-]{1,64}$`）。
