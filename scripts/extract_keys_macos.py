#!/usr/bin/env python3
"""Standalone macOS WeChat DB key extraction helper (Python stdlib only).

Run manually with sudo when needed:
    sudo /usr/bin/python3 scripts/extract_keys_macos.py

Safety notes:
- Strictly read-only with respect to WeChat's data files.
- Never modifies or re-signs ``/Applications/WeChat.app`` automatically.
- Writes extracted keys to ``~/.liwechat/keys.json`` and restores file
  ownership back to ``SUDO_USER``.
"""

from __future__ import annotations

import ctypes
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

KEY_LITERAL_RE = re.compile(rb"x'[0-9a-fA-F]{96}'")
KERN_SUCCESS = 0
VM_PROT_READ = 0x1
VM_REGION_SUBMAP_INFO_COUNT_64 = 19
MAX_REGION_BYTES = 256 * 1024 * 1024
TOTAL_SCAN_BUDGET = 4 * 1024 * 1024 * 1024
KEY_LITERAL_BYTES = 99
WECHAT_NAMES = ("WeChat", "微信", "Weixin")


def _target_home() -> Path:
    su = os.environ.get("SUDO_USER")
    if su:
        try:
            import pwd

            return Path(pwd.getpwnam(su).pw_dir)
        except Exception:
            pass
    return Path.home()


def _chown_back(path: Path) -> None:
    if os.geteuid() != 0:
        return
    su = os.environ.get("SUDO_USER")
    if not su:
        return
    try:
        import pwd

        pw = pwd.getpwnam(su)
        os.chown(path, pw.pw_uid, pw.pw_gid)
        os.chown(path.parent, pw.pw_uid, pw.pw_gid)
    except Exception:
        pass


def _find_pid() -> int | None:
    patterns = [
        *[["pgrep", "-x", n] for n in WECHAT_NAMES],
        ["pgrep", "-f", "/WeChat.app/Contents/MacOS"],
        ["pgrep", "-f", "/WeChat_liwechat_temp.app/Contents/MacOS"],
    ]
    for argv in patterns:
        out = subprocess.run(argv, capture_output=True, text=True, check=False).stdout
        for line in out.split():
            if line.isdigit():
                return int(line)
    return None


def _derive_image_key(home: Path) -> tuple[str | None, int | None]:
    v4_root = home / "Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files"
    if not v4_root.is_dir():
        return None, None
    for entry in sorted(v4_root.iterdir()):
        if not entry.is_dir() or not (entry / "db_storage" / "message").is_dir():
            continue
        suffix = entry.name.rsplit("_", 1)[1] if "_" in entry.name else ""
        wxid = entry.name.rsplit("_", 1)[0] if "_" in entry.name else entry.name
        pat = str(v4_root / ".." / "app_data" / "**" / "kvcomm" / "key_*_*.statistic")
        for f in glob.glob(pat, recursive=True):
            m = re.search(r"key_(\d+)_", os.path.basename(f))
            if not m:
                continue
            uin = int(m.group(1))
            if not suffix or hashlib.md5(str(uin).encode()).hexdigest()[:4] == suffix:
                return hashlib.md5(f"{uin}{wxid}".encode()).hexdigest()[:16], uin & 0xFF
    return None, None


def _scan_mem(pid: int) -> dict[str, str]:
    libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    mach_port_t = ctypes.c_uint
    mach_vm_address_t = ctypes.c_uint64
    mach_vm_size_t = ctypes.c_uint64
    natural_t = ctypes.c_uint

    libc.mach_task_self.restype = mach_port_t
    libc.mach_task_self.argtypes = []
    libc.task_for_pid.restype = ctypes.c_int
    libc.task_for_pid.argtypes = [mach_port_t, ctypes.c_int, ctypes.POINTER(mach_port_t)]
    libc.mach_vm_region_recurse.restype = ctypes.c_int
    libc.mach_vm_region_recurse.argtypes = [
        mach_port_t,
        ctypes.POINTER(mach_vm_address_t),
        ctypes.POINTER(mach_vm_size_t),
        ctypes.POINTER(natural_t),
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint),
    ]
    libc.mach_vm_read_overwrite.restype = ctypes.c_int
    libc.mach_vm_read_overwrite.argtypes = [
        mach_port_t,
        mach_vm_address_t,
        mach_vm_size_t,
        mach_vm_address_t,
        ctypes.POINTER(mach_vm_size_t),
    ]

    task = mach_port_t(0)
    rc = libc.task_for_pid(libc.mach_task_self(), ctypes.c_int(pid), ctypes.byref(task))
    if rc != KERN_SUCCESS or task.value == 0:
        raise RuntimeError(
            f"task_for_pid 失败 (pid={pid}, rc={rc})。\n"
            "macOS Hardened Runtime 默认阻止读取官方签名进程内存。\n"
            "说明：本脚本不会自动修改 /Applications/WeChat.app。\n"
            "如需继续，请自行在确认风险后使用 ad-hoc 签名的副本或传入已有的 keys.json。"
        )

    found: dict[str, str] = {}
    addr = mach_vm_address_t(0)
    size = mach_vm_size_t(0)
    depth = natural_t(0)
    total_read = 0
    while total_read < TOTAL_SCAN_BUDGET:
        info = (natural_t * VM_REGION_SUBMAP_INFO_COUNT_64)()
        count = ctypes.c_uint(VM_REGION_SUBMAP_INFO_COUNT_64)
        depth.value = 0
        if (
            libc.mach_vm_region_recurse(
                task, ctypes.byref(addr), ctypes.byref(size), ctypes.byref(depth), ctypes.cast(info, ctypes.c_void_p), ctypes.byref(count)
            )
            != KERN_SUCCESS
        ):
            break
        r_addr, r_size = addr.value, size.value
        if (info[0] & VM_PROT_READ) and r_size:
            offset = 0
            while offset < r_size and total_read < TOTAL_SCAN_BUDGET:
                to_read = min(r_size - offset, MAX_REGION_BYTES)
                buf = ctypes.create_string_buffer(to_read)
                outsize = ctypes.c_uint64(0)
                rc = libc.mach_vm_read_overwrite(
                    task,
                    ctypes.c_uint64(r_addr + offset),
                    ctypes.c_uint64(to_read),
                    ctypes.c_uint64(ctypes.addressof(buf)),
                    ctypes.byref(outsize),
                )
                if rc != KERN_SUCCESS or outsize.value == 0:
                    break
                chunk = buf.raw[: outsize.value]
                total_read += len(chunk)
                for m in KEY_LITERAL_RE.finditer(chunk):
                    txt = m.group(0)[2:-1].decode("ascii").lower()
                    if len(txt) == 96:
                        found.setdefault(txt[64:], txt[:64])
                if to_read < MAX_REGION_BYTES:
                    break
                offset += MAX_REGION_BYTES - KEY_LITERAL_BYTES
        addr.value = r_addr + (r_size if r_size else 1)
        if addr.value <= r_addr:
            break
    return found


def main() -> int:
    if sys.platform != "darwin":
        print("✗ 此脚本仅支持 macOS。")
        return 1
    pid = _find_pid()
    if not pid:
        print("✗ 未检测到运行中的微信进程，请先打开并登录微信。")
        return 1
    print(f"• 检测到微信进程 pid={pid}")
    try:
        keys = _scan_mem(pid)
    except Exception as exc:
        print(f"✗ {exc}")
        return 2

    if not keys:
        print("✗ 未扫描到数据库密钥，请确认微信已登录并浏览过聊天记录。")
        return 3

    home = _target_home()
    out_file = home / ".liwechat" / "keys.json"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    ik, xb = _derive_image_key(home)
    if ik:
        keys["_image_aes"] = ik
        if xb is not None:
            keys["_image_xor"] = str(xb)
    out_file.write_text(json.dumps(keys, indent=2, sort_keys=True), encoding="utf-8")
    _chown_back(out_file)
    db_keys = len([k for k in keys if not k.startswith("_")])
    print(f"✓ 已提取 {db_keys} 个数据库密钥 -> {out_file}")
    if ik:
        print("✓ 已离线推导图片 V2 密钥")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
