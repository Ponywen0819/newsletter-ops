import { createContext, type ReactNode, useCallback, useContext, useMemo, useState } from 'react'

export const MAX_QUOTE_LEN = 2000
export const MAX_UIDS = 10

export interface AskPrefillState {
  quote: string
  uids: string[]
  /** 每次呼叫 prefill 就加一，讓 AskBar 知道要把焦點移到輸入框 */
  focusSeq: number
  clearQuote: () => void
}

export type PrefillAsk = (quote: string, uids?: string[]) => void

const AskStateContext = createContext<AskPrefillState | null>(null)
const AskPrefillContext = createContext<PrefillAsk | null>(null)

/** 在 ReportPanel 內共享「帶入引文與 uids 到詢問欄」的狀態。 */
export function AskProvider({ children }: { children: ReactNode }) {
  const [quote, setQuote] = useState('')
  const [uids, setUids] = useState<string[]>([])
  const [focusSeq, setFocusSeq] = useState(0)

  const prefill: PrefillAsk = useCallback((rawQuote, rawUids) => {
    setQuote(rawQuote.trim().slice(0, MAX_QUOTE_LEN))
    setUids(rawUids ? rawUids.filter(Boolean).slice(0, MAX_UIDS) : [])
    setFocusSeq((n) => n + 1)
  }, [])

  const clearQuote = useCallback(() => {
    setQuote('')
    setUids([])
  }, [])

  const state = useMemo<AskPrefillState>(
    () => ({ quote, uids, focusSeq, clearQuote }),
    [quote, uids, focusSeq, clearQuote],
  )

  return (
    <AskPrefillContext.Provider value={prefill}>
      <AskStateContext.Provider value={state}>{children}</AskStateContext.Provider>
    </AskPrefillContext.Provider>
  )
}

export function useAskPrefill(): PrefillAsk | null {
  return useContext(AskPrefillContext)
}

export function useAskState(): AskPrefillState | null {
  return useContext(AskStateContext)
}
