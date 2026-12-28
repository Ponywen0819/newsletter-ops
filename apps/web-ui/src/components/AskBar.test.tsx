import { act, render as rtlRender, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { ReactElement } from 'react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { check } from '../connectivity'
import { report, UID_A } from '../test/fixtures'
import type { AskEvent, AskRecord } from '../types'
import { ReportPanel } from './ReportView'

const render = (ui: ReactElement) => rtlRender(ui, { wrapper: MemoryRouter })
const encoder = new TextEncoder()

function sseResponse(events: AskEvent[]): Response {
  const payload = events.map((ev) => `data: ${JSON.stringify(ev)}\n\n`).join('')
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(encoder.encode(payload))
      controller.close()
    },
  })
  return new Response(stream, { status: 200, headers: { 'Content-Type': 'text/event-stream' } })
}

function controllableStream(): {
  response: Response
  push: (ev: AskEvent) => void
  close: () => void
} {
  let ctrl!: ReadableStreamDefaultController<Uint8Array>
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      ctrl = controller
    },
  })
  return {
    response: new Response(stream, { status: 200, headers: { 'Content-Type': 'text/event-stream' } }),
    push: (ev) => ctrl.enqueue(encoder.encode(`data: ${JSON.stringify(ev)}\n\n`)),
    close: () => ctrl.close(),
  }
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('AskBar 與 ReportPanel 整合', () => {
  it('面板展開時，在捲不動的地方捲動不會帶動背後的報告', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ date: '2026-07-18', asks: [] })))
    render(<ReportPanel report={report} marks={{}} />)
    const input = screen.getByLabelText('追問內容')
    // false 表示已被 preventDefault
    const wheel = (el: Element) => el.dispatchEvent(new WheelEvent('wheel', { bubbles: true, cancelable: true }))
    expect(wheel(input)).toBe(true)
    await userEvent.click(input)
    const collapse = await screen.findByRole('button', { name: '收合' })
    expect(wheel(collapse)).toBe(false)
    expect(wheel(input)).toBe(false)
    await userEvent.click(collapse)
    expect(wheel(input)).toBe(true)
  })

  it('第一次展開時載入當日歷史追問；收合再展開不重複請求', async () => {
    const history: AskRecord[] = [
      {
        id: 'h1',
        at: '2026-09-28T08:15:00Z',
        question: '這件事的背景是什麼？',
        quote: '發生什麼：X900',
        uids: [UID_A],
        status: 'ok',
        answer: '背景說明',
        blocks: [
          {
            type: 'paragraph',
            inline: [
              { type: 'text', text: '見 ' },
              { type: 'link', href: 'https://example.com/bg', children: [{ type: 'text', text: '延伸閱讀' }] },
            ],
          },
        ],
        sources: [{ title: '來源 A', url: 'https://example.com/a' }],
      },
    ]
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input) === '/api/asks?date=2026-09-28') {
        return new Response(JSON.stringify({ date: '2026-09-28', asks: history }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        })
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200, headers: { 'Content-Type': 'application/json' } })
    })
    vi.stubGlobal('fetch', fetchMock)

    render(<ReportPanel date="2026-09-28" report={report} marks={{}} />)
    expect(fetchMock.mock.calls.some(([url]) => String(url).startsWith('/api/asks'))).toBe(false)

    await userEvent.click(screen.getByLabelText('追問內容'))
    expect(await screen.findByText('這件事的背景是什麼？')).toBeInTheDocument()
    const quoteEl = screen.getByText('發生什麼：X900')
    expect(quoteEl.tagName).toBe('BLOCKQUOTE')
    const extLink = screen.getByRole('link', { name: '延伸閱讀' })
    expect(extLink).toHaveAttribute('target', '_blank')
    expect(extLink).toHaveAttribute('rel', 'noopener noreferrer')

    // 收合後再展開不重抓
    await userEvent.click(screen.getByRole('button', { name: '收合' }))
    await userEvent.click(screen.getByRole('button', { name: /展開/ }))
    const asksCalls = fetchMock.mock.calls.filter(([url]) => String(url).startsWith('/api/asks'))
    expect(asksCalls).toHaveLength(1)
  })

  it('送出後依 SSE 事件顯示狀態、草稿與最終回答', async () => {
    const stream = controllableStream()
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url === '/api/asks?date=2026-09-28') {
        return new Response(JSON.stringify({ date: '2026-09-28', asks: [] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        })
      }
      if (url === '/api/ask' && init?.method === 'POST') return stream.response
      return new Response(JSON.stringify({ ok: true }), { status: 200 })
    })
    vi.stubGlobal('fetch', fetchMock)

    render(<ReportPanel date="2026-09-28" report={report} marks={{}} />)
    const input = screen.getByLabelText('追問內容')
    await userEvent.type(input, '這個影響多大？')
    await userEvent.click(screen.getByRole('button', { name: '送出' }))

    expect(screen.getByRole('button', { name: '停止' })).toBeInTheDocument()
    await act(async () => {
      stream.push({ type: 'start', id: 's1' })
      stream.push({ type: 'status', text: '搜尋：X900 規格' })
    })
    expect(await screen.findByText('搜尋：X900 規格')).toBeInTheDocument()

    await act(async () => {
      stream.push({ type: 'text', text: '初步分析：' })
      stream.push({ type: 'text', text: '影響顯著' })
    })
    expect(await screen.findByText('初步分析：影響顯著')).toBeInTheDocument()

    await act(async () => {
      stream.push({
        type: 'done',
        id: 's1',
        answer: '正式回答內容',
        blocks: [{ type: 'paragraph', inline: [{ type: 'text', text: '正式回答內容' }] }],
        sources: [],
      })
      stream.close()
    })
    expect(await screen.findByText('正式回答內容')).toBeInTheDocument()
    await waitFor(() => expect(screen.queryByRole('button', { name: '停止' })).toBeNull())
  })

  it('error 事件依 kind 顯示對應中文說明', async () => {
    const responses: AskEvent[] = [
      { type: 'error', kind: 'limit', message: 'limit' },
      { type: 'error', kind: 'auth', message: 'auth' },
      { type: 'error', kind: 'quota', message: 'quota' },
      { type: 'error', kind: 'timeout', message: 'timeout' },
      { type: 'error', kind: 'failed', message: '自訂失敗訊息' },
    ]
    let idx = 0
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url === '/api/asks?date=2026-09-28') {
        return new Response(JSON.stringify({ date: '2026-09-28', asks: [] }), { status: 200 })
      }
      if (url === '/api/ask' && init?.method === 'POST') {
        return sseResponse([responses[idx++]!])
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 })
    })
    vi.stubGlobal('fetch', fetchMock)

    render(<ReportPanel date="2026-09-28" report={report} marks={{}} />)
    const input = screen.getByLabelText('追問內容')

    for (const [q, expected] of [
      ['q1', '今天的追問次數已用完'],
      ['q2', 'LLM 端點設定問題'],
      ['q3', '模型額度用完了'],
      ['q4', '追問逾時'],
      ['q5', '自訂失敗訊息'],
    ] as const) {
      await userEvent.type(input, q)
      await userEvent.click(screen.getByRole('button', { name: '送出' }))
      expect(await screen.findByText(expected, { exact: false })).toBeInTheDocument()
    }
    expect(screen.queryByRole('link', { name: '前往授權' })).toBeNull() // 端點設定問題沒有網頁入口
  })

  it('按 Actions 的「追問」出現引文 chip、聚焦輸入框、可清除，送出時帶入 quote 與 uids', async () => {
    const askBodies: unknown[] = []
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url === '/api/asks?date=2026-09-28') {
        return new Response(JSON.stringify({ date: '2026-09-28', asks: [] }), { status: 200 })
      }
      if (url === '/api/ask' && init?.method === 'POST') {
        askBodies.push(JSON.parse(String(init.body)))
        return sseResponse([{ type: 'done', id: 'd1', answer: '好', blocks: [], sources: [] }])
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 })
    })
    vi.stubGlobal('fetch', fetchMock)

    render(<ReportPanel date="2026-09-28" report={report} marks={{}} />)
    const fb = document.querySelector<HTMLElement>('.fb')!
    await userEvent.click(within(fb).getByRole('button', { name: '追問' }))

    const chip = document.querySelector<HTMLElement>('.ask-chip')!
    expect(chip).not.toBeNull()
    expect(chip.textContent).toContain('重點 <標題>')
    expect(document.activeElement).toBe(screen.getByLabelText('追問內容'))

    await userEvent.click(screen.getByRole('button', { name: '清除引文' }))
    expect(document.querySelector('.ask-chip')).toBeNull()

    // 再點一次並送出，確認 body 帶上 quote、uids、date
    await userEvent.click(within(fb).getByRole('button', { name: '追問' }))
    await userEvent.type(screen.getByLabelText('追問內容'), '詳情？')
    await userEvent.click(screen.getByRole('button', { name: '送出' }))

    await waitFor(() => expect(askBodies).toHaveLength(1))
    expect(askBodies[0]).toMatchObject({
      question: '詳情？',
      uids: [UID_A],
      date: '2026-09-28',
    })
    expect((askBodies[0] as { quote?: string }).quote).toContain('重點 <標題>')
  })

  it('離線時停用輸入並提示「離線時無法追問」', async () => {
    vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(false)
    await check(true)
    render(<ReportPanel date="2026-09-28" report={report} marks={{}} />)
    expect(screen.getByLabelText('追問內容')).toBeDisabled()
    expect(screen.getByText('離線時無法追問')).toBeInTheDocument()
  })
})
