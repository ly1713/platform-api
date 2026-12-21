<template>
  <div v-if="items.length" class="ev-list">
    <div v-for="(ev, idx) in items" :key="idx" class="ev-chip">
      <router-link
        v-if="assetIdOf(ev)"
        class="ev-work"
        :to="{ path: '/assets', query: { asset_id: assetIdOf(ev) } }"
        @click="emit('navigate')"
      >
        {{ workLabel(ev) }}
      </router-link>
      <span v-else class="ev-work">{{ workLabel(ev) }}</span>
      <span v-if="metaOf(ev)" class="ev-meta">{{ metaOf(ev) }}</span>
      <span v-if="quoteOf(ev)" class="ev-quote">「{{ quoteOf(ev) }}」</span>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import {
  formatSeconds,
  type DistillEvidence,
  type DistillWorkMeta,
} from '../utils/creatorDistill'

const props = defineProps<{
  evidence?: unknown
  workMap: Record<number, DistillWorkMeta>
  track: string
}>()

const emit = defineEmits<{ (e: 'navigate'): void }>()

const items = computed<DistillEvidence[]>(() => {
  if (!Array.isArray(props.evidence)) return []
  return props.evidence.filter(
    (item): item is DistillEvidence => Boolean(item) && typeof item === 'object',
  )
})

function workIdOf(ev: DistillEvidence): number | null {
  if (typeof ev.work_id === 'number' && Number.isFinite(ev.work_id)) return ev.work_id
  if (typeof ev.work_id === 'string' && ev.work_id.trim()) {
    const n = Number(ev.work_id)
    if (Number.isFinite(n)) return n
  }
  return null
}

function workLabel(ev: DistillEvidence): string {
  const id = workIdOf(ev)
  if (id === null) return '证据'
  const meta = props.workMap[id]
  const title = typeof meta?.title === 'string' && meta.title.trim() ? meta.title.trim() : `作品#${id}`
  return `《${title}》`
}

function assetIdOf(ev: DistillEvidence): number | null {
  const id = workIdOf(ev)
  if (id === null) return null
  const assetId = props.workMap[id]?.asset_id
  return typeof assetId === 'number' && Number.isFinite(assetId) && assetId > 0 ? assetId : null
}

function metaOf(ev: DistillEvidence): string {
  const parts: string[] = []
  if (Array.isArray(ev.shot_ids) && ev.shot_ids.length) {
    parts.push(`镜头 ${ev.shot_ids.map(String).join(', ')}`)
  }
  if (Array.isArray(ev.times) && ev.times.length) {
    const times = ev.times
      .map((t) => formatSeconds(t))
      .filter(Boolean)
    if (times.length) parts.push(`时间 ${times.join(', ')}`)
  }
  const hasStart = ev.char_start !== undefined && ev.char_start !== null
  if (hasStart) {
    const start = Number(ev.char_start)
    if (Number.isFinite(start)) {
      const hasEnd = ev.char_end !== undefined && ev.char_end !== null
      const end = hasEnd ? Number(ev.char_end) : null
      if (end !== null && Number.isFinite(end)) parts.push(`字符 [${start}, ${end}]`)
      else parts.push(`字符 ${start}`)
    }
  }
  return parts.join(' · ')
}

function quoteOf(ev: DistillEvidence): string {
  return typeof ev.quote === 'string' ? ev.quote.trim() : ''
}
</script>

<style scoped>
.ev-list { display: flex; flex-direction: column; gap: 6px; }
.ev-chip {
  display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 8px;
  padding: 6px 8px;
  border-left: 2px solid var(--accent-line);
  background: var(--surface-2);
  font-size: var(--fs-sm);
  line-height: 1.5;
}
.ev-work { font-weight: 650; color: var(--ink); }
a.ev-work { color: var(--accent); text-decoration: none; }
a.ev-work:hover { text-decoration: underline; }
.ev-meta {
  font-family: var(--font-mono);
  font-size: var(--fs-xs);
  color: var(--muted);
  overflow-wrap: anywhere;
}
.ev-quote {
  flex: 1 1 100%;
  min-width: 0;
  color: var(--ink-2);
  overflow-wrap: anywhere;
}
</style>
