<template>
  <div class="ui-page">
    <div class="ui-head">
      <h1>关键词采集</h1>
      <span class="sub">按关键词发现作品 · 评论策略由任务显式控制</span>
    </div>

    <div class="toolbar">
      <button class="ui-btn primary" @click="openCreate">新建采集任务</button>
      <button class="ui-btn" :disabled="loading" @click="load()">刷新</button>
      <span class="grow" />
      <span class="ui-badge">任务 {{ tasks.length }}</span>
      <span class="ui-badge ok">启用 {{ tasks.filter((t) => t.enabled).length }}</span>
    </div>
    <p class="hint">
      关键词采集走平台原生适配器，需先在「账号中心」完成对应平台登录；采集结果进素材库，
      评论可选不抓、按热度门控或强制抓取；未开启评论的平台不会展示该选项。
    </p>

    <div v-loading="loading">
      <div v-if="!loading && !tasks.length" class="ui-empty">
        <div class="big">还没有采集任务</div>
        <p>点「新建采集任务」，填一个关键词，选平台和周期即可开始。</p>
      </div>
      <div v-else class="task-grid">
        <article v-for="row in tasks" :key="row.id" class="task" :class="{ off: !row.enabled }">
          <div class="task-top">
            <PlatformMark :platform="row.platform" size="md" />
            <span class="ui-badge">{{ row.sort === 'popular' ? '热门优先' : '最新优先' }}</span>
            <span class="grow" />
            <button
              class="ui-switch"
              :class="{ on: row.enabled }"
              :disabled="toggling === row.id"
              :aria-busy="toggling === row.id"
              @click="toggle(row)"
            >
              <i />
            </button>
          </div>
          <div class="kw" :title="row.keyword">{{ row.keyword }}</div>
          <dl class="task-meta">
            <div><dt>单次上限</dt><dd class="num">{{ row.limit_per_run }} 条</dd></div>
            <div><dt>周期</dt><dd>{{ intervalText(row.interval_minutes) }}</dd></div>
            <div><dt>最低播放</dt><dd class="num">{{ row.min_play > 0 ? compact(row.min_play) : '不限' }}</dd></div>
            <div><dt>上次入队</dt><dd class="num">{{ fmt(row.last_attempt_at || row.last_run_at) }}</dd></div>
          </dl>
          <div class="task-tags">
            <span class="ui-badge" :class="{ warn: row.comment_mode !== 'off' }">
              {{ commentModeText(row.comment_mode) }}
            </span>
            <span class="ui-badge" :class="{ acc: row.to_candidate }">
              {{ row.to_candidate ? '进候选池' : '仅入库' }}
            </span>
          </div>
          <div class="task-acts">
            <button class="ui-btn sm" :disabled="running !== null" :aria-busy="running === row.id" @click="run(row)">
              {{ running === row.id ? '采集中…' : '立即运行' }}
            </button>
            <button class="ui-btn sm" @click="openTrial(row)">试搜</button>
            <button class="ui-btn sm" @click="openRuns(row)">运行记录</button>
            <button class="ui-btn sm" @click="openEdit(row)">编辑</button>
            <button class="ui-btn sm danger" @click="confirmRemove(row)">删除</button>
          </div>
        </article>
      </div>
    </div>

    <!-- 删除确认 -->
    <div v-if="removeTarget" class="ui-modal" @click.self="removeTarget = null">
      <div class="ui-modal-box narrow">
        <div class="ui-panel-head"><h2>删除采集任务</h2></div>
        <div class="ui-modal-body">
          <p>确定删除关键词「{{ removeTarget.keyword }}」的采集任务？运行记录会一并删除。</p>
        </div>
        <div class="ui-modal-foot">
          <button class="ui-btn" @click="removeTarget = null">取消</button>
          <button class="ui-btn danger" :disabled="removing" :aria-busy="removing" @click="doRemove()">
            {{ removing ? '删除中…' : '确认删除' }}
          </button>
        </div>
      </div>
    </div>

    <el-dialog v-model="dialog" :title="editing ? '编辑任务' : '新建采集任务'" width="520px" destroy-on-close>
      <el-form label-width="100px">
        <el-form-item label="平台">
          <el-select v-model="form.platform">
            <el-option v-for="p in platforms" :key="p.value" :label="p.label" :value="p.value" />
          </el-select>
        </el-form-item>
        <el-form-item label="采集账号">
          <el-select v-model="form.account_id" clearable placeholder="自动轮换（推荐）" style="width: 100%">
            <el-option
              v-for="a in formAccounts"
              :key="a.id"
              :label="a.display_name || `${a.platform} #${a.id}`"
              :value="a.id"
            />
          </el-select>
        </el-form-item>
        <el-form-item label="关键词">
          <el-input v-model="form.keyword" placeholder="例如：露营装备" />
        </el-form-item>
        <el-form-item label="排序">
          <el-radio-group v-model="form.sort">
            <el-radio-button value="popular">热门</el-radio-button>
            <el-radio-button value="latest">最新</el-radio-button>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="单次上限">
          <el-input-number v-model="form.limit_per_run" :min="1" :max="500" />
        </el-form-item>
        <el-form-item label="最低播放量">
          <el-input-number v-model="form.min_play" :min="0" :step="1000" />
        </el-form-item>
        <el-form-item label="采集周期">
          <el-select v-model="form.interval_minutes">
            <el-option label="每小时" :value="60" />
            <el-option label="每 6 小时" :value="360" />
            <el-option label="每天" :value="1440" />
            <el-option label="每周" :value="10080" />
          </el-select>
        </el-form-item>
        <el-form-item v-if="currentCapability?.comments" label="评论">
          <el-radio-group v-model="form.comment_mode">
            <el-radio-button value="off">不抓</el-radio-button>
            <el-radio-button value="gate">热度门控</el-radio-button>
            <el-radio-button value="force">强制抓取</el-radio-button>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="视频进候选池">
          <el-switch v-model="form.to_candidate" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="dialog = false">取消</el-button>
        <el-button type="primary" :loading="submitting" :disabled="submitting" @click="submit">保存</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="trialOpen" :title="`试搜：${trialTask?.keyword || ''}`" width="680px">
      <p class="hint trial-hint">实时向平台搜索一次，只预览结果，不写入素材库。</p>
      <div v-loading="trialLoading" class="trial-body">
        <div v-if="trialError" class="ui-empty">
          <p>{{ trialError }}</p>
        </div>
        <div v-else-if="!trialLoading && trialResult && !trialResult.items.length" class="ui-empty">
          <p>这次搜索没有返回结果。</p>
        </div>
        <template v-else-if="trialResult">
          <p class="hint">
            {{ platformLabel(trialResult.platform) }} · {{ trialResult.keyword }} ·
            共 {{ trialResult.count }} 条{{ trialResult.account_name ? ` · 账号 ${trialResult.account_name}` : '' }}
          </p>
          <div class="trial-list">
            <article v-for="(item, idx) in trialResult.items" :key="item.external_id || idx" class="trial-item">
              <img v-if="safeExternalUrl(item.cover_url)" :src="safeExternalUrl(item.cover_url)" alt="" class="trial-cover" />
              <div class="trial-main">
                <a
                  v-if="safeExternalUrl(item.url)"
                  class="trial-title"
                  :href="safeExternalUrl(item.url)"
                  target="_blank"
                  rel="noopener noreferrer"
                >{{ item.title || item.external_id || '（无标题）' }}</a>
                <span v-else class="trial-title">{{ item.title || item.external_id || '（无标题）' }}</span>
                <div class="trial-meta">
                  <span v-if="item.author_name">{{ item.author_name }}</span>
                  <span v-if="metricLabel(item.metrics, 'play')">播放 {{ metricLabel(item.metrics, 'play') }}</span>
                  <span v-if="metricLabel(item.metrics, 'like')">点赞 {{ metricLabel(item.metrics, 'like') }}</span>
                  <span v-if="metricLabel(item.metrics, 'comment')">评论 {{ metricLabel(item.metrics, 'comment') }}</span>
                </div>
              </div>
              <div v-if="canFollowAuthor(item)" class="trial-act">
                <span v-if="item.followed" class="ui-badge ok">已关注</span>
                <button
                  v-else
                  type="button"
                  class="ui-btn sm"
                  :disabled="followingAuthor !== null"
                  :aria-busy="followingAuthor === followKey(item)"
                  @click="followAuthor(item)"
                >{{ followingAuthor === followKey(item) ? '关注中…' : '关注博主' }}</button>
              </div>
            </article>
          </div>
        </template>
      </div>
      <template #footer>
        <el-button @click="trialOpen = false">关闭</el-button>
        <el-button type="primary" :loading="trialLoading" :disabled="trialLoading || !trialTask" @click="retryTrial">重新试搜</el-button>
      </template>
    </el-dialog>

    <el-drawer v-model="runsDrawer" :title="runsTitle ? `运行记录 · ${runsTitle}` : '运行记录'" size="60%">
      <h3 class="drawer-h">运行记录</h3>
      <el-table :data="runs" v-loading="runsLoading" empty-text="还没有运行记录">
        <el-table-column label="状态" width="90">
          <template #default="{ row }">
            <el-tag size="small" :type="runStatusType(row.status)">
              {{ runStatusText(row.status) }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="fetched" label="抓取" width="80" />
        <el-table-column prop="added" label="新增" width="80" />
        <el-table-column label="使用账号" width="130">
          <template #default="{ row }">{{ accountLabel(row.account_id) }}</template>
        </el-table-column>
        <el-table-column prop="error" label="错误" min-width="160" show-overflow-tooltip />
        <el-table-column label="开始时间" width="160">
          <template #default="{ row }">{{ fmt(row.started_at) }}</template>
        </el-table-column>
      </el-table>

      <h3 class="drawer-h drawer-h-gap">
        采集内容
        <span class="ui-badge">共 {{ contentTotal }} 条</span>
      </h3>
      <p class="hint drawer-hint">
        这里包含「仅记录、不进候选池」（to_candidate=false）的内容；未入素材库的条目不会出现在素材库搜索里。
      </p>
      <el-table :data="contentItems" v-loading="contentLoading" empty-text="这个任务还没有采集内容">
        <el-table-column label="标题" min-width="220">
          <template #default="{ row }">
            <a
              v-if="safeExternalUrl(row.url)"
              :href="safeExternalUrl(row.url)"
              target="_blank"
              rel="noopener noreferrer"
            >{{ row.title || row.external_id }}</a>
            <span v-else>{{ row.title || row.external_id }}</span>
          </template>
        </el-table-column>
        <el-table-column label="作者" width="130" show-overflow-tooltip>
          <template #default="{ row }">{{ row.author_name || '—' }}</template>
        </el-table-column>
        <el-table-column label="播放 / 赞 / 评" width="160">
          <template #default="{ row }">{{ metricText(row.play, row.like, row.comment) }}</template>
        </el-table-column>
        <el-table-column label="入库状态" width="120">
          <template #default="{ row }">
            <el-tag v-if="row.has_asset" size="small" type="success">已入素材库</el-tag>
            <el-tag v-else size="small" type="info">仅采集记录</el-tag>
          </template>
        </el-table-column>
      </el-table>
      <PagedBar
        :page="contentPage"
        :page-size="contentPageSize"
        :total="contentTotal"
        :disabled="contentLoading"
        @change="setContentPage"
      />
    </el-drawer>
  </div>
</template>

<script setup lang="ts">
import { ElMessage } from 'element-plus/es/components/message/index.mjs'
import { computed, onMounted, reactive, ref } from 'vue'
import PagedBar from '../components/PagedBar.vue'
import PlatformMark from '../components/PlatformMark.vue'
import { apiCall, apiErrorMessage, type PlatformInfo } from '../api'
import { useAction } from '../composables/useAction'
import { usePagedList } from '../composables/usePagedList'
import { usePolling } from '../composables/usePolling'
import { safeExternalUrl } from '../utils/safeUrl'
import { runStatusText, runStatusType } from '../utils/runStatus'
import { formatDateTime } from '../utils/time'
import type {
  CrawlRunOut,
  CrawlTaskOut,
  CrawledContentOut,
  KeywordSearchItem,
  KeywordSearchOut,
} from '../api.generated'

const platformInfo = ref<PlatformInfo[]>([])
const platforms = computed(() => platformInfo.value
  .filter((p) => p.keyword_crawl)
  .map((p) => ({ value: p.platform, label: p.label })))
const currentCapability = computed(() => platformInfo.value.find((p) => p.platform === form.platform))

const tasks = ref<CrawlTaskOut[]>([])
const accounts = ref<Array<{ id: number; platform: string; display_name: string }>>([])
const formAccounts = computed(() =>
  accounts.value.filter((a) => a.platform === form.platform),
)
const loading = ref(false)
const running = ref<number | null>(null)
const toggling = ref<number | null>(null)
const dialog = ref(false)
const editing = ref<CrawlTaskOut | null>(null)
const runsDrawer = ref(false)
const runsTitle = ref('')
const runs = ref<CrawlRunOut[]>([])
const runsLoading = ref(false)
const trialOpen = ref(false)
const trialLoading = ref(false)
const trialTask = ref<CrawlTaskOut | null>(null)
const trialResult = ref<KeywordSearchOut | null>(null)
const trialError = ref('')
const followingAuthor = ref<string | null>(null)

const form = reactive({
  platform: 'xhs',
  account_id: null as number | null,
  keyword: '',
  sort: 'popular',
  limit_per_run: 50,
  comment_mode: 'off',
  to_candidate: true,
  min_play: 0,
  interval_minutes: 1440,
  enabled: true,
})

function platformLabel(v: string) {
  return platforms.value.find((p) => p.value === v)?.label ?? v
}
function accountLabel(accountId: number | null) {
  if (!accountId) return '未指定'
  return accounts.value.find((a) => a.id === accountId)?.display_name || `#${accountId}`
}
function intervalText(m: number) {
  const known: Record<number, string> = {
    60: '每小时', 120: '每 2 小时', 180: '每 3 小时', 360: '每 6 小时',
    720: '每 12 小时', 1440: '每天', 2880: '每 2 天', 4320: '每 3 天', 10080: '每周',
  }
  if (known[m]) return known[m]
  if (m % 1440 === 0) return `每 ${m / 1440} 天`
  if (m % 60 === 0) return `每 ${m / 60} 小时`
  return `每 ${m} 分钟`
}
function commentModeText(mode: string) {
  return ({ off: '不抓评论', gate: '评论门控', force: '强制抓评论' } as Record<string, string>)[mode] || mode
}
function fmt(v: string | null) {
  return formatDateTime(v)
}
function compact(n: number) {
  if (n >= 1e8) return `${(n / 1e8).toFixed(1)}亿`
  if (n >= 1e4) return `${(n / 1e4).toFixed(1)}万`
  return String(n)
}

async function load(silent = false) {
  if (!silent) loading.value = true
  try {
    tasks.value = await apiCall('list_tasks_api_crawl_tasks_get', {}, { silent: true })
  } catch (e) {
    if (!silent) ElMessage.error(apiErrorMessage(e, '加载采集任务失败'))
  } finally {
    if (!silent) loading.value = false
  }
}

function openCreate() {
  editing.value = null
  const first = platforms.value[0]?.value || 'xhs'
  Object.assign(form, {
    platform: first, account_id: null, keyword: '', sort: 'popular', limit_per_run: 50,
    comment_mode: 'off', to_candidate: true, min_play: 0, interval_minutes: 1440, enabled: true,
  })
  dialog.value = true
}

const { run: submit, loading: submitting } = useAction(async () => {
  if (!form.keyword.trim()) {
    ElMessage.warning('请填写关键词')
    return
  }
  try {
    if (editing.value) {
      await apiCall('update_task_api_crawl_tasks__task_id__put', { task_id: editing.value.id }, {
        body: form,
        silent: true,
      })
    } else {
      await apiCall('create_task_api_crawl_tasks_post', {}, { body: form, silent: true })
    }
    ElMessage.success('已保存')
    dialog.value = false
    await load(true)
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '保存失败'))
  }
})

async function toggle(row: CrawlTaskOut) {
  if (toggling.value !== null) return
  // 先落库再改 UI，避免请求失败后界面与后端不一致
  const next = !row.enabled
  toggling.value = row.id
  try {
    await apiCall('update_task_api_crawl_tasks__task_id__put', { task_id: row.id }, {
      body: {
        platform: row.platform,
        account_id: row.account_id,
        keyword: row.keyword,
        sort: row.sort,
        limit_per_run: row.limit_per_run,
        comment_mode: row.comment_mode,
        to_candidate: row.to_candidate,
        min_play: row.min_play,
        interval_minutes: row.interval_minutes,
        enabled: next,
      },
      silent: true,
    })
    row.enabled = next
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '操作失败'))
  } finally {
    toggling.value = null
  }
}

const activeRun = ref<{ taskId: number; jobId: number; deadline: number } | null>(null)

const runPolling = usePolling(async ({ signal }) => {
  const ctx = activeRun.value
  if (!ctx) return
  if (Date.now() > ctx.deadline) {
    finishRun('timeout')
    return
  }
  const job = await apiCall('get_job_api_pipeline_jobs__job_id__get', { job_id: ctx.jobId }, {
    signal,
    silent: true,
  })
  if (job.status === 'error') {
    finishRun('error', job.error)
  } else if (job.status === 'cancelled' || job.status === 'canceled') {
    finishRun('error', '采集任务已取消')
  } else if (job.status === 'done') {
    if (job.run_id) {
      const runs = await apiCall('list_runs_api_crawl_tasks__task_id__runs_get', {
        task_id: ctx.taskId,
      }, { signal, silent: true })
      const run = runs.find((r) => r.id === job.run_id)
      if (run?.status === 'skipped') {
        finishRun('skipped', run.error)
        return
      }
    }
    finishRun('done')
  }
}, {
  interval: 2000,
  silent: true,
  immediate: false,
  autoStart: false,
  backoff: 2,
  maxInterval: 10000,
})

function finishRun(kind: 'done' | 'skipped' | 'error' | 'timeout', error = '') {
  activeRun.value = null
  running.value = null
  runPolling.stop()
  if (kind === 'timeout') {
    ElMessage.warning('采集仍在后台执行，稍后可在运行记录中查看结果')
  } else if (kind === 'error') {
    ElMessage.error(error || '采集失败')
    void load(true)
  } else if (kind === 'skipped') {
    ElMessage.warning(`本次采集已跳过：${error || '当前配置不满足采集条件'}`)
    void load(true)
  } else {
    ElMessage.success('采集完成')
    void load(true)
  }
}

async function run(row: CrawlTaskOut) {
  if (running.value !== null) return
  running.value = row.id
  try {
    const data = await apiCall('run_task_api_crawl_tasks__task_id__run_post', { task_id: row.id }, {
      silent: true,
    })
    ElMessage.success(`已加入采集队列 #${data.job_id}`)
    if (!data.job_id) {
      running.value = null
      return
    }
    activeRun.value = {
      taskId: row.id,
      jobId: data.job_id,
      deadline: Date.now() + 10 * 60 * 1000,
    }
    await runPolling.trigger()
  } catch (e) {
    running.value = null
    activeRun.value = null
    runPolling.stop()
    ElMessage.error(apiErrorMessage(e, '启动采集失败'))
  }
}

async function openTrial(row: CrawlTaskOut) {
  trialTask.value = row
  trialOpen.value = true
  await execTrial()
}

async function retryTrial() {
  await execTrial()
}

async function execTrial() {
  const row = trialTask.value
  if (!row || trialLoading.value) return
  trialLoading.value = true
  trialError.value = ''
  trialResult.value = null
  try {
    trialResult.value = await apiCall('search_platform_api_crawl_tasks_search_get', {
      platform: row.platform,
      keyword: row.keyword,
      sort: row.sort,
      limit: 20,
      account_id: row.account_id ?? undefined,
    }, { silent: true })
  } catch (e) {
    trialError.value = apiErrorMessage(e, '试搜失败')
  } finally {
    trialLoading.value = false
  }
}

function canFollowAuthor(item: KeywordSearchItem) {
  const platform = trialResult.value?.platform
  if (!platform || !item.author_id) return false
  const info = platformInfo.value.find((p) => p.platform === platform)
  return Boolean(info?.source_types?.some((s) => s.value === 'creator'))
}

function followKey(item: KeywordSearchItem) {
  return `${trialResult.value?.platform || ''}:${item.author_id || ''}`
}

async function followAuthor(item: KeywordSearchItem) {
  const result = trialResult.value
  if (!result || !item.author_id || followingAuthor.value) return
  const key = followKey(item)
  followingAuthor.value = key
  try {
    const data = await apiCall('follow_creator_api_followed_creators_post', {}, {
      body: {
        platform: result.platform,
        author_id: item.author_id,
        author_name: item.author_name || '',
        account_id: result.account_id ?? trialTask.value?.account_id ?? undefined,
        sync_videos: false,
      },
      silent: true,
    })
    for (const row of result.items) {
      if (row.author_id === item.author_id) {
        row.followed = true
        row.followed_creator_id = data.id
      }
    }
    const name = data.author_name || item.author_name || item.author_id
    ElMessage.success(`已关注 ${name}，可在「关注列表」开启视频同步`)
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '关注失败'))
  } finally {
    followingAuthor.value = null
  }
}

function metricNumber(metrics: Record<string, unknown> | undefined, key: string): number | null {
  const raw = metrics?.[key]
  if (typeof raw === 'number' && Number.isFinite(raw)) return raw
  if (typeof raw === 'string' && raw.trim() !== '' && Number.isFinite(Number(raw))) return Number(raw)
  return null
}

function metricLabel(metrics: Record<string, unknown> | undefined, key: string): string {
  const n = metricNumber(metrics, key)
  return n === null ? '' : compact(n)
}

function metricText(play?: number | null, like?: number | null, comment?: number | null) {
  const parts: string[] = []
  if (typeof play === 'number') parts.push(`播 ${compact(play)}`)
  if (typeof like === 'number') parts.push(`赞 ${compact(like)}`)
  if (typeof comment === 'number') parts.push(`评 ${compact(comment)}`)
  return parts.length ? parts.join(' / ') : '—'
}

const removeTarget = ref<CrawlTaskOut | null>(null)

function confirmRemove(row: CrawlTaskOut) {
  removeTarget.value = row
}

const { run: doRemove, loading: removing } = useAction(async () => {
  if (!removeTarget.value) return
  try {
    await apiCall('delete_task_api_crawl_tasks__task_id__delete', {
      task_id: removeTarget.value.id,
    }, { silent: true })
    removeTarget.value = null
    ElMessage.success('已删除')
    await load(true)
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '删除失败'))
  }
})

function openEdit(row: CrawlTaskOut) {
  editing.value = row
  Object.assign(form, {
    platform: row.platform,
    account_id: row.account_id,
    keyword: row.keyword,
    sort: row.sort,
    limit_per_run: row.limit_per_run,
    comment_mode: row.comment_mode,
    to_candidate: row.to_candidate,
    min_play: row.min_play,
    interval_minutes: row.interval_minutes,
    enabled: row.enabled,
  })
  dialog.value = true
}

const {
  items: contentItems,
  total: contentTotal,
  page: contentPage,
  pageSize: contentPageSize,
  loading: contentLoading,
  setPage: setContentPage,
  setFilters: setContentFilters,
} = usePagedList<CrawledContentOut, { task_id: number }>(
  async ({ offset, limit, filters, signal }) => {
    const data = await apiCall('list_crawled_contents_api_crawl_tasks_contents_get', {
      task_id: filters.task_id,
      limit,
      offset,
    }, { signal, silent: true })
    return { items: data.items, total: data.total }
  },
  {
    pageSize: 20,
    initialFilters: { task_id: 0 },
    immediate: false,
    onError: (e) => ElMessage.error(apiErrorMessage(e, '加载采集内容失败')),
  },
)

async function openRuns(row: CrawlTaskOut) {
  runsDrawer.value = true
  runsTitle.value = row.keyword
  runsLoading.value = true
  runs.value = []
  void setContentFilters({ task_id: row.id })
  try {
    runs.value = await apiCall('list_runs_api_crawl_tasks__task_id__runs_get', {
      task_id: row.id,
    }, { silent: true })
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '加载运行记录失败'))
  } finally {
    runsLoading.value = false
  }
}

onMounted(async () => {
  try {
    const [platformRows, accountRows] = await Promise.all([
      apiCall('list_platforms_api_platforms_get', {}, { silent: true }),
      apiCall('list_accounts_api_accounts_get', {}, { silent: true }),
    ])
    platformInfo.value = platformRows
    accounts.value = accountRows
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '初始化采集页失败'))
  }
  await load()
})
</script>

<style scoped>
.toolbar { display: flex; gap: var(--sp-3); align-items: center; flex-wrap: wrap; }
.toolbar .grow { margin-left: auto; }
.hint { color: var(--muted); font-size: var(--fs-sm); margin: 0; line-height: 1.6; }

/* 采集任务卡片 */
.task-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(300px, 1fr));
  gap: var(--sp-3);
}
.task {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: var(--sp-4);
  background: var(--surface);
  border: 1px solid var(--ink);
  box-shadow: var(--shadow-1);
  transition: transform .14s ease-out, box-shadow .14s ease-out;
}
.task:hover { transform: translate(-1px, -1px); box-shadow: var(--shadow-2); }
.task.off { opacity: .62; border-style: dashed; box-shadow: none; }
.task-top { display: flex; align-items: center; gap: 8px; }
.task-top .grow { margin-left: auto; }
.task .plat {
  font-size: var(--fs-sm); font-weight: 700; letter-spacing: .04em;
  padding: 1px 7px; background: var(--ink); color: var(--surface);
}
.task .kw {
  font-size: var(--fs-lg); font-weight: 700; color: var(--ink);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.task-meta { display: grid; grid-template-columns: 1fr 1fr; gap: 4px 12px; margin: 0; }
.task-meta > div { display: flex; justify-content: space-between; gap: 8px; font-size: var(--fs-xs); }
.task-meta dt { color: var(--muted); margin: 0; }
.task-meta dd { color: var(--ink-2); margin: 0; font-variant-numeric: tabular-nums; }
.task-tags { display: flex; gap: 6px; flex-wrap: wrap; }
.task-acts {
  display: flex; gap: 6px; flex-wrap: wrap;
  margin-top: auto; padding-top: 8px; border-top: 1px solid var(--line-soft);
}

/* 删除确认弹层的外观在 ui.css 统一定义（.ui-modal / .narrow） */

.drawer-h { margin: 0 0 10px; font-size: 15px; display: flex; align-items: center; gap: 8px; }
.drawer-h-gap { margin-top: 24px; }
.drawer-hint { margin-bottom: 8px; }
.trial-hint { margin: 0 0 10px; }
.trial-body { min-height: 120px; }
.trial-list { display: flex; flex-direction: column; gap: 10px; }
.trial-item { display: flex; gap: 12px; padding: 8px; border: 1px solid var(--line-soft); background: var(--surface); }
.trial-cover { width: 96px; height: 60px; object-fit: cover; flex: none; background: var(--surface-2); }
.trial-main { min-width: 0; flex: 1; display: flex; flex-direction: column; gap: 6px; }
.trial-title { font-size: var(--fs-sm); font-weight: 600; color: var(--ink); text-decoration: none; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
a.trial-title:hover { color: var(--accent); text-decoration: underline; }
.trial-meta { display: flex; gap: 12px; flex-wrap: wrap; font-size: var(--fs-xs); color: var(--muted); }
.trial-act { flex: none; align-self: center; display: flex; align-items: center; }
.ui-switch[disabled] { opacity: .5; cursor: wait; }
</style>
