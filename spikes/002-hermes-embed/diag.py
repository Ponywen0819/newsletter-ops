#!/usr/bin/env python3
"""Spike 002 分階段診斷：import → 組建 AIAgent → 單輪對話。每階段獨立計時並立即 flush。"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

PAYLOAD = Path("/Applications/Hermes Agent.app/Contents/Resources/agent-payload/hermes-agent")
sys.path.insert(0, str(PAYLOAD))

BASE = "http://user-ubuntu:8080/v1"
MODEL = "Qwen4-35B-A3B"
KEY_ENV = "HERMES_PROVIDER_BASALT_LOCAL_993A96DC_API_KEY"


def load_key() -> str:
    if v := os.environ.get(KEY_ENV, "").strip():
        return v
    for raw in (Path.home() / ".hermes" / ".env").read_text(encoding="utf-8").splitlines():
        line = raw.strip().removeprefix("export ")
        if line.startswith(KEY_ENV + "="):
            return line.split("=", 1)[1].strip().strip("'\"")
    raise SystemExit(f"找不到 {KEY_ENV}")


def stage(name: str) -> None:
    print(f"\n=== {name} ===", flush=True)


t0 = time.time()
stage("1. import run_agent")
from run_agent import AIAgent  # noqa: E402
print(f"import ok：{time.time() - t0:.1f}s", flush=True)

t0 = time.time()
stage("2. 組建 AIAgent")
params = {
    "base_url": BASE, "model": MODEL, "api_mode": "chat_completions",
    "quiet_mode": True, "skip_memory": True, "skip_context_files": True,
    "max_iterations": 4,
    "api_key": load_key(),
}
agent = AIAgent(**params)
print(f"組建 ok：{time.time() - t0:.1f}s", flush=True)

t0 = time.time()
stage("3. run_conversation 單輪")
result = agent.run_conversation(user_message="只回覆一個詞：spike-embed")
print(f"對話 ok：{time.time() - t0:.1f}s", flush=True)
print(f"final_response: {(result.get('final_response') or '')[:80]!r}", flush=True)
print(f"result keys: {sorted(result.keys())}", flush=True)
for k in sorted(result.keys()):
    if any(w in k.lower() for w in ("usage", "token", "iter", "model", "provider", "meta")):
        import json
        print(f"  {k}: {json.dumps(result[k], ensure_ascii=False, default=str)[:200]}", flush=True)
print("\nDONE", flush=True)
