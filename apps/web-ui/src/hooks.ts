import { useEffect, useSyncExternalStore } from 'react'
import { getRecoveries, getStatus, subscribe, type Status } from './connectivity'
import { flush } from './feedbackQueue'
import { adoptBackgroundRecord, sync } from './sync'

// 通用的 hook 在 ui-kit；這裡只放跟晨報的連線、同步有關的
export { useDocumentTitle, useFetch, type Fetched } from '@ponywen0819/ui-kit'

/** 連線狀態（見 connectivity.ts）：離線、連不上伺服器、Access 登入逾時。 */
export function useConnectivity(): Status {
  return useSyncExternalStore(subscribe, getStatus, () => 'ok')
}

/** 從連不上／離線／登入逾時恢復的次數。放進 useFetch 的 deps，恢復後畫面會自己換成最新資料；一直正常時不會變。 */
export function useRecovered(): number {
  return useSyncExternalStore(subscribe, getRecoveries, () => 0)
}

/** 離線副本的同步時機（sync.ts）：啟動、恢復連線時一定同步；回到前景時隔一段時間才同步。 */
export function useOfflineSync(): void {
  const recovered = useRecovered()
  useEffect(() => {
    void adoptBackgroundRecord() // 背景同步過的紀錄先搬進來，離線橫幅才說得出副本的新舊
  }, [])
  useEffect(() => {
    void flush().finally(() => void sync(true)) // 先補送離線時的標記，副本才會拿到最新的 marks
    // oxlint-disable-next-line react/exhaustive-effect-dependencies -- 恢復連線（recovered 變了）就要再同步一次
  }, [recovered])
  useEffect(() => {
    const onVisible = () => {
      if (document.visibilityState === 'visible') void flush().finally(() => void sync())
    }
    document.addEventListener('visibilitychange', onVisible)
    return () => document.removeEventListener('visibilitychange', onVisible)
  }, [])
}
