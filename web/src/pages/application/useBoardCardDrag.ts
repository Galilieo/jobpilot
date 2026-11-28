// 投递看板卡片指针拖拽控制：支持阈值判定、60fps 跟手悬浮层、跨列命中检测与取消回弹。
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
} from 'react'
import type { ApplicationListItem, ApplicationStage } from '../../api/types'

export const DRAG_THRESHOLD_PX = 6
export const RETURN_DURATION_MS = 180

export interface BoxRect {
  left: number
  top: number
  right: number
  bottom: number
  width: number
}

export interface ActiveCardDrag {
  record: ApplicationListItem
  rect: BoxRect
  returning: boolean
}

interface DragSession {
  record: ApplicationListItem
  rect: BoxRect
  startX: number
  startY: number
  activated: boolean
  dropStage: ApplicationStage | null
}

function pointInRect(x: number, y: number, rect: BoxRect): boolean {
  return x >= rect.left && x <= rect.right && y >= rect.top && y <= rect.bottom
}

/**
 * 根据指针位置找出落入的目标阶段列。
 * 桌面端各列横向并排时，拖到短列下方的看板空白区域仍按水平范围匹配该列；
 * 窄屏纵向堆叠时不做水平兜底，避免落到错误分组。
 */
export function findDropStage(
  point: { x: number; y: number },
  columns: ReadonlyArray<{ stage: ApplicationStage; rect: BoxRect }>,
  boardRect: BoxRect | null,
): ApplicationStage | null {
  for (const column of columns) {
    if (pointInRect(point.x, point.y, column.rect)) {
      return column.stage
    }
  }
  if (!boardRect || !pointInRect(point.x, point.y, boardRect)) {
    return null
  }
  const sideBySide =
    columns.length > 1 && Math.abs(columns[0].rect.left - columns[1].rect.left) > 10
  if (!sideBySide) {
    return null
  }
  for (const column of columns) {
    if (point.x >= column.rect.left && point.x <= column.rect.right) {
      return column.stage
    }
  }
  return null
}

interface UseBoardCardDragOptions {
  onDropStage: (record: ApplicationListItem, stage: ApplicationStage) => void
  disabledIds: ReadonlySet<string>
}

export function useBoardCardDrag({ onDropStage, disabledIds }: UseBoardCardDragOptions) {
  const [drag, setDrag] = useState<ActiveCardDrag | null>(null)
  const [dropTargetStage, setDropTargetStage] = useState<ApplicationStage | null>(null)

  const boardRef = useRef<HTMLDivElement | null>(null)
  const columnRefs = useRef<Map<ApplicationStage, HTMLElement>>(new Map())
  const overlayRef = useRef<HTMLDivElement | null>(null)
  const sessionRef = useRef<DragSession | null>(null)
  const deltaRef = useRef({ dx: 0, dy: 0 })
  const suppressClickRef = useRef(false)
  const returnTimerRef = useRef<number | null>(null)
  const onDropStageRef = useRef(onDropStage)
  const listenersRef = useRef<{
    move: (event: PointerEvent) => void
    up: (event: PointerEvent) => void
    cancel: (event: PointerEvent) => void
    keydown: (event: KeyboardEvent) => void
  } | null>(null)

  useEffect(() => {
    onDropStageRef.current = onDropStage
  }, [onDropStage])

  const cleanupListeners = useCallback(() => {
    const active = listenersRef.current
    if (active) {
      window.removeEventListener('pointermove', active.move)
      window.removeEventListener('pointerup', active.up)
      window.removeEventListener('pointercancel', active.cancel)
      window.removeEventListener('keydown', active.keydown)
      listenersRef.current = null
    }
    document.body.classList.remove('is-board-dragging')
  }, [])

  useEffect(() => {
    return () => {
      cleanupListeners()
      if (returnTimerRef.current !== null) {
        window.clearTimeout(returnTimerRef.current)
        returnTimerRef.current = null
      }
    }
  }, [cleanupListeners])

  useLayoutEffect(() => {
    const el = overlayRef.current
    if (!drag || !el) return
    const { dx, dy } = deltaRef.current
    const activeTransform = `translate3d(${dx}px, ${dy}px, 0) scale(1.02) rotate(1.2deg)`
    if (!drag.returning) {
      el.style.transform = activeTransform
      return
    }
    el.style.transform = activeTransform
    void el.offsetHeight
    el.style.transform = 'translate3d(0px, 0px, 0px) scale(1) rotate(0deg)'
  }, [drag])

  const setColumnRef = useCallback((stage: ApplicationStage, el: HTMLElement | null) => {
    if (el) columnRefs.current.set(stage, el)
    else columnRefs.current.delete(stage)
  }, [])

  const shouldSuppressClick = useCallback(() => suppressClickRef.current, [])

  const computeDropStage = useCallback(
    (x: number, y: number, sourceStage: ApplicationStage): ApplicationStage | null => {
      const boardRect = boardRef.current?.getBoundingClientRect() ?? null
      const columns: Array<{ stage: ApplicationStage; rect: BoxRect }> = []
      for (const [stage, el] of columnRefs.current.entries()) {
        columns.push({ stage, rect: el.getBoundingClientRect() })
      }
      const hit = findDropStage({ x, y }, columns, boardRect)
      return hit && hit !== sourceStage ? hit : null
    },
    [],
  )

  const startReturn = useCallback((session: DragSession) => {
    setDropTargetStage(null)
    setDrag({ record: session.record, rect: session.rect, returning: true })
    returnTimerRef.current = window.setTimeout(() => {
      returnTimerRef.current = null
      setDrag(null)
    }, RETURN_DURATION_MS)
  }, [])

  const handleCardPointerDown = useCallback(
    (record: ApplicationListItem, event: ReactPointerEvent<HTMLDivElement>) => {
      if (disabledIds.has(record.application_id)) return
      if (event.pointerType === 'touch') return
      if (typeof event.button === 'number' && event.button !== 0) return

      const target = event.target as HTMLElement | null
      if (target?.closest('button, a, input, select, textarea, .ant-popover')) return

      if (returnTimerRef.current !== null) {
        window.clearTimeout(returnTimerRef.current)
        returnTimerRef.current = null
        setDrag(null)
      }
      cleanupListeners()

      const domRect = event.currentTarget.getBoundingClientRect()
      const rect: BoxRect = {
        left: domRect.left,
        top: domRect.top,
        right: domRect.right,
        bottom: domRect.bottom,
        width: domRect.width,
      }
      deltaRef.current = { dx: 0, dy: 0 }
      sessionRef.current = {
        record,
        rect,
        startX: event.clientX,
        startY: event.clientY,
        activated: false,
        dropStage: null,
      }

      const handlePointerMove = (moveEvent: PointerEvent) => {
        const session = sessionRef.current
        if (!session) return
        const dx = moveEvent.clientX - session.startX
        const dy = moveEvent.clientY - session.startY
        if (!session.activated) {
          if (Math.hypot(dx, dy) < DRAG_THRESHOLD_PX) return
          session.activated = true
          deltaRef.current = { dx, dy }
          document.body.classList.add('is-board-dragging')
          setDrag({ record: session.record, rect: session.rect, returning: false })
        }
        deltaRef.current = { dx, dy }
        if (overlayRef.current) {
          overlayRef.current.style.transform = `translate3d(${dx}px, ${dy}px, 0) scale(1.02) rotate(1.2deg)`
        }
        const nextDrop = computeDropStage(
          moveEvent.clientX,
          moveEvent.clientY,
          session.record.stage,
        )
        if (nextDrop !== session.dropStage) {
          session.dropStage = nextDrop
          setDropTargetStage(nextDrop)
        }
      }

      const abortDrag = () => {
        const session = sessionRef.current
        if (!session) return
        sessionRef.current = null
        cleanupListeners()
        if (!session.activated) return
        suppressClickRef.current = true
        window.setTimeout(() => {
          suppressClickRef.current = false
        }, 0)
        startReturn(session)
      }

      const handlePointerUp = () => {
        const session = sessionRef.current
        if (!session) return
        sessionRef.current = null
        cleanupListeners()
        if (!session.activated) return
        suppressClickRef.current = true
        window.setTimeout(() => {
          suppressClickRef.current = false
        }, 0)
        if (session.dropStage && session.dropStage !== session.record.stage) {
          setDrag(null)
          setDropTargetStage(null)
          onDropStageRef.current(session.record, session.dropStage)
          return
        }
        startReturn(session)
      }

      const handleKeyDown = (keyEvent: KeyboardEvent) => {
        if (keyEvent.key === 'Escape') {
          abortDrag()
        }
      }

      listenersRef.current = {
        move: handlePointerMove,
        up: handlePointerUp,
        cancel: abortDrag,
        keydown: handleKeyDown,
      }
      window.addEventListener('pointermove', handlePointerMove)
      window.addEventListener('pointerup', handlePointerUp)
      window.addEventListener('pointercancel', abortDrag)
      window.addEventListener('keydown', handleKeyDown)
    },
    [cleanupListeners, computeDropStage, disabledIds, startReturn],
  )

  return {
    boardRef,
    overlayRef,
    setColumnRef,
    drag,
    dropTargetStage,
    handleCardPointerDown,
    shouldSuppressClick,
  }
}
