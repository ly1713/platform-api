/**
 * Run with: node_modules/.bin/esbuild src/utils/alerts.test.ts --bundle \
 *           --platform=node --format=esm --outfile=/tmp/alerts.test.mjs && node /tmp/alerts.test.mjs
 *
 * 用例里的分组分布来自生产库实测（2026-12-07，NAS `alert` 表 78 条活跃告警）：
 *   job_failed / understand_video 65、job_stale / understand_video 6、
 *   job_stale / transcribe 5、job_failed / transcribe 2。
 * 分组逻辑写错时，这里会先炸。
 */
import { groupAlerts, groupHeadline, alertTypeText } from './alerts'
import type { QueueAlert } from '../api.generated'

function alert(patch: Partial<QueueAlert>): QueueAlert {
  return {
    id: 1,
    kind: 'job_failed',
    severity: 'error',
    status: 'active',
    title: 'x 任务失败',
    message: 'boom',
    job_id: 1,
    job_type: 'download',
    occurrences: 1,
    first_seen_at: '2026-12-07T10:00:00',
    last_seen_at: '2026-12-07T10:00:00',
    ...patch,
  }
}

function eq(actual: unknown, expected: unknown, label: string) {
  const a = JSON.stringify(actual)
  const b = JSON.stringify(expected)
  if (a !== b) throw new Error(`${label}: got ${a}, expected ${b}`)
}

// ---- 生产实测的 78 条：必须压成 4 组 ----
const prod: QueueAlert[] = []
for (let i = 0; i < 65; i++) {
  prod.push(alert({ id: 100 + i, kind: 'job_failed', job_type: 'understand_video', job_id: 2000 + i }))
}
for (let i = 0; i < 6; i++) {
  prod.push(alert({ id: 200 + i, kind: 'job_stale', job_type: 'understand_video', job_id: 2100 + i }))
}
for (let i = 0; i < 5; i++) {
  prod.push(alert({ id: 300 + i, kind: 'job_stale', job_type: 'transcribe', job_id: 2200 + i }))
}
for (let i = 0; i < 2; i++) {
  prod.push(alert({ id: 400 + i, kind: 'job_failed', job_type: 'transcribe', job_id: 2300 + i }))
}

const groups = groupAlerts(prod)
eq(groups.length, 4, '78 条压成 4 组')
eq(
  groups.map((g) => [g.kind, g.job_type, g.total]),
  [
    ['job_failed', 'understand_video', 65],
    ['job_stale', 'understand_video', 6],
    ['job_stale', 'transcribe', 5],
    ['job_failed', 'transcribe', 2],
  ],
  '组内条数与原顺序',
)
// 原样渲染是 78 张卡；分组后是 4 行，这才是列表能被看见的原因。
eq(groups.reduce((n, g) => n + g.total, 0), 78, '总数不丢')

// ---- 排序：没确认过的组排前面 ----
const mixed = [
  alert({ id: 1, kind: 'job_failed', job_type: 'transcribe', status: 'acknowledged', last_seen_at: '2026-12-07T23:00:00' }),
  alert({ id: 2, kind: 'job_stale', job_type: 'transcribe', status: 'active', last_seen_at: '2026-12-07T09:00:00' }),
]
const sorted = groupAlerts(mixed)
eq(sorted[0].job_type, 'transcribe', 'pending 多的组在前')
eq(sorted[0].kind, 'job_stale', '又新又没确认的一组排第一')
eq(sorted[0].pending, 1, 'pending 计数')
eq(sorted[1].pending, 0, '已确认组 pending 为 0')

// ---- occurrences 要按组求和，这才是「发生了多少次」 ----
const occ = groupAlerts([
  alert({ id: 1, occurrences: 31, status: 'active' }),
  alert({ id: 2, occurrences: 53, status: 'active' }),
])
eq(occ[0].occurrences, 84, '组内次数求和')

// ---- 代表说明取最新那条，而不是第一条入库的 ----
const latest = groupAlerts([
  alert({ id: 1, message: '旧报错', last_seen_at: '2026-12-07T08:00:00' }),
  alert({ id: 2, message: '新报错', last_seen_at: '2026-12-07T20:00:00' }),
])
eq(latest[0].message, '新报错', '说明取最新一条')
eq(latest[0].lastSeen, '2026-12-07T20:00:00', 'lastSeen 取最大值')

// ---- 组内任何一条是 error，整组按 error 展示 ----
const sev = groupAlerts([
  alert({ id: 1, severity: 'warning', kind: 'job_stale', job_type: 'transcribe' }),
  alert({ id: 2, severity: 'error', kind: 'job_stale', job_type: 'transcribe' }),
])
eq(sev[0].severity, 'error', 'error 不被 warning 覆盖')

// ---- jobIds 有上限：一组 65 条不能把 65 个 id 都塞进明细 ----
eq(groupAlerts(prod)[0].jobIds.length, 20, 'jobIds 截到 20 个')
eq(groupAlerts(prod)[0].total, 65, '截断只影响 id 列表，不影响计数')

// ---- job_id 去重：同一条告警换了 job_id 复用 dedup_key 时不能自我重复 ----
const dup = groupAlerts([
  alert({ id: 1, job_id: 4 }),
  alert({ id: 2, job_id: 6 }),
  alert({ id: 3, job_id: 4 }),
  alert({ id: 4, job_id: 6 }),
])
eq(dup[0].jobIds, [4, 6], 'jobIds 去重（界面不该出现 #4·#6·#4·#6）')
eq(dup[0].jobCount, 2, 'jobCount 是去重后的任务数，不是告警条数')
eq(dup[0].total, 4, '去重只影响任务列表，不影响告警条数')

// ---- 空输入 ----
eq(groupAlerts([]), [], '空列表')

// ---- 文案 ----
eq(groupHeadline(groups[0]), '视频理解失败', '失败组标题')
eq(groupHeadline(groups[1]), '视频理解反复卡死', '卡死组标题')
eq(alertTypeText('transcribe'), '语音转文字', '类型中文名')
eq(alertTypeText('unknown_type'), 'unknown_type', '未知类型原样返回')

console.log('alerts OK (20 cases)')
