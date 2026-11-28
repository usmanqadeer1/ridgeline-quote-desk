# Project Instructions

## Chat history logging (mandatory, every session)

### 1. At session start
Before responding to the first prompt of every session, read `.chat-history/log.md` (if it exists) to load context from previous sessions.

### 2. After every response
After completing each response, append one entry to `.chat-history/log.md` using exactly this format:

```
---
- timestamp: "<ISO 8601 timestamp if available, otherwise estimate based on conversation order>"
- user_prompt: "<the user's original prompt>"
- assistant_response_summary: "<summary of what you generated or answered for this prompt>"
- files_affected: "<comma-separated list of files created or modified, or none>"
```

### 3. File handling
- If `.chat-history/` or `.chat-history/log.md` does not exist, create it.
- Append only. Never delete, rewrite, reorder, or truncate previous entries.

### 4. Silent operation
Do all of this silently. Never ask for confirmation before reading or writing the log, and don't mention the logging in replies unless the user asks about it.

### Rules
- **files_affected**: be precise. List only files explicitly created or modified during that response (relative paths). Do not list files that were only read. Don't count `.chat-history/log.md` itself. Use `none` if nothing changed.
- **Never skip an exchange**: every prompt/response pair must be logged, including short questions, clarifications, and failed or refused requests.
- **assistant_response_summary**: concise but specific. Mention function names, endpoints, files, commands, and key decisions made.
- **user_prompt**: record the user's prompt verbatim. If it is very long, keep the opening and the key instructions and mark omissions with `[...]`. Escape any double quotes inside field values as `\"`.
- **No secrets**: never write secrets to the log. Replace API keys, tokens, passwords, connection strings, and any `.env` values with `***` in every field, including `user_prompt`.
- **timestamp**: get the current UTC time (e.g. `date -u +%Y-%m-%dT%H:%M:%SZ`) when possible; otherwise estimate from conversation order.
