/** 博主蒸馏（视频轨 / 文章轨）共用的小工具与标签。 */
import { apiErrorMessage } from '../api'

export type DistillTag = 'success' | 'danger' | 'warning' | 'info'

const DISTILL_STATUS: Record<string, { text: string; type: DistillTag }> = {
  waiting: { text: '等待补料', type: 'warning' },
  queued: { text: '排队中', type: 'info' },
  running: { text: '进行中', type: 'warning' },
  done: { text: '已完成', type: 'success' },
  error: { text: '失败', type: 'danger' },
  cancelled: { text: '已取消', type: 'info' },
}

export function distillStatusText(status: string | null | undefined): string {
  if (!status) return '未知'
  return DISTILL_STATUS[status]?.text ?? `未知（${status}）`
}

export function distillStatusType(status: string | null | undefined): DistillTag {
  return DISTILL_STATUS[status || '']?.type ?? 'info'
}

export function isDistillActive(status: string | null | undefined): boolean {
  return status === 'waiting' || status === 'queued' || status === 'running'
}

export interface DistillErrorInfo {
  code: string
  message: string
  runId: number | null
  status: number | null
}

/** 从 API 错误里拆出后端结构化 detail（{code, message, run_id?}）。 */
export function parseDistillError(error: unknown, fallback = '操作失败'): DistillErrorInfo {
  const anyErr = error as { status?: number; detail?: unknown; code?: string }
  const status = typeof anyErr?.status === 'number' ? anyErr.status : null
  const detail = anyErr?.detail
  if (detail && typeof detail === 'object') {
    const d = detail as Record<string, unknown>
    return {
      code: typeof d.code === 'string' ? d.code : (typeof anyErr?.code === 'string' ? anyErr.code : ''),
      message:
        typeof d.message === 'string' && d.message ? d.message : apiErrorMessage(error, fallback),
      runId: typeof d.run_id === 'number' ? d.run_id : null,
      status,
    }
  }
  return {
    code: typeof anyErr?.code === 'string' ? anyErr.code : '',
    message: apiErrorMessage(error, fallback),
    runId: null,
    status,
  }
}

export const WORK_TYPE_LABELS: Record<string, string> = {
  text_analysis: '文字分析',
  video_understanding: '视频理解',
  cover_classify: '封面分类',
  prefilter: '预筛',
  embedding: '向量嵌入',
  reranking: '重排',
}

export function workTypeLabel(key: string): string {
  return WORK_TYPE_LABELS[key] || key
}

export interface DistillStage {
  key: string
  label: string
}

export const ARTICLE_STAGES: DistillStage[] = [
  { key: 'card', label: '文章卡片' },
  { key: 'cluster', label: '栏目划分' },
  { key: 'pillar', label: '栏目方法论' },
  { key: 'global', label: '全局方法论' },
  { key: 'repair', label: '校验修复' },
  { key: 'finalize', label: '完成' },
]

export const VIDEO_STAGES: DistillStage[] = [
  { key: 'supplement', label: '补料' },
  { key: 'craft', label: '视频工艺拆解' },
  { key: 'cluster', label: '栏目划分' },
  { key: 'pillar', label: '栏目方法论' },
  { key: 'global', label: '全局方法论' },
  { key: 'repair', label: '校验修复' },
  { key: 'finalize', label: '完成' },
]

/** 按 run 实际走过的阶段裁剪：没补料就不显示补料，没触发修复就不显示修复。 */
export function stagesForRun(
  track: string,
  stage: string | null | undefined,
  status: string | null | undefined,
  repairUsed: boolean,
): DistillStage[] {
  const base = track === 'article' ? ARTICLE_STAGES : VIDEO_STAGES
  return base.filter((step) => {
    if (step.key === 'supplement') return stage === 'supplement' || status === 'waiting'
    if (step.key === 'repair') return stage === 'repair' || repairUsed
    return true
  })
}

function pad2(n: number): string {
  return String(n).padStart(2, '0')
}

/** 证据时间点：12.4 秒 → 0:12.4；整秒 → 0:12。 */
export function formatSeconds(value: unknown): string {
  const total = Number(value)
  if (!Number.isFinite(total) || total < 0) return ''
  const m = Math.floor(total / 60)
  const s = total - m * 60
  if (Math.abs(s - Math.round(s)) < 1e-6) return `${m}:${pad2(Math.round(s))}`
  return `${m}:${s.toFixed(1).padStart(4, '0')}`
}

/** 作品时长（秒）→ 3 秒 / 1:05。 */
export function formatDuration(value: unknown): string {
  const total = Number(value)
  if (!Number.isFinite(total) || total <= 0) return ''
  if (total < 60) {
    const rounded = Math.abs(total - Math.round(total)) < 0.05 ? Math.round(total) : Number(total.toFixed(1))
    return `${rounded} 秒`
  }
  return formatSeconds(total)
}

export interface DistillEvidence {
  work_id?: number
  shot_ids?: string[]
  times?: number[]
  quote?: string
  char_start?: number
  char_end?: number
}

export interface DistillWorkMeta {
  title?: string
  asset_id?: number | null
  status?: string
  error?: string
  duration_sec?: number
  chars?: number
}
