import { AppShell, Banner, ThemeSelect } from '@ponywen0819/ui-kit'
import { useSyncExternalStore } from 'react'
import { NavLink, Outlet, useLocation } from 'react-router-dom'
import type { Status } from '../connectivity'
import { useConnectivity } from '../hooks'
import { getSyncVersion, lastSync, subscribeSync, type SyncRecord } from '../sync'
import { PAGE } from '../themeColors'
import { clearNotice, getNotice, subscribeQueue } from '../feedbackQueue'

const BANNER: Record<Exclude<Status, 'ok'>, string> = {
  offline: '離線中',
  unreachable: '連不上伺服器',
  login: '登入已逾時', // 按鈕整頁重載，讓瀏覽器走 Access 登入
}

const pad = (n: number) => String(n).padStart(2, '0')

/** 離線／連不上時，說明顯示的是哪一次同步的副本；從沒同步過就退回籠統的說法。 */
function copyNote(rec: SyncRecord | null): string {
  if (!rec) return '，顯示的是上次載入的內容'
  const d = new Date(rec.at)
  const when = `${pad(d.getMonth() + 1)}/${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
  const missed = rec.failed ? `，${rec.failed} 份沒更新到` : ''
  return `，顯示的是 ${when} 同步的副本（共 ${rec.count} 份${missed}）`
}

/** reader：兩欄（頁面自己用 ReaderShell）；single：單欄卡片。由路由指定，載入中與出錯時外框不變。 */
export function Layout({ variant }: { variant: 'reader' | 'single' }) {
  const connectivity = useConnectivity()
  const { pathname } = useLocation()
  const notice = useSyncExternalStore(subscribeQueue, getNotice) // 補送離線標記時的衝突、放棄
  useSyncExternalStore(subscribeSync, getSyncVersion) // 背景同步寫回 localStorage 時觸發重繪
  return (
    <AppShell
      brand="晨報"
      end={<ThemeSelect barColors={PAGE} />}
      nav={
        <>
          <NavLink to="/" end>
            今日晨報
          </NavLink>
          <NavLink to="/reports">歷史晨報</NavLink>
          <NavLink to="/kg">知識圖譜</NavLink>
          <NavLink to="/stats">回饋統計</NavLink>
          <NavLink to="/ops">維運</NavLink>
        </>
      }
      banners={
        <>
          {/* 常駐的 status 區：內容從無到有，輔助科技才會唸出來；沒內容時 CSS 把它藏起來 */}
          <Banner live className="offline-bar">
            {connectivity !== 'ok' && BANNER[connectivity]}
            {(connectivity === 'offline' || connectivity === 'unreachable') && copyNote(lastSync())}
            {connectivity === 'ok' && notice && (
              <>
                {notice}
                <button type="button" onClick={clearNotice}>
                  知道了
                </button>
              </>
            )}
            {connectivity === 'login' && (
              <button type="button" onClick={() => location.reload()}>
                重新登入
              </button>
            )}
          </Banner>
        </>
      }
      layout={variant}
      pageKey={pathname}
    >
      <Outlet />
    </AppShell>
  )
}
