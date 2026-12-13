"""
Title: Branch Merge Filter
Description: 拦截 @@MERGE_BRANCHES@@ 指令，拉取多分支上下文，合并后发送给 LLM
Type: Filter
"""

import json
import re
from typing import Optional

from pydantic import BaseModel, Field

from open_webui.models.chats import Chats


MERGE_MARKER = "@@MERGE_BRANCHES@@"
META_END = "@@END_META@@"

# 剥掉用户消息里包裹标记的 <details>/<summary> HTML 标签（仅用于解析指令正文，
# 不影响 LLM 收到的完整内容——inlet 会用 _build_merged_messages 重写 messages）。
_DETAILS_TAG_RE = re.compile(r"</?details\b[^>]*>", re.IGNORECASE)
_SUMMARY_TAG_RE = re.compile(r"<summary>.*?</summary>", re.DOTALL | re.IGNORECASE)


class Filter:
    class Valves(BaseModel):
        priority: int = Field(
            default=10, description="Priority level for the filter operations."
        )

    def __init__(self):
        self.valves = self.Valves()

    async def inlet(
        self,
        body: dict,
        __user__: Optional[dict] = None,
        __metadata__: Optional[dict] = None,
    ) -> dict:
        messages = body.get("messages", [])
        if not messages:
            return body

        last_msg = messages[-1]
        if last_msg.get("role") != "user":
            return body

        content = last_msg.get("content", "")
        if MERGE_MARKER not in content:
            return body

        # 1. 解析结构化指令
        meta, user_instruction = self._parse_merge_command(content)
        if not meta:
            return body

        node_ids = meta.get("nodes", [])
        if not node_ids:
            return body

        # 2. 获取 chat_id
        chat_id = ""
        if __metadata__:
            chat_id = __metadata__.get("chat_id", "")

        # 3. 拉取完整消息树
        messages_map = await Chats.get_messages_map_by_chat_id(chat_id)
        if not messages_map:
            return body

        # 4. 为每个选中的叶节点提取完整上下文链
        branch_contexts = []
        for nid in node_ids:
            chain = self._trace_to_root(messages_map, nid)
            if chain:
                branch_contexts.append({
                    "node_id": nid,
                    "messages": [
                        {"role": m.get("role", ""), "content": self._extract_text(m)}
                        for m in chain
                    ],
                })

        if not branch_contexts:
            return body

        # 5. 组装合并后的消息列表
        merged_messages = self._build_merged_messages(branch_contexts, user_instruction)
        body["messages"] = merged_messages

        return body

    def _parse_merge_command(self, content: str) -> tuple:
        """解析 @@MERGE_BRANCHES@@ ... @@END_META@@ 标记。

        新格式（UI 把标记包进折叠 <details>）：
            {指令正文}

            <details>
            <summary>分支汇总元数据</summary>
            @@MERGE_BRANCHES@@
            nodes: ["..."]
            @@END_META@@
            </details>

        指令正文取 <details> 块之前的内容（剥掉残留的 HTML 标签）；
        nodes 仍取 @@MERGE_BRANCHES@@ 与 @@END_META@@ 之间。
        兼容旧格式（指令在 @@END_META@@ 之后、无 <details> 包裹）。
        """
        try:
            if MERGE_MARKER not in content or META_END not in content:
                return None, ""

            meta_start = content.index(MERGE_MARKER) + len(MERGE_MARKER)
            meta_end = content.index(META_END)
            meta_str = content[meta_start:meta_end].strip()

            # 指令正文在 MARKER 之前；剥掉 <details>/<summary> 包装标签与空白。
            instruction_part = content[: content.index(MERGE_MARKER)]
            instruction_part = _DETAILS_TAG_RE.sub("", instruction_part)
            instruction_part = _SUMMARY_TAG_RE.sub("", instruction_part)
            user_instruction = instruction_part.strip()

            # 兼容旧格式：指令在 @@END_META@@ 之后。
            if not user_instruction:
                tail = content[meta_end + len(META_END):]
                tail = _DETAILS_TAG_RE.sub("", tail)
                user_instruction = tail.strip()

            meta = {}
            for line in meta_str.split("\n"):
                line = line.strip()
                if ":" in line:
                    key, val = line.split(":", 1)
                    key = key.strip()
                    val = val.strip()
                    if key == "nodes":
                        meta["nodes"] = json.loads(val)
                    else:
                        meta[key] = val
            return meta, user_instruction
        except (ValueError, json.JSONDecodeError):
            return None, ""

    def _extract_text(self, msg: dict) -> str:
        """从消息中提取可读文本，兼容 OpenWebUI 各版本的内容存储格式。

        content 为 str 时直接用；为 list（多模态 blocks）时拼接 text 部分；
        为空时回退到 originalContent、再回退到 output（OR-aligned 列表），
        避免某些保存路径下 content 列为空导致 AI 回复丢失、模型收不到上下文。
        保留完整正文（含推理 <details>）以给 LLM 充足上下文。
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

        return text or ""

    @staticmethod
    def _serialize_output_text(output: list) -> str:
        """从 OpenWebUI 的 output（OR-aligned 列表）里抽取 message/reasoning 文本。"""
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

    def _trace_to_root(self, messages_map: dict, leaf_id: str) -> list:
        chain = []
        current_id = leaf_id
        while current_id and current_id in messages_map:
            msg = messages_map[current_id]
            chain.append(msg)
            current_id = msg.get("parentId")
        chain.reverse()
        return chain

    def _build_merged_messages(self, branch_contexts: list, user_instruction: str) -> list:
        messages = []
        system_content = (
            "你是一个对话分支汇总助手。用户从多个对话分支中选择了若干叶节点，"
            "每个分支包含一条从根到该叶节点的完整对话链。"
            "请根据用户的指令，综合所有选定分支的上下文，给出一个完整、准确的回答。"
        )
        messages.append({"role": "system", "content": system_content})

        for i, branch in enumerate(branch_contexts):
            branch_text = f"=== 分支 {i + 1} ===\n"
            for msg in branch["messages"]:
                role_label = "用户" if msg["role"] == "user" else "助手"
                branch_text += f"[{role_label}] {msg['content']}\n"
            branch_text += f"=== 分支 {i + 1} 结束 ===\n"

            messages.append({"role": "user", "content": f"以下是第 {i + 1} 个分支的完整对话上下文：\n\n{branch_text}"})
            messages.append({"role": "assistant", "content": f"已收到分支 {i + 1} 的上下文，请继续提供其他分支。"})

        messages.append({
            "role": "user",
            "content": f"以上是所有 {len(branch_contexts)} 个选定分支的对话上下文。\n\n我的指令：{user_instruction}"
        })
        return messages