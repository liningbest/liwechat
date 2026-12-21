"""End-to-end API tests for the FastAPI management server and built React SPA."""

from __future__ import annotations

import zipfile
from io import BytesIO
from pathlib import Path

from fastapi.testclient import TestClient

from liwechat.demo import seed_demo_vault
from liwechat.server import create_app

LOCAL_TEST_BACKUP = Path("/Users/lining/Desktop/code/liwechat/test_backup")


def _client(app) -> TestClient:
    return TestClient(app, base_url="http://127.0.0.1")


def test_server_api_full_flow(tmp_path: Path) -> None:
    vault_dir = tmp_path / "api_vault"
    seed_demo_vault(vault_dir, register_local_backup=None)
    client = _client(create_app(vault_dir))

    # Health, stats, analytics, accounts
    assert client.get("/api/health").json()["ok"] is True
    stats = client.get("/api/stats").json()
    assert stats["messages"] == 11
    assert stats["media_assets"] == 4

    analytics = client.get("/api/analytics").json()
    assert len(analytics["media_by_kind"]) >= 2
    assert len(analytics["monthly_activity"]) >= 1

    assert len(client.get("/api/accounts").json()) == 1

    # Conversations + pin/archive patch
    convs = client.get("/api/conversations").json()
    assert len(convs) == 3
    first = convs[0]
    res_patch = client.patch(
        f"/api/conversations/{first['account_id']}/{first['chat_id']}",
        json={"pinned": False},
    )
    assert res_patch.status_code == 200
    assert res_patch.json()["pinned"] == 0

    # Messages + context + soft-delete & restore
    msgs_res = client.get(
        f"/api/conversations/{first['account_id']}/{first['chat_id']}/messages"
    ).json()
    assert msgs_res["total"] >= 2
    target_id = msgs_res["items"][0]["id"]

    ctx = client.get(f"/api/messages/{target_id}/context?window=5").json()
    assert ctx["target_id"] == target_id
    assert len(ctx["messages"]) >= 1

    assert client.patch(f"/api/messages/{target_id}", json={"is_deleted": True}).json()["is_deleted"] is True
    assert client.patch(f"/api/messages/{target_id}", json={"is_deleted": False}).json()["is_deleted"] is False

    # Search (CJK & filename)
    hits = client.get("/api/search", params={"q": "合作合同"}).json()
    assert len(hits) >= 1

    # Media listing + blob download + invalid SHA guard
    media_files = client.get("/api/media", params={"kind": "file", "sort": "size"}).json()
    assert len(media_files) == 2
    sha = media_files[0]["sha256"]
    blob_res = client.get(f"/api/media/{sha}?download=1")
    assert blob_res.status_code == 200
    assert len(blob_res.content) == media_files[0]["size_bytes"]
    assert client.get("/api/media/not-a-valid-sha").status_code == 400

    # Tags CRUD
    t_res = client.post("/api/tags", json={"name": "报销归档", "color": "#0ea5e9"})
    assert t_res.status_code == 200
    assign_res = client.post(
        "/api/tags/assign",
        json={"name": "报销归档", "target_type": "message", "target_id": str(target_id)},
    )
    assert assign_res.status_code == 200
    assert any(t["name"] == "报销归档" for t in client.get("/api/tags").json())
    assert client.post(
        "/api/tags/remove",
        json={"name": "报销归档", "target_type": "message", "target_id": str(target_id)},
    ).json()["ok"] is True

    # Verify endpoint
    ver = client.post("/api/verify").json()
    assert ver["ok"] is True
    assert ver["media_checked"] == 4

    # Official backup scan endpoint (if local test_backup exists)
    if LOCAL_TEST_BACKUP.is_dir():
        scan = client.post(
            "/api/backups/scan", json={"path": str(LOCAL_TEST_BACKUP), "register": True}
        )
        assert scan.status_code == 200
        assert scan.json()["integrity_ok"] is True
        bks = client.get("/api/backups").json()
        assert len(bks["raw_backups"]) == 1

    # Export endpoints
    for fmt in ("html", "html-zip", "csv", "json-zip"):
        exp = client.post(
            "/api/export",
            json={
                "account_id": "demo_acc",
                "chat_id": "99887766@chatroom",
                "format": fmt,
            },
        )
        assert exp.status_code == 200, f"Export {fmt} failed: {exp.text}"
        if fmt == "html":
            assert b"data:image/jpeg;base64," in exp.content
        elif fmt == "csv":
            assert exp.content.startswith(b"\xef\xbb\xbf")
        else:
            with zipfile.ZipFile(BytesIO(exp.content), "r") as zf:
                assert len(zf.namelist()) >= 2

    # Built React SPA served at "/"
    root = client.get("/")
    assert root.status_code == 200
    assert "liwechat" in root.text


def test_api_scan_backup_permission_error_returns_403(tmp_path: Path, monkeypatch) -> None:
    import liwechat.server.app as server_app

    vault_dir = tmp_path / "perm_vault"
    client = _client(create_app(vault_dir))

    def fake_scan(path):
        raise PermissionError("无权读取目录")

    monkeypatch.setattr(server_app, "scan_roam_backups", fake_scan)
    res = client.post("/api/backups/scan", json={"path": "/fake/locked", "register": True})
    assert res.status_code == 403
    assert "无权读取目录" in res.json()["detail"]


def test_api_scan_backup_parent_dir(tmp_path: Path) -> None:
    from liwechat.connectors.official_backup import RMFH_BLOCK_SIZE, RMFH_MAGIC, RMFT_MAGIC

    def _varint(val: int) -> bytes:
        out = bytearray()
        while True:
            b = val & 0x7F
            val >>= 7
            out.append(b | 0x80 if val else b)
            if not val:
                return bytes(out)

    def _pb_b(fn: int, data: bytes) -> bytes:
        return _varint((fn << 3) | 2) + _varint(len(data)) + data

    def _pb_v(fn: int, val: int) -> bytes:
        return _varint(fn << 3) + _varint(val)

    head = bytearray(RMFH_BLOCK_SIZE)
    head[0:4] = RMFH_MAGIC
    tail = bytearray(RMFH_BLOCK_SIZE)
    tail[0:4] = RMFT_MAGIC
    blob = bytes(head) + (b"\x00" * 64) + bytes(tail)

    parent = tmp_path / "Backup"
    for acct in ("a1", "a2"):
        pkg_dir = parent / acct / "h" / "files" / "1"
        conv_dir = pkg_dir / "c"
        (conv_dir / "ChatPackage").mkdir(parents=True)
        (pkg_dir / "pkg_info.dat").write_bytes(
            _pb_v(1, 1) + _pb_b(3, f"WXGBACKUPPACKAGEPREFIX_{acct}".encode("utf-8"))
        )
        (conv_dir / "ChatPackage" / "1600000000000-1700000000000").write_bytes(blob)

    vault_dir = tmp_path / "parent_vault"
    client = _client(create_app(vault_dir))
    res = client.post("/api/backups/scan", json={"path": str(parent), "register": True})
    assert res.status_code == 200
    body = res.json()
    assert body["scanned_count"] == 2
    assert len(body["reports"]) == 2
    assert len(client.get("/api/backups").json()["raw_backups"]) == 2


def test_system_readiness_auto_detects_keys_without_leaking(tmp_path: Path, monkeypatch) -> None:
    import json
    import liwechat.platform.env_check as env_check

    fake_key_hex = "ab" * 32
    keys_file = tmp_path / "keys.json"
    keys_file.write_text(
        json.dumps({"cd" * 16: fake_key_hex, "_image_aes": "0123456789abcdef"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(env_check, "DEFAULT_KEY_CANDIDATES", [keys_file])

    client = _client(create_app(tmp_path / "r_vault"))
    res = client.get("/api/system/readiness")
    assert res.status_code == 200
    data = res.json()
    assert data["keys_ready"] is True
    assert data["db_key_count"] == 1
    assert data["has_image_key"] is True
    assert data["keys_path"] == str(keys_file.resolve())
    # Never expose raw secret key value
    assert fake_key_hex not in res.text


def test_readiness_accepts_master_pw_only_without_leaking(tmp_path: Path, monkeypatch) -> None:
    import json
    import liwechat.platform.env_check as env_check

    mpw = "de" * 32
    keys_file = tmp_path / "keys_master.json"
    keys_file.write_text(json.dumps({"_master_pw": mpw}), encoding="utf-8")
    monkeypatch.setattr(env_check, "DEFAULT_KEY_CANDIDATES", [keys_file])

    client = _client(create_app(tmp_path / "mpw_vault"))
    res = client.get("/api/system/readiness")
    assert res.status_code == 200
    data = res.json()
    assert data["keys_ready"] is True
    assert data["db_key_count"] == 1
    assert mpw not in res.text


def test_sync_auto_uses_default_keys(tmp_path: Path, monkeypatch) -> None:
    import json
    import sqlite3
    from sqlcipher3 import dbapi2 as sqlcipher
    import liwechat.server.app as server_app

    acct_root = tmp_path / "xwechat_files"
    acct = acct_root / "wxid_auto_abcd"
    (acct / "db_storage" / "message").mkdir(parents=True)
    enc_db = acct / "db_storage" / "message" / "message_0.db"
    key_hex = "11223344" * 8
    conn = sqlcipher.connect(str(enc_db))
    conn.execute(f"PRAGMA key = \"x'{key_hex}'\";")
    conn.execute("PRAGMA cipher_page_size = 4096;")
    conn.execute("PRAGMA kdf_iter = 256000;")
    conn.execute("PRAGMA cipher_hmac_algorithm = HMAC_SHA512;")
    conn.execute("PRAGMA cipher_kdf_algorithm = PBKDF2_HMAC_SHA512;")
    conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
    conn.commit()
    conn.close()

    salt = enc_db.read_bytes()[:16].hex()
    keys_file = tmp_path / "keys.json"
    keys_file.write_text(json.dumps({salt: key_hex}), encoding="utf-8")
    monkeypatch.setattr(server_app, "find_default_keys_file", lambda: keys_file)

    client = _client(create_app(tmp_path / "auto_vault"))
    res = client.post("/api/backups/sync", json={"source": str(acct_root)})
    assert res.status_code == 200, res.text
    assert res.json()["account_id"] == "wxid_auto_abcd"


def test_desktop_module_and_app_bundle() -> None:
    import os
    from liwechat.desktop import _pick_free_port

    port = _pick_free_port(0)
    assert isinstance(port, int) and port > 0

    app_dir = Path("/Users/lining/Desktop/code/liwechat/LiWeChat.app")
    if app_dir.exists():
        import subprocess

        plist = app_dir / "Contents" / "Info.plist"
        exe = app_dir / "Contents" / "MacOS" / "LiWeChat"
        assert plist.is_file()
        assert exe.is_file()
        assert os.access(exe, os.X_OK)
        chk = subprocess.run([str(exe), "--check"], capture_output=True, text=True, timeout=15, check=False)
        assert chk.returncode == 0, chk.stderr
        assert "OK" in chk.stdout


def test_ios_backup_api_endpoints(tmp_path: Path) -> None:
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from test_ios_backup import _build_synthetic_ios_backup

    root = tmp_path / "ios_root"
    bdir = _build_synthetic_ios_backup(root, is_encrypted=False)

    client = _client(create_app(tmp_path / "ios_vault"))
    # readiness includes sip_enabled key
    ready = client.get("/api/system/readiness").json()
    assert "sip_enabled" in ready

    disc = client.get("/api/system/ios-backups", params={"root": str(root)})
    assert disc.status_code == 200
    assert len(disc.json()["backups"]) == 1

    imp = client.post("/api/backups/import-ios", json={"path": str(bdir)})
    assert imp.status_code == 200, imp.text
    assert imp.json()["new_messages"] == 5
    assert imp.json()["new_media"] == 3


def test_ai_policy_mcp_config_index_and_digest_api(tmp_path: Path) -> None:
    vault_dir = tmp_path / "ai_vault"
    seed_demo_vault(vault_dir, register_local_backup=None)
    client = _client(create_app(vault_dir))

    pol = client.put(
        "/api/ai/policy",
        json={"blocked_chats": ["demo_acc:wxid_lisi"], "max_messages_per_call": 40, "allow_media_paths": False},
    )
    assert pol.status_code == 200
    assert pol.json()["blocked_chats"] == ["demo_acc:wxid_lisi"]
    assert pol.json()["max_messages_per_call"] == 40
    assert pol.json()["allow_media_paths"] is False

    cfg = client.get("/api/ai/mcp-config")
    assert cfg.status_code == 200
    assert "liwechat" in cfg.json()["mcpServers"]

    idx = client.post("/api/index-content", json={"index_images": False, "index_files": True, "limit": 20})
    assert idx.status_code == 200
    assert idx.json()["files_processed"] == 2

    dig = client.get("/api/digest", params={"days": 30, "respect_ai_policy": True})
    assert dig.status_code == 200
    assert all(c["chat_id"] != "wxid_lisi" for c in dig.json()["conversations"])


def test_vault_cross_thread_and_concurrent_ai_requests(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from liwechat.vault import VaultStore

    vault_dir = tmp_path / "thread_vault"
    seed_demo_vault(vault_dir, register_local_backup=None)

    # Opening VaultStore on the main thread and querying/closing on another thread
    # must not raise sqlite3.ProgrammingError (mirrors FastAPI's anyio threadpool).
    store = VaultStore(vault_dir)
    with ThreadPoolExecutor(max_workers=1) as pool:
        stats = pool.submit(lambda: store.get_stats().to_dict()).result()
        pool.submit(store.close).result()
    assert stats["messages"] == 11

    # Concurrent requests mirroring AgentView mount.
    client = _client(create_app(vault_dir))
    endpoints = [
        "/api/ai/policy",
        "/api/ai/mcp-config",
        "/api/conversations",
        "/api/accounts",
    ] * 4
    with ThreadPoolExecutor(max_workers=8) as pool:
        responses = list(pool.map(client.get, endpoints))

    assert all(r.status_code == 200 for r in responses)
    mcp_resp = next(r for r, ep in zip(responses, endpoints) if ep == "/api/ai/mcp-config")
    assert "liwechat" in mcp_resp.json()["mcpServers"]


def test_integrations_api_isolated_home(tmp_path: Path, monkeypatch) -> None:
    fake_home = tmp_path / "fake_home"
    (fake_home / ".agents").mkdir(parents=True)
    (fake_home / ".cursor").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")

    vault_dir = tmp_path / "int_vault"
    seed_demo_vault(vault_dir, register_local_backup=None)
    client = _client(create_app(vault_dir))

    st = client.get("/api/integrations/status")
    assert st.status_code == 200
    body = st.json()
    assert body["cli"]["installed"] is False
    assert any(c["id"] == "cursor" and c["detected"] is True for c in body["mcp_clients"])

    rec = client.post("/api/integrations/install-recommended")
    assert rec.status_code == 200, rec.text
    assert rec.json()["cli"]["installed"] is True
    assert (fake_home / ".local" / "bin" / "liwechat").is_symlink()
    assert (fake_home / ".agents" / "skills" / "liwechat" / "SKILL.md").is_symlink()

    cli_t = client.post("/api/integrations/cli/test")
    assert cli_t.status_code == 200
    assert cli_t.json()["ok"] is True

    mcp_in = client.post("/api/integrations/mcp/install", json={"client_id": "cursor"})
    assert mcp_in.status_code == 200
    assert mcp_in.json()["installed"] is True

    mcp_t = client.post("/api/integrations/mcp/test")
    assert mcp_t.status_code == 200
    assert mcp_t.json()["ok"] is True
    assert mcp_t.json()["tool_count"] == 7

    mcp_out = client.post("/api/integrations/mcp/uninstall", json={"client_id": "cursor"})
    assert mcp_out.status_code == 200
    assert mcp_out.json()["installed"] is False

    bad_ext = client.post("/api/integrations/extensions/install", json={"extra": "bogus"})
    assert bad_ext.status_code == 400


def test_server_trusted_host_and_access_token(tmp_path: Path) -> None:
    vault_dir = tmp_path / "sec_vault"
    seed_demo_vault(vault_dir, register_local_backup=None)
    token = "test-secret-token-123"
    app = create_app(vault_dir, access_token=token)
    client = _client(app)

    # DNS rebinding protection: reject untrusted Host headers (including testserver)
    evil = client.get("/api/health", headers={"Host": "evil.example.com"})
    assert evil.status_code == 400
    assert client.get("/api/health", headers={"Host": "testserver"}).status_code == 400

    # Loopback Host allowed
    assert client.get("/api/health", headers={"Host": "127.0.0.1:8765"}).status_code == 200
    assert client.get("/api/health", headers={"Host": "localhost:8765"}).status_code == 200

    # /api/health is exempt; other /api/* require token
    assert client.get("/api/stats").status_code == 401
    assert client.get("/api/stats", headers={"X-LiWeChat-Token": "wrong"}).status_code == 401

    # Header token works
    ok_hdr = client.get("/api/stats", headers={"X-LiWeChat-Token": token})
    assert ok_hdr.status_code == 200
    assert ok_hdr.json()["messages"] == 11

    # Cookie flow via GET /?token=... authenticates subsequent API & media requests
    cookie_client = _client(app)
    root_res = cookie_client.get(f"/?token={token}")
    assert root_res.status_code == 200
    assert "liwechat_token" in root_res.cookies
    assert cookie_client.get("/api/stats").status_code == 200
    media_list = cookie_client.get("/api/media").json()
    assert len(media_list) >= 1
    sha = media_list[0]["sha256"]
    assert cookie_client.get(f"/api/media/{sha}").status_code == 200


def test_single_conversation_lookup_and_pagination_past_200(tmp_path: Path) -> None:
    from liwechat.vault import VaultStore

    vault_dir = tmp_path / "many_convs_vault"
    with VaultStore(vault_dir) as store:
        store.upsert_account("acc1", "wechat_v4")
        store.conn.executemany(
            """
            INSERT INTO conversations(account_id, chat_id, title, is_group, msg_count, media_count, first_ts, last_ts, last_preview)
            VALUES (?, ?, ?, 0, 1, 0, ?, ?, 'msg')
            """,
            [("acc1", f"wxid_{i:04d}", f"联系人{i:04d}", 1700000000 + i, 1700000000 + i) for i in range(260)],
        )
        store.conn.commit()

    client = _client(create_app(vault_dir))
    page1 = client.get("/api/conversations", params={"limit": 200, "offset": 0}).json()
    page2 = client.get("/api/conversations", params={"limit": 200, "offset": 200}).json()
    assert len(page1) == 200
    assert len(page2) == 60

    # Oldest conversation (past #200) is directly reachable via GET /api/conversations/{account_id}/{chat_id}
    old_conv = client.get("/api/conversations/acc1/wxid_0000")
    assert old_conv.status_code == 200
    assert old_conv.json()["title"] == "联系人0000"

    assert client.get("/api/conversations/acc1/does_not_exist").status_code == 404


def test_analytics_cache_is_group_filter_and_media_size_fast_path(tmp_path: Path) -> None:
    vault_dir = tmp_path / "perf_vault"
    seed_demo_vault(vault_dir, register_local_backup=None)
    client = _client(create_app(vault_dir))

    # is_group server-side filter
    groups = client.get("/api/conversations", params={"is_group": True}).json()
    privates = client.get("/api/conversations", params={"is_group": False}).json()
    assert len(groups) >= 1 and all(c["is_group"] == 1 for c in groups)
    assert len(privates) >= 1 and all(c["is_group"] == 0 for c in privates)

    # First analytics call computes & caches; second returns cached=True; refresh=true recomputes
    a1 = client.get("/api/analytics").json()
    assert a1["cached"] is False
    assert len(a1["largest_media"]) >= 2
    assert a1["largest_media"][0]["size_bytes"] >= a1["largest_media"][1]["size_bytes"]
    assert len(a1["top_conversations_by_media"]) >= 1

    a2 = client.get("/api/analytics").json()
    assert a2["cached"] is True

    a3 = client.get("/api/analytics", params={"refresh": True}).json()
    assert a3["cached"] is False

    # list_media(sort="size") fast path returns largest asset first
    media_sz = client.get("/api/media", params={"sort": "size"}).json()
    assert len(media_sz) >= 2
    sizes = [m["size_bytes"] for m in media_sz]
    assert sizes == sorted(sizes, reverse=True)

    # ZSTD dict endpoint includes fast has_corrupted flag
    zst = client.get("/api/system/ios-zstd-dict").json()
    assert zst["has_corrupted"] is False
    assert zst["corrupted_count"] == 0
