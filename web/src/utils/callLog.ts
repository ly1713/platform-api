/**
 * 把「调用日志」的一行翻成人话：谁在什么时候做了什么、结果怎样、花了多久。
 *
 * 为什么需要这一层：
 * 日志表存的是给机器看的 —— `tool="search_assets"`、
 * `params_summary="platform=douyin kw=露营 cat=None sort=latest"`、`status="ok"`、
 * `duration_ms=137`、`key_id=3`。原样铺在页面上，普通人看到的是英文标识、Python 的
 * `None`、和分不清是哪个 Key 的数字编号。
 *
 * 这里只做**展示层翻译**，不改也不丢原始值：页面行里给中文动作名和一句话参数，
 * 展开详情仍能看到 tool、原始参数、Key 编号、毫秒数。动作中文名由后端
 * `/api/ai/call-logs` 的 `action` / `action_summary` 给出（单一来源在
 * `app/core/call_log_catalog.py`），前端不另写一份工具名表。
 */

import { platformLabel } from '../brand/platforms'

/** 日志里参数键 → 中文标签。键来自 app/api/skills.py 等处写日志时的格式串。 */
const KEY_LABELS: Record<string, string> = {
  platform: '平台',
  kw: '关键词',
  q: '搜索词',
  cat: '分类',
  sort: '排序',
  n: '数量',
  asset: '素材',
  asset_id: '素材',
  job: '任务',
  task: '采集任务',
  sub: '订阅源',
  id: '账号',
  account: '账号',
  action: '动作',
  limit: '条数',
  status: '状态',
  type: '类型',
  agent: '执行方',
  fc: '关注博主',
  keys: '修改项',
  key: '开关',
  enabled: '启用',
  content: '内容',
  author: '博主',
  fmt: '格式',
}

/** 值是编号的键：显示成「素材 #12」，不是「素材：12」。 */
const ID_KEYS = new Set(['asset', 'asset_id', 'job', 'task', 'sub', 'id', 'account', 'fc', 'content', 'author'])

const SORT_LABELS: Record<string, string> = {
  latest: '最新入库',
  published_at: '发布时间',
  synced_at: '同步时间',
  like_count: '点赞数',
  popular: '最热',
}

const ACTION_LABELS: Record<string, string> = {
  download: '下载',
  transcribe: '转录',
  analyze: 'AI 分析',
  understand: '视频理解',
  breakdown: '爆款拆解',
}

/** 订阅来源 / 任务类型共用一张表：取值不冲突，分两张只是重复。 */
const TYPE_LABELS: Record<string, string> = {
  favorite: '收藏夹',
  watch_later: '稍后再看',
  collection: '合集',
  creator: '关注博主',
  like: '点赞',
  download: '下载',
  transcribe: '转录',
  analyze: 'AI 分析',
  sync: '同步订阅',
  crawl: '采集',
  breakdown: '爆款拆解',
  understand: '视频理解',
  process: '素材加工',
  refresh_metrics: '刷新数据',
}

const FILTER_STATUS_LABELS: Record<string, string> = {
  pending: '等待中',
  running: '进行中',
  ok: '成功',
  done: '成功',
  success: '成功',
  failed: '失败',
  error: '失败',
  skipped: '已跳过',
}

const SWITCH_LABELS: Record<string, string> = {
  account: '总开关',
  favorite: '收藏夹',
  watch_later: '稍后再看',
  creator: '关注博主',
}

const FORMAT_LABELS: Record<string, string> = {
  markdown: 'Markdown',
  json: 'JSON',
}

/** 原始值里这些等于「没填」：后端用 Python f-string 拼接，缺失值会写成 None。 */
function isBlank(value: string): boolean {
  const v = value.trim().replace(/^['"]|['"]$/g, '')
  return !v || v === 'None' || v === 'null' || v === 'undefined'
}

/** 把 `['limit', 'enabled']` 拆成 `['limit', 'enabled']`；解析不了返回 null。 */
function parseList(value: string): string[] | null {
  const v = value.trim()
  if (!v.startsWith('[') || !v.endsWith(']')) return null
  const inner = v.slice(1, -1).trim()
  if (!inner) return []
  return inner
    .split(',')
    .map((s) => s.trim().replace(/^['"]|['"]$/g, ''))
    .filter(Boolean)
}

/** 平台 slug 转中文名；不是已知平台就原样返回（可能是用户关键词）。 */
function translatePlatform(value: string): string {
  return platformLabel(value)
}

function translateValue(key: string, value: string): string {
  switch (key) {
    case 'platform':
      return translatePlatform(value)
    case 'sort':
      return SORT_LABELS[value] ?? value
    case 'action':
      return ACTION_LABELS[value] ?? value
    case 'type':
      return TYPE_LABELS[value] ?? value
    case 'status':
      return FILTER_STATUS_LABELS[value] ?? value
    case 'key':
      return SWITCH_LABELS[value] ?? value
    case 'enabled':
      if (/^(true|1)$/i.test(value)) return '开'
      if (/^(false|0)$/i.test(value)) return '关'
      return value
    case 'fmt':
      return FORMAT_LABELS[value.toLowerCase()] ?? value
    case 'keys': {
      const list = parseList(value)
      if (list === null) return value
      if (!list.length) return '无'
      return list.map((k) => KEY_LABELS[k] ?? k).join('、')
    }
    default:
      return value
  }
}

/** 按「已知的 `key=`」切分参数串：值里带空格（比如搜索词）不会被切开。 */
const SPLIT_RE = new RegExp(`\\s+(?=${Object.keys(KEY_LABELS).join('|')}=)`)

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const URL_RE = /^https?:\/\//i
const KV_RE = /^([a-z_]+)=(.*)$/s

function shortenUrl(url: string): string {
  const bare = url.replace(/^https?:\/\//i, '').replace(/\/$/, '')
  return bare.length > 44 ? `${bare.slice(0, 44)}…` : bare
}

/** 解析单独一个片段（不含 `key=` 前缀）的意思；认不出就原样返回。 */
function explainBare(token: string): string {
  if (token === 'invalid') return '参数无效'
  if (URL_RE.test(token)) return `链接：${shortenUrl(token)}`
  if (UUID_RE.test(token)) return `会话：${token.slice(0, 8)}`
  // 「平台:关键词」——create_crawl_task / search_platform 的日志就是这么拼的。
  const colon = /^([a-z_]+):(.+)$/s.exec(token)
  if (colon && platformLabel(colon[1]) !== colon[1]) {
    return `平台：${platformLabel(colon[1])} · 关键词：${colon[2]}`
  }
  // 只写了一个平台 slug（扫码登录、更新 Cookie 的日志）。
  if (/^[a-z_]+$/.test(token) && platformLabel(token) !== token) {
    return `平台：${platformLabel(token)}`
  }
  return token
}

/**
 * 把一行日志的原始参数串翻成中文短语，各段用「·」连起来。
 * 全部是空值 / 没填时返回空字符串，由页面决定是否隐藏这一行。
 */
export function humanizeParams(raw: string | null | undefined): string {
  const text = (raw ?? '').trim()
  if (!text) return ''
  const parts: string[] = []
  for (const token of text.split(SPLIT_RE).map((s) => s.trim()).filter(Boolean)) {
    const kv = KV_RE.exec(token)
    if (!kv) {
      parts.push(explainBare(token))
      continue
    }
    const key = kv[1]
    const value = kv[2].trim()
    const label = KEY_LABELS[key]
    if (!label) {
      parts.push(token)
      continue
    }
    if (isBlank(value)) continue
    if (ID_KEYS.has(key)) {
      parts.push(/^\d+$/.test(value) ? `${label} #${value}` : `${label}：${value}`)
      continue
    }
    parts.push(`${label}：${translateValue(key, value)}`)
  }
  return parts.join(' · ')
}

/** 「谁在调」：Key 名 → 已删除的 Key 编号 → 管理员网页会话。 */
export function keyLabel(row: {
  key_id?: number | null
  key_name?: string | null
}): string {
  if (row.key_name) return row.key_name
  if (row.key_id != null) return `已删除的 Key #${row.key_id}`
  return '管理员网页会话'
}

/** 「做了什么」：后端给的中文短名；没给（旧数据）就退回原始标识。 */
export function actionLabel(row: { tool: string; action?: string | null }): string {
  return row.action || row.tool
}

const STATUS_META: Record<string, { label: string; cls: 'ok' | 'warn' | 'bad' }> = {
  ok: { label: '成功', cls: 'ok' },
  error: { label: '失败', cls: 'bad' },
  denied: { label: '被拒绝', cls: 'warn' },
}

export function statusLabel(status: string): string {
  return STATUS_META[status]?.label ?? status
}

export function statusClass(status: string): 'ok' | 'warn' | 'bad' {
  return STATUS_META[status]?.cls ?? 'warn'
}

/** 展开详情里对「失败 / 被拒绝」的一句解释：日志本身不存错误原文。 */
export function statusNote(status: string): string {
  if (status === 'denied') {
    return '被拒绝：通常是因为 Key 没有对应权限、素材已被别的智能体认领，或认领 / 次数对不上。日志只记录结果，不记拒绝原因。'
  }
  if (status === 'error') {
    return '失败：这次调用没有完成。日志只记录成败与耗时，不含错误原文；需要排查时请对照同一时间的服务端日志。'
  }
  return ''
}

/** 耗时：毫秒 → 人话（不到 1 毫秒 / 137 毫秒 / 1.5 秒 / 1 分 5 秒）。 */
export function formatDuration(ms: number | null | undefined): string {
  if (ms == null || !Number.isFinite(ms)) return '—'
  const v = Math.max(0, Math.round(ms))
  if (v < 1) return '不到 1 毫秒'
  if (v < 1000) return `${v} 毫秒`
  if (v < 60_000) {
    const s = v / 1000
    return `${(s < 10 ? s.toFixed(1) : Math.round(s))} 秒`
  }
  const m = Math.floor(v / 60_000)
  const s = Math.round((v % 60_000) / 1000)
  return s ? `${m} 分 ${s} 秒` : `${m} 分钟`
}
