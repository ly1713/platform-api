/** Persisted SSE cursor so a reload resumes after the last delivered event. */
export const LAST_EVENT_ID_KEY = 'xsai.lastEventId'

export function readLastEventId(): string {
  try {
    return localStorage.getItem(LAST_EVENT_ID_KEY) || ''
  } catch {
    return ''
  }
}

export function writeLastEventId(id: string | number | null | undefined) {
  if (id === null || id === undefined || id === '') return
  try {
    localStorage.setItem(LAST_EVENT_ID_KEY, String(id))
  } catch {
    // Storage may be unavailable in private mode; the in-memory cursor still works.
  }
}

export function clearLastEventId() {
  try {
    localStorage.removeItem(LAST_EVENT_ID_KEY)
  } catch {
    // ignore
  }
}
