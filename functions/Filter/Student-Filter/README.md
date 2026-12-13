# Student AI Tutor Filter (OpenWebUI Function)

**Content policy gate for student-facing Open WebUI instances: blocks student messages that match configured keywords, notifies the responsible teacher by email, and keeps previously blocked messages out of the model's context.**

## How it works

- **Blocking** — when the student's latest message matches a configured keyword, the turn is aborted and the student sees a bilingual block notice (configurable). The model never sees the message.
- **Teacher notification** — an SMTP email is sent with the original text, student name/email/username, groups, matched keywords, timestamp and a chat link. Every hit sends an email; there is no cooldown or deduplication.
- **History redaction** — on every turn, earlier student messages that match keywords are replaced with a placeholder in the context sent to the model. The chat transcript on screen keeps the original text.
- **Fail-open** — unexpected plugin errors are logged and the request passes through; only a keyword match blocks.
- **Recipient resolution** — the student's Open WebUI groups are looked up server-side; `GROUP_RECIPIENTS` maps a group name or group ID to one or more teacher emails (unions across multiple groups, deduped). Students in no mapped group fall back to `DEFAULT_RECIPIENTS`.

## How to use

1. In Open WebUI, go to `Admin Panel` -> `Functions`, create a new Function (type Filter), paste `student-AITutor-filter.py` and name it e.g. `student_filter`.
2. Configure the valves below: keywords, recipient mapping and SMTP settings. `KEYWORDS` is empty by default, which disables blocking entirely.
3. Attach the filter to the models students use (`Admin Panel` -> `Models` -> Filters) or enable it globally.
4. First deployment: set `DRY_RUN=true`, send a message with a blocked keyword, verify the rendered email in the server logs, then switch `DRY_RUN` off.

## Valves

### Blocking rules

| Valve | Default | Meaning |
|---|---|---|
| `priority` | `0` | Filter execution order (lower runs first) |
| `KEYWORDS` | (empty) | Blocked keywords, newline/comma/semicolon separated. Empty = disabled |
| `CASE_SENSITIVE` | `false` | Case-sensitive keyword matching |
| `BLOCK_MESSAGE` | bilingual notice | Message shown to the student when blocked |
| `HISTORY_PLACEHOLDER` | `[Message removed by the AI Tutor content policy]` | Replacement text in model history for previously blocked messages |

### Recipients

| Valve | Default | Meaning |
|---|---|---|
| `GROUP_RECIPIENTS` | `{}` | JSON object mapping group name or group ID to an email string or array, e.g. `{"Grade 7A": ["t1@example.com", "t2@example.com"]}` |
| `DEFAULT_RECIPIENTS` | (empty) | Comma-separated fallback recipients when no group matches |

### SMTP

| Valve | Default | Meaning |
|---|---|---|
| `SMTP_HOST` | (empty) | SMTP server hostname. Empty = skip sending email |
| `SMTP_PORT` | `587` | SMTP port (587 for STARTTLS, 465 for SSL) |
| `SMTP_SECURITY` | `starttls` | `starttls`, `ssl` or `none` |
| `SMTP_USERNAME` / `SMTP_PASSWORD` | (empty) | Credentials; login is skipped when username is empty |
| `SMTP_FROM` / `SMTP_FROM_NAME` | (empty) / `AI Tutor Guard` | Sender address (falls back to `SMTP_USERNAME`) and display name |
| `SMTP_TIMEOUT` | `10` | Connection timeout in seconds |

### Email content & debug

| Valve | Default | Meaning |
|---|---|---|
| `EMAIL_SUBJECT_TEMPLATE` | `[AI Tutor] Content policy violation - {student_name}` | Placeholders: `{student_name}` `{student_email}` `{groups}` `{matched_keywords}` `{date}` `{chat_id}` |
| `EMAIL_CONTEXT_MESSAGES` | `0` | Number of messages before the blocked one to include as recent context; 0 disables |
| `APP_BASE_URL` | (empty) | Public base URL for chat links (`{base}/c/{chat_id}`); falls back to the request base URL |
| `DRY_RUN` | `false` | Print the rendered email instead of sending; blocking still applies |
| `DEBUG` | `false` | Verbose logging (prefix `[StudentFilter]`) |

## Notes

- ASCII keywords match on word boundaries (`ass` does not match `class`); keywords containing non-ASCII characters (e.g. Chinese) match as substrings. Whitespace is normalized before matching, so line-break tricks like `shut\nup` are caught.
- If `SMTP_HOST` is empty, recipients resolve to nobody, or sending fails, the message is still blocked — only the notification is skipped (logged as `[StudentFilter] ERROR`).
- Only message text is inspected; multimodal messages are handled (text parts extracted), no OCR on images.
- Open WebUI does not run filters on background task calls (title/tag generation etc.), so those are unaffected.
