/**
 * Non-blocking session floating diagnostics bar (overlay: "stage") and
 * Graph canvas creature diagnostics badge (graph-badge: "diag-badge").
 *
 * Uses inline Lucide-style SVGs with zero emojis, supports smooth pointer
 * dragging plus top-right / bottom-right corner snapping with persisted position,
 * and stays clear of bottom chat composer and right-side model drawers.
 */

import { Teleport, computed, defineComponent, h, onBeforeUnmount, onMounted, ref, watch } from "vue"
import { useGraphNode, useLocale, useWorkContext } from "@kohakuterrarium/ui-sdk"

import { getLspLensStore } from "./api.js"
import { syncSettingsHostLabels, translateLensText } from "./i18n.js"
import {
  ALL_WORKSPACES_VALUE,
  findWorkspaceForSession,
  formatLatencyMs,
  summarizeToolchain,
  summarizeWorkspaceMetrics,
} from "./utils.js"

const DOCK_POS_STORAGE_KEY = "kohaku-lsp-lens:dock-pos:v1"

function loadStoredPosition() {
  if (typeof localStorage === "undefined") {
    return { mode: "corner", corner: "top-right", x: 0, y: 0 }
  }
  try {
    const raw = localStorage.getItem(DOCK_POS_STORAGE_KEY)
    if (!raw) return { mode: "corner", corner: "top-right", x: 0, y: 0 }
    const parsed = JSON.parse(raw)
    if (
      parsed &&
      parsed.mode === "free" &&
      typeof parsed.x === "number" &&
      typeof parsed.y === "number" &&
      Number.isFinite(parsed.x) &&
      Number.isFinite(parsed.y)
    ) {
      return { mode: "free", corner: "top-right", x: parsed.x, y: parsed.y }
    }
    if (parsed && parsed.corner === "bottom-right") {
      return { mode: "corner", corner: "bottom-right", x: 0, y: 0 }
    }
  } catch (_err) {
    // Ignore storage read failures in restricted environments.
  }
  return { mode: "corner", corner: "top-right", x: 0, y: 0 }
}

function persistPosition(pos) {
  if (typeof localStorage === "undefined") return
  try {
    localStorage.setItem(DOCK_POS_STORAGE_KEY, JSON.stringify(pos))
  } catch (_err) {
    // Ignore storage write failures.
  }
}

function clampViewportPoint(x, y, width, height) {
  if (typeof window === "undefined") return { x, y }
  const maxX = Math.max(8, window.innerWidth - Math.max(120, width) - 8)
  const maxY = Math.max(8, window.innerHeight - Math.max(36, height) - 8)
  return {
    x: Math.max(8, Math.min(maxX, Math.round(x))),
    y: Math.max(8, Math.min(maxY, Math.round(y))),
  }
}

function buildSvgIcon(paths, className) {
  return h(
    "svg",
    {
      class: className,
      viewBox: "0 0 24 24",
      width: "13",
      height: "13",
      fill: "none",
      stroke: "currentColor",
      "stroke-width": "2",
      "stroke-linecap": "round",
      "stroke-linejoin": "round",
      "aria-hidden": "true",
    },
    paths.map((spec) => h(spec.tag, spec.attrs)),
  )
}

function iconAlertCircle() {
  return buildSvgIcon(
    [
      { tag: "circle", attrs: { cx: "12", cy: "12", r: "10" } },
      { tag: "line", attrs: { x1: "12", y1: "8", x2: "12", y2: "12" } },
      { tag: "line", attrs: { x1: "12", y1: "16", x2: "12.01", y2: "16" } },
    ],
    "kll-icon",
  )
}

function iconCheckCircle() {
  return buildSvgIcon(
    [
      { tag: "path", attrs: { d: "M22 11.08V12a10 10 0 1 1-5.93-9.14" } },
      { tag: "polyline", attrs: { points: "22 4 12 14.01 9 11.01" } },
    ],
    "kll-icon",
  )
}

function iconWarningTriangle() {
  return buildSvgIcon(
    [
      {
        tag: "path",
        attrs: { d: "M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z" },
      },
      { tag: "line", attrs: { x1: "12", y1: "9", x2: "12", y2: "13" } },
      { tag: "line", attrs: { x1: "12", y1: "17", x2: "12.01", y2: "17" } },
    ],
    "kll-icon",
  )
}

function iconShieldCheck() {
  return buildSvgIcon(
    [
      { tag: "path", attrs: { d: "M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z" } },
      { tag: "polyline", attrs: { points: "9 12 11 14 15 10" } },
    ],
    "kll-icon",
  )
}

function iconActivity() {
  return buildSvgIcon(
    [{ tag: "polyline", attrs: { points: "22 12 18 12 15 21 9 3 6 12 2 12" } }],
    "kll-icon",
  )
}

function iconZap() {
  return buildSvgIcon(
    [{ tag: "polygon", attrs: { points: "13 2 3 14 12 14 11 22 21 10 12 10 13 2" } }],
    "kll-icon",
  )
}

function iconGrip() {
  return buildSvgIcon(
    [
      { tag: "circle", attrs: { cx: "9", cy: "7", r: "1" } },
      { tag: "circle", attrs: { cx: "9", cy: "12", r: "1" } },
      { tag: "circle", attrs: { cx: "9", cy: "17", r: "1" } },
      { tag: "circle", attrs: { cx: "15", cy: "7", r: "1" } },
      { tag: "circle", attrs: { cx: "15", cy: "12", r: "1" } },
      { tag: "circle", attrs: { cx: "15", cy: "17", r: "1" } },
    ],
    "kll-icon",
  )
}

function iconCornerSwap() {
  return buildSvgIcon(
    [
      { tag: "polyline", attrs: { points: "17 1 21 5 17 9" } },
      { tag: "path", attrs: { d: "M3 11V9a4 4 0 0 1 4-4h14" } },
      { tag: "polyline", attrs: { points: "7 23 3 19 7 15" } },
      { tag: "path", attrs: { d: "M21 13v2a4 4 0 0 1-4 4H3" } },
    ],
    "kll-icon",
  )
}

function iconClose() {
  return buildSvgIcon(
    [
      { tag: "line", attrs: { x1: "18", y1: "6", x2: "6", y2: "18" } },
      { tag: "line", attrs: { x1: "6", y1: "6", x2: "18", y2: "18" } },
    ],
    "kll-icon",
  )
}

export const DockDiagnosticsOverlay = defineComponent({
  name: "KllDockDiagnosticsOverlay",
  setup() {
    const work = useWorkContext({ retainLast: true })
    const locale = useLocale()
    const store = getLspLensStore()

    if (store) {
      store.bindWorkContext(work)
    }

    const tr = (key, params) => translateLensText(locale.value, key, params)

    const barEl = ref(null)
    const dragging = ref(false)
    const position = ref(loadStoredPosition())

    let dragStartX = 0
    let dragStartY = 0
    let originLeft = 0
    let originTop = 0

    watch(
      locale,
      (nextLocale) => {
        syncSettingsHostLabels(nextLocale, null)
      },
      { immediate: true },
    )

    const isVisible = computed(() => {
      if (!store) return false
      if (!store.state.settings.enabled) return false
      if (!store.state.settings.dock_overlay_visible) return false
      if (store.state.dockHiddenOverride) return false
      return true
    })

    watch(isVisible, (visible, _previous, onCleanup) => {
      if (visible) onCleanup(store.subscribeBlockers(tr))
    }, { immediate: true })

    const metrics = computed(() => {
      const status = store ? store.state.status : null
      const preferred = store ? store.resolveEffectiveWorkspace() : ALL_WORKSPACES_VALUE
      return summarizeWorkspaceMetrics(status, preferred)
    })

    const dockSummaryTooltip = computed(() => {
      const m = metrics.value
      const base = tr("dock.openInspector", null)
      if (m.checkedTotal > 0) {
        return `${base} · ${tr("dock.checkedTooltip", {
          checked: m.checkedTotal,
          workspaces: m.workspaceCount || 1,
        })}`
      }
      return base
    })

    const toolchainSummary = computed(() =>
      summarizeToolchain(store && store.state.status ? store.state.status.toolchain : []),
    )

    const latestLatencyText = computed(() => {
      const ms =
        metrics.value.latestLatencyMs !== null
          ? metrics.value.latestLatencyMs
          : toolchainSummary.value.latestLatencyMs
      return formatLatencyMs(ms)
    })

    const barStyle = computed(() => {
      const pos = position.value
      if (pos.mode === "free") {
        return {
          left: `${pos.x}px`,
          top: `${pos.y}px`,
          right: "auto",
          bottom: "auto",
        }
      }
      if (pos.corner === "bottom-right") {
        return {
          right: "16px",
          bottom: "108px",
          left: "auto",
          top: "auto",
        }
      }
      return {
        right: "16px",
        top: "52px",
        left: "auto",
        bottom: "auto",
      }
    })

    function onWindowPointerMove(event) {
      if (!dragging.value || !barEl.value) return
      const rect = barEl.value.getBoundingClientRect()
      const next = clampViewportPoint(
        originLeft + (event.clientX - dragStartX),
        originTop + (event.clientY - dragStartY),
        rect.width,
        rect.height,
      )
      position.value = { mode: "free", corner: position.value.corner, x: next.x, y: next.y }
    }

    function onWindowPointerUp() {
      if (!dragging.value) return
      dragging.value = false
      persistPosition(position.value)
      if (typeof window !== "undefined") {
        window.removeEventListener("pointermove", onWindowPointerMove)
        window.removeEventListener("pointerup", onWindowPointerUp)
      }
    }

    function startDrag(event) {
      if (!barEl.value || !event) return
      if (event.button !== undefined && event.button !== 0) return
      event.preventDefault()
      const rect = barEl.value.getBoundingClientRect()
      dragStartX = event.clientX
      dragStartY = event.clientY
      originLeft = rect.left
      originTop = rect.top
      dragging.value = true
      if (typeof window !== "undefined") {
        window.addEventListener("pointermove", onWindowPointerMove)
        window.addEventListener("pointerup", onWindowPointerUp)
      }
    }

    function snapNextCorner() {
      const nextCorner = position.value.corner === "top-right" ? "bottom-right" : "top-right"
      position.value = { mode: "corner", corner: nextCorner, x: 0, y: 0 }
      persistPosition(position.value)
    }

    function onWindowResize() {
      if (position.value.mode !== "free" || !barEl.value) return
      const rect = barEl.value.getBoundingClientRect()
      const clamped = clampViewportPoint(
        position.value.x,
        position.value.y,
        rect.width,
        rect.height,
      )
      position.value = {
        mode: "free",
        corner: position.value.corner,
        x: clamped.x,
        y: clamped.y,
      }
    }

    onMounted(() => {
      if (typeof window !== "undefined") {
        window.addEventListener("resize", onWindowResize)
      }
    })

    onBeforeUnmount(() => {
      if (typeof window !== "undefined") {
        window.removeEventListener("resize", onWindowResize)
        window.removeEventListener("pointermove", onWindowPointerMove)
        window.removeEventListener("pointerup", onWindowPointerUp)
      }
    })

    return () =>
      h("div", { class: "kll-stage-anchor", "data-testid": "kll-stage" }, [
        isVisible.value
          ? h(Teleport, { to: "body" }, [
              h(
                "aside",
                {
                  ref: barEl,
                  class: [
                    "kll-dock-bar",
                    metrics.value.errorCount > 0
                      ? "kll-tone-error"
                      : metrics.value.warningCount > 0
                        ? "kll-tone-warn"
                        : "kll-tone-ok",
                    dragging.value ? "is-dragging" : "",
                  ],
                  style: barStyle.value,
                  "aria-label": tr("dock.title", null),
                  "data-testid": "kll-dock-bar",
                },
                [
                  h(
                    "button",
                    {
                      type: "button",
                      class: "kll-dock-handle",
                      title: tr("dock.title", null),
                      "aria-label": tr("dock.title", null),
                      "data-testid": "kll-dock-drag-handle",
                      onPointerdown: startDrag,
                    },
                    [iconGrip()],
                  ),
                  h(
                    "button",
                    {
                      type: "button",
                      class: "kll-dock-metrics",
                      title: dockSummaryTooltip.value,
                      "data-testid": "kll-dock-open-inspector",
                      onClick: () =>
                        store && store.openInspector(metrics.value.workspace || ALL_WORKSPACES_VALUE),
                    },
                    [
                      h(
                        "span",
                        {
                          class: [
                            "kll-dock-cell",
                            metrics.value.errorCount > 0 ? "is-error" : "is-ok",
                          ],
                          title:
                            metrics.value.errorCount === 0 &&
                            metrics.value.warningCount === 0 &&
                            metrics.value.checkedTotal > 0
                              ? `${tr("dock.errors", null)}: 0 · ${tr("dock.checkedTooltip", {
                                  checked: metrics.value.checkedTotal,
                                  workspaces: metrics.value.workspaceCount || 1,
                                })}`
                              : `${tr("dock.errors", null)}: ${metrics.value.errorCount}`,
                          "data-testid": "kll-dock-errors",
                        },
                        [
                          metrics.value.errorCount > 0 ? iconAlertCircle() : iconCheckCircle(),
                          h("span", { class: "kll-mono" }, String(metrics.value.errorCount)),
                        ],
                      ),
                      h(
                        "span",
                        {
                          class: [
                            "kll-dock-cell",
                            metrics.value.warningCount > 0 ? "is-warn" : "",
                          ],
                          title: `${tr("dock.warnings", null)}: ${metrics.value.warningCount}`,
                          "data-testid": "kll-dock-warnings",
                        },
                        [
                          iconWarningTriangle(),
                          h("span", { class: "kll-mono" }, String(metrics.value.warningCount)),
                        ],
                      ),
                      h(
                        "span",
                        {
                          class: "kll-dock-cell",
                          title: `${tr("dock.caughtFixed", null)}: ${metrics.value.caughtTotal} / ${metrics.value.fixedTotal} · ${tr("dock.checkedTooltip", {
                            checked: metrics.value.checkedTotal,
                            workspaces: metrics.value.workspaceCount || 1,
                          })}`,
                          "data-testid": "kll-dock-caught-fixed",
                        },
                        [
                          iconShieldCheck(),
                          h(
                            "span",
                            { class: "kll-mono" },
                            `${metrics.value.caughtTotal}/${metrics.value.fixedTotal}`,
                          ),
                        ],
                      ),
                      metrics.value.checkedTotal > 0
                        ? h(
                            "span",
                            {
                              class: "kll-dock-cell is-checked",
                              title: tr("dock.checkedTooltip", {
                                checked: metrics.value.checkedTotal,
                                workspaces: metrics.value.workspaceCount || 1,
                              }),
                              "data-testid": "kll-dock-checked",
                            },
                            [
                              iconActivity(),
                              h(
                                "span",
                                { class: "kll-mono" },
                                tr("dock.checkedShort", { count: metrics.value.checkedTotal }),
                              ),
                            ],
                          )
                        : null,
                      h(
                        "span",
                        {
                          class: [
                            "kll-dock-cell",
                            toolchainSummary.value.warmLspCount > 0 ? "is-warm" : "",
                          ],
                          title: `${tr("dock.warmLsp", null)}: ${toolchainSummary.value.warmLspCount} (${latestLatencyText.value})`,
                          "data-testid": "kll-dock-lsp",
                        },
                        [
                          iconZap(),
                          h(
                            "span",
                            { class: "kll-mono" },
                            latestLatencyText.value !== "--"
                              ? `${toolchainSummary.value.warmLspCount} · ${latestLatencyText.value}`
                              : String(toolchainSummary.value.warmLspCount),
                          ),
                        ],
                      ),
                    ],
                  ),
                  h("div", { class: "kll-dock-actions" }, [
                    h(
                      "button",
                      {
                        type: "button",
                        class: "kll-dock-icon-btn",
                        title: tr("dock.snapCorner", null),
                        "aria-label": tr("dock.snapCorner", null),
                        "data-testid": "kll-dock-snap-btn",
                        onClick: snapNextCorner,
                      },
                      [iconCornerSwap()],
                    ),
                    h(
                      "button",
                      {
                        type: "button",
                        class: "kll-dock-icon-btn",
                        title: tr("dock.hideBar", null),
                        "aria-label": tr("dock.hideBar", null),
                        "data-testid": "kll-dock-hide-btn",
                        onClick: () => store && store.hideDockBar(),
                      },
                      [iconClose()],
                    ),
                  ]),
                ],
              ),
            ])
          : null,
      ])
  },
})

export const DiagGraphBadge = defineComponent({
  name: "KllDiagGraphBadge",
  setup() {
    const node = useGraphNode()
    const locale = useLocale()
    const store = getLspLensStore()

    const tr = (key, params) => translateLensText(locale.value, key, params)

    const workspaceSummary = computed(() => {
      if (!store || !store.state.status) return null
      const sid = node.value && node.value.sessionId ? String(node.value.sessionId) : ""
      const matched = findWorkspaceForSession(store.state.status.workspaces, sid)
      if (matched) return matched
      const fallback = summarizeWorkspaceMetrics(store.state.status, ALL_WORKSPACES_VALUE)
      return {
        workspace: fallback.workspace,
        error_count: fallback.errorCount,
        warning_count: fallback.warningCount,
        checked_edits_total: fallback.checkedTotal,
      }
    })

    const errorCount = computed(() =>
      workspaceSummary.value && typeof workspaceSummary.value.error_count === "number"
        ? workspaceSummary.value.error_count
        : 0,
    )

    const warningCount = computed(() =>
      workspaceSummary.value && typeof workspaceSummary.value.warning_count === "number"
        ? workspaceSummary.value.warning_count
        : 0,
    )

    const checkedCount = computed(() =>
      workspaceSummary.value && typeof workspaceSummary.value.checked_edits_total === "number"
        ? workspaceSummary.value.checked_edits_total
        : 0,
    )

    const tone = computed(() => {
      if (!workspaceSummary.value) return "neutral"
      if (errorCount.value > 0) return "error"
      return "ok"
    })

    function onClick(event) {
      if (event && typeof event.stopPropagation === "function") {
        event.stopPropagation()
      }
      if (!store) return
      const ws = workspaceSummary.value ? workspaceSummary.value.workspace : null
      store.openInspector(ws)
    }

    return () =>
      h(
        "button",
        {
          type: "button",
          class: ["kll-graph-badge", `kll-tone-${tone.value}`],
          title:
            checkedCount.value > 0
              ? `${tr("badge.tooltip", {
                  errors: errorCount.value,
                  warnings: warningCount.value,
                })} · ${tr("dock.checkedShort", { count: checkedCount.value })}`
              : tr("badge.tooltip", {
                  errors: errorCount.value,
                  warnings: warningCount.value,
                }),
          "data-testid": "kll-graph-badge",
          "data-tone": tone.value,
          onClick,
        },
        errorCount.value > 0
          ? tr("badge.errors", { count: errorCount.value })
          : tr("badge.clean", null),
      )
  },
})
