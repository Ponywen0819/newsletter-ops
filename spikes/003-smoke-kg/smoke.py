#!/usr/bin/env python3
"""Smoke test：Hermes 後端＋本地 Qwen4 跑完整條 kg 式 ask_json 鏈路（step 0/1 驗收）。

跑法（金鑰由 shell 從 ~/.hermes/.env 讀進環境變數 전달，不印值、不進版控）：
  NEWSLETTER_LLM_API_KEY="$(grep '^HERMES_PROVIDER_BASALT_LOCAL_993A96DC_API_KEY=' ~/.hermes/.env | cut -d= -f2-)" \
  "/Applications/Hermes Agent.app/Contents/Resources/agent-payload/venv/bin/python" \
      spikes/003-smoke-kg/smoke.py

用 payload venv 的 python 是因為 hermes-agent 不在專案 uv 環境。metrics 不落盤。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

WT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(WT / "packages" / "llm" / "src"))
sys.path.insert(0, str(WT / "packages" / "shared" / "src"))

os.environ["NEWSLETTER_LLM_BACKEND"] = "hermes"

# 先設 sys.path 與環境變數，再 import 專案模組
from newsletter_llm import runner  # noqa: E402
from newsletter_shared import metrics  # noqa: E402

# metrics 不落盤：印到 stderr 就好
metrics.record = lambda stage, **kw: print(
    f"[metrics] {stage} {json.dumps(kw, ensure_ascii=False, default=str)}", file=sys.stderr)

print(f"backend={runner.backend()} ready={runner.ready()}", file=sys.stderr)
auth = runner.pick_auth("smoke")
if auth is None:  # 缺設定時 hermes 的 pick_auth 已印出原因
    raise SystemExit(2)

prompt = '請回答一個 JSON 物件（只輸出 JSON）：{"status": "ok", "note": "<一句話：你是哪個模型>"}'
usage, error, wall = runner.run(prompt, tools=[], max_turns=2,
                                token="", tag="smoke", model=runner.FAST_MODEL)
print(f"run: error={error} wall={wall:.1f}s", file=sys.stderr)
assert error is None, f"run 失敗：{error}"
assert usage.result is not None and not usage.result.is_error, f"agent 失敗：{usage.result}"
print(f"final_response: {usage.result.result}", file=sys.stderr)

rec = usage.record(wall)
print(f"record: {json.dumps(rec, ensure_ascii=False, default=str)}", file=sys.stderr)
assert rec["runner"] == "hermes", f"metrics 路由欄位應為 hermes：{rec['runner']}"

data = runner.parse_json_object(usage.result.result or "")
assert data.get("status") == "ok", f"JSON 驗收失敗：{data}"
print(f"SMOKE OK: parse_json_object -> {json.dumps(data, ensure_ascii=False)}")
