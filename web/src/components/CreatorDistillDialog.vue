<template>
  <Teleport to="body">
    <div v-if="visible" class="ui-modal" role="dialog" aria-modal="true" @click.self="close">
      <div class="ui-modal-box wide distill-box">
        <div class="distill-head">
          <div class="distill-head-title">
            <h2>{{ dialogTitle }}</h2>
            <span class="distill-head-sub">{{ dialogSubtitle }}</span>
          </div>
          <button class="ui-btn ghost sm" aria-label="关闭蒸馏弹窗" @click="close">关闭</button>
        </div>

        <div class="ui-modal-body distill-body">
          <!-- ============ 预览 / 配置 ============ -->
          <div v-if="viewMode === 'preview'" class="distill-preview">
            <div class="distill-preview-head">
              <div class="distill-preview-who">
                <PlatformMark :platform="preview?.platform || platform" :show-label="false" size="md" />
                <div>
                  <div class="distill-preview-name">{{ previewAuthorName }}</div>
                  <div class="distill-preview-sub">
                    {{ isArticle ? '文章轨 · 只蒸馏已导入文章' : '视频轨 · 工艺拆解 + 内容方法论' }}
                  </div>
                </div>
              </div>
              <span class="ui-badge" :class="{ ok: preview && modelsReady, bad: preview && !modelsReady }">
                {{ modelBadgeText }}
              </span>
            </div>

            <div v-if="loadingPreview && !preview" class="distill-loading">正在盘点语料与模型状态…</div>
            <div v-else-if="previewError" class="distill-alert bad">
              <div class="distill-alert-body">
                <div class="distill-alert-title">预览失败</div>
                <p class="distill-alert-text">{{ previewError }}</p>
                <div class="distill-alert-actions">
                  <button class="ui-btn sm" @click="loadPreview">重试</button>
                </div>
              </div>
            </div>

            <template v-else-if="preview">
              <!-- 模型未就绪 -->
              <div v-if="!modelsReady || missingModelText" class="distill-alert warn">
                <div class="distill-alert-body">
                  <div class="distill-alert-title">模型未就绪</div>
                  <p class="distill-alert-text">
                    {{ missingModelText || '当前轨道所需模型未完成分配，请到「模型接入 → 工作分配」配置。' }}
                  </p>
                  <div v-if="modelsRequired.length" class="distill-model-list">
                    <span
                      v-for="m in modelsRequired"
                      :key="m.work_type"
                      class="distill-model"
                      :class="{ ok: m.usable, bad: !m.usable }"
                    >
                      {{ workTypeLabel(m.work_type) }}：{{ m.usable ? '可用' : (m.configured ? '不可用' : '未分配') }}
                    </span>
                  </div>
                  <div class="distill-alert-actions">
                    <router-link class="ui-btn sm" to="/models" @click="close">去模型接入</router-link>
                  </div>
                </div>
              </div>

              <!-- 已有活动 run -->
              <div v-if="activeRun" class="distill-alert warn">
                <div class="distill-alert-body">
                  <div class="distill-alert-title">已有进行中的任务 #{{ activeRun.id }}</div>
                  <p class="distill-alert-text">
                    状态：{{ distillStatusText(activeRun.status) }}
                    <template v-if="activeRun.stage"> · 阶段：{{ activeRun.stage }}</template>
                    。同一博主同一轨道同时只能跑一个任务。
                  </p>
                  <div class="distill-alert-actions">
                    <button class="ui-btn primary sm" @click="openRun(activeRun.id)">查看进度</button>
                  </div>
                </div>
              </div>

              <!-- 没有可蒸馏语料 -->
              <div v-if="hasBlocker('empty_corpus')" class="distill-alert warn">
                <div class="distill-alert-body">
                  <div class="distill-alert-title">没有可蒸馏的作品</div>
                  <p class="distill-alert-text">
                    {{
                      isArticle
                        ? '该作者已导入文章缺正文，或没有符合条件的文章；请先到素材库导入正文完整的文章，或调整抽样。'
                        : '该博主名下没有可用视频，或作品均缺视频文件/被排除；可调整抽样，或打开「缺视频时自动下载」后重试。'
                    }}
                  </p>
                </div>
              </div>

              <!-- 上次完成 -->
              <div v-if="lastDoneRun" class="distill-lastrun">
                <span>
                  上次完成：#{{ lastDoneRun.run_id }} · {{ distillStatusText(lastDoneRun.status) }}
                  <template v-if="lastDoneRun.works_count"> · {{ lastDoneRun.works_count }} 条作品</template>
                  <template v-if="lastDoneRun.finished_at"> · {{ formatDateTime(lastDoneRun.finished_at) }}</template>
                </span>
                <button class="ui-btn sm" @click="openRun(lastDoneRun.run_id)">查看上次报告</button>
              </div>

              <!-- 选项 -->
              <div class="distill-options">
                <div class="distill-option-row">
                  <div class="distill-option-copy">
                    <span class="distill-option-label">抽样策略</span>
                    <span class="distill-option-hint">
                      {{ isArticle ? '文章轨固定按最新发布优先' : '决定从可用作品里如何选样本' }}
                    </span>
                  </div>
                  <el-select
                    v-if="!isArticle"
                    v-model="options.selection"
                    class="distill-select"
                    size="small"
                    @change="onOptionChanged"
                  >
                    <el-option label="最新优先" value="recent" />
                    <el-option label="最热优先" value="top" />
                    <el-option label="最新 + 爆款混合" value="mixed" />
                  </el-select>
                  <span v-else class="distill-fixed">最新发布优先</span>
                </div>
                <div class="distill-option-row">
                  <div class="distill-option-copy">
                    <span class="distill-option-label">抽样数量</span>
                    <span class="distill-option-hint">{{ maxWorksHint }}</span>
                  </div>
                  <el-input-number
                    v-model="options.max_works"
                    class="distill-max"
                    size="small"
                    :min="maxWorksBounds.min"
                    :max="maxWorksBounds.max"
                    :step="1"
                    :precision="0"
                    @change="onOptionChanged"
                  />
                </div>
                <template v-if="!isArticle">
                  <div class="distill-option-row">
                    <div class="distill-option-copy">
                      <span class="distill-option-label">自动补转录</span>
                      <span class="distill-option-hint">缺转录的作品启动后自动排队补转录；关闭则按现有素材继续</span>
                    </div>
                    <button
                      class="ui-switch sm"
                      :class="{ on: options.auto_transcribe }"
                      role="switch"
                      :aria-checked="options.auto_transcribe"
                      aria-label="自动补转录"
                      @click="toggleOption('auto_transcribe')"
                    ><i /></button>
                  </div>
                  <div class="distill-option-row">
                    <div class="distill-option-copy">
                      <span class="distill-option-label">缺视频时自动下载</span>
                      <span class="distill-option-hint">默认关闭。开启后会排队下载缺失视频，耗时更长（opt-in）</span>
                    </div>
                    <button
                      class="ui-switch sm"
                      :class="{ on: options.auto_download_missing }"
                      role="switch"
                      :aria-checked="options.auto_download_missing"
                      aria-label="缺视频时自动下载"
                      @click="toggleOption('auto_download_missing')"
                    ><i /></button>
                  </div>
                </template>
                <div v-if="loadingPreview" class="distill-refreshing">正在按新选项重新盘点…</div>
              </div>

              <!-- 语料盘点 -->
              <div class="distill-block">
                <div class="distill-block-head">
                  <h3>语料盘点</h3>
                  <span v-if="previewWindowText" class="distill-block-sub">时间窗 {{ previewWindowText }}</span>
                </div>
                <div class="distill-metrics">
                  <div class="distill-metric accent">
                    <span class="distill-metric-num">{{ selectedCount }}</span>
                    <span class="distill-metric-label">纳入抽样</span>
                  </div>
                  <div class="distill-metric">
                    <span class="distill-metric-num">{{ countOf('total') }}</span>
                    <span class="distill-metric-label">总作品</span>
                  </div>
                  <div class="distill-metric">
                    <span class="distill-metric-num">{{ countOf('ready') }}</span>
                    <span class="distill-metric-label">可用</span>
                  </div>
                  <div class="distill-metric" :class="{ warn: needTranscribeCount > 0 }">
                    <span class="distill-metric-num">{{ needTranscribeCount }}</span>
                    <span class="distill-metric-label">缺转录</span>
                  </div>
                  <div class="distill-metric" :class="{ warn: missingMediaCount > 0 }">
                    <span class="distill-metric-num">{{ missingMediaCount }}</span>
                    <span class="distill-metric-label">缺视频</span>
                  </div>
                  <div class="distill-metric">
                    <span class="distill-metric-num">{{ countOf('excluded') }}</span>
                    <span class="distill-metric-label">排除</span>
                  </div>
                </div>
                <div class="distill-estimate">
                  预计调用：文字分析 {{ preview.estimate?.text_calls ?? 0 }} 次
                  <template v-if="!isArticle">
                    · 视频理解 {{ preview.estimate?.video_calls ?? 0 }} 次
                  </template>
                  <template v-if="corpus?.corpus_hash">
                    · 语料指纹 <code class="distill-fp">{{ corpus.corpus_hash }}</code>
                  </template>
                </div>
                <div v-if="blockerNotes.length" class="distill-blockers">
                  <span v-for="note in blockerNotes" :key="note" class="ui-badge warn">{{ note }}</span>
                </div>
                <div v-if="works.length" class="distill-works">
                  <div class="distill-works-head">纳入作品（{{ works.length }} 条）</div>
                  <ul class="distill-work-list">
                    <li v-for="w in works" :key="w.content_id" class="distill-work">
                      <span class="distill-work-title">{{ workTitle(w) }}</span>
                      <span
                        class="ui-badge"
                        :class="{
                          ok: w.status === 'ready',
                          warn: w.status === 'need_transcribe',
                          bad: w.status === 'failed' || w.status === 'missing_media',
                        }"
                      >
                        {{ workStatusText(w.status) }}
                      </span>
                      <span class="distill-work-meta">{{ workMetaText(w) }}</span>
                    </li>
                  </ul>
                </div>
                <details v-if="excluded.length" class="distill-excluded" :open="excluded.length <= 5">
                  <summary class="distill-excluded-summary">排除 / 未纳入（{{ excluded.length }} 条）</summary>
                  <ul class="distill-work-list">
                    <li v-for="(ex, ei) in excluded" :key="ei" class="distill-work">
                      <span class="distill-work-title">{{ ex.title || `作品#${ex.content_id}` }}</span>
                      <span class="distill-work-meta">{{ ex.reason || '不纳入' }}</span>
                    </li>
                  </ul>
                </details>
              </div>

              <div v-if="startError" class="distill-alert bad">
                <div class="distill-alert-body">
                  <div class="distill-alert-title">启动失败</div>
                  <p class="distill-alert-text">{{ startError }}</p>
                  <div v-if="startErrorCode === 'model_not_configured'" class="distill-alert-actions">
                    <router-link class="ui-btn sm" to="/models" @click="close">去模型接入</router-link>
                  </div>
                </div>
              </div>
            </template>
          </div>

          <!-- ============ 运行 / 进度 / 报告 ============ -->
          <div v-else class="distill-run">
            <div class="distill-run-head">
              <div class="distill-run-who">
                <PlatformMark :platform="run?.platform || platform" :show-label="false" size="sm" />
                <div>
                  <div class="distill-run-name">{{ runAuthorName }}</div>
                  <div class="distill-run-sub">
                    运行 #{{ currentRunId }} · {{ isArticle ? '文章轨' : '视频轨' }}
                    <template v-if="run?.created_at"> · 创建于 {{ formatMonthDayTime(run.created_at) }}</template>
                  </div>
                </div>
              </div>
              <span v-if="run" class="ui-badge" :class="distillStatusType(run.status)">
                {{ distillStatusText(run.status) }}
              </span>
            </div>

            <div v-if="runLoading && !run" class="distill-loading">正在加载任务…</div>
            <div v-else-if="runError" class="distill-alert bad">
              <div class="distill-alert-body">
                <div class="distill-alert-title">加载任务失败</div>
                <p class="distill-alert-text">{{ runError }}</p>
                <div class="distill-alert-actions">
                  <button class="ui-btn sm" @click="backToPreview">返回配置</button>
                </div>
              </div>
            </div>

            <template v-else-if="run">
              <!-- 进行中 -->
              <div v-if="isDistillActive(run.status)" class="distill-progress">
                <div class="distill-progress-head">
                  <span class="distill-progress-stage">{{ currentStageLabel }}</span>
                  <span class="distill-progress-percent">{{ progressPercent }}%</span>
                </div>
                <div class="distill-bar" :class="{ bad: run.status === 'error' }">
                  <i :style="{ width: progressPercent + '%' }" />
                </div>
                <p v-if="progressHint" class="distill-progress-msg">{{ progressHint }}</p>
                <div class="distill-steps">
                  <div
                    v-for="step in stepViews"
                    :key="step.key"
                    class="distill-step"
                    :class="{ done: step.state === 'done', on: step.state === 'on', bad: step.state === 'bad' }"
                  >
                    <span class="distill-step-dot" />
                    <span class="distill-step-label">{{ step.label }}</span>
                  </div>
                </div>
                <div v-if="progressStats.length" class="distill-progress-stats">
                  <div
                    v-for="s in progressStats"
                    :key="s.label"
                    class="distill-pstat"
                    :class="{ warn: s.warn }"
                  >
                    <span class="distill-pstat-num">{{ s.value }}</span>
                    <span class="distill-pstat-label">{{ s.label }}</span>
                  </div>
                </div>
                <div class="distill-poll-note">
                  <span class="ui-dot" :class="{ ok: !runPollError, warn: !!runPollError }" />
                  {{
                    runPollError
                      ? `进度刷新遇到问题（${runPollError}），正在重试`
                      : `每 2.5 秒自动刷新 · 最近更新 ${formatDateTime(run.updated_at)}`
                  }}
                </div>
              </div>

              <!-- 失败 -->
              <div v-else-if="run.status === 'error'" class="distill-terminal">
                <div class="distill-alert bad">
                  <div class="distill-alert-body">
                    <div class="distill-alert-title">蒸馏失败</div>
                    <p class="distill-alert-text">{{ run.error || progressMessage || '任务执行失败' }}</p>
                    <p v-if="progressMessage && progressMessage !== run.error" class="distill-alert-text">
                      {{ progressMessage }}
                    </p>
                    <p v-if="run.stage" class="distill-alert-meta">停在阶段：{{ currentStageLabel }}</p>
                  </div>
                </div>
              </div>

              <!-- 已取消 -->
              <div v-else-if="run.status === 'cancelled'" class="distill-terminal">
                <div class="distill-alert warn">
                  <div class="distill-alert-body">
                    <div class="distill-alert-title">任务已取消</div>
                    <p class="distill-alert-text">
                      已完成的卡片与视频工艺拆解会保留缓存，下次启动可复用。
                    </p>
                  </div>
                </div>
              </div>

              <!-- 完成 -->
              <template v-else-if="run.status === 'done'">
                <div v-if="run.report" class="distill-report-wrap">
                  <CreatorDistillReport :run="run" @navigate="emit('navigate')" />
                </div>
                <div v-else class="distill-alert warn">
                  <div class="distill-alert-body">
                    <div class="distill-alert-title">报告数据缺失</div>
                    <p class="distill-alert-text">
                      任务已完成，但后端没有返回报告内容。可导出 Markdown 或重新蒸馏。
                    </p>
                  </div>
                </div>
              </template>

              <div v-else class="distill-alert warn">
                <div class="distill-alert-body">
                  <div class="distill-alert-title">任务状态：{{ distillStatusText(run.status) }}</div>
                  <p class="distill-alert-text">{{ progressMessage || '暂无更多进度信息。' }}</p>
                </div>
              </div>
            </template>
          </div>
        </div>

        <div class="ui-modal-foot distill-foot">
          <div class="distill-foot-note">
            <template v-if="viewMode === 'preview' && preview">
              纳入 {{ preview.estimate?.works ?? 0 }} 条 · 文字调用 {{ preview.estimate?.text_calls ?? 0 }} 次
              <template v-if="!isArticle"> · 视频调用 {{ preview.estimate?.video_calls ?? 0 }} 次</template>
            </template>
            <template v-else-if="viewMode === 'run' && run">
              #{{ run.id }} · {{ distillStatusText(run.status) }}
            </template>
          </div>

          <template v-if="viewMode === 'preview'">
            <button class="ui-btn ghost" :disabled="starting" @click="close">关闭</button>
            <button v-if="activeRun" class="ui-btn primary" @click="openRun(activeRun.id)">
              查看进度 #{{ activeRun.id }}
            </button>
            <button v-else class="ui-btn primary" :disabled="!canStart" @click="startRun">
              {{ starting ? '启动中…' : '开始蒸馏' }}
            </button>
          </template>

          <template v-else>
            <template v-if="run && isDistillActive(run.status)">
              <button class="ui-btn ghost" @click="close">关闭</button>
              <button class="ui-btn danger" :disabled="cancelling" @click="cancelRun">
                {{ cancelling ? '取消中…' : '取消任务' }}
              </button>
            </template>
            <template v-else-if="run && run.status === 'done'">
              <button class="ui-btn ghost" :disabled="exporting" @click="backToPreview">重新蒸馏</button>
              <button class="ui-btn ghost" @click="close">关闭</button>
              <button class="ui-btn primary" :disabled="exporting" @click="exportMarkdown">
                {{ exporting ? '导出中…' : '导出 Markdown' }}
              </button>
            </template>
            <template v-else>
              <button class="ui-btn ghost" @click="close">关闭</button>
              <button class="ui-btn primary" :disabled="runLoading" @click="backToPreview">
                {{ runError ? '返回配置' : '重新蒸馏' }}
              </button>
            </template>
          </template>
        </div>
      </div>
    </div>
  </Teleport>
</template>

<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus/es/components/message/index.mjs'
import { ElMessageBox } from 'element-plus/es/components/message-box/index.mjs'
import PlatformMark from './PlatformMark.vue'
import CreatorDistillReport from './CreatorDistillReport.vue'
import { apiCall, apiDownload, apiErrorMessage } from '../api'
import type {
  CreatorDistillOptionsIn,
  CreatorDistillPreviewIn,
  CreatorDistillPreviewOut,
  CreatorDistillRunDetailOut,
  CreatorDistillStartIn,
  CreatorDistillWorkOut,
} from '../api.generated'
import { usePolling } from '../composables/usePolling'
import {
  distillStatusText,
  distillStatusType,
  formatDuration,
  isDistillActive,
  parseDistillError,
  stagesForRun,
  workTypeLabel,
  type DistillStage,
} from '../utils/creatorDistill'
import { formatDate, formatDateTime, formatMonthDayTime } from '../utils/time'

const props = defineProps<{
  modelValue: boolean
  track: string
  platform: string
  authorId?: string
  authorName?: string
  initialRunId?: number | null
}>()

const emit = defineEmits<{
  (e: 'update:modelValue', value: boolean): void
  (e: 'closed'): void
  (e: 'navigate'): void
}>()

const visible = computed({
  get: () => props.modelValue,
  set: (value: boolean) => emit('update:modelValue', value),
})

const isArticle = computed(() => props.track === 'article')
const track = computed(() => (isArticle.value ? 'article' : 'video'))

// ---------- 状态 ----------
type ViewMode = 'preview' | 'run'
const viewMode = ref<ViewMode>('preview')
const preview = ref<CreatorDistillPreviewOut | null>(null)
const loadingPreview = ref(false)
const previewError = ref('')
const starting = ref(false)
const startError = ref('')
const startErrorCode = ref('')

const currentRunId = ref<number | null>(null)
const run = ref<CreatorDistillRunDetailOut | null>(null)
const runLoading = ref(false)
const runError = ref('')
const cancelling = ref(false)
const exporting = ref(false)

let previewSeq = 0
let runSeq = 0

const maxWorksBounds = computed(() =>
  isArticle.value ? { min: 5, max: 40, default: 20 } : { min: 5, max: 30, default: 15 },
)

const options = reactive<{
  selection: string
  max_works: number | undefined
  auto_transcribe: boolean
  auto_download_missing: boolean
}>({
  selection: 'recent',
  max_works: 15,
  auto_transcribe: true,
  auto_download_missing: false,
})

function resetOptions(): void {
  const bounds = maxWorksBounds.value
  options.selection = 'recent'
  options.max_works = bounds.default
  options.auto_transcribe = true
  options.auto_download_missing = false
}

function normalizedMaxWorks(): number {
  const bounds = maxWorksBounds.value
  const raw = options.max_works
  const n = typeof raw === 'number' && Number.isFinite(raw) ? raw : bounds.default
  return Math.min(bounds.max, Math.max(bounds.min, Math.round(n)))
}

function requestOptions(): CreatorDistillOptionsIn {
  options.max_works = normalizedMaxWorks()
  return {
    selection: isArticle.value ? 'recent' : options.selection,
    max_works: options.max_works,
    auto_transcribe: isArticle.value ? true : options.auto_transcribe,
    auto_download_missing: isArticle.value ? false : options.auto_download_missing,
  }
}

function applyPreviewOptions(data: CreatorDistillPreviewOut): void {
  const opts = data.options || {}
  options.selection = isArticle.value ? 'recent' : (opts.selection || 'recent')
  options.max_works =
    typeof opts.max_works === 'number' ? opts.max_works : maxWorksBounds.value.default
  if (!isArticle.value) {
    options.auto_transcribe = opts.auto_transcribe !== false
    options.auto_download_missing = Boolean(opts.auto_download_missing)
  } else {
    options.auto_transcribe = true
    options.auto_download_missing = false
  }
}

const dialogTitle = computed(() => {
  if (viewMode.value === 'run') {
    return run.value?.status === 'done' ? '蒸馏报告' : '蒸馏进度'
  }
  return isArticle.value ? '蒸馏文章作者' : '蒸馏该博主'
})

const dialogSubtitle = computed(() => {
  if (viewMode.value === 'run') {
    return `#${currentRunId.value ?? '—'} · ${isArticle.value ? '文章轨' : '视频轨'}`
  }
  return isArticle.value
    ? '文章轨 · 已导入文章按作者聚合，不改变公众号关注关系'
    : '视频轨 · 只读该博主名下视频，缺视频默认不自动下载'
})

// ---------- 预览 ----------
const corpus = computed(() => preview.value?.corpus || null)
const works = computed<CreatorDistillWorkOut[]>(() => {
  const rows = corpus.value?.works
  return Array.isArray(rows) ? rows : []
})
const excluded = computed(() => {
  const rows = corpus.value?.excluded_reasons
  return Array.isArray(rows) ? rows : []
})
const counts = computed<Record<string, number>>(() => {
  const raw = corpus.value?.counts
  return raw && typeof raw === 'object' ? raw : {}
})
const modelsReady = computed(() => Boolean(preview.value?.models?.ready))
const modelsRequired = computed(() => preview.value?.models?.required || [])
const missingModelText = computed(() => {
  const missing = modelsRequired.value.filter((m) => !m.usable)
  if (!missing.length) return ''
  const names = missing
    .map((m) => `${workTypeLabel(m.work_type)}（${m.configured ? '已分配但不可用' : '未分配'}）`)
    .join('、')
  return `模型未就绪：${names}。请到「模型接入 → 工作分配」完成配置并确认模型可用。`
})
const modelBadgeText = computed(() => {
  if (!preview.value) return loadingPreview.value ? '检查模型…' : '待盘点'
  return modelsReady.value ? '模型已就绪' : '模型未就绪'
})
const blockers = computed(() => preview.value?.blockers || [])
const activeRun = computed(() => preview.value?.active_run || null)
const lastDoneRun = computed(() => preview.value?.last_done_run || null)
const previewAuthorName = computed(
  () => preview.value?.author_name || props.authorName || props.authorId || '作者',
)
const maxWorksHint = computed(() =>
  isArticle.value ? '5–40 篇，默认 20；不足按实际语料' : '5–30 条，默认 15；不足按实际语料',
)
const selectedCount = computed(() => {
  const value = counts.value.selected
  return typeof value === 'number' && Number.isFinite(value) ? value : works.value.length
})
const previewWindowText = computed(() => {
  const window = corpus.value?.window
  const start = typeof window?.start === 'string' ? window.start : ''
  const end = typeof window?.end === 'string' ? window.end : ''
  if (!start && !end) return ''
  return `${start ? formatDate(start) : '—'} ~ ${end ? formatDate(end) : '—'}`
})
const needTranscribeCount = computed(() => countOf('need_transcribe'))
const missingMediaCount = computed(() => countOf('missing_media'))
const blockerNotes = computed(() =>
  blockers.value.map((code) => {
    if (code === 'model_not_configured') return '模型未配置'
    if (code === 'active_run') return '已有进行中的任务'
    if (code === 'empty_corpus') return '没有可蒸馏的作品'
    return code
  }),
)
const canStart = computed(
  () => Boolean(preview.value?.can_start) && !loadingPreview.value && !starting.value,
)

function hasBlocker(code: string): boolean {
  return blockers.value.includes(code)
}

function countOf(key: string): number {
  const value = counts.value[key]
  return typeof value === 'number' && Number.isFinite(value) ? value : 0
}

function workTitle(work: CreatorDistillWorkOut): string {
  const title = typeof work.title === 'string' ? work.title.trim() : ''
  return title || `作品#${work.content_id}`
}

function workStatusText(status: string | undefined): string {
  const map: Record<string, string> = {
    ready: '就绪',
    need_transcribe: '缺转录',
    missing_media: '缺视频',
    failed: '失败',
  }
  return map[status || ''] || status || '—'
}

function workMetaText(work: CreatorDistillWorkOut): string {
  const parts: string[] = []
  if (work.duration_sec) {
    const duration = formatDuration(work.duration_sec)
    if (duration) parts.push(duration)
  }
  if (work.chars) parts.push(`${work.chars} 字`)
  if (!isArticle.value) {
    parts.push(work.has_transcript ? '有转录' : '无转录')
    if (work.has_craft) parts.push('工艺已拆解')
    else if (work.has_understanding) parts.push('已理解')
  }
  if (work.error) parts.push(work.error)
  return parts.join(' · ')
}

async function loadPreview(): Promise<void> {
  const seq = ++previewSeq
  loadingPreview.value = true
  previewError.value = ''
  startError.value = ''
  startErrorCode.value = ''
  const body: CreatorDistillPreviewIn = {
    platform: preview.value?.platform || props.platform,
    author_id: preview.value?.author_id || props.authorId || '',
    author_name: preview.value?.author_name || props.authorName || '',
    track: track.value,
    options: requestOptions(),
  }
  try {
    const data = await apiCall('preview_api_creator_distill_preview_post', {}, { body, silent: true })
    if (seq !== previewSeq || !props.modelValue) return
    preview.value = data
    applyPreviewOptions(data)
  } catch (error) {
    if (seq !== previewSeq) return
    preview.value = null
    previewError.value = apiErrorMessage(error, '盘点语料失败')
  } finally {
    if (seq === previewSeq) loadingPreview.value = false
  }
}

function onOptionChanged(): void {
  if (viewMode.value !== 'preview') return
  void loadPreview()
}

function toggleOption(key: 'auto_transcribe' | 'auto_download_missing'): void {
  options[key] = !options[key]
  void loadPreview()
}

async function startRun(): Promise<void> {
  if (!preview.value || !canStart.value) return
  starting.value = true
  startError.value = ''
  startErrorCode.value = ''
  const body: CreatorDistillStartIn = {
    platform: preview.value.platform || props.platform,
    author_id: preview.value.author_id || props.authorId || '',
    author_name: preview.value.author_name || props.authorName || '',
    track: track.value,
    options: requestOptions(),
  }
  try {
    const data = await apiCall('start_run_api_creator_distill_runs_post', {}, { body, silent: true })
    ElMessage.success(`已启动蒸馏任务 #${data.run_id}`)
    await openRun(data.run_id)
  } catch (error) {
    const info = parseDistillError(error, '启动蒸馏失败')
    if (info.code === 'active_run' && info.runId) {
      ElMessage.warning(info.message || `该博主已有进行中的任务 #${info.runId}`)
      await openRun(info.runId)
      return
    }
    startErrorCode.value = info.code
    startError.value = info.message
  } finally {
    starting.value = false
  }
}

// ---------- 运行 / 轮询 ----------
const runPolling = usePolling(() => refreshRun(), {
  interval: 2500,
  silent: true,
  immediate: false,
  autoStart: false,
})

const runPollError = computed(() => {
  const error = runPolling.lastError.value
  return error ? apiErrorMessage(error, '网络错误') : ''
})

async function openRun(runId: number): Promise<void> {
  runSeq += 1
  const seq = runSeq
  runPolling.stop()
  viewMode.value = 'run'
  currentRunId.value = runId
  run.value = null
  runError.value = ''
  runLoading.value = true
  try {
    const data = await apiCall(
      'get_run_api_creator_distill_runs__run_id__get',
      { run_id: runId },
      { silent: true },
    )
    if (seq !== runSeq) return
    run.value = data
    if (isDistillActive(data.status)) runPolling.start()
  } catch (error) {
    if (seq !== runSeq) return
    runError.value = apiErrorMessage(error, '加载任务失败')
  } finally {
    if (seq === runSeq) runLoading.value = false
  }
}

async function refreshRun(): Promise<void> {
  if (!currentRunId.value) return
  const id = currentRunId.value
  const seq = runSeq
  const data = await apiCall(
    'get_run_api_creator_distill_runs__run_id__get',
    { run_id: id },
    { silent: true },
  )
  if (seq !== runSeq || currentRunId.value !== id) return
  run.value = data
  if (!isDistillActive(data.status)) runPolling.stop()
}

async function cancelRun(): Promise<void> {
  if (!run.value || !isDistillActive(run.value.status)) return
  try {
    await ElMessageBox.confirm(
      '取消后已完成的卡片与视频工艺拆解仍会保留缓存，下次启动可复用。确定取消当前蒸馏任务吗？',
      '取消蒸馏任务',
      { confirmButtonText: '取消任务', cancelButtonText: '继续等待', type: 'warning' },
    )
  } catch {
    return
  }
  cancelling.value = true
  try {
    const data = await apiCall(
      'cancel_run_api_creator_distill_runs__run_id__cancel_post',
      { run_id: run.value.id },
      { silent: true },
    )
    ElMessage.success(data.cancelled ? '已请求取消任务' : '任务已结束')
    await refreshRun().catch(() => {})
  } catch (error) {
    const info = parseDistillError(error, '取消任务失败')
    ElMessage.error(info.message)
    await refreshRun().catch(() => {})
  } finally {
    cancelling.value = false
  }
}

// ---------- 进度展示 ----------
const stepViews = computed(() => {
  const current = run.value
  if (!current) return []
  const repairUsed = Boolean(current.validation?.repair_used)
  const steps: DistillStage[] = stagesForRun(
    current.track || track.value,
    current.stage,
    current.status,
    repairUsed,
  )
  const currentIdx = steps.findIndex((step) => step.key === current.stage)
  return steps.map((step, idx) => {
    let state = ''
    if (current.status === 'done') {
      state = 'done'
    } else if (current.status === 'error' || current.status === 'cancelled') {
      if (currentIdx >= 0) {
        if (idx < currentIdx) state = 'done'
        else if (idx === currentIdx) state = current.status === 'error' ? 'bad' : ''
      }
    } else if (currentIdx >= 0) {
      if (idx < currentIdx) state = 'done'
      else if (idx === currentIdx) state = 'on'
    } else if (idx === 0) {
      state = 'on'
    }
    return { ...step, state }
  })
})

const currentStageLabel = computed(() => {
  const current = run.value
  if (!current) return '—'
  const matched = stepViews.value.find((step) => step.key === current.stage)
  return matched?.label || current.stage || '—'
})

const progress = computed<Record<string, unknown>>(() => {
  const raw = run.value?.progress
  return raw && typeof raw === 'object' ? raw : {}
})

function progressNum(key: string): number | null {
  const value = progress.value[key]
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

const progressMessage = computed(() => {
  const value = progress.value.message
  return typeof value === 'string' ? value.trim() : ''
})

const progressHint = computed(() => {
  if (progressMessage.value) return progressMessage.value
  if (run.value?.status === 'waiting') {
    return '缺少转录或视频素材，已进入补料等待；补料完成后会自动继续。'
  }
  return ''
})

const progressStats = computed(() => {
  const items: { label: string; value: string; warn?: boolean }[] = []
  const worksTotal = progressNum('works_total')
  const cardsDone = progressNum('cards_done')
  const cardsFailed = progressNum('cards_failed')
  if (worksTotal !== null || cardsDone !== null) {
    const total = worksTotal ?? run.value?.corpus?.works?.length ?? 0
    items.push({
      label: isArticle.value ? '文章卡片' : '作品卡片',
      value: `${cardsDone ?? 0} / ${total}`,
    })
  }
  if (cardsFailed !== null && cardsFailed > 0) {
    items.push({ label: '卡片失败', value: String(cardsFailed), warn: true })
  }
  const pillarsTotal = progressNum('pillars_total')
  const pillarIndex = progressNum('pillar_index')
  if (pillarsTotal !== null) {
    items.push({ label: '栏目', value: `${pillarIndex ?? 0} / ${pillarsTotal}` })
  }
  const questions = progressNum('questions')
  if (questions !== null) items.push({ label: '多视角问题', value: String(questions) })
  const issuesHard = progressNum('issues_hard')
  const issuesSoft = progressNum('issues_soft')
  if (issuesHard !== null || issuesSoft !== null) {
    items.push({
      label: '校验问题',
      value: `硬 ${issuesHard ?? 0} / 提示 ${issuesSoft ?? 0}`,
      warn: (issuesHard ?? 0) > 0,
    })
  }
  return items
})

const progressPercent = computed(() => {
  const current = run.value
  if (!current) return 0
  if (current.status === 'done') return 100
  const steps = stepViews.value
  if (!steps.length) return 0
  let idx = steps.findIndex((step) => step.state === 'on' || step.state === 'bad')
  if (idx < 0) idx = steps.findIndex((step) => step.state !== 'done')
  if (idx < 0) return current.status === 'error' ? 100 : 0
  const step = steps[idx]
  let inner = 0
  if (step.key === 'card' || step.key === 'craft') {
    const total = progressNum('works_total')
    if (total && total > 0) inner = Math.min(1, (progressNum('cards_done') ?? 0) / total)
  } else if (step.key === 'pillar') {
    const total = progressNum('pillars_total')
    if (total && total > 0) inner = Math.min(1, (progressNum('pillar_index') ?? 0) / total)
  } else if (step.key === 'global') {
    inner = 0.35
  } else if (step.key === 'finalize') {
    inner = 1
  }
  const percent = ((idx + inner) / steps.length) * 100
  return Math.round(Math.min(99, Math.max(1, percent)))
})

const runAuthorName = computed(
  () =>
    run.value?.author_name ||
    run.value?.author_id ||
    preview.value?.author_name ||
    props.authorName ||
    props.authorId ||
    '作者',
)

// ---------- 导出 ----------
async function exportMarkdown(): Promise<void> {
  if (!run.value) return
  exporting.value = true
  try {
    const blob = await apiDownload(
      'export_run_api_creator_distill_runs__run_id__export_get',
      { run_id: run.value.id },
      { silent: true },
    )
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = `creator-distill-${run.value.track || track.value}-${run.value.id}.md`
    document.body.appendChild(link)
    link.click()
    link.remove()
    window.setTimeout(() => URL.revokeObjectURL(url), 5000)
    ElMessage.success('已导出 Markdown 报告')
  } catch (error) {
    ElMessage.error(apiErrorMessage(error, '导出 Markdown 失败'))
  } finally {
    exporting.value = false
  }
}

// ---------- 视图切换 / 生命周期 ----------
async function backToPreview(): Promise<void> {
  runPolling.stop()
  runSeq += 1
  viewMode.value = 'preview'
  currentRunId.value = null
  run.value = null
  runError.value = ''
  runLoading.value = false
  resetOptions()
  await loadPreview()
}

async function initialize(): Promise<void> {
  runPolling.stop()
  previewSeq += 1
  runSeq += 1
  viewMode.value = 'preview'
  preview.value = null
  previewError.value = ''
  startError.value = ''
  startErrorCode.value = ''
  currentRunId.value = null
  run.value = null
  runError.value = ''
  runLoading.value = false
  cancelling.value = false
  exporting.value = false
  resetOptions()
  if (props.initialRunId) {
    await openRun(props.initialRunId)
  } else {
    await loadPreview()
  }
}

function close(): void {
  visible.value = false
}

watch(
  () => props.modelValue,
  (open, wasOpen) => {
    if (open) {
      void initialize()
    } else {
      runPolling.stop()
      previewSeq += 1
      runSeq += 1
      if (wasOpen) emit('closed')
    }
  },
  { immediate: true },
)
</script>

<style scoped>
.distill-box { width: min(1000px, 100%); }

.distill-head {
  display: flex; align-items: center; gap: var(--sp-3);
  padding: var(--sp-4) var(--sp-5);
  border-bottom: 1px solid var(--line-soft);
}
.distill-head-title { min-width: 0; flex: 1; display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; }
.distill-head-title h2 { margin: 0; font-size: var(--fs-lg); font-weight: 650; letter-spacing: -0.01em; color: var(--ink); }
.distill-head-sub { font-size: var(--fs-xs); color: var(--muted); }

.distill-body { display: flex; flex-direction: column; gap: var(--sp-4); }

.distill-preview,
.distill-run { display: flex; flex-direction: column; gap: var(--sp-4); min-width: 0; }

.distill-preview-head,
.distill-run-head {
  display: flex; align-items: center; justify-content: space-between;
  gap: var(--sp-3); flex-wrap: wrap;
}
.distill-preview-who,
.distill-run-who { display: flex; align-items: center; gap: 10px; min-width: 0; }
.distill-preview-name,
.distill-run-name { font-size: var(--fs-lg); font-weight: 700; color: var(--ink); overflow-wrap: anywhere; }
.distill-preview-sub,
.distill-run-sub { font-size: var(--fs-xs); color: var(--muted); margin-top: 2px; }

.distill-loading {
  padding: var(--sp-6) 0;
  text-align: center;
  font-size: var(--fs-sm);
  color: var(--muted);
}

.distill-alert {
  padding: 10px 12px;
  border: 1px solid var(--line);
  background: var(--surface-2);
}
.distill-alert.warn { border-color: color-mix(in oklab, var(--warn) 45%, var(--line)); background: var(--warn-soft); }
.distill-alert.bad { border-color: color-mix(in oklab, var(--danger) 38%, var(--line)); background: var(--danger-soft); }
.distill-alert-body { display: flex; flex-direction: column; gap: 6px; }
.distill-alert-title { font-size: var(--fs-md); font-weight: 700; color: var(--ink); }
.distill-alert-text { font-size: var(--fs-sm); color: var(--ink-2); line-height: 1.6; overflow-wrap: anywhere; }
.distill-alert-meta { font-size: var(--fs-xs); color: var(--muted); }
.distill-alert-actions { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
.distill-alert-actions a { text-decoration: none; }

.distill-model-list { display: flex; flex-wrap: wrap; gap: 6px; }
.distill-model {
  padding: 2px 7px;
  border: 1px solid var(--line);
  background: var(--surface);
  font-size: var(--fs-xs); color: var(--ink-2);
}
.distill-model.ok { border-color: color-mix(in oklab, var(--ok) 40%, var(--line)); color: var(--ok); }
.distill-model.bad { border-color: color-mix(in oklab, var(--danger) 38%, var(--line)); color: var(--danger); }

.distill-lastrun {
  display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
  padding: 8px 10px;
  border: 1px solid var(--line-soft);
  background: var(--surface-2);
  font-size: var(--fs-sm); color: var(--ink-2);
}

.distill-options {
  display: flex; flex-direction: column;
  border: 1px solid var(--line);
  background: var(--surface);
}
.distill-option-row {
  display: flex; align-items: center; justify-content: space-between; gap: 12px;
  padding: 9px 12px;
  border-bottom: 1px solid var(--line-soft);
}
.distill-option-row:last-of-type { border-bottom: 0; }
.distill-option-copy { display: flex; flex-direction: column; gap: 1px; min-width: 0; }
.distill-option-label { font-size: var(--fs-sm); font-weight: 650; color: var(--ink); }
.distill-option-hint { font-size: var(--fs-xs); color: var(--muted); }
.distill-select { width: 168px; flex: none; }
.distill-max { width: 112px; flex: none; }
.distill-fixed { font-size: var(--fs-sm); color: var(--ink-2); flex: none; }
.distill-refreshing { padding: 6px 12px; font-size: var(--fs-xs); color: var(--muted); border-top: 1px solid var(--line-soft); }

.distill-block {
  display: flex; flex-direction: column; gap: 10px;
  padding: 12px;
  border: 1px solid var(--line);
  background: var(--surface);
}
.distill-block-head { display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; }
.distill-block-head h3 { margin: 0; font-size: var(--fs-md); font-weight: 700; color: var(--ink); }
.distill-block-sub { font-size: var(--fs-xs); color: var(--muted); }

.distill-metrics {
  display: grid; grid-template-columns: repeat(6, minmax(0, 1fr));
  border: 1px solid var(--line-soft);
  background: var(--surface-2);
}
.distill-metric {
  display: flex; flex-direction: column; gap: 1px;
  padding: 7px 9px;
  border-right: 1px solid var(--line-soft);
}
.distill-metric:last-child { border-right: 0; }
.distill-metric.accent { background: var(--accent-soft); }
.distill-metric.warn { background: var(--warn-soft); }
.distill-metric-num { font-family: var(--font-mono); font-size: var(--fs-lg); font-weight: 700; color: var(--ink); line-height: 1.2; }
.distill-metric.accent .distill-metric-num { color: var(--accent); }
.distill-metric-label { font-size: var(--fs-xs); color: var(--muted); }

.distill-estimate { font-size: var(--fs-sm); color: var(--ink-2); line-height: 1.6; }
.distill-fp { font-family: var(--font-mono); font-size: var(--fs-xs); color: var(--muted); overflow-wrap: anywhere; }
.distill-blockers { display: flex; flex-wrap: wrap; gap: 6px; }

.distill-works { display: flex; flex-direction: column; gap: 6px; }
.distill-works-head { font-size: var(--fs-xs); font-weight: 700; color: var(--muted); }
.distill-work-list {
  list-style: none; margin: 0; padding: 0;
  display: flex; flex-direction: column; gap: 5px;
  max-height: 210px; overflow: auto;
}
.distill-work {
  display: flex; align-items: baseline; gap: 7px; flex-wrap: wrap;
  padding: 5px 7px;
  border: 1px solid var(--line-soft);
  background: var(--surface-2);
}
.distill-work-title { font-size: var(--fs-sm); font-weight: 600; color: var(--ink); overflow-wrap: anywhere; }
.distill-work-meta { font-size: var(--fs-xs); color: var(--muted); overflow-wrap: anywhere; }

.distill-excluded { border: 1px solid var(--line-soft); background: var(--surface); }
.distill-excluded-summary { cursor: pointer; padding: 7px 9px; font-size: var(--fs-sm); font-weight: 600; color: var(--ink-2); }
.distill-excluded .distill-work-list { padding: 0 8px 8px; }

.distill-progress { display: flex; flex-direction: column; gap: 10px; }
.distill-progress-head { display: flex; align-items: baseline; justify-content: space-between; gap: 10px; }
.distill-progress-stage { font-size: var(--fs-lg); font-weight: 700; color: var(--ink); }
.distill-progress-percent { font-family: var(--font-mono); font-size: var(--fs-md); color: var(--muted); }
.distill-bar { height: 10px; border: 1px solid var(--ink); background: var(--surface-2); }
.distill-bar i { display: block; height: 100%; background: var(--accent); transition: width .25s ease-out; }
.distill-bar.bad i { background: var(--danger); }
.distill-progress-msg { font-size: var(--fs-md); color: var(--ink-2); line-height: 1.6; overflow-wrap: anywhere; }

.distill-steps { display: flex; flex-wrap: wrap; gap: 6px; }
.distill-step {
  display: inline-flex; align-items: center; gap: 6px;
  padding: 4px 8px;
  border: 1px solid var(--line-soft);
  background: var(--surface-2);
  font-size: var(--fs-xs); color: var(--muted);
}
.distill-step-dot { width: 7px; height: 7px; background: var(--line); flex: none; }
.distill-step-label { line-height: 1.2; }
.distill-step.done { color: var(--ink-2); border-color: var(--line); }
.distill-step.done .distill-step-dot { background: var(--ok); }
.distill-step.on { color: var(--accent); border-color: var(--accent-line); background: var(--accent-soft); font-weight: 700; }
.distill-step.on .distill-step-dot { background: var(--accent); }
.distill-step.bad { color: var(--danger); border-color: color-mix(in oklab, var(--danger) 38%, var(--line)); background: var(--danger-soft); font-weight: 700; }
.distill-step.bad .distill-step-dot { background: var(--danger); }

.distill-progress-stats {
  display: flex; flex-wrap: wrap; gap: 8px;
}
.distill-pstat {
  display: flex; flex-direction: column; gap: 1px;
  min-width: 96px; padding: 6px 9px;
  border: 1px solid var(--line-soft);
  background: var(--surface-2);
}
.distill-pstat.warn { border-color: color-mix(in oklab, var(--warn) 45%, var(--line)); background: var(--warn-soft); }
.distill-pstat-num { font-family: var(--font-mono); font-size: var(--fs-md); font-weight: 700; color: var(--ink); }
.distill-pstat-label { font-size: var(--fs-xs); color: var(--muted); }

.distill-poll-note { display: flex; align-items: center; gap: 6px; font-size: var(--fs-xs); color: var(--muted); }

.distill-terminal { display: flex; flex-direction: column; gap: var(--sp-3); }
.distill-report-wrap { min-width: 0; }

.distill-foot { flex-wrap: wrap; align-items: center; }
.distill-foot-note {
  margin-right: auto;
  font-size: var(--fs-xs); color: var(--muted);
}

@media (max-width: 720px) {
  .distill-metrics { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .distill-metric { border-bottom: 1px solid var(--line-soft); }
  .distill-option-row { align-items: flex-start; flex-direction: column; }
  .distill-select, .distill-max { width: 100%; }
}
</style>
