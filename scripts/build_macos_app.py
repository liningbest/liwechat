#!/usr/bin/env python3
"""Build a local macOS ``LiWeChat.app`` bundle with a real Mach-O launcher.

Embedding ``libpython`` directly inside ``Contents/MacOS/LiWeChat`` ensures
macOS TCC attributes Full Disk Access directly to ``LiWeChat.app`` instead of
``/bin/bash`` or the underlying ``python`` binary.
"""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

REPO_ROOT = Path(__file__).resolve().parents[1]
APP_DIR = REPO_ROOT / "LiWeChat.app"
BUNDLE_ID = "com.liwechat.desktop"


def _render_icon(icns_path: Path) -> bool:
    """Generate a crisp macOS rounded-square emerald AppIcon.icns."""
    size = 1024
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    pad = 84
    draw.rounded_rectangle(
        [pad, pad, size - pad, size - pad],
        radius=210,
        fill=(16, 185, 129, 255),
    )
    draw.rounded_rectangle(
        [pad + 18, pad + 18, size - pad - 18, size - pad - 18],
        radius=194,
        outline=(110, 231, 183, 180),
        width=8,
    )

    bx0, by0, bx1, by1 = 230, 285, 794, 675
    draw.rounded_rectangle([bx0, by0, bx1, by1], radius=120, fill=(255, 255, 255, 255))
    draw.polygon([(360, 650), (455, 650), (315, 770)], fill=(255, 255, 255, 255))

    try:
        font = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 220)
    except Exception:
        font = ImageFont.load_default()
    bbox = draw.textbbox((0, 0), "LW", font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    draw.text(
        ((size - tw) / 2, (by0 + by1 - th) / 2 - bbox[1]),
        "LW",
        fill=(5, 150, 105, 255),
        font=font,
    )

    iconset_sizes = [16, 32, 128, 256, 512]
    with tempfile.TemporaryDirectory(prefix="liwechat-icon-") as tmp:
        iconset = Path(tmp) / "AppIcon.iconset"
        iconset.mkdir()
        for s in iconset_sizes:
            img.resize((s, s), Image.Resampling.LANCZOS).save(iconset / f"icon_{s}x{s}.png")
            s2 = s * 2
            img.resize((s2, s2), Image.Resampling.LANCZOS).save(iconset / f"icon_{s}x{s}@2x.png")
        res = subprocess.run(
            ["iconutil", "-c", "icns", str(iconset), "-o", str(icns_path)],
            capture_output=True,
            check=False,
        )
        return res.returncode == 0 and icns_path.is_file()


def _query_python_build_info(venv_py: Path) -> dict[str, str]:
    code = (
        "import json, sys, sysconfig; "
        "print(json.dumps({"
        "'includepy': sysconfig.get_config_var('INCLUDEPY') or '', "
        "'libdir': sysconfig.get_config_var('LIBDIR') or '', "
        "'ldlibrary': sysconfig.get_config_var('LDLIBRARY') or '', "
        "'ver': f'{sys.version_info[0]}.{sys.version_info[1]}'"
        "}))"
    )
    out = subprocess.check_output([str(venv_py), "-c", code], text=True).strip()
    return json.loads(out)


def _c_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


def _compile_macho_launcher(venv_py: Path, out_bin: Path) -> bool:
    clang = shutil.which("clang")
    if not clang:
        return False
    info = _query_python_build_info(venv_py)
    includepy = info["includepy"]
    libdir = info["libdir"]
    ldlibrary = info["ldlibrary"]
    ver = info["ver"]
    if not includepy or not libdir or not ldlibrary:
        return False
    if not (Path(libdir) / ldlibrary).is_file():
        return False

    repo_esc = _c_escape(str(REPO_ROOT))
    venv_py_esc = _c_escape(str(venv_py))

    c_source = f"""#include <Python.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static void redirect_logs(void) {{
    const char *home = getenv("HOME");
    if (!home || !home[0]) return;
    char dir[1024];
    char logpath[1088];
    snprintf(dir, sizeof(dir), "%s/.liwechat", home);
    mkdir(dir, 0700);
    snprintf(logpath, sizeof(logpath), "%s/app.log", dir);
    struct stat st;
    if (stat(logpath, &st) == 0 && st.st_size > 5 * 1024 * 1024) {{
        char oldp[1120], newp[1120];
        for (int i = 2; i >= 1; i--) {{
            snprintf(oldp, sizeof(oldp), "%s/app.log.%d", dir, i);
            snprintf(newp, sizeof(newp), "%s/app.log.%d", dir, i + 1);
            rename(oldp, newp);
        }}
        snprintf(newp, sizeof(newp), "%s/app.log.1", dir);
        rename(logpath, newp);
    }}
    int fd = open(logpath, O_WRONLY | O_CREAT | O_APPEND, 0600);
    if (fd >= 0) {{
        dup2(fd, STDOUT_FILENO);
        dup2(fd, STDERR_FILENO);
        close(fd);
    }}
}}

int main(int argc, char *argv[]) {{
    int check_only = (argc >= 2 && strcmp(argv[1], "--check") == 0);
    if (!check_only) {{
        redirect_logs();
    }}

    setenv("PATH", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin", 1);
    (void)chdir("{repo_esc}");

    PyConfig config;
    PyConfig_InitPythonConfig(&config);
    config.parse_argv = 0;

    PyStatus status = PyConfig_SetBytesString(&config, &config.program_name, "{venv_py_esc}");
    if (PyStatus_Exception(status)) {{
        PyConfig_Clear(&config);
        Py_ExitStatusException(status);
    }}

    if (check_only) {{
        status = PyConfig_SetBytesString(&config, &config.run_command, "import liwechat, webview; print('OK')");
    }} else {{
        status = PyConfig_SetBytesString(&config, &config.run_module, "liwechat.desktop");
    }}
    if (PyStatus_Exception(status)) {{
        PyConfig_Clear(&config);
        Py_ExitStatusException(status);
    }}

    status = Py_InitializeFromConfig(&config);
    PyConfig_Clear(&config);
    if (PyStatus_Exception(status)) {{
        Py_ExitStatusException(status);
    }}
    return Py_RunMain();
}}
"""
    with tempfile.TemporaryDirectory(prefix="liwechat-launcher-") as tmp:
        c_path = Path(tmp) / "launcher.c"
        c_path.write_text(c_source, encoding="utf-8")
        cmd = [
            clang,
            "-O2",
            f"-I{includepy}",
            str(c_path),
            f"-L{libdir}",
            f"-lpython{ver}",
            f"-Wl,-rpath,{libdir}",
            "-o",
            str(out_bin),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            print(f"! clang failed, falling back to shell launcher:\n{res.stderr}")
            return False
    out_bin.chmod(out_bin.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return True


def _write_shell_launcher(venv_py: Path, out_bin: Path) -> None:
    launcher_script = f"""#!/bin/bash
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
mkdir -p "$HOME/.liwechat"
cd "{REPO_ROOT}" || exit 1
if [ "$1" = "--check" ]; then
  exec "{venv_py}" -c "import liwechat, webview; print('OK')"
fi
exec "{venv_py}" -m liwechat.desktop >>"$HOME/.liwechat/app.log" 2>&1
"""
    out_bin.write_text(launcher_script, encoding="utf-8")
    out_bin.chmod(out_bin.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def build_app() -> Path:
    venv_py = REPO_ROOT / ".venv" / "bin" / "python"
    if not venv_py.is_file():
        raise FileNotFoundError(
            f"Virtualenv Python not found at {venv_py}. Run `uv sync` first."
        )

    if APP_DIR.exists():
        shutil.rmtree(APP_DIR)

    contents = APP_DIR / "Contents"
    macos = contents / "MacOS"
    resources = contents / "Resources"
    macos.mkdir(parents=True)
    resources.mkdir(parents=True)

    icon_ok = _render_icon(resources / "AppIcon.icns")

    info: dict[str, object] = {
        "CFBundleName": "LiWeChat",
        "CFBundleDisplayName": "LiWeChat",
        "CFBundleIdentifier": BUNDLE_ID,
        "CFBundleVersion": "0.1.0",
        "CFBundleShortVersionString": "0.1.0",
        "CFBundlePackageType": "APPL",
        "CFBundleExecutable": "LiWeChat",
        "LSMinimumSystemVersion": "13.0",
        "NSHighResolutionCapable": True,
    }
    if icon_ok:
        info["CFBundleIconFile"] = "AppIcon"

    with open(contents / "Info.plist", "wb") as fh:
        plistlib.dump(info, fh)

    launcher = macos / "LiWeChat"
    is_macho = _compile_macho_launcher(venv_py, launcher)
    if not is_macho:
        _write_shell_launcher(venv_py, launcher)

    # Ad-hoc sign our own LiWeChat.app bundle so macOS TCC tracks it reliably.
    signed = False
    if shutil.which("codesign"):
        sign_res = subprocess.run(
            ["codesign", "--force", "--sign", "-", "--identifier", BUNDLE_ID, str(APP_DIR)],
            capture_output=True,
            text=True,
            check=False,
        )
        signed = sign_res.returncode == 0
        if not signed:
            print(f"! codesign warning: {sign_res.stderr.strip()}")

    kind = "Mach-O" if is_macho else "shell"
    print(f"✓ Built {APP_DIR} (launcher={kind}, icon={'yes' if icon_ok else 'no'}, signed={'yes' if signed else 'no'})")
    return APP_DIR


if __name__ == "__main__":
    build_app()
