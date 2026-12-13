# OpenWebUI Functions 开发规范

## 概览

OpenWebUI 的扩展性系统分为三层：
1. **Tools & Functions** - 内置 Python 脚本，零基础设施，即时迭代
2. **OpenAPI & MCP** - 外部 HTTP 服务
3. **Pipelines** - 独立容器处理重计算

## 三种 Function 类型

### 1. Action Function (操作函数)
- 在消息工具栏显示自定义按钮
- 用户点击后执行服务器端 Python 代码
- 用途：交互式消息、数据可视化、文件下载等

**基本结构：**
```python
from pydantic import BaseModel

class Action:
    def __init__(self):
        self.valves = self.Valves()

    class Valves(BaseModel):
        priority: int = 0  # 控制按钮显示顺序
        parameter_name: str = "default_value"

    async def action(self, body: dict, __user__=None, __event_emitter__=None, 
                     __event_call__=None, __model__=None, __request__=None, __id__=None):
        return {"content": "结果内容"}
```

**事件系统：**
- `__event_emitter__` - 发送实时更新到前端
- `__event_call__` - 请求用户确认或输入

**支持多动作：**
```python
actions = [
    {"id": "summarize", "name": "Summarize", "icon_url": "..."},
    {"id": "translate", "name": "Translate", "icon_url": "..."}
]
```

### 2. Filter Function (过滤器函数)
- 修改发送到 LLM 的数据（inlet）
- 实时修改 LLM 返回的响应（stream）
- 修改最终输出（outlet）

**基本结构：**
```python
from pydantic import BaseModel

class Filter:
    def __init__(self):
        self.valves = self.Valves()

    class Valves(BaseModel):
        pass

    def inlet(self, body: dict) -> dict:
        # 修改用户输入
        return body

    def stream(self, event: dict) -> dict:
        # 实时修改输出
        return event

    def outlet(self, body: dict) -> None:
        # 修改最终输出
        pass
```

**Toggle 功能（0.6.10+）：**
```python
def __init__(self):
    self.toggle = True  # 创建开关 UI
    self.icon = "https://example.com/icon.svg"  # 显示图标
```

**优先级控制：**
- 在 Valves 中定义 `priority: int` 控制执行顺序

### 3. Pipe Function (管道函数)
- 添加新的 AI 模型支持（如 Anthropic、Vertex AI）
- 扩展 OpenWebUI 的模型提供商

**基本结构：**
```python
from pydantic import BaseModel

class Pipe:
    def __init__(self):
        self.valves = self.Valves()

    class Valves(BaseModel):
        pass

    def pipe(self, body: dict, __user__=None, __model__=None) -> dict:
        return {"text": "响应文本"}
```

## 通用特性

### Valves（配置参数）
- 继承 `BaseModel`
- 定义配置选项供管理员调整

### 特殊参数
- `__user__` - 当前用户对象（含权限信息）
- `__event_emitter__` - 实时事件发送
- `__event_call__` - 双向通信（确认、输入）
- `__model__` - 模型信息
- `__request__` - FastAPI 请求对象

### Frontmatter 元数据
```python
"""
title: My Function
author: @admin
version: 1.0.0
required_open_webui_version: 0.5.0
icon_url: https://example.com/icon.svg
requirements: requests,beautifulsoup4
"""
```

### 安全警告
- 只安装可信来源的 Functions
- 导入前审查代码
- Function 可执行任意 Python 代码，有安全风险

## 资源

- 官方文档：https://docs.openwebui.com/features/extensibility/
- 社区市场：https://openwebui.com/