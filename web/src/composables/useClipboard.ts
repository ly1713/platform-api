import { ref } from 'vue'
import { ElMessage } from 'element-plus/es/components/message/index.mjs'

export interface ClipboardAdapter {
  writeText(text: string): Promise<void>
}

export interface UseClipboardOptions {
  /** Injectable modern clipboard adapter (tests / custom hosts). */
  adapter?: ClipboardAdapter | null
  /** Injectable insecure-context fallback (tests). */
  legacyCopy?: (text: string) => boolean
  /** Injectable notifier (tests). */
  notify?: (ok: boolean, message: string) => void
}

function defaultAdapter(): ClipboardAdapter | null {
  const nav = (globalThis as { navigator?: { ['clipboard']?: Partial<ClipboardAdapter> } }).navigator
  const clipboard = nav?.['clipboard']
  return clipboard && typeof clipboard.writeText === 'function'
    ? (clipboard as ClipboardAdapter)
    : null
}

function defaultLegacyCopy(text: string): boolean {
  if (typeof document === 'undefined' || !document.body) return false
  const area = document.createElement('textarea')
  area.value = text
  area.setAttribute('readonly', '')
  area.style.position = 'fixed'
  area.style.opacity = '0'
  document.body.appendChild(area)
  area.select()
  let ok = false
  try {
    ok = document.execCommand('copy')
  } catch {
    ok = false
  } finally {
    document.body.removeChild(area)
  }
  return ok
}

function defaultNotify(ok: boolean, message: string) {
  if (ok) ElMessage.success(message)
  else ElMessage.warning(message)
}

/**
 * Clipboard helper shared by every copy button.
 *
 * Tries the async Clipboard API, then the textarea + execCommand fallback for
 * insecure LAN HTTP origins, and only reports success when a copy path actually
 * succeeded.
 */
export function useClipboard(options: UseClipboardOptions = {}) {
  const copying = ref(false)

  async function copy(text: string, successMessage = '已复制'): Promise<boolean> {
    if (!text || copying.value) return false
    copying.value = true
    let ok = false
    try {
      const adapter = options.adapter === undefined ? defaultAdapter() : options.adapter
      if (adapter) {
        try {
          await adapter.writeText(text)
          ok = true
        } catch {
          ok = false
        }
      }
      if (!ok) {
        try {
          ok = (options.legacyCopy ?? defaultLegacyCopy)(text)
        } catch {
          ok = false
        }
      }
    } finally {
      copying.value = false
    }
    const notify = options.notify ?? defaultNotify
    if (ok) notify(true, successMessage)
    else notify(false, '复制失败，请手动选择文本复制')
    return ok
  }

  return { copy, copying }
}
