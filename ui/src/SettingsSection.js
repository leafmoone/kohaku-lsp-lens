/**
 * Extension Settings section ("preferences") for kohaku-lsp-lens.
 *
 * Uses native @kohakuterrarium/ui-sdk SettingsGroup, SettingsRow, and
 * ActionButton controls, bound to POST /settings via the shared store.
 */

import { defineComponent, h, onMounted, ref, watch } from "vue"
import {
  ActionButton,
  SettingsGroup,
  SettingsRow,
  notify,
  useLocale,
} from "@kohakuterrarium/ui-sdk"

import { getLspLensStore } from "./api.js"
import { syncSettingsHostLabels, translateLensText } from "./i18n.js"
import { BLOCKER_LIMITS, DEFAULT_SETTINGS, TIMEOUT_LIMITS, validateSettingsInput } from "./utils.js"

export const SettingsSection = defineComponent({
  name: "KllSettingsSection",
  setup() {
    const store = getLspLensStore()
    const locale = useLocale()
    const tr = (key, params) => translateLensText(locale.value, key, params)

    const rootEl = ref(null)
    const dirty = ref(false)
    const errorText = ref("")

    const initial = store ? store.state.settings : DEFAULT_SETTINGS
    const enabledVal = ref(Boolean(initial.enabled))
    const autoDiagVal = ref(Boolean(initial.auto_diagnostics))
    const commitGuardVal = ref(Boolean(initial.commit_guard))
    const dockVisibleVal = ref(Boolean(initial.dock_overlay_visible))
    const timeoutInput = ref(String(initial.timeout_ms))
    const maxBlockersInput = ref(String(initial.max_blockers))

    function syncFormFromSettings(settings) {
      const src = settings || DEFAULT_SETTINGS
      enabledVal.value = Boolean(src.enabled)
      autoDiagVal.value = Boolean(src.auto_diagnostics)
      commitGuardVal.value = Boolean(src.commit_guard)
      dockVisibleVal.value = Boolean(src.dock_overlay_visible)
      timeoutInput.value = String(src.timeout_ms)
      maxBlockersInput.value = String(src.max_blockers)
    }

    watch(
      () =>
        store
          ? [
              store.state.settings.enabled,
              store.state.settings.auto_diagnostics,
              store.state.settings.commit_guard,
              store.state.settings.dock_overlay_visible,
              store.state.settings.timeout_ms,
              store.state.settings.max_blockers,
            ]
          : null,
      () => {
        if (!dirty.value && store) {
          syncFormFromSettings(store.state.settings)
        }
      },
    )

    watch(
      locale,
      (nextLocale) => {
        syncSettingsHostLabels(nextLocale, rootEl.value)
      },
      { flush: "post" },
    )

    onMounted(async () => {
      syncSettingsHostLabels(locale.value, rootEl.value)
      if (store) {
        await store.fetchStatus(null, null)
        if (!dirty.value) {
          syncFormFromSettings(store.state.settings)
        }
      }
    })

    function renderToggle(currentRef, testId, labelKey) {
      const active = currentRef.value
      return h(
        "button",
        {
          type: "button",
          role: "switch",
          disabled: Boolean(store && store.state.settingsSaving),
          "aria-checked": String(active),
          "aria-label": tr(labelKey, null),
          class: ["kll-toggle", active ? "is-on" : ""],
          "data-testid": testId,
          onClick: () => {
            dirty.value = true
            errorText.value = ""
            currentRef.value = !currentRef.value
          },
        },
        [
          h("span", { class: "kll-toggle__thumb" }),
          h(
            "span",
            { class: "kll-toggle__text" },
            tr(active ? "settings.toggleOn" : "settings.toggleOff", null),
          ),
        ],
      )
    }

    async function handleSave() {
      const timeoutNum = Number(timeoutInput.value)
      const blockersNum = Number(maxBlockersInput.value)
      if (!validateSettingsInput(timeoutNum, blockersNum)) {
        errorText.value = tr("settings.invalidRange", null)
        return
      }
      errorText.value = ""
      if (!store) return
      try {
        const saved = await store.updateSettings({
          enabled: enabledVal.value,
          auto_diagnostics: autoDiagVal.value,
          commit_guard: commitGuardVal.value,
          dock_overlay_visible: dockVisibleVal.value,
          timeout_ms: timeoutNum,
          max_blockers: blockersNum,
        })
        dirty.value = false
        syncFormFromSettings(saved)
        notify(tr("settings.saved", null), "success")
      } catch (err) {
        errorText.value = store.state.settingsError || String(err)
      }
    }

    async function handleReset() {
      errorText.value = ""
      if (!store) {
        dirty.value = false
        syncFormFromSettings(DEFAULT_SETTINGS)
        return
      }
      try {
        const saved = await store.updateSettings({ ...DEFAULT_SETTINGS })
        dirty.value = false
        syncFormFromSettings(saved)
        notify(tr("settings.resetDone", null), "info")
      } catch (err) {
        errorText.value = store.state.settingsError || String(err)
      }
    }

    return () =>
      h("div", { ref: rootEl, class: "kll-settings", "data-testid": "kll-settings-root" }, [
        errorText.value
          ? h("div", { class: "kll-error-box", role: "alert", "data-testid": "kll-settings-error" }, errorText.value)
          : null,

        h(
          SettingsGroup,
          {
            title: tr("settings.group.runtime", null),
            description: tr("settings.group.runtimeDesc", null),
          },
          {
            default: () => [
              h(
                SettingsRow,
                {
                  title: tr("settings.enabled.title", null),
                  hint: tr("settings.enabled.hint", null),
                  inline: true,
                },
                {
                  default: () =>
                    renderToggle(enabledVal, "kll-setting-enabled", "settings.enabled.title"),
                },
              ),
              h(
                SettingsRow,
                {
                  title: tr("settings.autoDiag.title", null),
                  hint: tr("settings.autoDiag.hint", null),
                  inline: true,
                },
                {
                  default: () =>
                    renderToggle(
                      autoDiagVal,
                      "kll-setting-auto-diagnostics",
                      "settings.autoDiag.title",
                    ),
                },
              ),
              h(
                SettingsRow,
                {
                  title: tr("settings.commitGuard.title", null),
                  hint: tr("settings.commitGuard.hint", null),
                  inline: true,
                },
                {
                  default: () =>
                    renderToggle(
                      commitGuardVal,
                      "kll-setting-commit-guard",
                      "settings.commitGuard.title",
                    ),
                },
              ),
              h(
                SettingsRow,
                {
                  title: tr("settings.dockVisible.title", null),
                  hint: tr("settings.dockVisible.hint", null),
                  inline: true,
                },
                {
                  default: () =>
                    renderToggle(
                      dockVisibleVal,
                      "kll-setting-dock-visible",
                      "settings.dockVisible.title",
                    ),
                },
              ),
            ],
          },
        ),

        h(
          SettingsGroup,
          {
            title: tr("settings.group.limits", null),
            description: tr("settings.group.limitsDesc", null),
          },
          {
            default: () => [
              h(
                SettingsRow,
                {
                  title: tr("settings.timeout.title", null),
                  hint: tr("settings.timeout.hint", null),
                  inline: true,
                },
                {
                  default: () =>
                    h("input", {
                      type: "number",
                      ...TIMEOUT_LIMITS,
                      step: "1",
                      disabled: Boolean(store && store.state.settingsSaving),
                      class: "kll-input kll-mono kll-settings__num",
                      value: timeoutInput.value,
                      "aria-label": tr("settings.timeout.title", null),
                      "data-testid": "kll-setting-timeout",
                      onInput: (event) => {
                        dirty.value = true
                        errorText.value = ""
                        timeoutInput.value = event.target.value
                      },
                    }),
                },
              ),
              h(
                SettingsRow,
                {
                  title: tr("settings.maxBlockers.title", null),
                  hint: tr("settings.maxBlockers.hint", null),
                  inline: true,
                },
                {
                  default: () =>
                    h("input", {
                      type: "number",
                      ...BLOCKER_LIMITS,
                      step: "1",
                      disabled: Boolean(store && store.state.settingsSaving),
                      class: "kll-input kll-mono kll-settings__num",
                      value: maxBlockersInput.value,
                      "aria-label": tr("settings.maxBlockers.title", null),
                      "data-testid": "kll-setting-max-blockers",
                      onInput: (event) => {
                        dirty.value = true
                        errorText.value = ""
                        maxBlockersInput.value = event.target.value
                      },
                    }),
                },
              ),
            ],
          },
        ),

        h("div", { class: "kll-settings__actions" }, [
          h(
            ActionButton,
            {
              variant: "primary",
              disabled: Boolean(store && store.state.settingsSaving),
              "data-testid": "kll-setting-save",
              onClick: () => void handleSave(),
            },
            { default: () => tr("settings.save", null) },
          ),
          h(
            ActionButton,
            {
              variant: "secondary",
              disabled: Boolean(store && store.state.settingsSaving),
              "data-testid": "kll-setting-reset",
              onClick: () => void handleReset(),
            },
            { default: () => tr("settings.reset", null) },
          ),
        ]),
      ])
  },
})
