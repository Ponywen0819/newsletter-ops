#!/usr/bin/env python3
"""Smoke：hermes_backend 自訂工具鏈實測（step 3/4 的基礎建設驗收）。

驗證：1) registry.register 執行期註冊可行（newsletter toolset）2) handler(args,**kw)->str 契約
3) ephemeral_system_prompt 注入不炸 4) tool_start 事件經 on_message 送出 5) 名稱正規化。

跑法（金鑰由 shell 環境變數傳遞）：
  NEWSLETTER_LLM_API_KEY=<從 ~/.hermes/.env 讀> \
  "/Applications/Hermes Agent.app/Contents/Resources/agent-payload/venv/bin/python" \
      spikes/005-custom-tools/test.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

WT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(WT / "packages" / "llm" / "src"))
sys.path.insert(0, str(WT / "packages" / "shared" / "src"))

os.environ["NEWSLETTER_LLM_BACKEND"] = "hermes"
from newsletter_llm import runner  # noqa: E402
from newsletter_shared import metrics  # noqa: E402

metrics.record = lambda stage, **kw: None

CALLS = []


def echo_handler(args, **kw):
    CALLS.append(args)
    return f"echo-ok:{args.get('msg', '')}"


custom_tools = [{
    "name": "echo_tool",
    "description": "測試用工具：把 msg 欄位原樣回傳（格式 echo-ok:<msg>）。",
    "parameters": {"type": "object", "properties": {"msg": {"type": "string", "description": "要回傳的字"}},
                   "required": ["msg"]},
    "handler": echo_handler,
}]

events: list = []


def on_message(ev):
    events.append(ev)


usage, error, wall = runner.run(
    "請呼叫 echo_tool 工具，msg 欄位填 hello，然後把工具的輸出原樣回答出來（只回答輸出字串）。",
    tools=["Read"],  # file toolset＋自訂的 newsletter toolset
    max_turns=6, token="", tag="customtest",
    system_prompt="你是一個測試助手，要盡可能使用可用的工具。",
    custom_tools=custom_tools,
    on_message=on_message,
)

print(f"error={error} wall={wall:.1f}s", file=sys.stderr)
print(f"handler 收到: {CALLS}", file=sys.stderr)
print(f"events: {[e.get('type') for e in events]}", file=sys.stderr)
print(f"calls: {usage.calls}", file=sys.stderr)
final = usage.result.result if usage.result else None
print(f"final: {final}", file=sys.stderr)

assert error is None, f"run 失敗：{error}"
assert usage.result is not None and not usage.result.is_error, f"agent 失敗：{usage.result}"
assert CALLS, "模型沒有呼叫 echo_tool（註冊或 schema 問題）"
assert CALLS[0].get("msg") == "hello", f"handler 收到錯誤參數：{CALLS[0]}"
assert any(e.get("type") == "tool_start" and e.get("tool") == "echo_tool" for e in events), \
    f"沒有 echo_tool 的 tool_start 事件：{events}"
assert any(c["tool"] == "echo_tool" for c in usage.calls), f"usage.calls 缺 echo_tool：{usage.calls}"
assert final and "echo-ok:hello" in final, f"模型没有轉述工具輸出：{final}"
print("SMOKE OK: 自訂工具註冊＋handler 契約＋system_prompt＋tool_start 事件 全過")
