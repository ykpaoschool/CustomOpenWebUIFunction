"""
title: Student AI Tutor Filter
author: Colin Chen
version: 0.1.0
description: Blocks student messages that match configured policy keywords, notifies teachers by SMTP email, and redacts previously blocked messages from model history.
"""

import asyncio
import inspect
import json
import re
import smtplib
import ssl
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr, formatdate
from typing import Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field


LOG_PREFIX = "[StudentFilter]"
DEFAULT_SUBJECT_TEMPLATE = "[AI Tutor] Content policy violation - {student_name}"
DEFAULT_HISTORY_PLACEHOLDER = "[Message removed by the AI Tutor content policy]"


class _ContentBlocked(Exception):
    """内部使用：标记本轮需要被拦截（与代码缺陷区分开，避免被兜底 except 吞掉）。"""


class _KeepMissingDict(dict):
    """format_map 用：未知占位符原样保留，不让邮件标题模板把流程搞崩。"""

    def __missing__(self, key):
        return "{" + key + "}"


def _normalize_whitespace(text: str) -> str:
    """把连续空白压成单个空格，避免 'shut\\nup' 之类的换行绕过匹配。"""

    return re.sub(r"\s+", " ", text or "").strip()


def _extract_text(content) -> str:
    """从消息 content 里抽纯文本。兼容字符串和多模态 part 列表。"""

    if isinstance(content, str):
        return content

    if isinstance(content, list):
        parts: List[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and part.get("type") == "text":
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)

    return ""


def _group_fields(group) -> Tuple[str, str]:
    """兼容 GroupModel 对象与 dict 两种取值方式，返回 (group_id, group_name)。"""

    if isinstance(group, dict):
        group_id = group.get("id")
        group_name = group.get("name")
    else:
        group_id = getattr(group, "id", None)
        group_name = getattr(group, "name", None)

    return (
        str(group_id or "").strip(),
        str(group_name or "").strip(),
    )


class Filter:
    class Valves(BaseModel):
        # --- 拦截规则 -------------------------------------------------------
        priority: int = Field(
            default=0,
            description="Filter execution order. Lower values run first.",
        )
        KEYWORDS: str = Field(
            default="",
            description=(
                "Blocked keywords, separated by newlines or commas. "
                "English/ASCII keywords match on word boundaries (so 'ass' does not match 'class'); "
                "keywords containing non-ASCII characters (e.g. Chinese) match as substrings. "
                "Leave empty to disable blocking entirely."
            ),
        )
        CASE_SENSITIVE: bool = Field(
            default=False,
            description="Match keywords case-sensitively.",
        )
        BLOCK_MESSAGE: str = Field(
            default=(
                "您的消息包含不符合使用规范的语言，已被拦截并通知老师。\n"
                "Your message contains language that violates the acceptable use policy. "
                "It has been blocked and your teacher has been notified."
            ),
            description="Message shown to the student when a message is blocked.",
        )
        HISTORY_PLACEHOLDER: str = Field(
            default=DEFAULT_HISTORY_PLACEHOLDER,
            description=(
                "Replacement text for previously blocked student messages in the history "
                "sent to the model. The chat transcript keeps the original text."
            ),
        )

        # --- 收件人 ---------------------------------------------------------
        GROUP_RECIPIENTS: str = Field(
            default="{}",
            description=(
                'JSON object mapping a group name or group ID to teacher email(s). '
                'Value may be a single email string or an array of emails. '
                'Example: {"Grade 7A": ["teacher1@example.com", "teacher2@example.com"], '
                '"group-uuid": "lead@example.com"}'
            ),
        )
        DEFAULT_RECIPIENTS: str = Field(
            default="",
            description=(
                "Comma-separated fallback recipients, used when the student's groups have "
                "no mapping in GROUP_RECIPIENTS."
            ),
        )

        # --- SMTP -----------------------------------------------------------
        SMTP_HOST: str = Field(
            default="",
            description="SMTP server hostname. Leave empty to skip sending email.",
        )
        SMTP_PORT: int = Field(
            default=587,
            description="SMTP port (587 for STARTTLS, 465 for SSL).",
        )
        SMTP_SECURITY: Literal["starttls", "ssl", "none"] = Field(
            default="starttls",
            description="Connection security: STARTTLS, implicit SSL, or plain text.",
        )
        SMTP_USERNAME: str = Field(
            default="",
            description="SMTP username. Authentication is skipped when empty.",
        )
        SMTP_PASSWORD: str = Field(
            default="",
            description="SMTP password.",
            json_schema_extra={"input": {"type": "password"}},
        )
        SMTP_FROM: str = Field(
            default="",
            description="Sender address. Falls back to SMTP_USERNAME when empty.",
        )
        SMTP_FROM_NAME: str = Field(
            default="AI Tutor Guard",
            description="Sender display name.",
        )
        SMTP_TIMEOUT: int = Field(
            default=10,
            description="SMTP connection timeout in seconds.",
        )

        # --- 邮件内容 / 调试 ------------------------------------------------
        EMAIL_SUBJECT_TEMPLATE: str = Field(
            default=DEFAULT_SUBJECT_TEMPLATE,
            description=(
                "Email subject template. Supported placeholders: "
                "{student_name}, {student_email}, {groups}, {matched_keywords}, {date}, {chat_id}. "
                "Unknown placeholders are kept verbatim instead of raising."
            ),
        )
        EMAIL_CONTEXT_MESSAGES: int = Field(
            default=0,
            description=(
                "Number of messages before the blocked one to include in the email "
                "as recent context. 0 disables context."
            ),
        )
        APP_BASE_URL: str = Field(
            default="",
            description=(
                "Public base URL of this Open WebUI instance, used to build chat links "
                "({base}/c/{chat_id}). Falls back to the request base URL when empty."
            ),
        )
        DRY_RUN: bool = Field(
            default=False,
            description="Render and print the email instead of sending it. Blocking still applies.",
        )
        DEBUG: bool = Field(
            default=False,
            description="Enable verbose logging.",
        )

    def __init__(self):
        self.valves = self.Valves()

    # ------------------------------------------------------------------ 入口

    async def inlet(
        self,
        body: dict,
        __user__: Optional[dict] = None,
        __metadata__: Optional[dict] = None,
        __request__=None,
    ) -> dict:
        try:
            return await self._process(body, __user__, __metadata__, __request__)
        except _ContentBlocked as exc:
            # 主动拦截：必须向上抛出，OpenWebUI 会终止本轮并展示异常文本。
            raise Exception(str(exc)) from None
        except Exception as exc:
            # 插件自身异常不应让正常提问被拦下：记日志后放行（fail-open）。
            self._log(
                f"unexpected error, allowing request through: {type(exc).__name__}: {exc}",
                error=True,
            )
            return body

    async def _process(
        self,
        body: dict,
        user: Optional[dict],
        metadata: Optional[dict],
        request,
    ) -> dict:
        keywords = self._parse_keywords()
        if not keywords:
            return body

        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            return body

        current_index: Optional[int] = None
        current_text = ""
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if isinstance(message, dict) and message.get("role") == "user":
                current_index = index
                current_text = _extract_text(message.get("content"))
                break

        if current_index is None:
            return body

        self._log(
            f"checking last user message (index={current_index}, chars={len(current_text)})",
            debug_only=True,
        )

        matched = self._find_matches(current_text, keywords)
        if not matched:
            self._redact_history(messages, current_index, keywords)
            return body

        self._log(f"blocking message; matched keywords: {', '.join(matched)}")

        user = user or {}
        metadata = metadata or {}
        user_id = str(user.get("id") or "").strip()
        chat_id = str(metadata.get("chat_id") or "").strip()

        groups = await self._load_user_groups(user_id)
        group_pairs = [_group_fields(group) for group in groups]
        recipients = self._resolve_recipients(group_pairs)
        context_messages = self._collect_context(messages, current_index)

        message = self._build_email(
            user=user,
            group_pairs=group_pairs,
            matched_keywords=matched,
            original_text=current_text,
            context_messages=context_messages,
            chat_id=chat_id,
            request=request,
            recipients=recipients,
        )

        if not recipients:
            self._log(
                "no recipients resolved (GROUP_RECIPIENTS/DEFAULT_RECIPIENTS empty); "
                "skipping notification email. Message is still blocked.",
                error=True,
            )
        else:
            # 发信失败只记日志，不解除阻断（计划中已确认接受该代价）。
            await asyncio.to_thread(self._send_email_sync, message, recipients)

        raise _ContentBlocked(self.valves.BLOCK_MESSAGE)

    # -------------------------------------------------------------- 关键字匹配

    def _parse_keywords(self) -> List[str]:
        raw = self.valves.KEYWORDS or ""
        # 换行 / 逗号 / 分号；含全角标点，方便中文管理员填写。
        items = re.split(r"[\n,;，；]+", raw)

        keywords: List[str] = []
        seen = set()
        for item in items:
            keyword = _normalize_whitespace(item)
            if not keyword:
                continue
            dedup_key = keyword if self.valves.CASE_SENSITIVE else keyword.casefold()
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            keywords.append(keyword)

        return keywords

    def _find_matches(self, text: str, keywords: List[str]) -> List[str]:
        normalized = _normalize_whitespace(text)
        if not normalized:
            return []

        case_sensitive = bool(self.valves.CASE_SENSITIVE)
        haystack = normalized if case_sensitive else normalized.casefold()

        matched: List[str] = []
        for keyword in keywords:
            if keyword.isascii():
                # 英文关键字：单词边界匹配，ass 不命中 class。
                pattern = (
                    r"(?<![A-Za-z0-9_])"
                    + re.escape(keyword)
                    + r"(?![A-Za-z0-9_])"
                )
                flags = 0 if case_sensitive else re.IGNORECASE
                try:
                    if re.search(pattern, normalized, flags):
                        matched.append(keyword)
                except re.error as exc:
                    self._log(
                        f"invalid keyword pattern {keyword!r}: {exc}",
                        error=True,
                    )
            else:
                # 中文等无词边界的语言：按子串匹配。
                needle = keyword if case_sensitive else keyword.casefold()
                if needle in haystack:
                    matched.append(keyword)

        return matched

    def _redact_history(
        self, messages: List[dict], current_index: int, keywords: List[str]
    ) -> None:
        placeholder = self.valves.HISTORY_PLACEHOLDER or DEFAULT_HISTORY_PLACEHOLDER
        redacted = 0

        for index in range(current_index):
            message = messages[index]
            if not isinstance(message, dict) or message.get("role") != "user":
                continue

            text = _extract_text(message.get("content"))
            if not text:
                continue

            if self._find_matches(text, keywords):
                message["content"] = placeholder
                redacted += 1

        if redacted:
            self._log(
                f"replaced {redacted} earlier blocked message(s) with placeholder",
                debug_only=True,
            )

    # ------------------------------------------------------------ 群组 / 收件人

    async def _load_user_groups(self, user_id: str) -> List:
        if not user_id:
            return []

        def _query():
            # 进程内导入：__user__ 不含群组信息，只能直接查 OpenWebUI 的 models。
            from open_webui.models.groups import Groups

            try:
                return Groups.get_groups_by_member_id(
                    user_id, include_inherited=True
                )
            except TypeError:
                # 老版本没有 include_inherited 参数。
                return Groups.get_groups_by_member_id(user_id)

        try:
            result = await asyncio.to_thread(_query)
            if inspect.isawaitable(result):
                result = await result
            groups = list(result or [])
        except Exception as exc:
            self._log(
                f"failed to load groups for user {user_id}: "
                f"{type(exc).__name__}: {exc}; falling back to default recipients",
                error=True,
            )
            return []

        self._log(
            "user groups: "
            + (
                ", ".join(
                    f"{name or group_id} ({group_id})"
                    for group_id, name in (_group_fields(g) for g in groups)
                )
                or "(none)"
            ),
            debug_only=True,
        )
        return groups

    def _resolve_recipients(self, group_pairs: List[Tuple[str, str]]) -> List[str]:
        mapping: Dict[str, object] = {}
        raw_mapping = (self.valves.GROUP_RECIPIENTS or "").strip()

        if raw_mapping:
            try:
                parsed = json.loads(raw_mapping)
                if isinstance(parsed, dict):
                    mapping = {
                        str(key).strip(): value
                        for key, value in parsed.items()
                        if str(key).strip()
                    }
                else:
                    self._log(
                        "GROUP_RECIPIENTS must be a JSON object; ignoring it",
                        error=True,
                    )
            except json.JSONDecodeError as exc:
                self._log(
                    f"GROUP_RECIPIENTS is not valid JSON ({exc}); ignoring it",
                    error=True,
                )

        recipients: List[str] = []
        seen = set()

        def _add(addresses):
            for address in addresses:
                key = address.casefold()
                if key in seen:
                    continue
                seen.add(key)
                recipients.append(address)

        matched_group = False
        for group_id, group_name in group_pairs:
            for key in (group_name, group_id):
                if not key or key not in mapping:
                    continue
                matched_group = True
                _add(self._coerce_recipients(mapping[key]))

        if matched_group:
            self._log(
                f"resolved {len(recipients)} recipient(s) from group mapping",
                debug_only=True,
            )

        if not recipients:
            self._log(
                "no usable group recipient; using DEFAULT_RECIPIENTS",
                debug_only=True,
            )
            _add(self._coerce_recipients(self.valves.DEFAULT_RECIPIENTS))

        if recipients:
            self._log(f"notification recipients: {', '.join(recipients)}", debug_only=True)

        return recipients

    @staticmethod
    def _coerce_recipients(value) -> List[str]:
        """把 valve 里的字符串（逗号分隔）或数组统一成邮箱列表。"""

        if isinstance(value, str):
            raw_items = re.split(r"[,;\n]+", value)
        elif isinstance(value, (list, tuple, set)):
            raw_items = []
            for item in value:
                if isinstance(item, str):
                    raw_items.extend(re.split(r"[,;\n]+", item))
        else:
            return []

        return [item.strip() for item in raw_items if item.strip()]

    # ------------------------------------------------------------------ 邮件

    def _collect_context(
        self, messages: List[dict], current_index: int
    ) -> List[Tuple[str, str]]:
        try:
            limit = int(self.valves.EMAIL_CONTEXT_MESSAGES or 0)
        except (TypeError, ValueError):
            limit = 0
        if limit <= 0:
            return []

        context: List[Tuple[str, str]] = []
        for message in messages[:current_index]:
            if not isinstance(message, dict):
                continue
            role = message.get("role")
            if role not in ("user", "assistant"):
                continue
            text = _extract_text(message.get("content")).strip()
            if not text:
                continue
            context.append((role, text))

        return context[-limit:]

    def _build_email(
        self,
        user: dict,
        group_pairs: List[Tuple[str, str]],
        matched_keywords: List[str],
        original_text: str,
        context_messages: List[Tuple[str, str]],
        chat_id: str,
        request,
        recipients: List[str],
    ) -> EmailMessage:
        now = datetime.now().astimezone()
        date_text = now.strftime("%Y-%m-%d %H:%M:%S %z (%Z)")

        student_name = str(user.get("name") or "").strip() or "(unknown)"
        student_email = str(user.get("email") or "").strip() or "(unknown)"
        username = str(user.get("username") or "").strip() or "(unknown)"
        user_id = str(user.get("id") or "").strip() or "(unknown)"
        groups_text = (
            ", ".join(name or group_id for group_id, name in group_pairs if group_id or name)
            or "(none)"
        )

        base_url = self._resolve_base_url(request)
        if chat_id:
            chat_ref = f"{base_url}/c/{chat_id}" if base_url else chat_id
        else:
            chat_ref = "(unavailable)"

        subject_values = {
            "student_name": student_name,
            "student_email": student_email,
            "groups": groups_text,
            "matched_keywords": ", ".join(matched_keywords),
            "date": date_text,
            "chat_id": chat_id or "(unavailable)",
        }
        subject = self._format_template(
            self.valves.EMAIL_SUBJECT_TEMPLATE or DEFAULT_SUBJECT_TEMPLATE,
            subject_values,
        )
        if not subject:
            subject = self._format_template(DEFAULT_SUBJECT_TEMPLATE, subject_values)

        lines = [
            "This is an automated notification from the AI Tutor.",
            "",
            "A student message was blocked by the content policy filter.",
            "",
            f"Student name: {student_name}",
            f"Student email: {student_email}",
            f"Username: {username}",
            f"User ID: {user_id}",
            f"Groups: {groups_text}",
            f"Time: {date_text}",
            f"Chat: {chat_ref}",
            f"Matched keywords: {', '.join(matched_keywords)}",
            "",
            "--- Original message ---",
            original_text,
        ]

        if context_messages:
            lines.extend(
                [
                    "",
                    f"--- Recent context (last {len(context_messages)} message(s)) ---",
                ]
            )
            for role, text in context_messages:
                lines.append(f"[{role}] {text}")
            lines.append("--- End of context ---")

        message = EmailMessage()
        message["Subject"] = subject

        from_address = self._from_address()
        from_name = (self.valves.SMTP_FROM_NAME or "").strip()
        if from_address and from_name:
            message["From"] = formataddr((from_name, from_address))
        elif from_address:
            message["From"] = from_address

        if recipients:
            message["To"] = ", ".join(recipients)
        message["Date"] = formatdate(localtime=True)
        message.set_content("\n".join(lines))

        return message

    def _send_email_sync(self, message: EmailMessage, recipients: List[str]) -> bool:
        host = (self.valves.SMTP_HOST or "").strip()

        if self.valves.DRY_RUN:
            self._log("DRY_RUN enabled; email not sent. Rendered message:")
            print(message.as_string())
            return True

        if not host:
            self._log(
                "SMTP_HOST is empty; skipping notification email. Message is still blocked.",
                error=True,
            )
            return False

        from_address = self._from_address()
        if not from_address:
            self._log(
                "SMTP_FROM and SMTP_USERNAME are both empty; skipping notification email. "
                "Message is still blocked.",
                error=True,
            )
            return False

        if not recipients:
            self._log(
                "recipient list is empty; skipping notification email. "
                "Message is still blocked.",
                error=True,
            )
            return False

        security = (self.valves.SMTP_SECURITY or "starttls").strip().lower()
        if security not in ("starttls", "ssl", "none"):
            security = "starttls"

        try:
            port = int(self.valves.SMTP_PORT)
        except (TypeError, ValueError):
            port = 0
        if port <= 0:
            port = 465 if security == "ssl" else 587

        try:
            timeout = max(1, int(self.valves.SMTP_TIMEOUT or 10))
        except (TypeError, ValueError):
            timeout = 10

        username = (self.valves.SMTP_USERNAME or "").strip()
        password = self.valves.SMTP_PASSWORD or ""
        context = ssl.create_default_context()

        server = None
        try:
            if security == "ssl":
                server = smtplib.SMTP_SSL(
                    host, port, timeout=timeout, context=context
                )
            else:
                server = smtplib.SMTP(host, port, timeout=timeout)

            if security == "starttls":
                server.ehlo()
                server.starttls(context=context)
                server.ehlo()

            if username:
                server.login(username, password)

            server.send_message(
                message, from_addr=from_address, to_addrs=list(recipients)
            )
            self._log(
                f"notification email sent to {', '.join(recipients)}",
                debug_only=True,
            )
            return True
        except Exception as exc:
            self._log(
                "failed to send notification email: "
                f"{type(exc).__name__}: {exc}. Message is still blocked.",
                error=True,
            )
            return False
        finally:
            if server is not None:
                try:
                    server.quit()
                except Exception:
                    try:
                        server.close()
                    except Exception:
                        pass

    def _from_address(self) -> str:
        return (
            (self.valves.SMTP_FROM or "").strip()
            or (self.valves.SMTP_USERNAME or "").strip()
        )

    def _resolve_base_url(self, request) -> str:
        base_url = (self.valves.APP_BASE_URL or "").strip()
        if not base_url and request is not None:
            try:
                base_url = str(getattr(request, "base_url", "") or "")
            except Exception:
                base_url = ""
        return base_url.rstrip("/")

    @staticmethod
    def _format_template(template: str, values: Dict[str, str]) -> str:
        try:
            rendered = str(template).format_map(_KeepMissingDict(values))
        except Exception:
            rendered = str(template)
        # 防止头注入 / 多行标题。
        return " ".join(str(rendered).splitlines()).strip()

    # ------------------------------------------------------------------ 日志

    def _log(self, message: str, error: bool = False, debug_only: bool = False) -> None:
        if debug_only and not self.valves.DEBUG:
            return
        prefix = f"{LOG_PREFIX} ERROR:" if error else LOG_PREFIX
        print(f"{prefix} {message}")
