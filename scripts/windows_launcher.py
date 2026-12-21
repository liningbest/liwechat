"""Frozen Windows entry point for the LiWeChat desktop application."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from liwechat.desktop import run_desktop_app


def check_bundle() -> None:
    from liwechat.media.ios_zstd import bundled_ios_dict_path
    from liwechat.server.app import _find_static_dir

    static_dir = _find_static_dir()
    dict_path = bundled_ios_dict_path()
    if static_dir is None or dict_path is None:
        raise RuntimeError("LiWeChat bundle is missing frontend or iOS dictionary resources")
    print(f"static={static_dir}")
    print(f"ios_dict={dict_path}")


def main() -> None:
    if "--check" in sys.argv[1:]:
        check_bundle()
        return
    vault = Path(os.environ.get("LIWECHAT_VAULT", "~/.liwechat/vault")).expanduser()
    run_desktop_app(vault)


if __name__ == "__main__":
    main()
