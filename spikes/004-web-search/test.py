#!/usr/bin/env python3
"""Smoke：search.py 路徑的 web_search（ddgs 後端）經 Hermes＋本地模型實測（step 2 驗收）。

跑法（同 003，金鑰由 shell 環境變數傳遞、值不印出）：
  NEWSLETTER_LLM_API_KEY=<從 ~/.hermes/.env 讀> \
  "/Applications/Hermes Agent.app/Contents/Resources/agent-payload/venv/bin/python" \
      spikes/004-web-search/test.py

驗收：1) 模型真的呼叫 web_search（usage.calls 有 WebSearch）2) 回覆含真实網址
3) hermes 在 web toolset 下是否漏狀態行到 stdout（ quiet_mode 實測）——漏了就要包。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
from pathlib import Path

WT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(WT / "packages" / "llm" / "src"))
sys.path.insert(0, str(WT / "packages" / "shared" / "src"))

# 先設 sys.path 與環境變數，再 import 專案模組
os.environ["NEWSLETTER_LLM_BACKEND"] = "hermes"
from newsletter_llm import runner  # noqa: E402
from newsletter_shared import metrics  # noqa: E402

metrics.record = lambda stage, **kw: print(f"[metrics] {stage}", file=sys.stderr)

prompt = (
    '請用 web_search 搜尋「NVIDIA JetPack 最新版本 更新內容」，'
    '然後只回答一個 JSON 物件：{"found": true 或 false, "top_url": "<第一個结果的完整網址>", '
    '"title": "<該結果標題>"}'
)

buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    usage, error, wall = runner.run(prompt, tools=["WebSearch"], max_turns=6,
                                    token="", tag="webtest")
leaked = buf.getvalue()

print(f"run: error={error} wall={wall:.1f}s", file=sys.stderr)
assert error is None, f"run 失敗：{error}"
web_calls = [c for c in usage.calls if c["tool"] == "WebSearch"]
print(f"WebSearch calls: {len(web_calls)}", file=sys.stderr)
for c in web_calls:
    print(f"  query: {json.dumps(c['input'], ensure_ascii=False)[:160]}", file=sys.stderr)
print(f"stdout 漏出（quiet_mode 下 web toolset）：{leaked[:300]!r}", file=sys.stderr)
print(f"final_response: {(usage.result.result or '')[:300]}", file=sys.stderr)

assert usage.result is not None and not usage.result.is_error, f"agent 失敗：{usage.result}"
assert web_calls, "模型沒有呼叫 WebSearch（toolset 映射或模型問題）"
data = runner.parse_json_object(usage.result.result or "")
assert data.get("found"), f"模型說找不到：{data}"
assert "http" in str(data.get("top_url", "")), f"網址不像網址：{data}"
print(f"SMOKE OK: {json.dumps(data, ensure_ascii=False)[:200]}")
