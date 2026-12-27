import { type ChangeEvent, useEffect, useMemo, useRef, type FormEvent, type ReactNode } from 'react'
import { Link, useLocation, useSearchParams } from 'react-router-dom'
import { api } from '../api'
import { Loading, Notice, ReaderShell, Toc, useSectionNav } from '@ponywen0819/ui-kit'
import { useDocumentTitle, useFetch, useRecovered } from '../hooks'
import { groupByMonth } from '../reportMonths'
import type { ReportSummary } from '../types'

/** 一列＝一個連結（日期＋頭條或命中的那一行）：點哪裡都進那份晨報，螢幕閱讀器唸得出是哪一則。 */
function Row({ date, children, byDay }: { date: string; children: ReactNode; byDay?: boolean }) {
  const weekday = new Date(`${date}T00:00:00`).toLocaleDateString('zh-TW', { weekday: 'short' })
  return (
    <li className={byDay ? 'by-day' : undefined}>
      <Link to={`/reports/${date}`}>
        <span className="ui-rows-key" data-weekday={weekday}>
          <span className="ym">{date.slice(0, 8)}</span>
          <span className="day">{date.slice(8)}</span>
        </span> <span className="ui-rows-text">{children}</span>
      </Link>
    </li>
  )
}

function Rows({ items }: { items: ReportSummary[] }) {
  return (
    <ul className="ui-rows">
      {items.length === 0 && <li>目前還沒有任何晨報。</li>}
      {items.map(({ date, headline }) => (
        <Row key={date} date={date} byDay>
          {headline}
        </Row>
      ))}
    </ul>
  )
}

/** 左欄的搜尋框：送出後改網址的 ?q=，可以分享、上一頁回得去；清空（含輸入框裡的 ×）就回到列表。 */
function SearchBox({ q }: { q: string }) {
  const [, setParams] = useSearchParams()
  // 清空時整頁換回列表、輸入框跟著重建：帶著 focusSearch 回來，焦點留在框裡，可以直接打下一個詞
  const refocus = (useLocation().state as { focusSearch?: boolean } | null)?.focusSearch === true
  // 用過就從 history 拿掉：之後從單日晨報按上一頁回來，不要又彈出鍵盤、把列表拉回頂端
  useEffect(() => {
    if (refocus) setParams({}, { replace: true })
  }, [refocus, setParams])
  const submit = (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault()
    const next = String(new FormData(e.currentTarget).get('q') ?? '').trim()
    setParams(next ? { q: next } : {})
  }
  const change = (e: ChangeEvent<HTMLInputElement>) => {
    if (q && !e.currentTarget.value) setParams({}, { state: { focusSearch: true } })
  }
  return (
    <form role="search" className="report-search" onSubmit={submit}>
      <input
        key={q}
        type="search"
        name="q"
        defaultValue={q}
        placeholder="搜尋歷史晨報"
        aria-label="搜尋歷史晨報"
        maxLength={100}
        enterKeyHint="search"
        autoFocus={refocus}
        onChange={change}
      />
    </form>
  )
}

function Side({ q, children }: { q: string; children?: ReactNode }) {
  return (
    <>
      <h1>歷史晨報</h1>
      <SearchBox q={q} />
      {children}
    </>
  )
}

const escapeRe = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')

/** 把 text 裡 q 的每個詞（空白分開、不分大小寫）包成 <mark>。 */
function highlight(text: string, q: string): ReactNode[] {
  const terms = q.split(/\s+/).filter(Boolean).toSorted((a, b) => b.length - a.length) // 長的先比，免得被短的切開
  if (!terms.length) return [text]
  const parts = text.split(new RegExp(`(${terms.map(escapeRe).join('|')})`, 'gi'))
  return parts.map((part, i) => (i % 2 ? <mark key={i}>{part}</mark> : part))
}

function SearchResults({ q }: { q: string }) {
  const { data, error } = useFetch(() => api.search(q), [q, useRecovered()])
  let body: ReactNode
  if (error) body = <Notice title="搜尋失敗">{error.message}</Notice>
  else if (!data) body = <Loading />
  else
    body = (
      <>
        <p className="report-search-count" role="status">
          {data.results.length ? `找到 ${data.results.length}${data.truncated ? '+' : ''} 筆` : `沒有找到「${q}」`}
        </p>
        <ul className="ui-rows">
          {data.results.map(({ date, text }, i) => (
            <Row key={`${date}-${i}`} date={date}>
              {highlight(text, q)}
            </Row>
          ))}
        </ul>
        {data.truncated && <p className="report-search-count">只列出最新的 {data.results.length} 筆，請用更精確的字詞。</p>}
      </>
    )
  return <ReaderShell side={<Side q={q} />}>{body}</ReaderShell>
}

export function ReportListPage() {
  const q = useSearchParams()[0].get('q')?.trim() ?? ''
  useDocumentTitle(q ? `搜尋「${q}」— 歷史晨報` : '歷史晨報')
  return q ? <SearchResults q={q} /> : <AllReports />
}

/**
 * 全部晨報。載入中、出錯、一個月、兩個月以上都是同一個 ReaderShell（左欄的搜尋框不會被換掉，載入中打的字還在）；
 * 兩個月以上依月份分組，左欄多一份月份目錄。
 */
function AllReports() {
  const { data, error } = useFetch(api.reports, [useRecovered()])
  const months = useMemo(() => (data ? groupByMonth(data) : []), [data])
  const grouped = months.length >= 2 // 只有一個月份（或沒有晨報）：分組與目錄都沒有意義，維持一張列表
  const ids = useMemo(() => (grouped ? months.map((m) => m.id) : []), [grouped, months])
  const rootRef = useRef<HTMLDivElement>(null)
  const navRef = useRef<HTMLElement>(null)
  const { activeId, onLinkClick } = useSectionNav(ids, rootRef, navRef)

  let body: ReactNode
  if (error) body = <Notice title="讀取失敗">{error.message}</Notice>
  else if (!data) body = <Loading />
  else if (!grouped) body = <Rows items={data} />
  else
    body = months.map((month) => (
      <section key={month.id} className="unit" data-unit={month.id} tabIndex={-1}>
        <h2>{month.label}</h2>
        <Rows items={month.items} />
      </section>
    ))
  return (
    <ReaderShell
      ref={rootRef}
      side={
        <Side q="">
          {grouped && (
            <Toc
              ref={navRef}
              label="月份目錄"
              groups={[{ items: months.map((month) => ({ id: month.id, label: month.label, meta: `${month.items.length} 份` })) }]}
              activeId={activeId}
              onLinkClick={onLinkClick}
            />
          )}
        </Side>
      }
    >
      {body}
    </ReaderShell>
  )
}
