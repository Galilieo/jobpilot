import { describe, expect, it } from 'vitest'
import { findDropStage, type BoxRect } from './useBoardCardDrag'

function box(left: number, top: number, width: number, height: number): BoxRect {
  return { left, top, right: left + width, bottom: top + height, width }
}

describe('findDropStage 看板列命中检测', () => {
  const desktopColumns = [
    { stage: 'applied' as const, rect: box(0, 100, 220, 320) },
    { stage: 'written_test' as const, rect: box(232, 100, 220, 120) },
    { stage: 'interviewing' as const, rect: box(464, 100, 220, 120) },
    { stage: 'offer' as const, rect: box(696, 100, 220, 120) },
  ]
  const desktopBoard = box(0, 100, 916, 320)

  it('指针直接落在某列矩形内时返回对应阶段', () => {
    expect(findDropStage({ x: 300, y: 150 }, desktopColumns, desktopBoard)).toBe('written_test')
  })

  it('桌面端各列横向并排时，拖到短空列下方的看板空白区域仍匹配该列', () => {
    expect(findDropStage({ x: 300, y: 360 }, desktopColumns, desktopBoard)).toBe('written_test')
  })

  it('窄屏各列纵向堆叠时，不误用水平范围兜底', () => {
    const mobileColumns = [
      { stage: 'applied' as const, rect: box(0, 100, 340, 200) },
      { stage: 'written_test' as const, rect: box(0, 312, 340, 100) },
    ]
    const mobileBoard = box(0, 100, 340, 400)
    expect(findDropStage({ x: 120, y: 305 }, mobileColumns, mobileBoard)).toBeNull()
  })

  it('指针在看板区域外时返回 null', () => {
    expect(findDropStage({ x: 300, y: 460 }, desktopColumns, desktopBoard)).toBeNull()
    expect(findDropStage({ x: 300, y: 150 }, [], desktopBoard)).toBeNull()
  })
})
