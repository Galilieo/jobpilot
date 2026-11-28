import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router'
import { describe, expect, it } from 'vitest'
import { parseBlocks } from './messageBlocks'
import { MessageText } from './MessageText'

describe('助手回复排版', () => {
  it('分出标题、列表和段落，相邻同类列表项合在一起', () => {
    expect(parseBlocks('**结论**\n对照 JD：\n\n- 甲\n- 乙\n\n1. 一\n2. 二\n## 提醒')).toEqual([
      { type: 'paragraph', lines: ['**结论**', '对照 JD：'] },
      { type: 'list', ordered: false, items: ['甲', '乙'] },
      { type: 'list', ordered: true, items: ['一', '二'] },
      { type: 'heading', text: '提醒' },
    ])
  })

  it('表头加分隔行的竖线写法切成表格，对齐方式按分隔行', () => {
    expect(
      parseBlocks(
        '对照如下：\n| 要求 | 你的情况 | 结论 |\n| --- | :---: | ---: |\n| Python | 有 `FastAPI` 项目 | 符合 |\n| 到岗 | 每周 3 天 |\n\n总结',
      ),
    ).toEqual([
      { type: 'paragraph', lines: ['对照如下：'] },
      {
        type: 'table',
        header: ['要求', '你的情况', '结论'],
        align: [null, 'center', 'right'],
        rows: [
          ['Python', '有 `FastAPI` 项目', '符合'],
          ['到岗', '每周 3 天', ''],
        ],
      },
      { type: 'paragraph', lines: ['总结'] },
    ])
  })

  it('没有分隔行的竖线行仍当普通段落，转义的竖线留在格内', () => {
    expect(parseBlocks('| 甲 | 乙 |\n| 丙 | 丁 |')).toEqual([
      { type: 'paragraph', lines: ['| 甲 | 乙 |', '| 丙 | 丁 |'] },
    ])
    expect(parseBlocks('| 写法 |\n| --- |\n| a \\| b |')).toEqual([
      { type: 'table', header: ['写法'], align: [null], rows: [['a | b']] },
    ])
  })

  it('表格渲染成带表头的 table，格内照样处理加粗', () => {
    render(<MessageText text={'| 要求 | 结论 |\n| --- | --- |\n| Python | **符合** |'} />)
    expect(screen.getByRole('columnheader', { name: '要求' })).toBeInTheDocument()
    expect(screen.getByRole('cell', { name: '符合' })).toBeInTheDocument()
    expect(screen.getByText('符合').tagName).toBe('STRONG')
  })

  it('加粗和代码变成元素，HTML 标签按文字显示', () => {
    const { container } = render(<MessageText text={'**专业技能** 用 `FastAPI` <b>x</b>'} />)
    expect(screen.getByText('专业技能').tagName).toBe('STRONG')
    expect(screen.getByText('FastAPI').tagName).toBe('CODE')
    expect(container.querySelector('b')).toBeNull()
    expect(container.textContent).toContain('<b>x</b>')
  })

  it('匹配的 [S1] 渲染角标与来源浮层，已删除显示提示，未登记编号按纯文本显示', async () => {
    const user = userEvent.setup()
    render(
      <MemoryRouter>
        <MessageText
          text="之前聊过工作流 [S1]，那段已删 [S2]，未核验 [S99]。"
          citations={[
            {
              ref: 'S1',
              conversation_id: 'conv-a',
              seq: 3,
              title: '木槿一面复盘',
              snippet: '木槿一面重点问了 Temporal 状态机',
              source_deleted: false,
            },
            {
              ref: 'S2',
              conversation_id: 'conv-b',
              seq: 4,
              title: null,
              snippet: null,
              source_deleted: true,
            },
          ]}
        />
      </MemoryRouter>,
    )

    expect(screen.queryByRole('button', { name: /S99/ })).toBeNull()
    expect(screen.getByText(/未核验 \[S99\]/)).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '引用 1' }))
    expect(screen.getByText('木槿一面复盘')).toBeInTheDocument()
    expect(screen.getByText('木槿一面重点问了 Temporal 状态机')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: '查看原文' })).toHaveAttribute(
      'href',
      '/conversations/conv-a#message-3',
    )

    await user.click(screen.getByRole('button', { name: '引用 2' }))
    expect(screen.getByText('来源已删除')).toBeInTheDocument()
  })

  it('角标按在回答里首次出现的顺序编号，重复引用沿用同一编号，复制时带方括号', () => {
    const source = (ref: string, seq: number) => ({
      ref,
      conversation_id: 'conv-a',
      seq,
      title: '木槿协作',
      snippet: null,
      source_deleted: false,
    })
    const { container } = render(
      <MemoryRouter>
        <MessageText
          text={'第一处 [S10]，第二处 [S2][S8]\n\n- 再提 [S10]'}
          citations={[source('S2', 1), source('S8', 2), source('S10', 3)]}
        />
      </MemoryRouter>,
    )

    const labels = screen.getAllByRole('button').map((button) => button.getAttribute('aria-label'))
    expect(labels).toEqual(['引用 1', '引用 2', '引用 3', '引用 1'])
    expect(container.textContent).toContain('第一处 [1]，第二处 [2][3]')
    expect(container.textContent).toContain('再提 [1]')
  })
})
