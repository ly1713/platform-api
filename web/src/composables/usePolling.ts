import { getCurrentInstance, onActivated, onDeactivated, onMounted, onUnmounted, ref } from 'vue'

export interface PollingContext {
  signal: AbortSignal
}

export interface UsePollingOptions {
  /** Base interval between ticks (ms). */
  interval?: number
  /** Silent polling stores the last error but does not invoke onError. */
  silent?: boolean
  /** Run a tick immediately when started. */
  immediate?: boolean
  /** Pause while the browser tab is hidden. */
  pauseWhenHidden?: boolean
  /** Multiply the delay after a failed tick (1 disables backoff). */
  backoff?: number
  /** Upper bound for the backed-off delay (ms). */
  maxInterval?: number
  /** Start automatically on mount/activation (disable for manual control in tests). */
  autoStart?: boolean
  onError?: (error: unknown) => void
}

function isAbortLike(error: unknown): boolean {
  const anyError = error as { name?: string; code?: string; canceled?: boolean } | null
  return Boolean(
    anyError
    && (anyError.canceled || anyError.name === 'AbortError' || anyError.name === 'CanceledError'
      || anyError.code === 'ERR_CANCELED'),
  )
}

/**
 * Non-overlapping polling with cancellation, backoff and keep-alive lifecycle.
 *
 * - Each tick receives an AbortSignal; ``stop()`` aborts an in-flight request.
 * - Defaults to silent: errors are kept in ``lastError`` instead of surfacing
 *   toasts, and no page-level loading flag is toggled.
 * - Inside a component it stops on unmount / deactivation and resumes on
 *   (re)activation; outside a component it starts immediately unless
 *   ``autoStart`` is false.
 */
export function usePolling(
  fn: (context: PollingContext) => Promise<void> | void,
  options: UsePollingOptions = {},
) {
  const interval = Math.max(1, options.interval ?? 5000)
  const silent = options.silent ?? true
  const immediate = options.immediate ?? true
  const pauseWhenHidden = options.pauseWhenHidden ?? true
  const backoff = Math.max(1, options.backoff ?? 1)
  const maxInterval = Math.max(interval, options.maxInterval ?? 60000)
  const autoStart = options.autoStart ?? true

  const isRunning = ref(false)
  const isBusy = ref(false)
  const lastError = ref<unknown>(null)

  let active = false
  let timer: ReturnType<typeof setTimeout> | null = null
  let controller: AbortController | null = null
  let busy = false
  let generation = 0
  let delay = interval
  let visibilityAttached = false

  function hidden(): boolean {
    return pauseWhenHidden && typeof document !== 'undefined' && document.hidden
  }

  function clearTimer() {
    if (timer !== null) {
      clearTimeout(timer)
      timer = null
    }
  }

  function attachVisibility() {
    if (visibilityAttached || typeof document === 'undefined') return
    document.addEventListener('visibilitychange', onVisibilityChange)
    visibilityAttached = true
  }

  function detachVisibility() {
    if (!visibilityAttached || typeof document === 'undefined') return
    document.removeEventListener('visibilitychange', onVisibilityChange)
    visibilityAttached = false
  }

  function onVisibilityChange() {
    if (!active) return
    if (document.hidden) {
      clearTimer()
    } else if (!busy && timer === null) {
      void tick()
    }
  }

  function schedule(nextDelay: number) {
    clearTimer()
    if (!active || hidden()) return
    timer = setTimeout(() => {
      timer = null
      void tick()
    }, nextDelay)
  }

  async function tick(): Promise<void> {
    if (!active || busy) return
    if (hidden()) return
    busy = true
    isBusy.value = true
    const gen = generation
    const ctrl = new AbortController()
    controller = ctrl
    try {
      await fn({ signal: ctrl.signal })
      if (gen === generation) {
        delay = interval
        lastError.value = null
      }
    } catch (error) {
      if (gen === generation) {
        if (isAbortLike(error) || ctrl.signal.aborted) {
          // Cancellation is expected on stop/deactivate.
        } else {
          lastError.value = error
          if (backoff > 1) delay = Math.min(maxInterval, Math.max(interval, delay * backoff))
          if (!silent) options.onError?.(error)
        }
      }
    } finally {
      if (controller === ctrl) controller = null
      busy = false
      isBusy.value = false
      if (gen === generation && active) schedule(delay)
    }
  }

  function start() {
    if (active) return
    active = true
    isRunning.value = true
    generation += 1
    delay = interval
    attachVisibility()
    if (hidden()) return
    if (immediate) void tick()
    else schedule(interval)
  }

  function stop() {
    active = false
    isRunning.value = false
    generation += 1
    clearTimer()
    detachVisibility()
    if (controller) {
      controller.abort()
      controller = null
    }
  }

  async function trigger(): Promise<void> {
    clearTimer()
    if (!active) {
      active = true
      isRunning.value = true
      generation += 1
      delay = interval
      attachVisibility()
    }
    await tick()
  }

  const instance = getCurrentInstance()
  if (instance) {
    onMounted(() => {
      if (autoStart) start()
    })
    onActivated(() => {
      if (autoStart) start()
    })
    onDeactivated(stop)
    onUnmounted(stop)
  } else if (autoStart) {
    start()
  }

  return { start, stop, trigger, isRunning, isBusy, lastError }
}
