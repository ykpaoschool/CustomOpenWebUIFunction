# functions/

OpenWebUI 自定义 Function 项目工作区，按 Function 类型分目录，与 OpenWebUI 的 Function 类型一一对应：

- `Filter/` — Filter 类项目（inlet / outlet 改写消息）：
  - `Student-Filter` — 学生端内容策略 Filter：关键词拦截 + SMTP 通知教师 + 历史脱敏
  - `global-system-prompt-injector` — 全局系统提示注入（按模型标签黑白名单）
  - `local-vision-bridge` — 本地视觉桥：把图片发给本地/远端视觉模型，结果注入对话
- `Pipe/` — Pipe 类项目（接入新模型 / Provider）：
  - `model-reroute` — 模型自动兜底：错误码触发 fallback 链并提醒用户

## 约定

- 每个项目一个 kebab-case 子目录，内含插件 `.py` 与 `README.md`（现状、用法、配置）。
- `CLAUDE.md`（设计决策、踩坑记录）与 `plans/`（实现方案、验证清单）不进 git。
- 新增项目：确定插件类型 → 放入对应类型目录 → kebab-case 命名。
