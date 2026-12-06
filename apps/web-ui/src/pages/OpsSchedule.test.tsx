import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { App } from '../App'
import { mockFetch } from '../test/fetchMock'
import type { OpsStatus, OpsWorker } from '../types'

const status = (worker: Partial<OpsWorker> = {}): OpsStatus => ({
  worker: {
    online: true,
    scheduled: true,
    run_at: '08:00',
    rounds: ['13:00', '18:00', '23:00'],
    switches: { daily: true, rounds: true },
    next_run_at: '2026-09-29T00:00:00+00:00',
    state: 'idle',
    current: null,
    ...worker,
  },
  job: null,
  log: [],
  last_run: null,
})

function open(routes: Parameters<typeof mockFetch>[0]) {
  const net = mockFetch({ 'GET /api/session': () => ({ json: { local: true } }), ...routes })
  render(
    <MemoryRouter initialEntries={['/ops']}>
      <App />
    </MemoryRouter>,
  )
  return net
}

const scheduleCalls = (net: ReturnType<typeof mockFetch>) =>
  net.calls.filter((c) => c.method === 'POST' && c.path === '/api/ops/schedule')

afterEach(() => vi.restoreAllMocks())

describe('/ops 排程開關', () => {
  it('顯示兩個開關與目前狀態', async () => {
    open({ 'GET /api/ops': () => ({ json: status({ switches: { daily: true, rounds: false } }) }) })
    const daily = await screen.findByRole('switch', { name: /每日晨報/ })
    const rounds = screen.getByRole('switch', { name: /白天累積/ })
    expect(daily).toBeChecked()
    expect(rounds).not.toBeChecked()
    expect(screen.getByText(/13:00/)).toBeInTheDocument()
  })

  it('關掉要確認，取消就不送；打開不必確認；送完重新讀狀態', async () => {
    let current = status()
    const net = open({
      'GET /api/ops': () => ({ json: current }),
      'POST /api/ops/schedule': (body) => {
        const switches = { ...current.worker.switches!, ...(body as object) }
        current = status({ switches, next_run_at: switches.daily ? '2026-09-29T00:00:00+00:00' : null })
        return { json: { switches } }
      },
    })
    const daily = await screen.findByRole('switch', { name: /每日晨報/ })
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    await userEvent.click(daily)
    expect(confirm).toHaveBeenCalledTimes(1)
    expect(scheduleCalls(net)).toEqual([])
    expect(daily).toBeChecked()

    confirm.mockReturnValue(true)
    await userEvent.click(daily)
    await waitFor(() => expect(screen.getByRole('switch', { name: /每日晨報/ })).not.toBeChecked())
    expect(scheduleCalls(net).map((c) => c.body)).toEqual([{ daily: false }])

    confirm.mockClear()
    await userEvent.click(screen.getByRole('switch', { name: /每日晨報/ }))
    await waitFor(() => expect(screen.getByRole('switch', { name: /每日晨報/ })).toBeChecked())
    expect(confirm).not.toHaveBeenCalled()
    expect(scheduleCalls(net).map((c) => c.body)).toEqual([{ daily: false }, { daily: true }])
  })

  it('送出失敗：顯示原因，開關維持原狀', async () => {
    open({
      'GET /api/ops': () => ({ json: status() }),
      'POST /api/ops/schedule': () => ({ status: 503, json: { error: 'worker 連不上' } }),
    })
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    await userEvent.click(await screen.findByRole('switch', { name: /白天累積/ }))
    expect(await screen.findByText(/worker 連不上/)).toBeInTheDocument()
    expect(screen.getByRole('switch', { name: /白天累積/ })).toBeChecked()
  })

  it('測試區或舊版 worker（沒有 switches）：不顯示開關', async () => {
    open({ 'GET /api/ops': () => ({ json: status({ scheduled: false, switches: undefined, next_run_at: null }) }) })
    await screen.findByText('運作中')
    expect(screen.queryByRole('switch')).toBeNull()
  })
})
