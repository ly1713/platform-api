<template>
  <span class="vm" :class="[`vm-${size}`, { 'vm-quiet': quiet }]" :title="meta.label || undefined">
    <svg v-if="meta.path" class="vm-glyph" viewBox="0 0 24 24" aria-hidden="true">
      <path :d="meta.path" />
    </svg>
    <span v-else-if="meta.mark" class="vm-mark" aria-hidden="true">{{ meta.mark }}</span>
    <!-- 认不出厂商就什么都不渲染：留白好过挂一个错商标。 -->
  </span>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { vendorMeta } from '../brand/vendors'

const props = withDefaults(
  defineProps<{
    /** 模型 key，例如 claude-opus-5 / gemini-4-hydrogen */
    modelKey: string | null | undefined
    /** 尺寸档位：sm 用于表格行，md 用于卡片，lg 用于详情 */
    size?: 'sm' | 'md' | 'lg'
    /** 弱化：行内辅助识别，不抢主标题的注意力 */
    quiet?: boolean
  }>(),
  { size: 'sm', quiet: true },
)

const meta = computed(() => vendorMeta(props.modelKey))
</script>

<style scoped>
/* 单色墨线：logo 是「这行属于哪家」的锚点，不是装饰。跟随主题墨色，
   44 行整齐一致；形状负责区分厂商，颜色不参与（用户选的是单色方案）。 */
.vm {
  display: inline-grid;
  place-items: center;
  flex: none;
  color: var(--ink-2);
  line-height: 1;
}
.vm-quiet {
  color: var(--muted);
}
.vm-glyph {
  width: 100%;
  height: 100%;
  fill: currentColor;
  display: block;
}
.vm-mark {
  /* 字母标记必须**撑满整个盒子**，和图形标志同样的视觉占地。
     只包住文字的话，同一列里「有图形的」和「只有字母的」大小差一倍，扫读时
     一列图标忽大忽小，比没有图标更乱。盒子用 1px 细线描边 + 暖纸底，
     与全站的直角印刷风格一致。 */
  display: grid;
  place-items: center;
  width: 100%;
  height: 100%;
  box-sizing: border-box;
  border: 1px solid color-mix(in oklab, currentColor 40%, transparent);
  font-weight: 700;
  /* 字号跟着盒子走（--vm-mark-size 由各尺寸档位给出），不用 em：
     em 会相对父级字号，28px 盒子里只剩 6.9px，字缩成一个点。 */
  font-size: var(--vm-mark-size, 11px);
  letter-spacing: 0;
  line-height: 1;
}
.vm-sm { width: 16px; height: 16px; --vm-mark-size: 8px; }
.vm-md { width: 22px; height: 22px; --vm-mark-size: 11px; }
.vm-lg { width: 28px; height: 28px; --vm-mark-size: 14px; }
</style>
