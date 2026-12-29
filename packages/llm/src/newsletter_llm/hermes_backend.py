#!/usr/bin/env python3
"""Hermes 後端：用 Hermes Agent 的 AIAgent（本地模型、OpenAI 相容端點）跑
runner 定義的契約，是 runner 唯一的後端（claude 後端已移除）。

設定（環境變數）：
  NEWSLETTER_LLM_BASE_URL   本地模型端點，預設 http://127.0.0.1:8080/v1
  NEWSLETTER_LLM_MODEL      模型名，預設 Qwen4-35B-A3B
  NEWSLETTER_LLM_API_KEY    本地伺服器金鑰（必填；值不要進版控）

依賴：hermes-agent 不在預設依賴（repo 很大、拖進 uv lock 會很慢），且其 setup.py 禁止建 wheel、
依賴宣告限制 python_version >= 3.14；部署映像以 Python 3.14 shallow fetch 單一 commit 後採
editable 安裝（見 Dockerfile 與 packages/llm/README.md），搜尋後端另裝 ddgs。
本模組延遲 import hermes，單測不裝它也跑得動。

實測依據（spikes/001、002，結論見 spikes/*/README.md）：
  - 本地 Qwen4 的 function calling 正常；AIAgent 可 in-process 嵌入（單輪實測
    import 3.4s／組建 1.1s／對話 3.9s；prompt 開銷約 13.8K tokens）。
  - 死 endpoint 會進入「等待網路」模式（run_budget_seconds 檔不住，最長 360 分鐘）
    → 外層靠 worker 的每步時限強制 kill；本模組不做自動備援、不自動重試。
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from newsletter_shared import ROOT

DEFAULT_BASE_URL = "http://127.0.0.1:8080/v1"
DEFAULT_MODEL = "Qwen4-35B-A3B"
DEFAULT_CHAT_TIMEOUT = 180.0
_DIRECT_CHAT_JSON_TAGS = frozenset({"cluster", "kg", "writer"})

_REGISTRY_LOCK = threading.Lock()
_STDOUT_STATE = threading.local()
_STDOUT_LOCK = threading.Lock()
_STDOUT_REF: dict = {"count": 0, "real": None}


class _ThreadLocalStdout:
    """在呼叫 Hermes 期間，把目前執行緒意外寫到 sys.stdout 的狀態列導向 stderr，不影響其他執行緒。"""

    def __init__(self, real) -> None:
        self._real = real

    def _target(self):
        return getattr(_STDOUT_STATE, "target", None) or self._real

    def write(self, s: str) -> int:
        return self._target().write(s)

    def flush(self) -> None:
        self._target().flush()

    def __getattr__(self, name: str):
        return getattr(self._real, name)


@contextlib.contextmanager
def _isolate_stdout():
    with _STDOUT_LOCK:
        if _STDOUT_REF["count"] == 0:
            _STDOUT_REF["real"] = sys.stdout
            sys.stdout = _ThreadLocalStdout(_STDOUT_REF["real"])
        _STDOUT_REF["count"] += 1
    prev = getattr(_STDOUT_STATE, "target", None)
    _STDOUT_STATE.target = sys.stderr
    try:
        yield
    finally:
        _STDOUT_STATE.target = prev
        with _STDOUT_LOCK:
            _STDOUT_REF["count"] -= 1
            if _STDOUT_REF["count"] == 0 and _STDOUT_REF["real"] is not None:
                sys.stdout = _STDOUT_REF["real"]
                _STDOUT_REF["real"] = None

INSTALL_HINT = "Hermes 後端不可用：缺 hermes-agent 或 ddgs，安裝方式見 packages/llm/README.md"

# probe() 用的最小驗證提示：一個回合、不開工具，只問端點可達＋金鑰正確。
CHECK_PROMPT = "Reply with the single word: ok"

# claude 工具名 → hermes toolset。檔案三件都在 file toolset（粒度比 claude 的
# 單工具放行粗）；WebSearch 走 web toolset（預設後端 ddgs/DuckDuckGo，免金鑰）。
# Skill 由 system_prompt 注入補足、WebFetch 由自訂 web_fetch 工具補足（見 _toolsets_for）。
TOOLSET_FOR_CLAUDE_TOOL = {
    "Read": "file",
    "Write": "file",
    "Edit": "file",
    "WebSearch": "web",
}
# Hermes 後端尚未支援之工具的Fallback 說明（Skill/WebFetch 現已由 _toolsets_for 處理）
NOT_MIGRATED: dict = {}

# hermes 工具名 → claude 詞彙：呼叫端（如 search.py 過濾 c["tool"]=="WebSearch"）
# 不用改。沒在表裡的工具保留原名。
HERMES_TO_CLAUDE = {
    "web_search": "WebSearch",
    "read_file": "Read",
    "write_file": "Write",
    "patch": "Edit",
    "web_fetch": "WebFetch",
}

# 自訂工具（report_check、web_fetch 等）的 toolset：經 registry.register 註冊，
# 與內建工具同一機制，靠 enabled_toolsets 挑選。
CUSTOM_TOOLSET = "newsletter"

@functools.lru_cache(maxsize=1)
def _load():
    """延遲 import hermes（快取）。沒裝時給出安裝提示。"""
    try:
        from run_agent import AIAgent
        from tools.registry import registry
    except ImportError as exc:
        raise ImportError(f"{INSTALL_HINT}（原因：{exc}）") from exc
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
    （回傳的 auth.token 傳給 run() 會被忽略）。設定不全時回 None 並印提示。"""
    from newsletter_llm.runner import Auth

    err = config_error()
    if err:
        print(f"[{tag}] {err}", file=sys.stderr)
        return None
    return Auth("hermes-config", "")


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


_AUTH_RE = re.compile(
    r"(?:\b401\b(?![(\d])|\bunauthorized\b|\bauthentication(?:_failed)?\b|\bmissing or wrong api key\b|\binvalid[ _-]?api[ _-]?key\b)",
    re.I,
)
_QUOTA_RE = re.compile(
    r"(?:\b429\b|\brate[ _-]?limit(?:ed|s)?\b|\bquota(?:[ _-]?(?:exceeded|exhausted))?\b|\binsufficient[ _-]?quota\b|\bbilling[ _-]?error\b|\bcredit[ _-]?balance\b)",
    re.I,
)


def classify_failure(text: str) -> str:
    """失敗分類（auth/quota/other），對應 runner.failure 的 exit code 語義：
    auth→5（要人改設定）、quota→6（等一會兒再試）、other→1。"""
    t = text or ""
    if _AUTH_RE.search(t):
        return "auth"
    if _QUOTA_RE.search(t):
        return "quota"
    return "other"


class _Accumulator:
    """收集工具事件；名稱轉回 claude 詞彙，餵給 Usage 相容的 calls/tools。"""

    def __init__(self, on_tool=None):
        self.calls: list = []
        self.tools: dict = {}
        self.results: list = []  # 每次工具呼叫的 {tool, input, result}；給提早收尾的呼叫端
        self.writing = False     # 最後一次工具呼叫之後已開始輸出文字
        self._pending: dict = {}
        self._on_tool = on_tool  # (claude_name, args) -> None；給呼叫端串流狀態事件

    @staticmethod
    def _claude_name(name: str) -> str:
        return HERMES_TO_CLAUDE.get(name, name)

    def start(self, call_id, name, args):
        cn = self._claude_name(name)
        self.writing = False
        self._pending[call_id] = (cn, time.monotonic())
        self.calls.append({"tool": cn, "input": args})
        if self._on_tool is not None:
            with contextlib.suppress(Exception):  # 事件回呼不可中斷執行
                self._on_tool(cn, args)

    def complete(self, call_id, name, args, result):
        cn, t0 = self._pending.pop(call_id, (self._claude_name(name), None))
        self.results.append({"tool": cn, "input": args, "result": str(result or "")})
        if t0 is not None:
            sec = round(time.monotonic() - t0, 2)
            prev = self.tools.get(cn) or {"calls": 0, "seconds": 0.0}
            prev["calls"] += 1
            prev["seconds"] = round(prev["seconds"] + sec, 2)
            self.tools[cn] = prev


def _resolve_tool(tool: str, custom_tool_names: frozenset, system_prompt: str | None) -> tuple[str | None, str | None]:
    """單一工具名 → (toolset, unresolved_reason)。"""
    if tool == "Skill":
        return (None, None) if system_prompt else (None, "Skill（需要 system_prompt）")
    if tool == "WebFetch":
        return (CUSTOM_TOOLSET, None) if "web_fetch" in custom_tool_names else (None, "WebFetch（需要自訂 web_fetch 工具）")
    if tool == "Read" and "read_file" in custom_tool_names:
        return CUSTOM_TOOLSET, None
    if tool in ("Write", "Edit") and "write_file" in custom_tool_names:
        return CUSTOM_TOOLSET, None
    ts = TOOLSET_FOR_CLAUDE_TOOL.get(tool)
    return (ts, None) if ts is not None else (None, tool)


def _toolsets_for(tools: list, custom_tool_names: frozenset = frozenset(),
                  system_prompt: str | None = None) -> tuple[list, list]:
    """claude 工具名列表 → (hermes toolsets, 尚未解析的工具名)。
    Skill 由 system_prompt 注入補足；WebFetch 由自訂 web_fetch 補足；
    若呼叫端提供沙盒化的自訂 read_file／write_file，則走 CUSTOM_TOOLSET 而非開放整組 Hermes file toolset。"""
    toolsets: list = []
    unresolved: list = []
    for t in tools or []:
        ts, bad = _resolve_tool(t, custom_tool_names, system_prompt)
        if bad is not None:
            unresolved.append(bad)
        elif ts is not None and ts not in toolsets:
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
    err_detail = text or str(res.get("error") or res.get("turn_exit_reason") or "")
    usage.result = HermesResult(
        is_error=failed,
        subtype="error" if failed else "success",
        errors=[err_detail[:300]] if failed and err_detail else [],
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
        kind = classify_failure(err_detail)
        usage.error = {
            "auth": "authentication_failed",
            "quota": "rate_limit",
            "other": "server_error",
        }[kind]
        usage.error_text = err_detail[:300]
    usage.models = {model: max(1, int(res.get("api_calls") or 1))}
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
                acc.writing = True
                try:
                    on_message({"type": "text", "text": text})
                except Exception as exc:
                    print(f"[{tag}] on_message 例外（忽略）：{exc}", file=sys.stderr)
        params["stream_delta_callback"] = _delta
    return params


def _register_custom_tools(registry, custom_tools: list) -> None:
    """把呼叫端提供的自訂工具註冊進 hermes registry（newsletter toolset）。
    handler 契約同內建工具：handler(args: dict, **kw) -> str。
    override=True：每次 run 可重註冊同名工具（如 report_check 的 stamp 每次不同）。"""
    for ct in custom_tools:
        registry.register(
            name=ct["name"], toolset=CUSTOM_TOOLSET,
            schema={"name": ct["name"], "description": ct.get("description", ""),
                    "parameters": ct.get("parameters", {"type": "object", "properties": {}})},
            handler=ct["handler"], override=True,
        )


def _prepare(tools: list, custom_tools: list | None, system_prompt: str | None,  # noqa: PLR0913, PLR0917
             registry, on_message, tag: str) -> tuple[list, _Accumulator]:
    """解析 toolsets、註冊自訂工具、組事件累積器。有未解析工具時拋 NotImplementedError。"""
    custom_names = frozenset(ct.get("name") for ct in (custom_tools or []))
    toolsets, unresolved = _toolsets_for(tools, custom_names, system_prompt)
    if unresolved:
        details = "；".join(f"{u}（{NOT_MIGRATED.get(u, '尚未遷移')}）" for u in unresolved)
        raise NotImplementedError(f"Hermes 後端尚未支援 {details}；請改用已支援的工具或以自訂工具補足")
    if custom_tools:
        _register_custom_tools(registry, custom_tools)
        if CUSTOM_TOOLSET not in toolsets:
            toolsets.append(CUSTOM_TOOLSET)

    def _on_tool(cn, args):
        try:
            on_message({"type": "tool_start", "tool": cn, "input": args})
        except Exception as exc:
            print(f"[{tag}] on_message 例外（忽略）：{exc}", file=sys.stderr)

    return toolsets, _Accumulator(on_tool=_on_tool if on_message is not None else None)


def _unregister_custom_tools(registry, names: list[str]) -> None:
    """run() 結束後移除這次註冊的自訂工具，避免外洩到同一程序的下一次呼叫。"""
    if not names or registry is None:
        return
    unreg = getattr(registry, "unregister", None)
    for name in names:
        if callable(unreg):
            with contextlib.suppress(Exception):
                unreg(name)
        else:
            tools_map = getattr(registry, "_tools", None)
            if isinstance(tools_map, dict):
                tools_map.pop(name, None)


def _chat_timeout() -> float:
    raw = os.environ.get("NEWSLETTER_LLM_CHAT_TIMEOUT", "").strip()
    if raw:
        with contextlib.suppress(ValueError):
            val = float(raw)
            if val > 0:
                return val
    return DEFAULT_CHAT_TIMEOUT


def _direct_chat_enabled() -> bool:
    return os.environ.get("NEWSLETTER_LLM_DIRECT_CHAT", "1").strip().lower() not in ("0", "false", "off", "no")


def _post_chat(url: str, api_key: str, payload: dict, timeout: float) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _chat_usage_dict(raw_usage: dict) -> dict:
    prompt_details = raw_usage.get("prompt_tokens_details") or {}
    cached = prompt_details.get("cached_tokens", 0) or 0
    return {
        "input_tokens": raw_usage.get("prompt_tokens", 0) or 0,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": cached,
        "output_tokens": raw_usage.get("completion_tokens", 0) or 0,
    }


def _chat_http_error(exc: urllib.error.HTTPError, usage) -> str:
    code = exc.code
    try:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
    except Exception:
        detail = str(exc)
    msg = f"HTTP {code}: {detail}"
    usage.result = HermesResult(
        is_error=True, subtype="error", errors=[msg], result=None,
        session_id=None, num_turns=0, usage={}, total_cost_usd=None,
        api_error_status=code,
    )
    if code == 401:
        usage.error, usage.error_text = "authentication_failed", msg
    elif code == 429:
        usage.error, usage.error_text = "rate_limit", msg
    else:
        kind = classify_failure(msg)
        if kind != "other":
            usage.error = {"auth": "authentication_failed", "quota": "rate_limit"}[kind]
            usage.error_text = msg
    return msg


def run_chat(prompt: str, *, model: str | None = None, system_prompt: str | None = None,  # noqa: PLR0913
             json_mode: bool = False, timeout: float | None = None, max_tokens: int | None = None):
    """直連 OpenAI 相容 /chat/completions 的輕量單輪路徑：略過 Hermes 約 13.8K token 的系統提示與工具表，
    給 cluster／kg 等純結構化 JSON 抽取用。回傳 (usage, error, wall)，runner_label 記為 'chat'。"""
    from newsletter_llm.runner import Usage

    t0 = time.monotonic()
    usage = Usage()
    usage.runner_label = "chat"
    cfg = config()
    if err := config_error(cfg):
        return usage, f"RuntimeError: {err}", time.monotonic() - t0
    resolved_model = _resolve_model(model, cfg)
    url = f"{cfg['base_url'].rstrip('/')}/chat/completions"
    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})
    payload: dict = {"model": resolved_model, "messages": messages, "temperature": 0}
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    if max_tokens:
        payload["max_tokens"] = max_tokens  # 思考也算在內；不設的話偶爾會想到停不下來
    wait = timeout if timeout is not None else _chat_timeout()
    try:
        try:
            data = _post_chat(url, cfg["api_key"], payload, wait)
        except urllib.error.HTTPError as exc:
            if json_mode and exc.code in (400, 422):
                payload.pop("response_format", None)
                data = _post_chat(url, cfg["api_key"], payload, wait)
            else:
                raise
        choices = data.get("choices") or []
        content = ((choices[0].get("message") or {}).get("content") if choices else None) or ""
        usage.models = {resolved_model: 1}
        usage.result = HermesResult(
            is_error=False, subtype="success", errors=[], result=content,
            session_id=data.get("id"), num_turns=1,
            usage=_chat_usage_dict(data.get("usage") or {}), total_cost_usd=None,
        )
        return usage, None, time.monotonic() - t0
    except urllib.error.HTTPError as exc:
        return usage, _chat_http_error(exc, usage), time.monotonic() - t0
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        kind = classify_failure(error)
        if kind != "other":
            usage.error = {"auth": "authentication_failed", "quota": "rate_limit"}[kind]
            usage.error_text = error[:300]
        return usage, error, time.monotonic() - t0


def _interrupt_at(agent, acc: _Accumulator, deadline: float | None, done: threading.Event) -> None:
    """到了 deadline（monotonic）就中斷 agent；正在輸出文字時先不打斷，等它寫完或又去用工具。"""
    if deadline is None:
        return

    def watch() -> None:
        wait = max(0.0, deadline - time.monotonic())
        while not done.wait(wait):
            if not acc.writing:
                agent.interrupt()  # 重複送：Hermes 在回合開始時會清掉先到的中斷
            wait = 0.5

    threading.Thread(target=watch, daemon=True).start()


def run(prompt: str, *, tools: list, max_turns: int, token, tag: str,  # noqa: PLR0913
        on_message=None, system_prompt: str | None = None, custom_tools: list | None = None,
        stop_after: float | None = None, **options):
    """與 runner.run 同契約回 (usage, error, wall)。token 被忽略（本地端沒有
    OAuth token 概念）；options 只認 model（claude 名會映射到本地模型）、直連時的 timeout（秒）與 max_tokens。
    不需工具的單輪請求（如 ask_json 的 cluster／kg）預設直連 /chat/completions（runner='chat'）
    避開 Hermes 系統提示開銷；需要工具、串流回呼或 probe 時走 Hermes AIAgent。
    stop_after：滿幾秒就中斷 agent；被中斷時 usage.interrupted 為 True，已查到的內容在 usage.tool_results。"""
    if (not tools and not custom_tools and on_message is None and tag != "probe"
            and _direct_chat_enabled() and options.get("direct_chat", True)):
        json_mode = bool(options.get("json_mode", tag in _DIRECT_CHAT_JSON_TAGS))
        return run_chat(prompt, model=options.get("model"), system_prompt=system_prompt,
                        json_mode=json_mode, timeout=options.get("timeout"),
                        max_tokens=options.get("max_tokens"))
    t0 = time.monotonic()
    usage = None
    error = None
    registered_names: list[str] = []
    registry = None
    acc = _Accumulator()
    done = threading.Event()
    try:
        AIAgent, registry = _load()
        cfg = config()
        err = config_error(cfg)
        if err:
            raise RuntimeError(err)
        model = _resolve_model(options.get("model"), cfg)
        with _REGISTRY_LOCK:
            toolsets, acc = _prepare(tools, custom_tools, system_prompt, registry, on_message, tag)
            registered_names = [ct["name"] for ct in (custom_tools or []) if isinstance(ct, dict) and ct.get("name")]
            params = _build_params(cfg, model, toolsets, registry, max_turns, acc, on_message, tag)
            if system_prompt:
                params["ephemeral_system_prompt"] = system_prompt
            with _isolate_stdout():
                agent = AIAgent(**params)
        _interrupt_at(agent, acc, None if stop_after is None else t0 + stop_after, done)
        with _isolate_stdout():
            res = agent.run_conversation(user_message=prompt)
        usage = _normalize(res, model, acc)
        usage.interrupted = bool(res.get("interrupted"))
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
        kind = classify_failure(error)
        if kind != "other":
            usage.error = {"auth": "authentication_failed", "quota": "rate_limit"}[kind]
            usage.error_text = error[:300]
    finally:
        done.set()
        if registered_names:
            with _REGISTRY_LOCK:
                _unregister_custom_tools(registry, registered_names)
    usage.tool_results = acc.results
    return usage, error, time.monotonic() - t0


def probe() -> dict:
    """最小呼叫（無工具、1 輪）：驗證本地端可達＋金鑰正確。回傳
    {ok, kind, message, api_key_source}，auth_check 直接輸出這行 JSON。"""
    if err := config_error():
        return {"ok": False, "kind": "env", "message": err, "api_key_source": None}
    usage, error, _ = run(CHECK_PROMPT, tools=[], max_turns=1, token="", tag="probe")
    if usage.result is None:
        return {"ok": False, "kind": usage.failure_kind(),
                "message": error or "沒有收到結果", "api_key_source": None}
    if usage.result.is_error:
        return {"ok": False, "kind": usage.failure_kind(),
                "message": usage.error_text or usage.result.result or error or "未知錯誤",
                "api_key_source": None}
    return {"ok": True, "kind": "ok",
            "message": f"驗證通過（{config()['model']}）", "api_key_source": None}
