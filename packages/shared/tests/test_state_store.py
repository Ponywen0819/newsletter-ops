import json

from newsletter_shared import state_store


def test_state_store_roundtrip_and_file_migration(pg, tmp_path):
    """Postgres 狀態庫：feedback／kg_flags／seen／source_runs／metrics 讀寫、檔案匯入與匯出還原。"""
    uid1, uid2 = "a" * 16, "b" * 16
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "feedback.jsonl").write_text(
        json.dumps({"uid": uid1, "mark": "+", "source": "Reuters", "topic": "ai", "title": "T1",
                    "matched_keywords": ["gpu"]}) + "\n",
        encoding="utf-8",
    )
    (tmp_path / "state" / "kg_flags.jsonl").write_text(
        json.dumps({"uid": uid1, "flag": "wrong", "at": "2026-12-20T00:00:00Z"}) + "\n",
        encoding="utf-8",
    )
    (tmp_path / "state" / "seen.json").write_text(
        json.dumps({uid1: "2026-12-26T00:00:00+00:00", uid2: "2026-11-01T00:00:00+00:00"}),
        encoding="utf-8",
    )
    (tmp_path / "state" / "source_health.jsonl").write_text(
        json.dumps({"date": "2026-12-26", "sources": {"Reuters": {"fetched": 12, "curated": 3, "dropped": 1, "error": ""}}}) + "\n",
        encoding="utf-8",
    )

    counts = state_store.import_from_files(tmp_path)
    assert counts == {"feedback": 1, "kg_flags": 1, "seen": 2, "source_runs": 1}

    fb = state_store.read_feedback()
    assert fb[uid1]["mark"] == "+" and fb[uid1]["matched_keywords"] == ["gpu"]
    assert state_store.read_kg_flags() == {uid1: "wrong"}
    assert state_store.read_seen("2026-12-01") == {uid1: "2026-12-26T00:00:00+00:00"}
    runs = state_store.read_source_runs("2026-12-01")
    assert len(runs) == 1 and runs[0]["sources"]["Reuters"]["curated"] == 3

    state_store.append_metric({"ts": "2026-12-26T08:00:00Z", "stage": "curate", "run": "r1", "fetched": 12})
    # 匯出到另一個目錄確認可攜備份完整
    out_dir = tmp_path / "exported"
    exp = state_store.export_to_files(out_dir)
    assert exp == {"feedback": 1, "kg_flags": 1, "seen": 2, "source_runs": 1}
    assert (out_dir / "state" / "feedback.jsonl").is_file()
    assert json.loads((out_dir / "state" / "seen.json").read_text(encoding="utf-8"))[uid1] == "2026-12-26T00:00:00+00:00"
