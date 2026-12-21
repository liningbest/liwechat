"""Tests for read-only MCP server, AI privacy policy, and iPhone+Mac account merging."""

from __future__ import annotations

import json
import time
from pathlib import Path

from liwechat.mcp_server import McpServer, build_mcp_client_config
from liwechat.vault import ContactInput, MessageInput, VaultStore


def _call(srv: McpServer, name: str, arguments: dict | None = None) -> tuple[bool, object]:
    resp = srv.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        }
    )
    assert resp is not None
    result = resp["result"]
    is_err = bool(result.get("isError"))
    text = result["content"][0]["text"]
    return is_err, (text if is_err else json.loads(text))


def test_mcp_server_and_privacy_policy(tmp_path: Path) -> None:
    vault_dir = tmp_path / "mcp_vault"
    now = int(time.time())
    with VaultStore(vault_dir) as store:
        store.upsert_account("acc1", "wechat_v4")
        store.upsert_contacts(
            "acc1",
            [
                ContactInput(username="wxid_work", nickname="工作同事"),
                ContactInput(username="wxid_secret", nickname="私密好友"),
            ],
        )
        pdf_sha, _ = store.store_media_bytes(
            b"%PDF-1.4 work", kind="file", ext="pdf", original_name="工作报价.pdf"
        )
        sec_sha, _ = store.store_media_bytes(
            b"%PDF-1.4 secret", kind="file", ext="pdf", original_name="绝密密码.pdf"
        )
        store.ingest_messages(
            "acc1",
            "wxid_work",
            [
                MessageInput(timestamp=now - 60, msg_type="text", server_id="10", text_content="明天同步项目进度"),
                MessageInput(timestamp=now - 30, msg_type="file", server_id="11", media_sha256=pdf_sha, media_name="工作报价.pdf"),
            ],
        )
        store.ingest_messages(
            "acc1",
            "wxid_secret",
            [
                MessageInput(timestamp=now - 20, msg_type="text", server_id="20", text_content="绝密银行卡号信息"),
                MessageInput(timestamp=now - 10, msg_type="file", server_id="21", media_sha256=sec_sha, media_name="绝密密码.pdf"),
            ],
        )
        store.set_ai_policy({"blocked_chats": ["acc1:wxid_secret"], "max_messages_per_call": 50})

    srv = McpServer(vault_dir)
    # Protocol basics
    init = srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert init["result"]["serverInfo"]["name"] == "liwechat"
    assert srv.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None

    tools = srv.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
    tool_names = {t["name"] for t in tools}
    assert tool_names == {
        "get_vault_stats",
        "list_conversations",
        "search_messages",
        "get_messages",
        "get_message_context",
        "find_files_and_media",
        "get_digest",
    }

    # Resource read
    res_list = srv.handle_message({"jsonrpc": "2.0", "id": 3, "method": "resources/list"})["result"]["resources"]
    assert res_list[0]["uri"] == "liwechat://stats"
    res_read = srv.handle_message(
        {"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": "liwechat://stats"}}
    )["result"]["contents"][0]["text"]
    assert json.loads(res_read)["messages"] == 4

    # Privacy blacklist blocks wxid_secret everywhere
    err, convs = _call(srv, "list_conversations")
    assert not err
    assert [c["chat_id"] for c in convs] == ["wxid_work"]

    err, s_secret = _call(srv, "search_messages", {"query": "绝密"})
    assert not err and s_secret["count"] == 0

    err, s_work = _call(srv, "search_messages", {"query": "项目进度"})
    assert not err and s_work["count"] == 1
    work_msg_id = s_work["results"][0]["id"]

    err, blocked_read = _call(srv, "get_messages", {"chat_id": "wxid_secret"})
    assert err and "blocked" in blocked_read.lower()

    err, ok_read = _call(srv, "get_messages", {"chat_title": "工作同事"})
    assert not err and ok_read["returned"] == 2

    err, ctx = _call(srv, "get_message_context", {"message_id": work_msg_id, "window": 5})
    assert not err and ctx["target_id"] == work_msg_id

    err, media = _call(srv, "find_files_and_media", {"kind": "file"})
    assert not err
    assert [m["name"] for m in media["items"]] == ["工作报价.pdf"]

    err, digest = _call(srv, "get_digest", {"days": 1})
    assert not err
    assert digest["total_messages"] == 2
    assert digest["active_conversations"] == 1

    cfg = build_mcp_client_config(vault_dir)
    assert "liwechat" in cfg["mcpServers"]


def test_merge_iphone_and_mac_accounts(tmp_path: Path) -> None:
    vault_dir = tmp_path / "merge_vault"
    with VaultStore(vault_dir) as store:
        store.upsert_account("ios_aaa", "wechat_ios")
        store.upsert_account("wxid_mac", "wechat_v4")
        store.upsert_contacts("ios_aaa", [ContactInput(username="wxid_f", nickname="好友昵称")])
        store.upsert_contacts("wxid_mac", [ContactInput(username="wxid_f", remark="好友备注")])

        # Shared server_id "9001" should deduplicate; "9002" (only on iPhone) should move over.
        store.ingest_messages(
            "ios_aaa",
            "wxid_f",
            [
                MessageInput(timestamp=1700000001, msg_type="text", server_id="9001", text_content="重叠消息"),
                MessageInput(timestamp=1700000002, msg_type="text", server_id="9002", text_content="只在手机上有的老消息"),
            ],
        )
        store.ingest_messages(
            "wxid_mac",
            "wxid_f",
            [
                MessageInput(timestamp=1700000001, msg_type="text", server_id="9001", text_content="重叠消息"),
                MessageInput(timestamp=1700000003, msg_type="text", server_id="9003", text_content="只在电脑上的新消息"),
            ],
        )
        store.assign_tag("重要", "conversation", "ios_aaa:wxid_f")
        store.set_ai_policy({"blocked_chats": ["ios_aaa:wxid_f"]})

        res = store.merge_accounts("ios_aaa", "wxid_mac")
        assert res["moved_messages"] == 1
        assert res["deduplicated_messages"] == 1
        assert res["merged_contacts"] == 1

        assert [a["account_id"] for a in store.list_accounts()] == ["wxid_mac"]
        rows, total = store.list_messages("wxid_mac", "wxid_f")
        assert total == 3
        assert len(store.search_messages("只在手机上有")) == 1
        conv = store.get_conversation("wxid_mac", "wxid_f")
        assert conv["title"] == "好友备注"
        assert any(t["name"] == "重要" for t in conv["tags"])
        assert "wxid_mac:wxid_f" in store.get_ai_policy()["blocked_chats"]


def test_merge_accounts_preserves_message_tags_moved_and_deduped(tmp_path: Path) -> None:
    vault_dir = tmp_path / "merge_msg_tags"
    with VaultStore(vault_dir) as store:
        store.upsert_account("ios_src", "wechat_ios")
        store.upsert_account("mac_dst", "wechat_v4")
        store.ingest_messages(
            "ios_src",
            "wxid_c",
            [
                MessageInput(timestamp=1700000001, msg_type="text", server_id="s1", text_content="重叠"),
                MessageInput(timestamp=1700000002, msg_type="text", server_id="s2", text_content="仅手机"),
            ],
        )
        store.ingest_messages(
            "mac_dst",
            "wxid_c",
            [
                MessageInput(timestamp=1700000001, msg_type="text", server_id="s1", text_content="重叠"),
            ],
        )
        src_rows, _ = store.list_messages("ios_src", "wxid_c")
        id_overlap = next(r["id"] for r in src_rows if r["server_id"] == "s1")
        id_moved = next(r["id"] for r in src_rows if r["server_id"] == "s2")
        store.assign_tag("重叠标签", "message", str(id_overlap))
        store.assign_tag("迁入标签", "message", str(id_moved))

        store.merge_accounts("ios_src", "mac_dst")

        dst_rows, total = store.list_messages("mac_dst", "wxid_c")
        assert total == 2
        by_sid = {r["server_id"]: r for r in dst_rows}
        assert [t["name"] for t in by_sid["s1"]["tags"]] == ["重叠标签"]
        assert [t["name"] for t in by_sid["s2"]["tags"]] == ["迁入标签"]

        # Zero orphan message tags pointing to deleted source message IDs
        orphans = store.conn.execute(
            """
            SELECT COUNT(*) FROM item_tags it
             WHERE it.target_type = 'message'
               AND NOT EXISTS (SELECT 1 FROM messages m WHERE CAST(m.id AS TEXT) = it.target_id)
            """
        ).fetchone()[0]
        assert orphans == 0


def test_ai_blacklist_applied_before_sql_limit_and_over_500_chats(tmp_path: Path) -> None:
    vault_dir = tmp_path / "policy_limit_vault"
    with VaultStore(vault_dir) as store:
        store.upsert_account("acc1", "wechat_v4")
        # 2 old allowed matches + 10 newer blocked matches
        store.ingest_messages(
            "acc1",
            "wxid_allowed",
            [
                MessageInput(timestamp=1700000001, msg_type="text", server_id="a1", text_content="预算审批 老消息1"),
                MessageInput(timestamp=1700000002, msg_type="text", server_id="a2", text_content="预算审批 老消息2"),
            ],
        )
        store.ingest_messages(
            "acc1",
            "wxid_blocked",
            [
                MessageInput(
                    timestamp=1700001000 + i,
                    msg_type="text",
                    server_id=f"b{i}",
                    text_content=f"预算审批 屏蔽消息{i}",
                )
                for i in range(10)
            ],
        )
        store.set_ai_policy({"blocked_chats": ["acc1:wxid_blocked"], "max_messages_per_call": 50})

        # Create 510 more conversations with newer timestamps so wxid_allowed falls past limit=500
        store.conn.executemany(
            """
            INSERT INTO conversations(account_id, chat_id, title, is_group, msg_count, media_count, first_ts, last_ts, last_preview)
            VALUES (?, ?, ?, 0, 1, 0, ?, ?, 'hi')
            """,
            [("acc1", f"wxid_filler_{i:04d}", f"填充{i}", 1700005000 + i, 1700005000 + i) for i in range(510)],
        )
        store.conn.commit()

        # SQL-level filtering must still return both allowed messages with limit=2
        hits = store.search_messages("预算审批", limit=2, respect_ai_policy=True)
        assert len(hits) == 2
        assert all(h["chat_id"] == "wxid_allowed" for h in hits)

    srv = McpServer(vault_dir)
    err, res = _call(srv, "search_messages", {"query": "预算审批", "limit": 2})
    assert not err
    assert res["count"] == 2
    assert all(r["chat_id"] == "wxid_allowed" for r in res["results"])

    # MCP get_messages must find wxid_allowed even when > 500 conversations exist
    err2, gm = _call(srv, "get_messages", {"chat_id": "wxid_allowed", "limit": 10})
    assert not err2
    assert gm["returned"] == 2
