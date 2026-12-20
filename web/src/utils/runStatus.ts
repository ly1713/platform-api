/** Shared Chinese labels for crawl/sync run statuses (Crawl + FollowedCreators). */
export type RunStatusTag = 'success' | 'danger' | 'warning' | 'info'

const RUN_STATUS: Record<string, { text: string; type: RunStatusTag }> = {
  success: { text: '成功', type: 'success' },
  error: { text: '失败', type: 'danger' },
  skipped: { text: '已跳过', type: 'info' },
  running: { text: '进行中', type: 'warning' },
  pending: { text: '排队中', type: 'info' },
  queued: { text: '排队中', type: 'info' },
  cancelled: { text: '已取消', type: 'info' },
  canceled: { text: '已取消', type: 'info' },
}

export function runStatusText(status: string | null | undefined): string {
  if (!status) return '未知'
  return RUN_STATUS[status]?.text ?? `未知（${status}）`
}

export function runStatusType(status: string | null | undefined): RunStatusTag {
  return RUN_STATUS[status || '']?.type ?? 'info'
}
