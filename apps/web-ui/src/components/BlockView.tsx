import type { ReactNode } from 'react'
import { listItemPlainText } from '../reportUnits'
import type { Block, ListItem } from '../types'
import { Inline } from './Inline'

export type RenderActions = (uids: string[], quote: string) => ReactNode

function Items({
  items,
  votable,
  renderActions,
  getQuote,
}: {
  items: ListItem[]
  votable: boolean
  renderActions?: RenderActions
  getQuote: (item: ListItem) => string
}) {
  return (
    <ul>
      {items.map((item, i) => (
        <li key={i} data-uids={item.uids?.length ? item.uids.join(',') : undefined}>
          <Inline nodes={item.inline} />
          {item.children && <Items items={item.children} votable={votable} renderActions={renderActions} getQuote={getQuote} />}
          {votable && item.uids?.length && renderActions ? renderActions(item.uids, getQuote(item)) : null}
        </li>
      ))}
    </ul>
  )
}

/** 晨報與追問回答共用的區塊渲染元件。不傳 renderActions 時只畫純內容（連結維持開新分頁）。 */
export function BlockView({
  block,
  renderActions,
  unitQuote,
}: {
  block: Block
  renderActions?: RenderActions
  /** 整則新聞的純文字；若清單只有一項帶 uids，追問會帶整則的純文字，否則帶該項自己的純文字 */
  unitQuote?: string
}) {
  switch (block.type) {
    case 'title':
      return (
        <div>
          <h1>{block.title}</h1>
          {block.date && <p className="report-date">{block.date.replaceAll('-', '/')}</p>}
        </div>
      )
    case 'heading':
      return (
        <h2>
          <Inline nodes={block.inline} />
        </h2>
      )
    case 'callout':
      return (
        <div className="callout">
          <Inline nodes={block.inline} />
        </div>
      )
    case 'paragraph':
      return (
        <p>
          <Inline nodes={block.inline} />
        </p>
      )
    case 'list': {
      const uidItems = block.items.filter((it) => it.uids?.length)
      const useUnitQuote = !!unitQuote && uidItems.length === 1
      const getQuote = (item: ListItem) => (useUnitQuote ? unitQuote : listItemPlainText(item))
      return <Items items={block.items} votable={block.votable !== false} renderActions={renderActions} getQuote={getQuote} />
    }
    case 'mark':
      return block.votable !== false && renderActions ? renderActions([block.uid], unitQuote ?? '') : null
  }
}
