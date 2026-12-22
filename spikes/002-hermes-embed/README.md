# Spike 002: Hermes AIAgent in-process 嵌入＋本地 Qwen4

**問題**：Given 從 hermes-agent 原始碼 import AIAgent＋本地 provider，When 跑 run_conversation／工具迴路／自訂工具，Then 無人值守能端到端可用？

**方法**：`diag.py`（嵌入＋usage）、`diag2.py`（toolset 發現＋工具迴路＋registry.register 勘察）、`diag3.py`（toolset 需求＋失敗分類）。每階段 SIGALRM 看門狗。用 app 附帶 venv python（3.14.9），source 指 agent-payload/hermes-agent（ref `a6a705983d`，與 ~/.hermes/hermes-agent checkout 一致）。

**結果（2026-12-22）**：
- 嵌入：import 3.4s、組建 1.1s、單輪對話 3.9s → 'spike-embed' ✅
- usage 欄位齊全：input/output/reasoning/cache tokens、estimated_cost_usd、cost_source、api_calls、turn_exit_reason、session_id、model/provider ✅
- 工具範圍：`enabled_toolsets=["file"]` → agent 只看到 4 個工具（read_file/write_file/patch/search_files）✅ scope 機制有效
- 工具迴路：Qwen4 成功呼叫 read_file（參數正確）並回答內容；**無 approval 阻擋** ✅
- 回呼：tool_start_callback(call_id, name, args)、tool_complete_callback(call_id, name, args, result)、stream_delta_callback（delta 事件）——ask 的 start/status/text/done 映射有材料 ✅
- 自訂工具：`registry.register(name, toolset, schema, handler, check_fn=…, execution_timeout=…)` 存在——report_check 的註冊路徑 ✅
- web toolset（web_search/web_extract）**需要搜尋 API 後端**：EXA／TAVILY／KEENABLE／FIRECRAWL／PERPLEXITY／PARALLEL 任一金鑰 → 搜尋補充有成本決策（見下方開放事項）
- 死 endpoint：進入「等待網路」模式最長 **360 分鐘**，`run_budget_seconds=15` 檔不住 → 無人值守必須外層強制時限（worker 已有每步時限會 kill）
- 錯誤 key：快速乾淨失敗（failed=True、401 在訊息、不抛錯）→ 可映射為設定／授權失敗分類
- quiet_mode 仍漏狀態行（🔁／🌐）到 stdout → 嵌入時要隔離 stdout

## Verdict: VALIDATED（有約束）

in-process 嵌入可行。約束：
1. 外層 timeout 強制（網路等待模式會挂很久）
2. stdout 隔離（quiet_mode 漏狀態行）
3. 搜尋後端要決策（web toolset 需 API key）
4. 單呼叫 ~13.8K prompt tokens 開銷（hermes system prompt＋tool schemas）——本地模型 KV cache 壓力大，實作時研究減法（capabilities／platform 參數）
5. 打包：**PyPI hermes-agent 0.19.0（2026-05-14）已老舊**（缺 run_budget_seconds 等新參數）→ 用 git pin 到驗證過的 ref（`a6a705983d` 或更新 main）；wheel 是 pure Python（py3-none-any），ARM64 無二元相容問題

## Recommendation for the real build

- packages/llm 後端 adapter 用 in-process AIAgent；保留 fake backend 測試模式
- 每個 LLM 步驟外層 process-level timeout／watchdog
- report_check 用 registry.register 包成 newsletter toolset 的自訂工具
- 各 stage 的 agent 用 enabled_toolsets 白名單，明確避開 terminal／delegation／cronjob／memory 等
- 失敗分類：401／key 錯→設定失敗；connection 类→可重試基礎設施失敗（走既有 30 分鐘重跑）；failed=True＋訊息解析→其他