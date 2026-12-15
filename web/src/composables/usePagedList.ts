import { computed, getCurrentInstance, onUnmounted, reactive, ref, type Ref } from 'vue'

export interface PagedListContext<F> {
  page: number
  pageSize: number
  offset: number
  limit: number
  filters: F
  signal: AbortSignal
}

export interface PagedListResult<T> {
  items: T[]
  total: number
}

export interface UsePagedListOptions<F> {
  pageSize?: number
  initialFilters?: F
  /** Start loading right away (default true). */
  immediate?: boolean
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
 * Server-driven pagination + filters + total, wired for ``PagedBar``.
 *
 * ``fetcher`` receives 1-based page + offset/limit/filters and must return the
 * backend's ``total`` (never a client-side slice of one page).  Stale responses
 * are discarded, and a new request aborts the previous one.
 */
export function usePagedList<T, F extends Record<string, unknown> = Record<string, unknown>>(
  fetcher: (context: PagedListContext<F>) => Promise<PagedListResult<T>>,
  options: UsePagedListOptions<F> = {},
) {
  const pageSize = Math.max(1, options.pageSize ?? 20)
  const initialFilters = { ...(options.initialFilters ?? ({} as F)) } as F
  const filters = reactive({ ...initialFilters }) as F
  const page = ref(1)
  const items = ref<T[]>([]) as Ref<T[]>
  const total = ref(0)
  const loading = ref(false)
  const error = ref<unknown>(null)
  const totalPages = computed(() => Math.max(1, Math.ceil(total.value / pageSize)))

  let sequence = 0
  let controller: AbortController | null = null

  async function load(opts: { silent?: boolean } = {}): Promise<void> {
    const id = ++sequence
    controller?.abort()
    const ctrl = new AbortController()
    controller = ctrl
    if (!opts.silent) loading.value = true
    try {
      const result = await fetcher({
        page: page.value,
        pageSize,
        offset: (page.value - 1) * pageSize,
        limit: pageSize,
        filters: { ...filters } as F,
        signal: ctrl.signal,
      })
      if (id !== sequence) return
      // Filtering/removal can shrink the result set below the current page.
      if (result.items.length === 0 && result.total > 0 && page.value > 1) {
        const lastPage = Math.max(1, Math.ceil(result.total / pageSize))
        page.value = lastPage
        await load({ silent: true })
        return
      }
      items.value = result.items
      total.value = result.total
      error.value = null
    } catch (err) {
      if (id !== sequence || isAbortLike(err)) return
      error.value = err
      if (!opts.silent) options.onError?.(err)
    } finally {
      if (id === sequence) {
        loading.value = false
        if (controller === ctrl) controller = null
      }
    }
  }

  async function reload(opts: { silent?: boolean } = {}): Promise<void> {
    await load(opts)
  }

  async function setPage(nextPage: number): Promise<void> {
    const target = Math.max(1, Math.floor(nextPage))
    if (target === page.value) return
    page.value = target
    await load()
  }

  async function setFilters(partial: Partial<F>): Promise<void> {
    Object.assign(filters, partial)
    page.value = 1
    await load()
  }

  async function resetFilters(): Promise<void> {
    for (const key of Object.keys(filters)) delete (filters as Record<string, unknown>)[key]
    Object.assign(filters, initialFilters)
    page.value = 1
    await load()
  }

  function dispose() {
    sequence += 1
    controller?.abort()
    controller = null
  }

  const instance = getCurrentInstance()
  if (instance) onUnmounted(dispose)

  if (options.immediate ?? true) void load()

  return {
    items,
    total,
    page,
    pageSize,
    totalPages,
    filters,
    loading,
    error,
    load,
    reload,
    setPage,
    setFilters,
    resetFilters,
    dispose,
  }
}
