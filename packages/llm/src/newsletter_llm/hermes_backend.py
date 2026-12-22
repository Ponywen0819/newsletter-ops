#!/usr/bin/env python3
"""Hermes 後端：用 Hermes Agent 的 AIAgent（本地模型、OpenAI 相容端點）跑與
Claude 後端相同的契約。由 NEWSLETTER_LLM_BACKEND=hermes 選擇；預設仍是 claude，
遷移期間雙軌並存（见 AGENTS.md/README 的遷移說明）。

設定（環境變數）：
  NEWSLETTER_LLM_BASE_URL   本地模型端點，預設 http://user-ubuntu:8080/v1
  NEWSLETTER_LLM_MODEL      模型名，預設 Qwen4-35B-A3B
  NEWSLETTER_LLM_API_KEY    本地伺服器金鑰（必填；值不要進版控）

依賴：hermes-agent 不在預設依賴（repo 很大、拖進 uv lock 會很慢），部署映像另裝：
  uv pip install "hermes-agent @ git+https://github.com/NousResearch/hermes-agent.git@a6a705983d77be85fa50121eb5f7768f4f6c321d"
  （DuckDuckGo 搜尋後端另需：uv pip install ddgs）
本模組延遲 import hermes，單測不裝它也跑得動。

實測依據（spikes/001、002，結論見 spikes/*/README.md）：
  - 本地 Qwen4 的 function calling 正常；AIAgent 可 in-process 嵌入（單輪實測
    import 3.4s／組建 1.1s／對話 3.9s；prompt 開銷約 13.8K tokens）。
  - 死 endpoint 會進入「等待網路」模式（run_budget_seconds 檔不住，最長 360 分鐘）
    → 外層靠 worker 的每步時限強制 kill；本模組不做自動備援、不自動重試。
"""

from __future__ import annotations

import functools
import os
import sys
import time
from dataclasses import dataclass

from newsletter_shared import ROOT

DEFAULT_BASE_URL = "http://user-ubuntu:8080/v1"
DEFAULT_MODEL = "Qwen4-35B-A3B"

INSTALL_HINT = (
    "Hermes 後端不可用：缺 hermes-agent。部署映像請安裝 "
    "git+https://github.com/NousResearch/hermes-agent.git@a6a705983d77be85fa50121eb5f7768f4f6c321d"
    "（搜尋後端另需 ddgs）；或先用 NEWSLETTER_LLM_BACKEND=claude 走舊路"
)

# claude 工具名 → hermes toolset。檔案三件都在 file toolset（粒度比 claude 的
# 單工具放行粗，writer 遷移時（step 3）再收緊）；WebSearch 走 web toolset
# （預設後端 ddgs/DuckDuckGo，免金鑰）。WebFetch/Skill 尚未遷移，遇到就明確
# 報錯，避免 silently 少工具還照常跑。
TOOLSET_FOR_CLAUDE_TOOL = {
    "Read": "file",
    "Write": "file",
    "Edit": "file",
    "WebSearch": "web",
}
NOT_MIGRATED = {
    "WebFetch": "step 2（自訂 web_fetch 工具，Python httpx 抓取＋公網驗證）",
    "Skill": "step 3（SKILL.md 轉純 prompt 檔注入）",
}

# hermes 工具名 → claude 詞彙：呼叫端（如 search.py 過濾 c["tool"]=="WebSearch"）
# 不用改。沒在表裡的工具保留原名。
HERMES_TO_CLAUDE = {
    "web_search": "WebSearch",
    "read_file": "Read",
    "write_file": "Write",
    "patch": "Edit",
}

@functools.lru_cache(maxsize=1)
def _load():
    """延遲 import hermes（快取）。沒裝時給出安裝提示。"""
    try:
        from run_agent import AIAgent
        from tools.registry import registry
    except ImportError as exc:
        raise ImportError(INSTALL_HINT) from exc
    return (AIAgent, registry)


def available() -> bool:
    """hermes-agent 可 import？（ready() 用）"""
    try:
        _load()
        return True
    except Exception:
        return False


def config() -> dict:
    def _env(name: str, default: str) -> str:
        return os.environ.get(name, "").strip() or default

    return {
        "base_url": _env("NEWSLETTER_LLM_BASE_URL", DEFAULT_BASE_URL),
        "model": _env("NEWSLETTER_LLM_MODEL", DEFAULT_MODEL),
        "api_key": os.environ.get("NEWSLETTER_LLM_API_KEY", "").strip(),
    }


def config_error(cfg: dict | None = None) -> str | None:
    cfg = cfg or config()
    if not cfg["api_key"]:
        return "缺 NEWSLETTER_LLM_API_KEY（本地模型伺服器的金鑰；設定方式見 deploy/newsletter.env.example）"
    return None


def pick_auth(tag: str):
    """hermes 版 pick_auth：沒有 OAuth 概念，只驗證本地端設定。呼叫端用法不變
    （回傳的 auth.token 傳給 run() 會被忽略）。設定不全時回 None 并印提示。"""
    from newsletter_shared import auth_store

    err = config_error()
    if err:
        print(f"[{tag}] {err}", file=sys.stderr)
        return None
    return auth_store.Auth("hermes-config", "")


@dataclass
class HermesResult:
    """與 claude-agent-sdk 的 ResultMessage 同 attribute 表面的中性結果物件，
    讓 failure()/log_usage()/Usage.record() 不用區分後端。"""

    is_error: bool
    subtype: str
    errors: list
    result: str | None
    session_id: str | None
    num_turns: int
    usage: dict
    total_cost_usd: float | None
    api_error_status: int | None = None


def classify_failure(text: str) -> str:
    """失敗分類（auth/quota/other），對應 runner.failure 的 exit code 語義：
    auth→5（要人改設定）、quota→6（等一會兒再試）、other→1。

    hermes 的 result 沒有結構化錯誤碼，先以訊息字樣判斷（實測：金鑰錯→
    「missing or wrong API key」＋401；伺服器過載→429/rate limit）。
    字樣判準是過渡方案，step 2 用真實 fixture 收緊。"""
    t = (text or "").lower()
    if "401" in t or "unauthorized" in t or "authentication" in t or "api key" in t:
        return "auth"
    if "429" in t or "rate limit" in t or "quota" in t or "credit" in t:
        return "quota"
    return "other"


class _Accumulator:
    """收集工具事件；名稱轉回 claude 詞彙，餵給 Usage 相容的 calls/tools。"""

    def __init__(self):
        self.calls: list = []
        self.tools: dict = {}
        self._pending: dict = {}

    @staticmethod
    def _claude_name(name: str) -> str:
        return HERMES_TO_CLAUDE.get(name, name)

    def start(self, call_id, name, args):
        cn = self._claude_name(name)
        self._pending[call_id] = (cn, time.monotonic())
        self.calls.append({"tool": cn, "input": args})

    def complete(self, call_id, name, args, result):
        cn, t0 = self._pending.pop(call_id, (self._claude_name(name), None))
        if t0 is not None:
            sec = round(time.monotonic() - t0, 2)
            prev = self.tools.get(cn) or {"calls": 0, "seconds": 0.0}
            prev["calls"] += 1
            prev["seconds"] = round(prev["seconds"] + sec, 2)
            self.tools[cn] = prev


def _toolsets_for(tools: list):
    """claude 工具名列表 → (hermes toolsets, 尚未遷移的工具名)。"""
    toolsets: list = []
    unresolved: list = []
    for t in tools or []:
        ts = TOOLSET_FOR_CLAUDE_TOOL.get(t)
        if ts is None:
            unresolved.append(t)
        elif ts not in toolsets:
            toolsets.append(ts)
    return toolsets, unresolved


def _resolve_model(model_option, cfg: dict) -> str:
    """呼叫端傳的可能是 claude 模型名（如 FAST_MODEL 常數）——hermes 後端把
    claude 系模型名映射到本地模型，呼叫端不用改。"""
    if not model_option or str(model_option).startswith("claude"):
        return cfg["model"]
    return str(model_option)


def _normalize(res: dict, model: str, acc: _Accumulator):
    """hermes run_conversation 的 result dict → Usage 相容物件（runner_label
    ="hermes"）。token 鍵名對齊 claude ResultMessage.usage（record() 直接讀）。"""
    from newsletter_llm.runner import Usage

    usage = Usage()
    usage.runner_label = "hermes"
    failed = bool(res.get("failed"))
    text = res.get("final_response") or ""
    usage.result = HermesResult(
        is_error=failed,
        subtype="error" if failed else "success",
        errors=[text[:300]] if failed and text else [],
        result=text or None,
        session_id=res.get("session_id"),
        num_turns=int(res.get("api_calls") or 0),
        usage={
            "input_tokens": int(res.get("prompt_tokens") or 0),
            "cache_creation_input_tokens": int(res.get("cache_write_tokens") or 0),
            "cache_read_input_tokens": int(res.get("cache_read_tokens") or 0),
            "output_tokens": int(res.get("completion_tokens") or 0),
        },
        total_cost_usd=res.get("estimated_cost_usd"),
        api_error_status=None,
    )
    if failed:
        kind = classify_failure(text)
        usage.error = {
            "auth": "authentication_failed",
            "quota": "rate_limit",
            "other": "server_error",
        }[kind]
        usage.error_text = text[:300]
    usage.models = {model: 1}
    usage.calls = acc.calls
    usage.tools = acc.tools
    return usage


def _build_params(cfg: dict, model: str, toolsets: list, registry, max_turns: int,  # noqa: PLR0913, PLR0917
                  acc: _Accumulator, on_message, tag: str) -> dict:
    """AIAgent 組建參數：toolset 範圍與 callbacks。空 toolsets＝「不給工具」→
    明確禁用全部（空列表在 Hermes 是 falsy＝全部工具）。"""
    params = {
        "base_url": cfg["base_url"],
        "api_mode": "chat_completions",
        "model": model,
        "api_key": cfg["api_key"],
        "cwd": str(ROOT),
        "quiet_mode": True,          # 嵌入使用：狀態列對 nobody 看
        "skip_memory": True,         # stateless 任務
        "skip_context_files": True,  # 不載入 cwd 的 AGENTS.md/CLAUDE.md
        "max_iterations": max(1, max_turns),
    }
    if toolsets:
        params["enabled_toolsets"] = toolsets
    else:
        params["disabled_toolsets"] = list(registry.get_available_toolsets())
    params["tool_start_callback"] = acc.start
    params["tool_complete_callback"] = acc.complete
    if on_message is not None:
        def _delta(text):
            if text:
                try:
                    on_message({"type": "text", "text": text})
                except Exception as exc:
                    print(f"[{tag}] on_message 例外（忽略）：{exc}", file=sys.stderr)
        params["stream_delta_callback"] = _delta
    return params


def run(prompt: str, *, tools: list, max_turns: int, token, tag: str,  # noqa: PLR0913
        on_message=None, **options):
    """與 runner.run 同契約回 (usage, error, wall)。token 被忽略（本地端沒有
    OAuth token 概念）；options 只認 model（claude 名會映射到本地模型）。

    注意：in-process 跑，死 endpoint 的「等待網路」模式無法由本模組中斷，
    靠外層（worker 每步時限）強制 kill。"""
    t0 = time.monotonic()
    usage = None
    error = None
    try:
        AIAgent, registry = _load()
        cfg = config()
        err = config_error(cfg)
        if err:
            raise RuntimeError(err)
        toolsets, unresolved = _toolsets_for(tools)
        if unresolved:
            details = "；".join(f"{u}（{NOT_MIGRATED.get(u, '尚未遷移')}）" for u in unresolved)
            raise NotImplementedError(
                f"Hermes 後端尚未支援 {details}；這個階段請先用 NEWSLETTER_LLM_BACKEND=claude"
            )
        model = _resolve_model(options.get("model"), cfg)
        acc = _Accumulator()
        params = _build_params(cfg, model, toolsets, registry, max_turns, acc, on_message, tag)
        agent = AIAgent(**params)
        res = agent.run_conversation(user_message=prompt)
        usage = _normalize(res, model, acc)
        if on_message is not None:
            try:
                on_message({"type": "result", "text": usage.result.result,
                            "is_error": usage.result.is_error})
            except Exception as exc:
                print(f"[{tag}] on_message 例外（忽略）：{exc}", file=sys.stderr)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        from newsletter_llm.runner import Usage
        if usage is None:
            usage = Usage()
            usage.runner_label = "hermes"
    return usage, error, time.monotonic() - t0


def probe() -> dict:
    """最小呼叫（無工具、1 輪）：驗證本地端可達＋金鑰正確。回傳與 claude 版
    probe 同形狀（ok/kind/message/api_key_source），auth_check 不用區分後端。"""
    from newsletter_llm.runner import CHECK_PROMPT

    usage, error, _ = run(CHECK_PROMPT, tools=[], max_turns=1, token="", tag="probe")
    if usage.result is None:
        return {"ok": False, "kind": "other",
                "message": error or "沒有收到結果", "api_key_source": None}
    if usage.result.is_error:
        return {"ok": False, "kind": usage.failure_kind(),
                "message": usage.error_text or usage.result.result or error or "未知錯誤",
                "api_key_source": None}
    return {"ok": True, "kind": "ok",
            "message": f"驗證通過（{config()['model']}）", "api_key_source": None}
