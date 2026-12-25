# llm

用 Hermes 後端（本地模型）跑 agent 的共用執行器：端點認證、只開指定工具的執行、失敗分類、用量紀錄。
只依賴 [shared](../shared/README.md)；`hermes-agent` 與 `ddgs` 不是本模組的依賴，部署映像另行安裝（見下）。
使用者是 [collect](../collect/README.md) 的搜尋與同一件事的分組（cluster）、[writer](../writer/README.md) 的報告與知識圖譜、[ask](../ask/README.md) 的追問。專案全貌見[根目錄 README](../../README.md)。

```
src/newsletter_llm/
  runner.py           pick_auth（驗證本地端點設定）、run（跑一次 agent，支援 on_message 逐則訊息回呼）、ask_json／parse_json_object／FAST_MODEL（單輪 JSON 問答）、failure（失敗分類）、log_usage、--auth-check
  hermes_backend.py   Hermes 後端本體：AIAgent 組建與執行、工具對應、自訂工具註冊、失敗分類；延遲 import hermes
```

```bash
uv run --project packages/llm newsletter-llm --auth-check     # 只驗證本地端點（一次最小的呼叫：端點可達＋API 金鑰正確）
npx nx run llm:test                                           # tests/ 底下的 pytest；hermes 是延遲 import，沒裝 hermes-agent 也跑得動
```

`--auth-check` 的 exit code：`0` 通過、`1` 其他失敗、`2` 環境問題（hermes-agent 沒裝、端點沒設定）、`5` 授權失敗（金鑰／端點設定錯）、`6` 額度用完。
呼叫端用 `failure()` 拿到一樣的分類，所以 writer 的 5／6 和這裡同義。

## 設定：環境變數

本地模型端點用三個環境變數設定（權威說明見 `hermes_backend.py` 的 docstring）：

| 變數 | 預設 | 說明 |
| --- | --- | --- |
| `NEWSLETTER_LLM_BASE_URL` | `http://user-ubuntu:8080/v1` | OpenAI 相容端點的網址 |
| `NEWSLETTER_LLM_MODEL` | `Qwen4-35B-A3B` | 模型名 |
| `NEWSLETTER_LLM_API_KEY` | （無，必填） | 本地伺服器的金鑰；**值不要進版控**（部署放 `.env`，見 [deploy/README.md](../../deploy/README.md)） |

沒有 OAuth token、沒有 `/auth` 頁面、也沒有 `state/oauth_token.json`：金鑰只從環境變數讀，設定不全時 `pick_auth` 印提示並回傳 `None`，呼叫端以 exit 2 結束。
`Auth.token` 欄位保留只是為了讓呼叫端不用改——本地端沒有 token 概念，`run()` 會忽略它。

## 依賴：hermes-agent 與 ddgs 另行安裝

`hermes-agent` 刻意**不在** `pyproject.toml` 的依賴裡：repo 很大，拖進 `uv lock` 會很慢。Dockerfile 固定上游 commit 與封存檔 SHA-256，只在 worker 安裝。這個版本的核心依賴只在 Python 3.14 安裝，且上游禁止建立 wheel；請保留原始碼目錄，不要直接 `uv pip install git+…`。非容器環境請在專案根目錄執行：

```bash
uv sync --locked --python 3.14 --project apps/worker
src=apps/worker/.venv/hermes
mkdir -p "$src"
curl -fsSL https://codeload.github.com/NousResearch/hermes-agent/tar.gz/a6a705983d77be85fa50121eb5f7768f4f6c321d -o "$src.tar.gz"
printf '%s  %s\n' eb18b541bca1e2d770fdfba217aa4dff64ada7cb783e058952cb822010ed12a6 "$src.tar.gz" | shasum -a 256 -c - && tar -xzf "$src.tar.gz" --strip-components=1 -C "$src"
uv pip install --python apps/worker/.venv/bin/python -e "$src[ddgs]"
uv pip check --python apps/worker/.venv/bin/python
```

一般更新請用 `uv sync --locked --inexact --python 3.14 --project apps/worker`，避免移除另裝的依賴。重建 venv 或變更 Hermes 版本時，重新執行完整安裝步驟。

本模組**延遲 import** hermes（第一次執行時才載入），所以單元測試不裝它也跑得動；沒裝時 `ready()` 回傳 `False`，呼叫端印出安裝提示並以 exit 2 結束。
網頁搜尋用 `ddgs`（DuckDuckGo，免費、免 API 金鑰）；抓網頁內容則用自訂的 `web_fetch` 工具（ask 的功能）。

## 失敗分類

hermes 的回報沒有結構化錯誤碼，先以訊息字樣與 HTTP 狀態判斷（金鑰錯→401／auth；伺服器過載→429／rate limit），對應 `failure()` 的 exit code 語義：

- **auth**（金鑰／端點設定問題）→ exit 5，要人改設定；排程不會自動重跑。
- **quota**（額度用完）→ exit 6，等端點配額恢復再跑；不會改用別的方式。
- **other** → exit 1。403 不算授權失敗（沙箱或代理擋網路也會是 403）。

in-process 執行，死掉的 endpoint 會進入 hermes 的「等待網路」模式，本模組中斷不了它；外層靠 worker 的每步時限強制 kill，本模組不做自動備援、不自動重試。

## 用量與成本

每次執行結束時從結果取 token 用量，寫成 `runner: hermes` 的紀錄（stage 由呼叫端決定：writer 是 `claude`、搜尋是 `search`、分組是 `cluster`、知識圖譜是 `kg_extract`／`kg_relate`；`claude` 只是 metrics 的彙總類別名，沿用不改）
（label 沿用 `NEWSLETTER_RUN_LABEL`）。和其他 stage 一樣，**要開 debug 才會寫**：`NEWSLETTER_DEBUG=1`。
stderr 的 `[writer]`／`[search]` 摘要行（含估算費用）不受 debug 影響，一定會進 log。`summary` 的 `via` 欄分辨路線（`hermes` / `chat`），`usd` 欄只是估算值——**本地端沒有計費，費用僅供參考**，拿來比較每次執行的相對用量即可。
跑幾天後用它調整 `--max-turns`：

```bash
NEWSLETTER_DEBUG=1 uv run --project packages/writer newsletter-write
uv run --project packages/shared newsletter-metrics summary 14
```

writer 由 `newsletter-write` 記錄用量；規則檔（`packages/writer/prompts/news-digest.md`）內容經系統提示注入，不是 skill。
量測的細節見 [shared/README.md](../shared/README.md)「量測」。
