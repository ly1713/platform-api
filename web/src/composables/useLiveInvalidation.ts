import { getCurrentInstance, onActivated, onDeactivated, onMounted, onUnmounted } from 'vue'

export const LIVE_EVENT_NAME = 'xsai:events-changed'

export interface LiveEventDetail {
  id: number
  type: string
  resource: string | null
  resource_id: number | null
  [key: string]: unknown
}

export interface UseLiveInvalidationOptions {
  debounceMs?: number
  /** Injectable EventTarget for tests. */
  target?: EventTarget
  /** Subscribe immediately when used outside a component (tests). */
  immediate?: boolean
}

/**
 * Subscribe a page to live resource-invalidation events.
 *
 * The Layout connects to SSE once and re-broadcasts each event on ``window``
 * with the envelope detail.  Pages declare which resource types matter; bursts
 * are debounced to one reload.  Keep-alive pages subscribe on activation and
 * unsubscribe on deactivation so hidden pages do not refresh in the background.
 */
export function useLiveInvalidation(
  types: string | readonly string[],
  handler: (detail: LiveEventDetail) => void | Promise<void>,
  options: UseLiveInvalidationOptions = {},
) {
  const allowed = new Set(typeof types === 'string' ? [types] : Array.from(types))
  const debounceMs = Math.max(0, options.debounceMs ?? 250)
  const target = options.target ?? (typeof window !== 'undefined' ? window : undefined)

  let subscribed = false
  let timer: ReturnType<typeof setTimeout> | null = null
  let latest: LiveEventDetail | null = null

  function listener(event: Event) {
    const detail = (event as CustomEvent<LiveEventDetail>).detail
    if (!detail) return
    if (allowed.size > 0 && (!detail.resource || !allowed.has(detail.resource))) return
    latest = detail
    if (timer !== null) clearTimeout(timer)
    timer = setTimeout(() => {
      timer = null
      const current = latest
      latest = null
      if (!current) return
      try {
        const result = handler(current)
        if (result && typeof (result as Promise<void>).catch === 'function') {
          void (result as Promise<void>).catch(() => {})
        }
      } catch {
        // A page reload failure is reported by its own loader.
      }
    }, debounceMs)
  }

  function subscribe() {
    if (subscribed || !target) return
    target.addEventListener(LIVE_EVENT_NAME, listener)
    subscribed = true
  }

  function unsubscribe() {
    if (timer !== null) {
      clearTimeout(timer)
      timer = null
    }
    latest = null
    if (!subscribed || !target) return
    target.removeEventListener(LIVE_EVENT_NAME, listener)
    subscribed = false
  }

  const instance = getCurrentInstance()
  if (instance) {
    onMounted(subscribe)
    onActivated(subscribe)
    onDeactivated(unsubscribe)
    onUnmounted(unsubscribe)
  } else if (options.immediate ?? true) {
    subscribe()
  }

  return { subscribe, unsubscribe, isSubscribed: () => subscribed }
}
