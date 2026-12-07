/**
 * Run with: node_modules/.bin/esbuild src/utils/usage.test.ts --bundle --platform=node \
 *           --format=esm --outfile=/tmp/usage.test.mjs && node /tmp/usage.test.mjs
 *
 * 下面的每一条输入都是**生产库里真实存在的 usage 形态**（2026-12-07 从 NAS
 * `model_call_attempt` 抽样，共 8 种键组合）。归一化规则改错时，这些用例会先炸。
 */
import { normalizeUsage, formatTokens, errorHeadline } from './usage'

/** 取某一项的读数，没有则 null。 */
function item(usage: unknown, key: string): number | null {
  return normalizeUsage(usage).find((i) => i.key === key)?.value ?? null
}

function hint(usage: unknown, key: string): string | undefined {
  return normalizeUsage(usage).find((i) => i.key === key)?.hint
}

function eq(actual: unknown, expected: unknown, label: string) {
  const a = JSON.stringify(actual)
  const b = JSON.stringify(expected)
  if (a !== b) throw new Error(`${label}: got ${a}, expected ${b}`)
}

// ---- 形态 1：OpenAI 系，最常见的 589 条 ----
const openai = {
  prompt_tokens: 1200,
  completion_tokens: 300,
  total_tokens: 1500,
  prompt_tokens_details: { cached_tokens: 0, text_tokens: 1200 },
  completion_tokens_details: { text_tokens: 300, reasoning_tokens: 0 },
}
eq(item(openai, 'total'), 1500, 'openai total')
eq(item(openai, 'input'), 1200, 'openai input')
eq(item(openai, 'output'), 300, 'openai output')
eq(hint(openai, 'input'), undefined, 'openai 缓存为 0 时不提示')

// ---- 形态 2：Gemini，带 billing_usage 套壳，923 字那条 ----
const gemini = {
  prompt_tokens: 28438,
  completion_tokens: 2177,
  total_tokens: 30615,
  billing_usage: {
    source: 'gemini_chat',
    semantic: 'gemini',
    gemini_usage_metadata: {
      promptTokenCount: 28438,
      candidatesTokenCount: 1027,
      totalTokenCount: 30615,
      thoughtsTokenCount: 1150,
      promptTokensDetails: [
        { modality: 'TEXT', tokenCount: 2764 },
        { modality: 'VIDEO', tokenCount: 25674 },
      ],
    },
  },
  prompt_tokens_details: { cached_tokens: 0, text_tokens: 2764, image_tokens: 0 },
  completion_tokens_details: { text_tokens: 1027, reasoning_tokens: 1150 },
  input_tokens: 0,
  output_tokens: 0,
}
eq(item(gemini, 'total'), 30615, 'gemini total')
// 关键：input_tokens 是 0，但 pick 会先命中 prompt_tokens；0 是合法数值，
// 不能被当成「没有」而回退到更少的信息。
eq(item(gemini, 'input'), 28438, 'gemini input 用 prompt_tokens 而不是 0 的 input_tokens')
eq(item(gemini, 'output'), 2177, 'gemini output')
eq(hint(gemini, 'output'), '含推理 1.1k', 'gemini 推理 token 作为输出提示')

// ---- 形态 3：Anthropic，input/output + 缓存读写 + thinking ----
const anthropic = {
  input_tokens: 1186,
  cache_creation_input_tokens: 0,
  cache_read_input_tokens: 640,
  cache_creation: { ephemeral_5m_input_tokens: 0, ephemeral_1h_input_tokens: 0 },
  output_tokens: 128,
  output_tokens_details: { thinking_tokens: 87 },
  service_tier: 'standard',
  inference_geo: 'not_available',
}
eq(item(anthropic, 'input'), 1186, 'anthropic input')
eq(item(anthropic, 'output'), 128, 'anthropic output')
eq(hint(anthropic, 'input'), '缓存命中 640', 'anthropic 缓存命中')
eq(hint(anthropic, 'output'), '含推理 87', 'anthropic thinking')
// 没有 total_tokens 就不编一个出来：1146 是推算值，不是供应商给的。
eq(item(anthropic, 'total'), null, 'anthropic 没有 total 字段就不显示总计')

// ---- 形态 4：缓存命中/未命中拆分（32 条） ----
const cached = {
  prompt_cache_hit_tokens: 768,
  prompt_cache_miss_tokens: 4,
  prompt_tokens: 772,
  completion_tokens: 94,
  total_tokens: 866,
}
eq(item(cached, 'input'), 772, 'cached input')
eq(hint(cached, 'input'), '缓存命中 768', 'cached hint')

// ---- 边界 ----
eq(normalizeUsage(null), [], 'null')
eq(normalizeUsage({}), [], '{}')
eq(normalizeUsage([]), [], 'array')
// 没见过的供应商：不编数字，返回空数组让调用方退回原报文。
eq(normalizeUsage({ weird_vendor_counter: 42 }), [], '未知形态返回空')
eq(normalizeUsage({ input_tokens: 0, output_tokens: 0 }).length, 2, '0 也是合法读数')

// ---- formatTokens ----
eq(formatTokens(0), '0', 'fmt 0')
eq(formatTokens(999), '999', 'fmt 999')
eq(formatTokens(1000), '1k', 'fmt 1000')
eq(formatTokens(1200), '1.2k', 'fmt 1200')
eq(formatTokens(28438), '28k', 'fmt 28438')
eq(formatTokens(1500000), '1.5M', 'fmt 1.5M')

// ---- errorHeadline ----
eq(
  errorHeadline('上游 HTTP 502：[api_error] The origin web server did not return a complete response within the 120-second Proxy Read Timeout window. The connection was established to the origin but the origin did not respond in time.'),
  '上游 HTTP 502：[api_error] The origin web server did not return…',
  '第一句超长时按长度截断',
)
// 第一句短于上限：整句返回，不加省略号。
eq(errorHeadline('请求超时。已重试 2 次。'), '请求超时。', '整句不加省略号')
// 中文句号优先断句。
eq(errorHeadline('模型返回内容为空。请检查提示词。'), '模型返回内容为空。', '中文断句')
eq(errorHeadline(''), '', '空报错')
// 小数点不能被当成英文句号截断。
eq(errorHeadline('超时 12.5 秒后放弃'), '超时 12.5 秒后放弃', '小数点不误伤')

console.log('usage OK (30 cases)')
