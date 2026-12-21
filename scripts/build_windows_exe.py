#!/usr/bin/env python3
"""Build the Windows desktop application with PyInstaller.

The build must run on Windows because PyInstaller does not cross-compile a
Windows executable from macOS or Linux. Use ``--check`` on another platform to
validate the repository inputs and print the exact build layout.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_DIST = REPO_ROOT / "web" / "dist"
IOS_DICT = REPO_ROOT / "src" / "liwechat" / "media" / "dicts" / "ios_msg_dict_5.zdict"
LAUNCHER = REPO_ROOT / "scripts" / "windows_launcher.py"
WINDOWS_ICON = REPO_ROOT / "docs" / "images" / "logo.ico"
DEFAULT_OUTPUT = REPO_ROOT / "dist" / "windows"


def _validate_inputs() -> None:
    missing = [
        str(path.relative_to(REPO_ROOT))
        for path in (WEB_DIST / "index.html", IOS_DICT, LAUNCHER, WINDOWS_ICON)
        if not path.is_file()
    ]
    if missing:
        joined = ", ".join(missing)
        raise SystemExit(
            f"Missing build input(s): {joined}. "
            "Build the frontend first with `cd web && pnpm install && pnpm run build`."
        )


def _build_args(output_dir: Path, work_dir: Path, spec_dir: Path) -> list[str]:
    data_sep = os.pathsep
    return [
        "--noconfirm",
        "--clean",
        "--onedir",
        "--windowed",
        "--name",
        "LiWeChat",
        "--icon",
        str(WINDOWS_ICON),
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
        "--collect-submodules=liwechat",
        "--collect-all=webview",
        "--collect-all=sqlcipher3",
        str(LAUNCHER),
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help="Directory receiving the LiWeChat one-folder application.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate inputs and print the PyInstaller plan without building.",
    )
    args = parser.parse_args()

    _validate_inputs()
    output_dir = args.output.expanduser().resolve()
    work_dir = REPO_ROOT / "build" / "windows"
    spec_dir = REPO_ROOT / "build" / "windows-spec"
    build_args = _build_args(output_dir, work_dir, spec_dir)

    print(f"Repository: {REPO_ROOT}")
    print(f"Frontend:   {WEB_DIST}")
    print(f"Output:     {output_dir / 'LiWeChat'}")
    print("Mode:       onedir, windowed")
    if args.check:
        print("PyInstaller inputs are valid.")
        print("Run this command on Windows to build the executable:")
        print("  uv run --extra windows python scripts/build_windows_exe.py")
        return 0

    if sys.platform != "win32":
        raise SystemExit(
            "Windows executable builds must run on Windows. "
            "Use --check here, then run the same command on a Windows machine."
        )

    try:
        import PyInstaller.__main__ as pyinstaller
    except ImportError as exc:
        raise SystemExit(
            "PyInstaller is not installed. Run `uv sync --extra windows` first."
        ) from exc

    output_dir.mkdir(parents=True, exist_ok=True)
    pyinstaller.run(build_args)
    executable = output_dir / "LiWeChat" / "LiWeChat.exe"
    if not executable.is_file():
        raise SystemExit(f"PyInstaller completed without creating {executable}")
    print(f"Built: {executable}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
