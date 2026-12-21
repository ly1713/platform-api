<template>
  <div class="rp-report">
    <!-- 报告头部 -->
    <section class="rp-summary">
      <div class="rp-summary-main">
        <div class="rp-eyebrow">博主蒸馏报告 · {{ track === 'article' ? '文章轨' : '视频轨' }}</div>
        <div class="rp-title-row">
          <PlatformMark :platform="run.platform" :show-label="false" size="md" />
          <h2 class="rp-title">{{ authorName }}</h2>
          <span class="ui-badge" :class="distillStatusType(run.status)">{{ distillStatusText(run.status) }}</span>
        </div>
        <div class="rp-meta">
          <span>运行 #{{ run.id }}</span>
          <span>完成于 {{ formatDateTime(run.finished_at) }}</span>
          <span>契约 {{ contractVersion }}</span>
          <span v-if="modelName">模型 {{ modelName }}</span>
        </div>
      </div>
      <div class="rp-summary-side">
        <div class="rp-confidence">
          <span class="rp-confidence-num">{{ confidenceText }}</span>
          <span class="rp-confidence-label">总体置信度</span>
        </div>
        <div class="rp-summary-chips">
          <span class="ui-badge" :class="hardIssues.length ? 'bad' : 'ok'">
            {{ hardIssues.length ? `硬问题 ${hardIssues.length}` : '校验通过' }}
          </span>
          <span v-if="softIssues.length" class="ui-badge warn">提示 {{ softIssues.length }}</span>
          <span class="ui-badge">证据 {{ evidenceIndex.length }} 条</span>
          <span class="ui-badge">作品 {{ workList.length }} 条</span>
        </div>
      </div>
    </section>

    <details v-if="usageRows.length" class="rp-usage">
      <summary class="rp-usage-summary">
        模型调用与用量：{{ usageTotals.calls }} 次 · {{ usageTotals.total_tokens }} tokens
      </summary>
      <ul class="rp-usage-list">
        <li v-for="u in usageRows" :key="u.op" class="rp-usage-item">
          <code>{{ u.label }}</code>
          <span>{{ u.calls }} 次</span>
          <span>prompt {{ u.prompt_tokens }}</span>
          <span>completion {{ u.completion_tokens }}</span>
          <span>合计 {{ u.total_tokens }}</span>
        </li>
      </ul>
    </details>

    <!-- 校验状态与上次对比 -->
    <section class="ui-panel rp-block">
      <div class="ui-panel-head">
        <h2>校验与变更</h2>
        <span class="ui-badge" :class="hardIssues.length ? 'bad' : 'ok'">
          {{ hardIssues.length ? `硬问题 ${hardIssues.length}` : '无硬问题' }}
        </span>
        <span v-if="softIssues.length" class="ui-badge warn">提示 {{ softIssues.length }}</span>
        <span class="ui-badge" :class="{ acc: repairUsed }">修复调用：{{ repairUsed ? '已使用' : '未使用' }}</span>
      </div>
      <div class="ui-panel-body rp-validation-body">
        <p v-if="!issues.length" class="rp-muted">校验通过：没有硬问题或提示。</p>
        <div v-if="issues.length" class="rp-issues">
          <div
            v-for="(issue, idx) in visibleIssues"
            :key="idx"
            class="rp-issue"
            :class="{ hard: issue.level === 'hard' }"
          >
            <span class="rp-issue-level">{{ issue.level === 'hard' ? '严重' : '提示' }}</span>
            <code class="rp-issue-code">{{ text(issue.code) || 'issue' }}</code>
            <span class="rp-issue-msg">{{ text(issue.message) || '—' }}</span>
          </div>
          <p v-if="issues.length > visibleIssues.length" class="rp-muted">
            另有 {{ issues.length - visibleIssues.length }} 条未展开。
          </p>
        </div>
        <div v-if="diffHasContent || priorRunId" class="rp-diff">
          <h3 class="rp-sub-title">
            与上次完成运行相比
            <span v-if="priorRunId" class="rp-prior">（基线 #{{ priorRunId }}）</span>
          </h3>
          <template v-if="diffHasContent">
            <div v-if="diffAddedWorks.length" class="rp-diff-row">
              <span class="rp-diff-label">新增作品</span>
              <span class="rp-diff-values">
                <span v-for="w in diffAddedWorks" :key="w.id" class="rp-diff-chip">{{ w.label }}</span>
              </span>
            </div>
            <div v-if="diffRemovedWorks.length" class="rp-diff-row">
              <span class="rp-diff-label">移出作品</span>
              <span class="rp-diff-values">
                <span v-for="w in diffRemovedWorks" :key="w.id" class="rp-diff-chip">{{ w.label }}</span>
              </span>
            </div>
            <div v-if="diffAddedPillars.length" class="rp-diff-row">
              <span class="rp-diff-label">新增栏目</span>
              <span class="rp-diff-values">
                <span v-for="p in diffAddedPillars" :key="p" class="rp-diff-chip">{{ p }}</span>
              </span>
            </div>
            <div v-if="diffRemovedPillars.length" class="rp-diff-row">
              <span class="rp-diff-label">移除栏目</span>
              <span class="rp-diff-values">
                <span v-for="p in diffRemovedPillars" :key="p" class="rp-diff-chip">{{ p }}</span>
              </span>
            </div>
            <div v-if="statChanges.length" class="rp-diff-row">
              <span class="rp-diff-label">数字变化</span>
              <span class="rp-diff-values">
                <span v-for="s in statChanges" :key="s.id" class="rp-diff-chip">
                  {{ s.label }}：{{ s.before }} → {{ s.after }}
                </span>
              </span>
            </div>
          </template>
          <p v-else class="rp-muted">与上次完成运行相比，没有结构化差异。</p>
        </div>
      </div>
    </section>

    <!-- 不确定性与数据盲区 -->
    <section v-if="uncertainties.length" class="ui-panel rp-block">
      <div class="ui-panel-head">
        <h2>不确定性与数据盲区</h2>
        <span class="hint">{{ uncertainties.length }} 条</span>
      </div>
      <div class="ui-panel-body">
        <ul class="rp-uncertain-list">
          <li v-for="(u, idx) in uncertainties" :key="idx" class="rp-uncertain">{{ u }}</li>
        </ul>
      </div>
    </section>

    <!-- 账号定位 -->
    <section class="ui-panel rp-block">
      <div class="ui-panel-head">
        <h2>账号定位与人设</h2>
        <span v-if="overviewInsufficient" class="ui-badge warn">证据不足</span>
      </div>
      <div class="ui-panel-body rp-overview-body">
        <dl class="rp-overview-grid">
          <div v-for="f in overviewFields" :key="f.key" class="rp-overview-row">
            <dt class="rp-overview-label">{{ f.label }}</dt>
            <dd class="rp-overview-value">{{ f.value || '—' }}</dd>
          </div>
        </dl>
        <CreatorDistillEvidenceList
          :evidence="overviewEvidence"
          :work-map="workMap"
          :track="track"
          @navigate="emit('navigate')"
        />
      </div>
    </section>

    <!-- 栏目方法论 -->
    <template v-if="pillarViews.length">
      <h2 class="rp-part-title">内容栏目方法论</h2>
      <div class="rp-pillar-list">
        <article v-for="pillar in pillarViews" :key="pillar.key" class="ui-panel rp-block">
          <div class="ui-panel-head">
            <div class="rp-pillar-title">
              <span class="rp-pillar-idx">{{ pillar.index }}</span>
              <h2>{{ pillar.name }}</h2>
              <span v-if="pillar.pillarId" class="rp-pillar-id">{{ pillar.pillarId }}</span>
            </div>
            <span v-if="pillar.insufficient" class="ui-badge warn">证据不足</span>
          </div>
          <div class="ui-panel-body rp-pillar-body">
            <div v-if="pillar.summary" class="rp-pillar-summary">{{ pillar.summary }}</div>
            <div v-if="pillar.whenToUse.length" class="rp-when-list">
              <span class="rp-when-list-label">适用场景</span>
              <span v-for="(w, wi) in pillar.whenToUse" :key="wi" class="rp-tag">{{ w }}</span>
            </div>
            <div class="rp-sections">
              <CreatorDistillSection
                v-for="s in pillar.sections"
                :key="s.key"
                :title="s.label"
                :section="s.section"
                :work-map="workMap"
                :track="track"
                :stat-labels="statLabels"
                @navigate="emit('navigate')"
              />
            </div>
            <div v-if="pillar.answers.length" class="rp-answers">
              <h3 class="rp-answers-title">多视角问答</h3>
              <ul class="rp-qa-list">
                <li v-for="(a, ai) in pillar.answers" :key="ai" class="rp-qa">
                  <div class="rp-qa-q">
                    <span class="rp-qa-persp">{{ text(a.perspective) || '视角' }}</span>
                    <span>{{ text(a.question) }}</span>
                  </div>
                  <p class="rp-qa-a">{{ text(a.answer) }}</p>
                  <CreatorDistillEvidenceList
                    :evidence="a.evidence"
                    :work-map="workMap"
                    :track="track"
                    @navigate="emit('navigate')"
                  />
                </li>
              </ul>
            </div>
          </div>
        </article>
      </div>
    </template>

    <!-- 全局方法论 -->
    <section v-if="globalSections.length" class="ui-panel rp-block">
      <div class="ui-panel-head">
        <h2>全局方法论</h2>
        <span class="hint">跨栏目可复用的打法</span>
      </div>
      <div class="ui-panel-body rp-sections">
        <CreatorDistillSection
          v-for="g in globalSections"
          :key="g.key"
          :title="g.label"
          :section="g.section"
          :work-map="workMap"
          :track="track"
          :stat-labels="statLabels"
          @navigate="emit('navigate')"
        />
      </div>
    </section>

    <!-- 文章轨：语言指纹 -->
    <section v-if="track === 'article' && hasFingerprint" class="ui-panel rp-block">
      <div class="ui-panel-head">
        <h2>语言指纹</h2>
        <span v-if="fingerprint.insufficient_evidence" class="ui-badge warn">证据不足</span>
      </div>
      <div class="ui-panel-body rp-lang-body">
        <dl class="rp-fp-grid">
          <div v-for="f in fingerprintFields" :key="f.key" class="rp-fp-row">
            <dt>{{ f.label }}</dt>
            <dd>{{ f.value || '—' }}</dd>
          </div>
        </dl>
        <div v-if="catchphrases.length" class="rp-catch-list">
          <div class="rp-catch-label">口头禅 / 高频句式</div>
          <ul class="rp-catch-items">
            <li v-for="(c, ci) in catchphrases" :key="ci" class="rp-catch">
              <span class="rp-catch-text">「{{ text(c.text) }}」</span>
              <span class="rp-catch-meta">
                {{ workLabelOf(c.work_id) }}
                <template v-if="charRange(c)"> · {{ charRange(c) }}</template>
              </span>
            </li>
          </ul>
        </div>
        <CreatorDistillEvidenceList
          :evidence="fingerprint.evidence"
          :work-map="workMap"
          :track="track"
          @navigate="emit('navigate')"
        />
      </div>
    </section>

    <!-- 文章轨：金句库 -->
    <section v-if="track === 'article' && quoteLibrary.length" class="ui-panel rp-block">
      <div class="ui-panel-head">
        <h2>金句库</h2>
        <span class="hint">{{ quoteLibrary.length }} 条</span>
      </div>
      <div class="ui-panel-body">
        <ul class="rp-quote-list">
          <li v-for="(q, qi) in quoteLibrary" :key="qi" class="rp-quote-item">
            <div class="rp-quote-text">「{{ text(q.text) }}」</div>
            <div class="rp-quote-meta">
              <router-link
                v-if="assetIdOfWork(q.work_id)"
                class="rp-quote-link"
                :to="{ path: '/assets', query: { asset_id: assetIdOfWork(q.work_id) } }"
                @click="emit('navigate')"
              >
                {{ workLabelOf(q.work_id) }}
              </router-link>
              <span v-else class="rp-quote-work">{{ workLabelOf(q.work_id) }}</span>
              <span v-if="charRange(q)" class="rp-quote-range">{{ charRange(q) }}</span>
              <span v-if="text(q.why)" class="rp-quote-why">{{ text(q.why) }}</span>
            </div>
          </li>
        </ul>
      </div>
    </section>

    <!-- 后端确定性统计 -->
    <section v-if="statsRows.length" class="ui-panel rp-block">
      <div class="ui-panel-head">
        <h2>后端确定性统计</h2>
        <span class="hint">{{ statsRows.length }} 项</span>
      </div>
      <div class="ui-panel-body rp-pad-0">
        <div class="ui-table-scroll">
          <table class="ui-table">
            <thead>
              <tr>
                <th>统计</th>
                <th class="num">值</th>
                <th>说明</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(s, si) in statsRows" :key="s.id || si">
                <td class="strong">
                  {{ s.label }}
                  <div class="rp-stat-id">{{ s.id }}</div>
                </td>
                <td class="num">{{ statDisplay(s) }}</td>
                <td class="rp-stat-note">{{ s.note || '—' }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- 覆盖审计 -->
    <section class="ui-panel rp-block">
      <div class="ui-panel-head">
        <h2>覆盖审计</h2>
        <span class="rp-hash">语料指纹 <code>{{ corpusHash || '—' }}</code></span>
      </div>
      <div class="ui-panel-body rp-cover-body">
        <div class="rp-cover-meta">
          <span>时间窗：{{ windowText }}</span>
          <span>平台：{{ platformLabel(run.platform) }}</span>
          <span>作者：{{ authorName }}</span>
        </div>
        <div class="rp-cover-grid">
          <div
            v-for="c in coverageItems"
            :key="c.key"
            class="rp-cover-item"
            :class="{ warn: c.warn, accent: c.accent }"
          >
            <span class="rp-cover-num">{{ c.value }}</span>
            <span class="rp-cover-label">{{ c.label }}</span>
          </div>
        </div>
        <div v-if="failedWorks.length" class="rp-failed">
          <h3 class="rp-sub-title">失败作品（{{ failedWorks.length }} 条）</h3>
          <ul class="rp-plain-list">
            <li v-for="w in failedWorks" :key="w.content_id">
              {{ workTitle(w) }}：{{ w.error || '处理失败' }}
            </li>
          </ul>
        </div>
        <details v-if="workList.length" class="rp-subdetails" :open="workList.length <= 5">
          <summary class="rp-subsummary">纳入作品（{{ workList.length }} 条）</summary>
          <ul class="rp-work-list">
            <li v-for="w in workList" :key="w.content_id" class="rp-work-item">
              <div class="rp-work-head">
                <span class="rp-work-title">{{ workTitle(w) }}</span>
                <span
                  class="ui-badge"
                  :class="{
                    bad: w.status === 'failed' || w.status === 'missing_media',
                    warn: w.status === 'need_transcribe',
                    ok: w.status === 'ready',
                  }"
                >
                  {{ workStatusText(w.status) }}
                </span>
              </div>
              <div class="rp-work-meta">
                <span v-if="workMeta(w)">{{ workMeta(w) }}</span>
                <span v-if="w.error" class="rp-work-error">{{ w.error }}</span>
              </div>
            </li>
          </ul>
        </details>
        <details v-if="excludedReasons.length" class="rp-subdetails" :open="excludedReasons.length <= 5">
          <summary class="rp-subsummary">排除 / 未纳入（{{ excludedReasons.length }} 条）</summary>
          <ul class="rp-plain-list">
            <li v-for="(ex, ei) in excludedReasons" :key="ei">
              <strong>{{ ex.title || `作品#${ex.content_id}` }}</strong>：{{ ex.reason || '不纳入' }}
            </li>
          </ul>
        </details>
      </div>
    </section>

    <!-- 证据索引 -->
    <details class="ui-panel rp-block rp-evidence-index">
      <summary class="rp-details-summary">证据索引（{{ evidenceIndex.length }} 条）</summary>
      <div class="ui-panel-body">
        <CreatorDistillEvidenceList
          v-if="evidenceIndex.length"
          :evidence="evidenceIndex"
          :work-map="workMap"
          :track="track"
          @navigate="emit('navigate')"
        />
        <p v-else class="rp-muted">（无）</p>
      </div>
    </details>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import PlatformMark from './PlatformMark.vue'
import CreatorDistillEvidenceList from './CreatorDistillEvidenceList.vue'
import CreatorDistillSection from './CreatorDistillSection.vue'
import { platformLabel } from '../brand/platforms'
import type { CreatorDistillRunDetailOut, CreatorDistillWorkOut } from '../api.generated'
import {
  distillStatusText,
  distillStatusType,
  formatDuration,
  type DistillWorkMeta,
} from '../utils/creatorDistill'
import { formatDate, formatDateTime } from '../utils/time'

const props = defineProps<{ run: CreatorDistillRunDetailOut }>()
const emit = defineEmits<{ (e: 'navigate'): void }>()

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {}
}

function asRecords(value: unknown): Record<string, unknown>[] {
  if (!Array.isArray(value)) return []
  return value.filter(
    (item): item is Record<string, unknown> => Boolean(item) && typeof item === 'object',
  )
}

function text(value: unknown): string {
  return typeof value === 'string' ? value.trim() : ''
}

function stringsOf(value: unknown): string[] {
  if (!Array.isArray(value)) return []
  return value.map((item) => text(item)).filter(Boolean)
}

interface SectionSpec {
  key: string
  label: string
}

const VIDEO_PILLAR_SECTIONS: SectionSpec[] = [
  { key: 'selection_rules', label: '选题规则' },
  { key: 'hook_templates', label: '钩子模板' },
  { key: 'structure_templates', label: '结构模板' },
  { key: 'shot_editing_templates', label: '镜头与剪辑模板' },
  { key: 'sound_packaging_templates', label: '声音与包装模板' },
  { key: 'cta_templates', label: 'CTA 模板' },
  { key: 'boundaries', label: '边界与反例' },
]

const ARTICLE_PILLAR_SECTIONS: SectionSpec[] = [
  { key: 'selection_rules', label: '选题规则' },
  { key: 'title_patterns', label: '标题模式' },
  { key: 'opening_moves', label: '开头动作' },
  { key: 'structure_templates', label: '结构模板' },
  { key: 'argumentation_habits', label: '论证与素材习惯' },
  { key: 'language_habits', label: '语言风格习惯' },
  { key: 'cta_moves', label: 'CTA 与转化' },
  { key: 'boundaries', label: '边界与反例' },
]

const VIDEO_GLOBAL_SECTIONS: SectionSpec[] = [
  { key: 'signature_moves', label: '招牌动作与记忆点' },
  { key: 'title_cover_formula', label: '标题与封面公式' },
  { key: 'opening_hook_library', label: '开场钩子库' },
  { key: 'narrative_templates', label: '叙事结构模板' },
  { key: 'shot_language', label: '镜头语言' },
  { key: 'editing_rules', label: '剪辑规则' },
  { key: 'transition_rules', label: '转场规则' },
  { key: 'sound_rules', label: '声音与音乐规则' },
  { key: 'packaging_rules', label: '包装与字幕规则' },
  { key: 'pacing_retention', label: '节奏与留存（推断）' },
  { key: 'audience_psychology', label: '受众心理' },
  { key: 'monetization_cta', label: 'CTA 与变现' },
  { key: 'replication_sop', label: '复刻 SOP' },
  { key: 'boundaries', label: '边界与反例' },
  { key: 'contradictions_or_counterexamples', label: '矛盾与反例' },
  { key: 'what_would_change', label: '什么会推翻结论' },
]

const ARTICLE_GLOBAL_SECTIONS: SectionSpec[] = [
  { key: 'column_matrix', label: '栏目与选题矩阵' },
  { key: 'title_library', label: '标题库' },
  { key: 'opening_templates', label: '开头模板' },
  { key: 'structure_templates', label: '结构模板' },
  { key: 'argumentation_habits', label: '论证与素材习惯' },
  { key: 'image_layout_rules', label: '配图与排版规范' },
  { key: 'cta_monetization', label: 'CTA 与转化' },
  { key: 'replication_sop', label: '复刻 SOP' },
  { key: 'boundaries', label: '边界与盲区' },
  { key: 'blind_spots', label: '盲区与未覆盖' },
  { key: 'contradictions', label: '矛盾与反例' },
  { key: 'what_would_change', label: '什么会推翻结论' },
]

const OVERVIEW_VIDEO: { key: string; label: string }[] = [
  { key: 'positioning', label: '账号定位' },
  { key: 'audience', label: '目标受众' },
  { key: 'promise', label: '价值承诺' },
  { key: 'platform_fit', label: '平台适配' },
]

const OVERVIEW_ARTICLE: { key: string; label: string }[] = [
  { key: 'positioning', label: '账号定位' },
  { key: 'reader_persona', label: '读者画像' },
  { key: 'promise', label: '价值承诺' },
]

const FINGERPRINT_FIELDS: { key: string; label: string }[] = [
  { key: 'tone', label: '语气' },
  { key: 'person', label: '人称' },
  { key: 'sentence_habit', label: '句长与节奏' },
  { key: 'rhetoric', label: '修辞' },
]

const OPERATION_LABELS: Record<string, string> = {
  creator_distill_card: '文章卡片',
  creator_distill_video_card: '视频卡片',
  creator_distill_cluster: '栏目划分',
  creator_distill_pillar: '栏目方法论',
  creator_distill_pillar_probe: '栏目探针',
  creator_distill_global: '全局方法论',
  creator_distill_repair: '校验修复',
  video_craft: '视频工艺拆解',
  video_craft_repair: '视频工艺修复',
}

const track = computed(() => props.run.track || 'video')
const report = computed(() => asRecord(props.run.report))
const authorName = computed(() => text(props.run.author_name) || text(props.run.author_id) || '未知作者')
const contractVersion = computed(
  () => text(report.value.contract_version) || text(props.run.contract_version) || '—',
)
const modelName = computed(() => text(props.run.model) || text(report.value.produced_by))

const overview = computed(() => asRecord(report.value.overview))
const overviewEvidence = computed(() => overview.value.evidence)
const overviewInsufficient = computed(() => Boolean(overview.value.insufficient_evidence))
const overviewFields = computed(() => {
  const spec = track.value === 'article' ? OVERVIEW_ARTICLE : OVERVIEW_VIDEO
  return spec.map((field) => ({ ...field, value: text(overview.value[field.key]) }))
})

const uncertainties = computed(() => stringsOf(report.value.uncertainties))
const evidenceIndex = computed(() =>
  Array.isArray(report.value.evidence_index) ? report.value.evidence_index : [],
)
const confidence = computed<number | null>(() => {
  const value = report.value.confidence
  return typeof value === 'number' && Number.isFinite(value) ? value : null
})
const confidenceText = computed(() =>
  confidence.value === null ? '—' : String(Number(confidence.value.toFixed(2))),
)

const workList = computed<CreatorDistillWorkOut[]>(() => {
  const works = props.run.corpus?.works
  return Array.isArray(works) ? works : []
})
const workMap = computed<Record<number, DistillWorkMeta>>(() => {
  const map: Record<number, DistillWorkMeta> = {}
  for (const work of workList.value) {
    if (typeof work.content_id === 'number') {
      map[work.content_id] = {
        title: work.title,
        asset_id: work.asset_id,
        status: work.status,
        error: work.error,
        duration_sec: work.duration_sec,
        chars: work.chars,
      }
    }
  }
  return map
})
const excludedReasons = computed(() => {
  const rows = props.run.corpus?.excluded_reasons
  return Array.isArray(rows) ? rows : []
})
const failedWorks = computed(() => workList.value.filter((w) => w.status === 'failed'))

// ---------- 校验与差异 ----------
const validation = computed(() => asRecord(props.run.validation))
const issues = computed(() => asRecords(validation.value.issues))
const hardIssues = computed(() => issues.value.filter((issue) => issue.level === 'hard'))
const softIssues = computed(() => issues.value.filter((issue) => issue.level !== 'hard'))
const visibleIssues = computed(() => issues.value.slice(0, 40))
const repairUsed = computed(() => Boolean(validation.value.repair_used))
const diff = computed(() => {
  const top = props.run.diff
  return asRecord(top ?? validation.value.diff)
})
const prior = computed(() => asRecord(props.run.prior_snapshot))
const priorRunId = computed<number | null>(() => {
  const fromSnapshot = prior.value.run_id
  if (typeof fromSnapshot === 'number' && Number.isFinite(fromSnapshot)) return fromSnapshot
  const parent = props.run.parent_run_id
  return typeof parent === 'number' && Number.isFinite(parent) ? parent : null
})

function workByIdLabel(raw: unknown): string {
  const id = Number(raw)
  if (Number.isFinite(id)) {
    const title = workMap.value[id]?.title
    if (typeof title === 'string' && title.trim()) return `《${title.trim()}》`
  }
  return `作品#${String(raw)}`
}

function diffWorkList(raw: unknown): { id: string; label: string }[] {
  if (!Array.isArray(raw)) return []
  return raw.map((item) => ({ id: String(item), label: workByIdLabel(item) }))
}

const diffAddedWorks = computed(() => diffWorkList(diff.value.added_works))
const diffRemovedWorks = computed(() => diffWorkList(diff.value.removed_works))
const diffAddedPillars = computed(() => stringsOf(diff.value.added_pillars))
const diffRemovedPillars = computed(() => stringsOf(diff.value.removed_pillars))
const diffHasContent = computed(
  () =>
    diffAddedWorks.value.length > 0 ||
    diffRemovedWorks.value.length > 0 ||
    diffAddedPillars.value.length > 0 ||
    diffRemovedPillars.value.length > 0 ||
    statChanges.value.length > 0,
)

function statValueText(value: unknown): string {
  if (value === null || value === undefined) return '—'
  if (typeof value === 'number') {
    return Number.isInteger(value) ? String(value) : String(Number(value.toFixed(3)))
  }
  if (typeof value === 'boolean') return value ? '是' : '否'
  if (typeof value === 'string') return value
  try {
    return JSON.stringify(value)
  } catch {
    return String(value)
  }
}

// ---------- 统计 ----------
interface StatRow {
  id: string
  label: string
  unit: string
  note: string
  available: boolean
  value: unknown
}

const statsRows = computed<StatRow[]>(() =>
  asRecords(report.value.stats).map((stat) => {
    const id = text(stat.id)
    const value = stat.value
    const available =
      stat.available === undefined ? value !== null && value !== undefined : Boolean(stat.available)
    return {
      id,
      label: text(stat.label) || id,
      unit: text(stat.unit),
      note: text(stat.note),
      available,
      value,
    }
  }),
)
const statLabels = computed<Record<string, string>>(() => {
  const map: Record<string, string> = {}
  for (const row of statsRows.value) {
    if (row.id) map[row.id] = row.label
  }
  return map
})
const statChanges = computed(() => {
  const raw = asRecord(diff.value.stat_changes)
  return Object.entries(raw).map(([id, change]) => {
    const values = asRecord(change)
    return {
      id,
      label: statLabels.value[id] || id,
      before: statValueText(values.before),
      after: statValueText(values.after),
    }
  })
})

function statDisplay(row: StatRow): string {
  if (!row.available) return '不可得'
  const base = statValueText(row.value)
  return row.unit ? `${base} ${row.unit}` : base
}

// ---------- 栏目标题与章节 ----------
interface PillarView {
  index: string
  key: string
  name: string
  pillarId: string
  summary: string
  whenToUse: string[]
  sections: { key: string; label: string; section: unknown }[]
  answers: Record<string, unknown>[]
  insufficient: boolean
}

function sectionsOf(
  pillar: Record<string, unknown>,
  spec: SectionSpec[],
): { key: string; label: string; section: unknown }[] {
  const raw = asRecord(pillar.sections)
  const out = spec.map((item) => ({ ...item, section: raw[item.key] }))
  const known = new Set(spec.map((item) => item.key))
  for (const key of Object.keys(raw)) {
    if (!known.has(key)) out.push({ key, label: key, section: raw[key] })
  }
  return out
}

const pillarViews = computed<PillarView[]>(() => {
  const spec = track.value === 'article' ? ARTICLE_PILLAR_SECTIONS : VIDEO_PILLAR_SECTIONS
  return asRecords(report.value.pillars).map((pillar, idx) => {
    const pillarId = text(pillar.pillar_id)
    return {
      index: String(idx + 1).padStart(2, '0'),
      key: pillarId || text(pillar.name) || String(idx),
      name: text(pillar.name) || pillarId || `栏目 ${idx + 1}`,
      pillarId,
      summary: text(pillar.summary),
      whenToUse: stringsOf(pillar.when_to_use),
      sections: sectionsOf(pillar, spec),
      answers: asRecords(pillar.answers),
      insufficient: Boolean(pillar.insufficient_evidence),
    }
  })
})

const globalSections = computed<{ key: string; label: string; section: unknown }[]>(() => {
  const spec = track.value === 'article' ? ARTICLE_GLOBAL_SECTIONS : VIDEO_GLOBAL_SECTIONS
  const source =
    track.value === 'article' ? report.value : asRecord(report.value.global_playbook)
  const out = spec.map((item) => ({ ...item, section: source[item.key] }))
  if (track.value !== 'article') {
    const known = new Set(spec.map((item) => item.key))
    for (const key of Object.keys(source)) {
      if (!known.has(key)) out.push({ key, label: key, section: source[key] })
    }
  }
  return out
})

// ---------- 文章轨语言指纹 / 金句库 ----------
const fingerprint = computed(() => {
  const raw = asRecord(report.value.language_fingerprint)
  return {
    raw,
    insufficient_evidence: Boolean(raw.insufficient_evidence),
    evidence: raw.evidence,
  }
})
const hasFingerprint = computed(() => Object.keys(fingerprint.value.raw).length > 0)
const fingerprintFields = computed(() =>
  FINGERPRINT_FIELDS.map((field) => ({
    ...field,
    value: text(fingerprint.value.raw[field.key]),
  })),
)
const catchphrases = computed(() => asRecords(fingerprint.value.raw.catchphrases))
const quoteLibrary = computed(() => asRecords(report.value.quote_library))

function workLabelOf(workId: unknown): string {
  const id = Number(workId)
  if (!Number.isFinite(id)) return '作品'
  const title = workMap.value[id]?.title
  return `《${typeof title === 'string' && title.trim() ? title.trim() : `作品#${id}`}》`
}

function assetIdOfWork(workId: unknown): number | null {
  const id = Number(workId)
  if (!Number.isFinite(id)) return null
  const assetId = workMap.value[id]?.asset_id
  return typeof assetId === 'number' && Number.isFinite(assetId) && assetId > 0 ? assetId : null
}

function charRange(obj: Record<string, unknown>): string {
  const startRaw = obj.char_start
  if (typeof startRaw !== 'number' || !Number.isFinite(startRaw)) return ''
  const endRaw = obj.char_end
  const end = typeof endRaw === 'number' && Number.isFinite(endRaw) ? endRaw : null
  return end === null ? `字符 ${startRaw}` : `字符 [${startRaw}, ${end}]`
}

// ---------- 覆盖审计 ----------
const counts = computed<Record<string, number>>(() => {
  const fromCorpus = props.run.corpus?.counts
  if (fromCorpus && typeof fromCorpus === 'object') return fromCorpus
  const fromRun = props.run.counts
  return fromRun && typeof fromRun === 'object' ? (fromRun as Record<string, number>) : {}
})
const corpusWindow = computed(() => {
  const fromCorpus = props.run.corpus?.window
  if (fromCorpus && typeof fromCorpus === 'object') return fromCorpus
  return asRecord(props.run.window)
})
const corpusHash = computed(
  () => text(props.run.corpus?.corpus_hash) || text(props.run.corpus_hash),
)
const windowText = computed(() => {
  const start = text(corpusWindow.value.start)
  const end = text(corpusWindow.value.end)
  if (!start && !end) return '未记录'
  return `${start ? formatDate(start) : '—'} ~ ${end ? formatDate(end) : '—'}`
})

function countOf(key: string): number {
  const value = counts.value[key]
  return typeof value === 'number' && Number.isFinite(value) ? value : 0
}

const coverageItems = computed(() => [
  { key: 'total', label: '总作品', value: countOf('total'), warn: false, accent: false },
  { key: 'deduped', label: '去重后', value: countOf('deduped'), warn: false, accent: false },
  { key: 'excluded', label: '排除', value: countOf('excluded'), warn: false, accent: false },
  { key: 'ready', label: '可用', value: countOf('ready'), warn: false, accent: false },
  {
    key: 'need_transcribe',
    label: '缺转录',
    value: countOf('need_transcribe'),
    warn: countOf('need_transcribe') > 0,
    accent: false,
  },
  {
    key: 'missing_media',
    label: '缺视频',
    value: countOf('missing_media'),
    warn: countOf('missing_media') > 0,
    accent: false,
  },
  {
    key: 'selected',
    label: '抽样纳入',
    value: typeof counts.value.selected === 'number' ? counts.value.selected : workList.value.length,
    warn: false,
    accent: true,
  },
  { key: 'not_sampled', label: '未抽样', value: countOf('not_sampled'), warn: false, accent: false },
])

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

function workMeta(work: CreatorDistillWorkOut): string {
  const parts: string[] = []
  if (work.duration_sec) {
    const duration = formatDuration(work.duration_sec)
    if (duration) parts.push(duration)
  }
  if (work.chars) parts.push(`${work.chars} 字`)
  if (track.value === 'video') {
    if (work.has_craft) parts.push('工艺已拆解')
    else if (work.has_understanding) parts.push('已理解')
    parts.push(work.has_transcript ? '有转录' : '无转录')
  }
  return parts.join(' · ')
}

// ---------- 用量 ----------
const usageRows = computed(() =>
  Object.entries(asRecord(props.run.usage))
    .map(([op, raw]) => {
      const data = asRecord(raw)
      const num = (key: string): number => {
        const value = data[key]
        return typeof value === 'number' && Number.isFinite(value) ? value : 0
      }
      return {
        op,
        label: OPERATION_LABELS[op] || op,
        calls: num('calls'),
        prompt_tokens: num('prompt_tokens'),
        completion_tokens: num('completion_tokens'),
        total_tokens: num('total_tokens'),
      }
    })
    .filter((row) => row.calls > 0 || row.total_tokens > 0),
)
const usageTotals = computed(() =>
  usageRows.value.reduce(
    (acc, row) => ({
      calls: acc.calls + row.calls,
      total_tokens: acc.total_tokens + row.total_tokens,
    }),
    { calls: 0, total_tokens: 0 },
  ),
)
</script>

<style scoped>
.rp-report { display: flex; flex-direction: column; gap: var(--sp-4); }

.rp-summary {
  display: flex; align-items: flex-start; justify-content: space-between;
  gap: var(--sp-4); flex-wrap: wrap;
  padding-bottom: var(--sp-3);
  border-bottom: 2px solid var(--ink);
}
.rp-summary-main { min-width: 0; display: flex; flex-direction: column; gap: 6px; }
.rp-eyebrow {
  font-size: var(--fs-xs); font-weight: 700; letter-spacing: .08em;
  text-transform: uppercase; color: var(--accent);
}
.rp-title-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.rp-title { margin: 0; font-size: var(--fs-xl); font-weight: 700; color: var(--ink); overflow-wrap: anywhere; }
.rp-meta { display: flex; flex-wrap: wrap; gap: 4px 14px; font-size: var(--fs-sm); color: var(--muted); }
.rp-summary-side { display: flex; align-items: center; gap: var(--sp-4); flex-wrap: wrap; }
.rp-confidence { display: flex; flex-direction: column; align-items: flex-end; line-height: 1.1; }
.rp-confidence-num { font-family: var(--font-mono); font-size: var(--fs-2xl); font-weight: 700; color: var(--ink); }
.rp-confidence-label { font-size: var(--fs-xs); color: var(--muted); }
.rp-summary-chips { display: flex; flex-wrap: wrap; gap: 6px; }

.rp-usage {
  padding: 8px 12px;
  border: 1px solid var(--line-soft);
  background: var(--surface-2);
}
.rp-usage-summary { cursor: pointer; font-size: var(--fs-sm); font-weight: 600; color: var(--ink-2); }
.rp-usage-list {
  list-style: none; margin: 8px 0 0; padding: 0;
  display: flex; flex-direction: column; gap: 4px;
  font-size: var(--fs-xs); color: var(--muted);
}
.rp-usage-item { display: flex; flex-wrap: wrap; gap: 4px 12px; align-items: baseline; }
.rp-usage-item code { font-family: var(--font-mono); color: var(--ink-2); }

.rp-block { box-shadow: var(--shadow-1); }
.rp-evidence-index { overflow: hidden; }

.rp-part-title {
  margin: 0; padding-left: 10px;
  font-size: var(--fs-lg); font-weight: 700; color: var(--ink);
  border-left: 4px solid var(--accent);
}

.rp-pillar-list { display: flex; flex-direction: column; gap: var(--sp-4); }
.rp-pillar-title { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; min-width: 0; }
.rp-pillar-idx { font-family: var(--font-mono); font-size: var(--fs-lg); font-weight: 700; color: var(--accent); }
.rp-pillar-id { font-family: var(--font-mono); font-size: var(--fs-xs); color: var(--muted); }
.rp-pillar-body { display: flex; flex-direction: column; gap: var(--sp-3); }
.rp-pillar-summary {
  padding-left: 10px;
  font-size: var(--fs-md); color: var(--ink-2); line-height: 1.7;
  border-left: 3px solid var(--accent);
}
.rp-when-list { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; font-size: var(--fs-sm); }
.rp-when-list-label { color: var(--muted); }
.rp-tag {
  padding: 1px 8px;
  border: 1px solid var(--line);
  background: var(--surface-2);
  font-size: var(--fs-xs); color: var(--ink-2);
}
.rp-sections { display: flex; flex-direction: column; gap: var(--sp-4); }
.rp-answers {
  display: flex; flex-direction: column; gap: 8px;
  padding-top: var(--sp-3);
  border-top: 1px dashed var(--line-soft);
}
.rp-answers-title { margin: 0; font-size: var(--fs-md); font-weight: 700; color: var(--ink); }
.rp-qa-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 10px; }
.rp-qa {
  display: flex; flex-direction: column; gap: 6px;
  padding: 9px 10px;
  border: 1px solid var(--line-soft);
  background: var(--surface);
}
.rp-qa-q {
  display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap;
  font-size: var(--fs-md); font-weight: 600; color: var(--ink);
}
.rp-qa-persp {
  flex: none; padding: 1px 6px;
  font-size: var(--fs-xs); font-weight: 700;
  color: var(--accent); background: var(--accent-soft);
  border: 1px solid var(--accent-line);
}
.rp-qa-a { margin: 0; font-size: var(--fs-md); color: var(--ink-2); line-height: 1.65; overflow-wrap: anywhere; }

.rp-overview-body { display: flex; flex-direction: column; gap: var(--sp-3); }
.rp-overview-grid {
  margin: 0;
  display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px 20px;
}
.rp-overview-row { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.rp-overview-label { font-size: var(--fs-xs); font-weight: 700; color: var(--muted); }
.rp-overview-value { margin: 0; font-size: var(--fs-md); color: var(--ink); line-height: 1.6; overflow-wrap: anywhere; }

.rp-validation-body { display: flex; flex-direction: column; gap: var(--sp-3); }
.rp-muted { margin: 0; font-size: var(--fs-sm); color: var(--muted); }
.rp-issues { display: flex; flex-direction: column; gap: 6px; }
.rp-issue {
  display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap;
  padding: 6px 8px;
  border: 1px solid var(--line-soft);
  background: var(--surface-2);
  font-size: var(--fs-sm);
}
.rp-issue.hard {
  border-color: color-mix(in oklab, var(--danger) 40%, var(--line));
  background: var(--danger-soft);
}
.rp-issue-level { flex: none; font-size: var(--fs-xs); font-weight: 700; color: var(--warn); }
.rp-issue.hard .rp-issue-level { color: var(--danger); }
.rp-issue-code { font-family: var(--font-mono); font-size: var(--fs-xs); color: var(--ink-2); }
.rp-issue-msg { color: var(--ink-2); overflow-wrap: anywhere; }
.rp-diff {
  display: flex; flex-direction: column; gap: 8px;
  padding-top: var(--sp-3);
  border-top: 1px dashed var(--line-soft);
}
.rp-sub-title { margin: 0; font-size: var(--fs-md); font-weight: 700; color: var(--ink); }
.rp-prior { font-size: var(--fs-xs); font-weight: 400; color: var(--muted); }
.rp-diff-row { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; font-size: var(--fs-sm); }
.rp-diff-label { flex: none; color: var(--muted); }
.rp-diff-values { display: flex; flex-wrap: wrap; gap: 4px; }
.rp-diff-chip {
  padding: 1px 6px;
  border: 1px solid var(--line);
  background: var(--surface-2);
  font-family: var(--font-mono); font-size: var(--fs-xs); color: var(--ink-2);
  overflow-wrap: anywhere;
}

.rp-uncertain-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 7px; }
.rp-uncertain {
  position: relative; padding-left: 16px;
  font-size: var(--fs-md); color: var(--ink-2); line-height: 1.65;
  overflow-wrap: anywhere;
}
.rp-uncertain::before {
  content: '!';
  position: absolute; left: 0; top: 0;
  width: 11px; height: 11px;
  display: grid; place-items: center;
  font-size: 9px; font-weight: 800; line-height: 1;
  color: var(--warn); border: 1px solid var(--warn);
}

.rp-pad-0 { padding: 0; }
.rp-stat-id { font-family: var(--font-mono); font-size: var(--fs-xs); font-weight: 400; color: var(--muted); }
.rp-stat-note { max-width: 380px; font-size: var(--fs-xs); color: var(--muted); overflow-wrap: anywhere; }

.rp-hash { margin-left: auto; display: flex; align-items: center; gap: 6px; font-size: var(--fs-xs); color: var(--muted); }
.rp-hash code { font-family: var(--font-mono); color: var(--ink-2); overflow-wrap: anywhere; }
.rp-cover-body { display: flex; flex-direction: column; gap: var(--sp-3); }
.rp-cover-meta { display: flex; flex-wrap: wrap; gap: 4px 16px; font-size: var(--fs-sm); color: var(--muted); }
.rp-cover-grid {
  display: grid; grid-template-columns: repeat(4, minmax(0, 1fr));
  border: 1px solid var(--line);
  background: var(--surface-2);
}
.rp-cover-item {
  display: flex; flex-direction: column; gap: 2px;
  padding: 8px 10px;
  border-right: 1px solid var(--line-soft);
  border-bottom: 1px solid var(--line-soft);
}
.rp-cover-item.warn { background: var(--warn-soft); }
.rp-cover-item.accent { background: var(--accent-soft); }
.rp-cover-num { font-family: var(--font-mono); font-size: var(--fs-lg); font-weight: 700; color: var(--ink); line-height: 1.2; }
.rp-cover-item.accent .rp-cover-num { color: var(--accent); }
.rp-cover-label { font-size: var(--fs-xs); color: var(--muted); }
.rp-failed { display: flex; flex-direction: column; gap: 6px; }
.rp-plain-list {
  margin: 0; padding-left: 18px;
  display: flex; flex-direction: column; gap: 4px;
  font-size: var(--fs-sm); color: var(--ink-2); overflow-wrap: anywhere;
}
.rp-subdetails { border: 1px solid var(--line-soft); background: var(--surface); }
.rp-subsummary { cursor: pointer; padding: 7px 10px; font-size: var(--fs-sm); font-weight: 600; color: var(--ink-2); }
.rp-work-list { list-style: none; margin: 0; padding: 0 10px 10px; display: flex; flex-direction: column; gap: 6px; }
.rp-work-item { padding: 6px 8px; border: 1px solid var(--line-soft); background: var(--surface-2); }
.rp-work-head { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; }
.rp-work-title { font-size: var(--fs-sm); font-weight: 600; color: var(--ink); overflow-wrap: anywhere; }
.rp-work-meta { margin-top: 2px; display: flex; flex-wrap: wrap; gap: 4px 10px; font-size: var(--fs-xs); color: var(--muted); }
.rp-work-error { color: var(--danger); overflow-wrap: anywhere; }

.rp-lang-body { display: flex; flex-direction: column; gap: var(--sp-3); }
.rp-fp-grid {
  margin: 0;
  display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px 20px;
}
.rp-fp-row { display: flex; flex-direction: column; gap: 2px; }
.rp-fp-row dt { font-size: var(--fs-xs); font-weight: 700; color: var(--muted); }
.rp-fp-row dd { margin: 0; font-size: var(--fs-md); color: var(--ink); overflow-wrap: anywhere; }
.rp-catch-list { display: flex; flex-direction: column; gap: 6px; }
.rp-catch-label { font-size: var(--fs-xs); font-weight: 700; color: var(--muted); }
.rp-catch-items { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 5px; }
.rp-catch { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; font-size: var(--fs-sm); }
.rp-catch-text { color: var(--ink); font-weight: 600; }
.rp-catch-meta { font-size: var(--fs-xs); color: var(--muted); }

.rp-quote-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 8px; }
.rp-quote-item {
  display: flex; flex-direction: column; gap: 4px;
  padding: 8px 10px;
  border-left: 3px solid var(--accent-line);
  background: var(--surface-2);
}
.rp-quote-text { font-size: var(--fs-md); color: var(--ink); line-height: 1.65; overflow-wrap: anywhere; }
.rp-quote-meta { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 10px; font-size: var(--fs-xs); color: var(--muted); }
.rp-quote-work { font-weight: 600; color: var(--ink-2); }
.rp-quote-link { font-weight: 600; color: var(--accent); text-decoration: none; }
.rp-quote-link:hover { text-decoration: underline; }
.rp-quote-range { font-family: var(--font-mono); }
.rp-quote-why { color: var(--ink-2); }

.rp-details-summary {
  cursor: pointer;
  padding: 13px var(--sp-5);
  font-size: var(--fs-lg); font-weight: 650; color: var(--ink);
  list-style-position: inside;
}

@media (max-width: 720px) {
  .rp-overview-grid,
  .rp-fp-grid { grid-template-columns: 1fr; }
  .rp-cover-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
</style>
