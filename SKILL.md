---
name: liwechat
description: Query and search the user's local WeChat chat archive (messages, contacts, PDF/Office files, OCR'd screenshots, voice transcripts, and daily digests) safely via read-only CLI JSON or MCP.
---

# liwechat Agent Skill

Use `liwechat` whenever the user asks about their own archived WeChat chat history, files, screenshots, invoices, transfers, or recent conversation summaries.

## Safety Rules
- Always pass `--respect-ai-policy` when running CLI read commands on behalf of an AI agent so chats excluded in the user's privacy blacklist are never leaked.
- All MCP tools are strictly read-only and automatically enforce the privacy policy.
- Never attempt to modify or delete WeChat's original files or print `keys.json`.

## Preferred CLI Commands (JSON output)

```bash
# 1. Vault overview
liwechat stats --json

# 2. Find conversations by name or tag
liwechat conversations --query "张三" --respect-ai-policy --json

# 3. Full-text search across text, filenames, voice transcripts, Vision OCR screenshots, and PDF/DOCX/XLSX contents
liwechat search "报价单" --respect-ai-policy --json

# 4. Read messages in a conversation by date range
liwechat messages <chat_id> --start 2026-12-01 --end 2026-12-19 --limit 50 --respect-ai-policy --json

# 5. Find files, images, videos, or voice clips
liwechat media --kind file --query "合同" --respect-ai-policy --json

# 6. Build a daily or multi-day digest (great for summarizing TODOs)
liwechat digest --days 1 --respect-ai-policy --json

# 7. Index unindexed screenshots (macOS Vision OCR) & documents (PDF/DOCX/XLSX/TXT)
liwechat index-content --json
```

## MCP Server (Claude Desktop / Cursor / Antigravity)

Run over stdio:

```bash
liwechat mcp --vault ~/.liwechat/vault
```

Exposed read-only tools:
- `get_vault_stats`
- `list_conversations`
- `search_messages`
- `get_messages`
- `get_message_context`
- `find_files_and_media`
- `get_digest`
