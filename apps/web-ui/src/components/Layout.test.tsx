import { act, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { describe, expect, it, vi } from 'vitest'
import { mockFetch } from '../test/fetchMock'
import { Layout } from './Layout'

const open = (heartbeatStatus: () => number) => {
  const net = mockFetch({ 'GET /api/heartbeat': () => ({ status: heartbeatStatus(), json: { ok: true } }) })
  render(
    <MemoryRouter>
      <Layout variant="single" />
    </MemoryRouter>,
  )
  return net
}
const heartbeats = (net: ReturnType<typeof mockFetch>) => net.calls.filter((c) => c.path === '/api/heartbeat').length

describe('離線橫幅', () => {
  it('伺服器正常：橫幅是空的（CSS 會把它藏起來），但仍是常駐的 status 區', async () => {
    const net = open(() => 200)
    await vi.waitFor(() => expect(heartbeats(net)).toBe(1))
    expect(screen.getByRole('status')).toBeEmptyDOMElement()
  })

  it('連不上伺服器（網路還在）：說連不上伺服器，不是離線', async () => {
    open(() => 502)
    expect(await screen.findByText('連不上伺服器，顯示的是上次載入的內容')).toBeInTheDocument()
    expect(screen.queryByText(/離線中/)).not.toBeInTheDocument()
  })

  it('沒有網路：離線中，而且不探測', async () => {
    vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(false)
    const net = open(() => 200)
    expect(await screen.findByText('離線中，顯示的是上次載入的內容')).toBeInTheDocument()
    expect(heartbeats(net)).toBe(0)
    vi.restoreAllMocks()
  })

  it.each([
    ['有同步紀錄', { at: new Date(2026, 9, 5, 8, 12).getTime(), count: 30, failed: 0 }, '離線中，顯示的是 10/05 08:12 同步的副本（共 30 份）'],
    ['部分沒更新到', { at: new Date(2026, 9, 5, 8, 12).getTime(), count: 28, failed: 2 }, '離線中，顯示的是 10/05 08:12 同步的副本（共 28 份，2 份沒更新到）'],
    ['紀錄壞掉', { at: 'x' }, '離線中，顯示的是上次載入的內容'],
  ])('離線時說明副本的新舊：%s', async (_name, rec, text) => {
    localStorage.setItem('offline-sync', JSON.stringify(rec))
    vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(false)
    open(() => 200)
    expect(await screen.findByText(text)).toBeInTheDocument()
    vi.restoreAllMocks()
    localStorage.removeItem('offline-sync')
  })

  it('登入逾時：不提副本（不會顯示快取）', async () => {
    localStorage.setItem('offline-sync', JSON.stringify({ at: 0, count: 1, failed: 0 }))
    open(() => 403)
    await screen.findByText('登入已逾時')
    expect(screen.queryByText(/同步的副本/)).not.toBeInTheDocument()
    localStorage.removeItem('offline-sync')
  })

  it('Access 登入逾時：提示並給「重新登入」按鈕', async () => {
    open(() => 403)
    expect(await screen.findByText('登入已逾時')).toBeInTheDocument()
    // 按鈕只是 location.reload()（jsdom 的 location 不能替換），實機行為在 PWA 驗收看
    expect(screen.getByRole('button', { name: '重新登入' })).toBeInTheDocument()
  })

  it('恢復後橫幅消失', async () => {
    let status = 502
    open(() => status)
    await screen.findByText(/連不上伺服器/)
    status = 200
    act(() => void window.dispatchEvent(new Event('online')))
    await vi.waitFor(() => expect(screen.getByRole('status')).toBeEmptyDOMElement())
  })
})

describe('跳到主要內容', () => {
  it('第一個可以 Tab 到的連結；按了焦點移到內容區，網址不變', async () => {
    open(() => 200)
    const skip = screen.getByRole('link', { name: '跳到主要內容' })
    expect(skip).toHaveAttribute('href', '#content')
    act(() => skip.click())
    expect(document.activeElement).toBe(document.getElementById('content'))
    expect(document.activeElement?.tagName).toBe('MAIN')
    expect(screen.getByRole('navigation', { name: '主選單' })).toBeInTheDocument()
  })
})

it('標頭有回入口網站的連結', () => {
  open(() => 200)
  expect(screen.getByRole('link', { name: '回到 ponygames' })).toHaveAttribute('href', 'https://home.ponygames.net/')
})
