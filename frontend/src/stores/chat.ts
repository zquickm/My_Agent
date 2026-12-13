import { computed, ref } from 'vue'
import { defineStore } from 'pinia'
import {
  createSession, deleteSession, fetchProjects, fetchSessions, loadHistory, pickProject,
  setSessionPinned, streamChat, type ChatEvent, type ProjectInfo, type SessionInfo,
} from '../api/chat'

export interface ChatNode {
  seq: number
  role: 'user' | 'assistant'
  text: string
  skill?: string
  done: boolean
}

export const useChatStore = defineStore('chat', () => {
  const nodes = ref<ChatNode[]>([])
  const busy = ref(false)
  const error = ref('')
  const sessionId = ref(localStorage.getItem('my_agent_session') ?? '')
  const projectId = ref(Number(localStorage.getItem('my_agent_project')) || 1)
  const sessions = ref<SessionInfo[]>([])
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
  let openSeq: number | null = null

  function fold(ev: ChatEvent) {
    switch (ev.type) {
      case 'user_message': {
        const { content, skill, skill_command } = ev.payload
        const rawText = String(content ?? '')
        const text = typeof skill_command === 'string'
          ? rawText.slice(skill_command.length).trimStart()
          : rawText
        nodes.value.push({
          seq: ev.seq,
          role: 'user',
          text,
          skill: typeof skill === 'string' ? skill : undefined,
          done: true,
        })
        break
      }
      case 'agent_start':
        nodes.value.push({ seq: ev.seq, role: 'assistant', text: '', done: false })
        openSeq = ev.seq
        break
      case 'text_delta': {
        const node = nodes.value.find((n) => n.seq === openSeq)
        if (node) node.text += String(ev.payload.content ?? '')
        break
      }
      case 'agent_end': {
        const node = nodes.value.find((n) => n.seq === openSeq)
        if (node) node.done = true
        openSeq = null
        break
      }
      case 'error':
        error.value = String(ev.payload.message ?? '未知错误')
        break
    }
  }

  function resetView() {
    nodes.value = []
    openSeq = null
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
    for (const event of history) fold(event)
  }

  function init() {
    return perform(async () => {
      const [allProjects, allSessions] = await Promise.all([fetchProjects(), fetchSessions()])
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
      try {
        await streamChat(sessionId.value, content, fold, skill)
      } finally {
        sessions.value = await fetchSessions().catch(() => sessions.value)
      }
    })
  }

  return {
    nodes, busy, error, sessionId, sessions, projects, projectId, projectSessions,
    expandedProjects, init, addProject, toggleProject, switchSession, newSession, togglePinned, removeSession, send,
  }
})
