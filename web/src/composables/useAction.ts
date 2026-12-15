import { ref } from 'vue'

/**
 * Single-flight async action guard.
 *
 * ``run`` ignores duplicate calls while a previous invocation is pending and
 * exposes ``loading`` for button ``:loading`` / ``:disabled`` bindings.  Errors
 * propagate to the caller (which usually shows inline feedback) so callers can
 * decide how to report them.
 */
export function useAction<Args extends unknown[], Result>(
  fn: (...args: Args) => Promise<Result>,
) {
  const loading = ref(false)
  let pending = false

  async function run(...args: Args): Promise<Result | undefined> {
    if (pending) return undefined
    pending = true
    loading.value = true
    try {
      return await fn(...args)
    } finally {
      pending = false
      loading.value = false
    }
  }

  return { run, loading }
}
