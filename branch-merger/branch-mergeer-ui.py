"""
Title: Branch Merger UI
Description: 渲染交互式对话树，让用户选择叶节点进行分支汇总
Type: Action
"""

import json
import re
import time
import uuid

from pydantic import BaseModel, Field
from typing import Optional

from open_webui.models.chats import Chats


# 匹配 OpenWebUI serialize_output 产生的 <details type="reasoning"> / <details type="tool_calls">
# 块，用于在树节点预览里剥掉推理/工具调用包装、只显示正文。
_DETAILS_BLOCK_RE = re.compile(
    r'<details\s+type="(?:reasoning|tool_calls)"[^>]*>.*?</details>',
    re.DOTALL | re.IGNORECASE,
)


class Action:
    class Valves(BaseModel):
        priority: int = Field(
            default=0, description="Priority level for the action."
        )

    def __init__(self):
        self.valves = self.Valves()

    async def action(
        self,
        body: dict,
        __user__: Optional[dict] = None,
        __event_emitter__: Optional[callable] = None,
    ) -> dict:
        """
        Action 入口：被用户点击触发
        body 即 form_data，包含 chat_id, messages, model, session_id, id
        body["id"] 是触发 action 的那条助手消息的 ID (responseMessageId)
        """
        chat_id = body.get("chat_id", "")
        message_id = body.get("id", "")

        # 1. 拉取完整消息树
        messages_map = await Chats.get_messages_map_by_chat_id(chat_id)
        if not messages_map:
            return {"messages": [{"id": message_id, "content": "未找到对话历史"}]}

        # 2. 构建树形数据
        tree_data = self._build_tree_data(messages_map)

        # 3. 找出所有叶节点
        leaf_nodes = [
            {
                "id": mid,
                "preview": self._truncate_preview(self._extract_text(msg, strip_details=True), 80),
                "role": msg.get("role", ""),
            }
            for mid, msg in messages_map.items()
            if not msg.get("childrenIds", [])
        ]

        # 4. 生成 HTML
        html = self._generate_tree_html(tree_data, leaf_nodes)

        # 5. 通过 __event_emitter__ 发送 embeds（实时渲染 iframe）
        if __event_emitter__:
            await __event_emitter__(
                {
                    "type": "chat:message:embeds",
                    "data": {
                        "embeds": [html],
                    },
                }
            )

        # 6. 同时通过返回值更新消息（确保持久化）
        return {
            "messages": [
                {
                    "id": message_id,
                    "embeds": [html],
                }
            ]
        }

    def _extract_text(self, msg: dict, strip_details: bool = False) -> str:
        """从消息中提取可读文本，兼容 OpenWebUI 各版本的内容存储格式。

        - content 为 str：直接用（最常见，serialize_output 产出的 HTML 串）。
        - content 为 list：多模态 content blocks，拼接各 text 部分。
        - content 为空：依次回退到 originalContent、output（OR-aligned 列表），
          避免 bwrap/取消/异常保存导致 content 列为空时整条 AI 回复丢失。
        - strip_details=True 时剥掉 <details type="reasoning|tool_calls"> 包装，
          只留正文，用于树节点预览。
        """
        content = msg.get("content")
        text = ""
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            parts = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                t = block.get("text")
                if isinstance(t, str):
                    parts.append(t)
                elif isinstance(t, list):
                    for sub in t:
                        if isinstance(sub, dict) and isinstance(sub.get("text"), str):
                            parts.append(sub["text"])
            text = "\n".join(p for p in parts if p)

        if not text:
            oc = msg.get("originalContent")
            if isinstance(oc, str) and oc:
                text = oc

        if not text:
            text = self._serialize_output_text(msg.get("output") or [])

        if strip_details:
            text = _DETAILS_BLOCK_RE.sub("", text).strip()

        return text or ""

    @staticmethod
    def _serialize_output_text(output: list) -> str:
        """从 OpenWebUI 的 output（OR-aligned 列表）里抽取 message/reasoning 文本。

        当 content 列为空但 output 存在时（例如实时保存异常、消息被中断后恢复），
        用这条路径把 AI 回复还原出来。只取文本，不还原 <details> HTML 包装。
        """
        parts = []
        for item in output or []:
            if not isinstance(item, dict):
                continue
            itype = item.get("type", "")
            if itype == "message":
                for cp in item.get("content", []):
                    if isinstance(cp, dict) and isinstance(cp.get("text"), str) and cp["text"]:
                        parts.append(cp["text"])
            elif itype == "reasoning":
                src = item.get("summary", []) or item.get("content", [])
                for cp in src:
                    if isinstance(cp, dict) and isinstance(cp.get("text"), str) and cp["text"]:
                        parts.append(cp["text"])
        return "\n".join(parts)

    def _build_tree_data(self, messages_map: dict) -> dict:
        """将 messages_map 构建为前端可渲染的树结构。

        注意：只把 preview（截断后的纯文本）放进 HTML，不带完整 content。
        完整 content 可能长达几十万字符，嵌进 <script> 会让 embed HTML 膨胀、
        甚至因含 </script> 等子串破坏 JSON 解析，导致整棵树渲染失败。
        """
        nodes = []
        for mid, msg in messages_map.items():
            preview = self._extract_text(msg, strip_details=True)
            nodes.append(
                {
                    "id": mid,
                    "parentId": msg.get("parentId"),
                    "childrenIds": msg.get("childrenIds", []),
                    "role": msg.get("role", ""),
                    "preview": (preview[:60] + "...") if len(preview) > 60 else preview,
                    "isLeaf": len(msg.get("childrenIds", [])) == 0,
                    "timestamp": msg.get("timestamp", 0),
                }
            )
        nodes.sort(key=lambda n: n.get("timestamp", 0))
        return {"nodes": nodes}

    @staticmethod
    def _truncate_preview(text: str, limit: int) -> str:
        text = text or ""
        return (text[:limit] + "...") if len(text) > limit else text

    def _generate_tree_html(self, tree_data: dict, leaf_nodes: list) -> str:
        """生成交互式树形选择 HTML。

        JSON 以 < 转义后嵌入 <script>，避免任何消息内容里出现的
        </script> 子串提前终止脚本块、破坏整棵树渲染。
        """
        tree_json = json.dumps(tree_data, ensure_ascii=False).replace("<", "\\u003c")
        leaf_json = json.dumps(leaf_nodes, ensure_ascii=False).replace("<", "\\u003c")

        return f'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<style>
  * {{ margin: 0; padding: 0; box-sizing: border-box; }}
  body {{ font-family: -apple-system, sans-serif; padding: 16px; color: #e0e0e0; background: transparent; }}
  h3 {{ margin-bottom: 12px; color: #7c3aed; }}
  .tree-container {{ max-height: 350px; overflow-y: auto; border: 1px solid #444; border-radius: 8px; padding: 12px; margin-bottom: 12px; background: #1a1a2e; }}
  .tree-node {{ padding: 6px 8px; margin: 2px 0; border-radius: 4px; cursor: pointer; display: flex; align-items: center; gap: 8px; font-size: 13px; transition: background 0.2s; }}
  .tree-node:hover {{ background: #2a2a4e; }}
  .tree-node .role-badge {{ font-size: 10px; padding: 2px 6px; border-radius: 4px; font-weight: bold; flex-shrink: 0; }}
  .role-user {{ background: #1e40af; color: #fff; }}
  .role-assistant {{ background: #059669; color: #fff; }}
  .leaf-checkbox {{ width: 16px; height: 16px; accent-color: #7c3aed; flex-shrink: 0; }}
  .section {{ margin-bottom: 12px; }}
  .section label {{ display: block; margin-bottom: 6px; font-size: 13px; color: #a0a0a0; }}
  textarea {{ width: 100%; min-height: 60px; padding: 8px; border-radius: 6px; border: 1px solid #444; background: #1a1a2e; color: #e0e0e0; font-size: 14px; resize: vertical; }}
  select {{ width: 100%; padding: 8px; border-radius: 6px; border: 1px solid #444; background: #1a1a2e; color: #e0e0e0; font-size: 14px; }}
  .btn {{ width: 100%; padding: 10px; border: none; border-radius: 8px; font-size: 15px; font-weight: bold; cursor: pointer; margin-top: 8px; }}
  .btn-primary {{ background: linear-gradient(135deg, #7c3aed, #5b21b6); color: #fff; }}
  .btn-primary:hover {{ opacity: 0.9; }}
  .info {{ font-size: 12px; color: #888; margin-top: 4px; }}
  .hint {{ font-size: 11px; color: #666; margin-top: 4px; font-style: italic; }}
</style>
</head>
<body>

<h3>🔀 分支汇总</h3>

<div class="section">
  <label>选择要汇总的叶节点（可多选）</label>
  <div class="tree-container" id="treeContainer"></div>
  <div class="info" id="selectInfo">已选择 0 个节点</div>
</div>

<div class="section">
  <label>你的指令 / Prompt</label>
  <textarea id="instruction" placeholder="例如：综合以上分支的观点，取长补短，给出一个完整的结论..."></textarea>
</div>

<button class="btn btn-primary" id="generateBtn">🚀 生成汇总</button>
<div class="hint">提示：汇总结果将插入到当前查看的分支末尾。如需挂载到其他分支，请先在对话中切换到该分支。</div>

<script>
const treeData = {tree_json};
const leafNodes = {leaf_json};
const selectedNodes = new Set();

function renderTree() {{
  const container = document.getElementById('treeContainer');
  container.innerHTML = '';
  const nodeMap = {{}};
  treeData.nodes.forEach(n => nodeMap[n.id] = n);
  const roots = treeData.nodes.filter(n => !n.parentId);

  function renderNode(node, depth) {{
    const div = document.createElement('div');
    div.className = 'tree-node';
    div.style.paddingLeft = (depth * 20 + 8) + 'px';

    if (node.isLeaf) {{
      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.className = 'leaf-checkbox';
      cb.checked = selectedNodes.has(node.id);
      cb.addEventListener('change', () => {{
        if (cb.checked) selectedNodes.add(node.id);
        else selectedNodes.delete(node.id);
        updateInfo();
      }});
      div.appendChild(cb);
    }} else {{
      const spacer = document.createElement('span');
      spacer.style.width = '16px';
      spacer.style.display = 'inline-block';
      spacer.style.flexShrink = '0';
      div.appendChild(spacer);
    }}

    const badge = document.createElement('span');
    badge.className = 'role-badge ' + (node.role === 'user' ? 'role-user' : 'role-assistant');
    badge.textContent = node.role === 'user' ? '用户' : 'AI';
    div.appendChild(badge);

    const text = document.createElement('span');
    text.textContent = node.preview || '(空)';
    text.style.opacity = node.isLeaf ? '1' : '0.6';
    text.style.overflow = 'hidden';
    text.style.textOverflow = 'ellipsis';
    text.style.whiteSpace = 'nowrap';
    div.appendChild(text);

    container.appendChild(div);
    (node.childrenIds || []).forEach(cid => {{
      if (nodeMap[cid]) renderNode(nodeMap[cid], depth + 1);
    }});
  }}
  roots.forEach(r => renderNode(r, 0));
}}

function updateInfo() {{
  document.getElementById('selectInfo').textContent = '已选择 ' + selectedNodes.size + ' 个节点';
}}

document.getElementById('generateBtn').addEventListener('click', () => {{
  if (selectedNodes.size === 0) {{
    alert('请至少选择一个叶节点');
    return;
  }}
  const instruction = document.getElementById('instruction').value.trim();
  if (!instruction) {{
    alert('请输入你的指令');
    return;
  }}

  // 把标记/节点列表包进 <details> 折叠块：OpenWebUI 的 Markdown 渲染器会把
  // 行首的 <details> 渲染成默认折叠的 Collapsible，这样用户消息气泡里只显示
  // 指令正文，元数据默认折叠隐藏。节点 id 仍随消息原文送给 Filter 解析。
  // 注意：<details> 必须独占行首、<summary> 独占一行，detailsTokenizer 才识别。
  const payload = instruction + '\\n\\n<details>\\n<summary>分支汇总元数据</summary>\\n' +
    '@@MERGE_BRANCHES@@\\n' +
    'nodes: ' + JSON.stringify(Array.from(selectedNodes)) + '\\n' +
    '@@END_META@@\\n' +
    '</details>';

  // OpenWebUI 前端的 input:prompt:submit 处理器读取 data.text（不是 data.prompt），
  // 字段名写错会导致提交空消息、用户气泡不出现、模型收不到指令。
  window.parent.postMessage({{ type: 'input:prompt:submit', text: payload }}, '*');
}});

renderTree();
</script>
</body>
</html>'''