// Calls to the FastAPI backend (edgar_rag/api.py).

async function json(url, options) {
  const res = await fetch(url, options)
  if (!res.ok) {
    const body = await res.json().catch(() => ({}))
    throw new Error(body.detail || `${res.status} ${res.statusText}`)
  }
  return res.json()
}

export const api = {
  health: () => json('/api/health'),
  companies: () => json('/api/companies'),
  filings: (ticker) => json(`/api/companies/${encodeURIComponent(ticker)}/filings`),
  trend: (params) => json('/api/trend?' + new URLSearchParams(params)),
  sessions: () => json('/api/sessions'),
  newSession: () => json('/api/sessions', { method: 'POST' }),
  session: (id) => json(`/api/sessions/${id}`),
  deleteSession: (id) => json(`/api/sessions/${id}`, { method: 'DELETE' }),
}

// The user's Groq API key lives only in this tab's sessionStorage: never in the repo, a file or the server.
const KEY_NAME = 'edgar-groq-key'
export function loadApiKey() {
  try { return sessionStorage.getItem(KEY_NAME) || '' } catch { return '' }
}
export function saveApiKey(key) {
  try { key ? sessionStorage.setItem(KEY_NAME, key) : sessionStorage.removeItem(KEY_NAME) } catch { /* storage blocked */ }
}

// POST a question and call onEvent(name, data) for every Server-Sent Event of the answer stream.
export async function ask(sessionId, body, onEvent, apiKey) {
  const headers = { 'Content-Type': 'application/json' }
  if (apiKey) headers['X-Groq-Api-Key'] = apiKey
  const res = await fetch(`/api/sessions/${sessionId}/ask`, { method: 'POST', headers, body: JSON.stringify(body) })
  if (!res.ok) {
    const detail = await res.json().catch(() => ({}))
    throw new Error(detail.detail || `${res.status} ${res.statusText}`)
  }
  const reader = res.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  for (;;) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    let end
    while ((end = buffer.indexOf('\n\n')) >= 0) {
      const block = buffer.slice(0, end)
      buffer = buffer.slice(end + 2)
      let event = 'message'
      let data = ''
      for (const line of block.split('\n')) {
        if (line.startsWith('event: ')) event = line.slice(7)
        else if (line.startsWith('data: ')) data += line.slice(6)
      }
      if (data) onEvent(event, JSON.parse(data))
    }
  }
}
