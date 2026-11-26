# Kohaku LSP Lens

Local edit diagnostics and targeted source inspection for KohakuTerrarium. Install the extension using KT and start the `lsp_coder` creature (requires the `kt-biome` SWE base), or enable the `lsp_lens` plugin on a coding creature. The REST API is for the local operator; arbitrary workspaces and process controls require KT administrator access in multi-user mode.

When automatic diagnostics are enabled, Lens checks before and after successful `write` and `multi_edit` operations. Only newly introduced errors are commit blockers; pre-existing errors do not prevent a commit. The `bash` hook recognizes direct `git commit` commands and ordinary shell command chains, not arbitrary shell expansion or nested scripts. This is a coding aid, not a Git enforcement or shell security boundary. Tool failures and timeouts are reported as incomplete; they are not proof the file is clean. After an edit, a language server's unversioned diagnostics are not treated as current. Such a server can still answer navigation requests.

- `lsp_diagnostics`: check files in the current workspace and filter by severity.
- `lsp_outline`: get qualified symbols, signatures and source ranges before reading a file.
- `lsp_read_symbol`: retrieve only a named symbol's source, with line numbers.
- `lsp_navigation`: definitions, references, hover or workspace symbols. Positions are one-based in tool input; native LSP replies retain their zero-based ranges.

Python, JSON, YAML and TOML syntax checks use the installed KT Python runtime and its YAML dependency. Optional tools are discovered in the workspace and PATH; Lens does not install them. Pyright, TypeScript language servers, rust-analyzer and gopls run as local stdio servers. JS syntax checking uses Node when available. Optional lint and compiler tools can load project configuration or run project build logic: scan only trusted workspaces. Cargo fallback is limited to explicit workspace scans and uses an isolated temporary target directory. A detected Rustup shim does not guarantee that the `rust-analyzer` component is installed. Without LSP, Python uses AST candidates and other supported languages use structural or identifier fallback; fallback is not a substitute for semantic resolution.

Settings are persisted as `lsp_lens_settings.json` under the KT configuration directory. The API prefix is `/api/ext/kohaku-lsp-lens` (`status`, `settings`, `scan`, `outline`, `stop-servers`). Server processes stop when their last plugin binding unloads, when explicitly stopped, or after five minutes idle.

Run `python -B -m pytest -q tests` with the installed KT package importable and Node/`pyright-langserver` on PATH. Run `ruff check kohaku_lsp_lens tests` for lint validation.
