#!/usr/bin/env python3
"""Spike 002b：toolset 發現＋工具迴路（正確 toolset）＋自訂工具註冊 API 勘察。
每階段 SIGALRM 看門狗，掛住就跳下一階段，不再一次吃掉 600s。"""
from __future__ import annotations

import inspect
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


class _Skip(Exception):
    pass


def _alarm(_sig, _frm):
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


t0 = time.time()
from run_agent import AIAgent  # noqa: E402
from tools.registry import registry  # noqa: E402
print(f"import ok：{time.time() - t0:.1f}s", flush=True)

# --- B. toolset 發現 ---
file_ts = None
try:
    stage("B. toolsets", 60)
    toolsets = registry.get_available_toolsets()
    for ts, meta in sorted(toolsets.items()):
        tools = meta.get("tools") or []
        mark = "OK " if meta.get("available") else "LOCK"
        hit = any(t in ("read_file", "write_file", "edit_file", "file_read") for t in tools)
        if hit and meta.get("available") and file_ts is None:
            file_ts = ts
        print(f"[{mark}] {ts}{' ←含檔案工具' if hit else ''}: {tools[:8]}{'…' if len(tools) > 8 else ''}", flush=True)
    print(f"\n檔案工具所在 toolset：{file_ts}", flush=True)
    done()
except StageTimeout:
    print("!! B 階段逾時", flush=True)
except Exception as exc:
    done()
    print(f"!! B 失敗：{type(exc).__name__}: {str(exc)[:300]}", flush=True)

# --- C. 工具迴路（用發現的檔案 toolset）---
events: list = []
try:
    if file_ts is None:
        print("\n=== C. 跳過（沒找到可用的檔案 toolset，不冒全開工具的險）===", flush=True)
        raise _Skip()
    stage("C. 工具迴路", 150)
    tmp = Path("/tmp/spike002_hello.md")
    tmp.write_text("第一線：spike-002-tool-loop\n", encoding="utf-8")
    params = {
        "base_url": BASE, "model": MODEL, "api_mode": "chat_completions",
        "quiet_mode": True, "skip_memory": True, "skip_context_files": True,
        "max_iterations": 4,
        "api_key": load_key(),
        "tool_start_callback": lambda *a, **k: events.append(("start", str(a)[:150])),
        "tool_complete_callback": lambda *a, **k: events.append(("complete", str(a)[:150])),
        "stream_delta_callback": lambda *a, **k: events.append(("delta", "")),
    }
    params["enabled_toolsets"] = [file_ts]
    agent = AIAgent(**params)
    print(f"agent 工具數：{len(agent.valid_tool_names)} → {sorted(agent.valid_tool_names)[:15]}", flush=True)
    res = agent.run_conversation(
        user_message=f"用可用的檔案讀取工具讀取 {tmp}，然後只告訴我第一線的內容。")
    kinds = {}
    for kind, _ in events:
        kinds[kind] = kinds.get(kind, 0) + 1
    print(f"C 完成：final={(res.get('final_response') or '')[:120]!r}", flush=True)
    print(f"回呼事件：{kinds}", flush=True)
    for kind, sample in events[:8]:
        print(f"  - {kind}: {sample}", flush=True)
    done()
except _Skip:
    pass
except StageTimeout:
    print("!! C 階段逾時（可能卡在 approval 或工具迴路）", flush=True)
    print(f"  已收到的事件：{events[:10]}", flush=True)
except Exception as exc:
    done()
    print(f"!! C 失敗：{type(exc).__name__}: {str(exc)[:400]}", flush=True)

# --- G3. 自訂工具註冊 API ---
try:
    stage("G3. registry.register 勘察", 30)
    print(f"signature: {inspect.signature(registry.register)}", flush=True)
    doc = (registry.register.__doc__ or "").strip()
    print(f"docstring: {doc[:600]}", flush=True)
    done()
except StageTimeout:
    print("!! G3 逾時", flush=True)
except Exception as exc:
    done()
    print(f"!! G3 失敗：{type(exc).__name__}: {str(exc)[:200]}", flush=True)

print("\nDONE", flush=True)
