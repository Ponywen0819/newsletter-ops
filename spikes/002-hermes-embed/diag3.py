#!/usr/bin/env python3
"""Spike 002c：toolset 需求＋失敗分類（死 endpoint／錯誤 key）＋run_budget_seconds 時限閘。"""
from __future__ import annotations

import os
import signal
import sys
import time
from pathlib import Path

PAYLOAD = Path("/Applications/Hermes Agent.app/Contents/Resources/agent-payload/hermes-agent")
sys.path.insert(0, str(PAYLOAD))

BASE = "http://user-ubuntu:8080/v1"
MODEL = "Qwen4-35B-A3B"
KEY_ENV = "HERMES_PROVIDER_BASALT_LOCAL_993A96DC_API_KEY"


class StageTimeout(Exception):
    pass


def _alarm(_s, _f):
    raise StageTimeout("stage timed out")


signal.signal(signal.SIGALRM, _alarm)


def load_key() -> str:
    if v := os.environ.get(KEY_ENV, "").strip():
        return v
    for raw in (Path.home() / ".hermes" / ".env").read_text(encoding="utf-8").splitlines():
        line = raw.strip().removeprefix("export ")
        if line.startswith(KEY_ENV + "="):
            return line.split("=", 1)[1].strip().strip("'\"")
    raise SystemExit(f"找不到 {KEY_ENV}")


def stage(name: str, seconds: int) -> None:
    print(f"\n=== {name}（上限 {seconds}s）===", flush=True)
    signal.alarm(seconds)


def done() -> None:
    signal.alarm(0)


from run_agent import AIAgent  # noqa: E402
from tools.registry import registry  # noqa: E402

# --- 1. toolset 需求（web 搜尋要不要額外金流？）---
try:
    stage("1. toolset requirements", 30)
    ts = registry.get_available_toolsets()
    for name in ("web", "file", "browser-use", "terminal", "code_execution"):
        meta = ts.get(name) or {}
        print(f"{name}: available={meta.get('available')} requirements={meta.get('requirements')}", flush=True)
    done()
except StageTimeout:
    print("!! 1 逾時", flush=True)
except Exception as exc:
    done()
    print(f"!! 1 失敗：{type(exc).__name__}: {str(exc)[:200]}", flush=True)


def base_params(**over):
    p = {
        "base_url": BASE, "model": MODEL, "api_mode": "chat_completions",
        "quiet_mode": True, "skip_memory": True, "skip_context_files": True,
        "max_iterations": 2,
        "api_key": load_key(),
    }
    p.update(over)
    return p


# --- 2. 死 endpoint＋run_budget_seconds ---
try:
    stage("2. 死 endpoint（127.0.0.1:9）＋run_budget_seconds=15", 100)
    t0 = time.time()
    agent = AIAgent(**base_params(base_url="http://127.0.0.1:9/v1", run_budget_seconds=15))
    res = agent.run_conversation(user_message="hi")
    el = round(time.time() - t0, 1)
    print(f"沒抛錯（{el}s）：turn_exit_reason={res.get('turn_exit_reason')!r} failed={res.get('failed')!r} "
          f"partial={res.get('partial')!r} interrupted={res.get('interrupted')!r}", flush=True)
    print(f"final: {str(res.get('final_response'))[:150]!r}", flush=True)
    done()
except StageTimeout:
    print(f"!! 2 逾時（run_budget_seconds 檔不住？已跑 {round(time.time() - t0, 1)}s）", flush=True)
except Exception as exc:
    done()
    print(f"抛錯（{round(time.time() - t0, 1)}s）：{type(exc).__name__}: {str(exc)[:250]}", flush=True)

# --- 3. 錯誤 api key（真 endpoint）---
try:
    t0 = time.time()
    stage("3. 錯誤 api key（真 endpoint）", 100)
    agent3 = AIAgent(**base_params(**{"api_key": "***"}))
    res3 = agent3.run_conversation(user_message="hi")
    el = round(time.time() - t0, 1)
    print(f"沒抛錯（{el}s）：turn_exit_reason={res3.get('turn_exit_reason')!r} failed={res3.get('failed')!r}", flush=True)
    print(f"final: {str(res3.get('final_response'))[:200]!r}", flush=True)
    done()
except StageTimeout:
    print(f"!! 3 逾時（已跑 {round(time.time() - t0, 1)}s）", flush=True)
except Exception as exc:
    done()
    print(f"抛錯（{round(time.time() - t0, 1)}s）：{type(exc).__name__}: {str(exc)[:250]}", flush=True)

print("\nDONE", flush=True)
