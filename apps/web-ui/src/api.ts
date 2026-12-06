import { API_CACHE } from './cacheName'
import { check } from './connectivity'
import type {
  AskEvent,
  AskRequest,
  AsksPayload,
  AuthHealth,
  AuthResult,
  AuthStatus,
  FeedbackStats,
  FeedbackTarget,
  KgEntities,
  KgEntityPayload,
  KgFlag,
  KgItemPayload,
  Mark,
  MetricsPayload,
  OpsConfig,
  OpsKind,
  OpsStatus,
  ReportPayload,
  ReportSummary,
  RunStep,
  SearchResult,
  Session,
  TodayPayload,
} from './types'

/** 伺服器回了非 2xx。message 是伺服器給的 error 文字（沒有就是狀態碼）。 */
export class ApiError extends Error {
  readonly status: number

  constructor(status: number, message: string) {
    super(message)
    this.name = 'ApiError'
    this.status = status
  }
}

/** Access 登入逾時：不是離線，不能拿快取假裝正常。橫幅（Layout）會給「重新登入」。 */
export class AuthExpiredError extends Error {
  constructor() {
    super('登入已逾時，請重新登入')
    this.name = 'AuthExpiredError'
  }
}

async function request<T>(path: string, body?: unknown): Promise<T> {
  const init: RequestInit =
    body === undefined
      ? {}
      : { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }
  const res = await fetch(path, init)
  let data: unknown = null
  try {
    data = await res.json()
  } catch {
  }
  if (!res.ok) {
    const error = (data as { error?: unknown } | null)?.error
    throw new ApiError(res.status, typeof error === 'string' ? error : `HTTP ${res.status}`)
  }
  return data as T
}

/** 連不上時讀 service worker 上次存的回應（sw.ts 的 NetworkFirst 寫的）。 */
async function fromCache<T>(path: string): Promise<T> {
  const hit = typeof caches === 'undefined' ? undefined : await caches.match(path, { cacheName: API_CACHE }).catch(() => undefined)
  if (!hit) throw new Error('連不上伺服器')
  return (await hit.json()) as T
}

/** today／reports：連不上直接回快取不等逾時；登入逾時不回快取。 */
async function cachedRead<T>(path: string): Promise<T> {
  const status = await check()
  if (status === 'login') throw new AuthExpiredError()
  return status === 'ok' ? request<T>(path) : fromCache<T>(path)
}

const feedback = (uid: string, mark: Mark) => request<{ uid: string; mark: Mark }>('/api/feedback', { uid, mark })

function parseSseBlock(raw: string): AskEvent | null {
  const dataLines: string[] = []
  for (const line of raw.split(/\r?\n/)) {
    if (line.startsWith('data:')) {
      dataLines.push(line.startsWith('data: ') ? line.slice(6) : line.slice(5))
    }
  }
  if (!dataLines.length) return null
  return JSON.parse(dataLines.join('\n')) as AskEvent
}

/** POST /api/ask：SSE 串流，不走離線快取。非 2xx 丟 ApiError。 */
async function askStream(body: AskRequest, onEvent: (event: AskEvent) => void, signal?: AbortSignal): Promise<void> {
  const res = await fetch('/api/ask', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    signal,
  })
  if (!res.ok) {
    let data: unknown = null
    try {
      data = await res.json()
    } catch {
      // ignore non-JSON error body
    }
    const error = (data as { error?: unknown } | null)?.error
    throw new ApiError(res.status, typeof error === 'string' ? error : `HTTP ${res.status}`)
  }
  if (!res.body) return
  const reader = res.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  try {
    for (;;) {
      const { value, done } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      const parts = buffer.split(/\r?\n\r?\n/)
      buffer = parts.pop() ?? ''
      for (const part of parts) {
        const event = parseSseBlock(part)
        if (event) onEvent(event)
      }
    }
    buffer += decoder.decode()
    if (buffer.trim()) {
      for (const part of buffer.split(/\r?\n\r?\n/)) {
        const event = parseSseBlock(part)
        if (event) onEvent(event)
      }
    }
  } finally {
    reader.releaseLock()
  }
}

export const api = {
  session: () => request<Session>('/api/session'),
  /** 不在 auth 底下：/api/auth* 只限本機，這個給所有人看（橫幅用） */
  authHealth: () => request<AuthHealth>('/api/auth-health'),
  today: () => cachedRead<TodayPayload>('/api/today'),
  reports: () => cachedRead<{ reports: ReportSummary[] }>('/api/reports').then((r) => r.reports),
  report: (date: string) => cachedRead<ReportPayload>(`/api/reports/${encodeURIComponent(date)}`),
  /** 不進離線副本：連不上就是失敗 */
  search: (q: string) => request<SearchResult>(`/api/search?q=${encodeURIComponent(q)}`),
  feedbackStats: () => request<FeedbackStats>('/api/feedback-stats'),
  feedbackTarget: (uid: string) => request<FeedbackTarget>(`/api/feedback/${encodeURIComponent(uid)}`),
  /** mark '' ＝ 取消。回傳伺服器實際記下的 mark。 */
  feedback,
  /** 「事實有誤」／「確認可信」：flag '' ＝ 取消。不排隊，連不上就是失敗。 */
  kgFlag: (uid: string, flag: KgFlag | '') => request<{ uid: string; flag: KgFlag | '' }>('/api/kg-flag', { uid, flag }),
  /** 知識圖譜：不進離線副本，連不上就是失敗 */
  kg: {
    item: (uids: string[], depth: 1 | 2) =>
      request<KgItemPayload>(`/api/kg/item/${uids.map(encodeURIComponent).join(',')}?depth=${depth}`),
    entity: (key: string, days: number) => request<KgEntityPayload>(`/api/kg/entity/${encodeURIComponent(key)}?days=${days}`),
    entities: (q: string) => request<KgEntities>(`/api/kg/entities?q=${encodeURIComponent(q)}`),
  },
  /** 對每個 uid 各送一次。成功的不會收回，畫面要以 saved 為準。 */
  feedbackAll: async (uids: string[], mark: Mark) => {
    const results = await Promise.allSettled(uids.map((uid) => feedback(uid, mark)))
    const saved = results.flatMap((r) => (r.status === 'fulfilled' ? [r.value] : []))
    return { saved, failed: saved.length < uids.length }
  },
  auth: {
    status: () => request<AuthStatus>('/api/auth'),
    saveToken: (token: string) => request<AuthResult>('/api/auth/token', { token }),
    test: () => request<AuthResult>('/api/auth/test', {}),
    revoke: () => request<AuthResult>('/api/auth/revoke', {}),
  },
  /** 晨報追問：不走離線快取 */
  askStream,
  asks: (date: string) => request<AsksPayload>(`/api/asks?date=${encodeURIComponent(date)}`),
  /** /ops 維運：和 /api/auth* 一樣只限本機（入口閘門擋），不進離線副本 */
  ops: {
    status: () => request<OpsStatus>('/api/ops'),
    /** 轉給 worker 立刻開始；from 只有 run 用。worker 正在跑時 409 */
    request: (kind: OpsKind, from?: RunStep) =>
      request<{ started_at: string; id: string }>('/api/ops/request', from ? { kind, from } : { kind }),
    /** 切換 worker 的執行期排程開關或修改時間（daily／rounds／daily_at／rounds_at）。測試區 403 */
    schedule: (patch: Partial<{ daily: boolean; rounds: boolean; daily_at: string | null; rounds_at: string[] | null }>) =>
      request<{ switches: { daily: boolean; rounds: boolean }; run_at?: string; rounds?: string[] }>('/api/ops/schedule', patch),
    metrics: (days: number, all: boolean) => request<MetricsPayload>(`/api/ops/metrics?days=${days}${all ? '&all=1' : ''}`),
    config: () => request<OpsConfig>('/api/ops/config'),
  },
}
