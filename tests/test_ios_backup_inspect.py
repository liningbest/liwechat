"""Tests for the user-friendly iPhone backup path inspection (picked folder → plain-words diagnosis)."""

from __future__ import annotations

import plistlib
import shutil
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient
from test_ios_backup import _build_synthetic_ios_backup

from liwechat.connectors.ios_backup import IosWeChatImporter, inspect_ios_backup_path
from liwechat.server import create_app
from liwechat.vault import VaultStore


def test_inspect_ok_and_import_state(tmp_path: Path) -> None:
    bdir = _build_synthetic_ios_backup(tmp_path / "Backup")
    with VaultStore(tmp_path / "vault") as store:
        res = inspect_ios_backup_path(bdir, store)
        assert res["status"] == "ok", res
        assert res["resolved_path"] == str(bdir.resolve())
        assert res["backup"]["device_name"] == "Test iPhone"
        assert res["location"] == "internal"
        assert res["same_volume_as_vault"] is True
        assert [a["imported"] for a in res["imported_accounts"]] == [False]
        integ = res["integrity"]
        assert integ["full_check"] is False and integ["sample_limit"] == 400
        assert integ["db_files"] >= 2 and integ["db_missing"] == 0
        # The sample covers non-database files only (images, attachments ...).
        assert 0 < integ["sampled_files"] <= 400 and integ["sampled_missing"] == 0

        IosWeChatImporter(bdir, store).sync()
        after = inspect_ios_backup_path(bdir, store)
        acc = after["imported_accounts"][0]
        assert acc["imported"] is True and acc["message_count"] > 0
        assert acc["latest_message_ts"] and acc["last_import_ts"]


def test_inspect_resolves_common_picking_mistakes(tmp_path: Path) -> None:
    bdir = _build_synthetic_ios_backup(tmp_path / "Backup")
    resolved = str(bdir.resolve())

    # Parent folder holding exactly one backup.
    parent = inspect_ios_backup_path(tmp_path / "Backup")
    assert parent["status"] == "ok" and parent["resolved_path"] == resolved
    assert any("上层文件夹" in n for n in parent["notes"])

    # A hashed sub-folder inside the backup.
    sub = next(p for p in bdir.iterdir() if p.is_dir())
    inner = inspect_ios_backup_path(sub)
    assert inner["resolved_path"] == resolved
    assert any("子文件夹" in n for n in inner["notes"])

    # Manifest.db itself.
    assert inspect_ios_backup_path(bdir / "Manifest.db")["resolved_path"] == resolved

    # Two backups below the chosen folder -> ask which one.
    shutil.copytree(bdir, tmp_path / "Backup" / "00008110-other")
    multi = inspect_ios_backup_path(tmp_path / "Backup")
    assert multi["status"] == "choose" and len(multi["candidates"]) == 2


def test_inspect_explains_errors(tmp_path: Path) -> None:
    assert inspect_ios_backup_path("")["code"] == "empty"
    assert inspect_ios_backup_path(tmp_path / "nope")["code"] == "not_found"
    missing_drive = inspect_ios_backup_path("/Volumes/LiWeChatNoSuchDrive123/iPhoneBackup/x")
    assert missing_drive["code"] == "drive_missing"
    assert "LiWeChatNoSuchDrive123" in missing_drive["message"]

    (tmp_path / "empty").mkdir()
    assert inspect_ios_backup_path(tmp_path / "empty")["code"] == "not_backup"
    (tmp_path / "f.txt").write_text("x")
    assert inspect_ios_backup_path(tmp_path / "f.txt")["code"] == "not_dir"

    enc = _build_synthetic_ios_backup(tmp_path / "enc", is_encrypted=True)
    res = inspect_ios_backup_path(enc)
    assert res["code"] == "encrypted" and "加密本地备份" in res["hint"]

    nowx = _build_synthetic_ios_backup(tmp_path / "nowx")
    conn = sqlite3.connect(str(nowx / "Manifest.db"))
    conn.execute("DELETE FROM Files")
    conn.commit()
    conn.close()
    assert inspect_ios_backup_path(nowx)["code"] == "no_wechat"


def test_inspect_detects_partly_copied_backup(tmp_path: Path) -> None:
    bdir = _build_synthetic_ios_backup(tmp_path / "Backup")
    conn = sqlite3.connect(str(bdir / "Manifest.db"))
    fid = conn.execute("SELECT fileID FROM Files WHERE relativePath LIKE '%message_1.sqlite'").fetchone()[0]
    conn.close()
    (bdir / fid[:2] / fid).unlink()
    res = inspect_ios_backup_path(bdir)
    assert res["code"] == "incomplete" and res["status"] == "error"
    assert "没拷完" in res["hint"]


def test_inspect_warns_on_unfinished_snapshot_and_api(tmp_path: Path) -> None:
    bdir = _build_synthetic_ios_backup(tmp_path / "Backup")
    with open(bdir / "Status.plist", "wb") as fh:
        plistlib.dump({"SnapshotState": "uploading"}, fh)
    res = inspect_ios_backup_path(bdir)
    assert res["status"] == "warning" and any("没有正常完成" in n for n in res["notes"])

    client = TestClient(create_app(tmp_path / "vault"), base_url="http://127.0.0.1")
    api_res = client.post("/api/system/ios-backup-inspect", json={"path": str(tmp_path / "Backup")}).json()
    assert api_res["resolved_path"] == str(bdir.resolve())
    assert api_res["status"] == "warning"


def test_import_job_explains_corrupt_backup_database(tmp_path: Path) -> None:
    import time

    bdir = _build_synthetic_ios_backup(tmp_path / "Backup")
    conn = sqlite3.connect(str(bdir / "Manifest.db"))
    fid = conn.execute("SELECT fileID FROM Files WHERE relativePath LIKE '%message_1.sqlite'").fetchone()[0]
    conn.close()
    (bdir / fid[:2] / fid).write_bytes(b"this is not a database" * 64)

    client = TestClient(create_app(tmp_path / "vault"), base_url="http://127.0.0.1")
    job = client.post("/api/backups/import-ios-async", json={"path": str(bdir)}).json()
    deadline = time.time() + 20
    finished = None
    while time.time() < deadline and finished is None:
        state = client.get("/api/jobs").json()
        finished = next((j for j in state.get("recent", []) if j["id"] == job["id"]), None)
        time.sleep(0.05)
    assert finished is not None and finished["status"] == "error"
    assert "数据库文件已损坏或不完整" in finished["error"] and "重新备份" in finished["error"]


def test_backup_checks_never_scan_the_whole_manifest(tmp_path: Path, monkeypatch) -> None:
    """Real Manifest.db files reach several GB; on an external hard disk a full scan takes minutes.

    Rebuild the synthetic Manifest.db with the indexes a real iOS backup has and check that every
    query the inspection runs is answered from an index (no table scan, no temp sort, never the
    near-useless flags index that the planner otherwise picks).
    """
    from liwechat.connectors import ios_backup as ib

    bdir = _build_synthetic_ios_backup(tmp_path / "Backup")
    conn = sqlite3.connect(str(bdir / "Manifest.db"))
    conn.executescript(
        """
        ALTER TABLE Files ADD COLUMN file BLOB;
        CREATE INDEX FilesRelativePathIdx ON Files(relativePath);
        CREATE INDEX FilesFlagsIdx ON Files(flags);
        CREATE INDEX FilesDomainsRelativePathIdx ON Files(domain, relativePath);
        """
    )
    conn.commit()
    conn.close()

    seen: list[str] = []
    real_connect = sqlite3.connect

    def recording_connect(*args, **kwargs):
        c = real_connect(*args, **kwargs)
        c.set_trace_callback(seen.append)
        return c

    monkeypatch.setattr(ib.sqlite3, "connect", recording_connect)
    ib._inspect_single_ios_backup(bdir)
    ib._check_wechat_blobs(bdir)
    monkeypatch.setattr(ib.sqlite3, "connect", real_connect)

    queries = [q for q in seen if q.lstrip().upper().startswith("SELECT") and "FROM Files" in q]
    assert len(queries) >= 4
    check = real_connect(str(bdir / "Manifest.db"))
    try:
        for q in set(queries):
            plan = " | ".join(str(r[-1]) for r in check.execute("EXPLAIN QUERY PLAN " + q))
            assert "SCAN" not in plan and "TEMP B-TREE" not in plan and "FilesFlagsIdx" not in plan, (q, plan)
    finally:
        check.close()


def test_backup_checks_are_cached_until_the_backup_changes(tmp_path: Path, monkeypatch) -> None:
    from liwechat.connectors import ios_backup as ib

    bdir = _build_synthetic_ios_backup(tmp_path / "Backup")
    calls = {"info": 0, "blobs": 0}
    real_info, real_blobs = ib._inspect_single_ios_backup_uncached, ib._check_wechat_blobs_uncached

    def count_info(d):
        calls["info"] += 1
        return real_info(d)

    def count_blobs(d, sample=ib.IOS_BLOB_SAMPLE_SIZE):
        calls["blobs"] += 1
        return real_blobs(d, sample)

    monkeypatch.setattr(ib, "_inspect_single_ios_backup_uncached", count_info)
    monkeypatch.setattr(ib, "_check_wechat_blobs_uncached", count_blobs)

    first = inspect_ios_backup_path(bdir)
    again = inspect_ios_backup_path(bdir)
    assert first["status"] == again["status"] == "ok"
    assert first["integrity"] == again["integrity"]
    assert calls == {"info": 1, "blobs": 1}  # the second check never touched Manifest.db

    # Cached objects are copies: callers cannot corrupt the cache.
    ib._inspect_single_ios_backup(bdir).account_hashes.clear()
    assert ib._inspect_single_ios_backup(bdir).account_hashes

    # A new backup rewrites Manifest.db -> read again.
    conn = sqlite3.connect(str(bdir / "Manifest.db"))
    conn.execute("CREATE TABLE touched (x)")
    conn.commit()
    conn.close()
    inspect_ios_backup_path(bdir)
    assert calls == {"info": 2, "blobs": 2}
