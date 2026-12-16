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

export async function streamChat(
  sessionId: string,
  content: string,
  onEvent: (ev: ChatEvent) => void,
  model: string,
  reasoningEffort: string | null,
  skill?: string,
): Promise<void> {
  const resp = await request('/api/chat', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ session_id: sessionId, content, skill, model, reasoning_effort: reasoningEffort }),
  })
  if (!resp.body) throw new Error('服务端未返回聊天流')

  const reader = resp.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  while (true) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    let idx: number
    while ((idx = buffer.indexOf('\n\n')) !== -1) {
      const frame = buffer.slice(0, idx)
      buffer = buffer.slice(idx + 2)
      const line = frame.trim()
      if (!line.startsWith('data:')) continue
      onEvent(JSON.parse(line.slice(5).trim()) as ChatEvent)
    }
  }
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
