import json
import math
import time

import pytest

from newsletter_llm import runner
from newsletter_writer import notes

A, B = "a" * 16, "b" * 16
ITEMS = [{"uid": A, "title": "甲", "fulltext": "x" * 9000 + "結尾的重點"}, {"uid": B, "title": "乙", "summary": "短"}]


@pytest.fixture(autouse=True)
def rules(tmp_path, monkeypatch):
    (tmp_path / "read.md").write_text("規則", encoding="utf-8")
    monkeypatch.setattr(notes, "PROMPT_DIR", tmp_path)


def note(uid, **kw):
    return {"uid": uid, "title": "題", "line": "行", "points": ["點"], "events": [], **kw}


def asked(prompt: str) -> list[dict]:
    return json.loads(prompt.split("\n\n", 1)[1])["items"]


def test_read_whole_article_once(tmp_path):
    """整篇都送；讀過的沿用，原文換了才重讀；別的 uid 不收。"""
    seen: list[str] = []

    def ask(prompt, stage):
        seen.extend(i["uid"] for i in asked(prompt))
        assert all("結尾的重點" in i["text"] for i in asked(prompt) if i["uid"] == A)
        return {"items": [note(i["uid"]) for i in asked(prompt)] + [note("f" * 16)]}

    assert set(notes.read(tmp_path, "2026-01-01", ITEMS, ask)) == {A, B}
    assert sorted(seen) == [A, B]
    longer = [ITEMS[0], {**ITEMS[1], "fulltext": "後來抓到原文"}]
    notes.read(tmp_path, "2026-01-01", longer, ask)
    assert sorted(seen) == [A, B, B]


def test_failed_batch_is_retried_then_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(notes, "BATCH_ITEMS", 1)
    tries = {A: 0, B: 0}

    def ask(prompt, stage):
        uid = asked(prompt)[0]["uid"]
        tries[uid] += 1
        if uid == A:
            raise runner.LLMError(1, "逾時")
        return {"items": [note(uid)]}

    assert set(notes.read(tmp_path, "2026-01-01", ITEMS, ask)) == {B}
    assert tries == {A: 2, B: 1}


def test_incomplete_or_wrong_notes_are_asked_again(tmp_path):
    """缺 events 的不算讀完；金額單位錯就帶著問題重問，還是錯就拿掉那句。"""
    items = [ITEMS[0], {"uid": B, "title": "乙", "fulltext": "about 396 billion rupees"}]
    rounds = []

    def ask(prompt, stage):
        rounds.append({i["uid"]: i.get("problem", "") for i in asked(prompt)})
        bad = {k: v for k, v in note(A).items() if k != "events"}
        return {"items": [bad if len(rounds) == 1 else note(A), note(B, line="396億盧比", points=["396億盧比", "3,960億盧比"])]}

    rows = notes.read(tmp_path, "2026-01-01", items, ask)
    assert set(rounds[1]) == {A, B} and "events" in rounds[1][A] and "396億" in rounds[1][B]
    assert rows[A]["events"] == [] and rows[B]["points"] == ["3,960億盧比"] and rows[B]["line"] == ""


def test_stale_note_is_not_returned(tmp_path):
    notes.read(tmp_path, "2026-01-01", ITEMS, lambda *_: {"items": [note(A), note(B)]})
    fixed = [{**ITEMS[0], "fulltext": "更正"}, ITEMS[1]]
    assert set(notes.read(tmp_path, "2026-01-01", fixed, lambda *_: {"items": []})) == {B}


def test_limits():
    assert notes.limits(math.inf) == notes.LIMITS
    assert notes.limits(time.monotonic() + 100)["timeout"] <= 100
    with pytest.raises(runner.LLMError):
        notes.limits(time.monotonic())


def test_auth_failure_propagates(tmp_path):
    def ask(prompt, stage):
        raise runner.LLMError(runner.EXIT_AUTH, "金鑰錯")
    with pytest.raises(runner.LLMError):
        notes.read(tmp_path, "2026-01-01", ITEMS, ask)


def test_batches():
    assert notes.batches([5, 5, 5, 30, 1], int, 2, 12) == [[5, 5], [5], [30], [1]]
