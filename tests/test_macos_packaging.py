from __future__ import annotations

import hashlib
import importlib.util
import plistlib
import subprocess
import sys
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "build_macos_release.py"


def _load_build_module():
    spec = importlib.util.spec_from_file_location("build_macos_release", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_macos_release_pyinstaller_layout() -> None:
    module = _load_build_module()
    args = module._pyinstaller_args(
        REPO_ROOT / "dist" / "macos",
        REPO_ROOT / "build" / "macos-work",
        REPO_ROOT / "build" / "macos-spec",
        REPO_ROOT / "build" / "macos" / "AppIcon.icns",
    )
    assert "--windowed" in args
    assert "--osx-bundle-identifier" in args
    assert any("web/dist" in value and "liwechat/static" in value for value in args)
    assert any("ios_msg_dict_5.zdict" in value and "liwechat/media/dicts" in value for value in args)
    assert any("首次提取密钥.command" in value and "liwechat/resources" in value for value in args)
    assert any("wxkeyhook.c" in value and "liwechat/resources/scripts" in value for value in args)
    assert str(REPO_ROOT / "scripts" / "windows_launcher.py") in args


def test_macos_release_metadata_and_checksum(tmp_path: Path) -> None:
    module = _load_build_module()
    app = tmp_path / "LiWeChat.app"
    contents = app / "Contents"
    contents.mkdir(parents=True)
    plist_path = contents / "Info.plist"
    with plist_path.open("wb") as fh:
        plistlib.dump({"CFBundleIdentifier": "old", "CFBundleVersion": "old"}, fh)

    module._set_bundle_metadata(app, "1.2.3")
    with plist_path.open("rb") as fh:
        info = plistlib.load(fh)
    assert info["CFBundleIdentifier"] == "com.liwechat.desktop"
    assert info["CFBundleVersion"] == "1.2.3"
    assert info["LSMinimumSystemVersion"] == "13.0"

    dmg = tmp_path / "LiWeChat.dmg"
    dmg.write_bytes(b"fixture")
    checksum = module._write_sha256(dmg)
    assert checksum.read_text() == f"{hashlib.sha256(b'fixture').hexdigest()}  LiWeChat.dmg\n"


def test_macos_release_check_command() -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--check"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if sys.platform == "darwin":
        assert result.returncode == 0, result.stderr
        assert "macOS release inputs are valid." in result.stdout
    else:
        assert result.returncode != 0
        assert "must run on macOS" in result.stderr + result.stdout


def test_macos_release_workflow_has_signed_dual_arch_release() -> None:
    workflow = (REPO_ROOT / ".github" / "workflows" / "macos-release.yml").read_text()
    assert "macos-15" in workflow
    assert "macos-15-intel" in workflow
    assert "APPLE_CERTIFICATE_P12" in workflow
    assert "--require-developer-id" in workflow
    assert "notarytool store-credentials" in workflow
    assert "softprops/action-gh-release@v2" in workflow
