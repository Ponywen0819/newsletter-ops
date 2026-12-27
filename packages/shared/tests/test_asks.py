"""追問：回答的 Markdown 解析（parse_markdown）與問答紀錄 state/asks.jsonl（asks.py）。"""
from newsletter_shared import asks
from newsletter_shared.report_data import parse_markdown, parse_report

ANSWER = """HBM 是**高頻寬記憶體**，見 [報導](https://a.example/1)。

## 背景

- 第一點，參考 [網路](https://b.example/2)
  - 子項目
- 第二點
"""


def test_parse_markdown_needs_no_headline_or_subject():
    out = parse_markdown(ANSWER)
    types = [b["type"] for b in out["blocks"]]
    assert types == ["paragraph", "heading", "list"]
    assert out["blocks"][2]["items"][0]["children"][0]["inline"]
    assert out["sources"] == [{"title": "報導", "url": "https://a.example/1"}, {"title": "網路", "url": "https://b.example/2"}]


def test_parse_markdown_empty():
    assert parse_markdown("") == {"blocks": [], "sources": []}


def test_parse_report_still_requires_headline():
    try:
        parse_report(ANSWER)
    except ValueError:
        pass
    else:
        raise AssertionError("parse_report 應該仍然要求今日頭條")


def test_append_and_read(tmp_path):
    assert asks.path(tmp_path) == tmp_path / "state" / "asks.jsonl"
    assert asks.read(tmp_path) == []
    asks.append(tmp_path, {"id": "a", "date": "2026-11-30", "question": "q1"})
    asks.append(tmp_path, {"id": "b", "date": "2026-12-01", "question": "q2"})
    asks.append(tmp_path, {"id": "c", "date": None, "question": "q3"})
    assert [r["id"] for r in asks.read(tmp_path)] == ["a", "b", "c"]
    assert [r["id"] for r in asks.read(tmp_path, date="2026-12-01")] == ["b"]


def test_read_skips_broken_lines(tmp_path):
    asks.append(tmp_path, {"id": "a", "date": "2026-12-01"})
    with asks.path(tmp_path).open("a", encoding="utf-8") as f:
        f.write("{壞掉\n\n[1, 2]\n")
    asks.append(tmp_path, {"id": "b", "date": "2026-12-01"})
    assert [r["id"] for r in asks.read(tmp_path)] == ["a", "b"]
