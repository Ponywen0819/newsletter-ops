import json
import os
import time
from datetime import datetime
from unittest import mock

import pytest

from newsletter_llm import hermes_backend, runner
from newsletter_shared import metrics
from newsletter_writer import kg, stories, write
from newsletter_writer.write import TOOLS, check_format, coverage, main, report_check, report_check_tool, verify

GOOD = "> **今日頭條：** x\n<!-- subject: s -->\n"
SECRET = "sk-ant-oat01-" + "Qw7" * 12


def test_verify_and_coverage(tmp_path):
    root, stamp, now = tmp_path, "2026-01-01", time.time()
    (root / "data" / "curated").mkdir(parents=True)
    (root / "reports").mkdir()
    curated, report = root / "data" / "curated" / f"{stamp}.json", root / "reports" / f"{stamp}.md"
    assert "找不到" in verify(root, stamp, now)
    curated.write_text('{"items": []}', encoding="utf-8")
    assert "沒有收錄" in verify(root, stamp, now)
    curated.write_text('{"items": [{"uid": "x"}]}', encoding="utf-8")
    assert "沒有產出" in verify(root, stamp, now)
    report.write_text("# 報告", encoding="utf-8")
    os.utime(report, (now - 100, now - 100))
    assert "舊檔" in verify(root, stamp, now)
    os.utime(report, (now + 1, now + 1))
    assert verify(root, stamp, now) is None
    assert "格式不符" in check_format(root, stamp)
    report.write_text(GOOD, encoding="utf-8")
    assert check_format(root, stamp) is None and report_check(root, stamp) is None
    assert "找不到" in report_check(root, "2026-01-02")
    a, b, c = "a" * 16, "b" * 16, "c" * 16
    curated.write_text(json.dumps({"items": [{"uid": a}, {"uid": b}], "near_misses": [{"uid": "d" * 16}]}), encoding="utf-8")
    report.write_text(f"{GOOD}\n## 段\n\n- 一\n<!-- mark:    uid={a} -->\n"
                      f"- 二\n<!-- mark:    uid={c} -->\n- 三\n<!-- mark:    uid={'d' * 16} -->\n", encoding="utf-8")
    assert coverage(root, stamp) == ([b], [c], ["d" * 16])


def test_no_network_tools():
    assert not {"WebSearch", "WebFetch", "Bash"} & set(TOOLS)  # 上網是 collect 的事；原文不受信任，不給 Bash


def test_sandboxed_file_tools(tmp_path):
    """read_file／write_file 沙盒：不給讀 .env／state/／程式碼，只給寫 reports/<stamp>.md。"""
    (tmp_path / "data" / "curated").mkdir(parents=True)
    (tmp_path / "data" / "curated" / "2026-01-01.json").write_text('{"items": []}', encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "feedback.jsonl").write_text("{}", encoding="utf-8")

    rf = write.read_file_tool(tmp_path)["handler"]
    wf = write.write_file_tool(tmp_path, "2026-01-01")["handler"]
    assert '{"items": []}' in rf({"file_path": "data/curated/2026-01-01.json"})
    assert "拒絕" in rf({"file_path": ".env"})
    assert "拒絕" in rf({"file_path": "state/feedback.jsonl"})
    assert "拒絕" in rf({"file_path": "../.env"})
    assert "拒絕" in wf({"file_path": "config/config.json", "content": "x"})
    assert "拒絕" in wf({"file_path": "reports/2026-01-02.md", "content": "x"})
    assert "已寫入" in wf({"file_path": "reports/2026-01-01.md", "content": GOOD})
    assert (tmp_path / "reports" / "2026-01-01.md").read_text(encoding="utf-8") == GOOD


def test_report_check_tool(tmp_path):
    """自訂工具：handler 收 args dict、回字串；報告合格回 ok，缺檔或格式錯回原因。"""
    tool = report_check_tool(tmp_path, "2026-01-01")
    assert tool["name"] == "report_check"
    assert "2026-01-01.md" in tool["description"]
    assert tool["parameters"] == {"type": "object", "properties": {}}
    handler = tool["handler"]
    assert "找不到" in handler({})  # 報告還沒產出
    (tmp_path / "reports").mkdir()
    (tmp_path / "reports" / "2026-01-01.md").write_text("# 沒有 subject 也沒有今日頭條\n", encoding="utf-8")
    assert "格式不符" in handler({})  # 有檔案但格式不對
    (tmp_path / "reports" / "2026-01-01.md").write_text(GOOD, encoding="utf-8")
    assert handler({}) == "ok"  # 合格


def test_load_skill_prompt(tmp_path, monkeypatch):
    """規則檔讀進來經系統提示注入（取代原本的 Skill 工具）；檔案不見時 SystemExit 給清楚訊息。"""
    assert write.PROMPT_PATH.name == "news-digest.md"
    assert write.load_skill_prompt().strip()  # 隨包附帶的規則檔非空
    monkeypatch.setattr(write, "PROMPT_PATH", tmp_path / "no-such-rules.md")
    with pytest.raises(SystemExit) as exc:
        write.load_skill_prompt()
    assert "news-digest" in str(exc.value)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    stamp = f"{datetime.now(metrics.TZ):%Y-%m-%d}"
    (tmp_path / "data" / "curated").mkdir(parents=True)
    (tmp_path / "reports").mkdir()
    (tmp_path / "data" / "curated" / f"{stamp}.json").write_text('{"items": [{"uid": "x"}]}', encoding="utf-8")
    for k in list(os.environ):
        monkeypatch.delenv(k)
    monkeypatch.setenv("NEWSLETTER_LLM_BACKEND", "hermes")
    monkeypatch.setenv("NEWSLETTER_LLM_API_KEY", "test-…-key")  # hermes 沒有 OAuth，只驗證本地端設定
    monkeypatch.setattr(runner, "ready", lambda: True)  # 測試環境沒裝 hermes-agent，隔離可用性檢查
    monkeypatch.setattr(write, "ROOT", tmp_path)
    monkeypatch.setattr(metrics, "record", lambda *a, **k: None)
    prepare = mock.Mock()
    monkeypatch.setattr(kg, "prepare", prepare)
    monkeypatch.setattr(stories, "prepare", mock.Mock())
    return tmp_path, stamp, prepare


def run_main(setup, monkeypatch, capsys, written: str | None, date: str | None = None):
    """main() 在 agent 成功之後依序驗收：報告有更新（exit 3）、格式正確（exit 4）；stdout 一律是空的。
    date：用 --date 重寫那天（setup 的 curated 也會複製一份到那天）。"""
    root, stamp, prepare = setup
    if date is not None:
        (root / "data" / "curated" / f"{date}.json").write_text('{"items": [{"uid": "x"}]}', encoding="utf-8")
        stamp = date
    result = hermes_backend.HermesResult(is_error=False, subtype="success", errors=[], result="ok",
                                         session_id="s", num_turns=1, total_cost_usd=0.1,
                                         usage={"input_tokens": 1, "output_tokens": 1})

    def fake_run(prompt, *, tools, max_turns, token, tag, system_prompt=None, custom_tools=None,  # noqa: PLR0913
                 **options):
        assert tools == TOOLS == ["Read", "Write", "Edit"]  # 規則經系統提示注入，不用 Skill 工具
        assert token == "" and tag == "writer"  # hermes 沒有 OAuth：token 是空字串，run() 會忽略
        assert not {"allowed_tools", "disallowed_tools", "mcp_servers"} & set(options)  # 不走 SDK 權限與 MCP server
        assert isinstance(system_prompt, str) and system_prompt.strip()  # news-digest 規則經系統提示注入
        assert isinstance(custom_tools, list) and [ct["name"] for ct in custom_tools] == [
            "report_check", "read_file", "write_file"]
        assert f"今天（{stamp}）" in prompt
        if written is not None:
            (root / "reports" / f"{stamp}.md").write_text(written, encoding="utf-8")
        usage = runner.Usage()
        usage.runner_label = "hermes"
        usage.result = result  # hermes 後端直接設 result（不走 feed() 的 SDK 型別檢查）
        return usage, None, 1.0
    monkeypatch.setattr(runner, "run", fake_run)
    code = main([] if date is None else ["--date", date])
    prepare.assert_called_once_with(stamp, "")  # 寫報告前先產生 KG 背景（hermes 沒有 token 概念）
    stories.prepare.assert_called_once_with(stamp, root)  # 再串成專題素材
    cap = capsys.readouterr()
    return code, cap.out, cap.err


def test_main_ok(setup, monkeypatch, capsys):
    code, out, err = run_main(setup, monkeypatch, capsys, GOOD)
    assert (code, out) == (0, "") and "漏掉 1 則" in err


def test_main_date(setup, monkeypatch, capsys):
    """--date：重寫指定那天（KG 背景、提示、驗收都用那天）；測試區比較改寫結果用。"""
    root = setup[0]
    code, out, _ = run_main(setup, monkeypatch, capsys, GOOD, date="2026-01-05")
    assert (code, out) == (0, "") and (root / "reports" / "2026-01-05.md").exists()
    with pytest.raises(SystemExit) as exc:
        main(["--date", "2026/01/05"])
    assert exc.value.code == 2


def test_main_bad_format(setup, monkeypatch, capsys):
    code, out, err = run_main(setup, monkeypatch, capsys, "# 沒有 subject 也沒有今日頭條\n")
    assert (code, out) == (4, "") and "格式不符" in err


def test_main_no_report(setup, monkeypatch, capsys):
    """agent 回報成功，卻沒寫報告。"""
    code, out, err = run_main(setup, monkeypatch, capsys, None)
    assert (code, out) == (3, "") and "沒有產出" in err


def test_main_not_ready(monkeypatch, capsys):
    """後端不可用：印提示後 exit 2，不揀認證也不呼叫 agent。"""
    monkeypatch.setattr(runner, "ready", lambda: False)
    monkeypatch.setattr(runner, "unavailable_hint", lambda: "hermes-agent 未安裝")

    def boom(*a, **k):
        raise AssertionError("不該呼叫")
    monkeypatch.setattr(runner, "pick_auth", boom)
    monkeypatch.setattr(runner, "run", boom)
    assert main([]) == 2
    assert "hermes-agent 未安裝" in capsys.readouterr().err


def test_main_no_auth(monkeypatch):
    """hermes 設定不全（缺 API key）：pick_auth 回 None，環境問題，不呼叫 agent。"""
    for k in list(os.environ):
        monkeypatch.delenv(k)
    monkeypatch.setenv("NEWSLETTER_LLM_BACKEND", "hermes")
    monkeypatch.setattr(runner, "ready", lambda: True)

    def boom(*a, **k):
        raise AssertionError("不該呼叫")
    monkeypatch.setattr(runner, "run", boom)
    assert main([]) == 2
