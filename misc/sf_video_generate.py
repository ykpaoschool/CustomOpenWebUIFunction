import asyncio
import aiohttp
from pydantic import BaseModel, Field
from typing import List, Optional, Callable, Awaitable, AsyncGenerator


class Pipe:
    class Valves(BaseModel):
        base_url: str = Field(
            default="https://sf-video-generate-forward.ccrui.workers.dev",
            description="视频相关API的基础URL",
        )
        submit_auth_token: str = Field(
            default="",
            description="用于视频提交的API端点的认证令牌",
        )
        model: str = Field(
            default="tencent/HunyuanVideo",
            description="用于视频生成的模型",
        )
        seed: Optional[int] = Field(default=None, description="视频生成的可选种子")

        @property
        def submit_url(self):
            return f"{self.base_url}/video/submit"

        @property
        def status_url(self):
            return f"{self.base_url}/video/status"

    def __init__(self):
        self.type = "manifold"
        self.name = ""
        self.valves = self.Valves()
        self.emitter = None

    async def emit_status(
        self,
        message: str = "",
        done: bool = False,
    ):
        if self.emitter:
            await self.emitter(
                {
                    "type": "status",
                    "data": {
                        "description": message,
                        "done": done,
                    },
                }
            )

    def get_siliconflow_models(self) -> List[dict]:
        return [
            {"id": self.valves.model, "name": self.valves.model},
        ]

    async def get_requestId(self, prompt: str) -> str:
        payload = {"model": self.valves.model, "prompt": prompt}
        if self.valves.seed is not None:
            payload["seed"] = self.valves.seed

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.valves.submit_auth_token}",
        }

        async with aiohttp.ClientSession() as session:
            async with session.post(
                self.valves.submit_url, json=payload, headers=headers, timeout=10
            ) as response:
                if response.status != 200:
                    raise Exception(
                        f"HTTP Error {response.status}: {await response.text()}"
                    )
                response_json = await response.json()
                if "requestId" not in response_json:
                    raise Exception(f"Invalid response: {response_json}")
                return response_json["requestId"]

    def pipes(self) -> List[dict]:
        return self.get_siliconflow_models()

    async def pipe(
        self,
        body: dict,
        __user__: Optional[dict] = None,
        __event_emitter__: Callable[[dict], Awaitable[None]] = None,
        __event_call__: Callable[[dict], Awaitable[dict]] = None,
    ) -> AsyncGenerator[str, None]:
        messages = body.get("messages", [])
        prompt = ""
        if not messages:
            yield "Error: No messages provided"
            return

        if (
            len(messages) >= 2
            and messages[-1]["role"] == "assistant"
            and messages[-2]["role"] == "user"
            and isinstance(messages[-2]["content"], str)
        ):
            prompt = messages[-2]["content"]
        elif messages[-1]["role"] == "user" and isinstance(
            messages[-1]["content"], str
        ):
            prompt = messages[-1]["content"]
        else:
            yield "Error: Invalid message format"
            return

        self.emitter = __event_emitter__

        try:
            requestId = await self.get_requestId(prompt=prompt)
        except Exception as e:
            await self.emit_status(message=f"💥请求失败: {str(e)}", done=True)
            yield f"Error: {str(e)}"
            return

        # 嵌入 requestId 和 status_url 到 HTML 模板中
        html_content = f"""
<details>
  <summary>可在Artifacts中查看视频生成进度</summary>
```html
<head>
    <title>视频生成</title>
    <style>
        * {{
            margin: 0;
            padding: 0;
            box-sizing: border-box;
            font-family: "PingFang SC", "Microsoft YaHei", sans-serif;
        }}

        body {{
            background: linear-gradient(120deg, #a1c4fd 0%, #c2e9fb 100%);
            min-height: 100vh;
            display: flex;
            align-items: center;
            justify-content: center;
            padding: 2rem;
        }}

        .container {{
            max-width: 800px;
            width: 100%;
            background: rgba(255, 255, 255, 0.95);
            border-radius: 24px;
            padding: 3rem;
            box-shadow: 0 15px 35px rgba(0, 0, 0, 0.1);
            backdrop-filter: blur(10px);
        }}

        h1 {{
            color: #2c3e50;
            text-align: center;
            margin-bottom: 2.5rem;
            font-size: 2.4rem;
            font-weight: 700;
            text-shadow: 1px 1px 2px rgba(0, 0, 0, 0.1);
        }}

        .notice {{
            background: linear-gradient(to right, #e3f2fd, #bbdefb);
            color: #1565c0;
            padding: 1.5rem;
            border-radius: 16px;
            margin-bottom: 2rem;
            text-align: center;
            line-height: 1.8;
            font-size: 1.15rem;
            border: none;
            box-shadow: 0 4px 15px rgba(21, 101, 192, 0.1);
        }}

        #status {{
            text-align: center;
            padding: 1.5rem;
            margin-bottom: 2rem;
            border-radius: 16px;
            font-weight: 600;
            font-size: 1.15rem;
            display: flex;
            align-items: center;
            justify-content: center;
            gap: 12px;
            transition: all 0.3s ease;
        }}

        .status-pending {{
            background: linear-gradient(to right, #fff8e1, #ffecb3);
            color: #f57f17;
        }}

        .status-succeed {{
            background: linear-gradient(to right, #e8f5e9, #c8e6c9);
            color: #2e7d32;
        }}

        .status-error {{
            background: linear-gradient(to right, #ffebee, #ffcdd2);
            color: #c62828;
        }}

        video {{
            width: 100%;
            border-radius: 16px;
            box-shadow: 0 8px 25px rgba(0, 0, 0, 0.12);
            margin-bottom: 2rem;
            background: #f8f9fa;
        }}

        .info-card {{
            background: linear-gradient(to right, #f5f7fa, #e4e7eb);
            padding: 1.5rem;
            border-radius: 16px;
            border: none;
            box-shadow: 0 4px 15px rgba(0, 0, 0, 0.05);
        }}

        .info-card p {{
            color: #34495e;
            margin: 1rem 0;
            font-size: 1.1rem;
            font-weight: 500;
        }}

        .loading {{
            display: inline-block;
            width: 26px;
            height: 26px;
            border: 3px solid rgba(255, 255, 255, 0.3);
            border-radius: 50%;
            border-top: 3px solid #3498db;
            animation: spin 1s linear infinite;
        }}

        @keyframes spin {{
            0% {{
                transform: rotate(0deg);
            }}

            100% {{
                transform: rotate(360deg);
            }}
        }}

        @media (max-width: 768px) {{
            .container {{
                padding: 2rem;
            }}

            h1 {{
                font-size: 2rem;
            }}

            .notice {{
                font-size: 1rem;
            }}
        }}
    </style>
</head>
<body>
    <div class="container">
        <h1>视频生成</h1>
        <div class="notice">
            📢 温馨提示：视频生成约2-3分钟，可关闭页面等待
            <br>
            ⚡ 视频将在生成完成后10分钟内自动失效，请及时下载保存
        </div>
        <div id="status" class="status-pending">
            Status: Pending
            <div class="loading"></div>
        </div>
        <div id="result" style="display:none;">
            <video id="videoUrl" controls></video>
            <div class="info-card">
                <p id="inferenceTime"></p>
                <p id="seed"></p>
            </div>
        </div>
    </div>
    <script>
        const requestId = "{requestId}";
        const url = "{self.valves.status_url}";
        const pollingInterval = 1000;
        function updateStatus(status, message = null) {{
            const statusElement = document.getElementById("status");
            statusElement.className = `status-${{status.toLowerCase()}}`;
            const existingLoading = statusElement.querySelector('.loading');

            if (message) {{
                // 如果有错误消息，完全替换内容
                statusElement.innerHTML = message;
            }} else {{
                if (!existingLoading) {{
                    // 第一次更新状态
                    const statusText = document.createElement('span');
                    statusText.textContent = `Status: ${{status}}`;
                    statusElement.innerHTML = '';
                    statusElement.appendChild(statusText);

                    if (status === "Pending") {{
                        const loadingDiv = document.createElement('div');
                        loadingDiv.className = 'loading';
                        statusElement.appendChild(loadingDiv);
                    }}
                }} else {{
                    // 已存在 loading，只更新状态文本
                    const statusText = statusElement.querySelector('span');
                    if (statusText) {{
                        statusText.textContent = `Status: ${{status}}`;
                    }}

                    // 如果状态不是 Pending，移除 loading
                    if (status !== "Pending") {{
                        existingLoading.remove();
                    }}
                }}
            }}
        }}
        function checkStatus() {{
            fetch(url, {{
                method: "POST",
                headers: {{ "Content-Type": "application/json" }},
                body: JSON.stringify({{ requestId }})
            }})
                .then(response => response.ok ? response.json() : response.json().then(error => {{ throw error; }}))
                .then(data => {{
                    if (data.status === "Succeed") {{
                        updateStatus("Succeed");
                        document.getElementById("videoUrl").src = data.results.videos[0].url;
                        document.getElementById("inferenceTime").innerText =
                            `⏱️ Inference Time: ${{data.results.timings.inference.toFixed(2)}} ms`;
                        document.getElementById("seed").innerText =
                            `🎲 Generation Seed: ${{data.results.seed}}`;
                        document.getElementById("result").style.display = "block";
                        clearInterval(pollingTimer);
                    }} else {{
                        updateStatus("Pending");
                    }}
                }})
                .catch(error => {{
                    console.error("Error:", error);
                    updateStatus("Error", error.code === 20063 ? "任务已过期" : "发生错误，请稍后重试");
                    clearInterval(pollingTimer);
                }});
        }}
        checkStatus();
        let pollingTimer = setInterval(checkStatus, pollingInterval);
    </script>
```
</details>
``` html
```
        """
        yield html_content

    async def pipe_async_generator(self, *args, **kwargs) -> AsyncGenerator[str, None]:
        async for message in self.pipe(*args, **kwargs):
            yield message
