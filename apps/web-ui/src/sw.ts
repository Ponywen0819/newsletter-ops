/// <reference lib="webworker" />
import { CacheableResponsePlugin } from 'workbox-cacheable-response'
import { clientsClaim } from 'workbox-core'
import { addRoute, cleanupOutdatedCaches, createHandlerBoundToURL, precache } from 'workbox-precaching'
import { NavigationRoute, registerRoute } from 'workbox-routing'
import { NetworkFirst } from 'workbox-strategies'
import { API_CACHE } from './cacheName'
import { PERIODIC_TAG, refresh } from './offlineCopy'

declare const self: ServiceWorkerGlobalScope & {
  __WB_MANIFEST: (string | { url: string; revision: string | null })[]
}

/** Periodic Background Sync 的事件（lib.webworker 還沒有這個型別） */
interface PeriodicSyncEvent extends ExtendableEvent {
  tag: string
}

precache(self.__WB_MANIFEST)
cleanupOutdatedCaches()

// 新版立刻接手並清掉舊版的 precache。開著的舊頁面之後才要載的分包（知識圖譜、維運）會找不到，
// 由 RouteErrorBoundary 接住、請使用者重新載入（只換內容區，不會整頁白掉）
void self.skipWaiting()
clientsClaim()

// 導覽一律先走網路：Access 逾時的 302 要交給瀏覽器去登入。離線、逾時或閘道 502～530 才回 precache 的 index.html。
const shell = createHandlerBoundToURL('/index.html')
const NAV_TIMEOUT_MS = 8000
registerRoute(
  new NavigationRoute(
    async (options) => {
      const abort = new AbortController()
      const timer = setTimeout(() => abort.abort(), NAV_TIMEOUT_MS)
      try {
        const res = await fetch(options.request, { signal: abort.signal })
        if (res.status >= 502 && res.status <= 530) return shell(options)
        return res
      } catch {
        return shell(options)
      } finally {
        clearTimeout(timer)
      }
    },
    { denylist: [/^\/api\//] },
  ),
)

// 順序很重要：precache 的路由排在導覽路由前面的話，`/` 會永遠吃快取，Access 逾時的使用者出不去
addRoute()

// 只快取 today／reports，網路優先、只存 200 且為 JSON（排除 offlineCopy.ts 的 cache: 'no-store' 同步請求，免得誤回舊快取）。
// session、端點健康、feedback、heartbeat 絕不能進快取。
registerRoute(
  ({ request, sameOrigin, url }) =>
    sameOrigin &&
    request.cache !== 'no-store' &&
    /^\/api\/(today|reports(\/\d{4}-\d{2}-\d{2})?)$/.test(url.pathname),
  new NetworkFirst({
    cacheName: API_CACHE,
    networkTimeoutSeconds: 4,
    plugins: [
      new CacheableResponsePlugin({ statuses: [200] }),
      {
        cacheWillUpdate: async ({ response }) => {
          if (!response || response.status !== 200 || response.redirected) return null
          const ctype = (response.headers.get('content-type') ?? '').toLowerCase()
          return ctype.includes('application/json') ? response : null
        },
      },
    ],
  }),
)

// 沒開 App 時瀏覽器定期喚醒（頁面端 sync.ts 註冊；只有 Chromium 系已安裝的 PWA 會觸發）。和頁面同一套同步：
// 離線、連不上、Access 逾時的轉址都在 refresh() 裡被擋下，不寫入任何東西，也不通知。
self.addEventListener('periodicsync', ((event: PeriodicSyncEvent) => {
  if (event.tag === PERIODIC_TAG) event.waitUntil(refresh().then(() => undefined, () => undefined))
}) as EventListener)
