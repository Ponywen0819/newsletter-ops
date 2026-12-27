import { api } from '../api'
import { Loading, Notice } from '@ponywen0819/ui-kit'
import { useDocumentTitle, useFetch, useRecovered } from '../hooks'
import type { FeedbackStats, InterestDrift, SourceHealthRow, StatRow } from '../types'

const GROUPS: [keyof FeedbackStats['groups'], string][] = [
  ['source', '來源'],
  ['topic', '主題'],
  ['keyword', '命中的關鍵字'],
]
const TOP = 20
const HEALTH_LABEL: Record<SourceHealthRow['status'], string> = {
  failing: '連續失敗',
  degraded: '不穩定',
  silent: '無新文章',
  low_snr: '低信噪比',
  healthy: '正常',
}

/** 有用／沒用的比例條＋百分比 */
function Ratio({ value }: { value: number | null }) {
  if (value == null) return <>—</>
  const pct = Math.round(value * 100)
  return (
    <span className="stats-ratio">
      <span className="stats-bar" aria-hidden="true">
        <span style={{ width: `${pct}%` }} />
      </span>
      <span className="stats-pct">{pct}%</span>
    </span>
  )
}

function Table({ label, rows }: { label: string; rows: StatRow[] }) {
  if (!rows.length) return null
  return (
    <section className="stats-group">
      <h2>{label}</h2>
      <table className="stats-table" aria-label={label}>
        <thead>
          <tr>
            <th scope="col">{label}</th>
            <th scope="col">有用</th>
            <th scope="col">沒用</th>
            <th scope="col">有用比例</th>
          </tr>
        </thead>
        <tbody>
          {rows.slice(0, TOP).map((r) => (
            <tr key={r.name}>
              <th scope="row">{r.name}</th>
              <td>{r.pos}</td>
              <td>{r.neg}</td>
              <td>
                <Ratio value={r.pos + r.neg > 0 ? r.pos / (r.pos + r.neg) : 0} />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {rows.length > TOP && <p className="stats-note">只列則數最多的 {TOP} 個（共 {rows.length} 個）。</p>}
    </section>
  )
}

function DriftSection({ drift }: { drift?: InterestDrift }) {
  if (!drift || (!drift.suggest_boost.length && !drift.noisy_keywords.length)) return null
  return (
    <section className="stats-group">
      <h2>興趣漂移建議</h2>
      {drift.suggest_boost.length > 0 && (
        <p className="stats-note">
          建議加入 boost：{drift.suggest_boost.map((s) => `${s.term}（${s.pos}/${s.pos + s.neg}）`).join('、')}
        </p>
      )}
      {drift.noisy_keywords.length > 0 && (
        <p className="stats-note">
          高噪音關鍵字（可降權）：{drift.noisy_keywords.map((n) => `${n.keyword}（${n.pos}/${n.pos + n.neg}）`).join('、')}
        </p>
      )}
    </section>
  )
}

function SourceHealthSection({ rows }: { rows?: SourceHealthRow[] }) {
  if (!rows?.length) return null
  return (
    <section className="stats-group">
      <h2>來源健康度與信噪比（近 30 天）</h2>
      <table className="stats-table" aria-label="來源健康度與信噪比">
        <thead>
          <tr>
            <th scope="col">來源</th>
            <th scope="col">狀態</th>
            <th scope="col">抓取 / 入選</th>
            <th scope="col">失敗次數</th>
            <th scope="col">有用比例</th>
          </tr>
        </thead>
        <tbody>
          {rows.slice(0, TOP).map((r) => (
            <tr key={r.name}>
              <th scope="row">{r.name}</th>
              <td className={`stats-${r.status}`}>{HEALTH_LABEL[r.status]}</td>
              <td>
                {r.fetched} / {r.curated}（{Math.round(r.curated_rate * 100)}%）
              </td>
              <td>{r.errors}</td>
              <td>
                <Ratio value={r.approval_rate} />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  )
}

/** 回饋統計：newsletter-feedback --stats 的網頁版，給調 config 與 interests.md 時參考。 */
export function StatsPage() {
  const { data, error } = useFetch(api.feedbackStats, [useRecovered()])
  useDocumentTitle('回饋統計')
  if (error) return <Notice title="讀取失敗">{error.message}</Notice>
  if (!data) return <Loading />
  return (
    <>
      <h1>回饋統計</h1>
      {data.total ? (
        <p className="stats-note">
          共 {data.total} 則有標記（每則只算最後一次，取消的不算）。收錄很多卻少有「有用」的關鍵字可以降權，常拿到「有用」卻不在 boost 清單的可以加進去。
        </p>
      ) : (
        <p className="stats-note">還沒有任何回饋。在晨報或 email 裡按「有用／沒用」之後，這裡會列出統計。</p>
      )}
      <DriftSection drift={data.drift} />
      <SourceHealthSection rows={data.source_health} />
      <div className="stats-grid">
        {GROUPS.map(([key, label]) => (
          <Table key={key} label={label} rows={data.groups[key]} />
        ))}
      </div>
    </>
  )
}
