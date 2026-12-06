import { afterEach, describe, expect, it, vi } from 'vitest'
import { api, ApiError, AuthExpiredError } from './api'
import { mockFetch } from './test/fetchMock'
import type { AskEvent } from './types'

const today = { date: '2026-09-28', latest: '2026-09-28', report: null, marks: {} }
const READS = [
  ['today', '/api/today', () => api.today()],
  ['reports', '/api/reports', () => api.reports()],
  ['report', '/api/reports/2026-09-28', () => api.report('2026-09-28')],
] as const

/** 假的 Cache API：hit 是 path → 內容；沒列到的算沒存過。 */
function stubCaches(hit: Record<string, unknown>) {
  const match = vi.fn(async (path: string) => (path in hit ? new Response(JSON.stringify(hit[path])) : undefined))
  vi.stubGlobal('caches', { match })
  return match
}
const paths = (net: ReturnType<typeof mockFetch>) => net.calls.map((c) => c.path)

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe.each(READS)('api.%s（快取讀取）', (_name, path, read) => {
  it('連得到：照舊走網路，不碰快取', async () => {
    const match = stubCaches({})
    const net = mockFetch({ [`GET ${path}`]: () => ({ json: path === '/api/reports' ? { reports: [] } : today }) })
    await read()
    expect(paths(net)).toEqual(['/api/heartbeat', path])
    expect(match).not.toHaveBeenCalled()
  })

  it('連不上伺服器：直接回快取，不發資料請求', async () => {
    const match = stubCaches({ [path]: path === '/api/reports' ? { reports: [] } : today })
    const net = mockFetch({ 'GET /api/heartbeat': () => ({ status: 502, json: {} }) })
    await read()
    expect(paths(net)).toEqual(['/api/heartbeat'])
    expect(match).toHaveBeenCalledWith(path, { cacheName: 'api' })
  })

  it('沒有網路：不探測、不發請求，只讀快取', async () => {
    vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(false)
    stubCaches({ [path]: path === '/api/reports' ? { reports: [] } : today })
    const net = mockFetch({})
    await read()
    expect(net.calls).toEqual([])
  })

  it('連不上又沒存過：丟「連不上伺服器」（頁面顯示讀取失敗）', async () => {
    stubCaches({})
    mockFetch({ 'GET /api/heartbeat': () => ({ status: 502, json: {} }) })
    await expect(read()).rejects.toThrow('連不上伺服器')
  })

  it('登入逾時：不回快取，丟 AuthExpiredError', async () => {
    const match = stubCaches({ [path]: today })
    const net = mockFetch({ 'GET /api/heartbeat': () => ({ status: 403, json: {} }) })
    await expect(read()).rejects.toBeInstanceOf(AuthExpiredError)
    expect(match).not.toHaveBeenCalled()
    expect(paths(net)).toEqual(['/api/heartbeat'])
  })
})

describe('快取讀取：細節', () => {
  it('沒有 Cache API（非安全環境）：不會炸，當作沒存過', async () => {
    vi.stubGlobal('caches', undefined)
    mockFetch({ 'GET /api/heartbeat': () => ({ status: 502, json: {} }) })
    await expect(api.today()).rejects.toThrow('連不上伺服器')
  })

  it('重用期內連續讀三種資料，只多一次 heartbeat', async () => {
    const net = mockFetch({
      'GET /api/today': () => ({ json: today }),
      'GET /api/reports': () => ({ json: { reports: [] } }),
      'GET /api/reports/2026-09-28': () => ({ json: today }),
    })
    await api.today()
    await api.reports()
    await api.report('2026-09-28')
    expect(paths(net).filter((p) => p === '/api/heartbeat')).toHaveLength(1)
    expect(net.calls).toHaveLength(4)
  })
})

describe('不經過閘門的請求：行為不變', () => {
  it('session、auth、feedback（GET 與 POST）不探測、不讀快取，連不上時照樣報錯', async () => {
    const match = stubCaches({})
    const net = mockFetch({
      'GET /api/heartbeat': () => ({ status: 502, json: {} }),
      'GET /api/session': () => ({ json: { local: false } }),
      'GET /api/auth': () => ({ json: { state: 'missing' } }),
      'GET /api/feedback/abc': () => ({ json: { uid: 'abc' } }),
      'POST /api/feedback': () => ({ json: { uid: 'abc', mark: '+' } }),
    })
    await api.session()
    await api.auth.status()
    await api.feedbackTarget('abc')
    await api.feedback('abc', '+')
    await expect(api.auth.test()).rejects.toThrow() // 沒有路由 → 404，不是 AuthExpiredError 也不是快取
    expect(paths(net)).not.toContain('/api/heartbeat')
    expect(match).not.toHaveBeenCalled()
  })
})

describe('晨報追問 API（askStream／asks）', () => {
  it('askStream：能處理被切開在不同 chunk 的 SSE 事件與多位元組 UTF-8', async () => {
    const encoder = new TextEncoder()
    const full = encoder.encode(
      `data: {"type":"start","id":"a1"}\n\ndata: {"type":"status","text":"搜尋：台積電"}\n\ndata: {"type":"text","text":"草稿"}\n\ndata: {"type":"done","id":"a1","answer":"完成","blocks":[{"type":"paragraph","inline":[{"type":"text","text":"完成"}]}],"sources":[]}\n\n`,
    )
    // 故意在 UTF-8 字元與事件邊界中間切開
    const chunks = [full.slice(0, 15), full.slice(15, 55), full.slice(55, 62), full.slice(62, 110), full.slice(110)]
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        for (const chunk of chunks) controller.enqueue(chunk)
        controller.close()
      },
    })
    const fetchMock = vi.fn(async () => new Response(stream, { status: 200, headers: { 'Content-Type': 'text/event-stream' } }))
    vi.stubGlobal('fetch', fetchMock)

    const events: AskEvent[] = []
    await api.askStream({ question: '發生什麼事？', date: '2026-09-28' }, (ev) => events.push(ev))

    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(events).toEqual([
      { type: 'start', id: 'a1' },
      { type: 'status', text: '搜尋：台積電' },
      { type: 'text', text: '草稿' },
      { type: 'done', id: 'a1', answer: '完成', blocks: [{ type: 'paragraph', inline: [{ type: 'text', text: '完成' }] }], sources: [] },
    ])
  })

  it('askStream：非 2xx 回傳 JSON error 時丟出 ApiError', async () => {
    mockFetch({
      'POST /api/ask': () => ({ status: 409, json: { error: '另一個追問進行中' } }),
    })
    await expect(api.askStream({ question: '測試' }, () => {})).rejects.toMatchObject({
      name: 'ApiError',
      status: 409,
      message: '另一個追問進行中',
    })

    mockFetch({
      'POST /api/ask': () => ({ status: 503, json: { error: 'worker 連不上' } }),
    })
    let caught: unknown
    try {
      await api.askStream({ question: '測試' }, () => {})
    } catch (err) {
      caught = err
    }
    expect(caught).toBeInstanceOf(ApiError)
    expect((caught as ApiError).status).toBe(503)
    expect((caught as ApiError).message).toBe('worker 連不上')
  })

  it('asks：直接打 GET /api/asks?date=…，不經 heartbeat 與快取', async () => {
    const match = stubCaches({})
    const net = mockFetch({
      'GET /api/asks?date=2026-09-28': () => ({ json: { date: '2026-09-28', asks: [] } }),
    })
    const res = await api.asks('2026-09-28')
    expect(res).toEqual({ date: '2026-09-28', asks: [] })
    expect(paths(net)).toEqual(['/api/asks?date=2026-09-28'])
    expect(match).not.toHaveBeenCalled()
  })
})
