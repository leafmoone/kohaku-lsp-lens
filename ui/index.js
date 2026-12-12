/**
 * KohakuTerrarium UI extension entry for kohaku-lsp-lens.
 *
 * Registers the shared reactive API store, session floating health overlay,
 * full-page LSP Lens workbench tab, Graph creature diagnostics badge,
 * settings preferences section, and Ctrl+Alt+L toggle command.
 */

import { defineAsyncComponent } from "vue"
import { defineExtension } from "@kohakuterrarium/ui-sdk"

import { disposeLspLensStore, initLspLensStore } from "./src/api.js"
import { DiagGraphBadge, DockDiagnosticsOverlay } from "./src/DockDiagnosticsOverlay.js"

async function importUiModule(kt, relPath, relativeFallback) {
  let url = ""
  if (kt && typeof kt.assetUrl === "function") {
    try {
      url = kt.assetUrl(relPath)
    } catch (_noToken) {
      url = ""
    }
  }
  if (!url) {
    return relativeFallback()
  }
  try {
    return await import(/* @vite-ignore */ url)
  } catch (_first) {
    if (typeof kt.freshAssetUrl !== "function") {
      throw _first
    }
    const freshUrl = await kt.freshAssetUrl(relPath)
    return import(/* @vite-ignore */ freshUrl)
  }
}

export default defineExtension((kt) => {
  const store = initLspLensStore(kt)

  const LazyInspectorTab = defineAsyncComponent(() =>
    importUiModule(kt, "src/InspectorTab.js", () => import("./src/InspectorTab.js")).then(
      (mod) => mod.InspectorTab,
    ),
  )

  const LazySettingsSection = defineAsyncComponent(() =>
    importUiModule(kt, "src/SettingsSection.js", () => import("./src/SettingsSection.js")).then(
      (mod) => mod.SettingsSection,
    ),
  )

  kt.registerOverlay("stage", DockDiagnosticsOverlay)
  kt.registerTab("inspector", LazyInspectorTab)
  kt.registerGraphBadge("diag-badge", DiagGraphBadge)
  kt.registerSettingsSection("preferences", LazySettingsSection)

  kt.registerCommand("toggle-lsp-lens", () => {
    if (typeof kt.isOverlayVisible === "function" && !kt.isOverlayVisible("stage")) {
      if (typeof kt.showOverlay === "function") {
        kt.showOverlay("stage")
      }
    }
    store.toggleDockBar()
  })

  kt.onDispose(() => {
    disposeLspLensStore(kt)
  })
})
