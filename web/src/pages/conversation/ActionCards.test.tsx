import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { AgentActionCard, TailoredResumeData } from '../../api/types'
import { jsonResponse, stubFetch } from '../../test/fetchMock'
import { renderWithProviders } from '../../test/render'
import { CardResult, PendingCard, SKIPPED_ANSWER } from './ActionCards'

// 服务端按工具标注给出 undoable；这里默认按可撤销，个别测试单独覆盖。
const base = { action_id: 'a1', run_id: 'r1', status: 'pending' as const, undoable: true }
const title = () => '后端实习生'

describe('确认卡', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })
  it('确认按钮点一次就禁用，连点也只提交一次', async () => {
    const user = userEvent.setup()
    let finish: (value: string | null) => void = () => undefined
    const decide = vi.fn(() => new Promise<string | null>((resolve) => (finish = resolve)))
    const card: AgentActionCard = {
      ...base,
      kind: 'confirmation',
      tool: 'set_current_job',
      args: { job_id: 'j1', title: '后端实习生' },
    }
    renderWithProviders(<PendingCard card={card} title={title} decide={decide} />)

    expect(screen.getByText('把当前岗位设为「后端实习生」')).toBeInTheDocument()
    const confirm = screen.getByRole('button', { name: '确认切换' })
    await user.click(confirm)
    await user.click(confirm)
    expect(decide).toHaveBeenCalledTimes(1)
    expect(decide).toHaveBeenCalledWith({ decision: 'confirm' })
    expect(screen.getByRole('button', { name: /拒\s?绝/ })).toBeDisabled()
    finish(null)
  })

  it('修改简历条目显示改前、改后和依据检查结论', () => {
    const card: AgentActionCard = {
      ...base,
      kind: 'confirmation',
      tool: 'edit_resume_item',
      args: {
        previous_text: '负责接口开发',
        text: '主导接口开发',
        check: {
          text: '负责接口开发与联调',
          layers: 'full',
          issues: [{ kind: 'role', message: '「主导」超出你确认的职责程度', fragment: null }],
        },
      },
    }
    const { container } = renderWithProviders(
      <PendingCard card={card} title={title} decide={vi.fn()} />,
    )

    expect(container.querySelector('.action-card.is-pending')).toBeInTheDocument()
    expect(screen.getByText('等你确认')).toBeInTheDocument()
    expect(screen.getByText('现在')).toBeInTheDocument()
    expect(screen.getByText('改成')).toBeInTheDocument()
    expect(screen.getByText('负责接口开发')).toBeInTheDocument()
    expect(screen.getByText('负责接口开发与联调')).toBeInTheDocument()
    expect(screen.getByText('「主导」超出你确认的职责程度')).toBeInTheDocument()
  })

  it('修改简历条目依据检查通过时在绿底上列出白底事实编号', async () => {
    const resume: TailoredResumeData = {
      resume_id: 'res-1',
      run_id: 'run-edit',
      version_id: 'v1',
      version: 1,
      current_version_id: 'v1',
      versions: [],
      content: {
        header: ['林同学'],
        style: { font: 'default', size_pt: 10.5, leading: 1.5 },
        sections: [
          {
            title: '项目经历',
            kind: 'project',
            entries: [
              {
                entry_id: 'e1',
                experience: '问答',
                heading: '问答',
                title: '问答',
                time: null,
                lines: [],
                bullets: [
                  {
                    bullet_id: 'bul-1',
                    text: '用 FastAPI 实现问答接口',
                    fact_ids: ['f-1', 'f-2'],
                    origin: 'passed',
                    edited: false,
                    check: { text: '用 FastAPI 实现问答接口', layers: 'full', issues: [] },
                  },
                ],
              },
            ],
          },
        ],
      },
      facts: {
        'f-1': {
          experience: '问答',
          text: '用 FastAPI 实现问答接口',
          source: 'resume',
          source_quote: null,
        },
        'f-2': {
          experience: '问答',
          text: '整理 48 条评测集',
          source: 'resume',
          source_quote: null,
        },
      },
    }
    stubFetch({
      'GET /api/tailor-runs/run-edit/resume': () => jsonResponse(200, resume),
    })

    const card: AgentActionCard = {
      ...base,
      kind: 'confirmation',
      tool: 'edit_resume_item',
      args: {
        run_id: 'run-edit',
        bullet_id: 'bul-1',
        previous_text: '实现问答接口',
        text: '用 FastAPI 实现问答接口',
        check: { text: '用 FastAPI 实现问答接口', layers: 'full', issues: [] },
      },
    }
    const { container } = renderWithProviders(
      <PendingCard card={card} title={title} decide={vi.fn()} />,
    )

    expect(await screen.findByText('F1')).toBeInTheDocument()
    expect(screen.getByText('F2')).toBeInTheDocument()
    expect(
      container.querySelector('.grounding-verdict.is-ok .fact-badge.is-on-green'),
    ).toBeInTheDocument()
  })

  it('不认识的工具用通用渲染：工具名和参数键值对，仍可确认', async () => {
    const user = userEvent.setup()
    const decide = vi.fn(async () => null)
    const card: AgentActionCard = {
      ...base,
      kind: 'confirmation',
      tool: 'save_memory',
      args: { kind: 'writing', text: '简历不用第一人称', tags: ['风格'] },
    }
    renderWithProviders(<PendingCard card={card} title={title} decide={decide} />)

    expect(screen.getByText('执行「save_memory」')).toBeInTheDocument()
    expect(screen.getByText('简历不用第一人称')).toBeInTheDocument()
    expect(screen.getByText('["风格"]')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '确认执行' }))
    expect(decide).toHaveBeenCalledWith({ decision: 'confirm' })
  })
})

describe('提问卡', () => {
  it('答案按问题 ID 一一对应，跳过的问题也交一个答案', async () => {
    const user = userEvent.setup()
    const decide = vi.fn(async () => null)
    const card: AgentActionCard = {
      ...base,
      kind: 'question',
      tool: 'ask_user',
      args: {
        type: 'questions',
        questions: [
          { question_id: 'q1', text: '你在项目里负责哪部分？' },
          { question_id: 'q2', text: '有量化结果吗？' },
        ],
      },
    }
    renderWithProviders(<PendingCard card={card} title={title} decide={decide} />)

    const submit = screen.getByRole('button', { name: '提交回答' })
    await user.type(screen.getByLabelText('你在项目里负责哪部分？'), '  后端接口 ')
    expect(submit).toBeDisabled() // 第二问还没答
    await user.click(screen.getAllByRole('button', { name: '先跳过' })[1])
    await user.click(submit)

    expect(decide).toHaveBeenCalledWith({
      decision: 'confirm',
      answers: { q1: '后端接口', q2: SKIPPED_ANSWER },
    })
  })

  it('岗位选择卡只带 job_choice', async () => {
    const user = userEvent.setup()
    const decide = vi.fn(async () => null)
    const card: AgentActionCard = {
      ...base,
      kind: 'question',
      tool: 'ask_user',
      args: { type: 'job_choice', question: '?', job_id: 'j2', choices: ['new', 'switch', 'keep'] },
    }
    renderWithProviders(<PendingCard card={card} title={title} decide={decide} />)

    await user.click(screen.getByRole('button', { name: '切换到新岗位' }))
    await waitFor(() =>
      expect(decide).toHaveBeenCalledWith({ decision: 'confirm', job_choice: 'switch' }),
    )
  })
})

it('升级前尚未决定的记忆卡可关闭', async () => {
  const user = userEvent.setup()
  const decide = vi.fn(async () => null)
  const card: AgentActionCard = {
    ...base,
    kind: 'confirmation',
    tool: 'remember',
    args: { key: 'excluded_types' },
  }
  renderWithProviders(<PendingCard card={card} title={title} decide={decide} />)
  expect(screen.getByText('旧版记忆确认')).toBeInTheDocument()
  await user.click(screen.getByRole('button', { name: /关\s?闭/ }))
  expect(decide).toHaveBeenCalledWith({ decision: 'reject' })
})

it('新版记忆和遗忘确认卡标明记忆与来源原话，忘记显示待删原文', async () => {
  const user = userEvent.setup()
  const decide = vi.fn(async () => null)
  const rememberCard: AgentActionCard = {
    ...base,
    kind: 'confirmation',
    tool: 'remember',
    args: { category: 'job_pref', content: '不投外包公司', quote: '我不投外包' },
  }
  const forgetCard: AgentActionCard = {
    ...base,
    action_id: 'a2',
    kind: 'confirmation',
    tool: 'forget',
    args: {
      memory_id: 'm1',
      category: 'job_pref',
      content: '不投外包公司',
      quote: '外包也可以看看',
    },
  }
  renderWithProviders(
    <>
      <PendingCard card={rememberCard} title={title} decide={decide} />
      <PendingCard card={forgetCard} title={title} decide={decide} />
    </>,
  )
  expect(screen.getByText('记住记忆')).toBeInTheDocument()
  expect(screen.getByText('忘记记忆')).toBeInTheDocument()
  expect(screen.getAllByText('不投外包公司')).toHaveLength(2)
  expect(screen.getByText('你说的「我不投外包」')).toBeInTheDocument()
  expect(screen.getByText('你说的「外包也可以看看」')).toBeInTheDocument()
  await user.click(screen.getByRole('button', { name: '确认记住' }))
  expect(decide).toHaveBeenCalledWith({ decision: 'confirm' })
  await user.click(screen.getByRole('button', { name: '确认忘记' }))
  expect(decide).toHaveBeenCalledTimes(2)
})

it('记忆确认卡撤销后提示下一轮起生效', () => {
  const card: AgentActionCard = {
    ...base,
    kind: 'confirmation',
    tool: 'forget',
    args: { memory_id: 'm1', category: 'job_pref', content: '不投外包公司', quote: '忘掉' },
  }
  renderWithProviders(
    <CardResult
      tool={card.tool}
      title={title}
      outcome={{ state: 'decided', action: { ...card, status: 'undone', result: {} } }}
    />,
  )
  expect(screen.getByText('已撤销（下一轮起生效）')).toBeInTheDocument()
})

it('shows the application details and offers undo after the confirmed write', async () => {
  const user = userEvent.setup()
  const decide = vi.fn(async () => null)
  const undo = vi.fn()
  const card: AgentActionCard = {
    ...base,
    kind: 'confirmation',
    tool: 'record_application',
    args: {
      job_id: 'j1',
      title: '平台实习',
      company: '示例公司',
      resume_version: 3,
      resume_generated_at: '2026-11-26T12:30:00',
      applied_at: '2026-11-27',
      channel: '官网',
    },
  }
  renderWithProviders(
    <>
      <PendingCard card={card} title={title} decide={decide} />
      <CardResult
        tool={card.tool}
        title={title}
        outcome={{
          state: 'decided',
          action: {
            ...card,
            status: 'executed',
            result: { application_id: 'submission', job_id: 'j1' },
          },
        }}
        onUndo={undo}
      />
    </>,
  )
  expect(screen.getByText('平台实习')).toBeInTheDocument()
  for (const detail of ['第 3 版简历', '示例公司', '2026-11-27', '官网']) {
    expect(screen.getByText(detail)).toBeInTheDocument()
  }
  expect(screen.getByText(/生成于.*11.*26.*12:30/)).toBeInTheDocument()
  await user.click(screen.getByRole('button', { name: '确认记录' }))
  expect(decide).toHaveBeenCalledWith({ decision: 'confirm' })
  expect(screen.getByRole('link', { name: '查看岗位' })).toHaveAttribute('href', '/jobs/j1')
  expect(screen.getByRole('link', { name: '在投递页查看' })).toHaveAttribute(
    'href',
    '/applications?id=submission',
  )
  await user.click(screen.getByRole('button', { name: /撤\s?销/ }))
  expect(undo).toHaveBeenCalledOnce()

  renderWithProviders(
    <CardResult
      tool={card.tool}
      title={title}
      outcome={{ state: 'past', step: { tool: card.tool, job_id: 'j1' } }}
    />,
  )
  expect(screen.getAllByRole('link', { name: '在投递页查看' })[1]).toHaveAttribute(
    'href',
    '/applications',
  )
})

it('原话只针对单个岗位时，记忆卡提示范围', () => {
  const card: AgentActionCard = {
    ...base,
    kind: 'confirmation',
    tool: 'remember',
    args: {
      category: 'job_pref',
      content: '不考虑外包岗位',
      quote: '这家我不考虑外包。',
      scope_warning: '原话只针对单个岗位或公司，记成长期偏好会用到以后所有岗位',
    },
  }
  renderWithProviders(<PendingCard card={card} title={title} decide={vi.fn()} />)
  expect(
    screen.getByText('原话只针对单个岗位或公司，记成长期偏好会用到以后所有岗位'),
  ).toBeInTheDocument()
})

it('岗位备注卡显示岗位和备注内容，执行后可撤销并链到岗位', async () => {
  const user = userEvent.setup()
  const decide = vi.fn(async () => null)
  const undo = vi.fn()
  const card: AgentActionCard = {
    ...base,
    kind: 'confirmation',
    tool: 'add_job_note',
    args: { job_id: 'j1', title: '平台实习', company: '示例公司', text: '外包驻场，这家不考虑' },
  }
  renderWithProviders(
    <>
      <PendingCard card={card} title={title} decide={decide} />
      <CardResult
        tool={card.tool}
        title={title}
        outcome={{
          state: 'decided',
          action: { ...card, status: 'executed', result: { job_id: 'j1', text: '外包驻场' } },
        }}
        onUndo={undo}
      />
    </>,
  )
  expect(screen.getByText('记到岗位备注')).toBeInTheDocument()
  expect(screen.getByText('示例公司 · 平台实习')).toBeInTheDocument()
  expect(screen.getByText('外包驻场，这家不考虑')).toBeInTheDocument()
  await user.click(screen.getByRole('button', { name: '确认记下' }))
  expect(decide).toHaveBeenCalledWith({ decision: 'confirm' })
  expect(screen.getByRole('link', { name: '查看岗位' })).toHaveAttribute('href', '/jobs/j1')
  await user.click(screen.getByRole('button', { name: /撤\s?销/ }))
  expect(undo).toHaveBeenCalled()
})

it('简历页头修改卡显示改前改后，执行后可撤销', async () => {
  const user = userEvent.setup()
  const decide = vi.fn(async () => null)
  const undo = vi.fn()
  const card: AgentActionCard = {
    ...base,
    kind: 'confirmation',
    tool: 'edit_resume_header',
    args: {
      run_id: 'r1',
      line: 1,
      previous_text: '每周可到岗 4 天',
      text: '每周可到岗 5 天',
      base_version_id: 'v1',
    },
  }
  renderWithProviders(
    <>
      <PendingCard card={card} title={title} decide={decide} />
      <CardResult
        tool={card.tool}
        title={title}
        outcome={{ state: 'decided', action: { ...card, status: 'executed', result: {} } }}
        onUndo={undo}
      />
    </>,
  )
  expect(screen.getByText('修改简历页头')).toBeInTheDocument()
  expect(screen.getByText('每周可到岗 4 天')).toBeInTheDocument()
  expect(screen.getByText('每周可到岗 5 天')).toBeInTheDocument()
  await user.click(screen.getByRole('button', { name: '确认修改' }))
  expect(decide).toHaveBeenCalledWith({ decision: 'confirm' })
  expect(screen.getByText('已修改简历页头，存为新版本')).toBeInTheDocument()
  await user.click(screen.getByRole('button', { name: /撤\s?销/ }))
  expect(undo).toHaveBeenCalled()
})

const publishEntry = (overrides: Record<string, unknown>): Record<string, unknown> => ({
  change: 'add',
  kind: 'action',
  responsibility: 'own',
  text: '',
  before: null,
  source: 'resume',
  source_quote: null,
  review_reasons: [],
  selectable: true,
  default_checked: true,
  ...overrides,
})

function publishCard(): AgentActionCard {
  return {
    ...base,
    kind: 'confirmation',
    tool: 'publish_facts',
    args: {
      base_fact_set_id: null,
      base_version: null,
      expected_revision: 2,
      kept: 3,
      groups: [
        {
          experience: '课程排班面板',
          section: 'project',
          items: [
            publishEntry({
              lineage_id: 'f1',
              text: '实现按周次筛选课程的功能',
              source_quote: '负责实现按周次筛选课程的功能',
            }),
            publishEntry({
              lineage_id: 'f2',
              text: '响应时间降低 50%',
              review_reasons: ['number_not_in_quote'],
              default_checked: false,
            }),
            publishEntry({
              lineage_id: 'f3',
              text: '主导了缓存重构',
              review_reasons: ['quote_not_found'],
              selectable: false,
              default_checked: false,
            }),
            publishEntry({
              lineage_id: 'f4',
              change: 'edit',
              text: '整理接口文档',
              before: '整理了接口文档',
            }),
          ],
        },
      ],
      criteria: [publishEntry({ field: 'onsite_days_per_week', int_value: 3, source: 'user' })],
      education: [],
    },
  }
}

describe('发布事实库卡', () => {
  it('按经历分组列出改动和出处，带原因的默认不勾，不能生效的不能勾', () => {
    renderWithProviders(<PendingCard card={publishCard()} title={title} decide={vi.fn()} />)

    expect(screen.getByText('发布事实库')).toBeInTheDocument()
    expect(screen.getByText('第一次发布')).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: '课程排班面板' })).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: '求职条件' })).toBeInTheDocument()
    expect(screen.getByText('出处：负责实现按周次筛选课程的功能')).toBeInTheDocument()
    expect(screen.getByText('数字和原文对不上')).toBeInTheDocument()
    expect(screen.getByText(/整理了接口文档/)).toBeInTheDocument()
    expect(screen.getByText(/整理接口文档/)).toBeInTheDocument()
    expect(screen.getByText(/每周可到岗天数：3 天\/周/)).toBeInTheDocument()
    expect(screen.getByText('另有 3 条沿用当前版本')).toBeInTheDocument()

    const clean = screen.getByRole('checkbox', { name: /实现按周次筛选课程的功能/ })
    const flagged = screen.getByRole('checkbox', { name: /响应时间降低 50%/ })
    const lost = screen.getByRole('checkbox', { name: /主导了缓存重构/ })
    expect(clean).toBeChecked()
    // 带核对原因的条目要用户逐条勾选才生效。
    expect(flagged).not.toBeChecked()
    expect(flagged).toBeEnabled()
    // 原文里找不到的条目不能勾。
    expect(lost).toBeDisabled()
    expect(lost).not.toBeChecked()
  })

  it('确认时只提交勾选的条目；一条都没勾时不能确认', async () => {
    const user = userEvent.setup()
    const decide = vi.fn(async () => null)
    renderWithProviders(<PendingCard card={publishCard()} title={title} decide={decide} />)

    await user.click(screen.getByRole('checkbox', { name: /实现按周次筛选课程的功能/ }))
    await user.click(screen.getByRole('checkbox', { name: /响应时间降低 50%/ }))
    const confirm = screen.getByRole('button', { name: '发布选中的 3 条' })
    await user.click(confirm)
    expect(decide).toHaveBeenCalledWith({
      decision: 'confirm',
      item_ids: ['f2', 'f4', 'onsite_days_per_week'],
    })

    decide.mockClear()
    renderWithProviders(<PendingCard card={publishCard()} title={title} decide={decide} />)
    for (const name of [/实现按周次筛选课程的功能/, /整理接口文档/, /3 天\/周/]) {
      await user.click(screen.getAllByRole('checkbox', { name })[1])
    }
    expect(screen.getByRole('button', { name: '没有选中任何条目' })).toBeDisabled()
    expect(decide).not.toHaveBeenCalled()
  })

  it('执行后显示版本和入口，可撤销', async () => {
    const user = userEvent.setup()
    const undo = vi.fn()
    const card = publishCard()
    renderWithProviders(
      <CardResult
        tool={card.tool}
        title={title}
        outcome={{
          state: 'decided',
          action: { ...card, status: 'executed', result: { version: 1, facts: 3 } },
        }}
        onUndo={undo}
      />,
    )
    expect(screen.getByText(/已发布事实库第 1 版/)).toBeInTheDocument()
    expect(screen.getByRole('link', { name: '去「我的 → 经历」查看' })).toHaveAttribute(
      'href',
      '/me?tab=facts',
    )
    await user.click(screen.getByRole('button', { name: /撤\s?销/ }))
    expect(undo).toHaveBeenCalledOnce()
  })

  it('服务端标注为不可撤销的工具，执行后不显示撤销', () => {
    const card: AgentActionCard = {
      ...base,
      kind: 'confirmation',
      tool: 'delete_job',
      undoable: false,
      args: { job_id: 'j1' },
    }
    renderWithProviders(
      <CardResult
        tool={card.tool}
        title={title}
        outcome={{ state: 'decided', action: { ...card, status: 'executed', result: {} } }}
        onUndo={vi.fn()}
      />,
    )
    expect(screen.queryByRole('button', { name: /撤\s?销/ })).not.toBeInTheDocument()
  })
})

describe('岗位修改与删除卡', () => {
  it('岗位字段修改卡逐项显示改前改后，执行后可撤销并链到岗位', async () => {
    const user = userEvent.setup()
    const decide = vi.fn(async () => null)
    const undo = vi.fn()
    const card: AgentActionCard = {
      ...base,
      kind: 'confirmation',
      tool: 'update_job_fields',
      args: {
        job_id: 'j1',
        title: '后端实习生',
        company: '示例公司',
        changes: [
          { field: 'basic_fields.location', before: null, after: '上海' },
          { field: 'basic_fields.salary', before: '200/天', after: '300/天' },
        ],
        patch: { basic_fields: { location: '上海', salary: '300/天' } },
      },
    }
    renderWithProviders(
      <>
        <PendingCard card={card} title={title} decide={decide} />
        <CardResult
          tool={card.tool}
          title={title}
          outcome={{
            state: 'decided',
            action: { ...card, status: 'executed', result: { job_id: 'j1' } },
          }}
          onUndo={undo}
        />
      </>,
    )
    expect(screen.getByText('修改岗位字段')).toBeInTheDocument()
    expect(screen.getByText('地点')).toBeInTheDocument()
    expect(screen.getByText('（空）')).toBeInTheDocument()
    expect(screen.getByText('上海')).toBeInTheDocument()
    expect(screen.getByText('薪资')).toBeInTheDocument()
    expect(screen.getByText('200/天')).toBeInTheDocument()
    expect(screen.getByText('300/天')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '确认修改' }))
    expect(decide).toHaveBeenCalledWith({ decision: 'confirm' })
    expect(screen.getByRole('link', { name: '查看岗位' })).toHaveAttribute('href', '/jobs/j1')
    await user.click(screen.getByRole('button', { name: /撤\s?销/ }))
    expect(undo).toHaveBeenCalledOnce()
  })

  it('删除岗位卡按实际数量写明会一起删掉什么，标明不可撤销，没有撤销入口', async () => {
    const user = userEvent.setup()
    const decide = vi.fn(async () => null)
    const card: AgentActionCard = {
      ...base,
      kind: 'confirmation',
      tool: 'delete_job',
      undoable: false,
      args: {
        job_id: 'j1',
        title: '后端实习生',
        company: '示例公司',
        match_reports: 1,
        tailor_runs: 2,
        tailored_resumes: 2,
        applications: 1,
        bound_conversations: 0,
      },
    }
    renderWithProviders(
      <>
        <PendingCard card={card} title={title} decide={decide} />
        <CardResult
          tool={card.tool}
          title={title}
          outcome={{
            state: 'decided',
            action: { ...card, status: 'executed', result: { job_id: 'j1' } },
          }}
          onUndo={vi.fn()}
        />
      </>,
    )
    expect(screen.getByText('删除岗位')).toBeInTheDocument()
    expect(screen.getByText('示例公司 · 后端实习生')).toBeInTheDocument()
    expect(screen.getByText('会一起删除：1 份匹配报告、2 份定制简历。')).toBeInTheDocument()
    expect(screen.getByText('这个岗位的 1 条投递记录会保留，但不再关联岗位。')).toBeInTheDocument()
    expect(screen.getByText('删除后不可撤销。')).toBeInTheDocument()
    const confirm = screen.getByRole('button', { name: '确认删除' })
    // 删除是不可逆的操作：确认按钮用危险色。
    expect(confirm).toHaveClass('ant-btn-dangerous')
    await user.click(confirm)
    expect(decide).toHaveBeenCalledWith({ decision: 'confirm' })
    expect(screen.getByText('已删除岗位，不可撤销')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /撤\s?销/ })).not.toBeInTheDocument()
  })
})

describe('投递记录修改与删除卡', () => {
  it('投递修改卡显示阶段和阶段日期的前后对照，执行后可撤销并链到投递页', async () => {
    const user = userEvent.setup()
    const decide = vi.fn(async () => null)
    const undo = vi.fn()
    const card: AgentActionCard = {
      ...base,
      kind: 'confirmation',
      tool: 'update_application',
      args: {
        application_id: 'app-1',
        job_id: 'j1',
        title: '后端实习生',
        company: '示例公司',
        expected_revision: 1,
        changes: [
          { field: 'stage', before: 'applied', after: 'interviewing' },
          { field: 'stage_date', before: '2026-01-05', after: '2026-01-06' },
        ],
        patch: { stage: 'interviewing', occurred_at: '2026-01-06' },
      },
    }
    renderWithProviders(
      <>
        <PendingCard card={card} title={title} decide={decide} />
        <CardResult
          tool={card.tool}
          title={title}
          outcome={{
            state: 'decided',
            action: { ...card, status: 'executed', result: { application_id: 'app-1' } },
          }}
          onUndo={undo}
        />
      </>,
    )
    expect(screen.getByText('修改投递记录')).toBeInTheDocument()
    expect(screen.getByText('阶段')).toBeInTheDocument()
    // 阶段用界面上的说法，不显示内部枚举值。
    expect(screen.getByText('已投递')).toBeInTheDocument()
    expect(screen.getByText('面试中')).toBeInTheDocument()
    expect(screen.queryByText(/interviewing/)).not.toBeInTheDocument()
    expect(screen.getByText('阶段日期')).toBeInTheDocument()
    expect(screen.getByText('2026-01-05')).toBeInTheDocument()
    expect(screen.getByText('2026-01-06')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '确认修改' }))
    expect(decide).toHaveBeenCalledWith({ decision: 'confirm' })
    expect(screen.getByRole('link', { name: '在投递页查看' })).toHaveAttribute(
      'href',
      '/applications?id=app-1',
    )
    await user.click(screen.getByRole('button', { name: /撤\s?销/ }))
    expect(undo).toHaveBeenCalledOnce()
  })

  it('删除投递卡写明是哪一条和不可撤销，没有撤销入口', async () => {
    const user = userEvent.setup()
    const decide = vi.fn(async () => null)
    const card: AgentActionCard = {
      ...base,
      kind: 'confirmation',
      tool: 'delete_application',
      undoable: false,
      args: {
        application_id: 'app-1',
        job_id: 'j1',
        title: '后端实习生',
        company: '示例公司',
        stage: 'applied',
        applied_at: '2026-01-05',
        expected_revision: 1,
      },
    }
    renderWithProviders(
      <>
        <PendingCard card={card} title={title} decide={decide} />
        <CardResult
          tool={card.tool}
          title={title}
          outcome={{ state: 'decided', action: { ...card, status: 'executed', result: {} } }}
          onUndo={vi.fn()}
        />
      </>,
    )
    expect(screen.getByText('删除投递记录')).toBeInTheDocument()
    expect(screen.getByText('示例公司 · 后端实习生')).toBeInTheDocument()
    expect(screen.getByText('2026-01-05 投递 · 已投递')).toBeInTheDocument()
    expect(screen.getByText('删除后不可撤销。')).toBeInTheDocument()
    const confirm = screen.getByRole('button', { name: '确认删除' })
    expect(confirm).toHaveClass('ant-btn-dangerous')
    await user.click(confirm)
    expect(decide).toHaveBeenCalledWith({ decision: 'confirm' })
    expect(screen.getByText('已删除投递记录，不可撤销')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /撤\s?销/ })).not.toBeInTheDocument()
  })
})

describe('简历改用事实原文与重置卡', () => {
  it('改用事实原文卡显示改前改后的正文，执行后可撤销', async () => {
    const user = userEvent.setup()
    const decide = vi.fn(async () => null)
    const undo = vi.fn()
    const card: AgentActionCard = {
      ...base,
      kind: 'confirmation',
      tool: 'use_facts_for_bullet',
      args: {
        run_id: 'r1',
        base_version_id: 'v1',
        current_version: 1,
        bullet_id: 'b1',
        before_text: '负责运单查询接口的开发与缓存设计',
        after_text: '负责运单查询接口，使用 Go 和 Redis 缓存热点运单',
      },
    }
    renderWithProviders(
      <>
        <PendingCard card={card} title={title} decide={decide} />
        <CardResult
          tool={card.tool}
          title={title}
          outcome={{ state: 'decided', action: { ...card, status: 'executed', result: {} } }}
          onUndo={undo}
        />
      </>,
    )
    expect(screen.getByText('改用事实原文')).toBeInTheDocument()
    expect(screen.getByText('现在')).toBeInTheDocument()
    expect(screen.getByText('改成事实原文')).toBeInTheDocument()
    expect(screen.getByText('负责运单查询接口的开发与缓存设计')).toBeInTheDocument()
    expect(screen.getByText('负责运单查询接口，使用 Go 和 Redis 缓存热点运单')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '确认改用' }))
    expect(decide).toHaveBeenCalledWith({ decision: 'confirm' })
    expect(screen.getByText('已改用事实原文，存为新版本')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /撤\s?销/ }))
    expect(undo).toHaveBeenCalledOnce()
  })

  it('重置卡写明回到第几版、现在的修改留在历史里', async () => {
    const user = userEvent.setup()
    const decide = vi.fn(async () => null)
    const card: AgentActionCard = {
      ...base,
      kind: 'confirmation',
      tool: 'reset_resume',
      args: { run_id: 'r1', base_version_id: 'v3', current_version: 3, reset_to_version: 1 },
    }
    renderWithProviders(<PendingCard card={card} title={title} decide={decide} />)
    expect(screen.getByText('重置简历')).toBeInTheDocument()
    expect(
      screen.getByText(/恢复成系统生成的第 1 版内容.*现在是第 3 版.*留在历史版本里/),
    ).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '确认重置' }))
    expect(decide).toHaveBeenCalledWith({ decision: 'confirm' })
  })
})
