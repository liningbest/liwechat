#!/usr/bin/env python3
"""Build, sign, package, and optionally notarize the macOS release DMG."""

from __future__ import annotations

import argparse
import hashlib
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_DIST = REPO_ROOT / "web" / "dist"
IOS_DICT = REPO_ROOT / "src" / "liwechat" / "media" / "dicts" / "ios_msg_dict_5.zdict"
LAUNCHER = REPO_ROOT / "scripts" / "windows_launcher.py"
KEY_WIZARD = REPO_ROOT / "首次提取密钥.command"
KEY_HOOK = REPO_ROOT / "scripts" / "wxkeyhook.c"
DEFAULT_OUTPUT = REPO_ROOT / "dist" / "macos"
BUNDLE_ID = "com.liwechat.desktop"


def _project_version() -> str:
    for line in (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8").splitlines():
        if line.startswith("version = "):
            return line.split('"', 2)[1]
    return "0.1.0"


def _validate_inputs() -> None:
    missing = [
        str(path.relative_to(REPO_ROOT))
        for path in (WEB_DIST / "index.html", IOS_DICT, LAUNCHER, KEY_WIZARD, KEY_HOOK)
        if not path.is_file()
    ]
    if missing:
        raise SystemExit(
            "Missing build input(s): "
            + ", ".join(missing)
            + ". Build the frontend first with `cd web && pnpm install && pnpm run build`."
        )
    if sys.platform != "darwin":
        raise SystemExit("The macOS DMG build must run on macOS.")
    for tool in ("hdiutil", "codesign", "xcrun"):
        if shutil.which(tool) is None:
            raise SystemExit(f"Required macOS tool not found: {tool}")


def _pyinstaller_args(output_dir: Path, work_dir: Path, spec_dir: Path, icon: Path) -> list[str]:
    data_sep = os.pathsep
    return [
        "--noconfirm",
        "--clean",
        "--onedir",
        "--windowed",
        "--name",
        "LiWeChat",
        "--osx-bundle-identifier",
        BUNDLE_ID,
        "--icon",
        str(icon),
        "--distpath",
        str(output_dir),
        "--workpath",
        str(work_dir),
        "--specpath",
        str(spec_dir),
        "--paths",
        str(REPO_ROOT / "src"),
        f"--add-data={WEB_DIST}{data_sep}liwechat/static",
        f"--add-data={IOS_DICT}{data_sep}liwechat/media/dicts",
        f"--add-data={KEY_WIZARD}{data_sep}liwechat/resources",
        f"--add-data={KEY_HOOK}{data_sep}liwechat/resources/scripts",
        "--collect-submodules=liwechat",
        "--collect-all=webview",
        "--collect-all=sqlcipher3",
        str(LAUNCHER),
    ]


def _set_bundle_metadata(app: Path, version: str) -> None:
    plist_path = app / "Contents" / "Info.plist"
    with plist_path.open("rb") as fh:
        info = plistlib.load(fh)
    info.update(
        {
            "CFBundleIdentifier": BUNDLE_ID,
            "CFBundleVersion": version,
            "CFBundleShortVersionString": version,
            "LSMinimumSystemVersion": "13.0",
        }
    )
    with plist_path.open("wb") as fh:
        plistlib.dump(info, fh)


def _sign_app(app: Path, identity: str) -> None:
    command = ["codesign", "--force", "--deep", "--sign", identity]
    if identity != "-":
        command.extend(["--options", "runtime", "--timestamp"])
    command.append(str(app))
    subprocess.run(command, check=True)
    subprocess.run(
        ["codesign", "--verify", "--deep", "--strict", "--verbose=2", str(app)],
        check=True,
    )


def _create_dmg(app: Path, destination: Path, volume_name: str) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="liwechat-dmg-") as tmp:
        staging = Path(tmp)
        shutil.copytree(app, staging / app.name, symlinks=True)
        (staging / "Applications").symlink_to("/Applications", target_is_directory=True)
        subprocess.run(
            [
                "hdiutil",
                "create",
                "-volname",
                volume_name,
                "-srcfolder",
                str(staging),
                "-ov",
                "-format",
                "UDZO",
                str(destination),
            ],
            check=True,
        )
    return destination


def _write_sha256(path: Path) -> Path:
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    checksum = path.with_suffix(path.suffix + ".sha256")
    checksum.write_text(f"{digest}  {path.name}\n", encoding="utf-8")
    return checksum


def _notarize(dmg: Path, profile: str) -> None:
    subprocess.run(
        ["xcrun", "notarytool", "submit", str(dmg), "--keychain-profile", profile, "--wait"],
        check=True,
    )
    subprocess.run(["xcrun", "stapler", "staple", str(dmg)], check=True)
    subprocess.run(["xcrun", "stapler", "validate", str(dmg)], check=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--version", default=os.environ.get("LIWECHAT_VERSION") or _project_version())
    parser.add_argument(
        "--identity",
        default=os.environ.get("MACOS_SIGNING_IDENTITY") or "-",
        help="codesign identity, or '-' for an ad-hoc local signature.",
    )
    parser.add_argument(
        "--notary-profile",
        default=os.environ.get("APPLE_NOTARY_PROFILE"),
        help="notarytool keychain profile. Omit to skip notarization.",
    )
    parser.add_argument(
        "--require-developer-id",
        action="store_true",
        help="Fail when the identity is ad-hoc. Use this in public release CI.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate inputs and print the release plan without building.",
    )
    args = parser.parse_args()

    _validate_inputs()
    if args.require_developer_id and args.identity == "-":
        raise SystemExit("A Developer ID identity is required for this release build.")
    if args.notary_profile and args.identity == "-":
        raise SystemExit("Notarization requires a Developer ID signed app.")

    output_dir = args.output.expanduser().resolve()
    arch = subprocess.check_output(["uname", "-m"], text=True).strip()
    app = output_dir / "LiWeChat.app"
    dmg = output_dir / f"LiWeChat-macos-{arch}.dmg"
    print(f"Output:   {dmg}")
    print(f"Identity: {args.identity}")
    print(f"Version:  {args.version}")
    if args.check:
        print("macOS release inputs are valid.")
        return 0

    try:
        import PyInstaller.__main__ as pyinstaller
    except ImportError as exc:
        raise SystemExit("PyInstaller is not installed. Run `uv sync --extra macos`.") from exc

    icon_dir = REPO_ROOT / "build" / "macos-release"
    icon_dir.mkdir(parents=True, exist_ok=True)
    icon = icon_dir / "AppIcon.icns"
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    from build_macos_app import _render_icon

    if not _render_icon(icon):
        raise SystemExit("Failed to generate AppIcon.icns.")

    work_dir = REPO_ROOT / "build" / "macos-release-work"
    spec_dir = REPO_ROOT / "build" / "macos-release-spec"
    output_dir.mkdir(parents=True, exist_ok=True)
    pyinstaller.run(_pyinstaller_args(output_dir, work_dir, spec_dir, icon))
    if not app.is_dir():
        raise SystemExit(f"PyInstaller did not create {app}")

    _set_bundle_metadata(app, args.version)
    _sign_app(app, args.identity)
    _create_dmg(app, dmg, f"LiWeChat {args.version}")
    if args.notary_profile:
        _notarize(dmg, args.notary_profile)
    checksum = _write_sha256(dmg)
    print(f"Built app: {app}")
    print(f"Built DMG: {dmg}")
    print(f"Checksum:  {checksum}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
