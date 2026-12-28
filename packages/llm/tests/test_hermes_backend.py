#!/usr/bin/env python3
"""Hermes 後端的單元測試：不需要真裝 hermes-agent（延遲 import＋monkeypatch seam）。

跑法（repo 根）：uv run --project packages/llm pytest packages/llm/tests -q
"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from newsletter_llm import hermes_backend as hb
from newsletter_llm import runner


@pytest.fixture
def hermes_env(monkeypatch):
    monkeypatch.setenv("NEWSLETTER_LLM_API_KEY", "test-…-key")
    monkeypatch.setenv("NEWSLETTER_LLM_BASE_URL", "http://example.invalid/v1")
    monkeypatch.setenv("NEWSLETTER_LLM_MODEL", "Qwen4-35B-A3B")


@pytest.fixture
def no_hermes(monkeypatch):
    """讓 _load 拋 ImportError（模擬沒裝 hermes-agent 的環境）。"""
    def _boom():
        raise ImportError(hb.INSTALL_HINT)
    monkeypatch.setattr(hb, "_load", _boom)


# --- 後端可用性 ---

def test_ready_hermes_without_hermes(hermes_env, no_hermes):
    assert runner.ready() is False


def test_ready_hermes_with_hermes(hermes_env, monkeypatch):
    monkeypatch.setattr(hb, "_load", lambda: (object(), object()))
    assert runner.ready() is True


def test_unavailable_hint_mentions_hermes():
    hint = runner.unavailable_hint()
    assert "hermes-agent" in hint and "NEWSLETTER_LLM_API_KEY" in hint
    assert "claude-agent-sdk" not in hint and "OAuth" not in hint


# --- 設定 ---

def test_config_defaults(monkeypatch):
    for name in ("NEWSLETTER_LLM_BASE_URL", "NEWSLETTER_LLM_MODEL", "NEWSLETTER_LLM_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    cfg = hb.config()
    assert cfg["base_url"] == hb.DEFAULT_BASE_URL
    assert cfg["model"] == hb.DEFAULT_MODEL
    assert cfg["api_key"] == ""


def test_config_env_override(hermes_env):
    cfg = hb.config()
    assert cfg["base_url"] == "http://example.invalid/v1"
    assert cfg["model"] == "Qwen4-35B-A3B"
    assert cfg["api_key"] == "test-…-key"


def test_config_error_missing_key(monkeypatch):
    monkeypatch.delenv("NEWSLETTER_LLM_API_KEY", raising=False)
    err = hb.config_error()
    assert err and "NEWSLETTER_LLM_API_KEY" in err


def test_config_error_none_with_key(hermes_env):
    assert hb.config_error() is None


# --- pick_auth ---

def test_pick_auth_hermes_ok(hermes_env):
    auth = runner.pick_auth("kg")
    assert auth is not None
    assert isinstance(auth, runner.Auth)
    assert auth.source == "hermes-config"
    assert auth.token == ""  # run() 會忽略它


def test_pick_auth_hermes_missing_key(monkeypatch, capsys):
    monkeypatch.delenv("NEWSLETTER_LLM_API_KEY", raising=False)
    assert runner.pick_auth("kg") is None
    assert "NEWSLETTER_LLM_API_KEY" in capsys.readouterr().err


# --- 工具映射與模型映射 ---

def test_toolsets_for():
    assert hb._toolsets_for(["WebSearch"]) == (["web"], [])
    assert hb._toolsets_for(["Read", "Write", "Edit"]) == (["file"], [])
    assert hb._toolsets_for(["Read", "WebSearch"]) == (["file", "web"], [])
    assert hb._toolsets_for([]) == ([], [])


def test_toolsets_for_skill_and_webfetch_resolution():
    # Skill 由 system_prompt 注入補足；WebFetch 由自訂 web_fetch 工具補足
    assert hb._toolsets_for(["Skill"], system_prompt="規則") == ([], [])
    ts, un = hb._toolsets_for(["WebFetch"], custom_tool_names=frozenset({"web_fetch"}))
    assert ts == [hb.CUSTOM_TOOLSET] and un == []
    ts, un = hb._toolsets_for(["WebSearch", "WebFetch"], custom_tool_names=frozenset({"web_fetch"}))
    assert ts == ["web", hb.CUSTOM_TOOLSET] and un == []


def test_toolsets_for_unresolved():
    toolsets, unresolved = hb._toolsets_for(["WebFetch", "Skill"])
    assert toolsets == []
    assert len(unresolved) == 2  # Skill 與 WebFetch 都缺補足機制
    assert any("Skill" in u for u in unresolved)
    assert any("WebFetch" in u for u in unresolved)


def test_prepare_registers_custom_tools():
    class FakeRegistry:
        def __init__(self):
            self.registered = []

        def register(self, **kw):
            self.registered.append(kw)

    reg = FakeRegistry()
    cts = [{"name": "echo", "description": "d", "parameters": {}, "handler": lambda a, **k: "ok"}]
    toolsets, acc = hb._prepare(["Read"], cts, None, reg, None, "t")
    assert hb.CUSTOM_TOOLSET in toolsets
    assert reg.registered[0]["name"] == "echo"
    assert reg.registered[0]["toolset"] == hb.CUSTOM_TOOLSET
    assert isinstance(acc, hb._Accumulator)


def test_resolve_model_maps_claude_names():
    cfg = {"model": "Qwen4-35B-A3B"}
    assert hb._resolve_model("claude-haiku-5-5", cfg) == "Qwen4-35B-A3B"
    assert hb._resolve_model(None, cfg) == "Qwen4-35B-A3B"
    assert hb._resolve_model("Qwen4-35B-A3B", cfg) == "Qwen4-35B-A3B"  # 明確指定就直傳


def test_run_rejects_unmigrated_tools(hermes_env, monkeypatch):
    monkeypatch.setattr(hb, "_load", lambda: (None, None))
    usage, error, _ = hb.run("p", tools=["WebFetch"], max_turns=1, token="", tag="t")
    assert error and "WebFetch" in error and "尚未支援" in error
    assert usage.result is None


def test_run_requires_api_key(hermes_env, monkeypatch):
    monkeypatch.setattr(hb, "_load", lambda: (None, None))
    monkeypatch.delenv("NEWSLETTER_LLM_API_KEY", raising=False)
    usage, error, _ = hb.run("p", tools=[], max_turns=1, token="", tag="t")
    assert error and "NEWSLETTER_LLM_API_KEY" in error
    assert usage.result is None


# --- 失敗分類 ---

def test_classify_failure():
    assert hb.classify_failure("401: missing or wrong API key") == "auth"
    assert hb.classify_failure("Unauthorized") == "auth"
    assert hb.classify_failure("429: rate limit exceeded") == "quota"
    assert hb.classify_failure("connection refused") == "other"
    assert hb.classify_failure("") == "other"


# --- 結果正規化 ---

def _fake_res(**over):
    res = {"failed": False, "final_response": "ok", "session_id": "s1", "api_calls": 2,
           "prompt_tokens": 100, "cache_write_tokens": 10, "cache_read_tokens": 20,
           "completion_tokens": 30, "estimated_cost_usd": 0.0}
    res.update(over)
    return res


def test_normalize_success():
    acc = hb._Accumulator()
    acc.calls.append({"tool": "WebSearch", "input": {"query": "x"}})
    u = hb._normalize(_fake_res(), "Qwen4-35B-A3B", acc)
    assert u.runner_label == "hermes"
    assert u.result.subtype == "success"
    assert u.result.result == "ok"
    assert u.result.session_id == "s1"
    assert u.result.num_turns == 2
    assert runner.failure(u, None) is None
    rec = u.record(5.0)
    assert rec["runner"] == "hermes"
    assert rec["tokens"] == {"input": 100, "cache_write": 10, "cache_read": 20, "output": 30}
    assert rec["api_turns"] == 2


def test_normalize_auth_failure_maps_to_exit_auth():
    u = hb._normalize(_fake_res(failed=True, final_response="401: missing or wrong API key"),
                      "m", hb._Accumulator())
    assert u.result.is_error
    fail = runner.failure(u, None)
    assert fail is not None and fail[0] == runner.EXIT_AUTH


def test_normalize_quota_failure_maps_to_exit_quota():
    u = hb._normalize(_fake_res(failed=True, final_response="429: rate limit"),
                      "m", hb._Accumulator())
    fail = runner.failure(u, None)
    assert fail is not None and fail[0] == runner.EXIT_QUOTA


def test_accumulator_maps_tool_names_back():
    acc = hb._Accumulator()
    acc.start("c1", "web_search", {"query": "x"})
    acc.complete("c1", "web_search", {"query": "x"}, "result")
    assert acc.calls[0]["tool"] == "WebSearch"  # search.py 過濾這個名字
    assert acc.tools["WebSearch"]["calls"] == 1


# --- runner.run / auth_check dispatch ---

def test_run_dispatches_to_hermes(hermes_env, monkeypatch):
    captured = {}

    def fake_run(prompt, **kw):
        captured.update(kw)
        captured["prompt"] = prompt
        return runner.Usage(), None, 0.1

    monkeypatch.setattr(hb, "run", fake_run)
    _usage, error, wall = runner.run("p", tools=["WebSearch"], max_turns=3,
                                     token="ignored", tag="search", model=runner.FAST_MODEL)
    assert error is None and wall == 0.1
    assert captured["prompt"] == "p"
    assert captured["tools"] == ["WebSearch"]
    assert captured["max_turns"] == 3
    assert captured["model"] == runner.FAST_MODEL  # claude 名直傳，由 hermes 後端映射


def test_auth_check_hermes_ok(hermes_env, monkeypatch, capsys):
    monkeypatch.setattr(hb, "probe", lambda: {"ok": True, "kind": "ok",
                                              "message": "驗證通過", "api_key_source": None})
    assert runner.auth_check() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["source"] == "hermes-config"


def test_auth_check_hermes_auth_failure(hermes_env, monkeypatch):
    monkeypatch.setattr(hb, "probe", lambda: {"ok": False, "kind": "auth",
                                              "message": "401", "api_key_source": None})
    assert runner.auth_check() == runner.EXIT_AUTH


def test_probe_shape(hermes_env, monkeypatch):
    ok_usage = runner.Usage()
    ok_usage.runner_label = "hermes"
    ok_usage.result = hb.HermesResult(is_error=False, subtype="success", errors=[],
                                      result="ok", session_id=None, num_turns=1,
                                      usage={}, total_cost_usd=None)
    monkeypatch.setattr(hb, "run", lambda *a, **kw: (ok_usage, None, 0.1))
    assert hb.probe()["ok"] is True

    bad_usage = runner.Usage()
    bad_usage.runner_label = "hermes"
    bad_usage.result = hb.HermesResult(is_error=True, subtype="error", errors=["401"],
                                       result=None, session_id=None, num_turns=0,
                                       usage={}, total_cost_usd=None)
    bad_usage.error = "authentication_failed"
    bad_usage.error_text = "401"
    monkeypatch.setattr(hb, "run", lambda *a, **kw: (bad_usage, None, 0.1))
    assert hb.probe()["kind"] == "auth"


# --- Usage.runner_label 相容 ---

def test_usage_record_default_label_is_sdk():
    assert runner.Usage().runner_label == "sdk"


# --- 直連 /chat/completions 輕量單輪路徑 ---

def test_run_chat_direct_success_and_json_fallback(monkeypatch):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    seen: list[dict] = []

    class MockServer(BaseHTTPRequestHandler):
        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append(req)
            if "response_format" in req:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b'{"error":"response_format unsupported"}')
                return
            body = json.dumps({
                "id": "chatcmpl-1",
                "choices": [{"message": {"content": '{"items": [1]}'}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 12,
                          "prompt_tokens_details": {"cached_tokens": 10}},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), MockServer)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("NEWSLETTER_LLM_BASE_URL", f"http://127.0.0.1:{port}/v1")
        monkeypatch.setenv("NEWSLETTER_LLM_API_KEY", "k-direct")
        monkeypatch.setenv("NEWSLETTER_LLM_MODEL", "Qwen4-35B-A3B")
        usage, err, _ = hb.run("extract json", tools=[], max_turns=2, token="", tag="kg", model=runner.FAST_MODEL)
    finally:
        srv.shutdown()
    assert err is None
    assert usage.runner_label == "chat"
    assert usage.result is not None and usage.result.result == '{"items": [1]}'
    assert usage.result.usage == {
        "input_tokens": 50, "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 10, "output_tokens": 12,
    }
    assert len(seen) == 2 and "response_format" in seen[0] and "response_format" not in seen[1]


@pytest.mark.parametrize(("status", "want_exit"), [(401, runner.EXIT_AUTH), (429, runner.EXIT_QUOTA)])
def test_run_chat_http_errors_classify(monkeypatch, status, want_exit):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class ErrServer(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(status)
            self.end_headers()
            self.wfile.write(b"err")

        def log_message(self, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), ErrServer)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("NEWSLETTER_LLM_BASE_URL", f"http://127.0.0.1:{port}/v1")
        monkeypatch.setenv("NEWSLETTER_LLM_API_KEY", "k-direct")
        usage, err, _ = hb.run_chat("p", json_mode=True)
    finally:
        srv.shutdown()
    assert err and str(status) in err
    fail = runner.failure(usage, err)
    assert fail is not None and fail[0] == want_exit


# --- stop_after：到點中斷 ---

def _agent_class(writes: bool):
    class FakeAgent:
        def __init__(self, **params):
            self.params, self.stopped = params, threading.Event()

        def interrupt(self):
            self.stopped.set()

        def run_conversation(self, user_message):
            self.params["tool_start_callback"]("c", "web_search", {"query": "x"})
            self.params["tool_complete_callback"]("c", "web_search", {"query": "x"}, "查到的事")
            if writes:
                self.params["stream_delta_callback"]("答案")
                time.sleep(0.3)
            else:
                self.stopped.wait(5)
            return _fake_res(interrupted=self.stopped.is_set())
    return FakeAgent


@pytest.mark.parametrize("writes", [False, True])
def test_stop_after_interrupts_unless_writing(hermes_env, monkeypatch, writes):
    monkeypatch.setattr(hb, "_load", lambda: (_agent_class(writes), object()))
    usage, error, wall = hb.run("p", tools=["WebSearch"], max_turns=3, token="", tag="ask",
                                on_message=lambda ev: None, stop_after=0.05)
    assert error is None and wall < 3
    assert usage.interrupted is not writes
    assert usage.tool_results == [{"tool": "WebSearch", "input": {"query": "x"}, "result": "查到的事"}]
