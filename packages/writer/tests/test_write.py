import json
import os
from datetime import datetime
from unittest import mock

import pytest

from newsletter_llm import runner
from newsletter_shared import metrics
from newsletter_writer import kg, stories, write
from newsletter_writer.write import coverage, main

GOOD = "> **今日頭條：** x\n<!-- subject: s -->\n"


def test_coverage(tmp_path):
    root, stamp = tmp_path, "2026-01-01"
    (root / "data" / "curated").mkdir(parents=True)
    (root / "reports").mkdir()
    a, b, c, d = (x * 16 for x in "abcd")
    (root / "data" / "curated" / f"{stamp}.json").write_text(
        json.dumps({"items": [{"uid": a}, {"uid": b}], "near_misses": [{"uid": d}]}), encoding="utf-8")
    (root / "reports" / f"{stamp}.md").write_text(
        GOOD + "\n## 段\n\n" + "".join(f"- 項\n<!-- mark:    uid={u} -->\n" for u in (a, c, d)), encoding="utf-8")
    assert coverage(root, stamp) == ([b], [c], [d])


@pytest.fixture
def setup(tmp_path, monkeypatch):
    stamp = f"{datetime.now(metrics.TZ):%Y-%m-%d}"
    (tmp_path / "data" / "curated").mkdir(parents=True)
    (tmp_path / "reports").mkdir()
    for day in (stamp, "2026-01-05"):
        (tmp_path / "data" / "curated" / f"{day}.json").write_text(json.dumps({"items": [{"uid": "a" * 16}]}), encoding="utf-8")
    monkeypatch.setenv("NEWSLETTER_LLM_API_KEY", "test-key")
    monkeypatch.setattr(runner, "ready", lambda: True)  # 測試環境沒裝 hermes-agent，隔離可用性檢查
    monkeypatch.setattr(write, "ROOT", tmp_path)
    monkeypatch.setattr(metrics, "record", lambda *a, **k: None)
    for module, name in ((write.notes, "read"), (kg, "prepare"), (stories, "prepare")):
        monkeypatch.setattr(module, name, mock.Mock(return_value={}))
    return tmp_path, stamp


def run_main(monkeypatch, capsys, result, argv=(), complete=True):
    monkeypatch.setattr(write.compose, "compose", mock.Mock(side_effect=[result if isinstance(result, Exception) else (result, complete)]))
    code = main(list(argv))
    cap = capsys.readouterr()
    assert cap.out == ""
    return code, cap.err


def test_main_ok(setup, monkeypatch, capsys):
    root, stamp = setup
    code, err = run_main(monkeypatch, capsys, GOOD)
    assert code == 0 and "漏掉 1 則" in err and "1 則沒有筆記" in err
    assert (root / "reports" / f"{stamp}.md").read_text(encoding="utf-8") == GOOD
    assert kg.prepare.call_args.args[:3] == (stamp, "", root) and kg.prepare.call_args.args[4] == {}  # 沿用讀好的筆記
    stories.prepare.assert_called_once_with(stamp, root)


def test_main_incomplete(setup, monkeypatch, capsys):
    """專題全部寫失敗：報告照寫，但回失敗讓排程重跑。"""
    root, stamp = setup
    assert run_main(monkeypatch, capsys, GOOD, complete=False)[0] == 1
    assert (root / "reports" / f"{stamp}.md").exists()


def test_main_date(setup, monkeypatch, capsys):
    """--date：重寫指定那天；測試區比較改寫結果用。"""
    assert run_main(monkeypatch, capsys, GOOD, ["--date", "2026-01-05"])[0] == 0
    assert (setup[0] / "reports" / "2026-01-05.md").exists()
    with pytest.raises(SystemExit) as exc:
        main(["--date", "2026/01/05"])
    assert exc.value.code == 2


@pytest.mark.parametrize("result, code", [
    ("# 沒有 subject 也沒有今日頭條\n", 4), (ValueError("選題不能用"), 1), (runner.LLMError(1, "x"), 1),
    (runner.LLMError(runner.EXIT_AUTH, "x"), 5), (runner.LLMError(runner.EXIT_QUOTA, "x"), 6)])
def test_main_failure_keeps_old_report(setup, monkeypatch, capsys, result, code):
    root, stamp = setup
    old = root / "reports" / f"{stamp}.md"
    old.write_text("舊報告", encoding="utf-8")
    assert run_main(monkeypatch, capsys, result)[0] == code
    assert old.read_text(encoding="utf-8") == "舊報告"


def test_main_nothing_to_write(setup, monkeypatch, capsys):
    root, stamp = setup
    (root / "data" / "curated" / f"{stamp}.json").write_text('{"items": []}', encoding="utf-8")
    assert run_main(monkeypatch, capsys, GOOD)[0] == 3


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
