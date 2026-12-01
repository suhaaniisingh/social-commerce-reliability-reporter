// TypeScript mirror of the API contract in backend/app/schemas.py.
// If the backend's shapes change, update these types to match;
// the compiler will then point at every place in the UI that needs fixing.

export type Platform = 'tiktok' | 'instagram' | 'unknown'
export type StoreUrlSource = 'in_caption' | 'user_provided' | 'guessed_from_brand' | 'none'
export type Confidence = 'high' | 'medium' | 'low'

export interface CheckRequest {
  caption?: string
  store_url?: string
  video_url?: string
}

export interface VideoInfo {
  platform: Platform
  video_id: string | null
  creator_handle: string | null
}

export interface Extraction {
  product: string | null
  brand: string | null
  store_url: string | null
  store_url_source: StoreUrlSource
  mentions_link_in_bio: boolean
  discount_code: string | null
  confidence: Confidence
  notes: string
}

export type SignalStatus = 'ok' | 'failed' | 'timeout'

export interface SignalResult {
  name: string
  label: string
  status: SignalStatus
  value: Record<string, unknown> | null
  explanation: string
  source: string | null // attribution required by some data sources (e.g. Google)
  duration_ms: number
}

export interface Reason {
  points: number
  text: string
  signal: string
  cap: number | null // set when this reason caps the score instead of adding points
}

export interface TrustScore {
  score: number // 0-100
  label: string // "Higher trust" | "Mixed signals" | "Lower trust"
  confidence: Confidence
  reasons: Reason[]
  notes: string[]
}

export type CheckStatus = 'queued' | 'running' | 'done' | 'failed'

// POST /api/checks answers with this right away; the check then runs in the background.
export interface CheckCreated {
  id: string
  status: CheckStatus
}

// GET /api/checks/{id}: poll until status is 'done' or 'failed'.
export interface CheckResponse {
  id: string
  status: CheckStatus
  created_at: string
  finished_at: string | null
  video: VideoInfo | null
  extraction: Extraction | null // null until the store has been worked out
  signals: SignalResult[] // the trust checks finished so far
  trust: TrustScore | null // set once done, if a store was found
  error: string | null // why it failed, safe to show
}
