<template>
  <div class="ui-page">
    <div class="ui-head">
      <h1>处理队列</h1>
      <span class="sub">下载 · 转录 · 视频理解 · 采集 · 评论抓取 的后台任务</span>
      <div class="grow" />
      <button class="ui-btn" :disabled="loading" @click="load">刷新</button>
      <!-- 两个动作方向相反，必须一眼分清：
           「全部重试」是让这批判失败的任务再跑一遍，什么都不会消失；
           「清除失败」是承认这批判不跑了，把它们从队列里拿走。
           文字按钮比图标安全：这两个动作没法靠图标区分。 -->
      <template v-if="counts.error">
        <button class="ui-btn" @click="retryAll">全部重试（{{ counts.error }}）</button>
        <button class="ui-btn danger" @click="clearFailed">清除失败（{{ counts.error }}）</button>
      </template>
    </div>

    <!-- 状态概览：一眼看清队列健康状况 -->
    <div class="pq-summary">
      <button
        v-for="s in summaryCards" :key="s.k"
        class="pq-stat" :class="[s.tone, { on: filter === s.k }]"
        @click="setFilter(s.k)"
      >
        <span class="pq-stat-n">{{ s.n }}</span>
        <span class="pq-stat-l">{{ s.label }}</span>
      </button>
      <div class="pq-auto">
        <span class="ui-dot ok" />每 5 秒自动刷新
        <template v-if="lastLoaded"> · {{ lastLoaded }}</template>
      </div>
    </div>

    <div v-if="aiSchedule.enabled" class="pq-ai" :class="aiSchedule.is_open ? 'open' : 'closed'">
      <span class="ui-badge" :class="aiSchedule.is_open ? 'ok' : 'warn'">
        AI {{ aiSchedule.is_open ? '运行时段开放' : '运行时段已关闭' }}
      </span>
      <span v-if="!aiSchedule.is_open && aiSchedule.next_open_at" class="pq-ai-next">
        AI 任务暂缓，{{ aiSchedule.next_open_local || fmtAiTime(aiSchedule.next_open_at) }} 自动继续
      </span>
      <span v-else-if="!aiSchedule.is_open" class="pq-ai-next">AI 任务暂缓，等待下一个运行时段</span>
      <span v-else class="pq-ai-next">AI 速览、视频理解、爆款拆解会在此窗口内开始</span>
      <router-link class="pq-ai-link" to="/system">调整时段</router-link>
    </div>

    <section v-if="alerts.length" class="pq-alerts" aria-label="运行告警">
      <div v-for="alert in alerts" :key="alert.id" class="pq-alert" :class="alert.severity">
        <div class="pq-alert-main">
          <b>{{ alert.title }}</b>
          <span v-if="alert.occurrences > 1" class="pq-alert-count">×{{ alert.occurrences }}</span>
          <p>{{ alert.message }}</p>
          <span class="pq-alert-time">{{ fmtLogTime(alert.last_seen_at) }} · 任务 #{{ alert.job_id }}</span>
        </div>
        <div class="pq-alert-acts">
          <button v-if="alert.status === 'active'" class="ui-btn sm" @click="ackAlert(alert)">确认</button>
          <button class="ui-btn sm" @click="resolveAlert(alert)">关闭</button>
        </div>
      </div>
    </section>

    <section class="ui-panel" v-loading="loading">
      <!-- 筛选结果条：点上面的状态卡到底发生了什么，必须在这里说清楚。
           只靠卡片边框加粗看不出来（尤其当某个状态有几百条、列表又只显示前 100 条时，
           切换后画面几乎一样），所以把「正在看什么、有多少条」写成一行字。 -->
      <div v-if="filter" class="pq-filter-bar">
        <span class="pq-filter-what">
          正在看：<b>{{ filterLabel }}</b>
          <span class="pq-filter-sep">·</span>
          <span class="pq-filter-count">
            {{ jobs.length }} 条<template v-if="filterTotal > jobs.length"> / 共 {{ filterTotal }} 条（只显示最新的 {{ jobs.length }} 条）</template>
          </span>
        </span>
        <button class="ui-btn sm" @click="setFilter('')">显示全部</button>
      </div>

      <div v-if="!loading && !jobs.length" class="ui-empty">
        <div class="big">{{ filter ? `没有「${filterLabel}」的任务` : '队列是空的' }}</div>
        <p>{{ filter ? '换个筛选条件看看，或点「显示全部」。' : '发起采集、同步或加工后，任务会按顺序出现在这里。' }}</p>
      </div>

      <!-- 任务卡片：用人话说清「在加工什么、进行到哪、排了多久」 -->
      <ul v-else class="pq-list">
        <li v-for="(row, i) in jobs" :key="row.id" class="pq-item" :class="statusTone(row.status)">
          <!-- 左：序号 + 排队位置 -->
          <div class="pq-pos">
            <span class="pq-id">#{{ row.id }}</span>
            <span v-if="row.status === 'queued'" class="pq-rank">第 {{ i + 1 }} 位</span>
          </div>

          <!-- 中：在做什么 + 目标 + 时间线 -->
          <div class="pq-main">
            <div class="pq-title">
              <span class="pq-type">{{ typeText(row.job_type) }}</span>
              <span class="pq-target" :title="row.target_title || ''">
                {{ row.target_title || targetFallback(row) }}
              </span>
              <span class="ui-badge" :class="statusTone(row.status)">{{ statusText(row.status) }}</span>
            </div>

            <div class="pq-meta">
              <span class="pq-stage">
                <span class="pq-k">进度</span>{{ stageText(row) }}
              </span>
              <span><span class="pq-k">排队</span>{{ waited(row) }}</span>
              <span><span class="pq-k">用时</span>{{ elapsed(row) }}</span>
              <span><span class="pq-k">尝试</span>{{ row.attempts }}/{{ row.max_attempts }}</span>
              <span v-if="row.status === 'queued' && nextRun(row)">
                <span class="pq-k">计划</span>{{ nextRun(row) }}
              </span>
              <span v-if="row.ai_schedule_held" class="pq-held">
                等待 {{ row.ai_next_open_local || fmtAiTime(row.ai_next_open_at) || 'AI 时段' }}
              </span>
            </div>

            <!-- 失败原因：完整展示，不截断 -->
            <div v-if="row.error" class="pq-error">
              <span class="pq-err-k">失败原因</span>
              <p class="pq-err-v">{{ row.error }}</p>
            </div>
          </div>

          <!-- 右：操作 -->
          <div class="pq-acts">
            <button class="ui-btn sm" @click="toggleLogs(row)">{{ openLogs === row.id ? '收起日志' : '日志' }}</button>
            <button v-if="row.status === 'error'" class="ui-btn sm" @click="retry(row)">重试</button>
          </div>
          <div v-if="openLogs === row.id" class="pq-logs">
            <div v-if="logsLoading" class="pq-log-empty">读取日志…</div>
            <div v-else-if="!logs.length" class="pq-log-empty">这条任务还没有结构化日志</div>
            <ol v-else class="pq-log-list">
              <li v-for="log in logs" :key="log.id" class="pq-log" :class="log.level">
                <span class="pq-log-time">{{ fmtLogTime(log.created_at) }}</span>
                <span class="pq-log-level">{{ log.level }}</span>
                <span class="pq-log-msg">{{ log.message }}</span>
                <span v-if="log.actor" class="pq-log-actor">{{ log.actor }}</span>
              </li>
            </ol>
          </div>
        </li>
      </ul>
    </section>
  </div>
</template>

<script setup lang="ts">
import { ElMessage } from 'element-plus/es/components/message/index.mjs'
import { ElMessageBox } from 'element-plus/es/components/message-box/index.mjs'
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { apiCall } from '../api'
import { formatClock, formatMonthDayTime, parseUtc } from '../utils/time'
import type { QueueAlert, QueueAlertList, QueueJob } from '../api.generated'

const jobs = ref<QueueJob[]>([])
const loading = ref(false)
const filter = ref('')
const counts = ref({ queued: 0, running: 0, error: 0, done: 0, total: 0 })
const lastLoaded = ref('')
const aiSchedule = ref<any>({ enabled: false, is_open: true, next_open_at: null })
let timer: number | undefined
let refreshOnEvent: (() => void) | undefined
const openLogs = ref<number | null>(null)
const logs = ref<Array<{
  id: number
  level: string
  message: string
  actor: string
  created_at: string
}>>([])
const logsLoading = ref(false)
const alerts = ref<QueueAlert[]>([])

function alertToOut(row: QueueAlert): QueueAlert {
  return {
    id: row.id,
    title: row.title,
    message: row.message,
    severity: row.severity === 'error' ? 'error' : 'warning',
    status: row.status,
    occurrences: row.occurrences,
    job_id: row.job_id,
    last_seen_at: row.last_seen_at,
  }
}

async function loadAlerts() {
  const data = await apiCall('list_alerts_api_pipeline_alerts_get')
  alerts.value = (data.alerts || []).map(alertToOut)
}

async function ackAlert(row: QueueAlert) {
  await apiCall('acknowledge_alert_api_pipeline_alerts__alert_id__acknowledge_post', { alert_id: row.id })
  await loadAlerts()
}

async function resolveAlert(row: QueueAlert) {
  await apiCall('resolve_alert_api_pipeline_alerts__alert_id__resolve_post', { alert_id: row.id })
  await loadAlerts()
}

function fmtLogTime(value: string | null) {
  return formatClock(value)
}

async function toggleLogs(row: QueueJob) {
  if (openLogs.value === row.id) {
    openLogs.value = null
    logs.value = []
    return
  }
  openLogs.value = row.id
  await loadLogs(row.id)
}

async function loadLogs(jobId: number) {
  logsLoading.value = true
  try {
    const data = await apiCall('get_job_logs_api_pipeline_jobs__job_id__logs_get', { job_id: jobId })
    logs.value = data.logs || []
  } finally {
    logsLoading.value = false
  }
}

const summaryCards = computed(() => [
  { k: '', label: '全部', n: counts.value.total, tone: '' },
  { k: 'queued', label: '排队中', n: counts.value.queued, tone: 'warn' },
  { k: 'running', label: '执行中', n: counts.value.running, tone: 'run' },
  { k: 'error', label: '失败', n: counts.value.error, tone: 'bad' },
  { k: 'done', label: '已完成', n: counts.value.done, tone: 'ok' },
])

function setFilter(v: string) {
  // 再点一次当前卡片 = 取消筛选。以前点「排队中」再点一次毫无反应，
  // 想回到全部只能去点「全部」那张，容易被当成「按钮坏了」。
  filter.value = filter.value === v && v !== '' ? '' : v
  load()
}

/** 当前筛选的名字，用于结果条与空状态文案——不要只显示一个 `error` 之类的裸值。 */
const filterLabel = computed(() => {
  const card = summaryCards.value.find((s) => s.k === filter.value)
  return card?.label || filter.value
})

/** 该状态在全量里的条数（列表只取前 100 条，两者可能不等）。 */
const filterTotal = computed(() => {
  const card = summaryCards.value.find((s) => s.k === filter.value)
  return card?.n ?? 0
})

const TYPE_TEXT: Record<string, string> = {
  download: '下载素材', transcribe: '语音转文字', analyze: 'AI 分析', understand_video: '视频理解',
  sync: '同步收藏', crawl: '关键词采集', fetch_comments: '抓取评论', breakdown: '爆款拆解',
}
function typeText(v: string) { return TYPE_TEXT[v] || v }

const STATUS_TEXT: Record<string, string> = {
  queued: '排队中', running: '执行中', done: '已完成', error: '失败',
  // 只会在按状态显式筛选时出现（默认列表排除它）。叫「已清除」而不是「已删除」：
  // 记录还在库里，失败原因也还查得到。
  dismissed: '已清除',
}
function statusText(v: string) { return STATUS_TEXT[v] || v }
function statusTone(v: string) {
  return ({
    queued: 'warn', running: 'run', done: 'ok', error: 'bad', dismissed: '',
  } as Record<string, string>)[v] || ''
}

const PLATFORM_CN: Record<string, string> = {
  douyin: '抖音', bilibili: 'B站', kuaishou: '快手', zhihu: '知乎',
  xhs: '小红书', wechat_mp: '微信公众号',
}
function cnPlatform(v: string) { return PLATFORM_CN[v] || v || '' }

/** payload 里没有可读标题时的兜底文案：尽量说明「在加工什么」，而不是丢一个裸 id。 */
function targetFallback(row: QueueJob) {
  const p = row.payload || {}
  if (p.asset_id !== undefined) return `素材 #${p.asset_id}`
  if (p.content_id !== undefined) return `内容 #${p.content_id}`
  if (p.task_id !== undefined) return `采集任务 #${p.task_id}`
  if (p.subscription_id !== undefined) return `订阅 #${p.subscription_id}`
  // 采集/同步类任务通常没有具体素材，用类型 + 平台说明在做什么
  const hint = p.task_hint || p.subscription_hint || p.asset_hint || p.platform
  const plat = hint ? ` · ${cnPlatform(hint)}` : ''
  if (row.job_type === 'crawl') return `关键词采集${plat}`
  if (row.job_type === 'sync') return `同步收藏${plat}`
  if (row.job_type === 'download') return `下载队列${plat}`
  return typeText(row.job_type)
}

/** 进度：用状态 + payload 里的阶段信息解释，而不是只给一个词。 */
function stageText(row: QueueJob) {
  const p = row.payload || {}
  if (row.status === 'queued') {
    return row.ai_schedule_held ? '等待 AI 运行时段' : '等待 worker 领取'
  }
  if (row.status === 'running') return p.stage || '处理中…'
  if (row.status === 'done') return '已完成'
  return `失败（第 ${row.attempts} 次尝试）`
}

function parseTs(v: string | null | undefined) {
  if (!v) return null
  return parseUtc(v)?.getTime() ?? null
}
function human(ms: number | null) {
  if (ms === null || ms < 0) return '—'
  const s = Math.round(ms / 1000)
  if (s < 60) return `${s} 秒`
  const m = Math.floor(s / 60)
  if (m < 60) return `${m} 分 ${s % 60} 秒`
  const h = Math.floor(m / 60)
  if (h < 24) return `${h} 小时 ${m % 60} 分`
  return `${Math.floor(h / 24)} 天 ${h % 24} 小时`
}

/** 排队时长：创建 -> 开始（执行中/已完成）或 创建 -> 现在（仍在排队）。 */
function waited(row: QueueJob) {
  const created = parseTs(row.created_at)
  if (!created) return '—'
  const start = parseTs(row.locked_at)
    ?? (row.status === 'queued' ? Date.now() : (parseTs(row.updated_at) ?? Date.now()))
  return human(start - created)
}
/** 处理用时：优先 locked_at -> 现在/结束；没有 lock 记录时退化为 created -> updated。 */
function elapsed(row: QueueJob) {
  if (row.status === 'queued') return '—'
  const start = parseTs(row.locked_at) ?? parseTs(row.created_at)
  if (!start) return '—'
  const end = row.status === 'running' ? Date.now() : (parseTs(row.updated_at) ?? Date.now())
  if (!end) return '—'
  return human(end - start)
}
function nextRun(row: QueueJob) {
  const t = parseTs(row.run_after)
  if (!t || t <= Date.now() + 1000) return ''
  return formatClock(row.run_after, '')
}

function fmtAiTime(value: string | null) {
  return value ? formatMonthDayTime(value, '') : ''
}

async function load() {
  loading.value = true
  try {
    const q = filter.value ? `?status=${filter.value}` : ''
    // 列表按当前筛选取；计数始终基于全量，避免筛选后徽标互相矛盾
    const [listResp, countResp, scheduleResp, alertResp] = await Promise.all([
      apiCall('list_jobs_api_pipeline_jobs_get', filter.value ? { status: filter.value } : {}),
      apiCall('queue_summary_api_pipeline_summary_get'),
      apiCall('pipeline_ai_schedule_api_pipeline_ai_schedule_get'),
      apiCall('list_alerts_api_pipeline_alerts_get'),
    ])
    jobs.value = listResp
    if (openLogs.value !== null) await loadLogs(openLogs.value)
    aiSchedule.value = scheduleResp
    alerts.value = (alertResp.alerts || []).map(alertToOut)
    // Counts come from SQL aggregation, never from the first page of the list.
    const summary = countResp as Record<string, Record<string, number>>
    const sum = (status: string) => Object.values(summary).reduce((n, row) => n + Number(row[status] || 0), 0)
    const queued = sum('queued')
    const running = sum('running')
    counts.value = {
      queued,
      running,
      error: sum('error'),
      done: sum('done'),
      total: queued + running + sum('error') + sum('done'),
    }
    lastLoaded.value = new Date().toLocaleTimeString('zh-CN', { hour12: false })
  } finally {
    loading.value = false
  }
}

async function retry(row: QueueJob) {
  await apiCall('retry_job_api_pipeline_jobs__job_id__retry_post', { job_id: row.id })
  ElMessage.success('已重新排队')
  await load()
}

async function retryAll() {
  await apiCall('retry_all_failed_api_pipeline_jobs_retry_failed_post')
  ElMessage.success('已重试全部失败任务')
  await load()
}

/**
 * 清除失败任务。
 *
 * 这个动作和「全部重试」方向相反，而且不可逆，所以必须先**报数**再确认：
 * 只说「确定要清除吗」的弹窗，用户没法判断点下去会消失多少东西。数字从后端
 * 现算（预览接口），不用页面上的缓存计数——那个计数最多可能落后 5 秒。
 */
async function clearFailed() {
  let preview: { total: number; by_type: Record<string, number> } | null = null
  try {
    preview = await apiCall('preview_failed_cleanup_api_pipeline_jobs_failed_preview_get') as any
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '读取待清除任务失败')
    return
  }
  const total = Number(preview?.total || 0)
  if (!total) {
    ElMessage.info('现在没有失败的任务')
    await load()
    return
  }
  const detail = Object.entries(preview?.by_type || {})
    .sort((a, b) => b[1] - a[1])
    .map(([k, n]) => `${typeText(k)} ${n} 条`)
    .join('、')
  try {
    await ElMessageBox.confirm(
      `将清除 ${total} 条失败任务：${detail}。`
      + '清除后它们不再出现在队列里，也不会计入失败数；任务记录本身保留，失败原因仍可回查。'
      + '想让某一批重新跑，请改用「全部重试」，或到素材详情里对单条素材重新发起。',
      '确认清除失败任务',
      { type: 'warning', confirmButtonText: `清除 ${total} 条`, cancelButtonText: '取消' },
    )
  } catch {
    return // 用户取消
  }
  try {
    const res = await apiCall('cleanup_failed_jobs_api_pipeline_jobs_failed_cleanup_post') as any
    const parts = [`已清除 ${res?.dismissed ?? 0} 条失败任务`]
    // 连带收尾必须报出来：清掉任务却让素材一直显示「下载中」，就是掩耳盗铃。
    const settled = res?.settled || {}
    const settledText = [
      settled.sync_run ? `同步记录 ${settled.sync_run} 条` : '',
      settled.pipeline_step ? `加工步骤 ${settled.pipeline_step} 条` : '',
      settled.media_asset ? `素材状态 ${settled.media_asset} 条` : '',
      settled.alert ? `告警 ${settled.alert} 条` : '',
    ].filter(Boolean).join('、')
    if (settledText) parts.push(`同时收尾了${settledText}`)
    ElMessage.success(parts.join('；'))
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '清除失败任务失败')
  } finally {
    await load()
  }
}

onMounted(() => {
  load()
  timer = window.setInterval(load, 5000)
  refreshOnEvent = () => { if (!loading.value) load() }
  window.addEventListener('xsai:events-changed', refreshOnEvent)
})
onUnmounted(() => {
  if (timer) clearInterval(timer)
  if (refreshOnEvent) window.removeEventListener('xsai:events-changed', refreshOnEvent)
})
</script>

<style scoped>
/* 状态概览 */
.pq-summary { display: flex; gap: var(--sp-2); align-items: stretch; flex-wrap: wrap; }
.pq-stat {
  appearance: none; cursor: pointer; font-family: inherit; text-align: left;
  display: flex; flex-direction: column; gap: 2px; min-width: 92px;
  padding: 10px 14px;
  background: var(--surface); color: var(--ink);
  border: 1px solid var(--ink); box-shadow: var(--shadow-1);
  transition: transform .12s ease-out, box-shadow .12s ease-out;
}
.pq-stat:hover { transform: translate(-1px, -1px); }
/* 选中的那张卡必须一眼看出来。以前只把描边从 1px 变 2px、阴影加厚，
   在满屏都是粗黑边框的 Bauhaus 主题里等于没变——用户点了以为没反应。
   所以改成反色填充（墨底白字），这是主题里最强的对比，不依赖细线差别。 */
.pq-stat.on {
  background: var(--ink);
  color: var(--surface);
  border-width: 2px;
  box-shadow: var(--shadow-2);
  transform: translate(-1px, -1px);
}
.pq-stat.on::after {
  content: '▾';
  position: absolute;
  right: 6px;
  bottom: 2px;
  font-size: 10px;
  color: var(--accent);
}
.pq-stat { position: relative; }
.pq-stat-n { font-size: 24px; font-weight: 750; line-height: 1.1; font-variant-numeric: tabular-nums; }
.pq-stat-l { font-size: var(--fs-sm); color: var(--muted); }
.pq-stat.warn .pq-stat-n { color: var(--warn-strong, var(--warn)); }
.pq-stat.run .pq-stat-n { color: var(--accent-2); }
.pq-stat.bad .pq-stat-n { color: var(--danger); }
.pq-stat.ok .pq-stat-n { color: var(--ok); }
.pq-stat.on .pq-stat-l { color: var(--surface); }
/* 反色后原来的语义色（红/黄/绿）在墨底上会发黑，选中态统一提亮到浅色。 */
.pq-stat.on .pq-stat-n { color: var(--surface); }
.pq-stat.on.warn .pq-stat-n { color: var(--warn-soft, var(--surface)); }
.pq-stat.on.bad .pq-stat-n { color: color-mix(in oklab, var(--danger) 40%, var(--surface)); }
.pq-stat.on.ok .pq-stat-n { color: color-mix(in oklab, var(--ok) 40%, var(--surface)); }
.pq-stat.on.run .pq-stat-n { color: color-mix(in oklab, var(--accent-2) 35%, var(--surface)); }
.pq-filter-bar {
  display: flex; align-items: center; gap: 12px; flex-wrap: wrap;
  padding: 8px 12px; margin-bottom: 2px;
  border-left: 3px solid var(--accent);
  background: var(--surface-2);
  font-size: var(--fs-sm); color: var(--ink-2);
}
.pq-filter-what { min-width: 0; }
.pq-filter-what b { color: var(--ink); }
/* 标题和条数之间必须有可见分隔：两个 inline 元素贴在一起会渲染成「失败79 条」，
   把状态名和数字糊成一串，反而看不出到底筛了什么。 */
.pq-filter-sep { margin: 0 7px; color: var(--line); }
.pq-filter-count { color: var(--muted); font-variant-numeric: tabular-nums; }
.pq-filter-bar .ui-btn { margin-left: auto; }
.pq-auto { margin-left: auto; align-self: center; display: flex; align-items: center; gap: 7px; font-size: var(--fs-sm); color: var(--muted); }

/* AI 运行时段提示条 */
.pq-ai {
  display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
  padding: 9px 12px; border: 1px solid var(--line); background: var(--surface-2);
  font-size: var(--fs-sm); color: var(--ink-2);
}
/* open / closed 是同一个条的两种状态，必须都有落点；只写 closed 会让「开放」
   状态退回主题默认底色，看起来像"这条没生效"。 */
.pq-ai.open { border-color: color-mix(in oklab, var(--ok) 40%, var(--line)); background: var(--ok-soft); }
.pq-ai.closed { border-color: color-mix(in oklab, var(--warn) 45%, var(--line)); background: var(--warn-soft); }
.pq-ai-next { min-width: 0; }
.pq-ai-link { margin-left: auto; color: var(--accent-2); font-weight: 600; }
.pq-held {
  color: color-mix(in oklab, var(--warn) 70%, var(--ink));
  border: 1px dashed color-mix(in oklab, var(--warn) 45%, var(--line));
  padding: 0 6px;
}

.pq-alerts { display: flex; flex-direction: column; gap: 6px; }
.pq-alert { display: flex; gap: 12px; align-items: flex-start; border: 1px solid var(--danger); background: var(--danger-soft); padding: 9px 12px; }
.pq-alert.warning { border-color: var(--warn); background: var(--warn-soft); }
.pq-alert-main { min-width: 0; flex: 1; }
.pq-alert-main b { color: var(--ink); }
.pq-alert-main p { margin: 3px 0; color: var(--ink-2); font-size: var(--fs-sm); overflow-wrap: anywhere; }
.pq-alert-count { margin-left: 6px; font-size: var(--fs-xs); color: var(--danger); font-weight: 700; }
.pq-alert-time { font-size: var(--fs-xs); color: var(--muted); font-variant-numeric: tabular-nums; }
.pq-alert-acts { display: flex; gap: 6px; flex: none; }

/* 任务列表 */
.pq-list { list-style: none; margin: 0; padding: 0; }
.pq-item {
  display: grid; grid-template-columns: 84px 1fr auto; gap: 14px;
  padding: 12px var(--sp-4);
  border-bottom: 1px solid var(--line-soft);
}
.pq-logs { grid-column: 2 / -1; border-top: 1px dashed var(--line-soft); margin-top: 8px; padding-top: 8px; }
.pq-log-empty { color: var(--muted); font-size: var(--fs-sm); }
.pq-log-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 5px; }
.pq-log { display: grid; grid-template-columns: 72px 48px minmax(0, 1fr) auto; gap: 8px; font-size: var(--fs-sm); }
.pq-log-time, .pq-log-level, .pq-log-actor { color: var(--muted); font-variant-numeric: tabular-nums; }
.pq-log.error .pq-log-level, .pq-log.error .pq-log-msg { color: var(--danger); }
.pq-log-msg { min-width: 0; overflow-wrap: anywhere; }
.pq-item:last-child { border-bottom: 0; }
.pq-item.bad { background: color-mix(in oklab, var(--danger) 5%, var(--surface)); }
.pq-item.run { background: color-mix(in oklab, var(--accent-2) 4%, var(--surface)); }

.pq-pos { display: flex; flex-direction: column; gap: 3px; }
.pq-id { font-family: var(--font-mono); font-size: var(--fs-sm); color: var(--muted); }
.pq-rank { font-size: var(--fs-xs); color: var(--accent-2); font-weight: 650; }

.pq-main { min-width: 0; display: flex; flex-direction: column; gap: 6px; }
.pq-title { display: flex; align-items: center; gap: 8px; min-width: 0; }
.pq-type {
  flex: none; font-size: var(--fs-xs); font-weight: 700; padding: 1px 7px;
  border: 1px solid var(--ink); background: var(--surface-2); color: var(--ink);
}
.pq-target {
  font-weight: 600; font-size: var(--fs-md); color: var(--ink);
  min-width: 0; word-break: break-word;
}

.pq-meta { display: flex; flex-wrap: wrap; gap: 4px 16px; font-size: var(--fs-sm); color: var(--ink-2); }
.pq-k { color: var(--muted); margin-right: 5px; }
.pq-stage { color: var(--ink); }

/* 失败原因：换行完整显示，不截断 */
.pq-error { display: flex; gap: 8px; align-items: flex-start; margin-top: 2px; }
.pq-err-k { flex: none; font-size: var(--fs-xs); color: var(--danger); font-weight: 650; padding-top: 1px; }
.pq-err-v {
  margin: 0; color: var(--danger); font-size: var(--fs-sm); line-height: 1.5;
  white-space: pre-wrap; word-break: break-word;
}
/* 错误信息完整展示，不做任何截断（用户要求：详细信息必须展示完全） */

.pq-acts { display: flex; align-items: center; }
.pq-acts { gap: 6px; flex-wrap: wrap; }

@media (max-width: 860px) {
  .pq-item { grid-template-columns: 1fr; }
  .pq-pos { flex-direction: row; gap: 10px; }
  .pq-alert { flex-wrap: wrap; }
}
</style>
