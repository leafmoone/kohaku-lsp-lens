import { h } from "vue"
import { notify } from "@kohakuterrarium/ui-sdk"
import { iconCopy, iconFileCode } from "./inspectorIcons.js"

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

async function copyLocation(loc, tr) {
  const ok = await copyTextToClipboard(loc)
  notify(
    tr(ok ? "inspector.toastCopied" : "inspector.toastCopyFailed", { loc }),
    ok ? "success" : "error",
  )
}

export function renderDiagnosticsPane({ groups, severityFilter, searchQuery, openOutlineForFile, tr }) {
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
                    const position = `${item.line}:${item.column}`
                    const location = `${group.path}:${position}`
                    return h(
                      "div",
                      {
                        key: `${group.path}-${item.line}-${item.column}-${item.code}-${idx}`,
                        class: ["kll-diag-item", `is-sev-${sev}`],
                        "data-testid": "kll-diag-item",
                      },
                      [
                        h("div", { class: "kll-diag-item__top" }, [
                          h("span", { class: "kll-diag-loc kll-mono" }, `L${position}`),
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
                              title: location,
                              "data-testid": "kll-copy-loc",
                              onClick: () => void copyLocation(location, tr),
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
