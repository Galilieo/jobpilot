// 共用的投递改阶段提交 hook：封装更新请求、缓存刷新、409 冲突提示与错误提示。
import { useMutation } from '@tanstack/react-query'
import { App } from 'antd'
import { applications } from '../../api/endpoints'
import { ApiError } from '../../api/http'
import type { ApplicationRecord, ApplicationStage } from '../../api/types'

export interface UpdateStageVariables {
  record: Pick<ApplicationRecord, 'application_id' | 'revision'>
  stage: ApplicationStage
  occurredAt: string
}

interface UseUpdateApplicationStageOptions {
  refresh: () => Promise<void>
  onBeforeRefresh?: (variables: UpdateStageVariables) => void
  onSuccess?: (variables: UpdateStageVariables) => void
  onConflict?: (variables: UpdateStageVariables) => void
  onSettled?: (variables: UpdateStageVariables) => void
}

export function useUpdateApplicationStage({
  refresh,
  onBeforeRefresh,
  onSuccess,
  onConflict,
  onSettled,
}: UseUpdateApplicationStageOptions) {
  const { message } = App.useApp()

  return useMutation<ApplicationRecord, Error, UpdateStageVariables>({
    mutationFn: ({ record, stage, occurredAt }) =>
      applications.update(record.application_id, {
        expected_revision: record.revision,
        stage,
        occurred_at: occurredAt,
      }),
    onSuccess: async (_data, variables) => {
      onBeforeRefresh?.(variables)
      await refresh()
      onSuccess?.(variables)
    },
    onError: async (error, variables) => {
      if (error instanceof ApiError && error.status === 409) {
        onConflict?.(variables)
        await refresh()
        void message.warning('投递记录刚被别处改过，已重新读取')
        return
      }
      void message.error(error.message)
    },
    onSettled: (_data, _error, variables) => {
      onSettled?.(variables)
    },
  })
}
