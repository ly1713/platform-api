import { test, expect } from 'bun:test'
import { nextTick } from 'vue'
import { useAction } from './useAction'
import { useClipboard } from './useClipboard'
import { useLiveInvalidation, LIVE_EVENT_NAME, type LiveEventDetail } from './useLiveInvalidation'
import { usePagedList } from './usePagedList'
import { usePolling } from './usePolling'

function sleep(ms: number) {
  return new Promise<void>((resolve) => setTimeout(resolve, ms))
}

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

test('useAction single-flights duplicate submissions', async () => {
  const gate = deferred<number>()
  let calls = 0
  const { run, loading } = useAction(async (value: number) => {
    calls += 1
    if (value === 1) return gate.promise
    return value
  })
  expect(loading.value).toBe(false)
  const first = run(1)
  expect(loading.value).toBe(true)
  const second = run(2)
  expect(await second).toBeUndefined()
  expect(calls).toBe(1)
  gate.resolve(42)
  expect(await first).toBe(42)
  await nextTick()
  expect(loading.value).toBe(false)
  // Once finished the guard releases and the action can run again.
  expect(await run(3)).toBe(3)
  expect(calls).toBe(2)
})

test('usePolling never overlaps and stops cleanly', async () => {
  let calls = 0
  let concurrent = 0
  let maxConcurrent = 0
  const polling = usePolling(async () => {
    calls += 1
    concurrent += 1
    maxConcurrent = Math.max(maxConcurrent, concurrent)
    await sleep(25)
    concurrent -= 1
  }, { interval: 5, autoStart: false, immediate: false })

  polling.start()
  await sleep(90)
  polling.stop()
  const atStop = calls
  await sleep(40)

  expect(calls).toBeGreaterThanOrEqual(2)
  expect(maxConcurrent).toBe(1)
  expect(calls).toBe(atStop)
  expect(polling.isRunning.value).toBe(false)
})

test('usePolling aborts the in-flight signal on stop', async () => {
  const state: { signal: AbortSignal | null } = { signal: null }
  const polling = usePolling(({ signal }) => {
    state.signal = signal
    return new Promise<void>((_resolve, reject) => {
      signal.addEventListener('abort', () => reject(new Error('aborted')), { once: true })
    })
  }, { interval: 1000, autoStart: false })

  const pending = polling.trigger()
  await sleep(5)
  expect(state.signal?.aborted).toBe(false)
  polling.stop()
  await pending
  expect(state.signal?.aborted).toBe(true)
})

test('usePolling keeps silent errors quiet and records lastError', async () => {
  const reported: unknown[] = []
  const polling = usePolling(async () => {
    throw new Error('offline')
  }, {
    interval: 1000,
    autoStart: false,
    silent: true,
    onError: (e) => reported.push(e),
  })
  await polling.trigger()
  expect(reported).toHaveLength(0)
  expect((polling.lastError.value as Error).message).toBe('offline')
  polling.stop()
})

test('usePolling reports errors when not silent', async () => {
  const reported: unknown[] = []
  const polling = usePolling(async () => {
    throw new Error('boom')
  }, {
    interval: 1000,
    autoStart: false,
    silent: false,
    onError: (e) => reported.push(e),
  })
  await polling.trigger()
  expect(reported).toHaveLength(1)
  polling.stop()
})

test('useClipboard only reports success after a copy path succeeds', async () => {
  const notices: [boolean, string][] = []
  const ok = useClipboard({
    adapter: { writeText: async () => {} },
    notify: (success, message) => notices.push([success, message]),
  })
  expect(await ok.copy('sk-abc', '已复制 Key')).toBe(true)
  expect(notices).toEqual([[true, '已复制 Key']])

  const fallbackNotices: [boolean, string][] = []
  let legacyText = ''
  const fallback = useClipboard({
    adapter: { writeText: async () => { throw new Error('insecure context') } },
    legacyCopy: (text) => { legacyText = text; return true },
    notify: (success, message) => fallbackNotices.push([success, message]),
  })
  expect(await fallback.copy('sk-lan')).toBe(true)
  expect(legacyText).toBe('sk-lan')
  expect(fallbackNotices).toEqual([[true, '已复制']])

  const failNotices: [boolean, string][] = []
  const failed = useClipboard({
    adapter: null,
    legacyCopy: () => false,
    notify: (success, message) => failNotices.push([success, message]),
  })
  expect(await failed.copy('secret')).toBe(false)
  expect(failNotices).toHaveLength(1)
  expect(failNotices[0][0]).toBe(false)
  expect(failNotices[0][1]).not.toContain('已复制')
})

test('usePagedList drives server pagination, filters and totals', async () => {
  const calls: { page: number; offset: number; limit: number; filters: Record<string, unknown> }[] = []
  const list = usePagedList<number, { status: string; key_id: string }>(async (ctx) => {
    calls.push({ page: ctx.page, offset: ctx.offset, limit: ctx.limit, filters: ctx.filters })
    return { items: [ctx.page], total: 45 }
  }, {
    pageSize: 20,
    immediate: false,
    initialFilters: { status: '', key_id: '' },
  })

  await list.load()
  expect(list.items.value).toEqual([1])
  expect(list.total.value).toBe(45)
  expect(list.totalPages.value).toBe(3)
  expect(calls[0]).toEqual({ page: 1, offset: 0, limit: 20, filters: { status: '', key_id: '' } })

  await list.setPage(2)
  expect(list.page.value).toBe(2)
  expect(calls[1].offset).toBe(20)

  await list.setFilters({ status: 'error' })
  expect(list.page.value).toBe(1)
  expect(calls[2].filters).toEqual({ status: 'error', key_id: '' })
  expect(calls[2].offset).toBe(0)

  // The backend total stays authoritative even when it shrinks below the page.
  list.total.value = 5
  expect(list.totalPages.value).toBe(1)
})

test('usePagedList discards stale out-of-order responses', async () => {
  const gates = [deferred<{ items: string[]; total: number }>(), deferred<{ items: string[]; total: number }>()]
  let call = 0
  const list = usePagedList<string>(async () => gates[call++].promise, { immediate: false })
  const first = list.load()
  const second = list.load()
  gates[1].resolve({ items: ['new'], total: 1 })
  await second
  gates[0].resolve({ items: ['old'], total: 1 })
  await first
  expect(list.items.value).toEqual(['new'])
})

test('useLiveInvalidation filters resources, debounces bursts and unsubscribes', async () => {
  const target = new EventTarget()
  const received: LiveEventDetail[] = []
  const live = useLiveInvalidation(['asset'], (detail) => {
    received.push(detail)
  }, { target, debounceMs: 15, immediate: false })

  live.subscribe()
  target.dispatchEvent(new CustomEvent(LIVE_EVENT_NAME, {
    detail: { id: 1, type: 'crawl_done', resource: 'crawl_task', resource_id: 7 },
  }))
  await sleep(25)
  expect(received).toHaveLength(0)

  target.dispatchEvent(new CustomEvent(LIVE_EVENT_NAME, {
    detail: { id: 2, type: 'asset_status', resource: 'asset', resource_id: 10 },
  }))
  target.dispatchEvent(new CustomEvent(LIVE_EVENT_NAME, {
    detail: { id: 3, type: 'asset_status', resource: 'asset', resource_id: 11 },
  }))
  await sleep(30)
  expect(received).toHaveLength(1)
  expect(received[0].resource_id).toBe(11)

  live.unsubscribe()
  target.dispatchEvent(new CustomEvent(LIVE_EVENT_NAME, {
    detail: { id: 4, type: 'asset_status', resource: 'asset', resource_id: 12 },
  }))
  await sleep(25)
  expect(received).toHaveLength(1)
})
