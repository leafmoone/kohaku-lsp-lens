/**
 * Shared reactive store and REST API client for kohaku-lsp-lens.
 *
 * Manages adaptive GET /status polling (fast when busy or inspector open,
 * slower when idle, paused when document is hidden), plus POST /settings,
 * POST /scan, GET /outline, and POST /stop-servers.
 */

import { effectScope, reactive, watch } from "vue"
import * as sdk from "@kohakuterrarium/ui-sdk"

import {
  ALL_WORKSPACES_VALUE,
  DEFAULT_SETTINGS,
  extractApiError,
  isAllWorkspaces,
  normalizeSettings,
  resolveWorkspaceForFilePath,
} from "./utils.js"

const ACTIVE_POLL_MS = 3000
const IDLE_POLL_MS = 10000
const TURN_END_DEBOUNCE_MS = 250

let activeStore = null

export function createLspLensStore(kt) {
  const state = reactive({
    status: null,
    statusLoading: false,
    statusError: "",
    lastUpdatedAt: 0,
    settings: { ...DEFAULT_SETTINGS },
    settingsSaving: false,
    settingsError: "",
    selectedWorkspace: ALL_WORKSPACES_VALUE,
    manualWorkspace: "",
    inspectorActive: false,
    dockHiddenOverride: false,
    scanLoading: false,
    scanResult: null,
    scanError: "",
    outlineLoading: false,
    outlineData: null,
    outlineError: "",
    stoppingServers: false,
    work: {
      sessionId: "",
      creatureId: "",
      busy: false,
    },
  })

  let disposed = false
  let statusGeneration = 0
  let outlineGeneration = 0
  let pollTimer = null
  let turnEndTimer = null
  let workScope = null
  let visibilityBound = false

  const alertViews = new Set()
  let lastBlockers = null

  function subscribeBlockers(tr) {
    alertViews.add(tr)
    return () => {
      alertViews.delete(tr)
      if (!alertViews.size) lastBlockers = null
    }
  }

  async function checkBlockers(data, params) {
    const { notifyDesktop } = sdk
    if (!alertViews.size || typeof notifyDesktop !== "function") return
    if (!state.settings.enabled || !state.settings.auto_diagnostics) {
      lastBlockers = null
      return
    }
    if (!Array.isArray(data?.recent_events)) return
    const scope = JSON.stringify(params)
    const previous = lastBlockers?.scope === scope ? lastBlockers.keys : null
    const keys = new Set()
    let count = 0
    // STOP is an auto-check delta, not a persistent diagnostic or a manual scan result.
    for (const event of data.recent_events) {
      if (!["write", "multi_edit"].includes(event?.tool_name)) continue
      if (!Number.isInteger(event.new_errors) || event.new_errors <= 0) continue
      const key = JSON.stringify([event.timestamp, event.session_id, event.agent_name, event.path])
      if (previous && !previous.has(key) && !keys.has(key)) count += event.new_errors
      keys.add(key)
    }
    lastBlockers = { scope, keys }
    if (!count) return
    const tr = alertViews.values().next().value
    try {
      await notifyDesktop(tr("extension.name", null), tr("alerts.blockers", { count }))
    } catch (err) {
      console.warn("[kohaku-lsp-lens] Desktop notification failed", err)
    }
  }

  function resolveEffectiveWorkspace() {
    if (state.manualWorkspace.trim()) return state.manualWorkspace.trim()
    if (state.selectedWorkspace.trim()) return state.selectedWorkspace.trim()
    return ALL_WORKSPACES_VALUE
  }

  function resolveConcreteWorkspace(explicitWorkspace, filePath) {
    const candidate = String(explicitWorkspace || "").trim()
    if (candidate && !isAllWorkspaces(candidate)) return candidate
    const manual = state.manualWorkspace.trim()
    if (manual && !isAllWorkspaces(manual)) return manual
    const selected = state.selectedWorkspace.trim()
    if (selected && !isAllWorkspaces(selected)) return selected
    const workspaces =
      state.status && Array.isArray(state.status.workspaces) ? state.status.workspaces : []
    const activeField =
      state.status && typeof state.status.active_workspace === "string"
        ? state.status.active_workspace.trim()
        : ""
    return resolveWorkspaceForFilePath(filePath, workspaces, activeField)
  }

  function isDocumentHidden() {
    return typeof document !== "undefined" && document.hidden === true
  }

  function clearPollTimer() {
    if (pollTimer !== null) {
      clearTimeout(pollTimer)
      pollTimer = null
    }
  }

  function nextPollDelayMs() {
    if (state.inspectorActive || state.work.busy) {
      return ACTIVE_POLL_MS
    }
    return IDLE_POLL_MS
  }

  function scheduleNextPoll() {
    clearPollTimer()
    if (disposed || isDocumentHidden()) return
    pollTimer = setTimeout(() => {
      pollTimer = null
      if (disposed || isDocumentHidden()) return
      void fetchStatus(null, null).finally(() => {
        scheduleNextPoll()
      })
    }, nextPollDelayMs())
  }

  function onVisibilityChange() {
    if (disposed) return
    if (isDocumentHidden()) {
      clearPollTimer()
    } else {
      void fetchStatus(null, null).finally(() => {
        scheduleNextPoll()
      })
    }
  }

  function ensureVisibilityListener() {
    if (visibilityBound || typeof document === "undefined") return
    document.addEventListener("visibilitychange", onVisibilityChange)
    visibilityBound = true
  }

  async function fetchStatus(sessionOverride, workspaceOverride) {
    if (disposed || !kt || !kt.api) return null
    const mine = ++statusGeneration
    state.statusLoading = true
    state.statusError = ""
    const params = {}
    const sid =
      typeof sessionOverride === "string" ? sessionOverride.trim() : state.work.sessionId.trim()
    const rawWs =
      typeof workspaceOverride === "string"
        ? workspaceOverride.trim()
        : state.manualWorkspace.trim() || state.selectedWorkspace.trim()
    const ws = rawWs || ALL_WORKSPACES_VALUE
    if (ws === ALL_WORKSPACES_VALUE) {
      params.workspace = ALL_WORKSPACES_VALUE
    } else {
      if (sid) params.session_id = sid
      params.workspace = ws
    }

    try {
      const resp = await kt.api.get("/status", { params })
      if (disposed || mine !== statusGeneration) return null
      const data = resp && resp.data ? resp.data : null
      state.status = data
      state.lastUpdatedAt = Date.now()
      if (data && data.settings && typeof data.settings === "object") {
        const normalized = normalizeSettings(data.settings)
        Object.assign(state.settings, normalized)
      }
      void checkBlockers(data, params)
      return data
    } catch (err) {
      if (!disposed && mine === statusGeneration) {
        state.statusError = extractApiError(err)
      }
      return null
    } finally {
      if (!disposed && mine === statusGeneration) {
        state.statusLoading = false
      }
    }
  }

  async function updateSettings(partial) {
    if (disposed || !kt || !kt.api) return null
    state.settingsSaving = true
    state.settingsError = ""
    try {
      const resp = await kt.api.post("/settings", partial)
      if (disposed) return null
      const saved = normalizeSettings(resp && resp.data ? resp.data : partial)
      Object.assign(state.settings, saved)
      if (state.status && typeof state.status === "object") {
        state.status = { ...state.status, settings: { ...saved } }
      }
      if (saved.dock_overlay_visible) {
        state.dockHiddenOverride = false
      }
      return saved
    } catch (err) {
      if (!disposed) {
        state.settingsError = extractApiError(err)
      }
      throw err
    } finally {
      if (!disposed) {
        state.settingsSaving = false
      }
    }
  }

  async function runScan(workspace, targetPath) {
    if (disposed || !kt || !kt.api) return null
    state.scanLoading = true
    state.scanError = ""
    const rawWs = String(workspace || "").trim()
    const cleanPath = String(targetPath || "").trim()
    const scanWs = rawWs && !isAllWorkspaces(rawWs) ? rawWs : resolveConcreteWorkspace("", cleanPath)
    const payload = {
      workspace: scanWs || null,
      path: cleanPath || null,
      severity: "all",
    }
    try {
      const resp = await kt.api.post("/scan", payload)
      if (disposed) return null
      const data = resp && resp.data ? resp.data : null
      state.scanResult = data
      await fetchStatus(null, null)
      return data
    } catch (err) {
      if (!disposed) {
        state.scanError = extractApiError(err)
      }
      throw err
    } finally {
      if (!disposed) {
        state.scanLoading = false
      }
    }
  }

  async function fetchOutline(workspace, filePath) {
    if (disposed || !kt || !kt.api) return null
    const pathStr = String(filePath || "").trim()
    const ws = resolveConcreteWorkspace(workspace, pathStr)
    if (!ws || !pathStr) {
      state.outlineError = "Workspace and file path are required."
      return null
    }
    const mine = ++outlineGeneration
    state.outlineLoading = true
    state.outlineError = ""
    try {
      const resp = await kt.api.get("/outline", {
        params: { workspace: ws, path: pathStr },
      })
      if (disposed || mine !== outlineGeneration) return null
      const data = resp && resp.data ? resp.data : null
      state.outlineData = data
      return data
    } catch (err) {
      if (!disposed && mine === outlineGeneration) {
        state.outlineError = extractApiError(err)
      }
      return null
    } finally {
      if (!disposed && mine === outlineGeneration) {
        state.outlineLoading = false
      }
    }
  }

  async function stopServers(workspace) {
    if (disposed || !kt || !kt.api) return null
    state.stoppingServers = true
    try {
      const rawWs = String(workspace || "").trim()
      const payload = {
        workspace: rawWs && !isAllWorkspaces(rawWs) ? rawWs : null,
      }
      const resp = await kt.api.post("/stop-servers", payload)
      if (disposed) return null
      const data = resp && resp.data ? resp.data : { stopped: 0 }
      await fetchStatus(null, null)
      return data
    } finally {
      if (!disposed) {
        state.stoppingServers = false
      }
    }
  }

  function setSelectedWorkspace(ws) {
    const cleaned = String(ws || "").trim()
    state.selectedWorkspace = cleaned || ALL_WORKSPACES_VALUE
    state.manualWorkspace = ""
    void fetchStatus(null, state.selectedWorkspace)
  }

  function setManualWorkspace(ws) {
    state.manualWorkspace = String(ws || "").trim()
  }

  function setInspectorActive(active) {
    state.inspectorActive = Boolean(active)
    if (state.inspectorActive) {
      void fetchStatus(null, null).finally(() => {
        scheduleNextPoll()
      })
    } else {
      scheduleNextPoll()
    }
  }

  function openInspector(workspace) {
    if (typeof workspace === "string" && workspace.trim()) {
      state.selectedWorkspace = workspace.trim()
      state.manualWorkspace = ""
    }
    if (kt && typeof kt.openTab === "function") {
      kt.openTab("inspector")
    }
    void fetchStatus(null, state.manualWorkspace.trim() || state.selectedWorkspace)
  }

  function toggleDockBar() {
    if (!state.settings.dock_overlay_visible) {
      openInspector(null)
      return
    }
    state.dockHiddenOverride = !state.dockHiddenOverride
    if (!state.dockHiddenOverride) {
      void fetchStatus(null, null)
    }
  }

  function hideDockBar() {
    state.dockHiddenOverride = true
  }

  function bindWorkContext(workRef) {
    if (workScope) {
      workScope.stop()
      workScope = null
    }
    workScope = effectScope(true)
    workScope.run(() => {
      watch(
        () => {
          const val = workRef ? workRef.value : null
          return {
            sessionId: val && val.sessionId ? String(val.sessionId) : "",
            creatureId: val && val.creatureId ? String(val.creatureId) : "",
            busy: Boolean(val && val.busy),
          }
        },
        (next, prev) => {
          if (disposed) return
          state.work.sessionId = next.sessionId
          state.work.creatureId = next.creatureId
          state.work.busy = next.busy

          const sessionChanged = !prev || prev.sessionId !== next.sessionId
          if (sessionChanged) {
            void fetchStatus(next.sessionId, null).finally(() => {
              scheduleNextPoll()
            })
          }

          if (prev && prev.busy && !next.busy) {
            if (turnEndTimer !== null) {
              clearTimeout(turnEndTimer)
            }
            turnEndTimer = setTimeout(() => {
              turnEndTimer = null
              if (!disposed) {
                void fetchStatus(null, null).finally(() => {
                  scheduleNextPoll()
                })
              }
            }, TURN_END_DEBOUNCE_MS)
          } else if (prev && prev.busy !== next.busy) {
            scheduleNextPoll()
          }
        },
        { immediate: true },
      )
    })
  }

  function dispose() {
    disposed = true
    alertViews.clear()
    lastBlockers = null
    clearPollTimer()
    if (turnEndTimer !== null) {
      clearTimeout(turnEndTimer)
      turnEndTimer = null
    }
    if (workScope) {
      workScope.stop()
      workScope = null
    }
    if (visibilityBound && typeof document !== "undefined") {
      document.removeEventListener("visibilitychange", onVisibilityChange)
      visibilityBound = false
    }
  }

  ensureVisibilityListener()
  void fetchStatus(null, null).finally(() => {
    scheduleNextPoll()
  })

  return {
    kt,
    state,
    resolveEffectiveWorkspace,
    resolveConcreteWorkspace,
    fetchStatus,
    updateSettings,
    runScan,
    fetchOutline,
    stopServers,
    setSelectedWorkspace,
    setManualWorkspace,
    setInspectorActive,
    subscribeBlockers,
    openInspector,
    toggleDockBar,
    hideDockBar,
    bindWorkContext,
    dispose,
  }
}

export function initLspLensStore(kt) {
  if (activeStore) {
    activeStore.dispose()
  }
  activeStore = createLspLensStore(kt)
  return activeStore
}

export function getLspLensStore() {
  return activeStore
}

export function disposeLspLensStore(kt) {
  if (!activeStore) return
  if (kt && activeStore.kt !== kt) return
  activeStore.dispose()
  activeStore = null
}
