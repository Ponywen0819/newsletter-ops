import { api, ApiError } from './api'
import { API_CACHE } from './cacheName'
import { check } from './connectivity'
import type { Mark } from './types'

/**
 * 離線時的「有用／沒用」：先排隊（localStorage），恢復連線後補送。
 * 衝突不改後端：補送前先讀伺服器現在的標記，和按下時畫面上的（before）不同＝離線期間在別處改過，以伺服器為準。
 */
const KEY = 'feedback-queue'
const MAX_TRIES = 5

interface Pending {
  mark: Mark
  /** 第一次按下時畫面上原本的標記 */
  before: Mark
  at: number
  tries: number
}
export type Queue = Record<string, Pending>

let queue: Queue = load()
let notice = ''
let flushing: Promise<number> | null = null
let patchChain: Promise<void> = Promise.resolve()
const listeners = new Set<() => void>()

const VALID_MARK = (v: unknown): v is Mark => v === '' || v === '+' || v === '-'

function load(): Queue {
  try {
    const raw: unknown = JSON.parse(localStorage.getItem(KEY) ?? '{}')
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return {}
    const clean: Queue = {}
    for (const [uid, val] of Object.entries(raw as Record<string, unknown>)) {
      const p = val as Partial<Pending> | null
      if (
        p &&
        typeof p === 'object' &&
        VALID_MARK(p.mark) &&
        VALID_MARK(p.before) &&
        typeof p.at === 'number' &&
        Number.isFinite(p.at) &&
        typeof p.tries === 'number' &&
        Number.isFinite(p.tries)
      ) {
        clean[uid] = { mark: p.mark, before: p.before, at: p.at, tries: p.tries }
      }
    }
    return clean
  } catch {
    return {}
  }
}

function commit(next: Queue): void {
  queue = next
  try {
    localStorage.setItem(KEY, JSON.stringify(next))
  } catch {
    // 存不了就只活在這次開著的期間
  }
  listeners.forEach((l) => l())
}

function say(text: string): void {
  notice = text
  listeners.forEach((l) => l())
}

export const getQueue = () => queue
export const getNotice = () => notice
export const clearNotice = () => say('')

export function subscribeQueue(notify: () => void): () => void {
  listeners.add(notify)
  return () => listeners.delete(notify)
}

/** 排一筆。同一個 uid 只留最後一次；改回按下前的標記就整筆拿掉（不用送）。 */
export function enqueue(uid: string, mark: Mark, before: Mark): void {
  const first = queue[uid]?.before ?? before
  const { [uid]: _old, ...rest } = queue
  commit(mark === first ? rest : { ...rest, [uid]: { mark, before: first, at: Date.now(), tries: 0 } })
}

type CachedPayload = { marks?: Record<string, Mark>; fallback?: { marks?: Record<string, Mark> } }

function applyMark(marks: Record<string, Mark> | undefined, uid: string, mark: Mark): Record<string, Mark> {
  const next = { ...marks }
  if (mark) next[uid] = mark
  else delete next[uid]
  return next
}

async function doPatchCopies(uid: string, mark: Mark): Promise<void> {
  if (typeof caches === 'undefined') return
  try {
    const cache = await caches.open(API_CACHE)
    for (const req of await cache.keys()) {
      if (!/^\/api\/(today|reports\/.+)$/.test(new URL(req.url).pathname)) continue
      const res = await cache.match(req)
      const text = res ? await res.text() : ''
      if (!res || !text.includes(uid)) continue
      const payload = JSON.parse(text) as CachedPayload
      const updated: CachedPayload = { ...payload, marks: applyMark(payload.marks, uid, mark) }
      if (payload.fallback && typeof payload.fallback === 'object') {
        updated.fallback = { ...payload.fallback, marks: applyMark(payload.fallback.marks, uid, mark) }
      }
      const headers = new Headers(res.headers)
      headers.delete('content-length')
      await cache.put(req, new Response(JSON.stringify(updated), { headers }))
    }
  } catch {
    // 改不了副本只影響離線重開時的顯示
  }
}

/** 改寫本機副本（today、單日晨報）裡這則的標記，序列化執行避免多 uid 互相覆蓋。保留 ETag。 */
export function patchCopies(uid: string, mark: Mark): Promise<void> {
  patchChain = patchChain.then(() => doPatchCopies(uid, mark))
  return patchChain
}

/** 衝突或放棄時移除對應副本的 ETag，讓下一次 sync 強制向伺服器取回正確標記而非拿 304。 */
async function stripCopyEtags(uids: string[]): Promise<void> {
  if (!uids.length || typeof caches === 'undefined') return
  try {
    const cache = await caches.open(API_CACHE)
    for (const req of await cache.keys()) {
      if (!/^\/api\/(today|reports\/.+)$/.test(new URL(req.url).pathname)) continue
      const res = await cache.match(req)
      const text = res ? await res.text() : ''
      if (!res || !uids.some((u) => text.includes(u))) continue
      const headers = new Headers(res.headers)
      headers.delete('etag')
      headers.delete('content-length')
      await cache.put(req, new Response(text, { headers }))
    }
  } catch {
    // ignore
  }
}

const fatal = (e: unknown) => e instanceof ApiError && e.status >= 400 && e.status < 500 && e.status !== 401 && e.status !== 403

async function runFlush(): Promise<number> {
  if (!Object.keys(queue).length || (await check(true)) !== 'ok') return 0
  let sent = 0
  let conflicts = 0
  let dropped = 0
  const staleUids: string[] = []
  for (const [uid, item] of Object.entries(queue)) {
    try {
      const server = await api.feedbackTarget(uid)
      if (typeof server?.mark !== 'string') throw new Error('回應不是標記（可能被導到登入頁）')
      if (server.mark === item.before) {
        await api.feedback(uid, item.mark)
        sent++
      } else {
        conflicts++
        staleUids.push(uid)
      }
    } catch (e) {
      if (!fatal(e) && item.tries + 1 < MAX_TRIES) {
        if ((await check(true)) !== 'ok') break // 途中斷線或登入逾時：剩下的原封不動
        if (queue[uid] === item) commit({ ...queue, [uid]: { ...item, tries: item.tries + 1 } })
        continue
      }
      dropped++
      staleUids.push(uid)
    }
    if (queue[uid] === item) {
      const { [uid]: _done, ...rest } = queue
      commit(rest)
    }
  }
  if (staleUids.length) await stripCopyEtags(staleUids)
  const parts = [
    conflicts && `${conflicts} 則標記在其他地方已經改過，以那邊為準`,
    dropped && `${dropped} 則標記補送失敗，已放棄`,
  ].filter(Boolean)
  if (parts.length) say(parts.join('；'))
  return sent
}

/** 補送整個佇列（單飛鎖防止併發假衝突）。連不上或登入逾時就整個保留；回傳這次送出的筆數。 */
export function flush(): Promise<number> {
  if (flushing) return flushing
  flushing = runFlush().finally(() => {
    flushing = null
  })
  return flushing
}

/** 測試用 */
export function resetQueue(): void {
  queue = load()
  notice = ''
  flushing = null
  patchChain = Promise.resolve()
}
