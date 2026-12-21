"""Isolated unit tests for liwechat.integrations (never touches real $HOME)."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from liwechat.demo import seed_demo_vault
from liwechat.integrations import (
    get_extensions_status,
    get_mcp_clients_status,
    get_skills_status,
    install_all_detected_skills,
    install_cli,
    install_mcp_client,
    install_recommended_bundle,
    install_skill,
    start_extension_install,
    test_cli as run_cli_check,
    test_mcp_server as run_mcp_check,
    uninstall_cli,
    uninstall_mcp_client,
    uninstall_skill,
)


def _make_fake_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    bin_dir = repo / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    cli_bin = bin_dir / "liwechat"
    cli_bin.write_text("#!/bin/sh\necho '{\"messages\": 11}'\n", encoding="utf-8")
    cli_bin.chmod(cli_bin.stat().st_mode | stat.S_IXUSR)
    (repo / "SKILL.md").write_text("---\nname: liwechat\n---\n", encoding="utf-8")
    return repo


def test_cli_install_reinstall_path_guard_and_uninstall(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _make_fake_repo(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("PATH", "/usr/bin:/bin")

    res = install_cli(repo_root=repo, home_dir=home, ensure_shell_path=True)
    assert res["installed"] is True
    assert res["is_symlink"] is True
    assert res["points_to_current"] is True
    assert res["shell_rc_updated"] is True
    assert res["bin_dir_in_path"] is True

    rc_text = (home / ".zshrc").read_text(encoding="utf-8") if os.uname().sysname == "Darwin" else (home / ".bashrc").read_text(encoding="utf-8")
    assert "$HOME/.local/bin" in rc_text

    # Re-install is idempotent and does not append PATH twice.
    res2 = install_cli(repo_root=repo, home_dir=home, ensure_shell_path=True)
    assert res2["shell_rc_updated"] is False

    # Uninstall removes symlink cleanly.
    res3 = uninstall_cli(repo_root=repo, home_dir=home)
    assert res3["installed"] is False

    # Non-symlink file must NOT be overwritten or deleted.
    blocker = home / ".local" / "bin" / "liwechat"
    blocker.write_text("custom script", encoding="utf-8")
    with pytest.raises(RuntimeError):
        install_cli(repo_root=repo, home_dir=home)
    with pytest.raises(RuntimeError):
        uninstall_cli(repo_root=repo, home_dir=home)


def test_cli_test_runs_real_executable(tmp_path: Path) -> None:
    vault_dir = tmp_path / "vault"
    seed_demo_vault(vault_dir, register_local_backup=None)
    res = run_cli_check(vault_dir, home_dir=tmp_path / "empty_home")
    assert res["ok"] is True
    assert res["stats"]["messages"] == 11


def test_skills_install_all_and_uninstall(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path)
    home = tmp_path / "home"
    (home / ".agents").mkdir(parents=True)
    (home / ".claude").mkdir(parents=True)

    st_before = get_skills_status(repo_root=repo, home_dir=home)
    detected_ids = {t["id"] for t in st_before["targets"] if t["detected"]}
    assert detected_ids == {"agents", "claude_code"}

    res = install_all_detected_skills(repo_root=repo, home_dir=home)
    assert set(res["installed_ids"]) == {"agents", "claude_code"}
    assert (home / ".agents" / "skills" / "liwechat" / "SKILL.md").is_symlink()
    assert (home / ".claude" / "skills" / "liwechat" / "SKILL.md").is_symlink()
    assert not (home / ".cursor" / "skills" / "liwechat" / "SKILL.md").exists()

    # Manual install & uninstall on cursor
    install_skill("cursor", repo_root=repo, home_dir=home)
    assert (home / ".cursor" / "skills" / "liwechat" / "SKILL.md").is_symlink()
    uninstall_skill("cursor", repo_root=repo, home_dir=home)
    assert not (home / ".cursor" / "skills" / "liwechat" / "SKILL.md").exists()
    assert not (home / ".cursor" / "skills" / "liwechat").exists()


def test_mcp_client_safe_merge_backup_stale_and_uninstall(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path)
    home = tmp_path / "home"
    vault_a = tmp_path / "vault_a"
    vault_b = tmp_path / "vault_b"
    vault_a.mkdir()
    vault_b.mkdir()

    claude_dir = home / "Library" / "Application Support" / "Claude"
    claude_dir.mkdir(parents=True)
    cfg_path = claude_dir / "claude_desktop_config.json"
    original = {
        "theme": "dark",
        "mcpServers": {
            "other-tool": {"command": "echo", "args": ["hi"]},
        },
    }
    cfg_path.write_text(json.dumps(original, indent=2), encoding="utf-8")

    # Install liwechat without losing other-tool or top-level keys.
    res = install_mcp_client("claude_desktop", vault_a, repo_root=repo, home_dir=home)
    assert res["installed"] is True
    assert res["backup_path"] is not None
    assert Path(res["backup_path"]).is_file()

    merged = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert merged["theme"] == "dark"
    assert merged["mcpServers"]["other-tool"] == {"command": "echo", "args": ["hi"]}
    assert "liwechat" in merged["mcpServers"]

    # Up-to-date for vault_a, stale for vault_b.
    st_a = get_mcp_clients_status(vault_a, repo_root=repo, home_dir=home)
    claude_a = next(c for c in st_a if c["id"] == "claude_desktop")
    assert claude_a["installed"] is True and claude_a["up_to_date"] is True

    st_b = get_mcp_clients_status(vault_b, repo_root=repo, home_dir=home)
    claude_b = next(c for c in st_b if c["id"] == "claude_desktop")
    assert claude_b["installed"] is True and claude_b["up_to_date"] is False

    # Uninstall removes only liwechat.
    uninstall_mcp_client("claude_desktop", vault_a, repo_root=repo, home_dir=home)
    after = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert "liwechat" not in after["mcpServers"]
    assert after["mcpServers"]["other-tool"] == {"command": "echo", "args": ["hi"]}

    # Corrupt JSON must fail without overwriting.
    cursor_cfg = home / ".cursor" / "mcp.json"
    cursor_cfg.parent.mkdir(parents=True)
    cursor_cfg.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ValueError):
        install_mcp_client("cursor", vault_a, repo_root=repo, home_dir=home)
    assert cursor_cfg.read_text(encoding="utf-8") == "{not valid json"


def test_mcp_server_self_test_and_extensions_guard(tmp_path: Path) -> None:
    vault_dir = tmp_path / "mcp_vault"
    seed_demo_vault(vault_dir, register_local_backup=None)
    res = run_mcp_check(vault_dir)
    assert res["ok"] is True
    assert res["tool_count"] == 7
    assert res["stats"]["messages"] == 11

    exts = get_extensions_status(home_dir=tmp_path / "h")
    ids = {e["id"] for e in exts["items"]}
    assert {"vision_ocr", "doc_index", "voice", "media"} <= ids

    with pytest.raises(ValueError):
        start_extension_install("nonexistent_extra", home_dir=tmp_path / "h")


def test_install_recommended_bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _make_fake_repo(tmp_path)
    home = tmp_path / "home"
    (home / ".agents").mkdir(parents=True)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")

    res = install_recommended_bundle(tmp_path / "vault", repo_root=repo, home_dir=home)
    assert res["cli"]["installed"] is True
    assert "agents" in res["installed_skill_ids"]
