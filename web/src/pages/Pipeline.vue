<template>
  <div class="ui-page">
    <div class="ui-head">
      <h1>处理队列</h1>
      <span class="sub">下载 · 转录 · 视频理解 · 采集 · 评论抓取 的后台任务</span>
      <div class="grow" />
      <button class="ui-btn" :disabled="loading" @click="load()">刷新</button>
      <!-- 两个动作方向相反，必须一眼分清：
           「全部重试」是让这批判失败的任务再跑一遍，什么都不会消失；
           「清除失败」是承认这批判不跑了，把它们从队列里拿走。
           文字按钮比图标安全：这两个动作没法靠图标区分。 -->
      <template v-if="counts.error">
        <button class="ui-btn" :disabled="retryAllBusy || clearing" :aria-busy="retryAllBusy" @click="retryAll">
          {{ retryAllBusy ? '重试中…' : `全部重试（${counts.error}）` }}
        </button>
        <button class="ui-btn danger" :disabled="clearing || retryAllBusy" :aria-busy="clearing" @click="clearFailed">
          {{ clearing ? '清除中…' : `清除失败（${counts.error}）` }}
        </button>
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

    <!-- 自动加工总开关。
         这两个开关过去埋在「系统设置 → 视频理解」里，夹在热度阈值、权重、分位
         中间。用户问「为什么我的视频没有字幕」时，答案就在那儿，但没人找得到。
         它们决定的是「新素材进不进来加工」，属于每天都要看的状态，所以放在队列页
         顶部——这里本来就是用户查「为什么没跑」的第一站。
         改这里之后设置页只留一个指路牌，一份配置只有一个写入点。 -->
    <section class="pq-auto-proc">
      <div class="pq-auto-proc-title">
        <span class="pq-auto-proc-eyebrow">自动加工</span>
        <span class="pq-auto-proc-sub">视频下载完成后自动处理新素材</span>
      </div>
      <div class="grow" />
      <label class="pq-auto-proc-field">
        <span>转录</span>
        <button
          class="ui-switch sm"
          :class="{ on: autoProc.auto_transcribe }"
          role="switch"
          :aria-checked="autoProc.auto_transcribe"
          :aria-label="`自动转录：${autoProc.auto_transcribe ? '关闭' : '开启'}`"
          :disabled="autoProcBusy"
          @click="toggleAutoProc('auto_transcribe')"
        >
          <i />
        </button>
        <span class="pq-auto-proc-state">{{ autoProc.auto_transcribe ? '开' : '关' }}</span>
      </label>
      <label class="pq-auto-proc-field">
        <span>速览</span>
        <button
          class="ui-switch sm"
          :class="{ on: autoProc.auto_analyze }"
          role="switch"
          :aria-checked="autoProc.auto_analyze"
          :aria-label="`自动生成速览：${autoProc.auto_analyze ? '关闭' : '开启'}`"
          :disabled="autoProcBusy"
          @click="toggleAutoProc('auto_analyze')"
        >
          <i />
        </button>
        <span class="pq-auto-proc-state">{{ autoProc.auto_analyze ? '开' : '关' }}</span>
      </label>
      <router-link class="pq-auto-proc-link" to="/followed-creators">按来源单独设</router-link>
    </section>
    <!-- 两个前提被违反时各说一句。它们正是「开关明明开着却没结果」的两个真实原因：
         ① 速览读的是转录文本，转录关掉时系统仍会补跑转录（速览依赖它）；
         ② 没配文字分析模型时速览步骤会被标成「已跳过」，不报错、不出东西。 -->
    <p v-if="autoProc.auto_analyze && !autoProc.auto_transcribe" class="pq-auto-proc-note">
      速览读的是转录文本，所以转录会照常跑；关掉转录只能省下速览这一步。
    </p>
    <p v-if="autoProc.auto_analyze && !textAnalysisReady" class="pq-auto-proc-note warn">
      速览会跳过：还没配文字分析模型。
      <router-link to="/models">去模型接入分配 →</router-link>
    </p>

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

    <!-- 运行告警：**一行摘要**放在队列上方。
         以前这一块一条告警一张卡片，生产上 78 条活跃告警渲染出 7324px，把筛选
         结果条顶到 y=7601 —— 用户点任何筛选，屏幕上看到的还是告警，整页变成了
         报错页。
         现在 78 条先按「任务类型 + 故障种类」压成几组，整块收起时只有一行
         （39px），既不占地方，也不至于看不见；点开才展开，展开后仍有高度上限。 -->
    <section v-if="alertGroups.length" class="pq-alerts">
      <details class="pq-alert-fold" :open="alertsOpen" @toggle="onAlertsToggle">
        <summary class="pq-alert-sum">
          <span class="pq-alert-sum-dot" :class="alertTone" />
          <b>{{ alertGroups.length }} 类运行告警</b>
          <span class="pq-alert-sum-count">{{ alertCount }} 条待处理</span>
          <span class="pq-alert-sum-hint">{{ alertSummaryHint }}</span>
        </summary>

        <div class="pq-alert-body">
          <!-- 组级批量操作：生产上 78 条告警只需 4 次组级关闭，不是 78 次点击。 -->
          <div class="pq-alert-bulk">
            <span class="pq-alert-bulk-hint">
              按类处理；同一类里几十条其实是同一件事。
            </span>
            <button v-if="pendingAlertCount" class="ui-btn sm" :disabled="alertBusy" @click="ackAllAlerts">
              全部确认（{{ pendingAlertCount }}）
            </button>
            <button class="ui-btn sm danger" :disabled="alertBusy" @click="resolveAllAlerts">
              全部关闭（{{ alertCount }}）
            </button>
          </div>

          <div v-for="g in alertGroups" :key="g.key" class="pq-alert-group" :class="g.severity">
            <div class="pq-alert-group-head">
              <div class="pq-alert-group-what">
                <b>{{ groupHeadline(g) }}</b>
                <span class="pq-alert-group-n">{{ g.total }} 条</span>
                <span v-if="g.occurrences > g.total" class="pq-alert-count">共发生 {{ g.occurrences }} 次</span>
                <span v-if="!g.pending" class="ui-badge">已确认</span>
              </div>
              <div class="pq-alert-acts">
                <button v-if="g.pending" class="ui-btn sm" :disabled="alertBusy" @click="ackGroup(g)">
                  确认这组
                </button>
                <button class="ui-btn sm" :disabled="alertBusy" @click="resolveGroup(g)">关闭这组</button>
              </div>
            </div>

            <p class="pq-alert-group-msg">{{ g.message }}</p>
            <div class="pq-alert-group-meta">
              <span>最近 {{ fmtLogTime(g.lastSeen) }}</span>
              <span v-if="g.firstSeen">最早 {{ fmtLogTime(g.firstSeen) }}</span>
              <span class="pq-alert-group-jobs">
                涉及任务
                <template v-for="(id, i) in g.jobIds" :key="id">
                  <span v-if="i" class="pq-alert-sep">·</span>#{{ id }}
                </template>
                <template v-if="g.jobCount > g.jobIds.length">…共 {{ g.jobCount }} 个</template>
              </span>
            </div>
          </div>
        </div>
      </details>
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
            <button
              v-if="row.status === 'error'"
              class="ui-btn sm"
              :disabled="retrying !== null"
              :aria-busy="retrying === row.id"
              @click="retry(row)"
            >{{ retrying === row.id ? '重试中…' : '重试' }}</button>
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
import { computed, onMounted, ref } from 'vue'
import { apiCall, apiErrorMessage } from '../api'
import { useAction } from '../composables/useAction'
import { useLiveInvalidation } from '../composables/useLiveInvalidation'
import { usePolling } from '../composables/usePolling'
import { formatClock, formatMonthDayTime, parseUtc } from '../utils/time'
import { groupAlerts, groupHeadline, type AlertGroup } from '../utils/alerts'
import type { QueueAlert, QueueAlertList, QueueJob } from '../api.generated'

const jobs = ref<QueueJob[]>([])
const loading = ref(false)
const filter = ref('')
const counts = ref({ queued: 0, running: 0, error: 0, done: 0, total: 0 })
const lastLoaded = ref('')
const aiSchedule = ref<any>({ enabled: false, is_open: true, next_open_at: null })
/** 自动转录 / 自动速览：全局默认，决定新素材下载完成后动不动。 */
const autoProc = ref({ auto_transcribe: true, auto_analyze: true })
const autoProcBusy = ref(false)
/** 文字分析槽位配没配可用模型：速览靠它，没配就会被标成「已跳过」。 */
const textAnalysisReady = ref(true)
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
/** 告警明细默认收起：78 条罗列出来会把整页变成报错页。 */
const alertsOpen = ref(false)
/** 组级操作进行中，防止连点发出重复请求。 */
const alertBusy = ref(false)

/** 78 条原始告警 → 4 组（按任务类型 + 故障种类）。 */
const alertGroups = computed(() => groupAlerts(alerts.value))
/** 需要处理的告警条数（已确认的还没关，仍然算）。 */
const alertCount = computed(() => alerts.value.length)
/** 其中还没人确认过的条数。 */
const pendingAlertCount = computed(() => alerts.value.filter((a) => a.status === 'active').length)
/** 摘要行的语义色：有任何一条 error 就用危险色，否则警告色。 */
const alertTone = computed(() => (alertGroups.value.some((g) => g.severity === 'error') ? 'bad' : 'warn'))
/** 收起时也要能看出「发生了什么」，所以摘要里带上最重那一句。 */
const alertSummaryHint = computed(() => {
  const first = alertGroups.value[0]
  if (!first) return ''
  const rest = alertGroups.value.length - 1
  return rest > 0 ? `${groupHeadline(first)} 最需处理，另有 ${rest} 类` : groupHeadline(first)
})

function onAlertsToggle(e: Event) {
  // 用户手动折叠/展开后，不要让 5 秒轮询把状态改回去。
  alertsOpen.value = (e.target as HTMLDetailsElement).open
}

/**
 * 只做归一化，**不丢字段**。
 *
 * 以前这里手抄了 8 个字段，把 `kind` / `job_type` / `first_seen_at` 漏掉了。
 * 漏掉的正是分组要用的三个：`groupAlerts` 会拿到一堆空字符串，78 条全挤进
 * 同一个 ""::"" 组，界面上「4 类告警」会变成「1 类」。所以这里保留后端原样的
 * 全部字段，只把 severity 收敛成 error / warning 两个值。
 */
function alertToOut(row: QueueAlert): QueueAlert {
  return { ...row, severity: row.severity === 'error' ? 'error' : 'warning' }
}

async function loadAlerts(silent = false) {
  try {
    const data = await apiCall('list_alerts_api_pipeline_alerts_get', {}, { silent: true })
    alerts.value = (data.alerts || []).map(alertToOut)
  } catch (e) {
    if (!silent) ElMessage.error(apiErrorMessage(e, '加载告警失败'))
  }
}

/**
 * 组级确认 / 关闭。
 *
 * 必须走**一个**请求：前端拿几十个 id 挨个 POST，慢不说，中途失败还会留下
 * 半组已确认、半组没确认的中间态，用户看到一个既不是「待处理」也不是
 * 「已处理」的列表。
 */
async function ackGroup(g: AlertGroup) {
  await bulkAlert('acknowledge_alert_group_api_pipeline_alerts_acknowledge_group_post', g)
}
async function resolveGroup(g: AlertGroup) {
  await bulkAlert('resolve_alert_group_api_pipeline_alerts_resolve_group_post', g)
}
async function ackAllAlerts() {
  await bulkAlert('acknowledge_alert_group_api_pipeline_alerts_acknowledge_group_post', null)
}
async function resolveAllAlerts() {
  await bulkAlert('resolve_alert_group_api_pipeline_alerts_resolve_group_post', null)
}

async function bulkAlert(
  op:
    | 'acknowledge_alert_group_api_pipeline_alerts_acknowledge_group_post'
    | 'resolve_alert_group_api_pipeline_alerts_resolve_group_post',
  g: AlertGroup | null,
) {
  if (alertBusy.value) return
  alertBusy.value = true
  try {
    const params: Record<string, string> = {}
    if (g) {
      // 组定位必须同时给 kind 和 job_type：只给 job_type 会把「失败」和
      // 「卡死」两类一起处理掉，用户以为只关了卡死那一组。
      if (g.kind) params.kind = g.kind
      if (g.job_type) params.job_type = g.job_type
    }
    const res = (await apiCall(op, params, { silent: true })) as { changed?: number }
    const n = Number(res?.changed || 0)
    ElMessage.success(n ? `已处理 ${n} 条告警` : '没有需要处理的告警')
    await loadAlerts(true)
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '处理告警失败'))
  } finally {
    alertBusy.value = false
  }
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

async function loadLogs(jobId: number, silent = false) {
  if (!silent) logsLoading.value = true
  try {
    const data = await apiCall('get_job_logs_api_pipeline_jobs__job_id__logs_get', {
      job_id: jobId,
    }, { silent: true })
    if (openLogs.value === jobId) logs.value = data.logs || []
  } catch (e) {
    if (!silent) ElMessage.error(apiErrorMessage(e, '读取任务日志失败'))
  } finally {
    if (!silent) logsLoading.value = false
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
  sync: '同步收藏', crawl: '关键词采集', fetch_comments: '抓取评论', refresh_metrics: '刷新数据',
  breakdown: '爆款拆解', probe_model: '检测模型', delete_asset: '删除素材', embed_assets: '建立语义索引',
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

// 自动加工开关只在进页面时读一次，不跟 5 秒轮询一起刷：
// 这是用户主动改的配置，不是会自己变的队列状态。轮询里再读一次只会让
// 用户刚点下开关的那一秒被服务端旧值盖回去。
async function loadAutoProc() {
  try {
    const [settings, assignments] = await Promise.all([
      apiCall('get_process_settings_api_api_system_process_settings_get', {}, { silent: true }),
      apiCall('list_assignments_api_model_access_assignments_get', {}, { silent: true }),
    ])
    autoProc.value = {
      auto_transcribe: Boolean((settings as any).auto_transcribe),
      auto_analyze: Boolean((settings as any).auto_analyze),
    }
    const text = (assignments.assignments || []).find((a) => a.work_type === 'text_analysis')
    // 「留空」是用户的选择，不算缺配——那一步本来就不打算跑，不该弹提示催他配模型。
    textAnalysisReady.value = Boolean(text?.configured) || Boolean(text?.left_empty)
  } catch {
    // 读不到就当作就绪：这是一条提示条，失败时不该再叠一条报错盖住队列本身。
  }
}

async function toggleAutoProc(key: 'auto_transcribe' | 'auto_analyze') {
  if (autoProcBusy.value) return
  const next = !autoProc.value[key]
  const label = key === 'auto_transcribe' ? '自动转录' : '自动速览'
  autoProcBusy.value = true
  // 先改本地：开关要立刻跟手，等一个来回再动会让人以为没点上。
  const prev = autoProc.value[key]
  autoProc.value[key] = next
  try {
    // PUT 是整批写入，所以只提交这一项。其余字段后端按「未知键忽略」处理，
    // 缺省的键不会被清空——它们保留自己的值，不会被这次切换顺手改掉。
    await apiCall('update_process_settings_api_api_system_process_settings_put', {}, {
      body: { [key]: next },
      silent: true,
    })
    ElMessage.success(`${label}已${next ? '开启' : '关闭'}`)
  } catch (e) {
    autoProc.value[key] = prev
    ElMessage.error(apiErrorMessage(e, '保存设置失败'))
  } finally {
    autoProcBusy.value = false
  }
}

async function load(silent = false) {
  if (!silent) loading.value = true
  try {
    // 列表按当前筛选取；计数始终基于全量，避免筛选后徽标互相矛盾
    const [listResp, countResp, scheduleResp, alertResp] = await Promise.all([
      apiCall('list_jobs_api_pipeline_jobs_get', filter.value ? { status: filter.value } : {}, { silent: true }),
      apiCall('queue_summary_api_pipeline_summary_get', {}, { silent: true }),
      apiCall('pipeline_ai_schedule_api_pipeline_ai_schedule_get', {}, { silent: true }),
      apiCall('list_alerts_api_pipeline_alerts_get', {}, { silent: true }),
    ])
    jobs.value = listResp
    if (openLogs.value !== null) await loadLogs(openLogs.value, true)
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
  } catch (e) {
    if (!silent) ElMessage.error(apiErrorMessage(e, '加载处理队列失败'))
  } finally {
    if (!silent) loading.value = false
  }
}

const retrying = ref<number | null>(null)

async function retry(row: QueueJob) {
  if (retrying.value !== null) return
  retrying.value = row.id
  try {
    await apiCall('retry_job_api_pipeline_jobs__job_id__retry_post', { job_id: row.id }, { silent: true })
    ElMessage.success('已重新排队')
    await load(true)
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '重试失败'))
  } finally {
    retrying.value = null
  }
}

const { run: retryAll, loading: retryAllBusy } = useAction(async () => {
  try {
    await apiCall('retry_all_failed_api_pipeline_jobs_retry_failed_post', {}, { silent: true })
    ElMessage.success('已重试全部失败任务')
    await load(true)
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '重试失败'))
  }
})

/**
 * 清除失败任务。
 *
 * 这个动作和「全部重试」方向相反，而且不可逆，所以必须先**报数**再确认：
 * 只说「确定要清除吗」的弹窗，用户没法判断点下去会消失多少东西。数字从后端
 * 现算（预览接口），不用页面上的缓存计数——那个计数最多可能落后 5 秒。
 */
const { run: clearFailed, loading: clearing } = useAction(async () => {
  let preview: { total: number; by_type: Record<string, number> } | null = null
  try {
    preview = await apiCall('preview_failed_cleanup_api_pipeline_jobs_failed_preview_get', {}, { silent: true }) as any
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '读取待清除任务失败'))
    return
  }
  const total = Number(preview?.total || 0)
  if (!total) {
    ElMessage.info('现在没有失败的任务')
    await load(true)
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
    const res = await apiCall('cleanup_failed_jobs_api_pipeline_jobs_failed_cleanup_post', {}, { silent: true }) as any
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
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '清除失败任务失败'))
  } finally {
    await load(true)
  }
})

onMounted(() => {
  void load()
  void loadAutoProc()
})

// 轮询静默：只更新数据，不切 loading、不弹错；首次/手动刷新才显示加载态。
usePolling(() => load(true), { interval: 5000, silent: true, immediate: false })

// 只对队列/告警相关事件做去抖刷新，避免每个事件都打 4 个接口。
useLiveInvalidation(['pipeline', 'job', 'alert'], () => {
  void load(true)
}, { debounceMs: 400 })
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

/* 自动加工常驻条。
   和下面那条「AI 运行时段」是同一族：都是「决定了这批活会不会动」的状态条。
   区别在于那条是只读提示（真配置在设置页），这条本身就是配置项，所以开关直接
   在条上，不用跳到别的页面去改。
   用 OK 底色而不是普通 --surface-2：两条相邻的状态条如果长得一样，用户会以为
   是同一条的两种状态。 */
.pq-auto-proc {
  display: flex; align-items: center; gap: 14px; flex-wrap: wrap;
  padding: 10px 14px;
  border: 1px solid color-mix(in oklab, var(--ok) 34%, var(--line));
  background: color-mix(in oklab, var(--ok) 5%, var(--surface));
  font-size: var(--fs-sm); color: var(--ink-2);
}
.pq-auto-proc-title { display: flex; flex-direction: column; gap: 1px; min-width: 0; }
.pq-auto-proc-eyebrow { font-weight: 700; font-size: var(--fs-md); color: var(--ink); }
.pq-auto-proc-sub { color: var(--muted); font-size: var(--fs-xs); }
.pq-auto-proc .grow { flex: 1; }
/* 一个开关 = 名字 + 轨道 + 状态字。只给轨道的话，用户得去数手柄在左还是右才能
   判断开关状态；Bauhaus 这套直角配色下左右位置本来就不明显。 */
.pq-auto-proc-field {
  display: inline-flex; align-items: center; gap: 7px;
  cursor: pointer; user-select: none;
}
.pq-auto-proc-field > span:first-child { color: var(--ink); font-weight: 600; }
.pq-auto-proc-state {
  min-width: 16px; color: var(--muted);
  font-variant-numeric: tabular-nums;
}
.pq-auto-proc-field:has(.ui-switch.on) .pq-auto-proc-state {
  color: var(--ok); font-weight: 700;
}
.pq-auto-proc .ui-switch[disabled] { opacity: .45; cursor: not-allowed; }
.pq-auto-proc-link {
  margin-left: 4px; color: var(--accent-2);
  font-size: var(--fs-sm); font-weight: 600;
  text-decoration: underline; text-underline-offset: 3px;
}
.pq-auto-proc-link:hover { color: var(--accent); }
/* 前提没满足时的说明。warn 只用左边一条细线，不上整块黄底——它是一条提示，
   不是「这里坏了」，整块高亮会和上面那张告警折叠条抢注意力。 */
.pq-auto-proc-note {
  margin: -6px 0 0;
  padding: 7px 14px;
  border: 1px solid var(--line-soft); border-top: 0;
  background: var(--surface);
  font-size: var(--fs-sm); color: var(--ink-2);
}
.pq-auto-proc-note.warn {
  border-color: color-mix(in oklab, var(--warn) 45%, var(--line-soft));
  background: var(--warn-soft);
}
.pq-auto-proc-note a { color: var(--accent-2); font-weight: 600; }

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

/* 运行告警：折叠成一行摘要，展开后按类分组。
   一条告警一张卡片的做法在生产上渲染出 7324px，把筛选条推到 7600px 之外，
   整页变成报错页。这里的结构是「一行摘要 → 点开 → 每类一行」。 */
.pq-alerts { margin-bottom: var(--sp-4); }
.pq-alert-fold { border: 1px solid var(--line); background: var(--surface); }
.pq-alert-sum {
  display: flex; align-items: center; gap: 9px; flex-wrap: wrap;
  padding: 9px 12px; cursor: pointer; list-style: none;
  font-size: var(--fs-sm); color: var(--ink-2);
}
/* 去掉浏览器默认三角，自己画一个：默认三角在不同浏览器大小不一致，
   和这套直角排版放一起很跳。 */
.pq-alert-sum::-webkit-details-marker { display: none; }
.pq-alert-sum::before {
  content: '+'; flex: none; width: 12px; text-align: center;
  font-family: var(--font-mono); font-weight: 700; color: var(--muted);
}
.pq-alert-fold[open] > .pq-alert-sum::before { content: '−'; }
.pq-alert-sum:hover { background: var(--surface-2); }
.pq-alert-sum b { color: var(--ink); font-weight: 650; }
.pq-alert-sum-dot { width: 7px; height: 7px; flex: none; }
.pq-alert-sum-dot.bad { background: var(--danger); }
.pq-alert-sum-dot.warn { background: var(--warn); }
.pq-alert-sum-count { color: var(--muted); font-variant-numeric: tabular-nums; }
.pq-alert-sum-hint { color: var(--muted); min-width: 0; overflow-wrap: anywhere; }
.pq-alert-sum-hint::before { content: '· '; }

/* 展开区加高度上限：即使某天分组变多，也不会把整页推到看不见任务列表。
   590px 是 900px 视口的 2/3 再少一点，留出继续往下滚看队列的余地。 */
.pq-alert-body {
  max-height: 590px; overflow-y: auto;
  border-top: 1px solid var(--line);
  padding: var(--sp-3) var(--sp-4) var(--sp-4);
  display: flex; flex-direction: column; gap: 8px;
}
.pq-alert-bulk {
  display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  padding-bottom: 8px; border-bottom: 1px dashed var(--line-soft);
}
.pq-alert-bulk-hint { color: var(--muted); font-size: var(--fs-sm); min-width: 0; }
.pq-alert-bulk .ui-btn:first-of-type { margin-left: auto; }

/* 一组 = 一行。左边界用**底色块**而不是 side-stripe 细边：
   左侧色条是本项目明令不用的写法，且 4 组并排时细边根本分不清。 */
.pq-alert-group {
  border: 1px solid var(--line);
  background: var(--surface-2);
  padding: 9px 12px;
}
.pq-alert-group.error { border-color: color-mix(in oklab, var(--danger) 45%, var(--line)); background: var(--danger-soft); }
.pq-alert-group.warning { border-color: color-mix(in oklab, var(--warn) 45%, var(--line)); background: var(--warn-soft); }
.pq-alert-group-head { display: flex; align-items: center; gap: 10px; }
/* 标题行允许换行，但**动作区不换行**：两个按钮竖着排会让人以为
   「确认这组」和「关闭这组」是两个层次的操作。 */
.pq-alert-group-what { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; min-width: 0; flex: 1; }
.pq-alert-group-head .pq-alert-acts { flex-wrap: nowrap; }
.pq-alert-group-what b { color: var(--ink); }
.pq-alert-group-n {
  font-size: var(--fs-xs); font-weight: 700; padding: 1px 6px;
  border: 1px solid var(--ink); background: var(--surface); color: var(--ink);
  font-variant-numeric: tabular-nums;
}
/* 「共发生 N 次」：和「49 条」那个方框之间要有明显呼吸，否则读成
   「49 条共发生 2109 次」一整串。 */
.pq-alert-count { margin-left: 2px; font-size: var(--fs-xs); color: var(--danger); font-weight: 700; font-variant-numeric: tabular-nums; }
.pq-alert-group.warning .pq-alert-count { color: color-mix(in oklab, var(--warn) 70%, var(--ink)); }
.pq-alert-group-msg {
  margin: 4px 0 0; color: var(--ink-2); font-size: var(--fs-sm);
  overflow-wrap: anywhere; max-width: 72ch;
}
.pq-alert-group-meta {
  display: flex; gap: 4px 14px; flex-wrap: wrap; margin-top: 6px;
  font-size: var(--fs-xs); color: var(--muted); font-variant-numeric: tabular-nums;
}
/* 时间与任务 id 之间加一条细竖线：两者都是「元信息」，但属性不同，
   全用空格分隔会连成一句读不出结构的串。 */
.pq-alert-group-meta > span + span {
  padding-left: 14px;
  border-left: 1px solid var(--line-soft);
}
.pq-alert-group-jobs { min-width: 0; overflow-wrap: anywhere; }
.pq-alert-sep { margin: 0 4px; color: var(--line); }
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
  .pq-alert-group-head { flex-wrap: wrap; }
  .pq-alert-body { max-height: none; }
  .pq-alert-bulk .ui-btn:first-of-type { margin-left: 0; }
}
</style>
