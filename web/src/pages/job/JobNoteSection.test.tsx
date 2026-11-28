import { screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import { renderWithProviders } from '../../test/render'
import { JobNoteSection } from './JobNoteSection'

describe('岗位备注', () => {
  it('显示 Agent 记下的备注，可编辑后保存', async () => {
    const user = userEvent.setup()
    const onSave = vi.fn(async () => undefined)
    renderWithProviders(
      <JobNoteSection note={'HR 姓王\n这家不考虑外包'} saving={false} onSave={onSave} />,
    )

    expect(screen.getByText(/HR 姓王/)).toHaveTextContent('HR 姓王 这家不考虑外包')
    await user.click(screen.getByRole('button', { name: '编辑备注' }))
    const box = screen.getByRole('textbox', { name: '岗位备注' })
    await user.clear(box)
    await user.type(box, '已放弃')
    await user.click(screen.getByRole('button', { name: '保存备注' }))
    expect(onSave).toHaveBeenCalledWith('已放弃')
  })

  it('没有备注时提示还没有备注', () => {
    renderWithProviders(<JobNoteSection note={null} saving={false} onSave={vi.fn()} />)
    expect(screen.getByText('还没有备注')).toBeInTheDocument()
  })

  it('清空保存时传空字符串', async () => {
    const user = userEvent.setup()
    const onSave = vi.fn(async () => undefined)
    renderWithProviders(<JobNoteSection note="旧备注" saving={false} onSave={onSave} />)
    await user.click(screen.getByRole('button', { name: '编辑备注' }))
    await user.clear(screen.getByRole('textbox', { name: '岗位备注' }))
    await user.click(screen.getByRole('button', { name: '保存备注' }))
    expect(onSave).toHaveBeenCalledWith('')
  })
})
