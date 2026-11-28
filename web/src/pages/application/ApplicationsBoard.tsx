// 投递页看板视图：按投递阶段分列，列内按进入当前阶段日期倒序排列，支持跨列拖拽改阶段与跟手动画。
import { App } from 'antd'
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type KeyboardEvent,
  type PointerEvent as ReactPointerEvent,
  type ReactElement,
  type ReactNode,
} from 'react'
import type { ApplicationListItem, ApplicationStage } from '../../api/types'
import { MetaList } from '../../components/MetaList'
import { APPLICATION_STAGE } from '../../labels'
import { ApplicationChips } from './ApplicationChips'
import { StageChangePopover } from './StageChangePopover'
import { BOARD_STAGES, sortByStageChangedDesc, todayLocalDate } from './applicationStatus'
import { useBoardCardDrag } from './useBoardCardDrag'
import { useUpdateApplicationStage } from './useUpdateApplicationStage'

const SETTLE_ANIMATION_MS = 260

interface ApplicationsBoardProps {
  items: readonly ApplicationListItem[]
  showRejected: boolean
  attemptNumbers: Map<string, number>
  today: string
  onSelect: (applicationId: string) => void
  refresh: () => Promise<void>
}

export function ApplicationsBoard({
  items,
  showRejected,
  attemptNumbers,
  today,
  onSelect,
  refresh,
}: ApplicationsBoardProps): ReactElement {
  const { message } = App.useApp()
  const [pendingMoves, setPendingMoves] = useState<Partial<Record<string, ApplicationStage>>>({})
  const [justDroppedId, setJustDroppedId] = useState<string | null>(null)
  const dropTimerRef = useRef<number | null>(null)

  useEffect(() => {
    return () => {
      if (dropTimerRef.current !== null) {
        window.clearTimeout(dropTimerRef.current)
        dropTimerRef.current = null
      }
    }
  }, [])

  const disabledIds = useMemo(() => new Set(Object.keys(pendingMoves)), [pendingMoves])

  const effectiveItems = useMemo(() => {
    if (disabledIds.size === 0) return items
    return items.map((item) => {
      const pendingStage = pendingMoves[item.application_id]
      if (!pendingStage) return item
      return { ...item, stage: pendingStage, stage_changed_at: today }
    })
  }, [disabledIds.size, items, pendingMoves, today])

  const updateStage = useUpdateApplicationStage({
    refresh,
    onSuccess: ({ stage }) => {
      void message.success(`已改到「${APPLICATION_STAGE[stage]}」`)
    },
    onSettled: ({ record }) => {
      setPendingMoves((prev) => {
        if (!(record.application_id in prev)) return prev
        const next = { ...prev }
        delete next[record.application_id]
        return next
      })
    },
  })

  const handleDropStage = useCallback(
    (record: ApplicationListItem, targetStage: ApplicationStage) => {
      if (record.stage === targetStage || pendingMoves[record.application_id]) return
      setPendingMoves((prev) => ({ ...prev, [record.application_id]: targetStage }))
      setJustDroppedId(record.application_id)
      if (dropTimerRef.current !== null) {
        window.clearTimeout(dropTimerRef.current)
      }
      dropTimerRef.current = window.setTimeout(() => {
        dropTimerRef.current = null
        setJustDroppedId(null)
      }, SETTLE_ANIMATION_MS)
      updateStage.mutate({
        record,
        stage: targetStage,
        occurredAt: todayLocalDate(),
      })
    },
    [pendingMoves, updateStage],
  )

  const {
    boardRef,
    overlayRef,
    setColumnRef,
    drag,
    dropTargetStage,
    handleCardPointerDown,
    shouldSuppressClick,
  } = useBoardCardDrag({
    onDropStage: handleDropStage,
    disabledIds,
  })

  const columns = BOARD_STAGES.filter((stage) => showRejected || stage !== 'rejected')

  return (
    <>
      <div
        ref={boardRef}
        className="applications-board"
        style={{ '--board-cols': String(columns.length) } as CSSProperties}
      >
        {columns.map((stage) => {
          const columnItems = sortByStageChangedDesc(
            effectiveItems.filter((item) => item.stage === stage),
          )
          return (
            <BoardColumn
              key={stage}
              stage={stage}
              items={columnItems}
              attemptNumbers={attemptNumbers}
              today={today}
              isDropTarget={dropTargetStage === stage}
              dragSourceId={drag?.record.application_id ?? null}
              pendingIds={disabledIds}
              justDroppedId={justDroppedId}
              setColumnRef={setColumnRef}
              onCardPointerDown={handleCardPointerDown}
              shouldSuppressClick={shouldSuppressClick}
              onSelect={onSelect}
              refresh={refresh}
            />
          )
        })}
      </div>
      {drag && (
        <div
          ref={overlayRef}
          aria-hidden="true"
          className={
            drag.returning
              ? 'app-card app-card-drag-overlay is-returning'
              : 'app-card app-card-drag-overlay'
          }
          style={{
            left: drag.rect.left,
            top: drag.rect.top,
            width: drag.rect.width,
          }}
        >
          <ApplicationCardBody
            record={drag.record}
            attemptNumber={attemptNumbers.get(drag.record.application_id)}
            today={today}
            footerAction={<span className="app-card-overlay-action">改阶段 ▾</span>}
          />
        </div>
      )}
    </>
  )
}

function BoardColumn({
  stage,
  items,
  attemptNumbers,
  today,
  isDropTarget,
  dragSourceId,
  pendingIds,
  justDroppedId,
  setColumnRef,
  onCardPointerDown,
  shouldSuppressClick,
  onSelect,
  refresh,
}: {
  stage: ApplicationStage
  items: ApplicationListItem[]
  attemptNumbers: Map<string, number>
  today: string
  isDropTarget: boolean
  dragSourceId: string | null
  pendingIds: ReadonlySet<string>
  justDroppedId: string | null
  setColumnRef: (stage: ApplicationStage, el: HTMLElement | null) => void
  onCardPointerDown: (record: ApplicationListItem, event: ReactPointerEvent<HTMLDivElement>) => void
  shouldSuppressClick: () => boolean
  onSelect: (applicationId: string) => void
  refresh: () => Promise<void>
}): ReactElement {
  const columnClasses = [
    'app-column',
    stage === 'rejected' && 'is-rejected',
    isDropTarget && 'is-drop-target',
  ]
    .filter(Boolean)
    .join(' ')

  return (
    <section
      ref={(el) => setColumnRef(stage, el)}
      data-board-stage={stage}
      className={columnClasses}
      aria-label={`${APPLICATION_STAGE[stage]}列`}
    >
      <div className="app-column-head">
        <span className={`app-stage-dot is-${stage}`} aria-hidden="true" />
        <span className="app-column-title">{APPLICATION_STAGE[stage]}</span>
        <span className="app-column-count tabular-num">{items.length}</span>
      </div>
      {items.length === 0 && !isDropTarget ? (
        <div className="app-column-empty">
          {stage === 'applied' ? '在岗位详情点「记录投递」，或在对话里说「我投了」。' : '暂时没有'}
        </div>
      ) : (
        <div className="app-column-cards">
          {isDropTarget && (
            <div className="app-column-drop-hint">松手移到「{APPLICATION_STAGE[stage]}」</div>
          )}
          {items.map((record) => (
            <ApplicationCard
              key={record.application_id}
              record={record}
              attemptNumber={attemptNumbers.get(record.application_id)}
              today={today}
              isDragSource={dragSourceId === record.application_id}
              isMoving={pendingIds.has(record.application_id)}
              isJustDropped={justDroppedId === record.application_id}
              onPointerDown={onCardPointerDown}
              shouldSuppressClick={shouldSuppressClick}
              onSelect={onSelect}
              refresh={refresh}
            />
          ))}
        </div>
      )}
    </section>
  )
}

function ApplicationCardBody({
  record,
  attemptNumber,
  today,
  footerAction,
}: {
  record: ApplicationListItem
  attemptNumber?: number
  today: string
  footerAction: ReactNode
}): ReactElement {
  const companyParts = [record.job_snapshot_json.company, record.job_snapshot_json.location].filter(
    (part): part is string => Boolean(part),
  )
  const metaItems = [
    `投递 ${record.applied_at.slice(5)}`,
    record.channel,
    record.resume_version != null ? `第 ${record.resume_version} 版简历` : null,
  ].filter((part): part is string => Boolean(part))

  return (
    <>
      <div className="app-card-title">{record.job_snapshot_json.title ?? '未命名岗位'}</div>
      {companyParts.length > 0 && (
        <div className="app-card-company">{companyParts.join(' · ')}</div>
      )}
      <MetaList className="app-card-meta tabular-num" items={metaItems} />
      <div className="app-card-foot">
        <ApplicationChips
          record={record}
          attemptNumber={attemptNumber}
          today={today}
          showFallbackDays
        />
        <span className="app-card-spacer" />
        {footerAction}
      </div>
    </>
  )
}

function ApplicationCard({
  record,
  attemptNumber,
  today,
  isDragSource,
  isMoving,
  isJustDropped,
  onPointerDown,
  shouldSuppressClick,
  onSelect,
  refresh,
}: {
  record: ApplicationListItem
  attemptNumber?: number
  today: string
  isDragSource: boolean
  isMoving: boolean
  isJustDropped: boolean
  onPointerDown: (record: ApplicationListItem, event: ReactPointerEvent<HTMLDivElement>) => void
  shouldSuppressClick: () => boolean
  onSelect: (applicationId: string) => void
  refresh: () => Promise<void>
}): ReactElement {
  function handleKeyDown(event: KeyboardEvent<HTMLDivElement>): void {
    if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault()
      onSelect(record.application_id)
    }
  }

  const cardClasses = [
    'app-card',
    !isMoving && 'is-draggable',
    isDragSource && 'is-drag-source',
    isMoving && 'is-moving',
    isJustDropped && 'is-just-dropped',
  ]
    .filter(Boolean)
    .join(' ')

  return (
    <div
      role="button"
      tabIndex={0}
      aria-busy={isMoving || undefined}
      className={cardClasses}
      onPointerDown={(event) => onPointerDown(record, event)}
      onClick={() => {
        if (shouldSuppressClick()) return
        onSelect(record.application_id)
      }}
      onKeyDown={handleKeyDown}
    >
      <ApplicationCardBody
        record={record}
        attemptNumber={attemptNumber}
        today={today}
        footerAction={<StageChangePopover record={record} refresh={refresh} />}
      />
    </div>
  )
}
