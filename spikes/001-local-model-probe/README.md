# Spike 001: 直接探本地模型伺服器

**問題**：Given 本地 OpenAI 相容伺服器（user-ubuntu:8080）＋key，When 送 chat／function calling 請求，Then 模型回應正確？
（agent loop 的基礎——工具不能用，後面全免談。）

**方法**：`probe.py` 三步：GET /v1/models → 單輪 chat → chat＋tools（calculator）。key 從 ~/.hermes/.env 讀、不印出。

**結果（2026-12-22）**：
- [A] /v1/models 200，model id `Qwen4-35B-A3B`（與 hermes 配置一致）
- [B] 單輪 200，回應 'spike-ok'；usage 含 prompt/completion/total tokens＋reasoning_tokens（推理模型）
- [C] function calling：finish_reason=tool_calls，arguments `{"a": 23, "b": 47}` 正確

## Verdict: VALIDATED

本地伺服器完整 OpenAI 相容（chat＋tools＋usage），可直接當 newsletter-ops 的模型後端。
注意：單輪也會產生 reasoning_tokens（17 個）——估latency／成本時要算推理開銷。