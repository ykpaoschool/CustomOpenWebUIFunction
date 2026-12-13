# Open WebUI 插件与扩展开发文档（本地副本）

本目录是 [Open WebUI 官方文档](https://docs.openwebui.com/features/extensibility/) 中「**Extensibility / Plugin**」一支的**本地离线副本**，共 20 篇，覆盖：怎么选扩展类型 → 怎么写 Tool / Function（Pipe、Filter、Action、Event）→ 插件进阶机制（Valves、事件、保留参数、Rich UI）→ 怎么用外部 OpenAPI / MCP 服务器接工具。

- **正文保持上游英文原文**，只做格式清理（MDX → 标准 Markdown、Docusaurus 组件 → 原生写法、站内链接 → 本地相对链接或上游绝对链接），不做删改，便于与官网逐段对照、也便于日后增量同步。
- 每个文件的 YAML frontmatter 里记着 `source_url` / `source_file` / `upstream_commit`，一眼能追溯到上游原文。

> **中文速查**：只想快速查 Pipe / Filter / Action 的骨架代码、Valves、特殊参数，看 [misc/OPENWEBUI_DEVELOPMENT_GUIDE.md](../misc/OPENWEBUI_DEVELOPMENT_GUIDE.md)（仓库自维护的中文提纲版）。本目录是**完整、逐字**的上游文档。

---

## 目录结构

目录与官网 URL **一一对应**，所以官网地址去掉 `https://docs.openwebui.com/` 前缀就是本目录里的相对路径。

```
docs/
├── README.md                              # 本文件：中文索引
├── features/extensibility/
│   ├── index.md                           # 扩展性总览：选型表、架构分层、限制
│   ├── mcp.md                             # MCP（模型上下文协议）：原生接入、OAuth、排错
│   ├── community.md                       # 社区插件：浏览与安全导入
│   └── plugin/
│       ├── index.md                       # 插件体系总览 + 安全须知
│       ├── functions/
│       │   ├── index.md                   # Function 通用约定：安装、依赖、Valves
│       │   ├── action.md                  # Action：消息工具栏上的自定义按钮
│       │   ├── filter.md                  # Filter：inlet / stream / outlet 改写消息
│       │   ├── pipe.md                    # Pipe：接入新模型 / 新 Provider
│       │   └── event.md                   # Event：响应系统事件（0.10.0 起新增）
│       ├── development/                   # 插件开发进阶（官方单独成章）
│       │   ├── valves.md                  # Valves / UserValves：管理员与用户配置
│       │   ├── events.md                  # Events：事件类型与发射
│       │   ├── reserved-args.md           # 保留参数：__user__ / __event_emitter__ 等
│       │   ├── rich-ui.md                 # Rich UI：在回复里内嵌 HTML / JS
│       │   └── under-the-hood.md          # 进阶机制：路由、并发、生命周期钩子
│       └── tools/
│           ├── index.md                   # Tool：让模型能调用的工具
│           ├── development.md             # Tool 开发详解：事件、引用、状态、迁移
│           └── openapi-servers/
│               ├── index.md               # 外部工具服务器（OpenAPI / MCP）总览
│               ├── open-webui.md          # 用 OpenAPI 规范接入
│               ├── mcp.md                 # 用 MCP 接入（含 mcpo 代理方案）
│               └── faq.md                 # 常见问题
└── static/images/                         # 文档配图（从官网下载）
```

---

## 页面索引

| 页面 | 本地文件 | 上游地址 | 讲什么 |
|------|----------|----------|--------|
| 扩展性总览 | [index.md](features/extensibility/index.md) | [链接](https://docs.openwebui.com/features/extensibility/) | 我该用 Tool、Pipe 还是 Filter？两层架构（进程内 Python vs 外部 HTTP）、能力边界与限制 |
| MCP | [mcp.md](features/extensibility/mcp.md) | [链接](https://docs.openwebui.com/features/extensibility/mcp) | 原生接 MCP Server、OAuth、流式 HTTP 传输的限制与排错 |
| 社区插件 | [community.md](features/extensibility/community.md) | [链接](https://docs.openwebui.com/features/extensibility/community) | 在社区站浏览 / 一键导入插件，以及导入前的安全检查 |
| 插件体系总览 | [plugin/index.md](features/extensibility/plugin/index.md) | [链接](https://docs.openwebui.com/features/extensibility/plugin/) | Tool 与 Function 是什么、怎么装、**安装前必读的安全警告** |
| Function 通用约定 | [functions/index.md](features/extensibility/plugin/functions/index.md) | [链接](https://docs.openwebui.com/features/extensibility/plugin/functions/) | 四种 Function 的共性：保存与安装、依赖自动安装、Valves / UserValves、优先级 |
| Action Function | [functions/action.md](features/extensibility/plugin/functions/action.md) | [链接](https://docs.openwebui.com/features/extensibility/plugin/functions/action) | 在消息下方生成按钮；`action()` 入参与返回值、子动作、图标、事件交互 |
| Filter Function | [functions/filter.md](features/extensibility/plugin/functions/filter.md) | [链接](https://docs.openwebui.com/features/extensibility/plugin/functions/filter) | 三种钩子：`inlet`（入站改写）、`stream`（流式过滤）、`outlet`（出站改写）；全局/Toggle、UI 指示器、常见误区 |
| Pipe Function | [functions/pipe.md](features/extensibility/plugin/functions/pipe.md) | [链接](https://docs.openwebui.com/features/extensibility/plugin/functions/pipe) | 把一个新模型 Provider 接进模型选择器；`pipe()` / `pipes()`、流式返回、错误处理与 FAQ |
| Event Function | [functions/event.md](features/extensibility/plugin/functions/event.md) | [链接](https://docs.openwebui.com/features/extensibility/plugin/functions/event) | 响应系统事件（注册、删会话、启动完成、配置变更等），做生命周期自动化 |
| Valves | [development/valves.md](features/extensibility/plugin/development/valves.md) | [链接](https://docs.openwebui.com/features/extensibility/plugin/development/valves) | 管理员级 `Valves` 与用户级 `UserValves`：类型、UI 组件、密钥加密存储、修改已有插件的 Valves |
| Events | [development/events.md](features/extensibility/plugin/development/events.md) | [链接](https://docs.openwebui.com/features/extensibility/plugin/development/events) | 事件类型全表、`__event_emitter__` / `__event_call__` 的用法、外部工具事件 |
| Reserved Arguments | [development/reserved-args.md](features/extensibility/plugin/development/reserved-args.md) | [链接](https://docs.openwebui.com/features/extensibility/plugin/development/reserved-args) | `__user__` / `__request__` / `__event_emitter__` / `__event_call__` / `__model__` 等保留参数全解 |
| Rich UI Embedding | [development/rich-ui.md](features/extensibility/plugin/development/rich-ui.md) | [链接](https://docs.openwebui.com/features/extensibility/plugin/development/rich-ui) | 让 Tool / Action 返回可交互 HTML、JS、CSS，在聊天里当小应用跑；安全与 CORS |
| Under the Hood | [development/under-the-hood.md](features/extensibility/plugin/development/under-the-hood.md) | [链接](https://docs.openwebui.com/features/extensibility/plugin/development/under-the-hood) | 进阶：注册路由、后台任务、并发与多副本、生命周期钩子 |
| Tools 总览 | [tools/index.md](features/extensibility/plugin/tools/index.md) | [链接](https://docs.openwebui.com/features/extensibility/plugin/tools/) | Tool 是什么、内置工具、Native / Legacy 模式、工具审批、Tool Search、内置系统工具 |
| Tool 开发详解 | [tools/development.md](features/extensibility/plugin/tools/development.md) | [链接](https://docs.openwebui.com/features/extensibility/plugin/tools/development) | 写 Tool 的完整参考：生命周期、事件发射、引用（citation）、状态回传、多步进度、迁移排错 |
| 外部工具服务器 | [tools/openapi-servers/index.md](features/extensibility/plugin/tools/openapi-servers/index.md) | [链接](https://docs.openwebui.com/features/extensibility/plugin/tools/openapi-servers/) | 把跑在别处的服务接成工具：OpenAPI 与 MCP 的差别与限制 |
| OpenAPI 接入 | [tools/openapi-servers/open-webui.md](features/extensibility/plugin/tools/openapi-servers/open-webui.md) | [链接](https://docs.openwebui.com/features/extensibility/plugin/tools/openapi-servers/open-webui) | 用一份 OpenAPI 规范生成工具，配置、鉴权、转发 Cookie、调试界面 |
| MCP 接入 | [tools/openapi-servers/mcp.md](features/extensibility/plugin/tools/openapi-servers/mcp.md) | [链接](https://docs.openwebui.com/features/extensibility/plugin/tools/openapi-servers/mcp) | 直连 MCP Server，或用 `mcpo` 把 stdio MCP 转成 OpenAPI；OAuth 与事件限制 |
| 常见问题 | [tools/openapi-servers/faq.md](features/extensibility/plugin/tools/openapi-servers/faq.md) | [链接](https://docs.openwebui.com/features/extensibility/plugin/tools/openapi-servers/faq) | 工具不出现、鉴权失败、参数不对等问题的排查清单 |

---

## 怎么用这份文档

- **选型**：不知道该写 Tool、Pipe、Filter 还是 Action → 先看 [扩展性总览](features/extensibility/index.md) 的选型表（`Which Extension Do I Need?`）。
- **抄骨架**：每篇 Function 文档开头都有最小可运行骨架（class + Valves + 入口方法 + 返回结构）。
- **查参数**：`__user__` / `__event_emitter__` / `__event_call__` / `__request__` / `__model__` 等特殊参数的完整说明见 [Reserved Arguments](features/extensibility/plugin/development/reserved-args.md)。
- **改配置项**：`Valves`（管理员配）与 `UserValves`（用户配）的字段类型、UI 控件、密钥加密见 [Valves](features/extensibility/plugin/development/valves.md)。
- **排错**：先查 [FAQ](features/extensibility/plugin/tools/openapi-servers/faq.md) 与各文档末尾的 Q&A。

---

## 与上游的同步

- **上游仓库**：[open-webui/docs](https://github.com/open-webui/docs)（Docusaurus 站点源码，文档正文在 `docs/` 目录下）
- **本次同步的快照**：`307b3ad867f4`（2026-11-21），同步日期 2026-11-22
- **转换规则**（重新同步时照做即可）：
  1. 从上游 `docs/` 目录取对应 `.mdx`；
  2. 去掉 Docusaurus frontmatter 与 `import` 语句，`:::type` 提示框转成 GitHub 风格的 `> [!WARNING]` 引用块，`<ThemedImage>` 转成普通图片；
  3. 站内相对链接：命中本目录的改成相对路径（`./xxx.md`），未收录的改成 `https://docs.openwebui.com/...` 绝对链接；
  4. 图片下载到 `docs/static/images/`，正文引用改为相对路径；
  5. 每个文件加上本目录统一的 frontmatter（`title` / `title_en` / `source_url` / `source_file` / `upstream_commit` / `synced_at`）。

**本目录未收录、但被这些文档引用到的上游页面**（需要时直接看官网）：

| 页面 | 用途 |
|------|------|
| [环境变量配置](https://docs.openwebui.com/reference/env-configuration) | 文档里大量引用 `ENABLE_FUNCTIONS`、`ENABLE_TOOLS`、`WEBSOCKET_EVENT_CALLER_TIMEOUT` 等开关，都在这一页查 |
| [插件迁移指南](https://docs.openwebui.com/features/extensibility/plugin/migration/) | 0.5.0 / 0.9.0 版本的破坏性变更与迁移写法 |
| [多副本部署排错](https://docs.openwebui.com/troubleshooting/multi-replica) | 多实例部署时插件并发、去重相关 |
| [安全策略](https://docs.openwebui.com/security/security-policy) | 插件的可信来源与风险处置 |
| [Tether](https://docs.openwebui.com/ecosystem/tether) | 工具服务器的新形态 |
| [Workspace · Knowledge](https://docs.openwebui.com/features/workspace/knowledge) / [Skills](https://docs.openwebui.com/features/workspace/skills) | 插件与知识库、Skills 的边界 |
| [Channels](https://docs.openwebui.com/features/channels) / [任务模型](https://docs.openwebui.com/features/administration/task-models) / [翻译](https://docs.openwebui.com/features/administration/translations) | 与插件无关但在上游文档里被顺带提及的功能页 |

---

## 版权与许可

文档正文与配图版权归 Open WebUI 贡献者所有，遵循 Open WebUI 的许可（BSD-3-Clause，v0.6.6 起附加品牌保留条款，详见[官方许可页](https://docs.openwebui.com/license/)）。本目录仅为本地开发参考的镜像副本，原始出处以各文件 frontmatter 的 `source_url` / `source_file` 为准。
