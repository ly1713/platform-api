<template>
  <div class="scope" :class="{ full: modelValue, busy: disabled }">
    <span class="scope-label" :id="labelId">下载范围</span>
    <span class="scope-value">{{ modelValue ? '全量' : '增量' }}</span>
    <button
      class="ui-switch sm"
      role="switch"
      type="button"
      :class="{ on: modelValue }"
      :disabled="disabled"
      :aria-checked="modelValue"
      :aria-labelledby="labelId"
      :aria-describedby="noteId"
      @click="emit('change', !modelValue)"
    >
      <i />
    </button>
    <span class="scope-note" :id="noteId">{{ modelValue ? '所有视频都下载' : '只下载新视频' }}</span>
  </div>
</template>

<script setup lang="ts">
/**
 * 「全量 / 增量」下载范围开关。
 *
 * 语义只有一句：**开 = 全量（所有视频都下载），关 = 增量（只下载从现在开始的新视频）**，
 * 默认增量。两个词都不带上下文，所以开关旁边必须把当前档位和后果写出来——
 * 只放一个「全量」标签的开关，关着的时候用户看不出它现在是"增量"还是"没配"。
 *
 * 组件本身不发请求：父组件负责乐观更新、调接口、失败回滚（各页面写入口不同，
 * 博主走 followed-creators、收藏走 subscriptions）。这样两个页面用的是同一套
 * 文案与外观，不会一个页面叫「全量」、另一个页面叫「只同步新」。
 */
import { computed } from 'vue'

const props = withDefaults(
  defineProps<{
    /** true = 全量（所有视频） */
    modelValue: boolean
    /** 正在写后端：开关置灰，避免连点发出互相覆盖的请求 */
    disabled?: boolean
    /** 多个开关在同一张卡上时避免 id 撞车 */
    uid?: string
  }>(),
  { disabled: false, uid: '' },
)

const emit = defineEmits<{ change: [full: boolean] }>()

const labelId = computed(() => `scope-label-${props.uid || 'x'}`)
const noteId = computed(() => `scope-note-${props.uid || 'x'}`)
</script>

<style scoped>
.scope {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: var(--fs-sm);
  line-height: 1.2;
  white-space: nowrap;
}
.scope-label { color: var(--muted); }
.scope-value {
  font-weight: 600;
  color: var(--ink);
  font-variant-numeric: tabular-nums;
}
/* 全量是"会多下很多"的档位，值本身标出来，扫一眼就知道这一行不是默认态 */
.scope.full .scope-value { color: var(--accent); }
.scope-note {
  color: var(--muted);
  font-size: var(--fs-xs);
}
.scope.busy { opacity: 0.6; }
@media (max-width: 720px) {
  /* 窄屏卡片里这一行会挤成两行：只留下"档位 + 开关"，解释文案交给 title/读屏 */
  .scope-note { display: none; }
}
</style>
