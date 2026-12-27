import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import { NavLink, useSearchParams } from 'react-router-dom'
import { api } from '../api'
import { EXTERNAL } from '../components/Inline'
import { Loading, Tabs } from '@ponywen0819/ui-kit'
import { useDocumentTitle, useFetch } from '../hooks'
import type { MetricsRun, OpsJob, OpsKind, OpsStatus, RunStep, SourceFile } from '../types'

const STEPS: RunStep[] = ['collect', 'write', 'render', 'send']
const STEP_LABEL: Record<RunStep, string> = { collect: '蒐集新聞', write: '撰寫報告', render: '排版', send: '寄信' }
const KIND_LABEL: Record<OpsKind, string> = {
  run: '每日流程',
  'kg-rebuild': '重建知識圖譜',
  'sources-check': '試抓來源',
  rewrite: '重寫報告（devtools）',
  round: '白天累積',
}
const TRIGGER_LABEL: Record<string, string> = {
  schedule: '排程',
  catchup: '補跑',
  retry: '自動重跑',
  manual: '手動',
  cli: '指令列',
}
// 與 apps/worker 的 EXIT_HINT 同義
const EXIT_HINT: Record<number, string> = {
  2: '環境問題（hermes-agent 沒裝或端點沒設定）',
  5: 'LLM 端點驗證失敗：檢查 NEWSLETTER_LLM_API_KEY 與端點設定（見 deploy/newsletter.env.example）',
  6: '模型伺服器限速／過載：稍後自動再跑',
  75: '已有另一條在跑，這次沒有執行',
  124: '超過時限被停掉',
  143: '被停止（worker 重啟或關機）',
}
const SAFE_HREF = /^https?:\/\//i

const day = (d: Date) => d.toLocaleDateString('zh-TW', { month: 'numeric', day: 'numeric' })
const clock = (d: Date) => d.toLocaleTimeString('zh-TW', { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })
const when = (iso: string | null | undefined) => {
  if (!iso) return '—'
  const d = new Date(iso)
  return `${day(d)} ${clock(d)}`
}
/** 起訖時間；同一天的話結束只寫時間 */
const span = (from: string | null | undefined, to: string) =>
  from && day(new Date(from)) === day(new Date(to)) ? `${when(from)} → ${clock(new Date(to))}` : `${when(from)} → ${when(to)}`
const stepLabel = (step: string | null | undefined) => (step && step in STEP_LABEL ? STEP_LABEL[step as RunStep] : step || '?')
/** 重跑從失敗的那步開始；寄信需要排版的輸出，所以從排版（同 worker 的 resume_from） */
const resumeFrom = (step: string | null | undefined): RunStep =>
  step === 'send' ? 'render' : STEPS.includes(step as RunStep) ? (step as RunStep) : 'collect'

function exitText(code: number | null | undefined, step?: string | null): string {
  if (code === null || code === undefined) return '還在跑'
  if (code === 0) return '成功'
  const where = step ? `在「${stepLabel(step)}」` : ''
  const hint = EXIT_HINT[code]
  return `${where}失敗（exit ${code}）${hint ? `：${hint}` : ''}`
}

function OpsNav() {
  return (
    <Tabs label="維運">
      <NavLink to="/ops" end>
        執行
      </NavLink>
      <NavLink to="/ops/metrics">執行紀錄</NavLink>
      <NavLink to="/ops/config">設定</NavLink>
    </Tabs>
  )
}

function OpsShell({ title, children }: { title: string; children: ReactNode }) {
  useDocumentTitle(title)
  return (
    <>
      <h1>{title}</h1>
      <OpsNav />
      {children}
    </>
  )
}

/* ---------- /ops：狀態與手動執行 ---------- */

const POLL_BUSY = 3000
const POLL_IDLE = 15000

const isBusy = (s: OpsStatus) => s.worker.state === 'running'

/** 有東西在跑時每 3 秒問一次，否則 15 秒；分頁在背景時不問，回到前景馬上問一次。refresh：馬上再問一次（送出要求之後）。 */
function useOpsStatus() {
  const [status, setStatus] = useState<OpsStatus>()
  const [error, setError] = useState<Error>()
  const load = useRef<() => void>(() => {})
  useEffect(() => {
    let live = true
    let seq = 0
    let timer = 0
    const next = (busy: boolean) => {
      window.clearTimeout(timer)
      timer = window.setTimeout(run, busy ? POLL_BUSY : POLL_IDLE)
    }
    function run() {
      window.clearTimeout(timer)
      if (document.visibilityState === 'hidden') return // 回到前景時由 visibilitychange 接著問
      const req = ++seq
      api.ops.status().then(
        (s) => {
          if (!live || req !== seq) return
          setStatus(s)
          setError(undefined)
          next(isBusy(s))
        },
        (e: unknown) => {
          if (!live || req !== seq) return
          setError(e instanceof Error ? e : new Error(String(e)))
          next(false)
        },
      )
    }
    load.current = run
    run()
    const onVisible = () => document.visibilityState === 'visible' && run()
    document.addEventListener('visibilitychange', onVisible)
    return () => {
      live = false
      window.clearTimeout(timer)
      document.removeEventListener('visibilitychange', onVisible)
    }
  }, [])
  const refresh = useCallback(() => load.current(), [])
  return { status, error, refresh, busy: !!status && isBusy(status) }
}

function WorkerView({ status }: { status: OpsStatus }) {
  const { worker } = status
  const current = worker.current
  return (
    <dl className="ui-dl ui-dl-strip">
      <dt>worker</dt>
      <dd className={worker.online ? 'ops-ok' : 'ops-bad'}>
        {worker.online ? '運作中' : '連不上'}
        {!worker.online && <span className="ops-hint">（worker 沒在跑或網路不通，手動執行送不出去；下面是上次留下的紀錄）</span>}
      </dd>
      {worker.online && (
        <>
          <dt>每日執行</dt>
          <dd>
            {!worker.scheduled
              ? '排程關閉（測試區），只接受手動執行'
              : worker.switches && !worker.switches.daily
                ? '已暫停'
                : `${worker.run_at}（下次 ${when(worker.next_run_at)}）`}
          </dd>
          <dt>目前</dt>
          <dd>
            {current
              ? `執行中：${KIND_LABEL[current.kind] ?? current.kind}（${TRIGGER_LABEL[current.trigger] ?? current.trigger}，${when(current.started_at)} 開始）`
              : '閒置'}
          </dd>
        </>
      )}
    </dl>
  )
}

function LastRun({ status }: { status: OpsStatus }) {
  const last = status.last_run
  if (!last) return <p className="ops-note">還沒有執行紀錄。</p>
  const failed = !!last.exit_code
  return (
    <dl className="ui-dl ui-dl-strip">
      <dt>日期</dt>
      <dd>
        {last.date}（{TRIGGER_LABEL[last.trigger] ?? last.trigger}）
      </dd>
      <dt>時間</dt>
      <dd>
        {last.finished_at ? span(last.started_at, last.finished_at) : `${when(last.started_at)} → 還在跑`}
      </dd>
      <dt>結果</dt>
      <dd className={last.finished_at ? (failed ? 'ops-bad' : 'ops-ok') : undefined}>
        {last.finished_at ? exitText(last.exit_code, last.step) : '還在跑'}
      </dd>
    </dl>
  )
}

function jobState(job: OpsJob): { text: string; tone?: 'ok' | 'bad' } {
  if (!job.finished_at) return { text: '執行中…' }
  return job.exit_code === 0 ? { text: '完成', tone: 'ok' } : { text: exitText(job.exit_code), tone: 'bad' }
}

function JobView({ status }: { status: OpsStatus }) {
  const { job, log } = status
  if (!job) return <p className="ops-note">還沒有手動執行過。</p>
  const state = jobState(job)
  return (
    <>
      <dl className="ui-dl ui-dl-strip">
        <dt>工作</dt>
        <dd>
          {KIND_LABEL[job.kind] ?? job.kind}
          {job.kind === 'run' && job.from && `（從「${STEP_LABEL[job.from]}」開始）`}
        </dd>
        <dt>時間</dt>
        <dd>
          {job.finished_at ? span(job.started_at ?? job.requested_at, job.finished_at) : when(job.started_at ?? job.requested_at)}
        </dd>
        <dt>狀態</dt>
        <dd className={state.tone ? `ops-${state.tone}` : undefined}>{state.text}</dd>
      </dl>
      {log.length > 0 && (
        <pre className="ops-log" role="region" aria-label="執行輸出（最後幾行）" tabIndex={0}>
          {log.join('\n')}
        </pre>
      )}
    </>
  )
}

type Message = { kind: 'ok' | 'err'; text: string }

const HHMM_RE = /^(?:[01]\d|2[0-3]):[0-5]\d$/
const MAX_ROUNDS = 12

function parseRoundsInput(raw: string): string[] | null {
  const parts = raw
    .split(/[,，\s]+/)
    .map((s) => s.trim())
    .filter(Boolean)
  if (parts.length === 0 || !parts.every((p) => HHMM_RE.test(p))) return null
  const unique = Array.from(new Set(parts)).toSorted()
  return unique.length <= MAX_ROUNDS ? unique : null
}

function sameList(a: string[] | undefined, b: string[] | undefined): boolean {
  return !!a && !!b && a.length === b.length && a.every((v, i) => v === b[i])
}

function ScheduleSwitches({
  status,
  disabled,
  onToggle,
  onSaveTime,
}: {
  status: OpsStatus
  disabled: boolean
  onToggle: (key: 'daily' | 'rounds', next: boolean) => void
  onSaveTime: (patch: { daily_at: string | null } | { rounds_at: string[] | null }) => Promise<boolean>
}) {
  const [editing, setEditing] = useState<'daily' | 'rounds' | null>(null)
  const [draft, setDraft] = useState('')
  const [draftErr, setDraftErr] = useState<string>()

  const { worker } = status
  if (!worker.online || !worker.scheduled || !worker.switches) return null
  const { switches } = worker
  const roundsText = worker.rounds?.length ? worker.rounds.join('、') : '未設定'
  const dailyOverridden = worker.run_at_default !== undefined && worker.run_at !== worker.run_at_default
  const roundsOverridden = worker.rounds_default !== undefined && !sameList(worker.rounds, worker.rounds_default)

  function openEdit(target: 'daily' | 'rounds') {
    setEditing(target)
    setDraft(target === 'daily' ? (worker.run_at ?? '') : (worker.rounds ?? []).join(', '))
    setDraftErr(undefined)
  }

  async function submitEdit() {
    if (editing === 'daily') {
      if (!HHMM_RE.test(draft)) {
        setDraftErr('時間格式須為 HH:MM（00:00~23:59）')
        return
      }
      setDraftErr(undefined)
      if (await onSaveTime({ daily_at: draft })) setEditing(null)
    } else if (editing === 'rounds') {
      const parsed = parseRoundsInput(draft)
      if (!parsed) {
        setDraftErr(`請輸入 1~${MAX_ROUNDS} 個 HH:MM 時間（00:00~23:59），以逗號分隔`)
        return
      }
      setDraftErr(undefined)
      if (await onSaveTime({ rounds_at: parsed })) setEditing(null)
    }
  }

  return (
    <ul className="ops-switches">
      <li>
        <div className="ops-switch-row">
          <label className="ops-switch">
            <input
              type="checkbox"
              role="switch"
              checked={switches.daily}
              disabled={disabled}
              onChange={() => onToggle('daily', !switches.daily)}
            />
            <span>每日晨報（{worker.run_at}）</span>
          </label>
          <span className="ops-hint">蒐集 → 寫報告 → 寄信</span>
          {dailyOverridden && <span className="ops-hint">預設 {worker.run_at_default}</span>}
          <button type="button" className="ops-btn ops-btn-sm" disabled={disabled} onClick={() => openEdit('daily')}>
            修改每日晨報時間
          </button>
          {dailyOverridden && (
            <button
              type="button"
              className="ops-btn ops-btn-sm"
              disabled={disabled}
              onClick={() => void onSaveTime({ daily_at: null })}
            >
              每日晨報恢復預設
            </button>
          )}
        </div>
        {editing === 'daily' && (
          <div className="ops-time-edit">
            <div className="ops-row">
              <label htmlFor="ops-daily-at">每日晨報時間</label>
              <input id="ops-daily-at" type="time" value={draft} disabled={disabled} onChange={(ev) => setDraft(ev.target.value)} />
              <button type="button" className="ops-btn ops-btn-sm ops-primary" disabled={disabled} onClick={() => void submitEdit()}>
                儲存
              </button>
              <button type="button" className="ops-btn ops-btn-sm" disabled={disabled} onClick={() => setEditing(null)}>
                取消
              </button>
            </div>
            {draftErr && <p className="ops-msg ops-err">{draftErr}</p>}
            <p className="ops-note">改到今天已過的時間，今天不會補跑。</p>
          </div>
        )}
      </li>
      <li>
        <div className="ops-switch-row">
          <label className="ops-switch">
            <input
              type="checkbox"
              role="switch"
              checked={switches.rounds}
              disabled={disabled}
              onChange={() => onToggle('rounds', !switches.rounds)}
            />
            <span>白天累積（{roundsText}）</span>
          </label>
          <span className="ops-hint">抓新聞進候選池</span>
          {roundsOverridden && <span className="ops-hint">預設 {worker.rounds_default!.join('、')}</span>}
          <button type="button" className="ops-btn ops-btn-sm" disabled={disabled} onClick={() => openEdit('rounds')}>
            修改白天累積時間
          </button>
          {roundsOverridden && (
            <button
              type="button"
              className="ops-btn ops-btn-sm"
              disabled={disabled}
              onClick={() => void onSaveTime({ rounds_at: null })}
            >
              白天累積恢復預設
            </button>
          )}
        </div>
        {editing === 'rounds' && (
          <div className="ops-time-edit">
            <div className="ops-row">
              <label htmlFor="ops-rounds-at">白天累積時間</label>
              <input id="ops-rounds-at" type="text" value={draft} disabled={disabled} onChange={(ev) => setDraft(ev.target.value)} />
              <button type="button" className="ops-btn ops-btn-sm ops-primary" disabled={disabled} onClick={() => void submitEdit()}>
                儲存
              </button>
              <button type="button" className="ops-btn ops-btn-sm" disabled={disabled} onClick={() => setEditing(null)}>
                取消
              </button>
            </div>
            {draftErr && <p className="ops-msg ops-err">{draftErr}</p>}
            <p className="ops-note">改到今天已過的時間，今天不會補跑。</p>
          </div>
        )}
      </li>
    </ul>
  )
}

function OpsPanel() {
  const { status, error, refresh, busy } = useOpsStatus()
  const [chosen, setChosen] = useState<RunStep>()
  const [sending, setSending] = useState(false)
  const [toggling, setToggling] = useState(false)
  const [message, setMessage] = useState<Message>()
  if (!status) return error ? <p className="ops-msg ops-err">{error.message}</p> : <Loading />

  const last = status.last_run
  const suggested = last && last.exit_code ? resumeFrom(last.step) : 'collect'
  const from = chosen ?? suggested
  const blocked = sending || busy || !status.worker.online

  async function toggleSchedule(key: 'daily' | 'rounds', next: boolean) {
    if (!next) {
      const label = key === 'daily' ? '每日晨報' : '白天累積'
      const text = `暫停「${label}」排程？\n\n關掉後不會自動跑；重新打開時今天已過的時間不補跑，要補請用下面的「執行每日流程」。`
      if (!window.confirm(text)) return
    }
    setToggling(true)
    setMessage(undefined)
    try {
      await api.ops.schedule({ [key]: next })
      refresh()
    } catch (err) {
      setMessage({ kind: 'err', text: (err instanceof Error && err.message) || '切換失敗，請重試' })
    } finally {
      setToggling(false)
    }
  }

  async function saveScheduleTime(patch: { daily_at: string | null } | { rounds_at: string[] | null }): Promise<boolean> {
    setToggling(true)
    setMessage(undefined)
    try {
      await api.ops.schedule(patch)
      refresh()
      return true
    } catch (err) {
      setMessage({ kind: 'err', text: (err instanceof Error && err.message) || '修改時間失敗，請重試' })
      return false
    } finally {
      setToggling(false)
    }
  }

  async function send(kind: OpsKind, confirmText: string, start?: RunStep) {
    if (!window.confirm(confirmText)) return
    setSending(true)
    setMessage(undefined)
    try {
      await api.ops.request(kind, start)
      setMessage({ kind: 'ok', text: '已開始' })
    } catch (err) {
      setMessage({ kind: 'err', text: (err instanceof Error && err.message) || '送出失敗，請重試' })
    } finally {
      setSending(false)
      refresh()
    }
  }

  const runConfirm =
    from === 'collect' || from === 'write'
      ? `立刻跑每日流程（從「${STEP_LABEL[from]}」開始）？會用到本地模型，完成後寄出 email。`
      : `立刻從「${STEP_LABEL[from]}」開始，用今天已經寫好的報告重新排版並寄出 email？`

  return (
    <>
      <section className="ops-section" aria-label="排程">
        <h2>排程</h2>
        <WorkerView status={status} />
        <ScheduleSwitches
          status={status}
          disabled={toggling}
          onToggle={(k, next) => void toggleSchedule(k, next)}
          onSaveTime={saveScheduleTime}
        />
      </section>

      <section className="ops-section" aria-label="上次每日流程">
        <h2>上次每日流程</h2>
        <LastRun status={status} />
      </section>

      <section className="ops-section" aria-label="手動執行">
        <h2>手動執行</h2>
        <div className="ops-row">
          <label htmlFor="ops-from">從哪一步開始</label>
          <select id="ops-from" value={from} onChange={(ev) => setChosen(ev.target.value as RunStep)}>
            {STEPS.map((s) => (
              <option key={s} value={s}>
                {STEP_LABEL[s]}
                {s === suggested && last?.exit_code ? '（上次失敗的那步）' : ''}
              </option>
            ))}
          </select>
          <button type="button" className="ops-btn ops-primary" disabled={blocked} onClick={() => void send('run', runConfirm, from)}>
            執行每日流程
          </button>
        </div>
        <p className="ops-note">
          從中間的步驟開始會沿用今天已有的產出（例如寄信設定修好後從「排版」重寄，不必重寫報告）。選「寄信」會從排版開始，因為寄信需要排版的輸出。
        </p>
        <ul className="ops-jobs">
          <li>
            <button
              type="button"
              className="ops-btn"
              disabled={blocked}
              onClick={() => void send('sources-check', '抓一次所有來源，看哪些來源壞了？（不寫任何檔案，也不用模型）')}
            >
              試抓來源
            </button>
            <span>抓一次所有來源，列出抓到幾則與失敗的來源。不寫檔、不用模型，約幾分鐘。</span>
          </li>
          <li>
            <button
              type="button"
              className="ops-btn ops-danger"
              disabled={blocked}
              onClick={() =>
                void send(
                  'kg-rebuild',
                  '清掉知識圖譜，依日期重跑全部的新聞資料？\n\n會用掉不少模型額度、可能要跑很久，期間每日流程不會開始。你標的「事實有誤／確認可信」會保留。',
                )
              }
            >
              重建知識圖譜
            </button>
            <span>清掉知識圖譜，依日期重跑全部的新聞資料。萃取規則改了、或資料庫壞掉時用。很花額度與時間。</span>
          </li>
        </ul>
        <p className={`ops-msg${message ? ` ops-${message.kind}` : ''}`} role="status">
          {message?.text ?? (error ? `更新狀態失敗：${error.message}` : '')}
        </p>
      </section>

      <section className="ops-section" aria-label="最近一次手動執行">
        <h2>最近一次手動執行</h2>
        <JobView status={status} />
      </section>
    </>
  )
}

export function OpsPage() {
  return (
    <OpsShell title="維運">
      <OpsPanel />
    </OpsShell>
  )
}

/* ---------- /ops/metrics：執行紀錄 ---------- */

const DAYS = [7, 14, 30, 90] as const
const STAGE_COLS: [string, string][] = [
  ['fetch', '抓取'],
  ['curate', '整理'],
  ['search', '搜尋'],
  ['enrich', '補原文'],
  ['claude', '撰寫'],
  ['render', '排版'],
]

function secs(s: number | undefined): string {
  if (s === undefined) return '—'
  if (s < 60) return `${s.toFixed(1)}s`
  const m = Math.floor(s / 60)
  return `${m}m${String(Math.round(s - m * 60)).padStart(2, '0')}s`
}

/** 沒有值的格子淡掉，有數字的才看得清楚 */
const Cell = ({ children }: { children: string }) => <td className={children === '—' ? 'ops-nil' : undefined}>{children}</td>
const num = (n: number | null | undefined) => (n === null || n === undefined ? '—' : n.toLocaleString('en-US'))

function resultText(run: MetricsRun): { text: string; tone?: 'ok' | 'bad' } {
  if (!run.result) return { text: '—' }
  if (run.result.exit_code === 0) return { text: '成功', tone: 'ok' }
  return { text: `${stepLabel(run.result.step)} exit ${run.result.exit_code}`, tone: 'bad' }
}

function MetricsTable({ runs, showLabel }: { runs: MetricsRun[]; showLabel: boolean }) {
  return (
    <div className="ui-table-wrap">
      <table className="ui-table ops-runs">
        <thead>
          <tr>
            <th scope="col">日期</th>
            <th scope="col">開始</th>
            {showLabel && <th scope="col">標籤</th>}
            <th scope="col">結果</th>
            <th scope="col">總耗時</th>
            {STAGE_COLS.map(([, label]) => (
              <th scope="col" key={label}>
                {label}
              </th>
            ))}
            <th scope="col">則數</th>
            <th scope="col">輸入 token</th>
            <th scope="col">輸出 token</th>
            <th scope="col">回合</th>
            <th scope="col">費用（USD）</th>
          </tr>
        </thead>
        <tbody>
          {runs.map((run, i) => {
            const result = resultText(run)
            return (
              <tr key={`${run.date}-${run.time}-${i}`} data-same-day={run.date === runs[i - 1]?.date || undefined}>
                <th scope="row">{run.date}</th>
                <td>
                  {run.time}
                  {run.trigger && run.trigger !== 'schedule' && <span className="ops-hint"> {TRIGGER_LABEL[run.trigger] ?? run.trigger}</span>}
                </td>
                {showLabel && <td>{run.label}</td>}
                <td className={result.tone ? `ops-${result.tone}` : 'ops-nil'}>{result.text}</td>
                <Cell>{secs(run.seconds.pipeline)}</Cell>
                {STAGE_COLS.map(([stage]) => (
                  <Cell key={stage}>{secs(run.seconds[stage])}</Cell>
                ))}
                <Cell>{num(run.items)}</Cell>
                <Cell>{num(run.tokens?.input)}</Cell>
                <Cell>{num(run.tokens?.output)}</Cell>
                <Cell>{num(run.turns)}</Cell>
                <Cell>{run.usd === null ? '—' : run.usd.toFixed(2)}</Cell>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}

/** 期間與「包含測試」記在網址（?days=&all=1）：重新整理、從設定頁按上一頁回來都還在，也能存成書籤 */
function MetricsPanel() {
  const [params, setParams] = useSearchParams()
  const asked = Number(params.get('days'))
  const days = DAYS.includes(asked as (typeof DAYS)[number]) ? asked : 14
  const all = params.get('all') === '1'
  const update = (next: { days?: number; all?: boolean }) => {
    const d = next.days ?? days
    const a = next.all ?? all
    setParams({ ...(d !== 14 && { days: String(d) }), ...(a && { all: '1' }) }, { replace: true })
  }
  const setDays = (d: number) => update({ days: d })
  const setAll = (a: boolean) => update({ all: a })
  const { data, error } = useFetch(() => api.ops.metrics(days, all), [days, all])
  const total = data?.runs.reduce((sum, r) => sum + (r.usd ?? 0), 0) ?? 0
  return (
    <>
      <div className="ops-row">
        <label htmlFor="ops-days">期間</label>
        <select id="ops-days" value={days} onChange={(ev) => setDays(Number(ev.target.value))}>
          {DAYS.map((d) => (
            <option key={d} value={d}>
              最近 {d} 天
            </option>
          ))}
        </select>
        <label className="ops-check">
          <input type="checkbox" checked={all} onChange={(ev) => setAll(ev.target.checked)} />
          包含測試與維運工作
        </label>
      </div>
      {error ? (
        <p className="ops-msg ops-err">{error.message}</p>
      ) : !data ? (
        <Loading />
      ) : (
        <>
          {!data.debug && (
            <p className="ops-note ops-warn">config.json 的 debug 沒有開，不會記錄新的執行紀錄（容器裡也可以用 NEWSLETTER_DEBUG=1 打開）。</p>
          )}
          {data.runs.length === 0 ? (
            <p className="ops-note">這段期間沒有執行紀錄。</p>
          ) : (
            <>
              <p className="ops-note">
                共 {data.runs.length} 次，費用合計 {total.toFixed(2)} USD（只有會呼叫模型的步驟有費用：撰寫、搜尋、知識圖譜）。本地端沒有計費，這個金額只是估算用量。
              </p>
              <MetricsTable runs={data.runs} showLabel={data.all} />
            </>
          )}
        </>
      )}
    </>
  )
}

export function OpsMetricsPage() {
  return (
    <OpsShell title="執行紀錄">
      <MetricsPanel />
    </OpsShell>
  )
}

/* ---------- /ops/config：設定（唯讀） ---------- */

function SourceTable({ source }: { source: SourceFile }) {
  if ('error' in source) {
    return (
      <section className="ops-source">
        <h3>{source.file}</h3>
        <p className="ops-msg ops-err">{source.error}</p>
      </section>
    )
  }
  const defaults = Object.entries(source.defaults)
  return (
    <section className="ops-source">
      <h3>
        {source.label || source.topic || source.file}
        <span className="ops-hint">
          {' '}
          {source.topic && `${source.topic} · `}
          {source.file} · {source.feeds.length} 個來源
        </span>
      </h3>
      {defaults.length > 0 && (
        <p className="ops-note">
          預設：
          {defaults.map(([k, v]) => `${k} = ${JSON.stringify(v)}`).join('、')}
        </p>
      )}
      <div className="ui-table-wrap">
        <table className="ui-table ops-feeds">
          <thead>
            <tr>
              <th scope="col">名稱</th>
              <th scope="col">類型</th>
              <th scope="col">網址</th>
              <th scope="col">備註</th>
            </tr>
          </thead>
          <tbody>
            {source.feeds.map((feed, i) => (
              <tr key={`${feed.name}-${i}`}>
                <th scope="row">{feed.name}</th>
                <td>{feed.type}</td>
                <td className="ops-url">
                  {typeof feed.url === 'string' && SAFE_HREF.test(feed.url) ? (
                    <a href={feed.url} {...EXTERNAL}>
                      {feed.url}
                    </a>
                  ) : (
                    String(feed.url ?? '—')
                  )}
                </td>
                <td>{typeof feed.note === 'string' ? feed.note : ''}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  )
}

function ConfigPanel() {
  const { data, error } = useFetch(api.ops.config, [])
  if (error) return <p className="ops-msg ops-err">{error.message}</p>
  if (!data) return <Loading />
  const feeds = data.sources.reduce((n, s) => n + ('feeds' in s ? s.feeds.length : 0), 0)
  return (
    <>
      <p className="ops-note">
        唯讀。設定檔在 repo 的 <code>config/</code>（有版控），跟著映像部署；要改就改 repo、合併後重新部署。執行紀錄裡「則數」很少、或「試抓來源」有失敗的來源時，來這裡對照。
      </p>
      <section className="ops-section" aria-label="新聞來源">
        <h2>
          新聞來源<span className="ops-hint">（{data.sources.length} 個主題、{feeds} 個來源）</span>
        </h2>
        {data.sources.length === 0 ? <p className="ops-note">沒有 config/sources.d/*.json。</p> : data.sources.map((s) => <SourceTable key={s.file} source={s} />)}
      </section>
      <section className="ops-section" aria-label="興趣">
        <h2>興趣（interests.md）</h2>
        {data.interests === null ? <p className="ops-note">沒有 config/interests.md。</p> : <pre className="ops-pre" role="region" aria-label="interests.md" tabIndex={0}>{data.interests}</pre>}
      </section>
      <section className="ops-section" aria-label="主設定">
        <h2>主設定（config.json）</h2>
        {data.config === null ? (
          <p className="ops-msg ops-err">讀不到 config/config.json，或不是合法的 JSON。</p>
        ) : (
          <details>
            <summary>展開</summary>
            <pre className="ops-pre" role="region" aria-label="config.json" tabIndex={0}>{JSON.stringify(data.config, null, 2)}</pre>
          </details>
        )}
      </section>
    </>
  )
}

export function OpsConfigPage() {
  return (
    <OpsShell title="設定">
      <ConfigPanel />
    </OpsShell>
  )
}
