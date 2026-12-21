<template>
  <div class="ui-page">
    <div class="ui-head">
      <h1>文章蒸馏</h1>
      <span class="sub">已导入文章按作者聚合 · 仅蒸馏已导入文章，不改变公众号关注关系</span>
      <span class="grow" />
      <span class="ui-badge">作者 {{ authors.length }} 位</span>
      <button class="ui-btn" :disabled="loading" @click="loadAll()">{{ loading ? '刷新中…' : '刷新' }}</button>
    </div>

    <div class="ad-bar">
      <div class="ad-find">
        <span class="ad-find-ic" aria-hidden="true">⌕</span>
        <input
          v-model="keyword"
          class="ad-find-input"
          type="search"
          placeholder="搜索作者名 / 作者 ID / 公众号"
          aria-label="搜索文章作者"
        />
        <button v-if="keyword" class="ad-find-clear" aria-label="清空搜索" @click="clearKeyword">×</button>
      </div>
      <span v-if="searching" class="ad-hint">搜索中…</span>
      <span v-else-if="keyword" class="ad-hint">匹配 {{ rows.length }} 位作者</span>
      <span class="grow" />
      <router-link class="ui-btn ghost sm" to="/assets">去素材库导入文章</router-link>
    </div>

    <section class="ui-panel table-panel">
      <div v-if="!loading && !rows.length" class="ui-empty">
        <div class="big">{{ keyword ? '没有匹配的作者' : '还没有已导入的文章' }}</div>
        <p v-if="keyword">换个关键词试试，或清空搜索查看全部作者。</p>
        <p v-else>先到「素材库」导入微信公众号文章（或通过采集/导入任务落库），这里会按作者聚合，再逐位蒸馏文章方法论。</p>
      </div>
      <div v-else class="ui-table-scroll">
        <table class="ui-table ad-table">
          <thead>
            <tr>
              <th>作者</th>
              <th class="num">已导入</th>
              <th>最近发布</th>
              <th>最近文章</th>
              <th>最近蒸馏</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in rows" :key="row.key">
              <td>
                <div class="ad-author-cell">
                  <PlatformMark :platform="row.author.platform" :show-label="false" size="sm" />
                  <div class="ad-author-text">
                    <span class="ad-author-name">{{ authorName(row.author) }}</span>
                    <span class="ad-author-key" :title="row.author.author_key">
                      {{ row.author.author_id || row.author.author_key }}
                      <template v-if="row.author.author_id_fallback"> · 无作者 ID</template>
                    </span>
                  </div>
                </div>
              </td>
              <td class="num strong">{{ row.author.article_count ?? 0 }} 篇</td>
              <td class="ad-date">{{ row.author.latest_published_at ? formatMonthDayTime(row.author.latest_published_at) : '—' }}</td>
              <td class="ad-title" :title="row.author.latest_title || ''">
                {{ row.author.latest_title || '—' }}
              </td>
              <td>
                <template v-if="row.latest">
                  <span class="ui-badge" :class="distillStatusType(row.latest.status)">
                    {{ distillStatusText(row.latest.status) }}
                  </span>
                  <span class="ad-run-id">#{{ row.latest.id }}</span>
                  <div v-if="row.latest.finished_at" class="ad-run-time">
                    {{ formatMonthDayTime(row.latest.finished_at) }}
                  </div>
                </template>
                <span v-else class="ui-badge">未蒸馏</span>
              </td>
              <td>
                <div class="ad-actions">
                  <template v-if="row.latest && isDistillActive(row.latest.status)">
                    <button class="ui-btn primary sm" @click="openDialog(row.author, row.latest.id)">
                      查看进度
                    </button>
                  </template>
                  <template v-else-if="row.latest && row.latest.status === 'done' && row.latest.has_report">
                    <button class="ui-btn primary sm" @click="openDialog(row.author, row.latest.id)">
                      查看报告
                    </button>
                    <button class="ui-btn ghost sm" @click="openDialog(row.author, null)">重新蒸馏</button>
                  </template>
                  <template v-else-if="row.latest">
                    <button class="ui-btn primary sm" @click="openDialog(row.author, null)">重新蒸馏</button>
                    <button class="ui-btn ghost sm" @click="openDialog(row.author, row.latest.id)">
                      上次记录
                    </button>
                  </template>
                  <button v-else class="ui-btn primary sm" @click="openDialog(row.author, null)">蒸馏</button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <div v-if="authors.length" class="ad-foot">
      <span class="ad-hint">
        按最近发布时间排序，最多显示 200 位作者；搜索结果同样受上限约束。
      </span>
    </div>

    <CreatorDistillDialog
      v-model="dialogOpen"
      track="article"
      :platform="dialogTarget?.platform || ''"
      :author-id="dialogTarget?.author_id || ''"
      :author-name="dialogTarget?.author_name || ''"
      :initial-run-id="dialogInitialRunId"
      @closed="onDialogClosed"
    />
  </div>
</template>

<script setup lang="ts">
import { ElMessage } from 'element-plus/es/components/message/index.mjs'
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import CreatorDistillDialog from '../components/CreatorDistillDialog.vue'
import PlatformMark from '../components/PlatformMark.vue'
import { apiCall, apiErrorMessage } from '../api'
import type { ArticleAuthorOut, CreatorDistillRunOut } from '../api.generated'
import { useLiveInvalidation } from '../composables/useLiveInvalidation'
import { usePolling } from '../composables/usePolling'
import { distillStatusText, distillStatusType, isDistillActive } from '../utils/creatorDistill'
import { formatMonthDayTime } from '../utils/time'

interface AuthorRow {
  key: string
  author: ArticleAuthorOut
  latest: CreatorDistillRunOut | null
}

const authors = ref<ArticleAuthorOut[]>([])
const runs = ref<Record<string, CreatorDistillRunOut>>({})
const loading = ref(false)
const searching = ref(false)
const keyword = ref('')

const dialogOpen = ref(false)
const dialogInitialRunId = ref<number | null>(null)
const dialogTarget = ref<{ platform: string; author_id: string; author_name: string } | null>(null)

let searchTimer: ReturnType<typeof setTimeout> | null = null
let authorsSeq = 0

function runKey(platform: string, authorId: string): string {
  return `${platform}|${authorId || ''}`
}

function authorName(author: ArticleAuthorOut): string {
  const name = (author.author_name || '').trim()
  return name || author.author_id || author.author_key || '未命名作者'
}

const rows = computed<AuthorRow[]>(() =>
  authors.value.map((author) => {
    const key = `${author.platform}|${author.author_key || author.author_id || ''}`
    return {
      key,
      author,
      latest: runs.value[runKey(author.platform, author.author_key)] || null,
    }
  }),
)

async function loadAuthors(silent = false): Promise<void> {
  const seq = ++authorsSeq
  const q = keyword.value.trim()
  if (q) searching.value = true
  else loading.value = true
  try {
    const data = await apiCall(
      'article_authors_api_creator_distill_article_authors_get',
      { q: q || undefined, limit: 200 },
      { silent: true },
    )
    if (seq !== authorsSeq) return
    authors.value = data.items || []
  } catch (error) {
    if (seq !== authorsSeq) return
    if (!silent) ElMessage.error(apiErrorMessage(error, '加载文章作者失败'))
  } finally {
    if (seq === authorsSeq) {
      loading.value = false
      searching.value = false
    }
  }
}

async function loadRuns(silent = true): Promise<void> {
  try {
    const data = await apiCall(
      'list_runs_api_creator_distill_runs_get',
      { track: 'article', limit: 100 },
      { silent: true },
    )
    const latest: Record<string, CreatorDistillRunOut> = {}
    for (const run of data.items || []) {
      if (!run.author_id) continue
      const key = runKey(run.platform, run.author_id)
      const prev = latest[key]
      if (!prev || (run.id ?? 0) > (prev.id ?? 0)) latest[key] = run
    }
    runs.value = latest
  } catch (error) {
    if (!silent) ElMessage.error(apiErrorMessage(error, '加载蒸馏记录失败'))
  }
}

async function loadAll(silent = false): Promise<void> {
  await Promise.all([loadAuthors(silent), loadRuns(true)])
}

const hasActiveRun = computed(() =>
  Object.values(runs.value).some((run) => isDistillActive(run.status)),
)

usePolling(
  async () => {
    if (!hasActiveRun.value) return
    await loadRuns(true)
  },
  { interval: 5000, silent: true, immediate: false },
)

function clearKeyword(): void {
  keyword.value = ''
}

function openDialog(author: ArticleAuthorOut, initialRunId: number | null): void {
  dialogTarget.value = {
    platform: author.platform,
    author_id: author.author_key || author.author_id || '',
    author_name: author.author_name || '',
  }
  dialogInitialRunId.value = initialRunId
  dialogOpen.value = true
}

function onDialogClosed(): void {
  void loadRuns(true)
}

watch(keyword, () => {
  if (searchTimer) clearTimeout(searchTimer)
  searchTimer = setTimeout(() => {
    searchTimer = null
    void loadAuthors(true)
  }, 280)
})

onMounted(() => {
  void loadAll()
})

onUnmounted(() => {
  if (searchTimer) {
    clearTimeout(searchTimer)
    searchTimer = null
  }
})

useLiveInvalidation(['creator_distill_run'], () => {
  void loadRuns(true)
}, { debounceMs: 800 })
</script>

<style scoped>
.ad-bar { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.ad-bar .grow { margin-left: auto; }
.ad-find {
  display: inline-flex; align-items: center; gap: 6px;
  min-width: 260px; max-width: 100%;
  padding: 0 8px;
  border: 1px solid var(--line);
  background: var(--surface);
}
.ad-find-ic { color: var(--muted); font-size: var(--fs-md); }
.ad-find-input {
  flex: 1; min-width: 0;
  padding: 7px 2px;
  border: 0; outline: none; background: transparent;
  color: var(--ink); font-family: inherit; font-size: var(--fs-sm);
}
.ad-find-clear {
  border: 0; background: transparent; cursor: pointer;
  color: var(--muted); font-size: var(--fs-lg); line-height: 1;
  padding: 0 2px;
}
.ad-find-clear:hover { color: var(--ink); }
.ad-hint { font-size: var(--fs-xs); color: var(--muted); }

.ad-table th, .ad-table td { vertical-align: top; }
.ad-author-cell { display: flex; align-items: flex-start; gap: 8px; min-width: 0; }
.ad-author-text { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.ad-author-name { font-size: var(--fs-md); font-weight: 650; color: var(--ink); overflow-wrap: anywhere; }
.ad-author-key { font-family: var(--font-mono); font-size: var(--fs-xs); color: var(--muted); overflow-wrap: anywhere; }
.ad-date { white-space: nowrap; font-size: var(--fs-sm); color: var(--ink-2); }
.ad-title {
  max-width: 300px;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  font-size: var(--fs-sm); color: var(--ink-2);
}
.ad-run-id { margin-left: 6px; font-family: var(--font-mono); font-size: var(--fs-xs); color: var(--muted); }
.ad-run-time { margin-top: 2px; font-size: var(--fs-xs); color: var(--muted); }
.ad-actions { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.ad-foot { display: flex; align-items: center; gap: 10px; }

@media (max-width: 720px) {
  .ad-find { min-width: 0; width: 100%; }
  .ad-title { max-width: 180px; }
}
</style>
