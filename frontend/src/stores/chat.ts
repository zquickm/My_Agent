import { readUsage, type ContextUsage } from './context'
import { computed, ref } from 'vue'
import { resolveSelection, restoreSelection, type Selection } from './models'
import { fetchModels, type ModelCatalog } from '../api/chat'
import { defineStore } from 'pinia'
import { finishParts, foldPart, type Part } from './activity'
import {
  ApiError, createSession, deleteSession, fetchProjects, fetchSessions, interruptAgent,
  loadHistory, pickProject, setSessionPinned, streamChat,
  type ChatEvent, type ProjectInfo, type SessionInfo,
} from '../api/chat'

export interface ChatNode {
  seq: number
  role: 'user' | 'assistant'
  text: string
  skill?: string
  done: boolean
  parts: Part[]
  lastSeq: number
  lastTime: number
  failed?: boolean
  interrupted?: boolean
}

export const useChatStore = defineStore('chat', () => {
  const contextUsage = ref<ContextUsage>()
  const nodes = ref<ChatNode[]>([])
  const busy = ref(false)
  const activeRunId = ref<string>()
  const stopping = ref(false)
  const error = ref('')
  const sessionId = ref(localStorage.getItem('my_agent_session') ?? '')
  const projectId = ref(Number(localStorage.getItem('my_agent_project')) || 1)
  const sessions = ref<SessionInfo[]>([])
  const catalog = ref<ModelCatalog>({ default_model: '', models: [] })
  const choice = ref<Selection>({ model: '', reasoning_effort: null })
  const currentModel = computed(() => catalog.value.models.find(m => m.id === choice.value.model))
  const latest = 'my_agent_last_model'
  const draftKey = (id: string) => 'my_agent_model_' + id

  function restoreModel(id: string, history: ChatEvent[]) {
    choice.value = restoreSelection(catalog.value, history,
      id ? localStorage.getItem(draftKey(id)) : null, localStorage.getItem(latest))
  }

  function choose(model: string, effort?: string) {
    if (busy.value) return
    choice.value = resolveSelection(catalog.value, model, effort)
    const saved = JSON.stringify(choice.value)
    localStorage.setItem(latest, saved)
    if (sessionId.value) localStorage.setItem(draftKey(sessionId.value), saved)
  }

  const projects = ref<ProjectInfo[]>([])
  const expandedProjects = ref(new Set<number>())
  const expandedKey = 'my_agent_expanded_projects'
  const projectSessions = computed(() => {
    const groups: Record<number, SessionInfo[]> = {}
    for (const session of sessions.value) {
      const group = groups[session.project_id] ??= []
      group.push(session)
    }
    for (const group of Object.values(groups)) {
      group.sort((a, b) => Number(b.pinned) - Number(a.pinned) || b.updated - a.updated)
    }
    return groups
  })
  function finish(ts?: number) {
    const node = nodes.value.at(-1)
    if (node?.role !== 'assistant' || node.done) return
    finishParts(node.parts, ts ?? node.lastTime, node.failed)
    node.done = true
  }

  function fold(ev: ChatEvent) {
    switch (ev.type) {
      case 'context_usage':
        contextUsage.value = readUsage(ev.payload)
        break
      case 'user_message': {
        finish()
        const { content, skill, skill_command } = ev.payload
        const rawText = String(content ?? '')
        const text = typeof skill_command === 'string'
          ? rawText.slice(skill_command.length).trimStart()
          : rawText
        nodes.value.push({
          seq: ev.seq,
          role: 'user',
          parts: [], lastSeq: ev.seq, lastTime: ev.ts,
          text,
          skill: typeof skill === 'string' ? skill : undefined,
          done: true,
        })
        break
      }
      case 'agent_start':
        finish()
        nodes.value.push({ seq: ev.seq, role: 'assistant', text: '', done: false,
          parts: [], lastSeq: ev.seq, lastTime: ev.ts })
        break
      case 'agent_end': {
        const node = nodes.value.at(-1)
        if (node?.role === 'assistant' && !node.done && ev.payload.status === 'interrupted') {
          node.interrupted = true
        }
        finish(ev.ts)
        break
      }
      case 'done':
        finish(ev.ts)
        break
      case 'error': {
        error.value = String(ev.payload.message ?? '未知错误')
        const node = nodes.value.at(-1)
        if (node?.role === 'assistant' && !node.done) node.failed = true
        break
      }
      default: {
        const node = nodes.value.at(-1)
        if (!node || node.role !== 'assistant' || node.done) break
        node.lastSeq = ev.seq
        node.lastTime = ev.ts
        foldPart(node.parts, ev)
        break
      }
    }
  }

  function resetView() {
    contextUsage.value = undefined
    nodes.value = []
    error.value = ''
  }

  async function perform(action: () => Promise<void>) {
    if (busy.value) return
    busy.value = true
    error.value = ''
    try {
      await action()
    } catch (e) {
      error.value = e instanceof Error ? e.message : String(e)
    } finally {
      busy.value = false
    }
  }

  function selectProject(id: number) {
    projectId.value = id
    localStorage.setItem('my_agent_project', String(id))
  }

  async function selectSession(id: string) {
    const history = id ? await loadHistory(id) : []
    sessionId.value = id
    localStorage.setItem('my_agent_session', id)
    resetView()
    restoreModel(id, history)
    for (const event of history) fold(event)
    finish()
  }

  function init() {
    return perform(async () => {
      const [allProjects, allSessions, models] = await Promise.all([fetchProjects(), fetchSessions(), fetchModels()])
      catalog.value = models
      projects.value = allProjects
      sessions.value = allSessions
      const session = allSessions.find(item => item.session_id === sessionId.value)
      const project = allProjects.find(item => item.id === projectId.value) ?? allProjects[0]
      selectProject(session?.project_id ?? project?.id ?? 1)
      restoreExpandedProjects()
      await selectSession(session?.session_id ?? '')
    })
  }

  function restoreExpandedProjects() {
    // 空数组表示用户主动收起了所有项目。
    let saved: unknown
    try {
      saved = JSON.parse(localStorage.getItem(expandedKey) ?? 'null')
    } catch {
      saved = null
    }
    const ids = Array.isArray(saved) ? saved : [projectId.value]
    expandedProjects.value = new Set(projects.value.map(p => p.id).filter(id => ids.includes(id)))
  }

  function toggleProject(id: number, expand = !expandedProjects.value.has(id)) {
    if (expand) expandedProjects.value.add(id)
    else expandedProjects.value.delete(id)
    localStorage.setItem(expandedKey, JSON.stringify([...expandedProjects.value]))
  }

  function addProject() {
    return perform(async () => {
      const project = await pickProject()
      if (!project) return
      if (!projects.value.some(item => item.id === project.id)) projects.value.push(project)
      toggleProject(project.id, true)
    })
  }

  function switchSession(session: SessionInfo) {
    return perform(async () => {
      if (session.session_id === sessionId.value) return
      await selectSession(session.session_id)
      selectProject(session.project_id)
    })
  }

  async function openNewSession(id = projectId.value) {
    const session = await createSession(id)
    selectProject(id)
    toggleProject(id, true)
    if (sessionId.value === session.session_id) return
    if (!sessions.value.some(item => item.session_id === session.session_id)) {
      sessions.value.unshift(session)
    }
    restoreModel(session.session_id, [])
    sessionId.value = session.session_id
    localStorage.setItem('my_agent_session', session.session_id)
    resetView()
  }

  function newSession(id: number) {
    return perform(() => openNewSession(id))
  }

  function togglePinned(session: SessionInfo) {
    return perform(async () => {
      await setSessionPinned(session.session_id, !session.pinned)
      session.pinned = !session.pinned
    })
  }

  function removeSession(id: string) {
    return perform(async () => {
      await deleteSession(id)
      localStorage.removeItem(draftKey(id))
      sessions.value = sessions.value.filter(item => item.session_id !== id)
      if (sessionId.value === id) await selectSession('')
    })
  }

  function send(content: string, skill?: string) {
    if (!content.trim()) return
    return perform(async () => {
      if (!sessions.value.some(item => item.session_id === sessionId.value)) {
        await openNewSession()
      }
      const id = sessionId.value
      try {
        const { model, reasoning_effort } = choice.value
        await streamChat(id, content, ev => {
          if (ev.type === 'agent_start') {
            if (typeof ev.payload.run_id === 'string') activeRunId.value = ev.payload.run_id
            localStorage.removeItem(draftKey(id))
          } else if (ev.type === 'agent_end') {
            activeRunId.value = undefined
            stopping.value = false
          }
          fold(ev)
        }, model, reasoning_effort, skill)
      } finally {
        activeRunId.value = undefined
        stopping.value = false
        finish()
        sessions.value = await fetchSessions().catch(() => sessions.value)
      }
    })
  }

  async function stop() {
    const runId = activeRunId.value
    if (!runId || stopping.value) return
    stopping.value = true
    error.value = ''
    try {
      await interruptAgent(sessionId.value, 'main', runId)
    } catch (e) {
      // 任务刚自然结束时后端会返回 409，等待流尾的 agent_end 收尾即可。
      if (e instanceof ApiError && e.status === 409) return
      if (activeRunId.value === runId) {
        stopping.value = false
        error.value = '停止请求失败：' + (e instanceof Error ? e.message : String(e))
      }
    }
  }

  return {
    catalog, choice, currentModel, choose, contextUsage,
    nodes, busy, activeRunId, stopping, error,
    sessionId, sessions, projects, projectId, projectSessions,
    expandedProjects, init, addProject, toggleProject, switchSession, newSession, togglePinned, removeSession,
    send, stop,
  }
})
