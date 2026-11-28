// 助手回复的轻量排版：块的切分在 messageBlocks，这里处理加粗、行内代码和跨对话引用角标。
// 不插入 HTML，回复里的任何标签都按文字显示。
import { Popover } from 'antd'
import type { ReactElement, ReactNode } from 'react'
import { Link } from 'react-router'
import type { MessageCitation } from '../../api/types'
import './citations.css'
import { parseBlocks, type Block } from './messageBlocks'
import { messageAnchor } from './messageLink'

function CitationPopoverBody({ citation }: { citation: MessageCitation }): ReactElement {
  if (citation.source_deleted) {
    return (
      <div className="citation-popover">
        <span className="citation-popover-deleted">来源已删除</span>
      </div>
    )
  }
  const href = `/conversations/${encodeURIComponent(citation.conversation_id)}#${messageAnchor(citation.seq)}`
  return (
    <div className="citation-popover">
      <div className="citation-popover-title">{citation.title ?? '未命名对话'}</div>
      {citation.snippet && <p className="citation-popover-snippet">{citation.snippet}</p>}
      <Link className="citation-popover-link" to={href}>
        查看原文
      </Link>
    </div>
  )
}

function CitationBadge({ citation }: { citation: MessageCitation }): ReactElement {
  return (
    <Popover trigger={['click', 'hover']} content={<CitationPopoverBody citation={citation} />}>
      <button type="button" className="citation-pill" aria-label={`引用 ${citation.ref}`}>
        {citation.ref}
      </button>
    </Popover>
  )
}

function inline(text: string, citations: Map<string, MessageCitation>): ReactNode[] {
  return text.split(/(\*\*[^*]+\*\*|`[^`]+`|\[S\d+\])/).map((part, index) => {
    if (part.startsWith('**') && part.endsWith('**') && part.length > 4) {
      return <strong key={index}>{part.slice(2, -2)}</strong>
    }
    if (part.startsWith('`') && part.endsWith('`') && part.length > 2) {
      return <code key={index}>{part.slice(1, -1)}</code>
    }
    if (part.startsWith('[S') && part.endsWith(']')) {
      const citation = citations.get(part.slice(1, -1))
      if (citation) return <CitationBadge key={index} citation={citation} />
    }
    return part
  })
}

function MessageTable({
  block,
  citations,
}: {
  block: Extract<Block, { type: 'table' }>
  citations: Map<string, MessageCitation>
}): ReactElement {
  const align = (index: number) => block.align[index] ?? undefined
  // 外层可横向滚动：右侧面板和手机上列多时不撑破气泡。
  return (
    <div className="message-table-wrap">
      <table className="message-table">
        <thead>
          <tr>
            {block.header.map((cell, index) => (
              <th key={index} style={{ textAlign: align(index) }}>
                {inline(cell, citations)}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {block.rows.map((row, rowIndex) => (
            <tr key={rowIndex}>
              {row.map((cell, index) => (
                <td key={index} style={{ textAlign: align(index) }}>
                  {inline(cell, citations)}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

export function MessageText({
  text,
  citations = [],
}: {
  text: string
  citations?: MessageCitation[]
}): ReactElement {
  const citationMap = new Map(citations.map((item) => [item.ref, item]))
  return (
    <div className="message-text">
      {parseBlocks(text).map((block, index) => {
        if (block.type === 'heading') return <h4 key={index}>{inline(block.text, citationMap)}</h4>
        if (block.type === 'table') {
          return <MessageTable key={index} block={block} citations={citationMap} />
        }
        if (block.type === 'list') {
          const List = block.ordered ? 'ol' : 'ul'
          return (
            <List key={index}>
              {block.items.map((item, itemIndex) => (
                <li key={itemIndex}>{inline(item, citationMap)}</li>
              ))}
            </List>
          )
        }
        return (
          <p key={index}>
            {block.lines.map((line, lineIndex) => (
              <span key={lineIndex}>
                {lineIndex > 0 && <br />}
                {inline(line, citationMap)}
              </span>
            ))}
          </p>
        )
      })}
    </div>
  )
}
