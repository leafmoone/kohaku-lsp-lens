/**
 * KohakuTerrarium UI extension entry for kohaku-lsp-lens.
 *
 * Registers the shared reactive API store, session floating health overlay,
 * full-page LSP Lens workbench tab, Graph creature diagnostics badge,
 * settings preferences section, and Ctrl+Alt+L toggle command.
 */

import { defineExtension } from "@kohakuterrarium/ui-sdk"

import { disposeLspLensStore, initLspLensStore } from "./src/api.js"
import { DiagGraphBadge, DockDiagnosticsOverlay } from "./src/DockDiagnosticsOverlay.js"
import { InspectorTab } from "./src/InspectorTab.js"
import { SettingsSection } from "./src/SettingsSection.js"

export default defineExtension((kt) => {
  const store = initLspLensStore(kt)

  kt.registerOverlay("stage", DockDiagnosticsOverlay)
  kt.registerTab("inspector", InspectorTab)
  kt.registerGraphBadge("diag-badge", DiagGraphBadge)
  kt.registerSettingsSection("preferences", SettingsSection)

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
