from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "build_windows_exe.py"


def _load_build_module():
    spec = importlib.util.spec_from_file_location("build_windows_exe", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_windows_build_inputs_and_data_layout() -> None:
    module = _load_build_module()
    module._validate_inputs()
    args = module._build_args(
        REPO_ROOT / "dist" / "windows",
        REPO_ROOT / "build" / "windows",
        REPO_ROOT / "build" / "windows-spec",
    )
    assert "--onedir" in args
    assert "--windowed" in args
    assert "--icon" in args
    assert any("docs/images/logo.ico" in value for value in args)
    assert any("web/dist" in value and "liwechat/static" in value for value in args)
    assert any("ios_msg_dict_5.zdict" in value and "liwechat/media/dicts" in value for value in args)
    assert str(REPO_ROOT / "scripts" / "windows_launcher.py") in args


def test_windows_build_check_command_succeeds() -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--check"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "PyInstaller inputs are valid." in result.stdout
