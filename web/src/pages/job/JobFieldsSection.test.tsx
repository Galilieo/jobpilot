import { screen } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import type { BasicFields } from '../../api/types'
import { renderWithProviders } from '../../test/render'
import { JobFieldsSection } from './JobFieldsSection'

const fields: BasicFields = {
  company: '百度',
  title: '广告算法工程师实习生',
  location: '上海市',
  salary: null,
  onsite_days_per_week: null,
  internship_duration: null,
  education: null,
  graduation_window: null,
  application_deadline: null,
  posted_date: '2026-02-09',
  job_url: null,
}

it('发布日期单独成字段显示，不和截止日期混在一起', () => {
  renderWithProviders(
    <JobFieldsSection fields={fields} overriddenFields={[]} saving={false} onSave={vi.fn()} />,
  )
  const label = screen.getByText('发布日期')
  expect(label.closest('.job-field-cell')).toHaveTextContent('2026-02-09')
  expect(screen.getByText('截止日期').closest('.job-field-cell')).toHaveTextContent('未填写')
})
