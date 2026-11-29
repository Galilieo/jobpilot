// 确认卡、提问卡和卡片决定后的一行结果。卡片处于哪种状态由调用方按详情判断后传进来。
// 写入确认按工具分别渲染，认不出的工具用通用的键值对兜底，以后新加的工具也能确认。
import { CheckOutlined, ExclamationCircleFilled, LoadingOutlined } from '@ant-design/icons'
import { useQuery } from '@tanstack/react-query'
import { App, Button, Checkbox, Input, Space, Typography } from 'antd'
import { useMemo, useState, type ReactElement, type ReactNode } from 'react'
import { Link } from 'react-router'
import { tailoring } from '../../api/endpoints'
import type {
  AgentActionCard,
  AgentDecidedAction,
  AgentDecision,
  AgentJobChoice,
  AgentQuestionCardArgs,
  ApplicationStage,
  BulletCheck,
  CriterionField,
  DegreeLevel,
} from '../../api/types'
import { MetaList } from '../../components/MetaList'
import { FactBadge } from '../../components/FactBadge'
import { indexResumeFacts, type IndexedFact } from '../../factIndex'
import {
  APPLICATION_STAGE,
  CRITERION_LABEL,
  DEGREE_LABEL,
  JOB_FIELD_LABEL,
  REVIEW_REASON,
  formatCriterion,
  formatDateTime,
  toolLabel,
} from '../../labels'
import { tailorResumeQuery } from '../../queryKeys'
import type { ToolResultStep } from './timeline'

type Decide = (decision: AgentDecision) => Promise<string | null>
type JobTitle = (jobId: string) => string

// 「先跳过」也要按问题交一个答案（后端要求答案和问题一一对应、不能为空）。
export const SKIPPED_ANSWER = '先跳过'

const JOB_CHOICE_LABEL: Record<AgentJobChoice, string> = {
  new: '新开对话',
  switch: '切换到新岗位',
  keep: '保持不变',
}

const MEMORY_LABEL_FALLBACK: Record<string, string> = {
  target_direction: '目标方向',
  cities: '城市',
  excluded_types: '排除类型',
  job_notes: '其他求职偏好',
  tone: '语气',
  bullet_length: '每条长度',
  tech_terms: '技术名写法',
}

const WRITING_FIELD_LABEL: Record<string, string> = {
  tone: '语气',
  bullet_length: '每条长度',
  tech_terms: '技术名写法',
}

/** 点下后立即禁用（React 对点击同步更新），失败才恢复；同一张卡不会因为连点提交两次。 */
function useOnceSubmit(decide: Decide) {
  const { message } = App.useApp()
  const [submitting, setSubmitting] = useState<string | null>(null)
  async function submit(key: string, decision: AgentDecision): Promise<void> {
    setSubmitting(key)
    const failure = await decide(decision)
    if (failure) {
      void message.error(failure)
      setSubmitting(null)
    }
  }
  return { submitting, submit }
}

function CardFrame({
  kind,
  subtitle,
  children,
}: {
  kind: string
  subtitle?: string
  children: ReactNode
}): ReactElement {
  return (
    <section className="action-card is-pending" aria-label={kind}>
      <div className="action-card-head">
        <strong>{kind}</strong>
        {subtitle && <span className="action-card-sub">{subtitle}</span>}
        <span className="action-card-state">等你确认</span>
      </div>
      <div className="action-card-body">{children}</div>
    </section>
  )
}

function GroundingVerdict({
  check,
  facts = [],
}: {
  check: BulletCheck
  facts?: IndexedFact[]
}): ReactElement {
  if (check.issues.length === 0) {
    return (
      <div className="grounding-verdict is-ok">
        <CheckOutlined className="grounding-verdict-icon" />
        <span>
          依据检查通过：每处说法都有你确认过的事实
          {facts.map((item) => (
            <FactBadge
              key={item.factId}
              code={item.code}
              text={item.fact.text}
              variant="on-green"
            />
          ))}
        </span>
      </div>
    )
  }
  return (
    <div className="grounding-verdict is-warning">
      <Typography.Text type="warning">
        <ExclamationCircleFilled /> 依据检查发现 {check.issues.length} 处问题
      </Typography.Text>
      <ul>
        {check.issues.map((issue, index) => (
          <li key={index}>{issue.message}</li>
        ))}
      </ul>
    </div>
  )
}

function ResumeEditBody({ args }: { args: Record<string, unknown> }): ReactElement {
  const check = args.check as BulletCheck | undefined
  const runId = typeof args.run_id === 'string' ? args.run_id : ''
  const bulletId = typeof args.bullet_id === 'string' ? args.bullet_id : ''
  const resume = useQuery({
    queryKey: tailorResumeQuery(runId),
    queryFn: ({ signal }) => tailoring.resume(runId, undefined, signal),
    enabled: Boolean(runId && bulletId),
  })
  const facts = useMemo(() => {
    if (!resume.data || !bulletId) return []
    return indexResumeFacts(resume.data).bulletFacts(bulletId)
  }, [bulletId, resume.data])

  return (
    <>
      <div className="before-after">
        <div>
          <small>现在</small>
          <del>{String(args.previous_text ?? '')}</del>
        </div>
        <div className="is-after">
          <small>改成</small>
          <p>{check?.text ?? String(args.text ?? '')}</p>
        </div>
      </div>
      {check && <GroundingVerdict check={check} facts={facts} />}
    </>
  )
}

function GenericBody({ card }: { card: AgentActionCard }): ReactElement {
  return (
    <dl className="generic-args">
      {Object.entries(card.args).map(([key, value]) => (
        <div key={key}>
          <dt>{key}</dt>
          <dd>{typeof value === 'string' ? value : JSON.stringify(value)}</dd>
        </div>
      ))}
    </dl>
  )
}

interface ConfirmationView {
  kind: string
  subtitle?: string
  body: ReactNode
  confirm: string | null
  reject: string
  // 会删掉用户数据的操作，确认按钮用危险色。
  danger?: boolean
}

function fieldValue(value: unknown): string {
  if (value == null || value === '') return '（空）'
  return Array.isArray(value) ? value.join('；') : String(value)
}

function jobFieldLabel(field: string): string {
  const [group, name] = field.split('.')
  return group === 'basic_fields'
    ? (JOB_FIELD_LABEL[name as keyof typeof JOB_FIELD_LABEL] ?? name)
    : ({ requirements: '岗位要求', keywords: '关键词', note: '备注', archived: '归档状态' }[
        field
      ] ?? field)
}

/** 岗位字段修改：逐项列出改前、改后，和岗位详情页用的是同一批字段。 */
function JobFieldsBody({ args }: { args: Record<string, unknown> }): ReactElement {
  const changes = (args.changes as { field: string; before: unknown; after: unknown }[]) ?? []
  return (
    <dl className="field-changes">
      {changes.map((change) => (
        <div key={change.field} className="field-change">
          <dt>{jobFieldLabel(change.field)}</dt>
          <dd>
            <del>{fieldValue(change.before)}</del>
            <span aria-hidden> → </span>
            <span className="is-after">{fieldValue(change.after)}</span>
          </dd>
        </div>
      ))}
    </dl>
  )
}

/** 删除岗位：按实际数量写明会一起删掉什么。删除不可撤销。 */
function JobDeleteBody({ args }: { args: Record<string, unknown> }): ReactElement {
  const count = (key: string) => (typeof args[key] === 'number' ? (args[key] as number) : 0)
  const removed = [
    count('match_reports') > 0 && `${count('match_reports')} 份匹配报告`,
    count('tailored_resumes') > 0 && `${count('tailored_resumes')} 份定制简历`,
  ].filter(Boolean)
  return (
    <div className="action-card-content">
      <Typography.Text type="secondary">
        {[args.company, args.title || '未命名岗位'].filter(Boolean).join(' · ')}
      </Typography.Text>
      {removed.length > 0 && <p>会一起删除：{removed.join('、')}。</p>}
      {count('applications') > 0 && (
        <p>这个岗位的 {count('applications')} 条投递记录会保留，但不再关联岗位。</p>
      )}
      {count('bound_conversations') > 0 && (
        <p>{count('bound_conversations')} 段对话的当前岗位会被解除。</p>
      )}
      <Typography.Text type="danger">删除后不可撤销。</Typography.Text>
    </div>
  )
}

/** 投递记录修改：阶段、阶段日期、渠道、投递日期的前后对照。 */
function ApplicationUpdateBody({ args }: { args: Record<string, unknown> }): ReactElement {
  const changes = (args.changes as { field: string; before: unknown; after: unknown }[]) ?? []
  const label = (field: string) =>
    (
      ({
        stage: '阶段',
        stage_date: '阶段日期',
        channel: '渠道',
        applied_at: '投递日期',
      }) as Record<string, string>
    )[field] ?? field
  const value = (field: string, raw: unknown) =>
    field === 'stage'
      ? (APPLICATION_STAGE[String(raw) as ApplicationStage] ?? String(raw))
      : fieldValue(raw)
  return (
    <dl className="field-changes">
      {changes.map((change) => (
        <div key={change.field} className="field-change">
          <dt>{label(change.field)}</dt>
          <dd>
            <del>{value(change.field, change.before)}</del>
            <span aria-hidden> → </span>
            <span className="is-after">{value(change.field, change.after)}</span>
          </dd>
        </div>
      ))}
    </dl>
  )
}

/** 删除投递记录：写明是哪一条。删除不可撤销。 */
function ApplicationDeleteBody({ args }: { args: Record<string, unknown> }): ReactElement {
  const stage = APPLICATION_STAGE[String(args.stage) as ApplicationStage] ?? String(args.stage)
  return (
    <div className="action-card-content">
      <Typography.Text type="secondary">
        {[args.company, args.title || '未命名岗位'].filter(Boolean).join(' · ')}
      </Typography.Text>
      <p>
        {String(args.applied_at)} 投递 · {stage}
      </p>
      <Typography.Text type="danger">删除后不可撤销。</Typography.Text>
    </div>
  )
}

function confirmationView(card: AgentActionCard, title: JobTitle): ConfirmationView {
  const args = card.args as Record<string, unknown>
  if (card.tool === 'set_current_job') {
    const jobId = typeof args.job_id === 'string' ? args.job_id : null
    const name = typeof args.title === 'string' ? args.title : jobId && title(jobId)
    return {
      kind: '切换当前岗位',
      body: (
        <div className="action-card-content">
          <p>{jobId ? `把当前岗位设为「${name}」` : '解除这段对话的当前岗位'}</p>
        </div>
      ),
      confirm: jobId ? '确认切换' : '确认解除',
      reject: '拒绝',
    }
  }
  if (card.tool === 'edit_resume_item') {
    return {
      kind: '修改简历条目',
      body: <ResumeEditBody args={args} />,
      confirm: '确认修改',
      reject: '不改了',
    }
  }
  if (card.tool === 'record_application') {
    const jobId = typeof args.job_id === 'string' ? args.job_id : null
    const jobTitle = typeof args.title === 'string' ? args.title : jobId && title(jobId)
    const company = typeof args.company === 'string' ? args.company : ''
    const channel = typeof args.channel === 'string' ? args.channel : '渠道未填写'
    const generated =
      typeof args.resume_generated_at === 'string'
        ? `生成于 ${formatDateTime(args.resume_generated_at)}`
        : ''
    return {
      kind: '记录投递',
      body: (
        <div className="action-card-content">
          <p>{jobTitle || '未命名岗位'}</p>
          <MetaList
            items={[
              company,
              `第 ${String(args.resume_version)} 版简历`,
              generated,
              String(args.applied_at),
              channel,
            ].filter(Boolean)}
          />
        </div>
      ),
      confirm: '确认记录',
      reject: '不记录',
    }
  }
  if (card.tool === 'edit_resume_header') {
    return {
      kind: '修改简历页头',
      body: (
        <div className="before-after">
          <div>
            <small>现在</small>
            <del>{String(args.previous_text ?? '')}</del>
          </div>
          <div className="is-after">
            <small>改成</small>
            <p>{String(args.text ?? '')}</p>
          </div>
        </div>
      ),
      confirm: '确认修改',
      reject: '不改了',
    }
  }
  if (card.tool === 'use_facts_for_bullet') {
    return {
      kind: '改用事实原文',
      body: (
        <div className="before-after">
          <div>
            <small>现在</small>
            <del>{String(args.before_text ?? '')}</del>
          </div>
          <div className="is-after">
            <small>改成事实原文</small>
            <p>{String(args.after_text ?? '')}</p>
          </div>
        </div>
      ),
      confirm: '确认改用',
      reject: '不改了',
    }
  }
  if (card.tool === 'reset_resume') {
    return {
      kind: '重置简历',
      body: (
        <div className="action-card-content">
          <p>
            把这份定制简历恢复成系统生成的第 {String(args.reset_to_version)} 版内容，存为新版本
            （现在是第 {String(args.current_version)} 版）；之前的修改都留在历史版本里。
          </p>
        </div>
      ),
      confirm: '确认重置',
      reject: '不重置',
    }
  }
  if (card.tool === 'update_job_fields') {
    return {
      kind: '修改岗位字段',
      body: <JobFieldsBody args={args} />,
      confirm: '确认修改',
      reject: '不改了',
    }
  }
  if (card.tool === 'delete_job') {
    return {
      kind: '删除岗位',
      body: <JobDeleteBody args={args} />,
      confirm: '确认删除',
      reject: '不删除',
      danger: true,
    }
  }
  if (card.tool === 'update_application') {
    return {
      kind: '修改投递记录',
      body: <ApplicationUpdateBody args={args} />,
      confirm: '确认修改',
      reject: '不改了',
    }
  }
  if (card.tool === 'delete_application') {
    return {
      kind: '删除投递记录',
      body: <ApplicationDeleteBody args={args} />,
      confirm: '确认删除',
      reject: '不删除',
      danger: true,
    }
  }
  if (card.tool === 'add_job_note') {
    const jobId = typeof args.job_id === 'string' ? args.job_id : null
    const jobTitle = typeof args.title === 'string' ? args.title : jobId && title(jobId)
    const company = typeof args.company === 'string' ? args.company : ''
    return {
      kind: '记到岗位备注',
      body: (
        <div className="action-card-content">
          <Typography.Text type="secondary">
            {[company, jobTitle || '未命名岗位'].filter(Boolean).join(' · ')}
          </Typography.Text>
          <p>{String(args.text ?? '')}</p>
        </div>
      ),
      confirm: '确认记下',
      reject: '不记',
    }
  }
  if (
    card.tool === 'remember' ||
    card.tool === 'forget' ||
    card.tool === 'set_writing_preference'
  ) {
    const quote = typeof args.quote === 'string' ? args.quote : null
    // 服务端判断原话只说了某个岗位时给出提示，防止把一时的表态记成长期偏好。
    const scopeWarning =
      typeof args.scope_warning === 'string' ? (
        <Typography.Text type="warning">{args.scope_warning}</Typography.Text>
      ) : null
    if (quote === null) {
      return {
        kind: '旧版记忆确认',
        body: (
          <div className="action-card-content">
            关闭这张确认卡后，可以直接在对话里说出想记住或忘掉的偏好。
          </div>
        ),
        confirm: null,
        reject: '关闭',
      }
    }
    if (card.tool === 'forget') {
      return {
        kind: '忘记记忆',
        subtitle: '长期记忆',
        body: (
          <div className="action-card-content">
            <p>{String(args.content ?? '')}</p>
            <Typography.Text type="secondary">你说的「{quote}」</Typography.Text>
          </div>
        ),
        confirm: '确认忘记',
        reject: '保留',
      }
    }
    if (card.tool === 'set_writing_preference') {
      const label =
        typeof args.field_label === 'string'
          ? args.field_label
          : (WRITING_FIELD_LABEL[String(args.field ?? '')] ?? '写作偏好')
      const value = typeof args.value === 'string' ? args.value : '默认'
      return {
        kind: '设置写作偏好',
        subtitle: '长期记忆',
        body: (
          <div className="action-card-content">
            <p>
              {label}设为「{value}」
            </p>
            <Typography.Text type="secondary">你说的「{quote}」</Typography.Text>
            {scopeWarning}
          </div>
        ),
        confirm: '确认设置',
        reject: '不改了',
      }
    }
    const previous = typeof args.previous_content === 'string' ? args.previous_content : null
    return {
      kind: '记住记忆',
      subtitle: previous ? '替换记忆' : '长期记忆',
      body: (
        <div className="action-card-content">
          {previous && (
            <p>
              <del>{previous}</del>
            </p>
          )}
          <p>{String(args.content ?? '')}</p>
          <Typography.Text type="secondary">你说的「{quote}」</Typography.Text>
          {scopeWarning}
        </div>
      ),
      confirm: '确认记住',
      reject: '不记了',
    }
  }
  return {
    kind: `执行「${toolLabel(card.tool)}」`,
    body: (
      <div className="action-card-content">
        <GenericBody card={card} />
      </div>
    ),
    confirm: '确认执行',
    reject: '拒绝',
  }
}

function ConfirmationCard(props: {
  card: AgentActionCard
  title: JobTitle
  decide: Decide
}): ReactElement {
  const { submitting, submit } = useOnceSubmit(props.decide)
  const view = confirmationView(props.card, props.title)
  return (
    <CardFrame kind={view.kind} subtitle={view.subtitle}>
      {view.body}
      <div className="action-card-actions">
        <Button
          type="text"
          disabled={submitting !== null}
          loading={submitting === 'reject'}
          onClick={() => void submit('reject', { decision: 'reject' })}
        >
          {view.reject}
        </Button>
        {view.confirm && (
          <Button
            type="primary"
            danger={view.danger}
            disabled={submitting !== null}
            loading={submitting === 'confirm'}
            onClick={() => void submit('confirm', { decision: 'confirm' })}
          >
            {view.confirm}
          </Button>
        )}
      </div>
    </CardFrame>
  )
}

function QuestionsCard(props: {
  questions: Extract<AgentQuestionCardArgs, { type: 'questions' }>['questions']
  decide: Decide
}): ReactElement {
  const { submitting, submit } = useOnceSubmit(props.decide)
  const [answers, setAnswers] = useState<Record<string, string>>({})
  const complete = props.questions.every((question) => answers[question.question_id]?.trim())

  function answer(questionId: string, value: string): void {
    setAnswers((current) => ({ ...current, [questionId]: value }))
  }

  return (
    <CardFrame kind="需要你补充">
      <div className="action-card-content action-card-questions">
        {props.questions.map((question) => {
          const value = answers[question.question_id] ?? ''
          const skipped = value === SKIPPED_ANSWER
          return (
            <div key={question.question_id} className="question-row">
              <Typography.Text>{question.text}</Typography.Text>
              <Input.TextArea
                aria-label={question.text}
                value={skipped ? '' : value}
                placeholder={skipped ? '已跳过这一问' : '写下你的回答'}
                disabled={skipped || submitting !== null}
                autoSize={{ minRows: 1, maxRows: 4 }}
                maxLength={2000}
                onChange={(event) => answer(question.question_id, event.target.value)}
              />
              <Button
                type="link"
                size="small"
                disabled={submitting !== null}
                onClick={() => answer(question.question_id, skipped ? '' : SKIPPED_ANSWER)}
              >
                {skipped ? '改为回答' : '先跳过'}
              </Button>
            </div>
          )
        })}
      </div>
      <div className="action-card-actions">
        <Button
          type="primary"
          disabled={!complete || submitting !== null}
          loading={submitting === 'confirm'}
          onClick={() => {
            const trimmed = Object.fromEntries(
              props.questions.map((q) => [q.question_id, answers[q.question_id].trim()]),
            )
            void submit('confirm', { decision: 'confirm', answers: trimmed })
          }}
        >
          提交回答
        </Button>
      </div>
    </CardFrame>
  )
}

function JobChoiceCard(props: {
  args: Extract<AgentQuestionCardArgs, { type: 'job_choice' }>
  title: JobTitle
  decide: Decide
}): ReactElement {
  const { submitting, submit } = useOnceSubmit(props.decide)
  return (
    <CardFrame kind="又收到一个岗位">
      <div className="action-card-content">
        <p>
          新岗位「{props.title(props.args.job_id)}」已存入岗位库。要怎么处理这段对话的当前岗位？
        </p>
      </div>
      <Space className="action-card-actions" wrap>
        {props.args.choices.map((choice, index) => (
          <Button
            key={choice}
            type={index === 0 ? 'primary' : 'default'}
            disabled={submitting !== null}
            loading={submitting === choice}
            onClick={() => void submit(choice, { decision: 'confirm', job_choice: choice })}
          >
            {JOB_CHOICE_LABEL[choice]}
          </Button>
        ))}
      </Space>
    </CardFrame>
  )
}

// ---------- 发布事实库 ----------

/** 发布卡上的一条：事实、求职条件或教育，共同的部分在这里，各自的文字见 entryText。 */
interface PublishEntry {
  change: 'add' | 'edit' | 'delete'
  review_reasons: string[]
  selectable: boolean
  default_checked: boolean
  lineage_id?: string
  field?: string
  education_id?: string
  before?: unknown
  [key: string]: unknown
}

interface PublishGroup {
  experience: string
  items: PublishEntry[]
}

function entryKey(entry: PublishEntry): string {
  return String(entry.lineage_id ?? entry.field ?? entry.education_id)
}

function beforeValue(entry: PublishEntry): string | null {
  const before = entry.before as Record<string, unknown> | null
  if (!before || typeof entry.field !== 'string') {
    return typeof entry.before === 'string' ? entry.before : null
  }
  return formatCriterion(
    entry.field as CriterionField,
    before.int_value as number | null,
    before.text_value as string | null,
    before.list_value as string[] | null,
  )
}

function entryText(entry: PublishEntry): ReactNode {
  const before = beforeValue(entry)
  if (typeof entry.field === 'string') {
    const field = entry.field as CriterionField
    return (
      <>
        {CRITERION_LABEL[field]}：{before && <del>{before}</del>}
        {before && ' → '}
        {String(
          formatCriterion(
            field,
            entry.int_value as number | null,
            entry.text_value as string | null,
            entry.list_value as string[] | null,
          ),
        )}
      </>
    )
  }
  if (typeof entry.education_id === 'string') {
    return (
      <>
        {String(entry.school)} · {DEGREE_LABEL[entry.degree as DegreeLevel] ?? ''}
        {entry.change === 'delete' ? '（删除）' : ''}
      </>
    )
  }
  return (
    <>
      {before && <del>{before}</del>}
      {before && ' → '}
      {entry.change === 'delete' ? <del>{String(entry.text)}</del> : String(entry.text)}
    </>
  )
}

function PublishRow({
  entry,
  checked,
  disabled,
  onToggle,
}: {
  entry: PublishEntry
  checked: boolean
  disabled: boolean
  onToggle: (key: string, value: boolean) => void
}): ReactElement {
  const key = entryKey(entry)
  return (
    <li className="publish-entry">
      <Checkbox
        checked={checked}
        disabled={disabled || !entry.selectable}
        onChange={(event) => onToggle(key, event.target.checked)}
      >
        <span className="publish-entry-text">{entryText(entry)}</span>
      </Checkbox>
      {typeof entry.source_quote === 'string' && entry.source_quote && (
        <Typography.Text type="secondary" className="publish-quote">
          出处：{entry.source_quote}
        </Typography.Text>
      )}
      {entry.review_reasons.length > 0 && (
        <Typography.Text type="warning" className="publish-reasons">
          {entry.review_reasons.map((reason) => REVIEW_REASON[reason] ?? reason).join('；')}
        </Typography.Text>
      )}
    </li>
  )
}

/** 发布是事实库唯一的关口：勾选的这次生效，带核对原因的默认不勾，不能生效的禁用。 */
function PublishFactsCard({
  card,
  decide,
}: {
  card: AgentActionCard
  decide: Decide
}): ReactElement {
  const { submitting, submit } = useOnceSubmit(decide)
  const args = card.args as Record<string, unknown>
  const groups = (args.groups as PublishGroup[] | undefined) ?? []
  const criteria = (args.criteria as PublishEntry[] | undefined) ?? []
  const education = (args.education as PublishEntry[] | undefined) ?? []
  const [checked, setChecked] = useState<Set<string>>(
    () =>
      new Set(
        [...groups.flatMap((group) => group.items), ...criteria, ...education]
          .filter((entry) => entry.default_checked)
          .map(entryKey),
      ),
  )
  const disabled = submitting !== null
  function toggle(key: string, value: boolean): void {
    setChecked((current) => {
      const next = new Set(current)
      if (value) next.add(key)
      else next.delete(key)
      return next
    })
  }
  // 按卡片上的顺序提交，先事实、再求职条件、教育。
  const selected = [...groups.flatMap((group) => group.items), ...criteria, ...education]
    .map(entryKey)
    .filter((key) => checked.has(key))
  const sections: { title: string; items: PublishEntry[] }[] = [
    ...groups.map((group) => ({ title: group.experience, items: group.items })),
    ...(criteria.length > 0 ? [{ title: '求职条件', items: criteria }] : []),
    ...(education.length > 0 ? [{ title: '教育经历', items: education }] : []),
  ]
  return (
    <CardFrame
      kind="发布事实库"
      subtitle={
        typeof args.base_version === 'number' ? `基于第 ${args.base_version} 版` : '第一次发布'
      }
    >
      <div className="action-card-content">
        <p>
          勾选的内容会成为新的一版，定制简历只引用已发布的事实。没勾的留在草稿里，下次发布再确认。
        </p>
      </div>
      {sections.map((section) => (
        <section key={section.title} className="publish-group">
          <h4>{section.title}</h4>
          <ul>
            {section.items.map((entry) => (
              <PublishRow
                key={entryKey(entry)}
                entry={entry}
                checked={checked.has(entryKey(entry))}
                disabled={disabled}
                onToggle={toggle}
              />
            ))}
          </ul>
        </section>
      ))}
      {typeof args.kept === 'number' && args.kept > 0 && (
        <div className="action-card-content">
          <Typography.Text type="secondary">另有 {args.kept} 条沿用当前版本</Typography.Text>
        </div>
      )}
      <div className="action-card-actions">
        <Button
          type="text"
          disabled={disabled}
          loading={submitting === 'reject'}
          onClick={() => void submit('reject', { decision: 'reject' })}
        >
          不发布
        </Button>
        <Button
          type="primary"
          disabled={disabled || selected.length === 0}
          loading={submitting === 'confirm'}
          onClick={() => void submit('confirm', { decision: 'confirm', item_ids: selected })}
        >
          {selected.length > 0 ? `发布选中的 ${selected.length} 条` : '没有选中任何条目'}
        </Button>
      </div>
    </CardFrame>
  )
}

export function PendingCard(props: {
  card: AgentActionCard
  title: JobTitle
  decide: Decide
}): ReactElement {
  const { card } = props
  if (card.kind === 'question') {
    return card.args.type === 'job_choice' ? (
      <JobChoiceCard args={card.args} title={props.title} decide={props.decide} />
    ) : (
      <QuestionsCard questions={card.args.questions} decide={props.decide} />
    )
  }
  if (card.kind === 'confirmation' && card.tool === 'publish_facts') {
    return <PublishFactsCard card={card} decide={props.decide} />
  }
  return <ConfirmationCard card={card} title={props.title} decide={props.decide} />
}

// ---------- 决定之后 ----------

function canUndo(action: AgentDecidedAction): boolean {
  if (action.status !== 'executed') return false
  // 能不能撤销由服务端按工具标注给出（见 tools.py 的 Tool.undoable），这里不再列名单。
  // 提问卡只有「切换到新岗位」改了绑定，能撤销。
  return action.undoable === true || action.result?.decision === 'switch'
}

/** 已执行写入的结果文字。result 是卡片的执行结果或卡后那一步工具的结果摘要。 */
function executedText(tool: string, result: Record<string, unknown>, title: JobTitle): ReactNode {
  const jobId = typeof result.job_id === 'string' ? result.job_id : null
  if (tool === 'set_current_job')
    return jobId ? `已把当前岗位设为「${title(jobId)}」` : '已解除当前岗位'
  if (tool === 'edit_resume_item') return '已修改这条简历条目'
  if (tool === 'edit_resume_header') return '已修改简历页头，存为新版本'
  if (tool === 'record_application') {
    const applicationId = typeof result.application_id === 'string' ? result.application_id : null
    const appHref = applicationId
      ? `/applications?id=${encodeURIComponent(applicationId)}`
      : '/applications'
    return jobId ? (
      <>
        已记录投递，<Link to={`/jobs/${jobId}`}>查看岗位</Link> ·{' '}
        <Link to={appHref}>在投递页查看</Link>
      </>
    ) : (
      <>
        已记录投递，<Link to={appHref}>在投递页查看</Link>
      </>
    )
  }
  if (tool === 'add_job_note') {
    return jobId ? (
      <>
        已记到岗位备注，<Link to={`/jobs/${jobId}`}>查看岗位</Link>
      </>
    ) : (
      '已记到岗位备注'
    )
  }
  if (tool === 'remember' || tool === 'forget') {
    if (typeof result.content === 'string') {
      return tool === 'remember' ? `已记住：${result.content}` : `已忘记：${result.content}`
    }
    const key = typeof result.key === 'string' ? result.key : ''
    const label = MEMORY_LABEL_FALLBACK[key]
    return tool === 'remember'
      ? label
        ? `已记住「${label}」`
        : '已记住这条偏好'
      : label
        ? `已忘掉「${label}」`
        : '已忘掉这项偏好'
  }
  if (tool === 'set_writing_preference') {
    const label = WRITING_FIELD_LABEL[String(result.field ?? '')] ?? '写作偏好'
    const value = typeof result.value === 'string' ? result.value : '默认'
    return `已更新写作偏好：${label}为「${value}」`
  }
  if (tool === 'use_facts_for_bullet') return '已改用事实原文，存为新版本'
  if (tool === 'reset_resume') return '已重置简历，存为新版本'
  if (tool === 'update_job_fields') {
    return jobId ? (
      <>
        已修改岗位字段，<Link to={`/jobs/${jobId}`}>查看岗位</Link>
      </>
    ) : (
      '已修改岗位字段'
    )
  }
  if (tool === 'delete_job') return '已删除岗位，不可撤销'
  if (tool === 'update_application') {
    const id = typeof result.application_id === 'string' ? result.application_id : null
    const href = id ? `/applications?id=${encodeURIComponent(id)}` : '/applications'
    return (
      <>
        已修改投递记录，<Link to={href}>在投递页查看</Link>
      </>
    )
  }
  if (tool === 'delete_application') return '已删除投递记录，不可撤销'
  if (tool === 'publish_facts') {
    const version = typeof result.version === 'number' ? `第 ${result.version} 版` : ''
    return (
      <>
        已发布事实库{version}，<Link to="/me?tab=facts">去「我的 → 经历」查看</Link>
      </>
    )
  }
  if (tool === 'ask_user') {
    if (result.decision === 'switch') return `已切换到新岗位「${jobId && title(jobId)}」`
    if (result.decision === 'keep') return '保持原来的当前岗位'
    if (result.decision === 'new' && typeof result.conversation_id === 'string') {
      return (
        <>
          已为新岗位新开对话，<Link to={`/conversations/${result.conversation_id}`}>去新对话</Link>
        </>
      )
    }
    return '已收到你的回答'
  }
  return `已执行「${toolLabel(tool)}」`
}

export type CardOutcome =
  | { state: 'saving' }
  | { state: 'decided'; action: AgentDecidedAction }
  | { state: 'past'; step: ToolResultStep | null }

function outcomeText(tool: string, outcome: CardOutcome, title: JobTitle): ReactNode {
  if (outcome.state === 'saving') return '已提交你的决定，正在执行…'
  if (outcome.state === 'past') {
    const step = outcome.step
    if (!step) return '这张卡已失效'
    if (step.decision === 'rejected') return '你拒绝了这项操作'
    if (typeof step.error === 'string') return `没有执行：${step.error}`
    return executedText(tool, step, title)
  }
  const { action } = outcome
  const result = action.result ?? {}
  switch (action.status) {
    case 'rejected':
      return '你拒绝了这项操作'
    case 'failed':
      return `没有执行：${typeof result.error === 'string' ? result.error : '执行时出错'}`
    case 'undone':
      return action.tool === 'remember' ||
        action.tool === 'forget' ||
        action.tool === 'set_writing_preference'
        ? '已撤销（下一轮起生效）'
        : '已撤销'
    case 'confirmed':
      return '已确认，正在执行…'
    default:
      return executedText(action.tool, result, title)
  }
}

export function CardResult(props: {
  tool: string
  outcome: CardOutcome
  title: JobTitle
  onUndo?: () => void
  undoing?: boolean
}): ReactElement {
  const { outcome } = props
  const busy =
    outcome.state === 'saving' ||
    (outcome.state === 'decided' && outcome.action.status === 'confirmed')
  const undoable = outcome.state === 'decided' && canUndo(outcome.action) && props.onUndo
  return (
    <div className="card-result">
      {busy ? (
        <LoadingOutlined />
      ) : (
        <CheckOutlined className="card-result-icon" aria-label={toolLabel(props.tool)} />
      )}
      <Typography.Text type="secondary">
        {outcomeText(props.tool, outcome, props.title)}
      </Typography.Text>
      {undoable && (
        <Button
          type="link"
          size="small"
          className="card-result-undo"
          loading={props.undoing}
          onClick={props.onUndo}
        >
          撤销
        </Button>
      )}
    </div>
  )
}
