export interface ChatEvent {
  type: string
  agent: string
  payload: Record<string, unknown>
  seq: number
  ts: number
}

export interface SessionInfo {
  session_id: string
  project_id: number
  title: string
  pinned: boolean
  n_events: number
  updated: number
}

export interface ProjectInfo {
  id: number
  name: string
  path: string
}

export interface MemorySettings {
  global_memory: boolean
  cross_project_search: boolean
}

export interface UserProfile {
  content: string
  revision: string | null
}

const profilePath = '/api/settings/memory/profile'

export async function getUserProfile(): Promise<UserProfile> {
  return (await request(profilePath, { cache: 'no-store' })).json()
}

export async function saveUserProfile(profile: UserProfile): Promise<UserProfile> {
  return (await request(profilePath, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(profile),
  })).json()
}

export async function getMemorySettings(): Promise<MemorySettings> {
  return (await request('/api/settings/memory')).json()
}

export async function updateMemorySettings(changes: Partial<MemorySettings>): Promise<MemorySettings> {
  return (await request('/api/settings/memory', {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(changes),
  })).json()
}

export interface MemoryEntry {
  name: string
  type: 'user' | 'feedback' | 'project' | 'reference'
  title: string
  description: string
  updated_at: string
  revision: string
  pinned: boolean
  needs_review: boolean
}

export interface MemoryDetail extends MemoryEntry {
  content: string
}

export function projectMemory(id: number) {
  const base = `/api/projects/${id}/memories`
  const path = (name: string) => base + '/' + encodeURIComponent(name)
  return {
    list: async (): Promise<MemoryEntry[]> => (await request(base)).json(),
    read: async (name: string): Promise<MemoryDetail> => (await request(path(name))).json(),
    edit: async (entry: MemoryEntry, changes: Partial<Pick<MemoryDetail, 'title' | 'description' | 'content' | 'pinned' | 'type'>>) =>
      request(path(entry.name), {
        method: 'PATCH', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...changes, revision: entry.revision }),
      }),
    remove: (entry: MemoryEntry) => request(path(entry.name) + '?revision=' + encodeURIComponent(entry.revision),
      { method: 'DELETE' }),
  }
}

export class ApiError extends Error {
  status: number

  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

async function request(path: string, options?: RequestInit): Promise<Response> {
  const response = await fetch(path, options)
  if (!response.ok) {
    const error = await response.json().catch(() => null) as { detail?: unknown } | null
    throw new ApiError(
      response.status,
      typeof error?.detail === 'string' ? error.detail : `请求失败（${response.status}）`,
    )
  }
  return response
}

export async function fetchProjects(): Promise<ProjectInfo[]> {
  return (await request('/api/projects')).json()
}

export async function pickProject(): Promise<ProjectInfo | null> {
  return (await request('/api/projects/pick', { method: 'POST' })).json()
}

export async function createSession(projectId: number): Promise<SessionInfo> {
  const response = await request('/api/sessions', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ project_id: projectId }),
  })
  return response.json()
}

export async function setSessionPinned(id: string, pinned: boolean): Promise<void> {
  await request(`/api/sessions/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ pinned }),
  })
}

export async function deleteSession(id: string): Promise<void> {
  await request(`/api/sessions/${encodeURIComponent(id)}`, { method: 'DELETE' })
}

export interface ModelInfo {
  id: string
  name: string
  context_window?: number | null
  reasoning_levels: string[]
  default_effort: string | null
}

export interface ModelCatalog {
  default_model: string
  models: ModelInfo[]
}

export async function fetchModels(): Promise<ModelCatalog> {
  return (await request('/api/models')).json()
}

export interface RunState {
  run_id: string | null
  owner: string
  revision: number
  status: 'idle' | 'running' | 'pausing' | 'paused'
  freeze_seq: number | null
  open: boolean
  problem: string
  queue: { id: string; content: string; skill?: string; queue: 'turn' | 'step' }[]
}

export type Control = 'pause' | 'resume' | 'steer' | 'remove'

async function postRun(path: string, body: object): Promise<RunState> {
  return (await request(path, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })).json()
}

export function submitRun(session_id: string, content: string, model: string,
  reasoning_effort: string | null, skill?: string) {
  return postRun('/api/runs', { session_id, content, skill, model, reasoning_effort })
}

export function controlRun(id: string, owner: string, action: Control, seq: number, message_id?: string) {
  return postRun('/api/sessions/' + encodeURIComponent(id) + '/control', { owner, action, seq, message_id })
}

export function rewriteTurn(id: string, seq: number, last_user_ts: number, content?: string) {
  return postRun('/api/sessions/' + encodeURIComponent(id) + '/rewrite', { seq, last_user_ts, content })
}

export async function loadHistory(sessionId: string): Promise<ChatEvent[]> {
  return (await request(`/api/sessions/${encodeURIComponent(sessionId)}/events`)).json()
}

export async function interruptAgent(sessionId: string, agentId: string, runId: string) {
  const [session, agent, run] = [sessionId, agentId, runId].map(encodeURIComponent)
  await request(`/api/sessions/${session}/agents/${agent}/runs/${run}/interrupt`, { method: 'POST' })
}

export async function fetchSessions(): Promise<SessionInfo[]> {
  return (await request('/api/sessions')).json()
}

export interface SkillInfo {
  name: string
  description: string
  version: string
}

/** 获取当前生效的技能清单。 */
export async function fetchSkills(signal: AbortSignal): Promise<SkillInfo[]> {
  const response = await fetch('/api/skills', { signal })
  if (!response.ok) throw new Error(`加载技能失败：${response.status}`)
  return response.json()
}
