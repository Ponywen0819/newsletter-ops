# web-server

晨報網頁的後端（`newsletter-web`）：JSON API（`/api/*`）＋提供前端 [web-ui](../web-ui/README.md) 的建置結果 `apps/web-ui/dist`；有用／沒用寫進 `feedback.jsonl`；`/auth` 貼 OAuth token。標準庫，無登入。專案全貌見[根目錄 README](../../README.md)。

頁面全由前端畫，兩邊的合約是 API（型別在 `apps/web-ui/src/types.ts`）與 `server.py` 的 `SPA_ROUTES`，改了要兩邊同步。
依賴 [llm](../../packages/llm/README.md) 只為了驗證 OAuth token（貼上 token 與按「測試連線」時以子程序呼叫 `newsletter-llm --auth-check`；程式本身不 import llm），用 `uv run --project apps/web-server newsletter-web` 啟動就有 SDK。

```
src/newsletter_web_server/
  web.py       入口：參數、啟動伺服器
  server.py    HTTP：路由、靜態檔；Site 把 reports 與 auth 組起來給 Handler 用
  reports.py   晨報與回饋的讀寫
  asks.py      晨報追問的 SSE 轉發與歷史讀取
  auth.py      OAuth token 的驗證、儲存、定時檢查
  errors.py    NotFound、ApiError
tests/         pytest（真的 HTTP 伺服器＋暫存目錄，不呼叫 Claude）
```

## 啟動

```bash
(cd apps/web-ui && npm install && npm run build)   # 前端還沒建置過才需要；沒建置時頁面回 503 並提示這行
uv run --project apps/web-server newsletter-web               # 晨報網頁，預設 http://127.0.0.1:8787（--port / NEWSLETTER_WEB_PORT 可改）
```

`/` 當日晨報、`/reports` 歷史列表、`/reports/<date>` 單日。每則主要新聞末尾有「有用／沒用」兩顆按鈕（上／下箭頭圖示），按下即 append 一行到
`state/feedback.jsonl`（欄位同 shared 的 `feedback.py`，同一則以最後一筆為準），不必再跑 `newsletter-feedback`。

- 只有兩級：有用 = `+`、沒用 = `-`。再按一次同一顆＝取消（寫成 `mark: ""`），按另一顆＝覆蓋。
- 只有主要新聞（標題段落＋清單）有按鈕，「其餘收錄」那種整張單行清單沒有（由 shared 的 `report_data.py` 的 `votable` 決定，網頁與 email 一致）。
  併了多篇文章的新聞（報告裡連著好幾行 mark，每篇一個 uid）只有一組按鈕，按下去對每篇各記一筆。
- 頁面的標記狀態只看 `feedback.jsonl`；還留在 Markdown 裡、尚未用 `newsletter-feedback` 收集的標記不會顯示，先跑一次 `newsletter-feedback` 匯入即可。
- 網頁與 `newsletter-feedback` 可以同時跑，見 [shared/README.md](../../packages/shared/README.md)「回饋標記」。
- 同一排還有「事實有誤」：append 一行到 `state/kg_flags.jsonl`（`{uid, flag: "wrong" | "", at}`），之後寫晨報時這則萃取出的事件不再當背景，
  它對別則的否認也不算（見 [writer/README.md](../../packages/writer/README.md)「知識圖譜」）。再按一次＝取消。不排隊：離線時直接告知做不到。

## 安全邊界

- **不做身分驗證**：讀寫、`/auth` 都一樣，誰能連進來全由前面的入口閘門決定。閘門不在這個 repo（正式區是 service-core 的 gateway），
  它必須做到的事寫在 [deploy/README.md](../../deploy/README.md)「入口閘門的約定」。
  直接跑時預設只 bind `127.0.0.1`；Docker 部署時容器內綁 `0.0.0.0` 但不 publish，只在閘門連得到的 `gw-newsletter` 網路。測試區沒有閘門，區網誰都能開。
  `/api/session` 一律回 `{"local": true}`；經 Tunnel 時由閘門改回 `false`，前端就不顯示授權頁。
- `POST /api/feedback`、`POST /api/kg-flag` 只收 `Content-Type: application/json`，body 是 `{"uid": "...", "mark": "+" | "-" | ""}`／`{"uid": "...", "flag": "wrong" | "trusted" | ""}`。
- HTML 回應帶 `Content-Security-Policy`（只許同源的腳本與樣式），前端的限制見 [ui/README.md](../web-ui/README.md)。
- **`/auth`（貼 OAuth token）**：web 照常提供；正式區只有閘門的區網入口（8788）開得到，Tunnel 那一側一律 404。
  token 只存在這一頁存的檔，不讀 `CLAUDE_CODE_OAUTH_TOKEN`，政策見 [llm/README.md](../../packages/llm/README.md)「認證」。
- **`/ops`（維運：手動執行、執行紀錄、設定）**：同 `/auth`，正式區只有區網入口開得到，Tunnel 那一側的 `/ops*`、`/api/ops*` 一律 404。
  狀態與手動執行直接呼叫 worker 的 HTTP 介面（`NEWSLETTER_WORKER_URL`，預設 `http://127.0.0.1:8790`；compose 設成 `http://worker:8790`，web 與 worker 同在 `be` 網路）。
  所以「誰能讓 worker 跑東西」的關卡是閘門：`/api/ops*` 跟 `/api/auth*` 一樣只有區網入口開得到。
  最近一次手動執行的結果（`state/last_job.json`）與 log 從共用 volume 讀，worker 停了也看得到。設定只讀不寫：`config/` 跟著映像走，改設定要改 repo 再部署。
- **`/api/ask`（晨報追問）**：經 Tunnel 也能用（使用者選擇信任入口閘門的 Access 驗證），額度用量由 `packages/ask` 的每日上限（`config.json` 的 `ask.daily_limit`）控制。SSE 回應帶 `X-Accel-Buffering: no`，讓前置 nginx 關閉緩衝即時推送事件。
- **驗證結果**：定時驗證在 worker（每天 07:30，見 [worker/README.md](../worker/README.md)），這裡不開定時器。
  `/auth` 貼上 token（通過時）與「測試連線」的結果也寫進同一個 `state/auth_health.json`，刪除 token 時一起刪掉。
  `GET /api/auth-health` 讀這個檔：檔案不存在是 `unknown`／`unchecked`（不顯示橫幅），超過 26 小時沒更新是 `unknown`／`stale`（worker 可能停了，不再說正常）。`state`：
  `ok`、`expiring`（依一年效期推算快到期）、`missing`（沒有 token）、`invalid`（要重新授權）、`unknown`（額度用完、逾時等，**不代表失效**）。

## API 與路由

API 都是 JSON，型別見 `apps/web-ui/src/types.ts`：

| 路由 | 回應 | 說明 |
| --- | --- | --- |
| `GET /api/session` | `{local}` | 能不能管理授權（決定要不要顯示「Claude 授權」）；web 一律 `true`，經 Tunnel 時閘門回 `false` |
| `GET /api/heartbeat` | `{ok}` | 連線偵測，不讀檔、不寫入（見 [ui/README.md](../web-ui/README.md)「PWA」） |
| `GET /api/today` | `{date, latest, report, marks, flags, run}`（有晨報時另有 `prev, next`） | 當日晨報；還沒產出時 `report` 是 null，有舊晨報時另附 `fallback`（最新一份，格式同 `/api/reports/<date>`），首頁直接顯示它。`run` 是當天的 `state/last_run.json`（`trigger, started_at, finished_at, exit_code, step`），今天還沒跑是 null |
| `GET /api/reports` | `{reports: [{date, headline}]}` | 歷史列表，新到舊 |
| `GET /api/feedback-stats` | `{total, groups: {source, topic, keyword: [{name, pos, neg}]}, asked: [{name, count}]}` | `newsletter-feedback --stats` 的網頁版；每則只算最後一筆、取消的不算，則數多的在前；`asked` 為 `state/asks.jsonl` 中成功追問依主題計數，多的在前 |
| `POST /api/ask` | `text/event-stream`（`data: <事件 JSON>\n\n`） | 轉發原始 JSON body（1～16384 bytes，含字串 `question`）至 worker `POST /ask`，逐行轉為 SSE 串流（帶 `X-Accel-Buffering: no`）。連不上 worker 503、忙線 409、其他錯誤 502 |
| `GET /api/asks?date=YYYY-MM-DD` | `{date, asks: [{id, at, question, quote, uids, status, kind?, answer, blocks, sources}]}` | 讀取指定日期的追問紀錄（`state/asks.jsonl`），答案以 `report_data.parse_markdown` 解析；缺 `date` 或格式錯誤 400 |
| `GET /api/search?q=` | `{q, results: [{date, text}], truncated}` | 所有晨報裡含 `q` 的行（不分大小寫，去掉 Markdown 與 mark；空白分開的多個詞要都有），新到舊最多 50 筆；`q` 最多 100 字 |
| `GET /api/reports/<date>` | `{date, report, marks, flags, prev, next}` | `report` 是 `report_data.parse_report()` 的結構；`flags` 是標了事實有誤的 uid（`{uid: "wrong"}`）；`prev`／`next` 是前一份（更舊）／下一份（更新）的日期，沒有是 null |
| `GET /api/feedback/<uid>` | `{uid, date, title, mark}` | email 確認頁用，只讀 |
| `POST /api/feedback` | `{uid, mark}` | 有用／沒用 |
| `POST /api/kg-flag` | `{uid, flag}` | 事實有誤（`wrong`）、確認可信（`trusted`，不被自動判定失效）或取消（`""`）；一則只有一個判定，以最後一筆為準；只收出現在某份晨報裡的 uid |
| `GET /api/kg/item/<uid>[,<uid>…]?depth=1\|2` | `{uids, items, depth, seeds, events, links, flags, truncated}` | 知識圖譜：以這幾則（最多 10 則）的事件為中心，沿關係往外 `depth` 層。`items` 是這幾則本身（`uid, date, title, url, source, report`），`seeds` 是它們的事件 id |
| `GET /api/kg/entity/<key>?days=` | `{entity: {key, name, type, total}, days, since, related, events, links, flags, truncated}` | 提到這個實體的事件，近 `days` 天（1～365，預設 90），新的優先；`key` 是正規化後的名稱（`kg_store.norm`，Unicode，網址要百分比編碼），不是正規化形式的一律 404。`related` 是同一批事件裡常一起出現的實體（`{key, name, type, count}`） |
| `GET /api/kg/entities?q=` | `{q, available, since, entities: [{key, name, type, count, last}]}` | `q` 空白＝近 30 天最常出現的 30 個；否則 key 含 `norm(q)` 的實體（不限日期，最多 50 個），事件多的在前。還沒建過 KG 時 `available` 是 false |
| `GET /api/auth-health` | `{state, kind, checked_at}` | 認證健康狀態，所有人可讀 |
| `GET /api/auth`、`POST /api/auth/token\|test\|revoke` | | OAuth token 狀態與管理；正式區只能從閘門的區網入口連 |
| `GET /api/ops` | `{worker, job, log, last_run}` | 維運頁。`worker` 是 worker 的 `GET /status`（`scheduled, run_at, next_run_at, state, current`，有提供時另含 `rounds, switches, run_at_default, rounds_default`）加上 `online`；連不上時只有 `{online: false}`。`job` 是 `state/last_job.json`（最近一次手動執行：`id, kind, from, requested_at, started_at, finished_at, exit_code, log, offset`），`log` 是它的輸出最後 80 行（只讀 `logs/` 底下），`last_run` 是 `state/last_run.json`。只限本機 |
| `POST /api/ops/request` | `{started_at, id}` | 轉給 worker：`{kind: "run", from?: collect\|write\|render\|send}` → `POST /run?from=`；`{kind: "kg-rebuild"}`、`{kind: "sources-check"}` → `POST /job?kind=`。連不上 worker 503；worker 正在跑 409（原因照轉）；不合法 400，不會轉過去。只限本機 |
| `POST /api/ops/schedule` | `{switches, run_at, rounds}` | 轉給 worker 的 `POST /schedule`：`{daily?: bool, rounds?: bool, daily_at?: "HH:MM"\|null, rounds_at?: ["HH:MM", ...]\|null}`（至少一個）切換排程開關或修改時間（`null` 恢復預設）。連不上 worker 503；測試區 403（原因照轉）；不合法 400，不會轉過去。只限本機 |
| `GET /api/ops/metrics?days=7\|14\|30\|90[&all=1]` | `{days, all, debug, runs}` | `newsletter-metrics summary` 的網頁版：`logs/metrics/*.jsonl` 依執行切開，新到舊；每次是 `{date, time, label, trigger, result, seconds, tokens, turns, usd, items}`。預設只算 `prod` 標籤，`all=1` 連測試與維運工作（`ops`）一起。`debug` 是 config 的開關（關著不會有新紀錄）。只限本機 |
| `GET /api/ops/config` | `{config, sources, interests}` | 唯讀的 `config/config.json`、`config/sources.d/*.json`（每檔 `{file, topic, label, defaults, feeds}`，壞掉的檔是 `{file, error}`）、`config/interests.md`。只限本機 |

- 知識圖譜的 `flags` 是圖裡有判定的則（`{uid: "wrong" | "trusted"}`）；晨報的 `flags` 只帶 `wrong`。
- 知識圖譜的 `events` 舊到新，每個是 `{id, uid, date, summary, quote, title, url, source, status, sources, report, entities: [{key, name, type}]}`；`status` 是 `active`／`disputed`／`invalid`，與 writer 寫背景時同一套規則（shared 的 `kg_store.statuses`，套用 `kg_flags.jsonl`）；`report` 是收錄這則的最新一份晨報（沒有是 null）。`links` 只含兩端都在圖裡的（`{src, dst, kind, quote, date}`，src 是較新的那個）。一張圖最多 150 個事件，超過時 `truncated`。`NEWSLETTER_DATABASE_URL` 以唯讀連線開 Postgres（`SET default_transaction_read_only = on`，不建表、不寫入）；未設定或還沒建表時 item／entity 回 404。摘要、引句、標題是外部網頁萃取來的文字，前端只當純文字顯示。這三條不回 ETag、不進離線副本。
- `GET /api/today`、`/api/reports`、`/api/reports/<date>` 回 `ETag`（對最後的 JSON 取雜湊，所以標記變了也會變）；`If-None-Match` 相符時回 `304`、沒有 body。
  比對時忽略 `W/`（Cloudflare 可能把強 ETag 改成弱的）。`Cache-Control` 照舊是 `no-store`：條件請求由前端的離線副本同步自己帶，不靠瀏覽器的 HTTP cache。
- **讀檔快取**（`reports.py` 的 `FileCache`）：晨報的解析結果（最近 40 份）、列表與搜尋用的頭條與純文字行（全部）、`feedback.jsonl`、`kg_flags.jsonl`、curated 的回饋欄位（不含原文）都留在記憶體，
  以檔案的大小＋修改時間判斷要不要重讀，所以直接改檔、append 標記都會立刻反映；多個請求同時進來各自讀一次也無妨（多執行緒共用，有鎖）。
- 頁面路由（清單見 [ui/README.md](../web-ui/README.md)）回 `index.html`，不認得的路徑回 404 的 `index.html`；新增前端路由時，`server.py` 的 `SPA_ROUTES` 要同步。
- `/feedback/<uid>?v=…` 是 email 連結進來的確認頁：GET 只顯示確認頁（`GET /api/feedback/<uid>` 純讀取），按了確認才 `POST /api/feedback`。記下之後（或原本就是這個標記）頁面上可以直接改成另一個或取消，不必回信件。email 端見 [notify/README.md](../../packages/notify/README.md)。

## 測試

```bash
npx nx run web-server:test
```

涵蓋 API、靜態檔、寫入／覆蓋／取消的讀回、知識圖譜（狀態與 flags、範圍、Unicode key、錯誤、唯讀）、`auth_health.json` 的讀寫與 `/api/auth-health`，以及 manifest／`sw.js`／圖示的 Content-Type 與 `no-cache`、heartbeat 的回應（`no-store`、不寫入任何檔案）。前端測試見 [ui/README.md](../web-ui/README.md)。
