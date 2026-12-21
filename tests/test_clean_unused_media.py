"""Tests for the unused-media cleanup (preview + delete, API job, CLI)."""

from __future__ import annotations

import os
import time
from pathlib import Path

from fastapi.testclient import TestClient
from typer.testing import CliRunner

from liwechat.cli import app as cli_app
from liwechat.server import create_app
from liwechat.vault import ContactInput, MessageInput, VaultStore

OLD = time.time() - 2 * 86400


def _age(path: Path) -> Path:
    os.utime(path, (OLD, OLD))
    return path


def _build_vault(vdir: Path) -> dict[str, object]:
    with VaultStore(vdir) as store:
        used_msg, _ = store.store_media_bytes(b"used by a message", kind="image", ext="jpg")
        avatar_acc, _ = store.store_media_bytes(b"account avatar", kind="avatar", ext="png")
        avatar_contact, _ = store.store_media_bytes(b"contact avatar", kind="avatar", ext="png")
        unused, _ = store.store_media_bytes(b"orphan thumbnail bytes", kind="file", ext="pic_thum")
        store.upsert_account("acc", "wechat_ios", avatar_sha256=avatar_acc)
        store.upsert_contacts("acc", [ContactInput(username="wxid_a", nickname="A", avatar_sha256=avatar_contact)])
        store.ingest_messages(
            "acc",
            "wxid_a",
            [
                MessageInput(
                    timestamp=1700000000,
                    msg_type="image",
                    sender_id="wxid_a",
                    server_id="1",
                    media_sha256=used_msg,
                    media_status="stored",
                )
            ],
        )
        media = store.cas.media_dir
        cache = vdir / "cache"
        def served(sha: str) -> Path:
            rel = store.conn.execute("SELECT rel_path FROM media_assets WHERE sha256 = ?", (sha,)).fetchone()[0]
            return store.cas.resolve(rel)

        files = {
            "used": served(used_msg),
            "unused": served(unused),
            # duplicate of a used asset stored under another extension -> not served
            "stray": media / used_msg[:2] / f"{used_msg}.bin",
            "tmp_old": media / used_msg[:2] / ".tmp-old",
            "tmp_new": media / used_msg[:2] / ".tmp-new",
            "unknown": media / used_msg[:2] / "notes.txt",
            "cache_used": cache / used_msg[:2] / f"{used_msg}.jpg",
            "cache_unused": cache / unused[:2] / f"{unused}.jpg",
            "cache_gone": cache / "ab" / f"{'ab' * 32}.wav",
        }
        for key in ("stray", "tmp_old", "unknown"):
            files[key].write_bytes(b"x" * 10)
            _age(files[key])
        files["tmp_new"].write_bytes(b"x" * 10)
        for key in ("cache_used", "cache_unused", "cache_gone"):
            files[key].parent.mkdir(parents=True, exist_ok=True)
            files[key].write_bytes(b"c" * 7)
    return {
        "files": files,
        "used_msg": used_msg,
        "avatar_acc": avatar_acc,
        "avatar_contact": avatar_contact,
        "unused": unused,
    }


def test_scan_and_clean_unused_media(tmp_path: Path) -> None:
    vdir = tmp_path / "vault"
    info = _build_vault(vdir)
    files: dict[str, Path] = info["files"]  # type: ignore[assignment]

    with VaultStore(vdir) as store:
        pre = store.scan_unused_media()
        assert pre["unused_assets"] == 1
        assert pre["unused_asset_bytes"] == len(b"orphan thumbnail bytes")
        assert pre["unused_by_ext"][0]["ext"] == "pic_thum"
        assert (pre["tmp_files"], pre["stray_files"], pre["cache_files"]) == (1, 1, 1)
        assert pre["total_files"] == 4
        # Preview is read-only.
        assert all(p.exists() for p in files.values())

        res = store.clean_unused_media()
        assert res["deleted_assets"] == 1
        assert (res["deleted_tmp_files"], res["deleted_stray_files"], res["deleted_cache_files"]) == (1, 1, 1)
        assert res["errors"] == []

        for key in ("unused", "stray", "tmp_old", "cache_unused", "cache_gone"):
            assert not files[key].exists(), key
        for key in ("used", "tmp_new", "unknown", "cache_used"):
            assert files[key].exists(), key

        shas = {r[0] for r in store.conn.execute("SELECT sha256 FROM media_assets")}
        assert shas == {info["used_msg"], info["avatar_acc"], info["avatar_contact"]}
        for sha in shas:
            rel = store.conn.execute("SELECT rel_path FROM media_assets WHERE sha256 = ?", (sha,)).fetchone()[0]
            assert store.cas.resolve(rel).is_file()
        rows, _ = store.list_messages("acc", "wxid_a")
        assert rows[0]["media_sha256"] == info["used_msg"]

        again = store.scan_unused_media()
        assert again["total_files"] == 0

        # The deleted bytes can be stored again later without conflicts.
        sha, is_new = store.store_media_bytes(b"orphan thumbnail bytes", kind="file", ext="pic_thum")
        assert sha == info["unused"] and is_new


def test_clean_keeps_asset_referenced_after_preview(tmp_path: Path) -> None:
    vdir = tmp_path / "vault"
    info = _build_vault(vdir)
    with VaultStore(vdir) as store:
        assert store.scan_unused_media()["unused_assets"] == 1
        store.ingest_messages(
            "acc",
            "wxid_a",
            [
                MessageInput(
                    timestamp=1700000001,
                    msg_type="file",
                    sender_id="wxid_a",
                    server_id="2",
                    media_sha256=str(info["unused"]),
                    media_status="stored",
                )
            ],
        )
        res = store.clean_unused_media(include_files=False)
        assert res["deleted_assets"] == 0
        assert info["files"]["unused"].exists()  # type: ignore[index]


def test_unused_media_api_job_and_cli(tmp_path: Path) -> None:
    vdir = tmp_path / "vault"
    info = _build_vault(vdir)
    client = TestClient(create_app(vdir), base_url="http://127.0.0.1")
    pre = client.get("/api/system/unused-media").json()
    assert pre["unused_assets"] == 1 and pre["total_files"] == 4

    runner = CliRunner()
    dry = runner.invoke(cli_app, ["clean-media", "--vault", str(vdir), "--dry-run"])
    assert dry.exit_code == 0, dry.output
    assert info["files"]["unused"].exists()  # type: ignore[index]

    job = client.post("/api/system/unused-media/clean").json()
    for _ in range(100):
        snap = client.get("/api/jobs").json()
        done = next((j for j in snap["recent"] if j["id"] == job["id"]), None)
        if done:
            assert done["status"] == "ok"
            assert done["result"]["deleted_assets"] == 1
            break
        time.sleep(0.05)
    else:
        raise AssertionError("cleanup job did not finish")
    assert not info["files"]["unused"].exists()  # type: ignore[index]

    res = runner.invoke(cli_app, ["clean-media", "--vault", str(vdir), "--yes"])
    assert res.exit_code == 0, res.output
    assert client.get("/api/system/unused-media").json()["total_files"] == 0


def test_duplicate_kept_when_served_copy_is_missing(tmp_path: Path) -> None:
    vdir = tmp_path / "vault"
    info = _build_vault(vdir)
    files: dict[str, Path] = info["files"]  # type: ignore[assignment]
    files["used"].unlink()  # served file lost: the ".bin" duplicate is now the only copy
    with VaultStore(vdir) as store:
        assert store.scan_unused_media()["stray_files"] == 0
        store.clean_unused_media()
    assert files["stray"].exists()
