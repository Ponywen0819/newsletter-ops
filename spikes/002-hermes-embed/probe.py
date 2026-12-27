#!/usr/bin/env python3
"""Spike 002: Hermes AIAgent in-process 嵌入＋本地 Qwen4。

A. 單輪嵌入：run_conversation 能不能通、result 有哪些欄位（usage 在哪）
B. toolset 發現：本地環境有哪些 toolset（迁移時工具範圍的依據）
C. 工具迴路＋回呼：開檔案類工具讓模型讀檔，驗證 tool loop 與串流回调事件
D. 失敗分類： endpoint 不通時抛什麼（failure() 分類的基礎）

Key 從 ~/.hermes/.env 讀，不印出。用 app 附帶的 venv python 跑。
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

PAYLOAD = Path("/Applications/Hermes Agent.app/Contents/Resources/agent-payload/hermes-agent")
sys.path.insert(0, str(PAYLOAD))

BASE = "http://user-ubuntu:8080/v1"
MODEL = "Qwen4-35B-A3B"
KEY_ENV = "HERMES_PROVIDER_BASALT_LOCAL_993A96DC_API_KEY"
LOG: dict = {}


def load_key() -> str:
    if key := os.environ.get(KEY_ENV, "").strip():
        return key
    for raw in (Path.home() / ".hermes" / ".env").read_text(encoding="utf-8").splitlines():
        line = raw.strip().removeprefix("export ")
        if line.startswith(KEY_ENV + "="):
            return line.split("=", 1)[1].strip().strip("'\"")
    raise SystemExit(f"找不到 {KEY_ENV}")


def make_agent(**kw):
    from run_agent import AIAgent
    params = {
        "base_url": BASE, "model": MODEL, "api_mode": "chat_completions",
        "quiet_mode": True, "skip_memory": True, "skip_context_files": True,
        "max_iterations": 4,
        "api_key": load_key(),
    }
    params.update(kw)
    return AIAgent(**params)


# 一次性診斷腳本：分支多是刻意的，不拆函數
def main() -> int:  # noqa: C901, PLR0912
    print(f"[002] python={sys.version.split()[0]}  payload={PAYLOAD}")

    # --- A. 單輪嵌入 ---
    t0 = time.time()
    try:
        agent = make_agent()
        result = agent.run_conversation(user_message="只回覆一個詞：spike-embed")
        seconds = round(time.time() - t0, 1)
        print(f"[A] ✅ run_conversation 通過（{seconds}s）")
        print(f"    result keys: {sorted(result.keys())}")
        print(f"    final_response: {(result.get('final_response') or '')[:100]!r}")
        for k in sorted(result.keys()):
            if any(w in k.lower() for w in ("usage", "token", "cost", "meta", "iter", "model", "provider")):
                v = result[k]
                print(f"    {k}: {json.dumps(v, ensure_ascii=False, default=str)[:300]}")
        LOG["A"] = {"ok": True, "seconds": seconds, "keys": sorted(result.keys()),
                    "final": (result.get("final_response") or "")[:60]}
    except Exception as exc:
        print(f"[A] ❌ {type(exc).__name__}: {str(exc)[:400]}")
        LOG["A"] = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:300]}"}

    # --- B. toolset 發現 ---
    try:
        from tools import registry as reg_mod
        inst = None
        for name in ("get_registry", "registry", "_registry", "default_registry", "get_tool_registry", "get_instance"):
            obj = getattr(reg_mod, name, None)
            if obj is None:
                continue
            try:
                cand = obj() if callable(obj) else obj
            except TypeError:
                cand = obj
            if hasattr(cand, "get_available_toolsets"):
                inst = cand
                break
        if inst is None:
            raise RuntimeError("找不到 registry 实例")
        toolsets = inst.get_available_toolsets()
        summary = {ts: {"available": meta["available"], "tools": meta["tools"][:8],
                        "env": meta.get("requirements")} for ts, meta in sorted(toolsets.items())}
        print(f"[B] toolsets（{len(toolsets)} 個）：")
        for ts, meta in summary.items():
            mark = "✅" if meta["available"] else "🔒"
            print(f"    {mark} {ts}: {meta['tools']}{' env=' + str(meta['env']) if meta['env'] else ''}")
        LOG["B"] = summary
    except Exception as exc:
        print(f"[B] ❌ 發現失敗：{type(exc).__name__}: {str(exc)[:300]}")
        LOG["B"] = {"error": f"{type(exc).__name__}: {str(exc)[:200]}"}

    # --- C. 工具迴路＋回呼 ---
    tmp = Path("/tmp/spike002_hello.md")
    tmp.write_text("第一線：spike-002-tool-loop\n", encoding="utf-8")
    events: list[tuple] = []
    try:
        agent_c = make_agent(enabled_toolsets=["file"], max_iterations=4,
                             tool_start_callback=lambda *a, **k: events.append(("start", str(a)[:120])),
                             tool_complete_callback=lambda *a, **k: events.append(("complete", str(a)[:120])),
                             stream_delta_callback=lambda *a, **k: events.append(("delta", None)))
        res_c = agent_c.run_conversation(
            user_message=f"用 read_file（或可用的檔案工具）讀取 {tmp}，然後只告訴我第一線的內容。")
        print(f"[C] ✅ 工具迴路跑完：final={(res_c.get('final_response') or '')[:120]!r}")
        kinds = {}
        for kind, _ in events:
            kinds[kind] = kinds.get(kind, 0) + 1
        print(f"    回呼事件統計：{kinds}")
        for kind, sample in events[:6]:
            print(f"    - {kind}: {sample}")
        LOG["C"] = {"ok": True, "final": (res_c.get("final_response") or "")[:120], "events": kinds}
    except Exception as exc:
        print(f"[C] ❌ {type(exc).__name__}: {str(exc)[:400]}")
        LOG["C"] = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:300]}"}

    # --- D. 失敗分類 ---
    try:
        agent_d = make_agent(base_url="http://127.0.0.1:9/v1")
        res_d = agent_d.run_conversation(user_message="hello")
        print(f"[D] ⚠️ 死 endpoint 沒抛錯？final={str(res_d.get('final_response'))[:100]!r}")
        LOG["D"] = {"raised": False}
    except Exception as exc:
        print(f"[D] ✅ 死 endpoint 抛錯：{type(exc).__name__}: {str(exc)[:200]}")
        LOG["D"] = {"raised": True, "type": type(exc).__name__, "msg": str(exc)[:200]}

    out = Path(__file__).parent / "result.json"
    out.write_text(json.dumps(LOG, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"[002] 結果寫到 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
