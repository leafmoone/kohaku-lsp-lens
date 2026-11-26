/**
 * Pure formatting, metric aggregation, diagnostic grouping, and validation helpers
 * for kohaku-lsp-lens. All parameters are declared explicitly with no defaults.
 */

export const DEFAULT_SETTINGS = Object.freeze({
  enabled: true,
  auto_diagnostics: true,
  commit_guard: true,
  timeout_ms: 8000,
  max_blockers: 5,
  dock_overlay_visible: true,
})

const SEVERITY_RANK = Object.freeze({
  error: 0,
  warning: 1,
  info: 2,
  hint: 3,
})

export function normalizeSettings(raw) {
  const src = raw && typeof raw === "object" ? raw : {}
  const timeoutNum = Number(src.timeout_ms)
  const blockersNum = Number(src.max_blockers)
  return {
    enabled: typeof src.enabled === "boolean" ? src.enabled : DEFAULT_SETTINGS.enabled,
    auto_diagnostics:
      typeof src.auto_diagnostics === "boolean"
        ? src.auto_diagnostics
        : DEFAULT_SETTINGS.auto_diagnostics,
    commit_guard:
      typeof src.commit_guard === "boolean" ? src.commit_guard : DEFAULT_SETTINGS.commit_guard,
    timeout_ms: Number.isFinite(timeoutNum)
      ? Math.min(60000, Math.max(500, Math.round(timeoutNum)))
      : DEFAULT_SETTINGS.timeout_ms,
    max_blockers: Number.isFinite(blockersNum)
      ? Math.min(50, Math.max(1, Math.round(blockersNum)))
      : DEFAULT_SETTINGS.max_blockers,
    dock_overlay_visible:
      typeof src.dock_overlay_visible === "boolean"
        ? src.dock_overlay_visible
        : DEFAULT_SETTINGS.dock_overlay_visible,
  }
}

export function validateSettingsInput(timeoutMs, maxBlockers) {
  const timeout = Number(timeoutMs)
  const blockers = Number(maxBlockers)
  if (!Number.isFinite(timeout) || !Number.isFinite(blockers)) return false
  if (timeout < 500 || timeout > 60000) return false
  if (blockers < 1 || blockers > 50) return false
  return true
}

export function formatLatencyMs(ms) {
  if (typeof ms !== "number" || !Number.isFinite(ms) || ms <= 0) {
    return "--"
  }
  if (ms < 1000) {
    return `${Math.round(ms)}ms`
  }
  if (ms < 60000) {
    return `${(ms / 1000).toFixed(2)}s`
  }
  return `${(ms / 60000).toFixed(1)}m`
}

export function formatEventTime(epochSeconds) {
  if (typeof epochSeconds !== "number" || !Number.isFinite(epochSeconds) || epochSeconds <= 0) {
    return "--"
  }
  const date = new Date(epochSeconds * 1000)
  if (Number.isNaN(date.getTime())) return "--"
  const hh = String(date.getHours()).padStart(2, "0")
  const mm = String(date.getMinutes()).padStart(2, "0")
  const ss = String(date.getSeconds()).padStart(2, "0")
  return `${hh}:${mm}:${ss}`
}

export function summarizeToolchain(toolchain) {
  const list = Array.isArray(toolchain) ? toolchain : []
  let readyCount = 0
  let warmLspCount = 0
  let latestLatencyMs = null

  for (const item of list) {
    if (!item || typeof item !== "object") continue
    if (item.available === true || item.state === "ready" || item.state === "warm") {
      readyCount += 1
    }
    if (item.kind === "lsp" && item.state === "warm") {
      warmLspCount += 1
    }
    if (
      typeof item.last_latency_ms === "number" &&
      Number.isFinite(item.last_latency_ms) &&
      item.last_latency_ms > 0
    ) {
      if (latestLatencyMs === null || item.last_latency_ms < latestLatencyMs) {
        latestLatencyMs = item.last_latency_ms
      }
    }
  }

  return {
    total: list.length,
    readyCount,
    warmLspCount,
    latestLatencyMs,
  }
}

export function findWorkspaceForSession(workspaces, sessionId) {
  const list = Array.isArray(workspaces) ? workspaces : []
  const sid = String(sessionId || "").trim()
  if (!sid) return null
  for (const item of list) {
    if (!item || typeof item !== "object") continue
    const ids = Array.isArray(item.session_ids) ? item.session_ids : []
    if (ids.includes(sid)) {
      return item
    }
  }
  return null
}

export function summarizeWorkspaceMetrics(status, preferredWorkspace) {
  const workspaces = status && Array.isArray(status.workspaces) ? status.workspaces : []
  const preferred = String(preferredWorkspace || "").trim()
  const activeWs =
    (preferred && workspaces.find((w) => w && w.workspace === preferred)) ||
    (status && status.active_workspace
      ? workspaces.find((w) => w && w.workspace === status.active_workspace)
      : null) ||
    workspaces[0] ||
    null

  const diagnostics = status && Array.isArray(status.diagnostics) ? status.diagnostics : []
  const diagErrors = diagnostics.filter((d) => d && d.severity === "error").length
  const diagWarnings = diagnostics.filter((d) => d && d.severity === "warning").length

  const events = status && Array.isArray(status.recent_events) ? status.recent_events : []
  const latestEventLatency =
    events.length > 0 &&
    events[0] &&
    typeof events[0].duration_ms === "number" &&
    Number.isFinite(events[0].duration_ms) &&
    events[0].duration_ms > 0
      ? events[0].duration_ms
      : null

  if (activeWs) {
    return {
      workspace: activeWs.workspace || "",
      errorCount:
        typeof activeWs.error_count === "number" && Number.isFinite(activeWs.error_count)
          ? activeWs.error_count
          : diagErrors,
      warningCount:
        typeof activeWs.warning_count === "number" && Number.isFinite(activeWs.warning_count)
          ? activeWs.warning_count
          : diagWarnings,
      caughtTotal:
        typeof activeWs.caught_errors_total === "number" &&
        Number.isFinite(activeWs.caught_errors_total)
          ? activeWs.caught_errors_total
          : 0,
      fixedTotal:
        typeof activeWs.fixed_errors_total === "number" &&
        Number.isFinite(activeWs.fixed_errors_total)
          ? activeWs.fixed_errors_total
          : 0,
      checkedTotal:
        typeof activeWs.checked_edits_total === "number" &&
        Number.isFinite(activeWs.checked_edits_total)
          ? activeWs.checked_edits_total
          : 0,
      lastCheckedAt:
        typeof activeWs.last_checked_at === "number" ? activeWs.last_checked_at : null,
      latestLatencyMs: latestEventLatency,
    }
  }

  return {
    workspace: (status && status.active_workspace) || "",
    errorCount: diagErrors,
    warningCount: diagWarnings,
    caughtTotal: 0,
    fixedTotal: 0,
    checkedTotal: 0,
    lastCheckedAt: null,
    latestLatencyMs: latestEventLatency,
  }
}

export function groupDiagnosticsByFile(diagnostics, severityFilter, searchQuery) {
  const list = Array.isArray(diagnostics) ? diagnostics : []
  const sev = severityFilter === "error" || severityFilter === "warning" ? severityFilter : "all"
  const needle = String(searchQuery || "").trim().toLowerCase()

  const grouped = new Map()
  for (const item of list) {
    if (!item || typeof item !== "object") continue
    const itemSev = typeof item.severity === "string" ? item.severity.toLowerCase() : "info"
    if (sev !== "all" && itemSev !== sev) continue
    const pathStr = typeof item.path === "string" ? item.path : ""
    const msgStr = typeof item.message === "string" ? item.message : ""
    const codeStr = typeof item.code === "string" ? item.code : ""
    const srcStr = typeof item.source === "string" ? item.source : ""
    if (needle) {
      const hay = `${pathStr} ${msgStr} ${codeStr} ${srcStr}`.toLowerCase()
      if (!hay.includes(needle)) continue
    }
    const key = pathStr || "<unknown>"
    if (!grouped.has(key)) {
      grouped.set(key, { path: key, errorCount: 0, warningCount: 0, items: [] })
    }
    const bucket = grouped.get(key)
    if (itemSev === "error") bucket.errorCount += 1
    else if (itemSev === "warning") bucket.warningCount += 1
    bucket.items.push(item)
  }

  const groups = Array.from(grouped.values())
  for (const group of groups) {
    group.items.sort((a, b) => {
      const ra = SEVERITY_RANK[a.severity] !== undefined ? SEVERITY_RANK[a.severity] : 9
      const rb = SEVERITY_RANK[b.severity] !== undefined ? SEVERITY_RANK[b.severity] : 9
      if (ra !== rb) return ra - rb
      const la = Number(a.line) || 0
      const lb = Number(b.line) || 0
      if (la !== lb) return la - lb
      return (Number(a.column) || 0) - (Number(b.column) || 0)
    })
  }
  groups.sort((a, b) => {
    if (b.errorCount !== a.errorCount) return b.errorCount - a.errorCount
    if (b.warningCount !== a.warningCount) return b.warningCount - a.warningCount
    return a.path.localeCompare(b.path)
  })
  return groups
}

export function countOutlineSymbols(symbols) {
  if (!Array.isArray(symbols)) return 0
  let total = 0
  for (const node of symbols) {
    if (!node || typeof node !== "object") continue
    total += 1
    if (Array.isArray(node.children) && node.children.length > 0) {
      total += countOutlineSymbols(node.children)
    }
  }
  return total
}

export function extractApiError(err) {
  if (!err) return "Request failed"
  const status = err.response && err.response.status ? err.response.status : null
  const detail = err.response && err.response.data ? err.response.data.detail : null
  let message = ""
  if (detail && typeof detail === "object") {
    message = detail.message || detail.error || JSON.stringify(detail)
  } else if (typeof detail === "string" && detail.trim()) {
    message = detail.trim()
  } else if (typeof err.message === "string" && err.message.trim()) {
    message = err.message.trim()
  } else {
    message = String(err)
  }
  return status ? `HTTP ${status}: ${message}` : message
}
