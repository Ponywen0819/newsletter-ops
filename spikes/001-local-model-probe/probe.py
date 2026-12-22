#!/usr/bin/env python3
"""Spike 001: 直接探本地模型伺服器（OpenAI 相容端點）。

三步：
  A. GET /v1/models        — 驗證認證、列出實際 model id
  B. POST /v1/chat/completions — 單輪對話，模型有沒有回應
  C. POST /v1/chat/completions + tools — function calling 格式對不對（agent loop 的基礎）

Key 從 ~/.hermes/.env 的 HERMES_PROVIDER_BASALT_LOCAL_993A96DC_API_KEY 讀，不印出。
用法：python3 probe.py [base_url]
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request
from pathlib import Path

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://user-ubuntu:8080"
KEY_ENV = "HERMES_PROVIDER_BASALT_LOCAL_993A96DC_API_KEY"
MODEL_PREFERRED = "Qwen4-35B-A3B"


def load_key() -> str:
    if key := os.environ.get(KEY_ENV, "").strip():
        return key
    env_file = Path.home() / ".hermes" / ".env"
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith("export "):
            line = line[len("export "):]
        if line.startswith(KEY_ENV + "="):
            return line.split("=", 1)[1].strip().strip("'\"")
    raise SystemExit(f"找不到 {KEY_ENV}（{env_file}）")


def post(path: str, payload: dict, key: str) -> tuple[int, dict]:
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode(errors="replace")
        try:
            return exc.code, json.loads(body)
        except ValueError:
            return exc.code, {"raw": body[:400]}


def get(path: str, key: str) -> tuple[int, dict | list]:
    req = urllib.request.Request(BASE + path, headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode(errors="replace")
        try:
            return exc.code, json.loads(body)
        except ValueError:
            return exc.code, {"raw": body[:400]}


def main() -> int:
    key = load_key()
    print(f"[001] base={BASE}  key=*** len={len(key)}")

    # A. models
    status, data = get("/v1/models", key)
    print(f"[A] GET /v1/models -> {status}")
    model = MODEL_PREFERRED
    if status == 200:
        ids = [m.get("id") for m in data.get("data", [])] if isinstance(data, dict) else []
        print(f"    models: {ids}")
        if ids and MODEL_PREFERRED not in ids:
            model = ids[0]
            print(f"    ! 配置的 {MODEL_PREFERRED} 不在清單，改用 {model}")
    else:
        print(f"    !! 失敗：{json.dumps(data, ensure_ascii=False)[:300]}")
        return 1

    # B. 單輪對話
    status, data = post("/v1/chat/completions", {
        "model": model,
        "messages": [{"role": "user", "content": "只回覆一個詞：spike-ok"}],
        "max_tokens": 32,
        "stream": False,
    }, key)
    print(f"[B] chat completion -> {status}")
    if status != 200:
        print(f"    !! 失敗：{json.dumps(data, ensure_ascii=False)[:400]}")
        return 1
    choice = (data.get("choices") or [{}])[0]
    content = (choice.get("message") or {}).get("content")
    usage = data.get("usage")
    print(f"    回應：{content!r}  finish={choice.get('finish_reason')}  usage={usage}")

    # C. function calling
    status, data = post("/v1/chat/completions", {
        "model": model,
        "messages": [{"role": "user", "content": "請使用 calculator 工具計算 23 乘以 47，只透過工具回答。"}],
        "tools": [{
            "type": "function",
            "function": {
                "name": "calculator",
                "description": "計算兩個整數的乘積",
                "parameters": {
                    "type": "object",
                    "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
                    "required": ["a", "b"],
                },
            },
        }],
        "tool_choice": "auto",
        "max_tokens": 256,
        "stream": False,
    }, key)
    print(f"[C] function calling -> {status}")
    if status != 200:
        print(f"    !! 失敗：{json.dumps(data, ensure_ascii=False)[:400]}")
        return 1
    choice = (data.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    tool_calls = msg.get("tool_calls")
    print(f"    finish={choice.get('finish_reason')}  content={(msg.get('content') or '')[:120]!r}")
    print(f"    tool_calls={json.dumps(tool_calls, ensure_ascii=False)[:400] if tool_calls else None}")
    ok = bool(tool_calls)
    print(f"[C] {'✅ 有 tool_calls，function calling 可用' if ok else '❌ 沒有 tool_calls'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
