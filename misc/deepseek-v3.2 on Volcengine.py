"""name: DeepSeek V3.2 on Volcengine
author: Assistant
version: 1.3
description: Connect to Volcengine DeepSeek V3.2 API
"""

import json
import re
from typing import AsyncGenerator, Optional
import asyncio
import traceback

# 使用 try-except 避免 OpenWebUI 环境缺失 Pydantic 时的错误
try:
    from pydantic import BaseModel, Field
except ImportError:
    BaseModel = object
    Field = lambda default, description: default


class Pipe:
    class Valves(BaseModel if 'BaseModel' in globals() else object):
        VOLC_API_KEY: str = Field(
            default="",
            description="火山引擎 API 密钥，可从火山方舟控制台获取"
        ) if 'Field' in globals() else ""
        VOLC_BASE_URL: str = Field(
            default="https://ark.cn-beijing.volces.com/api/v3",
            description="火山引擎 API 服务基础 URL"
        ) if 'Field' in globals() else "https://ark.cn-beijing.volces.com/api/v3"
        DEEPSEEK_MODEL_ID: str = Field(
            default="deepseek-chat",
            description="火山引擎 DeepSeek 模型 ID"
        ) if 'Field' in globals() else "deepseek-chat"
        THINKING_DEFAULT: bool = Field(
            default=True,
            description="默认是否启用深度推理功能"
        ) if 'Field' in globals() else True

    def __init__(self):
        self.valves = self.Valves()
        self.data_prefix = "data:"
        self.emitter = None

    def pipes(self):
        return [{"id": "volc-deepseek-v3.2", "name": "DeepSeek V3.2 (Volcengine)"}]

    async def pipe(
        self, body: dict, __event_emitter__: Optional[callable] = None
    ) -> AsyncGenerator[str, None]:
        """Main pipeline function"""
        thinking_state = {"thinking": -1}
        self.emitter = __event_emitter__
        stored_references = []
        search_providers = 0
        waiting_for_reference = False

        citation_stack_reference = ["[", "c", "i", "t", "a", "t", "i", "o", "n", ":", "", "]"]
        citation_stack = []
        unprocessed_content = ""

        if not self.valves.VOLC_API_KEY:
            yield json.dumps({"error": "API Key is not configured"}, ensure_ascii=False)
            return

        headers = {
            "Authorization": f"Bearer {self.valves.VOLC_API_KEY}",
            "Content-Type": "application/json",
        }

        try:
            import httpx
            model_id = self.valves.DEEPSEEK_MODEL_ID
            payload = {**body, "model": model_id}

            if "thinking" in body:
                payload["extra_body"] = payload.get("extra_body", {})
                payload["extra_body"]["thinking"] = {"type": "enabled" if body["thinking"] else "disabled"}
            elif self.valves.THINKING_DEFAULT:
                payload["extra_body"] = payload.get("extra_body", {})
                payload["extra_body"]["thinking"] = {"type": "enabled"}

            messages = payload["messages"]
            i = 0
            while i < len(messages) - 1:
                if messages[i]["role"] == messages[i + 1]["role"]:
                    alternate_role = "assistant" if messages[i]["role"] == "user" else "user"
                    messages.insert(i + 1, {"role": alternate_role, "content": "[Unfinished thinking]"})
                i += 1

            async with httpx.AsyncClient(http2=True) as client:
                async with client.stream(
                    "POST",
                    f"{self.valves.VOLC_BASE_URL}/chat/completions",
                    json=payload,
                    headers=headers,
                    timeout=300,
                ) as response:

                    if response.status_code != 200:
                        error = await response.aread()
                        yield self._format_error(response.status_code, error)
                        return

                    async for line in response.aiter_lines():
                        if not line.startswith(self.data_prefix):
                            continue

                        json_str = line[len(self.data_prefix) :].strip()

                        if json_str == "[DONE]":
                            return
                        try:
                            data = json.loads(json_str)
                        except json.JSONDecodeError as e:
                            error_detail = f"解析失败 - 内容：{json_str}，原因：{e}"
                            yield self._format_error(400, error_detail.encode())
                            return

                        if search_providers == 0:
                            choices = data.get("choices")
                            if choices and len(choices) > 0:
                                delta = choices[0].get("delta", {})
                                if delta.get("type") == "search_result":
                                    search_results = delta.get("search_results", [])
                                    if search_results:
                                        ref_count = len(search_results)
                                        yield '\u003cdetails type="search"\u003e\n'
                                        yield f"\u003csummary\u003e已搜索 {ref_count} 个网站\u003c/summary\u003e\n"
                                        for idx, result in enumerate(search_results, 1):
                                            yield f'\u003e {idx}. [{result["title"]}]({result["url"]})\n'
                                        yield "\u003c/details\u003e\n"
                                        search_providers = 3
                                        stored_references = search_results
                                        continue

                            stored_references = data.get("references", []) + data.get("citations", [])
                            if stored_references:
                                ref_count = len(stored_references)
                                yield '\u003cdetails type="search"\u003e\n'
                                yield f"\u003csummary\u003e已搜索 {ref_count} 个网站\u003c/summary\u003e\n"
                            if data.get("references"):
                                for idx, reference in enumerate(stored_references, 1):
                                    yield f'\u003e {idx}. [{reference["title"]}]({reference["url"]})\n'
                                yield "\u003c/details\u003e\n"
                                search_providers = 1
                            elif data.get("citations"):
                                for idx, reference in enumerate(stored_references, 1):
                                    yield f"\u003e {idx}. {reference}\n"
                                yield "\u003c/details\u003e\n"
                                search_providers = 2

                        choices = data.get("choices")
                        if not choices or len(choices) == 0:
                            continue
                        choice = choices[0]

                        if choice.get("finish_reason"):
                            return

                        state_output = await self._update_thinking_state(choice.get("delta", {}), thinking_state)
                        if state_output:
                            yield state_output
                            if state_output == "\n\n思考中...\n\n":
                                yield "\n"

                        content = self._process_content(choice["delta"])
                        if content:
                            if content.startswith("\n\n思考中...\n\n"):
                                content = content.replace("\n\n思考中...\n\n", "")
                                yield "\n\n思考中...\n\n"
                                await asyncio.sleep(0.1)
                                yield "\n"
                            elif content.startswith("\n\n思考结束\n\n"):
                                content = content.replace("\n\n思考结束\n\n", "")
                                yield "\n\n思考结束\n\n"
                                await asyncio.sleep(0.1)
                                yield "\n"

                            if search_providers == 1:
                                if "摘要" in content:
                                    waiting_for_reference = True
                                    yield content
                                    continue

                                if waiting_for_reference:
                                    if re.match(r"^(\d+|、)$", content.strip()):
                                        numbers = re.findall(r"\d+", content)
                                        if numbers:
                                            num = numbers[0]
                                            ref_index = int(num) - 1
                                            if 0 <= ref_index < len(stored_references):
                                                ref_url = stored_references[ref_index]["url"]
                                            else:
                                                ref_url = ""
                                            content = f"[[{num}]({ref_url})"
                                    elif not "摘要" in content:
                                        waiting_for_reference = False
                            elif search_providers == 2:
                                def replace_ref(m):
                                    idx = int(m.group(1)) - 1
                                    if 0 <= idx < len(stored_references):
                                        return f"[[{m.group(1)}]]({stored_references[idx]})"
                                    return f"[[{m.group(1)}]]()"
                                content = re.sub(r"\[(\d+)\]", replace_ref, content)
                            elif search_providers == 3:
                                skip_outer = False

                                if len(unprocessed_content) > 0:
                                    content = unprocessed_content + content
                                    unprocessed_content = ""

                                for i in range(len(content)):
                                    if i >= len(content):
                                        break
                                    if len(citation_stack) >= len(citation_stack_reference):
                                        break
                                    if content[i] == citation_stack_reference[len(citation_stack)]:
                                        citation_stack.append(content[i])
                                        if len(citation_stack) == len(citation_stack_reference):
                                            if len(citation_stack) > 10:
                                                ref_index = int(citation_stack[10]) - 1
                                                if 0 <= ref_index < len(stored_references):
                                                    ref_url = stored_references[ref_index]["url"]
                                                else:
                                                    ref_url = ""
                                                unprocessed_content = "".join(content[i + 1 :])
                                                content = f"[[{citation_stack[10]}]]({ref_url})"
                                                citation_stack = []
                                                skip_outer = False
                                                break
                                        else:
                                            skip_outer = True
                                    elif citation_stack_reference[len(citation_stack)] == "":
                                        if content[i].isdigit():
                                            citation_stack.append(content[i])
                                            skip_outer = True
                                        else:
                                            content = "".join(citation_stack) + content
                                            citation_stack = []
                                    elif citation_stack_reference[len(citation_stack)] == "]":
                                        if citation_stack[-1].isdigit():
                                            citation_stack[-1] += content[i]
                                            skip_outer = True
                                        else:
                                            content = "".join(citation_stack) + content
                                            citation_stack = []
                                    else:
                                        if len(citation_stack) > 0:
                                            content = "".join(citation_stack) + content
                                            citation_stack = []

                                if skip_outer:
                                    continue

                            yield content
        except Exception as e:
            yield self._format_exception(e)

    async def _update_thinking_state(self, delta: dict, thinking_state: dict) -> str:
        """Update thinking state and return appropriate output"""
        state_output = ""
        if thinking_state["thinking"] == -1 and delta.get("reasoning_content"):
            thinking_state["thinking"] = 0
            state_output = "\n\n思考中...\n\n"
        elif thinking_state["thinking"] == 0 and not delta.get("reasoning_content") and delta.get("content"):
            thinking_state["thinking"] = 1
            state_output = "\n\n思考结束\n\n"
        return state_output

    def _process_content(self, delta: dict) -> str:
        """Process delta to return appropriate content"""
        return delta.get("reasoning_content", "") or delta.get("content", "")

    async def _emit_status(self, description: str, done: bool = False):
        """Emit status updates"""
        if self.emitter:
            await self.emitter({
                "type": "status",
                "data": {"description": description, "done": done}
            })

    def _format_error(self, status_code: int, error: bytes) -> str:
        if isinstance(error, str):
            error_str = error
        else:
            error_str = error.decode(errors="ignore")
        try:
            err_msg = json.loads(error_str).get("message", error_str)[:200]
        except Exception:
            err_msg = error_str[:200]
        return json.dumps({"error": f"HTTP {status_code}: {err_msg}"}, ensure_ascii=False)

    def _format_exception(self, e: Exception) -> str:
        tb_lines = traceback.format_exception(type(e), e, e.__traceback__)
        detailed_error = "".join(tb_lines)
        return json.dumps({"error": detailed_error}, ensure_ascii=False)