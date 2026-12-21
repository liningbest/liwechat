"""Native OS helpers used by the web UI: file/folder picker and "show in Finder / Explorer".

Each helper picks the implementation for the running OS (macOS, Windows, Linux) and never
interpolates user-controlled text into a shell or script: titles travel as arguments or
environment variables, paths as separate arguments.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

PICK_TIMEOUT_S = 600


class NativeHelperUnavailable(RuntimeError):
    """Raised when the current OS has no supported implementation."""


# Windows: a WinForms dialog owned by an invisible top-most form so it opens in front of the
# browser / desktop window instead of behind it. Output is UTF-8 so Chinese paths survive.
_WIN_PICK_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Windows.Forms
[System.Windows.Forms.Application]::EnableVisualStyles()
$owner = New-Object System.Windows.Forms.Form
$owner.TopMost = $true
$owner.ShowInTaskbar = $false
$title = $env:LIWECHAT_PICK_TITLE
if ($env:LIWECHAT_PICK_MODE -eq 'file') {
    $dlg = New-Object System.Windows.Forms.OpenFileDialog
    $dlg.Title = $title
    $dlg.Filter = 'All files (*.*)|*.*'
    $dlg.CheckFileExists = $true
    if ($dlg.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { [Console]::Out.Write($dlg.FileName) }
} else {
    $dlg = New-Object System.Windows.Forms.FolderBrowserDialog
    $dlg.Description = $title
    $dlg.ShowNewFolderButton = $false
    if ($dlg.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { [Console]::Out.Write($dlg.SelectedPath) }
}
$owner.Dispose()
"""

# macOS: the prompt arrives as a script argument (argv keeps UTF-8 intact, unlike
# ``system attribute``), so it is never spliced into the AppleScript source.
_MAC_PICK_FOLDER = ["on run argv", "POSIX path of (choose folder with prompt (item 1 of argv))", "end run"]
_MAC_PICK_FILE = ["on run argv", "POSIX path of (choose file with prompt (item 1 of argv))", "end run"]

_CREATE_NO_WINDOW = 0x08000000


def _env_with(title: str, mode: str) -> dict[str, str]:
    env = dict(os.environ)
    env["LIWECHAT_PICK_TITLE"] = title
    env["LIWECHAT_PICK_MODE"] = mode
    return env


def _clean_picked(raw: str, platform: str) -> str | None:
    picked = (raw or "").strip().strip("\r\n")
    if not picked:
        return None
    if platform == "win32":
        # Keep a bare drive root like "E:\" intact; drop the trailing separator elsewhere.
        if len(picked) > 3:
            picked = picked.rstrip("\\/")
        return picked
    return picked.rstrip("/") or "/"


def pick_path(mode: str = "folder", title: str | None = None, *, platform: str | None = None) -> str | None:
    """Show the OS's own file or folder picker. Returns the chosen path, or ``None`` if cancelled."""
    plat = platform or sys.platform
    mode = "file" if mode == "file" else "folder"
    prompt = title or ("选择文件" if mode == "file" else "选择文件夹")
    env = _env_with(prompt, mode)
    try:
        if plat == "darwin":
            lines = _MAC_PICK_FILE if mode == "file" else _MAC_PICK_FOLDER
            cmd = ["osascript"]
            for line in lines:
                cmd += ["-e", line]
            res = subprocess.run(
                [*cmd, prompt],
                capture_output=True,
                timeout=PICK_TIMEOUT_S,
                check=False,
                env=env,
            )
        elif plat == "win32":
            res = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-STA",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-Command",
                    _WIN_PICK_SCRIPT,
                ],
                capture_output=True,
                timeout=PICK_TIMEOUT_S,
                check=False,
                env=env,
                creationflags=_CREATE_NO_WINDOW,
            )
        else:
            if shutil.which("zenity"):
                cmd = ["zenity", "--file-selection", f"--title={prompt}"]
                if mode == "folder":
                    cmd.append("--directory")
            elif shutil.which("kdialog"):
                cmd = ["kdialog", "--title", prompt, "--getexistingdirectory" if mode == "folder" else "--getopenfilename", str(Path.home())]
            else:
                raise NativeHelperUnavailable("当前系统没有可用的文件选择窗口，请直接在输入框里填写路径。")
            res = subprocess.run(cmd, capture_output=True, timeout=PICK_TIMEOUT_S, check=False, env=env)
    except subprocess.TimeoutExpired:
        return None
    except FileNotFoundError as exc:
        raise NativeHelperUnavailable("无法打开系统的文件选择窗口，请直接在输入框里填写路径。") from exc
    if res.returncode != 0:
        return None
    out = res.stdout.decode("utf-8", errors="replace") if isinstance(res.stdout, bytes) else str(res.stdout)
    return _clean_picked(out, plat)


def reveal_path(path: str | Path, *, platform: str | None = None) -> None:
    """Show a file or folder in Finder / File Explorer / the Linux file manager."""
    plat = platform or sys.platform
    p = Path(path).expanduser().resolve()
    if plat == "darwin":
        subprocess.run(["open", "-R", str(p)], check=False)
    elif plat == "win32":
        # explorer.exe parses its own command line and needs exactly  /select,"C:\path with spaces".
        # Windows paths cannot contain a double quote, so this cannot break out of the quotes.
        subprocess.run(f'explorer.exe /select,"{p}"', check=False)
    else:
        opener = shutil.which("xdg-open")
        if not opener:
            raise NativeHelperUnavailable("当前系统无法自动打开文件管理器。")
        subprocess.run([opener, str(p if p.is_dir() else p.parent)], check=False)


def reveal_label(platform: str | None = None) -> str:
    plat = platform or sys.platform
    return {"darwin": "访达", "win32": "资源管理器"}.get(plat, "文件管理器")


def display_path(path: str | Path, *, platform: str | None = None, home: str | Path | None = None) -> str:
    """A path as people expect to read it on this OS.

    macOS / Linux shorten the home folder to ``~``; Windows shows the full path with backslashes
    (``~`` means nothing to most Windows users).
    """
    plat = platform or sys.platform
    text = str(path)
    if plat == "win32":
        return text.replace("/", "\\")
    home_s = str(home if home is not None else Path.home()).rstrip("/")
    if home_s and (text == home_s or text.startswith(home_s + "/")):
        return "~" + text[len(home_s):]
    return text
