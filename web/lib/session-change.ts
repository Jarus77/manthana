export const SESSION_CHANGED = 'manthana:thread-session-changed'
export const SESSION_STORAGE = 'manthana-session-change'

export function notifySessionChange() {
  window.dispatchEvent(new Event(SESSION_CHANGED))
  try {
    window.localStorage.setItem(SESSION_STORAGE, crypto.randomUUID())
  } catch {
    // The current tab still clears its projections when storage is unavailable.
  }
}
