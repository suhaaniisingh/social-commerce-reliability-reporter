import type { CheckCreated, CheckRequest, CheckResponse } from './types'

// Thrown for problems we can explain to the user in plain English.
export class CheckError extends Error {}

// FastAPI's 422 body: { detail: [{ msg: "Value error, ..." }, ...] }.
// Other errors we raise ourselves: { detail: "..." }.
function messageFrom(body: unknown): string | null {
  const detail = (body as { detail?: unknown })?.detail
  if (typeof detail === 'string') return detail
  if (Array.isArray(detail) && typeof detail[0]?.msg === 'string') {
    return detail[0].msg.replace(/^Value error, /, '')
  }
  return null
}

// Paths are relative ("/api/..."), so requests go to whatever origin served the page:
// the Vite dev proxy in development, the server itself in production.
async function call(path: string, init?: RequestInit): Promise<Response> {
  let response: Response
  try {
    response = await fetch(path, init)
  } catch {
    // fetch only throws when no response arrived at all (server down, offline).
    throw new CheckError("Couldn't reach the server. Check your connection and try again.")
  }
  if (!response.ok) {
    const detail = messageFrom(await response.json().catch(() => null))
    if (response.status === 422) throw new CheckError(detail ?? 'Please check what you entered and try again.')
    if (response.status === 404) throw new CheckError("That check doesn't exist. The link may be incomplete.")
    // 429 (too many checks) and 503 (the site's daily caption budget is used up) carry a readable detail.
    throw new CheckError(detail ?? `Something went wrong on our side (HTTP ${response.status}). Please try again.`)
  }
  return response
}

// POST /api/checks: answers at once (202) with the new check's ID; the check runs in the background.
export async function createCheck(request: CheckRequest): Promise<CheckCreated> {
  const response = await call('/api/checks', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(request),
  })
  return (await response.json()) as CheckCreated
}

// GET /api/checks/{id}: the check's status and everything found so far.
export async function getCheck(id: string, signal?: AbortSignal): Promise<CheckResponse> {
  const response = await call(`/api/checks/${encodeURIComponent(id)}`, { signal })
  return (await response.json()) as CheckResponse
}
