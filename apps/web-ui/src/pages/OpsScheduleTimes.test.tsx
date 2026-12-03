import { fireEvent, render, screen, waitFor } from '@testing-library/react'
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
    run_at: '09:30',
    run_at_default: '08:00',
    rounds: ['13:00', '18:00'],
    rounds_default: ['13:00', '18:00'],
    switches: { daily: true, rounds: true },
    next_run_at: '2026-09-29T01:30:00+00:00',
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

const scheduleBodies = (net: ReturnType<typeof mockFetch>) =>
  net.calls.filter((c) => c.method === 'POST' && c.path === '/api/ops/schedule').map((c) => c.body)

afterEach(() => vi.restoreAllMocks())

describe('/ops 修改排程時間', () => {
  it('每日晨報：改時間、儲存後重新讀狀態；被覆寫時顯示預設與恢復預設', async () => {
    let current = status()
    const net = open({
      'GET /api/ops': () => ({ json: current }),
      'POST /api/ops/schedule': (body) => {
        const at = (body as { daily_at?: string | null }).daily_at
        current = status({ run_at: at ?? '08:00' })
        return { json: { switches: current.worker.switches, run_at: current.worker.run_at, rounds: current.worker.rounds } }
      },
    })
    await screen.findByRole('switch', { name: /每日晨報/ })
    expect(screen.getByText(/預設 08:00/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '白天累積恢復預設' })).toBeNull() // 沒被覆寫

    await userEvent.click(screen.getByRole('button', { name: '修改每日晨報時間' }))
    const input = screen.getByLabelText('每日晨報時間')
    expect(input).toHaveValue('09:30')
    fireEvent.change(input, { target: { value: '07:15' } })
    await userEvent.click(screen.getByRole('button', { name: '儲存' }))
    await waitFor(() => expect(screen.getByRole('switch', { name: /每日晨報（07:15）/ })).toBeInTheDocument())
    expect(screen.queryByLabelText('每日晨報時間')).toBeNull() // 存好就收起來

    await userEvent.click(screen.getByRole('button', { name: '每日晨報恢復預設' }))
    await waitFor(() => expect(screen.getByRole('switch', { name: /每日晨報（08:00）/ })).toBeInTheDocument())
    expect(scheduleBodies(net)).toEqual([{ daily_at: '07:15' }, { daily_at: null }])
    expect(screen.queryByText(/預設 08:00/)).toBeNull()
  })

  it('白天累積：用逗號分隔多個時間；取消不送', async () => {
    const net = open({
      'GET /api/ops': () => ({ json: status() }),
      'POST /api/ops/schedule': () => ({ json: { switches: { daily: true, rounds: true }, run_at: '09:30', rounds: ['12:00', '17:30'] } }),
    })
    await screen.findByRole('switch', { name: /白天累積/ })

    await userEvent.click(screen.getByRole('button', { name: '修改白天累積時間' }))
    expect(screen.getByLabelText('白天累積時間')).toHaveValue('13:00, 18:00')
    await userEvent.click(screen.getByRole('button', { name: '取消' }))
    expect(screen.queryByLabelText('白天累積時間')).toBeNull()

    await userEvent.click(screen.getByRole('button', { name: '修改白天累積時間' }))
    const input = screen.getByLabelText('白天累積時間')
    await userEvent.clear(input)
    await userEvent.type(input, '17:30， 12:00')
    await userEvent.click(screen.getByRole('button', { name: '儲存' }))
    await waitFor(() => expect(scheduleBodies(net)).toEqual([{ rounds_at: ['12:00', '17:30'] }]))
  })

  it('格式不對：不送出，顯示說明', async () => {
    const net = open({ 'GET /api/ops': () => ({ json: status() }) })
    await screen.findByRole('switch', { name: /白天累積/ })
    await userEvent.click(screen.getByRole('button', { name: '修改白天累積時間' }))
    const input = screen.getByLabelText('白天累積時間')
    await userEvent.clear(input)
    await userEvent.type(input, '12:00, 25:00')
    await userEvent.click(screen.getByRole('button', { name: '儲存' }))
    expect(await screen.findByText(/HH:MM/)).toBeInTheDocument()
    expect(scheduleBodies(net)).toEqual([])
  })

  it('送出失敗：顯示原因，輸入框留著', async () => {
    open({
      'GET /api/ops': () => ({ json: status() }),
      'POST /api/ops/schedule': () => ({ status: 503, json: { error: 'worker 連不上' } }),
    })
    await screen.findByRole('switch', { name: /每日晨報/ })
    await userEvent.click(screen.getByRole('button', { name: '修改每日晨報時間' }))
    fireEvent.change(screen.getByLabelText('每日晨報時間'), { target: { value: '06:00' } })
    await userEvent.click(screen.getByRole('button', { name: '儲存' }))
    expect(await screen.findByText(/worker 連不上/)).toBeInTheDocument()
    expect(screen.getByLabelText('每日晨報時間')).toBeInTheDocument()
  })
})
