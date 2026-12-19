# kohaku-lsp-lens Project Guidelines

## 项目入口与职责边界
- 项目名称：`kohaku-lsp-lens`（面向 KohakuTerrarium 2.2+ 的编辑后实时增量诊断自修、热启动 LSP 语言服务池、省 Token 符号大纲导航与可视化诊断面板扩展包）。
- 核心入口：`kohaku.yaml`（KT 扩展清单，`plugins:` + `ui:` SDK `>=1.2,<2`）、`kohaku_lsp_lens/`（插件钩子、双通道诊断运行器、常驻 LSP 客户端池、6 个代码智能工具 `lsp_diagnostics`/`lsp_outline`/`lsp_read_symbol`/`lsp_navigation`/`lsp_rename`/`lsp_format` 与 FastAPI 状态/扫描/大纲接口）、`ui/`（前端诊断工作台 Tab、会话 Dock 实时健康浮条与设置面板）。
- 团队协作分工：
  - 主控代理：架构规划、跨端契约冻结、只读代码审查（Reviewer）、真机集成验证与交付沟通。
  - 后端代理：唯一负责 `kohaku_lsp_lens/`、`pyproject.toml`、`kohaku.yaml`、`README.md`、`creatures/` 与 `tests/` 后端真实集成测试。
  - 前端代理：唯一负责 `ui/`（ESM 入口、CSS 样式、三语 `i18n`、诊断工作台与 Dock 浮窗）及前端单测与语法校验。

## 执行与交付约定
- 代码注释仅使用 English；优先纯函数与严格结构化类型（KT 框架 `BasePlugin`/`BaseTool`/FastAPI 与 LSP 进程管理类除外）；自定义内部函数显式声明所有参数，不使用默认参数值；禁止兜底静默吞错。
- 测试采用真实工具链与真实 KT 插件/工具钩子集成验证（如 Python `ast`、`pyright`、`pyright-langserver`、`node --check`、FastAPI 路由），不编写纯 Mock 假测试；若调用 Cargo 检查必须显式指定临时专属 `--target-dir` 并在结束后清理，清除继承的共享 `CARGO_TARGET_DIR`。
- 未经用户明确指令，不创建 Git 提交、不重写历史；保持工作区干净可审阅。

## 文档维护职责
- `AGENTS.md` 记录项目执行约定、写入边界与验证交付方式；`MEMORY.md`（已加入 `.gitignore`）记录已核实的架构事实、文件地图与避坑结论，两份文档不重复记载同一内容。
- 每轮涉及项目的任务收尾前核查是否产生需保留的新事实或需纠正的旧认知，仅在有实际变化时就地更新 `MEMORY.md`。

## 仓库内容边界

Git 仅保留最终项目本体所需的代码、资源、配置及正式文件；build 产物、开发需求、任务说明、设计草稿、验证测试、日志、报告、上下文记录、中间产物以及 Agent 或用户在开发过程中产生的其他工作痕迹，均应删除或加入 `.gitignore`，不要纳入版本控制。严禁过度保护、冗余测试、过度哈希校验等严重拖慢开发速度的行为。严禁在代码中使用硬编码路径；如果必须，也只允许使用项目目录下的相对目录。
