# CustomOpenWebUIFunction

Open WebUI 自定义 Functions 插件集合（monorepo）：多个独立的单文件 Python 插件（Pipe / Filter），外加一份 Open WebUI 官方插件开发文档的本地镜像。

## 目录

| 目录 | 内容 |
|---|---|
| [`codex-sdk/`](codex-sdk/) | OpenAI Codex SDK Pipe（`openai_codex_sdk.py`） |
| [`branch-merger/`](branch-merger/) | 对话分支汇总工具：分支合并 Filter + 对话树选择 Action |
| [`functions/`](functions/) | 插件项目工作区，按 Function 类型分 `Filter/`、`Pipe/` 目录，布局见 [functions/README.md](functions/README.md) |
| [`docs/`](docs/) | Open WebUI 官方 Extensibility / Plugin 文档本地镜像（20 篇），中文索引见 [docs/README.md](docs/README.md) |
| [`misc/`](misc/) | 孵化中 / 参考项目与历史归档，部分为第三方作品 |

## 插件形态

单文件 Python 插件：文件头 frontmatter（`title` / `author` / `version` / `requirements` 等）+ 顶层 `class Pipe` / `class Filter` + 内嵌 `class Valves(BaseModel)` 配置。部署方式：把文件内容粘贴进 Open WebUI 的 Functions 编辑器（或挂载到容器），由 Open WebUI 后端加载。

## 许可

- `docs/` 镜像的文档正文与配图版权归 Open WebUI 贡献者所有（BSD-3-Clause，v0.6.6 起附加品牌保留条款），此处仅为本地开发参考的镜像副本，出处与快照版本见 [docs/README.md](docs/README.md)。
- `misc/` 中部分项目为第三方作品，仅作参考收录，版权归各自作者。
- 其余插件项目版权归各自 frontmatter 中标注的作者。
