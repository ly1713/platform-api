/**
 * 模型厂商登记表 —— 前端唯一的模型 logo 来源。
 *
 * 图标来源：simple-icons（**CC0-1.0 公共领域**，随 `simple-icons` 包引入），只取几何路径。
 * 商标归各厂商所有；本项目只做识别性使用（「这一行是哪个厂家的模型」），不得作为本项目
 * 自身的标志，也不暗示官方背书。
 *
 * 为什么是一个映射表而不是「猜」：
 * 模型 key 是 `claude-opus-5`、`gemini-4-hydrogen`、`qwen3.8-max` 这种自由字符串，用户
 * 还能自己起名。没法从字符串可靠地反推厂家，所以按前缀显式列出，认不出就不给图标——
 * 宁可留白，也不要把 A 家的模型挂上 B 家的商标（那是错误信息，不是装饰缺失）。
 *
 * 未收录的厂商（OpenAI / xAI / 智谱 GLM / 小米 MiMo / 豆包 Seedance 等）：simple-icons
 * 已按这些公司的商标政策移除了对应图标，官方也没有可自由使用的矢量资产。这些厂商先
 * 用字母标记（见 `vendorMeta().mark`），不伪造商标。日后拿到授权资产时，在这里补
 * `path` 即可，其它页面自动生效。
 */

import {
  siAnthropic,
  siBytedance,
  siDeepseek,
  siGooglegemini,
  siMinimax,
  siMoonshotai,
  siQwen,
} from 'simple-icons'

export interface VendorMeta {
  label: string
  /** viewBox 统一 0 0 24 24 的路径数据；为空表示暂无官方资产，用字母标记 */
  path: string
  /** 官方主色，仅用于 title/后续彩色档位，默认界面按主题墨色渲染 */
  color: string
  /** 没有图形资产时的字母标记 */
  mark: string
}

/**
 * 模型 key → 厂商。**顺序有意义**：先匹配更具体的规则。
 * 例如 `qwen3-embedding` 与 `qwen-image` 都归 Qwen，不需要单独列。
 */
const RULES: {
  /** 前缀匹配（`qwen3-embedding` 这类带后缀的一并归入） */
  prefixes?: string[]
  /** 精确匹配（模型 key 就是这个字符串才命中） */
  exact?: string[]
  meta: VendorMeta
}[] = [
  {
    prefixes: ['claude'],
    meta: { label: 'Anthropic', path: siAnthropic.path, color: `#${siAnthropic.hex}`, mark: 'A' },
  },
  {
    prefixes: ['gemini'],
    meta: { label: 'Google', path: siGooglegemini.path, color: `#${siGooglegemini.hex}`, mark: 'G' },
  },
  {
    // 星算AI 聚合供应商里的裸 `omni` 就是 Gemini 的多模态线，归 Google。
    // **必须用 exact 而不是 prefix**：OpenAI 真实存在 `omni-moderation-latest`，
    // 按前缀匹配会把 OpenAI 的模型挂上 Gemini 的标志——正是本文档开头
    // 「宁可留白也不挂错商标」要防的事。
    exact: ['omni'],
    meta: { label: 'Google', path: siGooglegemini.path, color: `#${siGooglegemini.hex}`, mark: 'G' },
  },
  {
    prefixes: ['deepseek'],
    meta: { label: 'DeepSeek', path: siDeepseek.path, color: `#${siDeepseek.hex}`, mark: 'D' },
  },
  {
    prefixes: ['qwen'],
    meta: { label: 'Qwen', path: siQwen.path, color: `#${siQwen.hex}`, mark: 'Q' },
  },
  {
    prefixes: ['minimax'],
    meta: { label: 'MiniMax', path: siMinimax.path, color: `#${siMinimax.hex}`, mark: 'M' },
  },
  {
    prefixes: ['kimi', 'moonshot'],
    meta: { label: 'Moonshot', path: siMoonshotai.path, color: `#${siMoonshotai.hex}`, mark: 'K' },
  },
  {
    prefixes: ['seedance', 'doubao'],
    meta: { label: 'ByteDance', path: siBytedance.path, color: `#${siBytedance.hex}`, mark: 'B' },
  },
  // 以下暂无 CC0 官方资产：只给字母标记，不伪造商标。
  { prefixes: ['gpt'], meta: { label: 'OpenAI', path: '', color: '', mark: 'O' } },
  { prefixes: ['grok'], meta: { label: 'xAI', path: '', color: '', mark: 'X' } },
  { prefixes: ['glm'], meta: { label: '智谱', path: '', color: '', mark: '智' } },
  { prefixes: ['mimo'], meta: { label: '小米', path: '', color: '', mark: '米' } },
]

/** 认不出厂商时的中性标记：不猜、不冒充。 */
const UNKNOWN: VendorMeta = { label: '', path: '', color: '', mark: '' }

/**
 * 从模型 key 反查厂商。
 *
 * 只认白名单（prefix 或 exact），不做模糊/子串匹配：白名单里没有的模型返回空厂商，
 * 调用方据此不渲染图标（留白比挂错商标好）。
 *
 * exact 与 prefix 分开是因为有些名字太短太通用：`omni` 要精确命中（它属于
 * Google），但不能按前缀把 OpenAI 的 `omni-moderation-latest` 一起吞掉。
 */
export function vendorMeta(modelKey: string | null | undefined): VendorMeta {
  const key = (modelKey || '').trim().toLowerCase()
  if (!key) return UNKNOWN
  for (const rule of RULES) {
    if (rule.exact?.includes(key)) return rule.meta
    for (const prefix of rule.prefixes ?? []) {
      if (key.startsWith(prefix)) return rule.meta
    }
  }
  return UNKNOWN
}

/** 厂商显示名；认不出返回空串（调用方据此不显示，而不是显示「未知」占位）。 */
export function vendorLabel(modelKey: string | null | undefined): string {
  return vendorMeta(modelKey).label
}
