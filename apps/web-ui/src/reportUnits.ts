import type { Block, InlineNode, ListItem, Report } from './types'

type TitleBlock = Extract<Block, { type: 'title' }>
type HeadingBlock = Extract<Block, { type: 'heading' }>
type CalloutBlock = Extract<Block, { type: 'callout' }>

/** 閱讀單位：筆電閱讀器右欄一次顯示一個。 */
export interface Unit {
  /** 同一份晨報內穩定：`s-<第一個區塊的序號>`，資料來源是 `s-sources`；也拿來當網址 hash */
  id: string
  /** 左清單上的文字 */
  label: string
  /** story＝段落（專題多一段導言）＋緊接的清單；list＝沒有前導段落的整張清單；paragraph＝後面不接清單的段落；callout＝第二個以後的 callout（第一個是 Grouped.callout） */
  kind: 'callout' | 'story' | 'list' | 'paragraph' | 'sources'
  blocks: Block[]
}

export interface Group {
  /** 開頭（頭條）那組沒有分類標題 */
  heading: HeadingBlock | null
  label: string
  units: Unit[]
}

export interface Grouped {
  title: TitleBlock | null
  /** 今日頭條：固定顯示在最上面，不是閱讀單位——不在 units 裡，左清單不列、不參與上一則／下一則 */
  callout: CalloutBlock | null
  groups: Group[]
  /** 沒有資料來源就是 null */
  sources: Unit | null
  /** 依畫面順序攤平（各組的 unit，最後是資料來源）：上一則／下一則照這個走 */
  units: Unit[]
}

export function plainText(nodes: InlineNode[]): string {
  return nodes.map((n) => (n.type === 'text' || n.type === 'code' ? n.text : plainText(n.children))).join('')
}

/** 清單項目（含子項目）的純文字 */
export function listItemPlainText(item: ListItem): string {
  const head = plainText(item.inline)
  if (!item.children?.length) return head
  return [head, ...item.children.map(listItemPlainText)].filter(Boolean).join('\n')
}

/** 一個閱讀單位裡所有區塊的純文字 */
export function blocksPlainText(blocks: Block[]): string {
  const parts: string[] = []
  for (const block of blocks) {
    switch (block.type) {
      case 'title':
        parts.push(block.title)
        break
      case 'heading':
      case 'callout':
      case 'paragraph':
        parts.push(plainText(block.inline))
        break
      case 'list':
        for (const item of block.items) parts.push(listItemPlainText(item))
        break
      case 'mark':
        break
    }
  }
  return parts.filter(Boolean).join('\n')
}

function collectItemUids(items: ListItem[], out: Set<string>): void {
  for (const item of items) {
    if (item.uids) {
      for (const uid of item.uids) out.add(uid)
    }
    if (item.children) collectItemUids(item.children, out)
  }
}

/** 收集一組區塊裡的所有 uid（依出現順序去重） */
export function collectBlockUids(blocks: Block[]): string[] {
  const out = new Set<string>()
  for (const block of blocks) {
    if (block.type === 'list') collectItemUids(block.items, out)
    else if (block.type === 'mark') out.add(block.uid)
  }
  return [...out]
}

/** 把 blocks 切成「分類組 → 閱讀單位」；每個區塊恰好出現一次。 */
export function groupReport(report: Report): Grouped {
  const groups: Group[] = []
  let title: TitleBlock | null = null
  let callout: CalloutBlock | null = null
  let current: Group = { heading: null, label: '', units: [] }

  const flush = () => {
    if (current.heading || current.units.length) groups.push(current)
  }
  const add = (index: number, kind: Unit['kind'], label: string, blocks: Block[]) =>
    current.units.push({ id: `s-${index}`, kind, label: label.trim() || '（無標題）', blocks })

  const { blocks } = report
  for (let i = 0; i < blocks.length; i++) {
    const block = blocks[i]!
    switch (block.type) {
      case 'title':
        if (!title) title = block
        else add(i, 'paragraph', block.title, [block]) // 多的不能丟
        break
      case 'heading':
        flush()
        current = { heading: block, label: plainText(block.inline), units: [] }
        break
      case 'callout':
        if (!callout) callout = block
        else add(i, 'callout', plainText(block.inline).slice(0, 30), [block]) // 多的不能丟
        break
      case 'paragraph': {
        const next = blocks[i + 1]
        const after = blocks[i + 2]
        if (next?.type === 'list') {
          add(i, 'story', plainText(block.inline), [block, next])
          i++
        } else if (next?.type === 'paragraph' && after?.type === 'list') {
          // 專題：標題段落、導言段落、清單，是同一則
          add(i, 'story', plainText(block.inline), [block, next, after])
          i += 2
        } else {
          add(i, 'paragraph', plainText(block.inline), [block])
        }
        break
      }
      case 'list':
        add(i, 'list', current.label || '內容', [block])
        break
      case 'mark': {
        // mark 跟著前一個單位走（清單之後的獨立回饋鈕）；開頭就出現的孤兒 mark 自成一個單位
        const last = current.units.at(-1) ?? groups.at(-1)?.units.at(-1)
        if (last) last.blocks.push(block)
        else add(i, 'paragraph', '回饋', [block])
        break
      }
    }
  }
  flush()

  const sources: Unit | null = report.sources.length ? { id: 's-sources', kind: 'sources', label: '資料來源', blocks: [] } : null
  const units = groups.flatMap((g) => g.units)
  if (sources) units.push(sources)
  return { title, callout, groups, sources, units }
}
