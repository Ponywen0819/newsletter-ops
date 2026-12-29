import json

import pytest

from newsletter_llm import hermes_backend, runner
from newsletter_llm.runner import (
    EXIT_AUTH, EXIT_HINT, EXIT_QUOTA, FAST_MODEL, Auth, Usage, ask_json, failure,
    log_usage, main, parse_json_object, pick_auth, ready, run, unavailable_hint,
)

SECRET = "«redacted:sk-…»" + "Qw7" * 12


def make_result(**over) -> hermes_backend.HermesResult:
    """後端中性的結果物件（取代舊版 SDK 的 ResultMessage）。"""
    base = {"is_error": False, "subtype": "success", "errors": [], "result": "ok",
            "session_id": "s", "num_turns": 1, "usage": {}, "total_cost_usd": None}
    base.update(over)
    return hermes_backend.HermesResult(**base)


def failed_usage(error: str | None = None, text: str = "", http: int | None = None) -> Usage:
    u = Usage()
    u.error = error
    u.error_text = text
    u.result = make_result(is_error=True, subtype="error",
                           errors=[text] if text else [], result=None, api_error_status=http)
    return u


# --- Auth dataclass ---


def test_auth_dataclass():
    auth = Auth("hermes-config")
    assert auth.source == "hermes-config" and auth.token == ""  # token 預設空字串
    assert "token" not in repr(auth)  # repr 不洩漏 token
    assert Auth("a", "t1") == Auth("a", "t1") and Auth("a") != Auth("b")
    with pytest.raises(AttributeError):
        auth.source = "other"  # frozen


# --- run()：一律委派 hermes_backend.run ---


def test_run_delegates_to_hermes_backend(monkeypatch):
    captured: dict = {}

    def fake_run(prompt, **kw):
        captured.update(kw)
        captured["prompt"] = prompt
        return Usage(), None, 0.1

    monkeypatch.setattr(hermes_backend, "run", fake_run)
    usage, error, wall = run("p", tools=["WebSearch"], max_turns=3, token="ignored", tag="search",
                             on_message=None, system_prompt="規則", custom_tools=[{"name": "x"}],
                             model=FAST_MODEL)
    assert usage is not None and error is None and wall == 0.1
    assert captured == {"prompt": "p", "tools": ["WebSearch"], "max_turns": 3, "token": "ignored",
                        "tag": "search", "on_message": None, "system_prompt": "規則",
                        "custom_tools": [{"name": "x"}], "model": FAST_MODEL}


def test_run_forwards_options_and_callback(monkeypatch):
    seen: list = []

    def fake_run(prompt, *, on_message=None, **kw):
        on_message("hello")
        return Usage(), None, 0.0

    monkeypatch.setattr(hermes_backend, "run", fake_run)
    run("p", tools=[], max_turns=1, token="", tag="t", on_message=seen.append, temperature=0.2)
    assert seen == ["hello"]  # on_message 原樣傳給後端；其餘 options 走 **options


# --- ready() / unavailable_hint() ---


def test_ready_reflects_hermes_availability(monkeypatch):
    monkeypatch.setattr(hermes_backend, "available", lambda: True)
    assert ready() is True
    monkeypatch.setattr(hermes_backend, "available", lambda: False)
    assert ready() is False


def test_unavailable_hint_is_hermes_specific():
    hint = unavailable_hint()
    assert "hermes-agent" in hint and "NEWSLETTER_LLM_API_KEY" in hint
    assert "claude-agent-sdk" not in hint and "OAuth" not in hint


# --- pick_auth ---


def test_pick_auth_ok(monkeypatch):
    monkeypatch.setenv("NEWSLETTER_LLM_API_KEY", "k")
    auth = pick_auth("kg")
    assert isinstance(auth, Auth)
    assert auth.source == "hermes-config" and auth.token == ""  # run() 會忽略它


def test_pick_auth_missing_key(monkeypatch, capsys):
    monkeypatch.delenv("NEWSLETTER_LLM_API_KEY", raising=False)
    assert pick_auth("kg") is None
    assert "NEWSLETTER_LLM_API_KEY" in capsys.readouterr().err


# --- auth_check() ---


@pytest.mark.parametrize(("result", "want"), [
    ({"ok": True, "kind": "ok", "message": "驗證通過"}, 0),
    ({"ok": False, "kind": "auth", "message": "401"}, EXIT_AUTH),
    ({"ok": False, "kind": "quota", "message": "429"}, EXIT_QUOTA),
    ({"ok": False, "kind": "other", "message": "boom"}, 1),
])
def test_auth_check_exit_codes(monkeypatch, capsys, result, want):
    """--auth-check：stdout 一行 JSON；exit code 對應 0／5／6／1。"""
    monkeypatch.setattr(hermes_backend, "probe", lambda: result)
    code = runner.auth_check()
    cap = capsys.readouterr()
    assert code == want
    assert json.loads(cap.out) == {**result, "source": "hermes-config"}


def test_auth_check_reports_probe_message(monkeypatch):
    monkeypatch.setattr(hermes_backend, "probe",
                        lambda: {"ok": False, "kind": "auth", "message": "missing or wrong API key"})
    assert runner.auth_check() == EXIT_AUTH


# --- main() ---


def test_main_auth_check(monkeypatch, capsys):
    monkeypatch.setattr(hermes_backend, "available", lambda: True)
    monkeypatch.setattr(hermes_backend, "probe",
                        lambda: {"ok": True, "kind": "ok", "message": "驗證通過"})
    assert main(["--auth-check"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_main_not_ready(monkeypatch, capsys):
    monkeypatch.setattr(hermes_backend, "available", lambda: False)
    assert main(["--auth-check"]) == 2
    assert "hermes-agent" in capsys.readouterr().err


def test_main_without_flag_prints_usage(monkeypatch, capsys):
    monkeypatch.setattr(hermes_backend, "available", lambda: True)
    assert main([]) == 2
    assert "--auth-check" in capsys.readouterr().err


# --- Usage.record / failure 分類 ---


def test_usage_record():
    u = Usage()
    u.runner_label = "hermes"
    u.result = make_result(num_turns=3, total_cost_usd=0.5,
                           usage={"input_tokens": 5, "cache_creation_input_tokens": 7,
                                  "cache_read_input_tokens": 100, "output_tokens": 9})
    u.tools = {"WebSearch": {"calls": 1, "seconds": 8.0}}
    u.calls = [{"tool": "WebSearch", "input": {"query": "x"}}]
    u.models = {"m": 1}
    rec = u.record(30.0)
    assert rec["tokens"] == {"input": 5, "cache_write": 7, "cache_read": 100, "output": 9}
    assert rec["tools"] == {"WebSearch": {"calls": 1, "seconds": 8.0}}
    assert u.calls == [{"tool": "WebSearch", "input": {"query": "x"}}]
    assert rec["models"] == {"m": 1} and rec["api_turns"] == 3 and rec["total_cost_usd"] == 0.5
    assert rec["tool_seconds"] == 8.0 and rec["non_tool_seconds"] == 22.0 and rec["runner"] == "hermes"
    assert failure(u, None) is None


def test_failure_kinds():
    """授權失敗與額度用完要和一般失敗分開（對應 exit 5／6）。"""
    u = failed_usage("authentication_failed", "401: missing or wrong API key", 401)
    assert u.failure_kind() == "auth" and "401" in u.error_text
    assert failure(u, None)[:2] == (EXIT_AUTH, "auth_failed")
    assert failed_usage(None, http=401).failure_kind() == "auth"
    assert failed_usage("rate_limit").failure_kind() == "quota"
    assert failed_usage("billing_error").failure_kind() == "quota"
    assert failure(failed_usage(None, http=429), None)[:2] == (EXIT_QUOTA, "quota_exhausted")
    assert failed_usage(None, http=403).failure_kind() == "other"  # 代理或沙箱擋網路也是 403，不能叫人改金鑰
    assert failed_usage("server_error", http=529).failure_kind() == "other"
    assert failed_usage(None).failure_kind() == "other"
    assert failure(Usage(), "boom")[:2] == (1, "agent_failed")
    # 失敗訊息指向本地端設定，不再是 OAuth token
    reason = failure(failed_usage("authentication_failed", "401"), None)[2]
    assert "NEWSLETTER_LLM_API_KEY" in reason and SECRET not in reason


def test_exit_hint_is_backend_neutral():
    assert EXIT_HINT[EXIT_AUTH] and EXIT_HINT[EXIT_QUOTA]
    assert "claude" not in (EXIT_HINT[EXIT_AUTH] + EXIT_HINT[EXIT_QUOTA]).lower()
    assert failure(Usage(), None)[2].startswith("沒有收到結果")


# --- log_usage ---


def test_log_usage_records_metrics(monkeypatch, capsys):
    recorded: list[tuple[str, dict]] = []
    monkeypatch.setattr(runner.metrics, "record", lambda stage, **kw: recorded.append((stage, kw)))
    u = Usage()
    u.runner_label = "hermes"
    u.result = make_result(num_turns=2, total_cost_usd=0.01,
                           usage={"input_tokens": 10, "output_tokens": 5})
    log_usage(u, 1.5, "ok", "search", "search")
    assert recorded == [("search", {**u.record(1.5), "status": "ok"})]
    err = capsys.readouterr().err
    assert "[search] ok turns=2" in err and "est_usd=$0.01" in err and "tokens in=10 out=5" in err


def test_log_usage_without_cost(monkeypatch, capsys):
    monkeypatch.setattr(runner.metrics, "record", lambda stage, **kw: None)
    u = Usage()
    u.result = make_result()
    log_usage(u, 0.5, "ok", "kg", "kg")
    assert "est_usd=-" in capsys.readouterr().err


# --- parse_json_object() 與 ask_json() ---


def test_parse_json_object(monkeypatch):
    assert FAST_MODEL == "claude-haiku-5-5"  # hermes 後端會映射到本地模型，呼叫端不用改
    assert parse_json_object('好的\n```json\n{"a": 1, "b": {"c": 2}}\n```\n完') == {"a": 1, "b": {"c": 2}}
    for bad in ("沒有", "", "} {"):
        with pytest.raises(ValueError, match="回覆裡沒有 JSON 物件"):
            parse_json_object(bad)
    with pytest.raises(ValueError):
        parse_json_object("{bad json}")
    monkeypatch.setattr(json, "loads", lambda _: [1, 2])
    with pytest.raises(ValueError, match="回覆不是 JSON 物件"):
        parse_json_object("{}")


def _reply_usage(text: str | None) -> Usage:
    u = Usage()
    u.runner_label = "hermes"
    u.result = make_result(result=text, total_cost_usd=0.01,
                           usage={"input_tokens": 10, "output_tokens": 5})
    return u


def test_ask_json_ok(monkeypatch, capsys):
    recorded: list[tuple[str, dict]] = []
    monkeypatch.setattr(runner.metrics, "record", lambda stage, **kw: recorded.append((stage, kw)))

    def fake_run(prompt, *, tools, max_turns, token, tag, **options):
        assert prompt == "請回 JSON" and tools == [] and max_turns == 2
        assert token == "tok" and tag == "kg" and options == {"model": FAST_MODEL, "timeout": 9}
        return _reply_usage('前言 {"items": [1, 2]} 後語'), None, 1.5

    monkeypatch.setattr(runner, "run", fake_run)
    assert ask_json("請回 JSON", token="tok", stage="kg_extract", tag="kg", timeout=9) == {"items": [1, 2]}
    assert len(recorded) == 1
    stage, rec = recorded[0]
    assert stage == "kg_extract" and rec["status"] == "ok" and rec["runner"] == "hermes" and rec["seconds"] == 1.5
    assert "[kg] ok turns=1" in capsys.readouterr().err


def test_ask_json_failure_and_bad_json(monkeypatch):
    """有結果的失敗照記用量再拋 RuntimeError；沒結果不記用量直接拋；回覆非 JSON 記完 ok 後拋 ValueError。"""
    recorded: list[tuple[str, str]] = []
    monkeypatch.setattr(runner.metrics, "record", lambda stage, **kw: recorded.append((stage, kw["status"])))

    monkeypatch.setattr(runner, "run",
                        lambda *a, **k: (failed_usage("rate_limit", "429 quota", 429), None, 0.5))
    with pytest.raises(RuntimeError, match="額度用完"):
        ask_json("p", token="tok", stage="cluster", tag="cluster", model="m", max_turns=3)
    assert recorded == [("cluster", "quota_exhausted")]

    monkeypatch.setattr(runner, "run", lambda *a, **k: (Usage(), "RuntimeError: boom", 0.2))
    with pytest.raises(RuntimeError, match=r"沒有收到結果.*boom"):
        ask_json("p", token="tok", stage="cluster", tag="cluster")
    assert len(recorded) == 1  # usage.result 為 None 時不呼叫 log_usage

    monkeypatch.setattr(runner, "run", lambda *a, **k: (_reply_usage("沒有大括號"), None, 0.3))
    with pytest.raises(ValueError, match="回覆裡沒有 JSON 物件"):
        ask_json("p", token="tok", stage="kg_relate", tag="kg")
    assert recorded[-1] == ("kg_relate", "ok")
