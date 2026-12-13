# Branch Merger / 分支汇总

OpenWebUI 对话分支汇总工具：在对话树上勾选若干叶节点，把每条分支从根到叶的完整上下文合并后交给 LLM，按你的指令生成综合回复。

An OpenWebUI tool for merging conversation branches: pick leaf nodes on the chat tree, merge each branch's full root-to-leaf context, and let the LLM produce a combined answer following your instruction.

---

## 它解决什么问题 / What it Solves

OpenWebUI 的对话支持分支——同一条用户消息下可以有多条助手回复，形成分支树。当你想把多个分支的结论综合起来（取长补短、对比、汇总）时，原生 UI 无法把多条分支的上下文一起喂给模型。本工具让你在交互式对话树上勾选若干叶节点，自动回溯每条到根的完整对话链并合并送给 LLM。

OpenWebUI chats branch: one user message can have multiple assistant replies, forming a tree. When you want to synthesize several branches' conclusions, the native UI can't feed multiple branch contexts to the model at once. This tool lets you pick leaf nodes on an interactive tree, automatically traces each one back to the root, merges the full chains, and sends them to the LLM.

---

## 工作原理 / How It Works

两个独立插件协同（OpenWebUI 每个 Function 文件只能是 Pipe / Filter / Action 之一，故拆为两个）：

Two independent plugins work together (each OpenWebUI Function file can only be one of Pipe / Filter / Action, hence the split):

- **Action**（`branch-mergeer-ui.py`）：在助手消息工具栏渲染按钮，点击后拉取消息树、生成交互式 HTML 选择界面（嵌入 iframe），供用户勾选叶节点并输入指令。
- **Filter**（`branch-merge-filter.py`）：拦截用户消息中的 `@@MERGE_BRANCHES@@` 标记，解析选中的节点 id，拉取完整消息树，为每个叶节点回溯到根，组装合并后的 messages 替换 `body["messages"]`。

数据流 / Data flow:

```
Action 选叶节点 → 注入 @@MERGE_BRANCHES@@ 标记 → Filter 拦截 → 合并多分支上下文 → 送 LLM
Action picks leaves → injects @@MERGE_BRANCHES@@ marker → Filter intercepts → merges branch contexts → sends to LLM
```

内部实现细节（`Chats.get_messages_map_by_chat_id`、`parentId` 回溯、`_extract_text` 多格式内容兼容、`<details>` 折叠标记等）见 [CLAUDE.md](CLAUDE.md)。

For internal implementation details (`Chats.get_messages_map_by_chat_id`, `parentId` tracing, `_extract_text` multi-format content handling, `<details>` marker folding, etc.), see [CLAUDE.md](CLAUDE.md).

---

## 部署 / Deployment

把两个 `.py` 文件分别粘贴进 OpenWebUI 的 Functions 编辑器并保存，或挂载到容器 `/app/backend/data/functions/`：

Paste each `.py` file into OpenWebUI's Functions editor and save, or mount them into the container at `/app/backend/data/functions/`:

- `branch-mergeer-ui.py` — Type: Action
- `branch-merge-filter.py` — Type: Filter

两者都要启用。无额外 `requirements`，仅依赖 OpenWebUI 内置的 `open_webui` 与 `pydantic`。

Enable both. No extra `requirements` — depends only on OpenWebUI's built-in `open_webui` and `pydantic`.

---

## 使用 / Usage

1. 在任意助手消息上点击 **Branch Merger UI** 按钮，弹出嵌入的对话树。
2. 勾选要汇总的叶节点（可多选），在指令框输入 prompt（例如"综合以上分支观点，取长补短给出一个完整结论"），点击 **生成汇总**。
3. 用户消息气泡只显示你的指令 + 一行折叠的"分支汇总元数据"（标记默认折叠隐藏）；模型基于所有选中分支的完整上下文回复，结果插入当前所在分支末尾。
4. 如需把汇总结果挂到其他分支，先在对话中切换到该分支再触发。

1. Click the **Branch Merger UI** button on any assistant message to open the embedded chat tree.
2. Pick the leaf nodes to merge (multi-select), type your instruction (e.g. "synthesize the above branches into one complete conclusion"), and click **生成汇总**.
3. The user bubble shows only your instruction plus a collapsed "分支汇总元数据" line (markers hidden by default); the model replies using the full context of all selected branches, and the result is appended to the current branch.
4. To attach the result to a different branch, switch to that branch in the chat first, then trigger.

---

## 注意事项 / Notes

- 两个文件通过 `@@MERGE_BRANCHES@@` / `@@END_META@@` 标记与 `nodes` JSON 耦合，修改标记格式须同步两边。
- 若用户开启了 `expandDetails` 设置，气泡里的元数据折叠块会展开露出标记（默认折叠）。
- 临时对话（temp chat）不持久化，分支汇总需要正常保存的对话。

- The two files are coupled by the `@@MERGE_BRANCHES@@` / `@@END_META@@` markers and the `nodes` JSON; changing the marker format requires updating both sides.
- If `expandDetails` is enabled, the collapsed metadata block in the bubble will expand and reveal the markers (collapsed by default).
- Temporary chats aren't persisted; branch merging requires a normally saved chat.
