#!/usr/bin/env python3
"""共用 LLM 執行器（Hermes 本地模型後端）：collect 的 search、writer、kg、ask 共用。

用法：uv run --project packages/llm newsletter-llm --auth-check

--auth-check 的結果是 stdout 的一行 JSON，其他訊息走 stderr。
exit code：0 成功／1 失敗／2 環境問題（hermes-agent 沒裝、端點沒設定）／5 授權失敗／6 額度用完

本地端點設定（NEWSLETTER_LLM_BASE_URL、NEWSLETTER_LLM_MODEL、NEWSLETTER_LLM_API_KEY）
見 hermes_backend.py；本模組只負責選認證、委派執行、失敗分類與用量記錄。
"""
from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, field

from newsletter_shared import metrics

from newsletter_llm import hermes_backend

EXIT_AUTH, EXIT_QUOTA = 5, 6  # 授權失敗／額度用完：和一般的失敗（1）分開，讓排程知道該做什麼
# 快速模型別名。Hermes 後端把 claude 系模型名映射到本地模型
# （hermes_backend._resolve_model），呼叫端不用改。
FAST_MODEL = "claude-haiku-5-5"
EXIT_HINT = {EXIT_AUTH: "LLM 端點驗證失敗，請檢查 API 金鑰與端點設定",
             EXIT_QUOTA: "LLM 配額用完，請檢查端點配額或等待重置"}


class LLMError(RuntimeError):
    """呼叫失敗；code 是 failure() 的 exit code。"""

    def __init__(self, code: int, reason: str) -> None:
        super().__init__(reason)
        self.code = code


@dataclass(frozen=True)
class Auth:
    """這次選出的認證。本地端點從環境變數讀 API 金鑰（NEWSLETTER_LLM_API_KEY），
    token 不會被用到，保留只為把 auth.token 傳給 run() 的呼叫端不用改（run 會忽略它）。"""

    source: str  # 例如 "hermes-config"（本地端設定完備）
    token: str = field(repr=False, default="")


def ready() -> bool:
    """後端可用？呼叫端用它做中性的可用性檢查。"""
    return hermes_backend.available()


def unavailable_hint() -> str:
    """後端不可用時給人的提示。"""
    return (f"{hermes_backend.INSTALL_HINT}；或本地端點沒設定："
            "檢查 NEWSLETTER_LLM_API_KEY 與 NEWSLETTER_LLM_BASE_URL（見 deploy/newsletter.env.example）")


def pick_auth(tag: str) -> Auth | None:
    """選出這次的認證。本地端沒有 OAuth 概念：只驗證本地端設定（hermes_backend.pick_auth），
    設定不全時回 None 並印提示（呼叫端要結束，不退回別的方式）。"""
    return hermes_backend.pick_auth(tag)


class Usage:
    """累積工具耗時與模型用量，結束時併入結果的 token 與費用。"""

    def __init__(self) -> None:
        self.result = None
        self.tools: dict[str, dict] = {}
        self.calls: list[dict] = []          # 每次工具呼叫的名稱與輸入，給稽核用（例如 search 的 query）
        self.tool_results: list[dict] = []   # 每次工具呼叫的 {tool, input, result}
        self.interrupted = False             # 到了 stop_after 被中斷，result 不是完整答案
        self.models: dict[str, int] = {}
        self.error: str | None = None       # 後端回報的錯誤類型：authentication_failed / rate_limit ...
        self.error_text: str = ""           # 帶著 error 的那則結果的文字（端點／模型產生的說明）
        self.runner_label = "sdk"  # metrics 的路由欄位；hermes 後端設 "hermes"

    def failure_kind(self) -> str:
        """失敗的種類：'auth'（金鑰／設定問題）、'quota'（額度用完）、'other'。
        只看回報的錯誤類型與 HTTP 401／429；403 不算授權失敗（沙箱或代理擋網路也會是 403）。"""
        status = self.result.api_error_status if self.result is not None else None
        if self.error == "authentication_failed" or status == 401:
            return "auth"
        if self.error in ("rate_limit", "billing_error") or status == 429:
            return "quota"
        return "other"

    def record(self, wall: float) -> dict:
        """欄位與 metrics 的用量紀錄對齊，summary 才能同一張表列出兩條路線。"""
        r = self.result
        u = r.usage or {}
        tool_seconds = round(sum(t["seconds"] for t in self.tools.values()), 1)
        return {
            "runner": self.runner_label,
            "session": r.session_id,
            "seconds": round(wall, 1),
            "tool_seconds": tool_seconds,
            "non_tool_seconds": round(max(0.0, wall - tool_seconds), 1),
            "api_turns": r.num_turns,
            "models": self.models,
            "tokens": {"input": u.get("input_tokens", 0),
                       "cache_write": u.get("cache_creation_input_tokens", 0),
                       "cache_read": u.get("cache_read_input_tokens", 0),
                       "output": u.get("output_tokens", 0)},
            "tools": dict(sorted(self.tools.items(), key=lambda kv: -kv[1]["seconds"])),
            "total_cost_usd": None if r.total_cost_usd is None else round(r.total_cost_usd, 4),
            "stop": r.subtype,
        }


def run(prompt: str, *, tools: list[str], max_turns: int, token: str, tag: str,  # noqa: PLR0913
        on_message: Callable[[object], None] | None = None, system_prompt: str | None = None,
        custom_tools: list | None = None, **options) -> tuple[Usage, str | None, float]:
    """跑一次 agent，回傳 (usage, 例外, 耗時秒數)。一律走 Hermes 本地模型後端
    （hermes_backend.run）：只開 tools 裡的工具；token 被忽略（本地端從環境讀金鑰）；
    options 認 model（claude 系模型名會映射到本地模型）與 stop_after（滿幾秒就中斷）。"""
    return hermes_backend.run(prompt, tools=tools, max_turns=max_turns, token=token, tag=tag,
                              on_message=on_message, system_prompt=system_prompt,
                              custom_tools=custom_tools, **options)


def auth_check() -> int:
    """--auth-check：探測本地端點（可達＋金鑰正確），stdout 一行 JSON。
    exit code：0 通過／2 環境或設定缺失／5 授權失敗／6 額度用完／1 其他失敗。"""
    result = hermes_backend.probe()
    print(json.dumps({**result, "source": "hermes-config"}, ensure_ascii=False))
    return 0 if result["ok"] else {"env": 2, "auth": EXIT_AUTH, "quota": EXIT_QUOTA}.get(result["kind"], 1)


def failure(usage: Usage, sdk_error: str | None) -> tuple[int, str, str] | None:
    """agent 本身失敗時回傳 (exit code, metrics 的 status, 原因)；成功回傳 None（產出由呼叫端驗收）。"""
    r = usage.result
    if r is None:
        reason = f"沒有收到結果（{sdk_error or '串流意外中止'}）"
    elif r.is_error or r.subtype != "success":
        reason = f"{r.subtype}：{'; '.join(r.errors or []) or r.result or sdk_error or ''}"
    else:
        return None
    kind = usage.failure_kind()
    if kind == "auth":
        return EXIT_AUTH, "auth_failed", f"授權失敗：{usage.error_text or reason}。請檢查 NEWSLETTER_LLM_API_KEY 與端點設定"
    if kind == "quota":
        return EXIT_QUOTA, "quota_exhausted", f"額度用完：{usage.error_text or reason}。不會改用別的認證方式，等端點配額恢復再跑"
    return 1, "agent_failed", reason


def log_usage(usage: Usage, wall: float, status: str, stage: str, tag: str) -> None:
    r = usage.result
    rec = usage.record(wall)
    metrics.record(stage, **rec, status=status)
    tk = rec["tokens"]
    cost = "-" if r.total_cost_usd is None else f"${r.total_cost_usd:.2f}"  # 本地端沒有計費，費用只是估算
    print(f"[{tag}] {status} turns={r.num_turns} est_usd={cost} {rec['seconds']}s "
          f"tokens in={tk['input'] + tk['cache_write'] + tk['cache_read']:,} out={tk['output']:,}",
          file=sys.stderr)


def parse_json_object(text: str) -> dict:
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ValueError("回覆裡沒有 JSON 物件")
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError as first_err:
        decoder = json.JSONDecoder()
        data = None
        idx = start
        while idx >= 0:
            try:
                cand, _ = decoder.raw_decode(text, idx)
            except json.JSONDecodeError:
                idx = text.find("{", idx + 1)
                continue
            if isinstance(cand, dict):
                data = cand
                break
            idx = text.find("{", idx + 1)
        if data is None:
            raise first_err from None
    if not isinstance(data, dict):
        raise ValueError("回覆不是 JSON 物件")
    return data


def ask_json(prompt: str, *, token: str, stage: str, tag: str,  # noqa: PLR0913
             model: str = FAST_MODEL, max_turns: int = 2, on_usage: Callable[[Usage], None] | None = None, **options) -> dict:
    """不開工具問模型並解析 JSON 物件回覆；記錄用量，agent 失敗拋 LLMError。on_usage：每次有結果時呼叫，給呼叫端合計用量。
    options：timeout（秒）、max_tokens，沒給用端點的預設。"""
    usage, sdk_error, wall = run(prompt, tools=[], max_turns=max_turns, token=token, tag=tag, model=model, **options)
    fail = failure(usage, sdk_error)
    if usage.result is not None:
        log_usage(usage, wall, fail[1] if fail else "ok", stage, tag)
        if on_usage is not None:
            on_usage(usage)
    if fail:
        raise LLMError(fail[0], fail[2])
    return parse_json_object(usage.result.result or "")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="共用 LLM 執行器（Hermes 本地模型後端）")
    ap.add_argument("--auth-check", action="store_true",
                    help="只驗證 LLM 端點（最小的一次呼叫）：端點可達＋API 金鑰正確")
    args = ap.parse_args(argv)
    if not ready():
        print(unavailable_hint(), file=sys.stderr)
        return 2
    if args.auth_check:
        return auth_check()
    ap.print_usage(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
