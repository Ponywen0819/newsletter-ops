import json

import pytest

from newsletter_llm import runner
from newsletter_writer import notes

A, B = "a" * 16, "b" * 16
ITEMS = [{"uid": A, "title": "甲", "fulltext": "x" * 9000 + "結尾的重點"}, {"uid": B, "title": "乙", "summary": "短"}]


@pytest.fixture(autouse=True)
def rules(tmp_path, monkeypatch):
    (tmp_path / "read.md").write_text("規則", encoding="utf-8")
    monkeypatch.setattr(notes, "PROMPT_DIR", tmp_path)


def asked(prompt: str) -> list[dict]:
    return json.loads(prompt.split("\n\n", 1)[1])["items"]


def test_read_whole_article_once(tmp_path):
    """整篇都送；讀過的沿用，原文變長才重讀；別的 uid 不收。"""
    seen: list[str] = []

    def ask(prompt, stage):
        seen.extend(i["uid"] for i in asked(prompt))
        assert all("結尾的重點" in i["text"] for i in asked(prompt) if i["uid"] == A)
        return {"items": [{"uid": i["uid"], "points": ["p"]} for i in asked(prompt)] + [{"uid": "f" * 16}]}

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
        return {"items": [{"uid": uid}]}

    assert set(notes.read(tmp_path, "2026-01-01", ITEMS, ask)) == {B}
    assert tries == {A: 2, B: 1}


def test_auth_failure_propagates(tmp_path):
    def ask(prompt, stage):
        raise runner.LLMError(runner.EXIT_AUTH, "金鑰錯")
    with pytest.raises(runner.LLMError):
        notes.read(tmp_path, "2026-01-01", ITEMS, ask)


def test_batches():
    assert notes.batches([5, 5, 5, 30, 1], int, 2, 12) == [[5, 5], [5], [30], [1]]
