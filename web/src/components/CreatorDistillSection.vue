<template>
  <div class="rp-section" :class="{ weak: insufficient }">
    <div class="rp-sec-head">
      <h3 class="rp-sec-title">{{ title }}</h3>
      <span v-if="insufficient" class="ui-badge warn">证据不足</span>
    </div>
    <p v-if="summary" class="rp-sec-summary">{{ summary }}</p>
    <ul v-if="items.length" class="rp-items">
      <li v-for="(item, idx) in items" :key="idx" class="rp-item">
        <div class="rp-item-head">
          <strong class="rp-item-title">{{ text(item.title) || `要点 ${idx + 1}` }}</strong>
          <span v-if="item.insufficient_evidence" class="ui-badge warn">证据不足</span>
        </div>
        <p v-if="text(item.detail)" class="rp-item-detail">{{ text(item.detail) }}</p>
        <div v-if="text(item.when_to_use)" class="rp-when">
          <span class="rp-when-label">何时用</span>
          {{ text(item.when_to_use) }}
        </div>
        <div v-if="statRefs(item).length" class="rp-statrefs">
          <span class="rp-statrefs-label">引用统计</span>
          <span v-for="ref in statRefs(item)" :key="ref" class="rp-statref">{{ statLabel(ref) }}</span>
        </div>
        <CreatorDistillEvidenceList
          :evidence="item.evidence"
          :work-map="workMap"
          :track="track"
          @navigate="emit('navigate')"
        />
      </li>
    </ul>
    <CreatorDistillEvidenceList
      :evidence="evidence"
      :work-map="workMap"
      :track="track"
      @navigate="emit('navigate')"
    />
    <p v-if="!summary && !items.length && !insufficient" class="rp-section-empty">该章节暂无输出。</p>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import CreatorDistillEvidenceList from './CreatorDistillEvidenceList.vue'
import type { DistillWorkMeta } from '../utils/creatorDistill'

const props = defineProps<{
  title: string
  section?: unknown
  workMap: Record<number, DistillWorkMeta>
  track: string
  statLabels: Record<string, string>
}>()

const emit = defineEmits<{ (e: 'navigate'): void }>()

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {}
}

const sec = computed(() => asRecord(props.section))
const summary = computed(() => text(sec.value.summary))
const insufficient = computed(() => Boolean(sec.value.insufficient_evidence))
const evidence = computed(() => sec.value.evidence)
const items = computed(() => {
  const raw = sec.value.items
  if (!Array.isArray(raw)) return []
  return raw.filter((item): item is Record<string, unknown> => Boolean(item) && typeof item === 'object')
})

function text(value: unknown): string {
  return typeof value === 'string' ? value.trim() : ''
}

function statRefs(item: Record<string, unknown>): string[] {
  const raw = item.stat_refs
  if (!Array.isArray(raw)) return []
  return raw.filter((x) => x !== null && x !== undefined && String(x).trim()).map(String)
}

function statLabel(ref: string): string {
  return props.statLabels[ref] || ref
}
</script>

<style scoped>
.rp-section { display: flex; flex-direction: column; gap: 8px; min-width: 0; }
.rp-section.weak {
  padding-left: 10px;
  border-left: 3px solid var(--warn);
}
.rp-sec-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.rp-sec-title { margin: 0; font-size: var(--fs-md); font-weight: 700; color: var(--ink); }
.rp-sec-summary { margin: 0; color: var(--ink-2); font-size: var(--fs-md); line-height: 1.65; }
.rp-items { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 12px; }
.rp-item {
  display: flex; flex-direction: column; gap: 6px;
  padding: 9px 10px;
  border: 1px solid var(--line-soft);
  background: var(--surface);
}
.rp-item-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.rp-item-title { font-size: var(--fs-md); font-weight: 650; color: var(--ink); }
.rp-item-detail { margin: 0; font-size: var(--fs-md); color: var(--ink-2); line-height: 1.65; overflow-wrap: anywhere; }
.rp-when {
  display: flex; align-items: baseline; gap: 8px;
  font-size: var(--fs-sm); color: var(--ink-2);
}
.rp-when-label {
  flex: none; padding: 1px 6px;
  font-size: var(--fs-xs); font-weight: 700;
  color: var(--accent); background: var(--accent-soft);
  border: 1px solid var(--accent-line);
}
.rp-statrefs { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; font-size: var(--fs-xs); }
.rp-statrefs-label { color: var(--muted); }
.rp-statref {
  padding: 1px 6px;
  font-family: var(--font-mono);
  color: var(--ink-2);
  border: 1px solid var(--line);
  background: var(--surface-2);
}
.rp-section-empty { margin: 0; font-size: var(--fs-sm); color: var(--muted); }
</style>
