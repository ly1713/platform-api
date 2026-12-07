/**
 * 把一堆运行告警压成「按组」的几行。
 *
 * 为什么需要这一层：告警是按**单个任务**入库的（`dedup_key` 是
 * `job-stale:<job_id>`），一个反复卡死的 job_type 会产生几十条。生产上实测
 * 78 条活跃告警其实只有 4 组（失败·视频理解 65 / 卡死·视频理解 6 /
 * 卡死·语音转文字 5 / 失败·语音转文字 2）。原样一条一张卡片渲染，处理队列页
 * 的筛选按钮和任务列表被顶到 7600px 之外，整页变成了报错页。
 *
 * 分组键是 `kind + job_type`：同一类任务、同一种故障，对用户来说是**一件事**，
 * 该给一个动作，而不是几十个。
 */
import type { QueueAlert } from '../api.generated'

/** 同一组告警：同类任务 + 同种故障。 */
export interface AlertGroup {
  /** 用作 key 与定位：不会和单个告警的 id 冲突。 */
  key: string
  kind: string
  job_type: string
  /** error 优先：一组里有任何一条是 error，整组就按 error 展示。 */
  severity: string
  /** 组内**仍然需要处理**的条数（active + acknowledged）。 */
  total: number
  /** 其中还没人确认过的条数。 */
  pending: number
  /** 组内 occurrences 之和：这才是「这件事发生了多少次」。 */
  occurrences: number
  /** 最近一次发生的时间（组内最大值）。 */
  lastSeen: string | null
  /** 组内最新那条的标题与说明，代表这一组在说什么。 */
  title: string
  message: string
  /** 组内涉及的不同任务数（job_id 去重后的总数）。 */
  jobCount: number
  /** 组内涉及的 job id，最多留 20 个，用于明细列表。 */
  jobIds: number[]
  /** 组内最早出现的时间。 */
  firstSeen: string | null
}

/** `transcribe` → 「语音转文字」。和 Pipeline.vue 里的 TYPE_TEXT 保持同源。 */
const TYPE_TEXT: Record<string, string> = {
  download: '下载素材',
  transcribe: '语音转文字',
  analyze: 'AI 分析',
  understand_video: '视频理解',
  sync: '同步收藏',
  crawl: '关键词采集',
  fetch_comments: '抓取评论',
  breakdown: '爆款拆解',
}

const KIND_TEXT: Record<string, string> = {
  job_stale: '卡死',
  job_failed: '失败',
}

export function alertTypeText(v: string): string {
  return TYPE_TEXT[v] || v
}

export function alertKindText(v: string): string {
  return KIND_TEXT[v] || v
}

function ts(v: string | null | undefined): number {
  if (!v) return 0
  const t = Date.parse(v)
  return Number.isFinite(t) ? t : 0
}

/**
 * 按 `kind + job_type` 分组。
 *
 * 排序规则：没确认过的组排前面，然后按最近发生时间倒序。这样最该处理的事
 * 永远在第一条，而不是按告警 id 的入库顺序。
 */
export function groupAlerts(alerts: QueueAlert[]): AlertGroup[] {
  const byKey = new Map<string, AlertGroup>()

  for (const a of alerts) {
    const kind = a.kind || ''
    const jobType = a.job_type || ''
    const key = `${kind}::${jobType}`
    const pendingInc = a.status === 'active' ? 1 : 0
    const seen = ts(a.last_seen_at)
    const first = ts(a.first_seen_at)
    const existing = byKey.get(key)

    if (!existing) {
      byKey.set(key, {
        key,
        kind,
        job_type: jobType,
        severity: a.severity === 'error' ? 'error' : 'warning',
        total: 1,
        pending: pendingInc,
        occurrences: Number(a.occurrences || 0),
        lastSeen: a.last_seen_at ?? null,
        firstSeen: a.first_seen_at ?? null,
        title: a.title || '',
        message: a.message || '',
        jobCount: a.job_id === null || a.job_id === undefined ? 0 : 1,
        jobIds: a.job_id === null || a.job_id === undefined ? [] : [a.job_id],
      })
      continue
    }

    existing.total += 1
    existing.pending += pendingInc
    existing.occurrences += Number(a.occurrences || 0)
    if (a.severity === 'error') existing.severity = 'error'
    // 「代表说明」取最新那条：老告警的报错可能早就无关了。
    if (seen >= ts(existing.lastSeen)) {
      existing.lastSeen = a.last_seen_at ?? existing.lastSeen
      existing.title = a.title || existing.title
      existing.message = a.message || existing.message
    }
    if (first && (!existing.firstSeen || first < ts(existing.firstSeen))) {
      existing.firstSeen = a.first_seen_at ?? existing.firstSeen
    }
    // job_id 要去重：同一条告警换了 job_id 复用 dedup_key 时（迁移脚本、手工
    // 造数都会这样），列表里会出现「#4·#6·#8·#4·#6」这种自我重复。
    if (a.job_id !== null && a.job_id !== undefined && !existing.jobIds.includes(a.job_id)) {
      existing.jobCount += 1
      if (existing.jobIds.length < 20) existing.jobIds.push(a.job_id)
    }
  }

  return [...byKey.values()].sort((a, b) => {
    if (a.pending !== b.pending) return b.pending - a.pending
    return ts(b.lastSeen) - ts(a.lastSeen)
  })
}

/** 一组告警用一句话说清楚：这类任务出了什么事、有多少条在等处理。 */
export function groupHeadline(g: AlertGroup): string {
  const what = alertTypeText(g.job_type)
  const how = alertKindText(g.kind)
  if (g.kind === 'job_stale') return `${what}反复卡死`
  if (g.kind === 'job_failed') return `${what}失败`
  return `${what} ${how}`
}

/** 点一次动作能消掉多少条：组级按钮上写的数字。 */
export function groupActionHint(g: AlertGroup): string {
  return g.total > 1 ? `${g.total} 条` : '1 条'
}
