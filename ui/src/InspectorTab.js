/**
 * Full-page LSP Lens workbench tab ("inspector").
 *
 * Provides workspace switching, on-demand workspace/file scanning, warm LSP
 * server control, 4 KPI cards, a local toolchain health matrix, and 3 sub-views:
 * Diagnostics Console, Symbol Outline Tree, and Recent Auto-Checks Stream.
 */

import { computed, defineComponent, h, onBeforeUnmount, onMounted, ref, watch } from "vue"
import { notify, useLocale, useWorkContext } from "@kohakuterrarium/ui-sdk"

import { getLspLensStore } from "./api.js"
import { translateLensText } from "./i18n.js"
import {
  ALL_WORKSPACES_VALUE,
  classifyEventTool,
  countOutlineSymbols,
  formatEventTime,
  formatLatencyMs,
  groupDiagnosticsByFile,
  isAllWorkspaces,
  summarizeToolchain,
  summarizeWorkspaceMetrics,
} from "./utils.js"

async function copyTextToClipboard(text) {
  if (
    typeof navigator !== "undefined" &&
    navigator.clipboard &&
    typeof navigator.clipboard.writeText === "function"
  ) {
    try {
      await navigator.clipboard.writeText(text)
      return true
    } catch (_err) {
      // Fall through to legacy textarea selection copy in desktop WebViews.
    }
  }
  if (typeof document === "undefined" || !document.body) return false
  const area = document.createElement("textarea")
  area.value = text
  area.setAttribute("readonly", "readonly")
  area.style.position = "fixed"
  area.style.left = "-9999px"
  area.style.top = "-9999px"
  document.body.appendChild(area)
  area.select()
  let copied = false
  try {
    copied = Boolean(document.execCommand && document.execCommand("copy"))
  } catch (_err) {
    copied = false
  } finally {
    document.body.removeChild(area)
  }
  return copied
}

function buildSvg(paths, size) {
  return h(
    "svg",
    {
      class: "kll-icon",
      viewBox: "0 0 24 24",
      width: String(size),
      height: String(size),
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

function iconChevron(expanded) {
  return buildSvg(
    [
      {
        tag: "polyline",
        attrs: { points: expanded ? "6 9 12 15 18 9" : "9 18 15 12 9 6" },
      },
    ],
    13,
  )
}

function iconCopy() {
  return buildSvg(
    [
      { tag: "rect", attrs: { x: "9", y: "9", width: "13", height: "13", rx: "2", ry: "2" } },
      { tag: "path", attrs: { d: "M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" } },
    ],
    12,
  )
}

function iconFileCode() {
  return buildSvg(
    [
      { tag: "path", attrs: { d: "M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" } },
      { tag: "polyline", attrs: { points: "14 2 14 8 20 8" } },
      { tag: "polyline", attrs: { points: "10 13 8 15 10 17" } },
      { tag: "polyline", attrs: { points: "14 13 16 15 14 17" } },
    ],
    13,
  )
}

export const InspectorTab = defineComponent({
  name: "KllInspectorTab",
  setup() {
    const store = getLspLensStore()
    const locale = useLocale()
    const work = useWorkContext({ retainLast: true })

    if (store) {
      store.bindWorkContext(work)
    }

    const tr = (key, params) => translateLensText(locale.value, key, params)

    const activeSubtab = ref("diagnostics")
    const severityFilter = ref("all")
    const searchQuery = ref("")
    const scanPathInput = ref("")
    const outlinePathInput = ref("")
    const collapsedNodes = ref({})

    onMounted(() => {
      if (store) {
        store.setInspectorActive(true)
      }
    })

    onBeforeUnmount(() => {
      if (store) {
        store.setInspectorActive(false)
      }
    })

    const status = computed(() => (store ? store.state.status : null))
    const workspaces = computed(() =>
      status.value && Array.isArray(status.value.workspaces) ? status.value.workspaces : [],
    )
    const effectiveWorkspace = computed(() =>
      store ? store.resolveEffectiveWorkspace() : ALL_WORKSPACES_VALUE,
    )
    const isGlobalMode = computed(() => isAllWorkspaces(effectiveWorkspace.value))
    const metrics = computed(() =>
      summarizeWorkspaceMetrics(status.value, effectiveWorkspace.value),
    )
    const outlineWorkspace = computed(() =>
      store ? store.resolveConcreteWorkspace(effectiveWorkspace.value, outlinePathInput.value) : "",
    )
    const toolchain = computed(() =>
      status.value && Array.isArray(status.value.toolchain) ? status.value.toolchain : [],
    )
    const toolchainSummary = computed(() => summarizeToolchain(toolchain.value))

    const rawDiagnostics = computed(() => {
      if (store && store.state.scanResult && Array.isArray(store.state.scanResult.diagnostics)) {
        const scanWs = store.state.scanResult.workspace || ""
        if (!isGlobalMode.value && (!effectiveWorkspace.value || scanWs === effectiveWorkspace.value)) {
          return store.state.scanResult.diagnostics
        }
      }
      return status.value && Array.isArray(status.value.diagnostics)
        ? status.value.diagnostics
        : []
    })

    const groupedDiagnostics = computed(() =>
      groupDiagnosticsByFile(rawDiagnostics.value, severityFilter.value, searchQuery.value),
    )

    const recentEvents = computed(() =>
      status.value && Array.isArray(status.value.recent_events) ? status.value.recent_events : [],
    )

    const quickOutlineFiles = computed(() => {
      const seen = new Set()
      const list = []
      for (const item of rawDiagnostics.value) {
        if (item && typeof item.path === "string" && item.path.trim() && !seen.has(item.path)) {
          seen.add(item.path)
          list.push(item.path)
          if (list.length >= 6) return list
        }
      }
      for (const ev of recentEvents.value) {
        if (ev && typeof ev.path === "string" && ev.path.trim() && !seen.has(ev.path)) {
          seen.add(ev.path)
          list.push(ev.path)
          if (list.length >= 6) return list
        }
      }
      return list
    })

    watch(effectiveWorkspace, () => {
      if (store) {
        store.state.scanResult = null
      }
    })

    async function handleScan() {
      if (!store) return
      try {
        const res = await store.runScan(
          effectiveWorkspace.value || null,
          scanPathInput.value || null,
          severityFilter.value,
        )
        if (res) {
          notify(
            tr("inspector.toastScanned", {
              files: res.scanned_files,
              errors: res.error_count,
              warnings: res.warning_count,
            }),
            res.error_count > 0 ? "warning" : "success",
          )
        }
      } catch (_err) {
        // Error surfaced in store.state.scanError.
      }
    }

    async function handleStopServers() {
      if (!store) return
      try {
        const res = await store.stopServers(effectiveWorkspace.value || null)
        notify(
          tr("inspector.toastStopped", { count: res ? res.stopped : 0 }),
          "info",
        )
      } catch (err) {
        notify(String(err), "error")
      }
    }

    async function handleCopyLoc(pathStr, line) {
      const loc = `${pathStr}:${line}`
      const ok = await copyTextToClipboard(loc)
      notify(
        tr(ok ? "inspector.toastCopied" : "inspector.toastCopyFailed", { loc }),
        ok ? "success" : "error",
      )
    }

    function openOutlineForFile(filePath) {
      outlinePathInput.value = filePath
      activeSubtab.value = "outline"
      collapsedNodes.value = {}
      const targetWs = store
        ? store.resolveConcreteWorkspace(effectiveWorkspace.value, filePath)
        : ""
      if (store && targetWs && filePath) {
        void store.fetchOutline(targetWs, filePath)
      }
    }

    function handleLoadOutline() {
      if (!store) return
      collapsedNodes.value = {}
      void store.fetchOutline(outlineWorkspace.value, outlinePathInput.value)
    }

    function toggleOutlineNode(nodeKey) {
      collapsedNodes.value = {
        ...collapsedNodes.value,
        [nodeKey]: !collapsedNodes.value[nodeKey],
      }
    }

    function renderKpiCards() {
      const m = metrics.value
      const tc = toolchainSummary.value
      const latency = formatLatencyMs(
        m.latestLatencyMs !== null ? m.latestLatencyMs : tc.latestLatencyMs,
      )

      return h("div", { class: "kll-kpi-grid" }, [
        h(
          "div",
          {
            class: ["kll-kpi-card", m.errorCount > 0 ? "is-error" : "is-ok"],
            "data-testid": "kll-kpi-errors",
          },
          [
            h("div", { class: "kll-kpi-card__label" }, tr("inspector.kpi.errors", null)),
            h("div", { class: "kll-kpi-card__value kll-mono" }, String(m.errorCount)),
            h(
              "div",
              { class: "kll-kpi-card__sub" },
              tr(m.errorCount > 0 ? "inspector.kpi.needsAttention" : "inspector.kpi.cleanSub", null),
            ),
          ],
        ),
        h(
          "div",
          {
            class: ["kll-kpi-card", m.warningCount > 0 ? "is-warn" : ""],
            "data-testid": "kll-kpi-warnings",
          },
          [
            h("div", { class: "kll-kpi-card__label" }, tr("inspector.kpi.warnings", null)),
            h("div", { class: "kll-kpi-card__value kll-mono" }, String(m.warningCount)),
            h(
              "div",
              { class: "kll-kpi-card__sub kll-mono" },
              m.lastCheckedAt !== null ? formatEventTime(m.lastCheckedAt) : "--",
            ),
          ],
        ),
        h("div", { class: "kll-kpi-card", "data-testid": "kll-kpi-caught-fixed" }, [
          h("div", { class: "kll-kpi-card__label" }, tr("inspector.kpi.caughtFixed", null)),
          h(
            "div",
            { class: "kll-kpi-card__value kll-mono" },
            `${m.caughtTotal} / ${m.fixedTotal}`,
          ),
          h(
            "div",
            { class: "kll-kpi-card__sub" },
            tr("inspector.kpi.checkedEdits", { count: m.checkedTotal }),
          ),
        ]),
        h("div", { class: "kll-kpi-card", "data-testid": "kll-kpi-toolchain" }, [
          h("div", { class: "kll-kpi-card__label" }, tr("inspector.kpi.toolchain", null)),
          h(
            "div",
            { class: "kll-kpi-card__value kll-mono" },
            `${tc.readyCount} / ${tc.total}`,
          ),
          h(
            "div",
            { class: "kll-kpi-card__sub kll-mono" },
            tr("inspector.kpi.warmSummary", { warm: tc.warmLspCount, latency }),
          ),
        ]),
      ])
    }

    function renderToolchainMatrix() {
      const list = toolchain.value
      return h("section", { class: "kll-card", "data-testid": "kll-toolchain-matrix" }, [
        h("div", { class: "kll-card__head" }, [
          h("div", null, [
            h("h3", { class: "kll-card__title" }, tr("inspector.toolchain.title", null)),
            h("p", { class: "kll-card__hint" }, tr("inspector.toolchain.hint", null)),
          ]),
        ]),
        list.length === 0
          ? h("div", { class: "kll-empty" }, tr("inspector.toolchain.empty", null))
          : h(
              "div",
              { class: "kll-toolchain-grid" },
              list.map((item) => {
                const stateKey = item.state || "idle"
                const kindKey = item.kind || "builtin"
                const langs = Array.isArray(item.languages) ? item.languages : []
                const latency = formatLatencyMs(item.last_latency_ms)
                return h(
                  "div",
                  {
                    key: item.id,
                    class: ["kll-tool-card", `is-state-${stateKey}`],
                    title: item.binary_path || item.detail || "",
                    "data-testid": `kll-toolchain-${item.id}`,
                  },
                  [
                    h("div", { class: "kll-tool-card__top" }, [
                      h("div", { class: "kll-tool-card__nameWrap" }, [
                        h("span", { class: ["kll-status-dot", `is-state-${stateKey}`] }),
                        h(
                          "span",
                          { class: "kll-tool-card__name", title: item.label || item.id },
                          item.label || item.id,
                        ),
                      ]),
                      h(
                        "span",
                        { class: ["kll-pill", `is-state-${stateKey}`] },
                        tr(`inspector.toolchain.state.${stateKey}`, null),
                      ),
                    ]),
                    h("div", { class: "kll-tool-card__meta" }, [
                      h(
                        "span",
                        { class: "kll-pill kll-pill--subtle" },
                        tr(`inspector.toolchain.kind.${kindKey}`, null),
                      ),
                      ...langs.map((lang) =>
                        h("span", { key: lang, class: "kll-lang-chip kll-mono" }, lang),
                      ),
                      latency !== "--"
                        ? h("span", { class: "kll-tool-card__latency kll-mono" }, latency)
                        : null,
                    ]),
                    item.detail
                      ? h(
                          "div",
                          { class: "kll-tool-card__detail", title: item.detail },
                          item.detail,
                        )
                      : null,
                  ],
                )
              }),
            ),
      ])
    }

    function renderDiagnosticsSubView() {
      const groups = groupedDiagnostics.value
      return h("div", { class: "kll-subview", "data-testid": "kll-view-diagnostics" }, [
        h("div", { class: "kll-diag-bar" }, [
          h("div", { class: "kll-segmented", role: "group" }, [
            h(
              "button",
              {
                type: "button",
                class: ["kll-segmented__btn", severityFilter.value === "all" ? "is-active" : ""],
                "data-testid": "kll-filter-all",
                onClick: () => {
                  severityFilter.value = "all"
                },
              },
              tr("inspector.diag.filterAll", null),
            ),
            h(
              "button",
              {
                type: "button",
                class: ["kll-segmented__btn", severityFilter.value === "error" ? "is-active" : ""],
                "data-testid": "kll-filter-error",
                onClick: () => {
                  severityFilter.value = "error"
                },
              },
              tr("inspector.diag.filterError", null),
            ),
            h(
              "button",
              {
                type: "button",
                class: [
                  "kll-segmented__btn",
                  severityFilter.value === "warning" ? "is-active" : "",
                ],
                "data-testid": "kll-filter-warning",
                onClick: () => {
                  severityFilter.value = "warning"
                },
              },
              tr("inspector.diag.filterWarning", null),
            ),
          ]),
          h("input", {
            type: "search",
            class: "kll-input kll-diag-search",
            value: searchQuery.value,
            placeholder: tr("inspector.diag.searchPlaceholder", null),
            "aria-label": tr("inspector.diag.searchPlaceholder", null),
            "data-testid": "kll-diag-search",
            onInput: (event) => {
              searchQuery.value = event.target.value
            },
          }),
        ]),

        groups.length === 0
          ? h("div", { class: "kll-empty", "data-testid": "kll-diag-empty" }, tr("inspector.diag.empty", null))
          : h(
              "div",
              { class: "kll-diag-groups" },
              groups.map((group) =>
                h(
                  "div",
                  {
                    key: group.path,
                    class: "kll-diag-group",
                    "data-testid": "kll-diag-file-group",
                  },
                  [
                    h("div", { class: "kll-diag-group__head" }, [
                      h("div", { class: "kll-diag-group__path kll-mono", title: group.path }, [
                        iconFileCode(),
                        h("span", null, group.path),
                      ]),
                      h("div", { class: "kll-diag-group__counts" }, [
                        group.errorCount > 0
                          ? h(
                              "span",
                              { class: "kll-pill is-sev-error kll-mono" },
                              `${group.errorCount} ${tr("inspector.diag.severity.error", null)}`,
                            )
                          : null,
                        group.warningCount > 0
                          ? h(
                              "span",
                              { class: "kll-pill is-sev-warning kll-mono" },
                              `${group.warningCount} ${tr("inspector.diag.severity.warning", null)}`,
                            )
                          : null,
                        h(
                          "button",
                          {
                            type: "button",
                            class: "kll-btn kll-btn--ghost kll-btn--xs",
                            "data-testid": "kll-diag-open-outline",
                            onClick: () => openOutlineForFile(group.path),
                          },
                          tr("inspector.diag.viewOutline", null),
                        ),
                      ]),
                    ]),
                    h(
                      "div",
                      { class: "kll-diag-list" },
                      group.items.map((item, idx) => {
                        const sev = item.severity || "info"
                        const locLabel = `L${item.line}:${item.column}`
                        return h(
                          "div",
                          {
                            key: `${group.path}-${item.line}-${item.column}-${item.code}-${idx}`,
                            class: ["kll-diag-item", `is-sev-${sev}`],
                            "data-testid": "kll-diag-item",
                          },
                          [
                            h("div", { class: "kll-diag-item__top" }, [
                              h("span", { class: "kll-diag-loc kll-mono" }, locLabel),
                              h(
                                "span",
                                { class: ["kll-pill", `is-sev-${sev}`] },
                                tr(`inspector.diag.severity.${sev}`, null),
                              ),
                              item.is_new
                                ? h(
                                    "span",
                                    { class: "kll-pill kll-pill--new", "data-testid": "kll-diag-new" },
                                    tr("inspector.diag.newBadge", null),
                                  )
                                : null,
                              h(
                                "span",
                                { class: "kll-diag-source kll-mono" },
                                item.code ? `${item.source} [${item.code}]` : item.source || "--",
                              ),
                              h(
                                "button",
                                {
                                  type: "button",
                                  class: "kll-btn kll-btn--ghost kll-btn--xs kll-diag-copy",
                                  title: `${group.path}:${item.line}`,
                                  "data-testid": "kll-copy-loc",
                                  onClick: () => void handleCopyLoc(group.path, item.line),
                                },
                                [iconCopy(), h("span", null, tr("inspector.diag.copyLoc", null))],
                              ),
                            ]),
                            h("div", { class: "kll-diag-msg" }, item.message || ""),
                            item.line_text
                              ? h(
                                  "pre",
                                  { class: "kll-diag-code kll-mono" },
                                  item.line_text,
                                )
                              : null,
                          ],
                        )
                      }),
                    ),
                  ],
                ),
              ),
            ),
      ])
    }

    function renderSymbolNode(node, depth, parentKey) {
      const key = `${parentKey}/${node.qualname || node.name}@${node.start_line}`
      const children = Array.isArray(node.children) ? node.children : []
      const hasChildren = children.length > 0
      const expanded = !collapsedNodes.value[key]
      const decorators = Array.isArray(node.decorators) ? node.decorators : []
      const kind = typeof node.kind === "string" && node.kind ? node.kind : "symbol"

      return h(
        "div",
        {
          key,
          class: "kll-outline-node",
          style: { "--kll-depth": String(depth) },
          "data-testid": "kll-outline-node",
        },
        [
          h("div", { class: "kll-outline-row" }, [
            hasChildren
              ? h(
                  "button",
                  {
                    type: "button",
                    class: "kll-outline-toggle",
                    "aria-expanded": String(expanded),
                    "data-testid": "kll-outline-toggle",
                    onClick: () => toggleOutlineNode(key),
                  },
                  [iconChevron(expanded)],
                )
              : h("span", { class: "kll-outline-spacer" }),
            h("span", { class: ["kll-kind-pill", `is-kind-${kind.toLowerCase()}`] }, kind),
            h("span", { class: "kll-outline-name kll-mono" }, node.name),
            h(
              "span",
              { class: "kll-outline-span kll-mono" },
              `L${node.start_line}-L${node.end_line}`,
            ),
            ...decorators.map((dec) =>
              h("span", { key: dec, class: "kll-decorator-chip kll-mono" }, dec.startsWith("@") ? dec : `@${dec}`),
            ),
          ]),
          node.signature
            ? h("div", { class: "kll-outline-sig kll-mono" }, node.signature)
            : null,
          node.doc ? h("div", { class: "kll-outline-doc" }, node.doc) : null,
          hasChildren && expanded
            ? h(
                "div",
                { class: "kll-outline-children" },
                children.map((child) => renderSymbolNode(child, depth + 1, key)),
              )
            : null,
        ],
      )
    }

    function renderOutlineSubView() {
      const outline = store ? store.state.outlineData : null
      const loading = Boolean(store && store.state.outlineLoading)
      const errText = store ? store.state.outlineError : ""
      const symbols = outline && Array.isArray(outline.symbols) ? outline.symbols : []
      const symbolCount = countOutlineSymbols(symbols)

      return h("div", { class: "kll-subview", "data-testid": "kll-view-outline" }, [
        h("div", { class: "kll-outline-controls" }, [
          h("input", {
            type: "text",
            class: "kll-input kll-mono kll-outline-input",
            value: outlinePathInput.value,
            placeholder: tr("inspector.outline.pathPlaceholder", null),
            "aria-label": tr("inspector.outline.pathLabel", null),
            "data-testid": "kll-outline-path-input",
            onInput: (event) => {
              outlinePathInput.value = event.target.value
            },
            onKeyup: (event) => {
              if (event.key === "Enter") handleLoadOutline()
            },
          }),
          h(
            "button",
            {
              type: "button",
              class: "kll-btn kll-btn--primary",
              disabled: loading || !outlineWorkspace.value || !outlinePathInput.value.trim(),
              "data-testid": "kll-outline-load-btn",
              onClick: handleLoadOutline,
            },
            tr(loading ? "inspector.outline.loading" : "inspector.outline.loadBtn", null),
          ),
        ]),

        quickOutlineFiles.value.length > 0
          ? h("div", { class: "kll-quick-files" }, [
              h("span", { class: "kll-quick-files__label" }, tr("inspector.outline.quickFiles", null)),
              ...quickOutlineFiles.value.map((file) =>
                h(
                  "button",
                  {
                    key: file,
                    type: "button",
                    class: [
                      "kll-quick-chip",
                      "kll-mono",
                      outlinePathInput.value === file ? "is-active" : "",
                    ],
                    "data-testid": "kll-outline-quick-chip",
                    onClick: () => openOutlineForFile(file),
                  },
                  file,
                ),
              ),
            ])
          : null,

        errText ? h("div", { class: "kll-error-box", role: "alert" }, errText) : null,

        loading
          ? h("div", { class: "kll-empty" }, tr("inspector.outline.loading", null))
          : !outline
            ? h("div", { class: "kll-empty" }, tr("inspector.outline.empty", null))
            : h("div", { class: "kll-outline-panel" }, [
                h("div", { class: "kll-outline-meta kll-mono", "data-testid": "kll-outline-meta" }, [
                  h("span", null, outline.path),
                  h(
                    "span",
                    { class: "kll-outline-meta__right" },
                    tr("inspector.outline.meta", {
                      language: outline.language || "unknown",
                      lines: outline.line_count || 0,
                      symbols: symbolCount,
                      engine: outline.source_engine || "builtin",
                    }),
                  ),
                ]),
                symbols.length === 0
                  ? h("div", { class: "kll-empty" }, tr("inspector.outline.noSymbols", null))
                  : h(
                      "div",
                      { class: "kll-outline-tree", "data-testid": "kll-outline-tree" },
                      symbols.map((sym) => renderSymbolNode(sym, 0, "root")),
                    ),
              ]),
      ])
    }

    function renderEventsSubView() {
      const list = recentEvents.value
      return h("div", { class: "kll-subview", "data-testid": "kll-view-events" }, [
        list.length === 0
          ? h("div", { class: "kll-empty" }, tr("inspector.events.empty", null))
          : h("div", { class: "kll-table-wrap" }, [
              h("table", { class: "kll-table" }, [
                h("thead", null, [
                  h("tr", null, [
                    h("th", null, tr("inspector.events.colTime", null)),
                    h("th", null, tr("inspector.events.colAgent", null)),
                    h("th", null, tr("inspector.events.colTool", null)),
                    h("th", null, tr("inspector.events.colPath", null)),
                    h("th", null, tr("inspector.events.colDelta", null)),
                    h("th", { class: "is-num" }, tr("inspector.events.colDuration", null)),
                    h("th", null, tr("inspector.events.colRunners", null)),
                  ]),
                ]),
                h(
                  "tbody",
                  null,
                  list.map((ev, idx) => {
                    const runners = Array.isArray(ev.runners) ? ev.runners : []
                    const toolName = typeof ev.tool_name === "string" && ev.tool_name.trim() ? ev.tool_name.trim() : "--"
                    const toolKind = classifyEventTool(toolName)
                    const hasDelta =
                      ev.new_errors > 0 || ev.new_warnings > 0 || ev.resolved_errors > 0
                    return h("tr", { key: `${ev.timestamp}-${idx}`, "data-testid": "kll-event-row" }, [
                      h("td", { class: "kll-mono" }, formatEventTime(ev.timestamp)),
                      h("td", null, ev.agent_name || "--"),
                      h("td", null, [
                        h(
                          "span",
                          {
                            class: ["kll-tool-badge", `is-tool-${toolKind}`, "kll-mono"],
                            "data-testid": "kll-event-tool",
                            "data-tool-kind": toolKind,
                          },
                          toolName,
                        ),
                      ]),
                      h("td", { class: "kll-cell-path kll-mono", title: ev.path || "" }, ev.path || "--"),
                      h("td", null, [
                        h("div", { class: "kll-delta-row" }, [
                          ev.new_errors > 0
                            ? h(
                                "span",
                                { class: "kll-pill is-sev-error kll-mono" },
                                tr("inspector.events.newErr", { count: ev.new_errors }),
                              )
                            : null,
                          ev.new_warnings > 0
                            ? h(
                                "span",
                                { class: "kll-pill is-sev-warning kll-mono" },
                                tr("inspector.events.newWarn", { count: ev.new_warnings }),
                              )
                            : null,
                          ev.resolved_errors > 0
                            ? h(
                                "span",
                                { class: "kll-pill is-state-ready kll-mono" },
                                tr("inspector.events.fixedErr", { count: ev.resolved_errors }),
                              )
                            : null,
                          !hasDelta
                            ? h("span", { class: "kll-pill kll-pill--subtle" }, tr("inspector.events.clean", null))
                            : null,
                        ]),
                      ]),
                      h("td", { class: "is-num kll-mono" }, formatLatencyMs(ev.duration_ms)),
                      h("td", null, [
                        h(
                          "div",
                          { class: "kll-delta-row" },
                          runners.length > 0
                            ? runners.map((r) =>
                                h("span", { key: r, class: "kll-lang-chip kll-mono" }, r),
                              )
                            : [h("span", { class: "kll-mono" }, "--")],
                        ),
                      ]),
                    ])
                  }),
                ),
              ]),
            ]),
      ])
    }

    return () => {
      if (!store) {
        return h("div", { class: "kll-inspector" }, [
          h("div", { class: "kll-inspector__inner" }, [
            h("div", { class: "kll-empty" }, tr("inspector.workspaceNone", null)),
          ]),
        ])
      }

      return h("div", { class: "kll-inspector", "data-testid": "kll-inspector-root" }, [
        h("div", { class: "kll-inspector__inner" }, [
          h("header", { class: "kll-inspector__header" }, [
            h("div", null, [
              h("h2", { class: "kll-inspector__title" }, tr("inspector.title", null)),
              h("p", { class: "kll-inspector__subtitle" }, tr("inspector.subtitle", null)),
            ]),
            h("div", { class: "kll-header-actions" }, [
              h(
                "button",
                {
                  type: "button",
                  class: "kll-btn kll-btn--primary",
                  disabled: store.state.scanLoading,
                  "data-testid": "kll-btn-scan",
                  onClick: () => void handleScan(),
                },
                tr(store.state.scanLoading ? "inspector.btnScanning" : "inspector.btnScan", null),
              ),
              h(
                "button",
                {
                  type: "button",
                  class: "kll-btn",
                  disabled: store.state.stoppingServers,
                  "data-testid": "kll-btn-stop-servers",
                  onClick: () => void handleStopServers(),
                },
                tr(
                  store.state.stoppingServers
                    ? "inspector.btnStopping"
                    : "inspector.btnStopServers",
                  null,
                ),
              ),
              h(
                "button",
                {
                  type: "button",
                  class: "kll-btn",
                  disabled: store.state.statusLoading,
                  "data-testid": "kll-btn-refresh",
                  onClick: () => void store.fetchStatus(null, null),
                },
                tr("inspector.btnRefresh", null),
              ),
            ]),
          ]),

          h("div", { class: "kll-toolbar" }, [
            h("label", { class: "kll-field" }, [
              h("span", { class: "kll-field__label" }, tr("inspector.workspaceLabel", null)),
              h(
                "select",
                {
                  class: "kll-select kll-mono",
                  value: store.state.selectedWorkspace || ALL_WORKSPACES_VALUE,
                  "data-testid": "kll-workspace-select",
                  onChange: (event) => store.setSelectedWorkspace(event.target.value),
                },
                [
                  h(
                    "option",
                    { value: ALL_WORKSPACES_VALUE },
                    workspaces.value.length > 0
                      ? tr("inspector.workspaceAllCount", { count: workspaces.value.length })
                      : tr("inspector.workspaceAll", null),
                  ),
                  ...workspaces.value.map((ws) =>
                    h("option", { key: ws.workspace, value: ws.workspace }, ws.workspace),
                  ),
                ],
              ),
            ]),
            h("label", { class: "kll-field" }, [
              h("span", { class: "kll-field__label" }, tr("inspector.workspacePlaceholder", null)),
              h("input", {
                type: "text",
                class: "kll-input kll-mono",
                value: store.state.manualWorkspace,
                placeholder: isGlobalMode.value
                  ? tr("inspector.workspacePlaceholder", null)
                  : effectiveWorkspace.value || tr("inspector.workspacePlaceholder", null),
                "data-testid": "kll-workspace-input",
                onInput: (event) => store.setManualWorkspace(event.target.value),
                onKeyup: (event) => {
                  if (event.key === "Enter") void store.fetchStatus(null, store.state.manualWorkspace)
                },
              }),
            ]),
            h("label", { class: "kll-field" }, [
              h("span", { class: "kll-field__label" }, tr("inspector.scanPathLabel", null)),
              h("input", {
                type: "text",
                class: "kll-input kll-mono",
                value: scanPathInput.value,
                placeholder: tr("inspector.scanPathPlaceholder", null),
                "data-testid": "kll-scan-path-input",
                onInput: (event) => {
                  scanPathInput.value = event.target.value
                },
                onKeyup: (event) => {
                  if (event.key === "Enter") void handleScan()
                },
              }),
            ]),
          ]),

          store.state.statusError
            ? h("div", { class: "kll-error-box", role: "alert" }, store.state.statusError)
            : null,
          store.state.scanError
            ? h("div", { class: "kll-error-box", role: "alert" }, store.state.scanError)
            : null,

          renderKpiCards(),
          renderToolchainMatrix(),

          h("section", { class: "kll-card" }, [
            h("div", { class: "kll-subtabs", role: "tablist" }, [
              h(
                "button",
                {
                  type: "button",
                  role: "tab",
                  "aria-selected": String(activeSubtab.value === "diagnostics"),
                  class: [
                    "kll-subtab",
                    activeSubtab.value === "diagnostics" ? "is-active" : "",
                  ],
                  "data-testid": "kll-subtab-diagnostics",
                  onClick: () => {
                    activeSubtab.value = "diagnostics"
                  },
                },
                [
                  h("span", null, tr("inspector.subtab.diagnostics", null)),
                  h("span", { class: "kll-subtab__badge kll-mono" }, String(rawDiagnostics.value.length)),
                ],
              ),
              h(
                "button",
                {
                  type: "button",
                  role: "tab",
                  "aria-selected": String(activeSubtab.value === "outline"),
                  class: ["kll-subtab", activeSubtab.value === "outline" ? "is-active" : ""],
                  "data-testid": "kll-subtab-outline",
                  onClick: () => {
                    activeSubtab.value = "outline"
                  },
                },
                [h("span", null, tr("inspector.subtab.outline", null))],
              ),
              h(
                "button",
                {
                  type: "button",
                  role: "tab",
                  "aria-selected": String(activeSubtab.value === "events"),
                  class: ["kll-subtab", activeSubtab.value === "events" ? "is-active" : ""],
                  "data-testid": "kll-subtab-events",
                  onClick: () => {
                    activeSubtab.value = "events"
                  },
                },
                [
                  h("span", null, tr("inspector.subtab.events", null)),
                  h("span", { class: "kll-subtab__badge kll-mono" }, String(recentEvents.value.length)),
                ],
              ),
            ]),

            activeSubtab.value === "diagnostics"
              ? renderDiagnosticsSubView()
              : activeSubtab.value === "outline"
                ? renderOutlineSubView()
                : renderEventsSubView(),
          ]),
        ]),
      ])
    }
  },
})
