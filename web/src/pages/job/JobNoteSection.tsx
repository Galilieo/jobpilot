// 岗位备注：只属于「我和这个岗位」，手动填写或经 Agent 确认卡追加；不参与解析和匹配。
import { EditOutlined } from '@ant-design/icons'
import { Button, Input, Space, Typography } from 'antd'
import { useState, type ReactElement } from 'react'
import './jobNote.css'

// 与后端 JOB_NOTE_MAX_CHARS 一致。
const JOB_NOTE_MAX_CHARS = 2000

export function JobNoteSection({
  note,
  saving,
  onSave,
}: {
  note: string | null
  saving: boolean
  onSave: (next: string) => Promise<unknown>
}): ReactElement {
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState('')

  function startEdit(): void {
    setDraft(note ?? '')
    setEditing(true)
  }

  async function commit(): Promise<void> {
    const next = draft.trim()
    if (next === (note ?? '')) {
      setEditing(false)
      return
    }
    try {
      await onSave(next)
      setEditing(false)
    } catch {
      // 保留输入，错误提示由外层统一弹出
    }
  }

  return (
    <section className="job-note">
      <div className="job-note-header">
        <Typography.Title level={5}>我的备注</Typography.Title>
        {!editing && (
          <Button
            type="text"
            size="small"
            icon={<EditOutlined />}
            aria-label="编辑备注"
            onClick={startEdit}
          />
        )}
      </div>
      {editing ? (
        <Space orientation="vertical" size={8} className="full-width">
          <Input.TextArea
            aria-label="岗位备注"
            autoSize={{ minRows: 3, maxRows: 10 }}
            maxLength={JOB_NOTE_MAX_CHARS}
            value={draft}
            disabled={saving}
            placeholder="例如：外包驻场，这家不考虑；面试约在周三"
            onChange={(event) => setDraft(event.target.value)}
            onKeyDown={(event) => event.key === 'Escape' && setEditing(false)}
          />
          <Space>
            <Button
              type="primary"
              size="small"
              loading={saving}
              aria-label="保存备注"
              onClick={() => void commit()}
            >
              保存
            </Button>
            <Button size="small" disabled={saving} onClick={() => setEditing(false)}>
              取消
            </Button>
          </Space>
        </Space>
      ) : note ? (
        <Typography.Paragraph className="job-note-text">{note}</Typography.Paragraph>
      ) : (
        <Typography.Text type="secondary">还没有备注</Typography.Text>
      )}
    </section>
  )
}
