/**
 * 把供应商原始计费报文压成「人要看的那几个数」。
 *
 * 为什么需要这一层：
 * 审计表里存的 `usage` 是**供应商原样返回的 JSON**，八种形态并存（生产 1509 条
 * 调用实测）：OpenAI 的 prompt/completion、Gemini 的 billing_usage 里再套一层
 * gemini_usage_metadata、Anthropic 的 input/output 加缓存读写、还有
 * prompt_cache_hit/miss 这类。直接 `JSON.stringify` 铺到界面上，一条调用就是
 * 八百多字的花括号，把整屏占满，而且真正的数字（花了多少 token）反而找不到。
 *
 * 这里只做归一化，不丢原始数据：调用方仍然可以展开看原报文。
 */

/** 归一化后的一项：标签 + 读数。`hint` 是补充说明，例如「其中缓存 1.2k」。 */
export interface UsageItem {
  key: string
  label: string
  value: number
  hint?: string
}

/** 一个计数怎么来的：优先取主字段，没有就退回备用字段。 */
function pick(usage: Record<string, unknown>, ...keys: string[]): number | null {
  for (const key of keys) {
    const raw = usage[key]
    if (typeof raw === 'number' && Number.isFinite(raw)) return raw
  }
  return null
}

function nested(usage: Record<string, unknown>, key: string): Record<string, unknown> | null {
  const raw = usage[key]
  return raw && typeof raw === 'object' && !Array.isArray(raw) ? (raw as Record<string, unknown>) : null
}

/**
 * 输入 / 输出 token。
 *
 * 两家口径不同，必须分开取：
 * - OpenAI 系（含多数兼容网关）：`prompt_tokens` / `completion_tokens`
 * - Anthropic / Gemini：`input_tokens` / `output_tokens`
 *
 * 缓存命中单独拎出来做提示，因为它是**输入的子集**，不是额外开销。把
 * `cached_tokens` 当成独立一项加进总量，会算出一个比供应商计费更大的数字。
 */
export function normalizeUsage(usage: unknown): UsageItem[] {
  if (!usage || typeof usage !== 'object' || Array.isArray(usage)) return []
  const u = usage as Record<string, unknown>

  const input = pick(u, 'prompt_tokens', 'input_tokens')
  const output = pick(u, 'completion_tokens', 'output_tokens')
  const total = pick(u, 'total_tokens')

  // 缓存命中的三种写法都在生产里出现过，取到哪个算哪个。
  const promptDetails = nested(u, 'prompt_tokens_details')
  const cached =
    pick(u, 'cache_read_input_tokens', 'prompt_cache_hit_tokens') ??
    (promptDetails ? pick(promptDetails, 'cached_tokens') : null)

  // 推理 token：Anthropic 放在 output_tokens_details.thinking_tokens，
  // OpenAI 系放在 completion_tokens_details.reasoning_tokens。它是输出的**子集**，
  // 只做提示，不单独占一项。
  const outputDetails = nested(u, 'completion_tokens_details')
  const reasoning =
    pick(u, 'reasoning_tokens') ??
    (outputDetails ? pick(outputDetails, 'reasoning_tokens') : null) ??
    (nested(u, 'output_tokens_details')
      ? pick(nested(u, 'output_tokens_details') as Record<string, unknown>, 'thinking_tokens')
      : null)

  const items: UsageItem[] = []
  if (total !== null) items.push({ key: 'total', label: '总计', value: total })
  if (input !== null) {
    items.push({
      key: 'input',
      label: '输入',
      value: input,
      hint: cached ? `缓存命中 ${formatTokens(cached)}` : undefined,
    })
  }
  if (output !== null) {
    items.push({
      key: 'output',
      label: '输出',
      value: output,
      hint: reasoning ? `含推理 ${formatTokens(reasoning)}` : undefined,
    })
  }

  // 三个主字段一个都没有：这是没见过的供应商，别装作读懂了，
  // 让调用方退回显示原报文。返回空数组比编一堆 0 诚实。
  return items
}

/** token 计数的人类写法：审计表里动辄三万，五位数全写出来读不动。 */
export function formatTokens(value: number): string {
  if (!Number.isFinite(value)) return '—'
  if (value < 1000) return String(value)
  if (value < 10000) return `${(value / 1000).toFixed(1).replace(/\.0$/, '')}k`
  if (value < 1000000) return `${Math.round(value / 1000)}k`
  return `${(value / 1000000).toFixed(1).replace(/\.0$/, '')}M`
}

/**
 * 报错文本的「一句话摘要」。
 *
 * 生产里最长的一条报错 202 字；展开区只有 339px 宽，全量铺开就是十几行。
 * 摘要取第一句，并识别常见前缀（上游 HTTP 5xx / 超时 / 限流），让用户在
 * **不展开**的情况下就知道是哪类问题。
 */
export function errorHeadline(message: string, maxLen = 60): string {
  const text = (message || '').replace(/\s+/g, ' ').trim()
  if (!text) return ''
  // 取第一句；英文句号要避开小数点与 HTTP 版本号（`502.` 之后通常没有空格）。
  const sentence = text.split(/(?<=[。；;!?])\s*|(?<=[^\d])\.\s/)[0] || text
  // 第一句本身就超长时（网关那一长串英文），按长度硬截。
  // 但只有**截断后**才加省略号：句子完整时加个「…」会让人以为还有下半句。
  return sentence.length > maxLen ? `${sentence.slice(0, maxLen).trimEnd()}…` : sentence
}
