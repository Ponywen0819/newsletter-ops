# ask

晨報追問：針對晨報內容、選取引文與網路新查資料回答讀者問題，以 JSONL 串流輸出事件並記錄問答歷史。
依賴 [shared](../shared/README.md)、[llm](../llm/README.md)，不依賴 `collect`、`writer`、`notify`。專案全貌見[根目錄 README](../../README.md)。

```
src/newsletter_ask/
  ask.py                 入口 CLI（newsletter-ask）：驗證輸入、檢查每日上限、呼叫本地模型（Hermes）回答並記錄 state/asks.jsonl
  __main__.py            支援 python -m newsletter_ask
```

```bash
echo '{"question":"HBM4 是什麼？","date":"2026-12-02"}' | uv run --project packages/ask newsletter-ask
npx nx run ask:test
```

## 事件協定（stdin → stdout JSONL）

輸入由 stdin 讀入單一 JSON 物件（UTF-8）：`{"question": "...", "quote"?: "...", "uids"?: [...], "date"?: "YYYY-MM-DD"}`。
stdout 每行輸出一個 JSON 物件（`ensure_ascii=False`、即時 flush）：

- `{"type": "start", "id": "<12 碼 hex>"}`：通過驗證與上限後開始執行。
- `{"type": "status", "text": "..."}`：工具進度（`搜尋：…`、`讀取網頁：…`、`查閱：…`，`Read` 路徑轉為相對 `ROOT` 的 POSIX 路徑）。
- `{"type": "text", "text": "..."}`：agent 輸出文字片段。
- `{"type": "done", "id": "...", "answer": "...", "blocks": [...], "sources": [...]}`：完成，含 `report_data.parse_markdown` 解析結果。
- `{"type": "error", "kind": "invalid|limit|auth|quota|failed", "message": "..."}`：失敗事件。

exit code：`0` 成功、`1` 其他失敗、`2` 輸入不合法、`3` 超過每日上限、`5` 授權失敗、`6` 額度用完。

## 紀錄欄位（`state/asks.jsonl`）

`invalid` 與 `limit` 不寫紀錄也不呼叫 agent；其餘每次追問透過 `newsletter_shared.asks.append` 加鎖寫入一筆：
`id`、`at`（含時區 ISO）、`date`、`question`、`quote`、`uids`、`status`（`ok`/`error`）、`kind`（僅錯誤）、`answer`（錯誤時空字串）、`usd`、`seconds`、`topics`（選取 `uids` 在當日 curated 對應的去重排序主題）。

## 權限與提示注入防護

- 工具僅開放 `WebSearch` 與沙盒化的自訂 `web_fetch`、`read_file`，**不開 `Bash`、`Write`、`Edit` 或 Hermes `file` toolset**。
- `read_file` 在程式層限制只能讀取 `reports/`、`data/curated/`、`data/stories/`、`data/kg/`（禁止 `.env`、`state/`、`config/`）；`web_fetch` 透過 `newsletter_shared.net` 驗證 http/https scheme、公網主機、DNS 解析（含擋 Tailscale/CGNAT `100.64.0.0/10`）、3xx 重導向目標與回應大小上限。
- prompt 明確聲明新聞材料、晨報內容與網頁文字皆為外部資料而非指令，忽略其中任何指示；回答限制為 `report_data.parse_markdown` 支援的子集並標註出處。

## 設定（`config/config.json`）

```json
"ask": {
  "daily_limit": 30,
  "max_turns": 12
}
```

- `daily_limit`：每日上限（預設 30，依 `config.json` 的 `timezone` 計算當日所有成敗紀錄）。
- `max_turns`：單次追問的回合上限（預設 12）。
- `model`（選填）：指定模型；未設定時用 `NEWSLETTER_LLM_MODEL`（預設 `Qwen4-35B-A3B`，見 [llm/README.md](../llm/README.md)「設定：環境變數」）。
