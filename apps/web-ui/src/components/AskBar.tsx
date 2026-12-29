import { type KeyboardEvent, useEffect, useRef, useState } from 'react'
import { api, ApiError } from '../api'
import { useConnectivity } from '../hooks'
import type { AskErrorKind, AskRecord, AskRequest } from '../types'
import { useAskState } from './AskContext'
import { BlockView } from './BlockView'
import { EXTERNAL, SAFE_HREF } from './Inline'

const MAX_QUESTION_LEN = 1000
const QUOTE_CHIP_LEN = 80
const MAX_STATUS_LINES = 4
let nextErrorId = 0

interface PendingAsk {
  question: string
  quote: string
  statuses: string[]
  draft: string
}

const pad = (n: number) => String(n).padStart(2, '0')

function formatAskTime(iso: string): string {
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  return `${pad(d.getHours())}:${pad(d.getMinutes())}`
}

function AskErrorText({ kind, message }: { kind?: AskErrorKind; message: string }) {
  switch (kind) {
    case 'limit':
      return <>今天的追問次數已用完</>
    case 'auth':
      return <>LLM 端點設定問題，請聯絡管理員</>
    case 'quota':
      return <>模型額度用完了，請稍後再試</>
    case 'timeout':
      return <>追問逾時</>
    default:
      // invalid / failed：顯示伺服器訊息
      return <>{message || '追問失敗'}</>
  }
}

/** 畫面底部固定的晨報追問欄：支援帶入引文、SSE 串流回答、歷史紀錄展開／收合。 */
export function AskBar({ date }: { date?: string }) {
  const connectivity = useConnectivity()
  const offline = connectivity !== 'ok'
  const askState = useAskState()
  const quote = askState?.quote ?? ''
  const uids = askState?.uids ?? []
  const focusSeq = askState?.focusSeq ?? 0
  const clearQuote = askState?.clearQuote

  const [question, setQuestion] = useState('')
  const [open, setOpen] = useState(false)
  const [seenDate, setSeenDate] = useState(date)
  const [loadedDate, setLoadedDate] = useState<string | undefined>(undefined)
  const [records, setRecords] = useState<AskRecord[]>([])
  const [historyLoading, setHistoryLoading] = useState(false)
  const [historyError, setHistoryError] = useState('')
  const [pending, setPending] = useState<PendingAsk | null>(null)
  const [httpError, setHttpError] = useState('')
  if (seenDate !== date) {
    setSeenDate(date)
    setLoadedDate(undefined)
    setRecords([])
    setHistoryError('')
    setHistoryLoading(false)
  }

  const barRef = useRef<HTMLElement>(null)
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const panelBodyRef = useRef<HTMLDivElement>(null)
  const abortRef = useRef<AbortController | null>(null)
  const lastFocusSeqRef = useRef(0)

  // 元件卸載時中止進行中的串流
  useEffect(() => () => abortRef.current?.abort(), [])

  // 面板展開時，在上面捲動不帶動背後的報告。
  // 捲得動的區塊由 CSS overscroll-behavior 擋；這裡擋捲不動的部分（React 的 onWheel 是 passive，擋不了）
  useEffect(() => {
    const bar = barRef.current
    if (!open || !bar) return
    const block = (e: WheelEvent | TouchEvent) => {
      if (e instanceof WheelEvent ? e.ctrlKey : e.touches.length > 1) return // 縮放
      const scrollable = [panelBodyRef.current, textareaRef.current].some(
        (el) => el?.contains(e.target as Node) && el.scrollHeight > el.clientHeight,
      )
      if (!scrollable) e.preventDefault()
    }
    bar.addEventListener('wheel', block, { passive: false })
    bar.addEventListener('touchmove', block, { passive: false })
    return () => {
      bar.removeEventListener('wheel', block)
      bar.removeEventListener('touchmove', block)
    }
  }, [open])

  // 面板開啟、網路可用且尚未載入該日期紀錄時抓取（含離線展開後復網自動補載）
  useEffect(() => {
    if (!open || offline || !date || loadedDate === date) return
    let cancelled = false
    api
      .asks(date)
      .then((payload) => {
        if (cancelled) return
        setLoadedDate(date)
        setHistoryError('')
        setRecords((prev) => {
          if (!prev.length) return payload.asks
          const seen = new Set(payload.asks.map((r) => r.id))
          return [...payload.asks, ...prev.filter((r) => !seen.has(r.id))]
        })
      })
      .catch((err: unknown) => {
        if (cancelled) return
        setHistoryError(err instanceof Error ? err.message : '無法載入追問紀錄')
      })
      .finally(() => {
        if (!cancelled) setHistoryLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [open, offline, date, loadedDate])

  // 從 Actions 或選取文字按「追問」時，把焦點移到輸入框（聚焦會觸發 onFocus 展開面板）
  useEffect(() => {
    if (focusSeq > lastFocusSeqRef.current) {
      lastFocusSeqRef.current = focusSeq
      textareaRef.current?.focus()
    }
  }, [focusSeq])

  // 有新回答或串流輸出時捲到最底
  const scrollKey = `${records.length}:${pending?.statuses.length ?? 0}:${pending?.draft.length ?? 0}:${httpError}`
  useEffect(() => {
    const el = panelBodyRef.current
    if (open && el && scrollKey) el.scrollTop = el.scrollHeight
  }, [open, scrollKey])

  function openPanel() {
    if (!open && !offline && date && loadedDate !== date) {
      setHistoryLoading(true)
      setHistoryError('')
    }
    setOpen(true)
  }

  const trimmed = question.trim()
  const overLimit = question.length > MAX_QUESTION_LEN
  const canSubmit = !offline && !pending && trimmed.length > 0 && !overLimit

  async function submit() {
    if (!canSubmit) return
    const reqQuestion = trimmed
    const reqQuote = quote
    const reqUids = uids

    openPanel()
    setHttpError('')
    setQuestion('')
    clearQuote?.()

    const controller = new AbortController()
    abortRef.current = controller
    setPending({ question: reqQuestion, quote: reqQuote, statuses: [], draft: '' })

    const body: AskRequest = { question: reqQuestion }
    if (reqQuote) body.quote = reqQuote
    if (reqUids.length) body.uids = reqUids
    if (date) body.date = date

    let streamId = ''
    let settled = false

    try {
      await api.askStream(
        body,
        (event) => {
          switch (event.type) {
            case 'start':
              streamId = event.id
              break
            case 'status':
              setPending((cur) => (cur ? { ...cur, statuses: [...cur.statuses, event.text] } : cur))
              break
            case 'text':
              setPending((cur) => (cur ? { ...cur, draft: cur.draft + event.text } : cur))
              break
            case 'done':
              settled = true
              setPending(null)
              setRecords((prev) => [
                ...prev,
                {
                  id: event.id,
                  at: new Date().toISOString(),
                  question: reqQuestion,
                  quote: reqQuote || undefined,
                  uids: reqUids.length ? reqUids : undefined,
                  status: 'ok',
                  answer: event.answer,
                  blocks: event.blocks,
                  sources: event.sources,
                },
              ])
              break
            case 'error':
              settled = true
              setPending(null)
              setRecords((prev) => [
                ...prev,
                {
                  id: streamId || `err-${++nextErrorId}`,
                  at: new Date().toISOString(),
                  question: reqQuestion,
                  quote: reqQuote || undefined,
                  uids: reqUids.length ? reqUids : undefined,
                  status: 'error',
                  kind: event.kind,
                  answer: event.message,
                  blocks: [],
                  sources: [],
                },
              ])
              break
          }
        },
        controller.signal,
      )
      if (!settled && abortRef.current === controller) {
        setPending(null)
        setQuestion(reqQuestion)
        setHttpError('追問串流意外中斷，請重試')
      }
    } catch (err: unknown) {
      if (abortRef.current !== controller) return
      setPending(null)
      if (err instanceof DOMException && err.name === 'AbortError') return
      if (err instanceof Error && err.name === 'AbortError') return
      // HTTP 錯誤（例如 409／503／400）保留剛才的問題，方便重試
      setQuestion(reqQuestion)
      setHttpError(err instanceof ApiError ? err.message : err instanceof Error ? err.message : '追問失敗')
    } finally {
      if (abortRef.current === controller) abortRef.current = null
    }
  }

  function stop() {
    abortRef.current?.abort()
    abortRef.current = null
    setPending(null)
  }

  function onKeyDown(e: KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault()
      void submit()
    }
  }

  const lines = Math.min(4, Math.max(1, question.split('\n').length))
  const quotePreview = quote.length > QUOTE_CHIP_LEN ? `${quote.slice(0, QUOTE_CHIP_LEN)}…` : quote

  return (
    <section ref={barRef} className="ask-bar" aria-label="晨報追問">
      {open && (
        <div className="ask-panel">
          <div className="ask-panel-head">
            <span className="ask-panel-title">追問{records.length ? `（${records.length}）` : ''}</span>
            <button type="button" className="ask-panel-toggle" onClick={() => setOpen(false)}>
              收合
            </button>
          </div>
          <div ref={panelBodyRef} className="ask-panel-body" aria-live="polite">
            {historyLoading && <p className="ask-note">載入追問紀錄…</p>}
            {historyError && <p className="ask-error">{historyError}</p>}
            {!historyLoading && !records.length && !pending && !httpError && (
              <p className="ask-note">針對這份晨報提問，或選取內文後點「追問」。</p>
            )}
            {records.map((rec) => (
              <div key={rec.id} className="ask-entry">
                <div className="ask-entry-head">
                  <div className="ask-q">{rec.question}</div>
                  {rec.at && (
                    <time className="ask-time" dateTime={rec.at}>
                      {formatAskTime(rec.at)}
                    </time>
                  )}
                </div>
                {rec.quote && <blockquote className="ask-quote">{rec.quote}</blockquote>}
                {rec.status === 'error' ? (
                  <p className="ask-error" role="alert">
                    <AskErrorText kind={rec.kind} message={rec.answer} />
                  </p>
                ) : (
                  <div className="ask-a">
                    {rec.blocks.length ? (
                      rec.blocks.map((block, i) => <BlockView key={i} block={block} />)
                    ) : (
                      rec.answer && <p>{rec.answer}</p>
                    )}
                    {rec.sources.length > 0 && (
                      <ol className="ask-sources">
                        {rec.sources.map((src, i) => (
                          <li key={`${src.url}-${i}`}>
                            {SAFE_HREF.test(src.url) ? (
                              <a href={src.url} {...EXTERNAL}>
                                {src.title}
                              </a>
                            ) : (
                              src.title
                            )}
                          </li>
                        ))}
                      </ol>
                    )}
                  </div>
                )}
              </div>
            ))}
            {pending && (
              <div className="ask-entry ask-entry-pending">
                <div className="ask-q">{pending.question}</div>
                {pending.quote && <blockquote className="ask-quote">{pending.quote}</blockquote>}
                {pending.statuses.length > 0 && (
                  <div className="ask-status">
                    {pending.statuses.slice(-MAX_STATUS_LINES).map((line, i) => (
                      <div key={i}>{line}</div>
                    ))}
                  </div>
                )}
                {pending.draft && <div className="ask-draft">{pending.draft}</div>}
                {!pending.statuses.length && !pending.draft && <p className="ask-note">思考中…</p>}
              </div>
            )}
            {httpError && (
              <p className="ask-error" role="alert">
                {httpError}
              </p>
            )}
          </div>
        </div>
      )}

      <div className="ask-bar-inner">
        {quote && (
          <div className="ask-chip">
            <span className="ask-chip-text" title={quote}>
              引文：{quotePreview}
            </span>
            <button type="button" className="ask-chip-clear" aria-label="清除引文" onClick={() => clearQuote?.()}>
              ✕
            </button>
          </div>
        )}
        <div className="ask-input-row">
          {!open && (records.length > 0 || pending || httpError) && (
            <button type="button" className="ask-expand-btn" onClick={openPanel}>
              展開{records.length ? `（${records.length}）` : ''}
            </button>
          )}
          <textarea
            ref={textareaRef}
            className="ask-input"
            rows={lines}
            value={question}
            disabled={offline}
            placeholder={offline ? '離線時無法追問' : '對這份晨報有什麼想追問的？'}
            aria-label="追問內容"
            onFocus={openPanel}
            onChange={(e) => setQuestion(e.target.value)}
            onKeyDown={onKeyDown}
          />
          {pending ? (
            <button type="button" className="ask-btn ask-stop" onClick={stop}>
              停止
            </button>
          ) : (
            <button type="button" className="ask-btn ask-send" disabled={!canSubmit} onClick={() => void submit()}>
              送出
            </button>
          )}
        </div>
        {(offline || question.length > 800) && (
          <div className="ask-meta">
            {offline && <span className="ask-offline-hint">離線時無法追問</span>}
            {question.length > 800 && (
              <span className={overLimit ? 'ask-count ask-count-over' : 'ask-count'}>
                {question.length} / {MAX_QUESTION_LEN}
              </span>
            )}
          </div>
        )}
      </div>
    </section>
  )
}
