from newsletter_shared import source_health


def test_source_health_record_and_classify(tmp_path):
    path = tmp_path / "source_health.jsonl"
    for day in ("2026-12-20", "2026-12-21", "2026-12-22"):
        source_health.record_run(
            day,
            fetched={"GoodFeed": 10, "NoisyFeed": 10, "DeadFeed": 0, "EmptyFeed": 0},
            curated={"GoodFeed": 3, "NoisyFeed": 0},
            dropped={},
            errors={"DeadFeed": "HTTP 503"},
            all_sources=["GoodFeed", "NoisyFeed", "DeadFeed", "EmptyFeed"],
            path=path,
        )
    fb = {
        f"u{i}": {"uid": f"u{i}", "mark": "+", "source": "GoodFeed"} for i in range(4)
    }
    rows = source_health.summarize(path, feedback_rows=fb, days=30, today_str="2026-12-27")
    by_name = {r["name"]: r for r in rows}
    assert by_name["DeadFeed"]["status"] == "failing"
    assert by_name["DeadFeed"]["consecutive_errors"] == 3
    assert by_name["EmptyFeed"]["status"] == "silent"
    assert by_name["NoisyFeed"]["status"] == "low_snr"
    assert by_name["GoodFeed"]["status"] == "healthy"
    assert by_name["GoodFeed"]["curated_rate"] == 0.3
    assert by_name["GoodFeed"]["approval_rate"] == 1.0
    # 異常來源排在 healthy 前面
    assert rows[0]["name"] == "DeadFeed"
    assert rows[-1]["name"] == "GoodFeed"
