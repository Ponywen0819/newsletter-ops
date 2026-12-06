import { memo, type MouseEvent, type ReactNode, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { blocksPlainText, collectBlockUids, groupReport, type Grouped, type Unit } from '../reportUnits'
import type { Adjacent, Flags, KgFlag, Mark, Marks, Report } from '../types'
import { isWide, useSectionNav } from '../useSectionNav'
import { AskBar } from './AskBar'
import { AskProvider, MAX_QUOTE_LEN, MAX_UIDS, useAskPrefill } from './AskContext'
import { BlockView, type RenderActions } from './BlockView'
import { FactFlagButton } from './FactFlagButton'
import { FeedbackButtons } from './FeedbackButtons'
import { EXTERNAL, Inline } from './Inline'
import { ReaderShell } from './ReaderShell'

type OnMark = (uid: string, mark: Mark) => void
type OnFlag = (uid: string, flag: KgFlag | '') => void

interface Votes {
  marks: Marks
  onMark: OnMark
  flags: Flags
  onFlag: OnFlag
}

function Actions({ uids, quote, votes }: { uids: string[]; quote: string; votes: Votes }) {
  const prefill = useAskPrefill()
  return (
    <FeedbackButtons uids={uids} marks={votes.marks} onChange={votes.onMark}>
      <FactFlagButton uids={uids} flags={votes.flags} onChange={votes.onFlag} />
      <Link className="fb-btn fb-kg" to={`/kg/item/${uids.join(',')}`} title="這則新聞的前因後果：知識圖譜裡相關的先前報導">
        脈絡
      </Link>
      <button type="button" className="fb-btn fb-ask" title="針對這則新聞追問" onClick={() => prefill?.(quote, uids)}>
        追問
      </button>
    </FeedbackButtons>
  )
}

function UnitView({ unit, sources, renderActions }: { unit: Unit; sources: Report['sources']; renderActions: RenderActions }) {
  const uids = unit.kind === 'sources' ? [] : collectBlockUids(unit.blocks)
  const unitQuote = unit.kind === 'sources' ? '' : blocksPlainText(unit.blocks)
  // 用 data-unit 而不是 id：自己捲動才能避開 sticky 標頭
  return (
    <section className="unit" data-unit={unit.id} data-uids={uids.length ? uids.join(',') : undefined} tabIndex={-1}>
      {unit.kind === 'sources' ? (
        <>
          <h2>資料來源</h2>
          <ol className="sources">
            {sources.map((source) => (
              <li key={source.url}>
                <a href={source.url} {...EXTERNAL}>
                  {source.title}
                </a>
              </li>
            ))}
          </ol>
        </>
      ) : (
        unit.blocks.map((block, i) => <BlockView key={i} block={block} renderActions={renderActions} unitQuote={unitQuote} />)
      )}
    </section>
  )
}

/** 晨報本體。≥1100px 左側多一份目錄（scroll-spy、j／k 切換），窄螢幕只是依序排下來。 */
/** 內文最後的「前一份／下一份」；[ ／ ] 鍵也能換（輸入框裡、帶修飾鍵時不攔截）。 */
function AdjacentNav({ prev, next }: Adjacent) {
  const navigate = useNavigate()
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.ctrlKey || e.metaKey || e.altKey) return
      if ((e.target as Element | null)?.closest?.('input, textarea, select, [contenteditable]')) return
      const target = e.key === '[' ? prev : e.key === ']' ? next : null
      if (!target) return
      e.preventDefault()
      navigate(`/reports/${target}`)
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [prev, next, navigate])
  return (
    <nav className="report-adjacent" aria-label="前後的晨報">
      {prev && (
        <Link to={`/reports/${prev}`} rel="prev">
          ← 前一份 {prev}
        </Link>
      )}
      {next && (
        <Link to={`/reports/${next}`} rel="next">
          下一份 {next} →
        </Link>
      )}
    </nav>
  )
}

type NavGroup = { label: string; units: Unit[] }
type LinkClick = (id: string) => (e: MouseEvent) => void

/** 目錄的各組（分類小標＋每則）。筆電的左欄與手機的收合目錄共用。 */
function NavGroups({ groups, activeId, onLinkClick }: { groups: NavGroup[]; activeId?: string; onLinkClick: LinkClick }) {
  return groups.map((group, gi) => (
    <div key={gi}>
      {group.label && <p className="reader-nav-title">{group.label}</p>}
      <ul>
        {group.units.map((unit) => (
          <li key={unit.id}>
            <a
              href={`#${unit.id}`}
              title={unit.label}
              aria-current={activeId !== undefined && unit.id === activeId ? 'true' : undefined}
              onClick={onLinkClick(unit.id)}
            >
              <span>{unit.label}</span>
            </a>
          </li>
        ))}
      </ul>
    </div>
  ))
}

/**
 * 窄螢幕（<1100px，沒有左欄）的目錄：內文最上面一個收合的區塊，先看今天有哪些分類、點一下跳過去。
 * 點了就收起來，捲回來時不會擋住內文。
 */
function MobileToc({ groups, onLinkClick }: { groups: NavGroup[]; onLinkClick: LinkClick }) {
  const ref = useRef<HTMLDetailsElement>(null)
  const jump: LinkClick = (id) => {
    const go = onLinkClick(id)
    return (e) => {
      go(e)
      // 帶修飾鍵（新分頁開）時照舊、目錄不收；真的跳過去了才收起來（焦點已由 goTo 移到那一則）
      if (e.defaultPrevented && ref.current) ref.current.open = false
    }
  }
  return (
    <details ref={ref} className="mobile-toc">
      <summary>本期目錄</summary>
      <nav aria-label="新聞目錄（窄螢幕）">
        <NavGroups groups={groups} onLinkClick={jump} />
      </nav>
    </details>
  )
}

/**
 * 右欄的內文。和目錄分開並 memo：捲動時目錄的「目前項」一直在換，內文（幾十則、每則一排按鈕）不必跟著重畫；
 * 按有用／沒用時才因為 votes 變了而重畫。
 */
const ReportBody = memo(function ReportBody({
  grouped,
  sources,
  renderActions,
  adjacent,
  toc,
}: {
  grouped: Grouped
  sources: Report['sources']
  renderActions: RenderActions
  adjacent: Adjacent
  toc: ReactNode
}) {
  return (
    <>
      {grouped.callout && <BlockView block={grouped.callout} renderActions={renderActions} />}
      {toc}
      {grouped.groups.map((group, gi) => (
        <div key={gi} className="group">
          {group.heading && (
            <h2 className="group-title" tabIndex={-1}>
              <Inline nodes={group.heading.inline} />
            </h2>
          )}
          {group.units.map((unit) => (
            <UnitView key={unit.id} unit={unit} sources={sources} renderActions={renderActions} />
          ))}
        </div>
      ))}
      {grouped.sources && <UnitView unit={grouped.sources} sources={sources} renderActions={renderActions} />}
      {(adjacent.prev || adjacent.next) && <AdjacentNav {...adjacent} />}
    </>
  )
})

type ViewProps = { report: Report; marks: Marks; flags?: Flags; adjacent?: Adjacent; banner?: ReactNode }

interface SelectionPopup {
  quote: string
  uids: string[]
  top: number
  left: number
}

const NO_FLAGS: Flags = {}
const NO_ADJACENT: Adjacent = {}
const IGNORE_FLAG: OnFlag = () => {}

export function ReportView({
  report,
  marks,
  onMark,
  flags = NO_FLAGS,
  onFlag = IGNORE_FLAG,
  adjacent = NO_ADJACENT,
  banner,
}: ViewProps & { onMark: OnMark; onFlag?: OnFlag }) {
  const votes: Votes = useMemo(() => ({ marks, onMark, flags, onFlag }), [marks, onMark, flags, onFlag])
  const renderActions: RenderActions = useCallback(
    (uids, quote) => <Actions uids={uids} quote={quote} votes={votes} />,
    [votes],
  )
  const grouped = useMemo(() => groupReport(report), [report])
  const ids = useMemo(() => grouped.units.map((u) => u.id), [grouped])
  const articleRef = useRef<HTMLElement>(null)
  const navRef = useRef<HTMLElement>(null)
  const { activeId, goTo, onLinkClick } = useSectionNav(ids, articleRef, navRef)
  const prefill = useAskPrefill()
  const [selPop, setSelPop] = useState<SelectionPopup | null>(null)

  // 在 article.report 內選取文字時，在選取範圍附近浮出「追問」小按鈕
  useEffect(() => {
    if (!prefill) return
    const article = articleRef.current
    if (!article) return
    const update = () => {
      const sel = window.getSelection()
      if (!sel || sel.isCollapsed || sel.rangeCount === 0) {
        setSelPop(null)
        return
      }
      const text = sel.toString().trim()
      if (!text) {
        setSelPop(null)
        return
      }
      const range = sel.getRangeAt(0)
      if (!article.contains(range.startContainer) || !article.contains(range.endContainer)) {
        setSelPop(null)
        return
      }
      const rect = range.getBoundingClientRect()
      if (rect.width === 0 && rect.height === 0) {
        setSelPop(null)
        return
      }
      const startEl =
        range.startContainer.nodeType === Node.ELEMENT_NODE
          ? (range.startContainer as Element)
          : range.startContainer.parentElement
      const uidAttr = startEl?.closest('[data-uids]')?.getAttribute('data-uids') ?? ''
      const uids = uidAttr ? uidAttr.split(',').filter(Boolean).slice(0, MAX_UIDS) : []
      const top = Math.max(8, rect.top - 36)
      const left = Math.min(Math.max(8, rect.left + rect.width / 2), Math.max(8, window.innerWidth - 40))
      setSelPop({ quote: text.slice(0, MAX_QUOTE_LEN), uids, top, left })
    }
    const clear = () => setSelPop(null)
    article.addEventListener('mouseup', update)
    article.addEventListener('touchend', update)
    document.addEventListener('selectionchange', update)
    window.addEventListener('scroll', clear, { passive: true })
    return () => {
      article.removeEventListener('mouseup', update)
      article.removeEventListener('touchend', update)
      document.removeEventListener('selectionchange', update)
      window.removeEventListener('scroll', clear)
    }
  }, [prefill])

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.ctrlKey || e.metaKey || e.altKey || !isWide()) return
      if ((e.target as Element | null)?.closest?.('input, textarea, select, [contenteditable]')) return
      const step = e.key === 'j' ? 1 : e.key === 'k' ? -1 : 0
      const target = step ? ids[ids.indexOf(activeId) + step] : undefined
      if (!target) return
      e.preventDefault()
      goTo(target)
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [ids, activeId, goTo])

  const navGroups: NavGroup[] = useMemo(
    () => [
      ...grouped.groups.map((g) => ({ label: g.heading ? g.label : '', units: g.units })),
      ...(grouped.sources ? [{ label: '', units: [grouped.sources] }] : []),
    ],
    [grouped],
  )
  const toc = useMemo(
    () => (navGroups.some((g) => g.units.length) ? <MobileToc groups={navGroups} onLinkClick={onLinkClick} /> : null),
    [navGroups, onLinkClick],
  )

  return (
    <article ref={articleRef} className="report">
      {banner}
      <ReaderShell
        side={
          <>
            {grouped.title && <BlockView block={grouped.title} renderActions={renderActions} />}
            <nav ref={navRef} className="reader-nav" aria-label="新聞目錄">
              <NavGroups groups={navGroups} activeId={activeId} onLinkClick={onLinkClick} />
            </nav>
          </>
        }
      >
        <ReportBody grouped={grouped} sources={report.sources} renderActions={renderActions} adjacent={adjacent} toc={toc} />
      </ReaderShell>
      {selPop && prefill && (
        <button
          type="button"
          className="ask-sel-btn"
          style={{ top: selPop.top, left: selPop.left }}
          onMouseDown={(e) => e.preventDefault()}
          onClick={() => {
            prefill(selPop.quote, selPop.uids)
            setSelPop(null)
            window.getSelection()?.removeAllRanges()
          }}
        >
          追問
        </button>
      )}
    </article>
  )
}

/** 晨報加上標記狀態與追問欄，以伺服器回傳的結果更新。 */
export function ReportPanel({ date, marks: initial, flags: initialFlags = {}, ...rest }: ViewProps & { date?: string }) {
  const [marks, setMarks] = useState(initial)
  const [flags, setFlags] = useState(initialFlags)
  // 固定的函式：內文 memo 了，換掉它們就等於每次都重畫
  const onMark: OnMark = useCallback((uid, mark) => setMarks((current) => ({ ...current, [uid]: mark })), [])
  const onFlag: OnFlag = useCallback(
    (uid, flag) =>
      setFlags((current) => {
        const { [uid]: _, ...others } = current
        return flag ? { ...others, [uid]: flag } : others
      }),
    [],
  )
  const titleBlock = rest.report.blocks.find((b) => b.type === 'title')
  const reportDate = date ?? (titleBlock?.type === 'title' ? (titleBlock.date ?? undefined) : undefined)
  return (
    <AskProvider>
      <ReportView {...rest} marks={marks} onMark={onMark} flags={flags} onFlag={onFlag} />
      <AskBar date={reportDate} />
    </AskProvider>
  )
}
