import { h } from "vue"
import { iconChevron } from "./inspectorIcons.js"
import { countOutlineSymbols } from "./utils.js"

export function renderOutlinePane({
  store, tr, outlinePathInput, outlineWorkspace, quickOutlineFiles,
  collapsedNodes, toggleOutlineNode, openOutlineForFile, handleLoadOutline,
}) {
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
