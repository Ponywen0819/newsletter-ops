import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { App } from './App'
import { mockFetch } from './test/fetchMock'
import { report, UID_A } from './test/fixtures'

function open(path: string, routes: Parameters<typeof mockFetch>[0], local = false) {
  const net = mockFetch({ 'GET /api/session': () => ({ json: { local } }), ...routes })
  render(
    <MemoryRouter initialEntries={[path]}>
      <App />
    </MemoryRouter>,
  )
  return net
}

describe('路由', () => {
  it('/ 有當日晨報：畫出來，標題帶日期，標記來自伺服器', async () => {
    open('/', { 'GET /api/today': () => ({ json: { date: '2026-09-28', latest: '2026-09-28', report, marks: { [UID_A]: '+' } } }) })
    expect(await screen.findByRole('heading', { level: 1, name: '每日晨間簡報' })).toBeInTheDocument()
    await waitFor(() => expect(document.title).toBe('每日晨間簡報 2026-09-28')) // 標題在 effect 裡設
    expect(document.querySelectorAll('[aria-pressed="true"]')).toHaveLength(1)
  })

  it('/ 當日還沒產出：舊的副本（沒有 fallback）說明並連到最新一份', async () => {
    open('/', { 'GET /api/today': () => ({ json: { date: '2026-10-03', latest: '2026-10-02', report: null, marks: {} } }) })
    expect(await screen.findByRole('heading', { name: '2026-10-03 的晨報還沒產出' })).toBeInTheDocument()
    expect(screen.getByRole('link', { name: '2026-10-02' })).toHaveAttribute('href', '/reports/2026-10-02')
  })

  it('/ 當日還沒產出、有 fallback：上方提示，下面直接是最新一份', async () => {
    const fallback = { date: '2026-10-02', report, marks: { [UID_A]: '+' }, prev: '2026-10-01', next: null }
    const run = { trigger: 'schedule', started_at: 'a', finished_at: 'b', exit_code: 3, step: 'collect' }
    open('/', { 'GET /api/today': () => ({ json: { date: '2026-10-03', latest: '2026-10-02', report: null, marks: {}, fallback, run } }) })
    const banner = (await screen.findByText('2026-10-03 的晨報產生失敗')).closest('p')
    expect(banner).toHaveAttribute('role', 'status')
    expect(banner).toHaveTextContent('2026-10-03 的晨報產生失敗：在「蒐集新聞」這步失敗（exit 3）')
    expect(banner).toHaveTextContent('下面是最新一份（2026-10-02）')
    expect(screen.getByRole('heading', { level: 1, name: '每日晨間簡報' })).toBeInTheDocument()
    expect(document.querySelectorAll('[aria-pressed="true"]')).toHaveLength(1)
    expect(screen.getByRole('link', { name: '← 前一份 2026-10-01' })).toBeInTheDocument()
    await waitFor(() => expect(document.title).toBe('每日晨間簡報 2026-10-02'))
    cleanup()

    open('/', { 'GET /api/today': () => ({ json: { date: '2026-10-03', latest: '2026-10-02', report: null, marks: {}, fallback } }) })
    expect((await screen.findByText('2026-10-03 的晨報還沒產出')).closest('p')).toHaveTextContent(
      '2026-10-03 的晨報還沒產出。下面是最新一份（2026-10-02）',
    )
  })

  it.each([
    [{ finished_at: null, exit_code: null, step: null }, '2026-10-03 的晨報正在產生', '完成後這一頁會自己換成新的晨報'],
    [{ finished_at: 'b', exit_code: 3, step: 'collect' }, '2026-10-03 的晨報產生失敗', '在「蒐集新聞」這步失敗（exit 3），30 分鐘後會自動重跑一次'],
    [{ finished_at: 'b', exit_code: 3, step: 'collect', trigger: 'retry' }, '2026-10-03 的晨報產生失敗', '不會自動重跑'],
    [{ finished_at: 'b', exit_code: 5, step: 'write' }, '2026-10-03 的晨報產生失敗', '不會自動重跑'],
  ])('/ 當日沒有晨報、有執行紀錄：說明狀態 %#', async (run, title, text) => {
    const rec = { trigger: 'schedule', started_at: 'a', ...run }
    open('/', { 'GET /api/today': () => ({ json: { date: '2026-10-03', latest: null, report: null, marks: {}, run: rec } }) })
    expect(await screen.findByRole('heading', { name: title })).toBeInTheDocument()
    expect(screen.getByText(text, { exact: false })).toBeInTheDocument()
  })

  it('/ 晨報正在產生：每分鐘再問一次，好了就直接換上，中間不閃「載入中」', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    let ready = false
    const running = { trigger: 'schedule', started_at: 'a', finished_at: null, exit_code: null, step: null }
    open('/', {
      'GET /api/today': () => ({
        json: ready
          ? { date: '2026-10-03', latest: '2026-10-03', report, marks: {} }
          : { date: '2026-10-03', latest: null, report: null, marks: {}, run: running },
      }),
    })
    expect(await screen.findByRole('heading', { name: '2026-10-03 的晨報正在產生' })).toBeInTheDocument()
    ready = true
    await act(() => vi.advanceTimersByTimeAsync(60_000))
    expect(screen.queryByText('載入中…')).not.toBeInTheDocument()
    expect(await screen.findByRole('heading', { level: 1, name: '每日晨間簡報' })).toBeInTheDocument()
    vi.useRealTimers()
  })

  it('/ 晨報正在產生、下面顯示最新一份：重問失敗（網路瞬斷）照舊顯示，不換成錯誤頁；回到前景馬上重問', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    let mode: 'running' | 'down' | 'ready' = 'running'
    const fallback = { date: '2026-10-02', report, marks: {}, prev: null, next: null }
    const running = { trigger: 'schedule', started_at: 'a', finished_at: null, exit_code: null, step: null }
    const net = open('/', {
      'GET /api/today': () =>
        mode === 'down'
          ? { status: 503, json: { error: 'x' } } // 閘道暫時錯誤
          : mode === 'ready'
            ? { json: { date: '2026-10-03', latest: '2026-10-03', report, marks: {} } }
            : { json: { date: '2026-10-03', latest: '2026-10-02', report: null, marks: {}, fallback, run: running } },
    })
    expect(await screen.findByText('2026-10-03 的晨報正在產生')).toBeInTheDocument()
    mode = 'down'
    await act(() => vi.advanceTimersByTimeAsync(60_000))
    await waitFor(() => expect(net.calls.filter((c) => c.path === '/api/today')).toHaveLength(2))
    expect(screen.getByText('2026-10-03 的晨報正在產生')).toBeInTheDocument() // 舊晨報與提示都還在
    expect(screen.queryByRole('heading', { name: '讀取失敗' })).toBeNull()
    mode = 'ready'
    await act(async () => void document.dispatchEvent(new Event('visibilitychange'))) // 回到前景：不必等滿一分鐘
    await waitFor(() => expect(screen.queryByText('2026-10-03 的晨報正在產生')).toBeNull())
    vi.useRealTimers()
  })

  it('/ 正在顯示舊晨報時，伺服器確定的錯誤（500）要讓人看到，不默默沿用', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    let broken = false
    const fallback = { date: '2026-10-02', report, marks: {}, prev: null, next: null }
    const running = { trigger: 'schedule', started_at: 'a', finished_at: null, exit_code: null, step: null }
    open('/', {
      'GET /api/today': () =>
        broken
          ? { status: 500, json: { error: '報告格式不符' } }
          : { json: { date: '2026-10-03', latest: '2026-10-02', report: null, marks: {}, fallback, run: running } },
    })
    expect(await screen.findByText('2026-10-03 的晨報正在產生')).toBeInTheDocument()
    broken = true
    await act(() => vi.advanceTimersByTimeAsync(60_000))
    expect(await screen.findByRole('heading', { name: '讀取失敗' })).toBeInTheDocument()
    expect(screen.getByText('報告格式不符')).toBeInTheDocument()
    vi.useRealTimers()
  })

  it.each([
    [{ exit_code: 3, trigger: 'schedule' }, null], // 30 分鐘後會自動重跑：不叫人手動
    [{ exit_code: 3, trigger: 'retry' }, ['到維運頁重跑', '/ops']],
    [{ exit_code: 5, trigger: 'schedule' }, null], // 端點設定問題：沒有網頁入口，只有文字說明
  ])('/ 產生失敗的處理入口（本機）%#', async (over, link) => {
    const run = { started_at: 'a', finished_at: 'b', step: 'collect', ...over }
    open('/', { 'GET /api/today': () => ({ json: { date: '2026-10-03', latest: null, report: null, marks: {}, run } }) }, true)
    await screen.findByRole('heading', { name: '2026-10-03 的晨報產生失敗' })
    await waitFor(() => expect(screen.getByRole('link', { name: '維運' })).toBeInTheDocument()) // session 已經到了
    const found = screen.queryAllByRole('link', { name: /重跑/ }).map((a) => [a.textContent, a.getAttribute('href')])
    expect(found).toEqual(link ? [link] : [])
  })

  it('exit 5（LLM 端點設定問題）：沒有連結，只有文字說明', async () => {
    const run = { started_at: 'a', finished_at: 'b', step: 'collect', exit_code: 5, trigger: 'schedule' }
    open('/', { 'GET /api/today': () => ({ json: { date: '2026-10-03', latest: null, report: null, marks: {}, run } }) }, true)
    await screen.findByRole('heading', { name: '2026-10-03 的晨報產生失敗' })
    expect(screen.getByText(/LLM 端點設定問題，請在主機上處理/)).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: /授權/ })).toBeNull()
  })

  it('/ 開著過夜的 App：回到前景時上次載入超過 10 分鐘就重問，換成今天的晨報', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    let day = '2026-10-02'
    const net = open('/', { 'GET /api/today': () => ({ json: { date: day, latest: day, report, marks: {} } }) })
    await screen.findByRole('heading', { level: 1, name: '每日晨間簡報' })
    await act(async () => void document.dispatchEvent(new Event('visibilitychange'))) // 剛載入：不重問
    expect(net.calls.filter((c) => c.path === '/api/today')).toHaveLength(1)
    day = '2026-10-03'
    await act(() => vi.advanceTimersByTimeAsync(11 * 60_000))
    await act(async () => void document.dispatchEvent(new Event('visibilitychange')))
    await waitFor(() => expect(document.title).toBe('每日晨間簡報 2026-10-03'))
    vi.useRealTimers()
  })

  it('/ 讀取失敗：可以再試一次', async () => {
    let fail = true
    open('/', {
      'GET /api/today': () => (fail ? { status: 500, json: { error: '壞了' } } : { json: { date: '2026-09-28', latest: '2026-09-28', report, marks: {} } }),
    })
    expect(await screen.findByRole('heading', { name: '讀取失敗' })).toBeInTheDocument()
    fail = false
    await userEvent.click(screen.getByRole('button', { name: '再試一次' }))
    expect(await screen.findByRole('heading', { level: 1, name: '每日晨間簡報' })).toBeInTheDocument()
  })

  it('/ 產生失敗：本機給維運頁的連結；提示在整個版面最上面（手機先看到它，不是舊晨報的標題）', async () => {
    const fallback = { date: '2026-10-02', report, marks: {}, prev: null, next: null }
    const run = { trigger: 'retry', started_at: 'a', finished_at: 'b', exit_code: 3, step: 'collect' }
    open('/', { 'GET /api/today': () => ({ json: { date: '2026-10-03', latest: '2026-10-02', report: null, marks: {}, fallback, run } }) }, true)
    const banner = (await screen.findByText('2026-10-03 的晨報產生失敗')).closest('p')!
    expect(await within(banner).findByRole('link', { name: '到維運頁重跑' })).toHaveAttribute('href', '/ops')
    expect(banner.nextElementSibling).toHaveClass('ui-reader') // 在兩欄版面之前
  })

  it('/ 當日跑成功但還沒有晨報檔：照一般的還沒產出', async () => {
    const run = { trigger: 'schedule', started_at: 'a', finished_at: 'b', exit_code: 0, step: null }
    open('/', { 'GET /api/today': () => ({ json: { date: '2026-10-03', latest: null, report: null, marks: {}, run } }) })
    expect(await screen.findByRole('heading', { name: '2026-10-03 的晨報還沒產出' })).toBeInTheDocument()
  })

  it('/reports/<date>：內文最後有前一份／下一份；今日頁只有前一份', async () => {
    open('/reports/2026-09-28', {
      'GET /api/reports/2026-09-28': () => ({ json: { date: '2026-09-28', report, marks: {}, prev: '2026-09-27', next: '2026-09-29' } }),
    })
    const adjacent = within(await screen.findByRole('navigation', { name: '前後的晨報' }))
    expect(adjacent.getByRole('link', { name: '← 前一份 2026-09-27' })).toHaveAttribute('href', '/reports/2026-09-27')
    expect(adjacent.getByRole('link', { name: '下一份 2026-09-29 →' })).toHaveAttribute('href', '/reports/2026-09-29')
    cleanup()

    open('/', { 'GET /api/today': () => ({ json: { date: '2026-09-28', latest: '2026-09-28', report, marks: {}, prev: '2026-09-27', next: null } }) })
    const today = within(await screen.findByRole('navigation', { name: '前後的晨報' }))
    expect(today.getAllByRole('link').map((a) => a.textContent)).toEqual(['← 前一份 2026-09-27'])
    cleanup()

    // [ ／ ] 換到前一份／下一份
    open('/reports/2026-09-28', {
      'GET /api/reports/2026-09-28': () => ({ json: { date: '2026-09-28', report, marks: {}, prev: '2026-09-27', next: null } }),
      'GET /api/reports/2026-09-27': () => ({ json: { date: '2026-09-27', report, marks: {}, prev: null, next: '2026-09-28' } }),
    })
    await screen.findByRole('navigation', { name: '前後的晨報' })
    await waitFor(() => expect(document.title).toBe('每日晨間簡報 2026-09-28'))
    await userEvent.keyboard(']') // 沒有下一份：不動
    expect(document.title).toBe('每日晨間簡報 2026-09-28')
    await userEvent.keyboard('[[') // user-event 裡 [ 要寫兩個
    await waitFor(() => expect(document.title).toBe('每日晨間簡報 2026-09-27'))
    cleanup()

    open('/reports/2026-09-28', { 'GET /api/reports/2026-09-28': () => ({ json: { date: '2026-09-28', report, marks: {} } }) }) // 舊副本沒有這兩欄
    await screen.findByRole('heading', { level: 1, name: '每日晨間簡報' })
    expect(screen.queryByRole('navigation', { name: '前後的晨報' })).toBeNull()
  })

  it('/stats：從歷史晨報的左欄連過去', async () => {
    open('/reports', { 'GET /api/reports': () => ({ json: { reports: [] } }) })
    expect(within(document.querySelector('.ui-reader-side') as HTMLElement).getByRole('link', { name: '回饋統計 →' })).toHaveAttribute('href', '/stats')
  })

  it('/stats：三組表格（則數多的在前、比例）；沒有回饋時說明', async () => {
    open('/stats', {
      'GET /api/feedback-stats': () => ({
        json: { total: 3, groups: { source: [{ name: 'BBC', pos: 2, neg: 1 }], topic: [{ name: 'world', pos: 2, neg: 1 }], keyword: [] } },
      }),
    })
    expect(await screen.findByRole('heading', { level: 1, name: '回饋統計' })).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: '來源' })).toBeInTheDocument()
    expect(within(screen.getByRole('table', { name: '來源' })).getByRole('row', { name: 'BBC 2 1 67%' })).toBeInTheDocument()
    expect(screen.queryByRole('heading', { name: '命中的關鍵字' })).toBeNull() // 空的組不顯示
    cleanup()

    open('/stats', { 'GET /api/feedback-stats': () => ({ json: { total: 0, groups: { source: [], topic: [], keyword: [] } } }) })
    expect(await screen.findByText(/還沒有任何回饋/)).toBeInTheDocument()
  })

  it('/ 一份晨報都沒有', async () => {
    open('/', { 'GET /api/today': () => ({ json: { date: '2026-10-03', latest: null, report: null, marks: {} } }) })
    expect(await screen.findByText('目前還沒有任何晨報。')).toBeInTheDocument()
  })

  it('/reports 列表：連到單日；沒有晨報時的提示', async () => {
    open('/reports', {
      'GET /api/reports': () => ({ json: { reports: [{ date: '2026-09-28', headline: '某事發生' }, { date: '2026-09-27', headline: '' }] } }),
      'GET /api/reports/2026-09-28': () => ({ json: { date: '2026-09-28', report, marks: {} } }),
    })
    const link = await screen.findByRole('link', { name: /^2026-09-28/ })
    expect(link.parentElement).toHaveTextContent('某事發生')
    await userEvent.click(link)
    expect(await screen.findByRole('heading', { level: 1, name: '每日晨間簡報' })).toBeInTheDocument()
  })

  it('/reports 空的', async () => {
    open('/reports', { 'GET /api/reports': () => ({ json: { reports: [] } }) })
    expect(await screen.findByText('目前還沒有任何晨報。')).toBeInTheDocument()
  })

  it('/reports/<date>：找不到 → 找不到頁面；報告壞了 → 顯示原因', async () => {
    open('/reports/2026-01-01', {})
    expect(await screen.findByRole('heading', { name: '找不到頁面' })).toBeInTheDocument()
  })

  it('/reports/<date>：報告格式不符時顯示伺服器給的原因', async () => {
    open('/reports/2026-09-26', {
      'GET /api/reports/2026-09-26': () => ({ status: 500, json: { error: '報告格式不符：找不到「> **今日頭條：** …」那一行' } }),
    })
    expect(await screen.findByRole('heading', { name: '讀取失敗' })).toBeInTheDocument()
    expect(screen.getByText(/報告格式不符：找不到/)).toBeInTheDocument()
  })

  it('不認得的路徑 → 找不到頁面，導覽仍在', async () => {
    open('/nope', {})
    expect(await screen.findByRole('heading', { name: '找不到頁面' })).toBeInTheDocument()
    const nav = within(screen.getByRole('navigation'))
    expect(nav.getByRole('link', { name: '今日晨報' })).toBeInTheDocument()
    expect(nav.getByRole('link', { name: '歷史晨報' })).toBeInTheDocument()
  })

  it('導覽有配色切換，每個頁面都有（包含找不到頁面）', async () => {
    open('/nope', {})
    await screen.findByRole('heading', { name: '找不到頁面' })
    expect(within(screen.getByRole('navigation')).getByRole('combobox', { name: '配色' })).toBeInTheDocument()
  })

  it('導覽有站名「晨報」，是純文字、不是連結（免得跟「今日晨報」重複）', async () => {
    open('/nope', {})
    await screen.findByRole('heading', { name: '找不到頁面' })
    const nav = within(screen.getByRole('navigation'))
    expect(nav.getByText('晨報')).toBeInTheDocument()
    expect(nav.queryByRole('link', { name: '晨報' })).toBeNull()
  })

  it('導覽的「維運」只在本機出現；問不到 session 時當作不是本機', async () => {
    open('/nope', {}, true)
    expect(await screen.findByRole('link', { name: '維運' })).toBeInTheDocument()
  })

  it('後端連不上：session 失敗不影響晨報，只是沒有維運連結', async () => {
    open('/', { 'GET /api/session': () => ({ status: 502, json: {} }), 'GET /api/today': () => ({ json: { date: '2026-09-28', latest: null, report, marks: {} } }) })
    expect(await screen.findByRole('heading', { level: 1, name: '每日晨間簡報' })).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: '維運' })).toBeNull()
  })
})

// 外框（桌機寬度的標頭與卡片寬度）由路由決定，不看內容渲染了什麼：
// 內容還沒回來、出錯、找不到時外框也不能變，否則站內切換會跳
describe('版面由路由決定', () => {
  const layout = () => document.querySelector('[data-layout]')?.getAttribute('data-layout')
  const never = () => new Promise<never>(() => {}) // fetch 一直沒回來＝停在載入中

  it.each([
    ['/', 'reader'],
    ['/reports', 'reader'],
    ['/reports/2026-09-28', 'reader'],
    [`/feedback/${UID_A}`, 'single'],
    ['/nope', 'single'],
  ])('%s → %s', (path, expected) => {
    open(path, { 'GET /api/today': never, 'GET /api/reports': never, 'GET /api/reports/2026-09-28': never, [`GET /api/feedback/${UID_A}`]: never })
    expect(layout()).toBe(expected)
  })

  it('reader 路由的載入中、讀取失敗、找不到、當日未產出，都在右欄（白底內文）裡', async () => {
    const body = () => document.querySelector('.ui-reader-body')
    open('/', { 'GET /api/today': never })
    expect(body()).toHaveTextContent('載入中…')
    cleanup()

    open('/', { 'GET /api/today': () => ({ status: 500, json: { error: '壞了' } }) })
    expect(await screen.findByRole('heading', { name: '讀取失敗' })).toBeInTheDocument()
    expect(body()).toContainElement(screen.getByRole('heading', { name: '讀取失敗' }))
    cleanup()

    open('/', { 'GET /api/today': () => ({ json: { date: '2026-10-03', latest: null, report: null, marks: {} } }) })
    expect(await screen.findByRole('heading', { name: '2026-10-03 的晨報還沒產出' })).toBeInTheDocument()
    expect(body()).toContainElement(screen.getByRole('heading', { name: '2026-10-03 的晨報還沒產出' }))
    cleanup()

    open('/reports/2026-01-01', {})
    expect(await screen.findByRole('heading', { name: '找不到頁面' })).toBeInTheDocument()
    expect(body()).toContainElement(screen.getByRole('heading', { name: '找不到頁面' }))
  })

  it('/reports：標題在左欄、日期列表在右欄；載入中與讀取失敗的外框一樣', async () => {
    const side = () => document.querySelector('.ui-reader-side')
    const body = () => document.querySelector('.ui-reader-body')
    open('/reports', { 'GET /api/reports': never })
    expect(body()).toHaveTextContent('載入中…')
    expect(side()).toContainElement(screen.getByRole('searchbox', { name: '搜尋歷史晨報' })) // 載入中也能搜尋
    cleanup()

    open('/reports', { 'GET /api/reports': () => ({ status: 500, json: { error: '壞了' } }) })
    expect(await screen.findByRole('heading', { name: '讀取失敗' })).toBeInTheDocument()
    expect(body()).toContainElement(screen.getByRole('heading', { name: '讀取失敗' }))
    cleanup()

    open('/reports', { 'GET /api/reports': () => ({ json: { reports: [{ date: '2026-09-28', headline: '某事發生' }] } }) })
    const link = await screen.findByRole('link', { name: /^2026-09-28/ })
    expect(side()).toContainElement(screen.getByRole('heading', { level: 1, name: '歷史晨報' }))
    expect(body()).toContainElement(link)
  })

  it('/reports?q=：列出含字詞的行、標出字詞、連到那一天', async () => {
    open('/reports?q=nvidia', {
      'GET /api/search?q=nvidia': () => ({
        json: { q: 'nvidia', results: [{ date: '2026-09-28', text: 'NVIDIA 發表新晶片，Nvidia 股價上漲' }], truncated: false },
      }),
    })
    expect(await screen.findByText('找到 1 筆')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: /^2026-09-28/ })).toHaveAttribute('href', '/reports/2026-09-28')
    expect([...document.querySelectorAll('.ui-rows mark')].map((m) => m.textContent)).toEqual(['NVIDIA', 'Nvidia'])
    expect(screen.getByRole('searchbox')).toHaveValue('nvidia')
    await waitFor(() => expect(document.title).toBe('搜尋「nvidia」— 歷史晨報'))
    cleanup()

    // 多個詞：每個都標
    open('/reports?q=nvidia%20%E8%82%A1%E5%83%B9', {
      'GET /api/search?q=nvidia%20%E8%82%A1%E5%83%B9': () => ({
        json: { q: 'nvidia 股價', results: [{ date: '2026-09-28', text: 'Nvidia 股價上漲（a.b）' }], truncated: false },
      }),
    })
    await screen.findByText('找到 1 筆')
    expect([...document.querySelectorAll('.ui-rows mark')].map((m) => m.textContent)).toEqual(['Nvidia', '股價'])
  })

  it('/reports 搜尋：送出就查；沒有結果、太多結果、失敗各有說明；清空回列表', async () => {
    open('/reports', {
      'GET /api/reports': () => ({ json: { reports: [{ date: '2026-09-28', headline: '某事發生' }] } }),
      'GET /api/search?q=%E6%B2%92%E6%9C%89': () => ({ json: { q: '沒有', results: [], truncated: false } }),
      'GET /api/search?q=a': () => ({ json: { q: 'a', results: [{ date: '2026-09-28', text: 'a' }], truncated: true } }),
      'GET /api/search?q=x': () => ({ status: 500, json: { error: '壞了' } }),
    })
    await userEvent.type(await screen.findByRole('searchbox'), '沒有') // 列表還在載入時就開始打字
    await screen.findByRole('link', { name: /^2026-09-28/ })
    expect(screen.getByRole('searchbox')).toHaveValue('沒有') // 資料到了，搜尋框沒被換掉
    await userEvent.type(screen.getByRole('searchbox'), '{Enter}')
    expect(await screen.findByText('沒有找到「沒有」')).toBeInTheDocument()
    await userEvent.clear(screen.getByRole('searchbox'))
    await userEvent.type(screen.getByRole('searchbox'), 'a{Enter}')
    expect(await screen.findByText('找到 1+ 筆')).toBeInTheDocument()
    expect(screen.getByText(/只列出最新的 1 筆/)).toBeInTheDocument()
    await userEvent.clear(screen.getByRole('searchbox'))
    await userEvent.type(screen.getByRole('searchbox'), 'x{Enter}')
    expect(await screen.findByRole('heading', { name: '搜尋失敗' })).toBeInTheDocument()
    await userEvent.clear(screen.getByRole('searchbox'))
    await userEvent.type(screen.getByRole('searchbox'), '{Enter}')
    expect(await screen.findByRole('link', { name: /^2026-09-28/ })).toBeInTheDocument()
  })

  it('/reports 搜尋結果：每列整列是連結（名稱含命中的那行）；把搜尋框清空就回列表、焦點留在框裡', async () => {
    open('/reports?q=a', {
      'GET /api/reports': () => ({ json: { reports: [{ date: '2026-09-28', headline: '某事發生' }] } }),
      'GET /api/search?q=a': () => ({
        json: { q: 'a', results: [{ date: '2026-09-28', text: 'a 第一行' }, { date: '2026-09-28', text: 'a 第二行' }], truncated: false },
      }),
    })
    const rows = await screen.findAllByRole('link', { name: /^2026-09-28 a 第/ })
    expect(rows.map((a) => a.getAttribute('href'))).toEqual(['/reports/2026-09-28', '/reports/2026-09-28'])
    expect(rows[0]).not.toHaveAccessibleName(rows[1]!.textContent ?? '') // 同一天兩筆：名稱分得出來
    await userEvent.clear(screen.getByRole('searchbox')) // 刪光（含按輸入框裡的 ×）
    expect(await screen.findByRole('link', { name: '2026-09-28 某事發生' })).toBeInTheDocument()
    expect(screen.queryByText(/找到/)).not.toBeInTheDocument()
    expect(screen.getByRole('searchbox')).toHaveFocus()
    await userEvent.type(screen.getByRole('searchbox'), 'a{Enter}') // 直接打下一個詞
    expect(await screen.findByText('找到 2 筆')).toBeInTheDocument()
  })

  it('站內切換首頁 → 歷史 → 單日，外框一直是 reader；點到 single 的頁面才換', async () => {
    open('/', {
      'GET /api/today': () => ({ json: { date: '2026-09-28', latest: '2026-09-28', report, marks: {} } }),
      'GET /api/reports': () => ({ json: { reports: [{ date: '2026-09-28', headline: '某事發生' }] } }),
      'GET /api/reports/2026-09-28': () => ({ json: { date: '2026-09-28', report, marks: {} } }),
    }, true)
    const nav = within(await screen.findByRole('navigation'))
    expect(layout()).toBe('reader')
    await userEvent.click(nav.getByRole('link', { name: '歷史晨報' }))
    const link = await screen.findByRole('link', { name: /^2026-09-28/ })
    expect(layout()).toBe('reader')
    await userEvent.click(link)
    expect(await screen.findByRole('heading', { level: 1, name: '每日晨間簡報' })).toBeInTheDocument()
    expect(layout()).toBe('reader')
    await userEvent.click(await nav.findByRole('link', { name: '維運' }))
    expect(layout()).toBe('single')
  })

  it('single 路由（找不到頁面）不畫兩欄', async () => {
    open('/nope', {})
    expect(await screen.findByRole('heading', { name: '找不到頁面' })).toBeInTheDocument()
    expect(document.querySelector('.ui-reader')).toBeNull()
  })
})

describe('離線橫幅', () => {
  it('離線時標頭下方出現「離線中」，恢復連線後消失', async () => {
    const onLine = vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(true)
    open('/reports', { 'GET /api/reports': () => ({ json: { reports: [] } }) })
    await screen.findByRole('heading', { name: '歷史晨報' })
    expect(screen.queryByText(/離線中/)).toBeNull()

    act(() => {
      onLine.mockReturnValue(false)
      window.dispatchEvent(new Event('offline'))
    })
    const bar = screen.getByText(/離線中/)
    expect(bar).toHaveAttribute('role', 'status')
    expect(bar).toHaveTextContent('上次載入的內容')

    act(() => {
      onLine.mockReturnValue(true)
      window.dispatchEvent(new Event('online'))
    })
    await waitFor(() => expect(screen.queryByText(/離線中/)).toBeNull()) // online 之後要 heartbeat 通過才算恢復
    onLine.mockRestore()
  })

  it('一開始就離線：直接顯示橫幅；導覽與維運連結的判斷不受影響', async () => {
    const onLine = vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(false)
    open('/nope', {}, true)
    expect(screen.getByText(/離線中/)).toBeInTheDocument()
    expect(await screen.findByRole('link', { name: '維運' })).toBeInTheDocument()
    onLine.mockRestore()
  })
})

describe('heartbeat 與快取', () => {
  const stale = { date: '2026-09-27', latest: '2026-09-27', report, marks: {} }
  const fresh = { ...stale, date: '2026-09-28', latest: '2026-09-28' }
  afterEach(() => vi.unstubAllGlobals())

  it('伺服器正常：載入一頁只多一次 heartbeat，而且不會因為什麼都沒變就重抓', async () => {
    const net = open('/', { 'GET /api/today': () => ({ json: fresh }) })
    await waitFor(() => expect(document.title).toBe('每日晨間簡報 2026-09-28'))
    act(() => void document.dispatchEvent(new Event('visibilitychange'))) // 回到前景：重探，但結果沒變
    await vi.waitFor(() => expect(net.calls.filter((c) => c.path === '/api/heartbeat').length).toBe(2))
    expect(net.calls.filter((c) => c.path === '/api/today')).toHaveLength(1)
    // session 與 auth-health（LLM 端點健康）是載入時各問一次的，不在這個測試要看的探測／快取順序裡
    expect(net.calls.slice(0, 4).map((c) => c.path).filter((p) => p !== '/api/session' && p !== '/api/auth-health')).toEqual([
      '/api/heartbeat',
      '/api/today',
    ])
  })

  it('連不上：直接顯示快取；伺服器回來、回到前景後換成最新的', async () => {
    vi.stubGlobal('caches', { match: async (path: string) => (path === '/api/today' ? new Response(JSON.stringify(stale)) : undefined) })
    let up = false
    const net = open('/', {
      'GET /api/heartbeat': () => ({ status: up ? 200 : 502, json: { ok: true } }),
      'GET /api/today': () => ({ json: fresh }),
    })
    await waitFor(() => expect(document.title).toBe('每日晨間簡報 2026-09-27'))
    expect(await screen.findByText('連不上伺服器，顯示的是上次載入的內容')).toBeInTheDocument()
    expect(net.calls.some((c) => c.path === '/api/today')).toBe(false) // 沒有等資料請求逾時

    up = true
    act(() => void document.dispatchEvent(new Event('visibilitychange')))
    await waitFor(() => expect(document.title).toBe('每日晨間簡報 2026-09-28'))
    expect(document.querySelector('.offline-bar')).toBeEmptyDOMElement() // 晨報裡也有 status 區，所以用 class 找橫幅
  })

  it('登入逾時：不顯示快取，顯示「讀取失敗」與重新登入', async () => {
    vi.stubGlobal('caches', { match: async () => new Response(JSON.stringify(stale)) })
    open('/', { 'GET /api/heartbeat': () => ({ status: 403, json: {} }) })
    expect(await screen.findByRole('heading', { name: '讀取失敗' })).toBeInTheDocument()
    expect(screen.getByText('登入已逾時，請重新登入')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '重新登入' })).toBeInTheDocument()
    expect(document.title).not.toContain('2026-09-27')
  })
})
