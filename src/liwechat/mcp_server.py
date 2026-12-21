"""Strictly read-only local MCP Server (JSON-RPC 2.0 over stdio) for liwechat.

Every tool call enforces the Vault's unified AI Privacy Policy:
- ``blocked_chats`` are excluded from listings, searches, context, media, and digests.
- ``max_messages_per_call`` caps returned message counts.
- ``allow_media_paths`` controls whether absolute local paths are included.
"""

from __future__ import annotations

import datetime
import json
import sys
from pathlib import Path
from typing import Any

from .media.ios_zstd import sanitize_sender_name, sanitize_zstd_text
from .vault import VaultStore

MCP_PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "liwechat", "version": "0.1.0"}


TOOLS: list[dict[str, Any]] = [
    {
        "name": "get_vault_stats",
        "description": "Return high-level counts and storage size of the local WeChat Vault.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_conversations",
        "description": "List WeChat conversations (respecting privacy policy), ordered by pinned/recent.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Optional fuzzy filter on chat title or preview."},
                "tag": {"type": "string", "description": "Optional tag name filter."},
                "limit": {"type": "integer", "default": 50, "minimum": 1, "maximum": 200},
            },
        },
    },
    {
        "name": "search_messages",
        "description": "Full-text search across chat messages, filenames, voice transcripts, OCR image text, and PDF/DOCX/XLSX contents.",
        "inputSchema": {
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string", "description": "Search keyword (Chinese or English)."},
                "chat_id": {"type": "string", "description": "Optional chat_id filter."},
                "msg_type": {"type": "string", "description": "Optional type: text|image|video|file|voice|link|transfer."},
                "limit": {"type": "integer", "default": 30, "minimum": 1, "maximum": 200},
            },
        },
    },
    {
        "name": "get_messages",
        "description": "Read messages from a specific conversation by chat_id or chat_title and optional date range.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "chat_id": {"type": "string", "description": "Exact chat_id."},
                "chat_title": {"type": "string", "description": "Fuzzy conversation title lookup if chat_id is unknown."},
                "start_date": {"type": "string", "description": "Start date YYYY-MM-DD (inclusive)."},
                "end_date": {"type": "string", "description": "End date YYYY-MM-DD (inclusive)."},
                "msg_type": {"type": "string", "description": "Optional message type filter."},
                "limit": {"type": "integer", "default": 50, "minimum": 1, "maximum": 500},
            },
        },
    },
    {
        "name": "get_message_context",
        "description": "Return messages surrounding a specific message_id for full conversation context.",
        "inputSchema": {
            "type": "object",
            "required": ["message_id"],
            "properties": {
                "message_id": {"type": "integer"},
                "window": {"type": "integer", "default": 15, "minimum": 1, "maximum": 100},
            },
        },
    },
    {
        "name": "find_files_and_media",
        "description": "Search and list images, videos, voice notes, and files (PDF/Office/etc.) stored in the Vault.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "description": "image|video|file|voice"},
                "query": {"type": "string", "description": "Filename, transcript, or extracted text match."},
                "chat_id": {"type": "string"},
                "sort": {"type": "string", "enum": ["time", "size"], "default": "time"},
                "limit": {"type": "integer", "default": 30, "minimum": 1, "maximum": 200},
            },
        },
    },
    {
        "name": "get_digest",
        "description": "Get an aggregated digest of active conversations, shared files, transfers, and messages over a date or recent days.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "Single day YYYY-MM-DD."},
                "start_date": {"type": "string", "description": "Start date YYYY-MM-DD."},
                "end_date": {"type": "string", "description": "End date YYYY-MM-DD."},
                "days": {"type": "integer", "default": 1, "minimum": 1, "maximum": 31},
            },
        },
    },
]


def _parse_date(date_str: str | None, end_of_day: bool = False) -> int | None:
    if not date_str:
        return None
    dt = datetime.datetime.strptime(date_str.strip(), "%Y-%m-%d")
    if end_of_day:
        dt = dt.replace(hour=23, minute=59, second=59)
    return int(dt.timestamp())


def _fmt_ts(ts: int | None) -> str:
    if not ts:
        return ""
    try:
        return datetime.datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, OverflowError, ValueError):
        return str(ts)


def _strip_msg(m: dict[str, Any], store: VaultStore, allow_paths: bool) -> dict[str, Any]:
    clean_sender = sanitize_sender_name(m.get("sender_id"), m.get("sender_name"))
    clean_text = sanitize_zstd_text(
        m.get("text_content"), m.get("msg_type"), sender_id=m.get("sender_id")
    )
    clean_media_name = sanitize_zstd_text(
        m.get("media_name"), m.get("msg_type"), sender_id=m.get("sender_id")
    )
    out: dict[str, Any] = {
        "id": m["id"],
        "account_id": m["account_id"],
        "chat_id": m["chat_id"],
        "chat_title": m.get("chat_title"),
        "timestamp": m["timestamp"],
        "datetime": _fmt_ts(m["timestamp"]),
        "sender_name": clean_sender,
        "is_self": bool(m.get("is_self")),
        "msg_type": m["msg_type"],
        "text": clean_text,
        "media_name": clean_media_name,
        "media_status": m.get("media_status"),
    }
    if m.get("media_transcript"):
        out["transcript"] = m["media_transcript"]
    if m.get("media_sha256"):
        out["media_sha256"] = m["media_sha256"]
        if allow_paths and m.get("media_rel_path"):
            out["media_path"] = str(store.cas.resolve(m["media_rel_path"]))
    return out


class McpServer:
    """In-process & stdio JSON-RPC 2.0 MCP server backed by a local Vault."""

    def __init__(self, vault_dir: Path | str) -> None:
        self.vault_dir = Path(vault_dir).expanduser().resolve()

    def _call_tool(self, name: str, args: dict[str, Any]) -> Any:
        with VaultStore(self.vault_dir) as store:
            policy = store.get_ai_policy()
            max_msgs = int(policy["max_messages_per_call"])
            allow_paths = bool(policy["allow_media_paths"])

            if name == "get_vault_stats":
                st = store.get_stats().to_dict()
                st["ai_blocked_chats_count"] = len(policy["blocked_chats"])
                return st

            if name == "list_conversations":
                limit = max(1, min(200, int(args.get("limit", 50))))
                return store.list_conversations(
                    query=args.get("query"),
                    tag=args.get("tag"),
                    limit=limit,
                    respect_ai_policy=True,
                )

            if name == "search_messages":
                query = str(args.get("query") or "").strip()
                if not query:
                    raise ValueError("query is required")
                limit = max(1, min(max_msgs, int(args.get("limit", 30))))
                hits = store.search_messages(
                    query,
                    chat_id=args.get("chat_id"),
                    msg_type=args.get("msg_type"),
                    limit=limit,
                    respect_ai_policy=True,
                )
                allowed = [_strip_msg(h, store, allow_paths) for h in hits]
                return {"query": query, "count": len(allowed), "results": allowed}

            if name == "get_messages":
                chat_id = args.get("chat_id")
                chat_title = args.get("chat_title")
                target_conv = None
                if chat_id:
                    target_conv = store.find_conversation_by_chat_id(
                        str(chat_id), account_id=args.get("account_id")
                    )
                elif chat_title:
                    convs = store.list_conversations(
                        query=str(chat_title), limit=50, respect_ai_policy=True
                    )
                    target_conv = convs[0] if convs else None
                if not target_conv:
                    raise ValueError("Conversation not found (provide chat_id or chat_title).")
                if store.is_chat_blocked_for_ai(
                    target_conv["account_id"], target_conv["chat_id"], policy
                ):
                    raise PermissionError("This conversation is blocked by the user's AI privacy policy.")

                limit = max(1, min(max_msgs, int(args.get("limit", 50))))
                rows, total = store.list_messages(
                    account_id=target_conv["account_id"],
                    chat_id=target_conv["chat_id"],
                    start_ts=_parse_date(args.get("start_date"), end_of_day=False),
                    end_ts=_parse_date(args.get("end_date"), end_of_day=True),
                    msg_type=args.get("msg_type"),
                    limit=limit,
                    order="desc",
                )
                rows.reverse()
                return {
                    "account_id": target_conv["account_id"],
                    "chat_id": target_conv["chat_id"],
                    "title": target_conv.get("title") or target_conv["chat_id"],
                    "total": total,
                    "returned": len(rows),
                    "messages": [_strip_msg(m, store, allow_paths) for m in rows],
                }

            if name == "get_message_context":
                msg_id = int(args["message_id"])
                window = max(1, min(max_msgs // 2 or 1, int(args.get("window", 15))))
                ctx = store.get_message_context(msg_id, window=window)
                if not ctx:
                    raise ValueError(f"Message {msg_id} not found.")
                if store.is_chat_blocked_for_ai(ctx["account_id"], ctx["chat_id"], policy):
                    raise PermissionError("This conversation is blocked by the user's AI privacy policy.")
                return {
                    "account_id": ctx["account_id"],
                    "chat_id": ctx["chat_id"],
                    "target_id": ctx["target_id"],
                    "messages": [_strip_msg(m, store, allow_paths) for m in ctx["messages"]],
                }

            if name == "find_files_and_media":
                limit = max(1, min(200, int(args.get("limit", 30))))
                items = store.list_media(
                    kind=args.get("kind"),
                    chat_id=args.get("chat_id"),
                    query=args.get("query"),
                    sort=args.get("sort") or "time",
                    limit=limit,
                    respect_ai_policy=True,
                )
                # Also search extracted_text/OCR matches when query is provided
                q = str(args.get("query") or "").strip()
                if q:
                    seen_keys = {(i["message_id"], i["sha256"]) for i in items}
                    for h in store.search_messages(
                        q,
                        chat_id=args.get("chat_id"),
                        limit=limit,
                        respect_ai_policy=True,
                    ):
                        sha = h.get("media_sha256")
                        if not sha or (h["id"], sha) in seen_keys:
                            continue
                        asset = store.get_media_asset(sha)
                        if not asset:
                            continue
                        if args.get("kind") and asset["kind"] != args.get("kind"):
                            continue
                        seen_keys.add((h["id"], sha))
                        items.append(
                            {
                                "message_id": h["id"],
                                "account_id": h["account_id"],
                                "chat_id": h["chat_id"],
                                "chat_title": h.get("chat_title"),
                                "timestamp": h["timestamp"],
                                "media_name": h.get("media_name") or asset.get("original_name"),
                                "sha256": sha,
                                "kind": asset["kind"],
                                "ext": asset["ext"],
                                "size_bytes": asset["size_bytes"],
                                "rel_path": asset["rel_path"],
                            }
                        )
                out: list[dict[str, Any]] = []
                for it in items:
                    if store.is_chat_blocked_for_ai(it["account_id"], it["chat_id"], policy):
                        continue
                    entry = {
                        "message_id": it["message_id"],
                        "chat_id": it["chat_id"],
                        "chat_title": it.get("chat_title"),
                        "datetime": _fmt_ts(it.get("timestamp")),
                        "kind": it["kind"],
                        "name": it.get("media_name") or it.get("original_name"),
                        "size_bytes": it.get("size_bytes"),
                        "sha256": it["sha256"],
                    }
                    if allow_paths and it.get("rel_path"):
                        entry["local_path"] = str(store.cas.resolve(it["rel_path"]))
                    out.append(entry)
                    if len(out) >= limit:
                        break
                return {"count": len(out), "items": out}

            if name == "get_digest":
                now_dt = datetime.datetime.now()
                if args.get("date"):
                    s_ts = _parse_date(args["date"], end_of_day=False)
                    e_ts = _parse_date(args["date"], end_of_day=True)
                elif args.get("start_date") or args.get("end_date"):
                    s_ts = _parse_date(args.get("start_date"), end_of_day=False) or 0
                    e_ts = _parse_date(args.get("end_date"), end_of_day=True) or int(now_dt.timestamp())
                else:
                    days = max(1, min(31, int(args.get("days", 1))))
                    start_dt = (now_dt - datetime.timedelta(days=days - 1)).replace(
                        hour=0, minute=0, second=0, microsecond=0
                    )
                    s_ts = int(start_dt.timestamp())
                    e_ts = int(now_dt.timestamp())
                return store.get_digest(
                    start_ts=s_ts or 0,
                    end_ts=e_ts or int(now_dt.timestamp()),
                    respect_ai_policy=True,
                    max_messages=max_msgs,
                )

            raise ValueError(f"Unknown tool: {name}")

    def handle_message(self, req: dict[str, Any]) -> dict[str, Any] | None:
        method = req.get("method")
        msg_id = req.get("id")
        params = req.get("params") or {}

        # Notifications do not receive a response.
        if msg_id is None:
            return None

        try:
            if method == "initialize":
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "capabilities": {"tools": {}, "resources": {}},
                        "serverInfo": SERVER_INFO,
                    },
                }
            if method == "ping":
                return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
            if method == "tools/list":
                return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}
            if method == "tools/call":
                tname = str(params.get("name") or "")
                targs = params.get("arguments") or {}
                try:
                    data = self._call_tool(tname, targs)
                    return {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "result": {
                            "content": [
                                {"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}
                            ],
                            "isError": False,
                        },
                    }
                except Exception as exc:
                    return {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "result": {
                            "content": [{"type": "text", "text": f"Error: {exc}"}],
                            "isError": True,
                        },
                    }
            if method == "resources/list":
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "resources": [
                            {
                                "uri": "liwechat://stats",
                                "name": "Vault Statistics",
                                "description": "Summary statistics for the local liwechat Vault.",
                                "mimeType": "application/json",
                            }
                        ]
                    },
                }
            if method == "resources/read":
                uri = params.get("uri")
                if uri == "liwechat://stats":
                    data = self._call_tool("get_vault_stats", {})
                    return {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "result": {
                            "contents": [
                                {
                                    "uri": uri,
                                    "mimeType": "application/json",
                                    "text": json.dumps(data, ensure_ascii=False, indent=2),
                                }
                            ]
                        },
                    }
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32602, "message": f"Unknown resource URI: {uri}"},
                }
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32603, "message": str(exc)},
            }

    def run_stdio(self) -> None:
        """Serve JSON-RPC 2.0 requests line-by-line over stdin/stdout."""
        for line in sys.stdin:
            raw = line.strip()
            if not raw:
                continue
            try:
                req = json.loads(raw)
            except ValueError as exc:
                err_resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
                sys.stdout.write(json.dumps(err_resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
                continue
            resp = self.handle_message(req)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()


def build_mcp_client_config(vault_dir: Path | str, repo_root: Path | None = None) -> dict[str, Any]:
    """Generate copy-ready ``mcpServers`` JSON config for Claude Desktop / Cursor / etc."""
    root = Path(repo_root).expanduser().resolve() if repo_root is not None else Path(__file__).resolve().parents[2]
    venv_cli = root / ".venv" / "bin" / "liwechat"
    resolved_vault = str(Path(vault_dir).expanduser().resolve())
    if venv_cli.is_file():
        return {
            "mcpServers": {
                "liwechat": {
                    "command": str(venv_cli),
                    "args": ["mcp", "--vault", resolved_vault],
                }
            }
        }
    return {
        "mcpServers": {
            "liwechat": {
                "command": "uv",
                "args": ["run", "--directory", str(root), "liwechat", "mcp", "--vault", resolved_vault],
            }
        }
    }
