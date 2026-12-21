"""Windows adaptation of the iPhone-backup flow: picker / reveal, backup folders, drives, wording.

These run on any OS: Windows-only calls are simulated, the decisions around them are real.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_ios_backup import _build_synthetic_ios_backup

from liwechat.connectors import ios_backup
from liwechat.connectors.ios_backup import (
    _classify_win_drive,
    _missing_drive,
    default_ios_backup_roots,
    discover_ios_backups,
    inspect_ios_backup_path,
)
from liwechat.platform import native
from liwechat.server import create_app
from liwechat.sqlite_util import sqlite_ro_uri


def test_sqlite_ro_uri_survives_awkward_paths(tmp_path: Path) -> None:
    d = tmp_path / "My#Drive 100% 备份?x"
    d.mkdir()
    db = d / "Manifest.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE t (x)")
    conn.execute("INSERT INTO t VALUES (42)")
    conn.commit()
    conn.close()
    ro = sqlite3.connect(sqlite_ro_uri(db), uri=True)
    try:
        assert ro.execute("SELECT x FROM t").fetchone() == (42,)
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("INSERT INTO t VALUES (1)")
    finally:
        ro.close()


def test_awkward_path_backup_is_readable(tmp_path: Path) -> None:
    bdir = _build_synthetic_ios_backup(tmp_path / "Drive #1 100%")
    res = inspect_ios_backup_path(bdir)
    assert res["status"] == "ok", res


def test_windows_default_backup_roots() -> None:
    roots = default_ios_backup_roots(
        "win32", {"USERPROFILE": r"C:\Users\张三", "APPDATA": r"C:\Users\张三\AppData\Roaming"}
    )
    assert [str(r) for r in roots] == [
        r"C:\Users\张三\Apple\MobileSync\Backup",
        r"C:\Users\张三\AppData\Roaming\Apple Computer\MobileSync\Backup",
    ]
    assert default_ios_backup_roots("darwin")[0].as_posix().endswith("Library/Application Support/MobileSync/Backup")
    assert default_ios_backup_roots("linux") == []


def test_discover_searches_every_default_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    a = _build_synthetic_ios_backup(tmp_path / "store_app")
    b = _build_synthetic_ios_backup(tmp_path / "itunes", is_encrypted=True)
    monkeypatch.setattr(
        ios_backup,
        "default_ios_backup_roots",
        lambda: [tmp_path / "store_app", tmp_path / "missing", tmp_path / "itunes", tmp_path / "store_app"],
    )
    found = discover_ios_backups()
    assert sorted(f.path for f in found) == sorted([str(a.resolve()), str(b.resolve())])


def test_windows_drive_classification() -> None:
    assert _classify_win_drive("C:", "C:", 3, "Windows") == ("internal", None)
    assert _classify_win_drive("c:", "C:", 3, None) == ("internal", None)
    assert _classify_win_drive("E:", "C:", 2, "U盘") == ("external", "E: U盘")
    # USB hard disks report as fixed: say "disk E:" rather than guess.
    assert _classify_win_drive("E:", "C:", 3, "My Passport") == ("other", "E: My Passport")
    assert _classify_win_drive("Z:", "C:", 4, None) == ("network", "Z:")
    assert _classify_win_drive(r"\\nas\share", "C:", None, None) == ("network", r"\\nas\share")


def test_missing_drive_detection() -> None:
    present = {"C:\\", "/Volumes/Mac"}
    exists = present.__contains__
    assert _missing_drive(r"E:\iPhone\00008150", "win32", exists) == "E:"
    assert _missing_drive(r"C:\gone\00008150", "win32", exists) is None
    assert _missing_drive(r"\\nas\share\Backup", "win32", exists) == r"\\nas\share"
    assert _missing_drive("/Volumes/MyPassport/Backup/x", "darwin", exists) == "MyPassport"
    assert _missing_drive("/Volumes/Mac/Backup/x", "darwin", exists) is None
    assert _missing_drive("/Users/x/Backup", "darwin", exists) is None


def test_inspect_wording_on_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    enc = _build_synthetic_ios_backup(tmp_path / "enc", is_encrypted=True)
    monkeypatch.setattr(sys, "platform", "win32")
    res = inspect_ios_backup_path(enc)
    assert res["code"] == "encrypted"
    assert "Apple 设备" in res["hint"] and "访达" not in res["hint"]

    gone = inspect_ios_backup_path(r"Q:\iPhoneBackup\00008150-ABC")
    assert gone["code"] == "drive_missing"
    assert "Q:" in gone["message"] and "盘符" in gone["hint"]


class _Run:
    def __init__(self, stdout: bytes = b"", returncode: int = 0) -> None:
        self.calls: list[tuple[object, dict]] = []
        self.stdout = stdout
        self.returncode = returncode

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        return subprocess.CompletedProcess(cmd, self.returncode, self.stdout, b"")


def test_pick_path_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    run = _Run("C:\\Users\\张三\\Apple\\MobileSync\\Backup\\00008150-AB\\\r\n".encode("utf-8"))
    monkeypatch.setattr(native.subprocess, "run", run)
    title = '选择 "备份"; Remove-Item C:\\'
    assert native.pick_path("folder", title, platform="win32") == r"C:\Users\张三\Apple\MobileSync\Backup\00008150-AB"
    cmd, kw = run.calls[0]
    assert cmd[0] == "powershell.exe" and "-STA" in cmd
    assert title not in " ".join(cmd)  # the title never becomes script text
    assert kw["env"]["LIWECHAT_PICK_TITLE"] == title and kw["env"]["LIWECHAT_PICK_MODE"] == "folder"

    run2 = _Run("E:\\\r\n".encode("utf-8"))
    monkeypatch.setattr(native.subprocess, "run", run2)
    assert native.pick_path("folder", "x", platform="win32") == "E:\\"  # a drive root keeps its backslash

    monkeypatch.setattr(native.subprocess, "run", _Run(b"", returncode=0))
    assert native.pick_path("file", "x", platform="win32") is None  # cancelled


def test_pick_path_macos_passes_title_as_argument(monkeypatch: pytest.MonkeyPatch) -> None:
    run = _Run("/Volumes/MyPassport/Backup/00008150/\n".encode("utf-8"))
    monkeypatch.setattr(native.subprocess, "run", run)
    title = '选择 "备份" & do shell script "rm"'
    assert native.pick_path("folder", title, platform="darwin") == "/Volumes/MyPassport/Backup/00008150"
    cmd, _ = run.calls[0]
    assert cmd[0] == "osascript" and cmd[-1] == title
    assert all(title not in part for part in cmd[:-1])

    monkeypatch.setattr(native.subprocess, "run", _Run(b"", returncode=1))
    assert native.pick_path("folder", "x", platform="darwin") is None


def test_pick_path_linux_without_dialog_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(native.shutil, "which", lambda name: None)
    with pytest.raises(native.NativeHelperUnavailable):
        native.pick_path("folder", "x", platform="linux")


def test_reveal_path_windows_quotes_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = _Run()
    monkeypatch.setattr(native.subprocess, "run", run)
    target = tmp_path / "with space" / "config.json"
    target.parent.mkdir()
    target.write_text("{}")
    native.reveal_path(target, platform="win32")
    cmd, _ = run.calls[0]
    assert cmd == f'explorer.exe /select,"{target.resolve()}"'

    native.reveal_path(target, platform="darwin")
    assert run.calls[1][0] == ["open", "-R", str(target.resolve())]


def test_pick_and_reveal_api_use_native_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import liwechat.server.app as app_mod

    picked: list[tuple[str, str | None]] = []
    monkeypatch.setattr(app_mod, "native_pick_path", lambda mode, title: picked.append((mode, title)) or r"E:\Backup")
    revealed: list[Path] = []
    monkeypatch.setattr(app_mod, "native_reveal_path", lambda p: revealed.append(p))
    client = TestClient(create_app(tmp_path / "vault"), base_url="http://127.0.0.1")

    res = client.post("/api/system/pick-path", json={"mode": "folder", "title": "选择 iPhone 备份文件夹"}).json()
    assert res == {"path": r"E:\Backup", "cancelled": False}
    assert picked == [("folder", "选择 iPhone 备份文件夹")]

    assert client.post("/api/system/reveal", json={"path": str(tmp_path)}).json() == {"ok": True}
    assert revealed == [tmp_path.resolve()]

    def unavailable(mode, title):
        raise native.NativeHelperUnavailable("当前系统没有可用的文件选择窗口")

    monkeypatch.setattr(app_mod, "native_pick_path", unavailable)
    r = client.post("/api/system/pick-path", json={"mode": "folder"})
    assert r.status_code == 501 and "文件选择窗口" in r.json()["detail"]


def test_display_path_per_os() -> None:
    from liwechat.platform.native import display_path

    assert display_path("/Users/amy/.liwechat/vault", platform="darwin", home="/Users/amy") == "~/.liwechat/vault"
    assert display_path("/Users/amy2/vault", platform="darwin", home="/Users/amy") == "/Users/amy2/vault"
    assert display_path("/Volumes/X/vault", platform="linux", home="/home/amy") == "/Volumes/X/vault"
    assert (
        display_path("C:/Users/张三/.liwechat/vault", platform="win32", home="C:/Users/张三")
        == r"C:\Users\张三\.liwechat\vault"
    )


def test_health_reports_display_path(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path / "vault"), base_url="http://127.0.0.1")
    h = client.get("/api/health").json()
    assert h["vault_dir"] == str((tmp_path / "vault").resolve())
    assert h["vault_dir_display"].endswith("vault")
