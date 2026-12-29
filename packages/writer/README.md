# writer

寫報告：讀完當日 `data/curated/<date>.json` 的每一篇整篇原文做筆記，選題、逐篇寫，由程式組成 `reports/<date>.md`。
依賴 [shared](../shared/README.md)、[llm](../llm/README.md)，**不依賴 collect，也不上網**：資料只能來自 curated JSON，
搜尋補充與原文都由 [collect](../collect/README.md) 先存好，報告的每一句都查得到出處。
專案全貌見[根目錄 README](../../README.md)。

```
src/newsletter_writer/
  write.py               入口 CLI（newsletter-write）：依序跑下面幾步、寫檔、記錄用量與檢查結果
  notes.py               逐篇筆記：讀整篇原文，記重點與事件，存 data/notes/<date>.json
  kg.py                  新聞知識圖譜（newsletter-kg）：用筆記的事件跨日比對，產生更正與背景
  stories.py             專題素材：同一件事的多家報導＋知識圖譜裡的前因，寫 data/stories/<date>.json
  compose.py             選題、寫專題與論文、組成 Markdown
prompts/                 read（筆記）、select（選題）、story（專題）、check（查核）、paper（論文）
```

```bash
uv run --project packages/writer newsletter-write                     # 寫今天的報告
uv run --project packages/writer newsletter-write --date 2026-11-02   # 用那天的 curated 重寫那天的報告（測試區比較改寫結果用）
```

## 流程

1. **筆記**（`stage: kg_extract`）：每則新聞（含別家報導與候補）讀**整篇**原文，記下改寫的標題、一句關鍵事實、3～8 個重點與事件，依長度分批。
   白天候選池讀過的直接沿用，原文換了才重讀。缺欄位、數字連同單位和原文對不上的帶著問題重問一次；
   還是對不上的句子拿掉，整則讀不出來就退回標題與摘要，並寫進備註。
2. **知識圖譜、專題素材**：見下面兩節，用同一份筆記裡的事件，不重讀原文。
3. **選題**（`write_select`）：一次看完所有筆記，決定頭條、3～6 篇專題（可以拆開或合併程式的分組）、專題與別的專題或「其餘收錄」的關聯與理由、1～2 篇論文、要不要用候補。
4. **專題、論文**（`write_story`、`write_paper`）：每篇各問一次，附相關報導的整篇原文、前因，以及有關聯的新聞的重點。
   模型只標出處編號，讀完全文可以改正標題、否決沒有根據的關聯；頭條也由那篇專題逐句標出處。
   缺出處、數字在該句的出處裡找不到時，帶著問題重寫一次；還是沒有出處、或數字在材料裡都找不到的句子不寫。
   專題寫好後再對照原文查一遍（`write_check`）：誰說的、日期、傷亡、限定詞、沒根據的關聯。每個錯都要附原文引句，對不上的不採用；改不了的句子拿掉，查核失敗就用原稿。
5. **組合**（不呼叫模型）：「其餘收錄」用筆記的標題與關鍵事實；連結、出處、mark、排序、「更正」與「本期備註」都由程式產生。

- **安全**：模型沒有任何工具，curated 裡的網頁文字（不受信任）頂多影響文字內容，碰不到檔案與網路；回覆裡的網址與註解一律拿掉，報告的連結只來自素材。
- **失敗**：一篇專題寫不出來，它的新聞改放「其餘收錄」並寫進備註；選題失敗、授權失敗、額度用完才算失敗，舊報告不動。
  選了專題卻全部寫失敗，會先寫出只有「其餘收錄」的報告，再回 exit 1 讓排程重跑。
- **時限**：筆記、KG、寫作各有截止時間（`write.py` 的 `*_UNTIL`），到了就用手上有的往下走，不會等到整步被 worker 砍掉；讀好的筆記都存著，重跑時沿用。
- **認證**：LLM 端點金鑰（`NEWSLETTER_LLM_API_KEY`），政策見 [llm/README.md](../llm/README.md)「設定：環境變數」。
- **用量**：每次呼叫各一筆，第 3、4 步合計另記一筆 `stage: claude`、`runner: step`，見 llm/README.md「用量與成本」。

## 知識圖譜（KG）

`newsletter-write` 做完筆記後跑 `kg.prepare()`：把筆記裡的事件驗收後存進 KG（Postgres，`NEWSLETTER_DATABASE_URL`），
再把今天新聞涉及的實體在過去 30 天的事件寫成 `data/kg/<date>.json`：報告的「更正」用它的 `corrections`，追問用它查背景。
**KG 失敗不擋寫報告**：只記 log 與 `stage: kg` 的 metrics，那天就沒有背景檔。

```bash
uv run --project packages/writer newsletter-kg                              # 只跑萃取與背景（不寫報告）
uv run --project packages/writer newsletter-kg --rebuild                    # 清掉重來：依日期重跑 data/curated/ 全部（回填也是這個）
uv run --project packages/writer newsletter-kg --pool                       # 萃取白天的候選池 data/pool.json，事件記在下一份晨報的日期
uv run --project packages/writer newsletter-kg --flag <uid> wrong           # 這則事實有誤；trusted＝可信（不被自動判失效）；clear＝取消
uv run --project packages/writer newsletter-kg --import-sqlite state/kg.sqlite  # 一次性把舊 SQLite 搬進 Postgres（不需模型）
```

- **連線與搬遷**：透過環境變數 `NEWSLETTER_DATABASE_URL` 連到 Postgres（寫入期間拿 `state/kg.lock`）。從舊版 `state/kg.sqlite` 升級時，設定好連線字串後執行 `--import-sqlite <路徑>` 即可一次性清空目標並完整搬入（含重設 `events`／`mentions` 的 `id` 序號）。

- **萃取**：事件來自逐篇筆記（白天的 `--pool` 也先做筆記）。每則最多 5 個，每個都要附原文逐字引句；
  程式把引句正規化（全半形、大小寫、空白、標點不算）後比對標題＋摘要＋fulltext，**對不上就丟**，丟掉的數量記在 metrics 的 `dropped`。
  資料庫只存一句話摘要、引句、實體名稱等限長欄位，不存原文段落。`VERSION` 改了，舊的則下次碰到時重抽。
- **比對**（`stage: kg_relate`）：今天的事件和過去 90 天涉及相同實體的事件（每個最多 5 個候選）比對，
  存 `same`（他源報導同一件事）／`follow`（後續）／`contradict`（說法衝突）／`retract`（撤回、否認、更正）。
  矛盾與撤回也要附今天那則的原文引句，對不上就丟（`links_rejected`）。沒有候選就不呼叫模型。
- **狀態在讀取時算**，不存（規則在 shared 的 `kg_store.py`，網頁的脈絡圖用同一份）：被一個來源矛盾＝`disputed`；被撤回，或被兩個以上來源矛盾＝失效（不進背景）。
  `state/kg_flags.jsonl`（網頁的「事實有誤」與 `--flag`）優先：`wrong` 的則失效，而且它對別則的矛盾、撤回不算；`trusted` 的則不會被自動判失效。
- **背景檔**：`events` 最多 40 個（和今天有直接關聯的優先，其次共同實體多的、新的），失效的不放；`corrections` 是以前寫進晨報、今天被撤回或推翻的事件，
  程式會在報告開頭加「更正」。
- **網頁**：`/kg`（找實體）、`/kg/entity/<key>`（實體的時間軸）、晨報每則的「脈絡」（`/kg/item/<uid>`）唯讀地畫出這個資料庫，見 [web-ui/README.md](../../apps/web-ui/README.md)「知識圖譜」。
- **成本**：萃取、比對與寫報告都用本地模型；本地端點沒有計費，summary 的 `usd` 只是估算（已含 KG），看相對變化就好。

## 專題素材

晨報開頭的「專題報導」把同一件事的多家報導與前因合成一篇（例如 IPO 的定價、各家分析、投資方表態、前幾天的公告）。
`newsletter-write` 在 KG 之後跑 `stories.prepare()`，寫 `data/stories/<date>.json`；**不呼叫模型**，只讀 curated 與 KG（Postgres，`NEWSLETTER_DATABASE_URL`）：

- **分組**：collect 的 cluster（curated 的 `stories`，見 [collect/README.md](../collect/README.md)「同一件事的別家報導」）取聯集
  KG 今天的連結：今天兩則（含 coverage）的事件互為 `same`／`follow` 就併成一組，跨主題也會併。
- **前因**（`past`）：組裡任一則的事件今天連到的過去 30 天事件（same／follow／contradict／retract），依日期排，每組最多 8 個；
  使用者標 `wrong`、或已失效的不放，但被今天撤回或推翻的留著（status 是 `invalid`），報告才寫得出說法怎麼變的。寫作時只有今天以前的算前情，同一天的當補充。
- **門檻**：至少兩篇報導、或兩個前因才算一組；依（報導數＋前因數、rank）排序，最多 12 組，選題時從中挑、拆或併。
- **失敗不擋寫報告**：只記 log 與 `stage: stories` 的 metrics，那天改用 curated 的 `stories`（沒有前因）。

比對依事件數與原文長度分批，同時問 `PARALLEL_ASKS`（2）批；任一批失敗，比對就整個失敗，不會寫入一半。
比對候選、來源數都是一次查詢算完整批（`kg_store.sources_many`），不再每個事件各查一次；`events(date)`、`mentions(event)`、`links(src)` 有索引（`kg_store.SCHEMA`，下次 `connect()` 時自動建立）。

## exit code

失敗會以非 0 結束，排程看得到：

| exit | 意思 |
| --- | --- |
| 0 | 成功 |
| 1 | 模型失敗：API 錯誤、逾時、選題的回覆兩次都不能用，或專題全部寫失敗 |
| 2 | 環境問題：`hermes-agent` 沒裝，或端點沒設定 |
| 3 | 沒有可寫的新聞：當天 curated 不存在或沒有收錄項目（蒐集失敗） |
| 4 | 報告格式不符：shared 的 `parse_report` 拒絕（缺 `subject` 註解或今日頭條），原因在 stderr |
| 5 | **授權失敗**：金鑰／端點設定錯，檢查 `NEWSLETTER_LLM_API_KEY` 與端點設定（見 `deploy/newsletter.env.example`） |
| 6 | **額度用完**：端點配額或限速；不會改用別的方式，等端點配額恢復再跑 |

成功之後還會比對 uid：curated 有但報告漏掉的（收不到回饋）、報告有但 curated 沒有的，都印警告到 stderr、記進 metrics 的 `coverage`，不影響 exit code。

## 測試

```bash
npx nx run writer:test   # 筆記、選題與組合、main 的流程與 KG，模型都換成假的
```
