"""macOS platform adapter (container discovery, APFS CoW cloning, Mach VM key scan)."""

from __future__ import annotations

import ctypes
import re
import shutil
import subprocess
import sys
from pathlib import Path

from .base import (
    AccountLayout,
    KeyExtractionError,
    PlatformAdapter,
    SandboxPermissionError,
    discover_v3_in_root,
    discover_v4_in_root,
)

MAC_CONTAINER = Path("~/Library/Containers/com.tencent.xinWeChat/Data").expanduser()
MAC_V4_ROOT = MAC_CONTAINER / "Documents" / "xwechat_files"
MAC_V3_ROOT = MAC_CONTAINER / "Library" / "Application Support" / "com.tencent.xinWeChat"
WECHAT_PROCESS_NAMES = ("WeChat", "微信", "Weixin")
KEY_LITERAL_RE = re.compile(rb"x'[0-9a-fA-F]{96}'")

# Mach VM constants
_KERN_SUCCESS = 0
_VM_PROT_READ = 0x1
_VM_REGION_SUBMAP_INFO_COUNT_64 = 19
_MAX_REGION_BYTES = 256 * 1024 * 1024
_TOTAL_SCAN_BUDGET = 4 * 1024 * 1024 * 1024
_KEY_LITERAL_BYTES = 99


class MacOSPlatformAdapter(PlatformAdapter):
    """macOS adapter supporting WeChat 4.x and 3.x."""

    def discover_accounts(self, custom_root: Path | None = None) -> list[AccountLayout]:
        if custom_root is not None:
            root = Path(custom_root).expanduser().resolve()
            v4 = discover_v4_in_root(root)
            if v4:
                return v4
            return discover_v3_in_root(root)

        found: list[AccountLayout] = []
        perm_error: SandboxPermissionError | None = None

        for fn, root in (
            (discover_v4_in_root, MAC_V4_ROOT),
            (discover_v3_in_root, MAC_V3_ROOT),
        ):
            try:
                found.extend(fn(root))
            except SandboxPermissionError as exc:
                perm_error = exc

        if not found and perm_error is not None:
            raise perm_error
        return found

    def find_wechat_pid(self) -> int | None:
        if sys.platform != "darwin":
            return None
        candidates = [["pgrep", "-x", name] for name in WECHAT_PROCESS_NAMES]
        candidates.append(["pgrep", "-f", "/WeChat.app/Contents/MacOS"])
        candidates.append(["pgrep", "-f", "/WeChat_liwechat_temp.app/Contents/MacOS"])
        for argv in candidates:
            try:
                out = subprocess.run(argv, capture_output=True, text=True, check=False).stdout
            except (OSError, ValueError):
                continue
            for line in out.split():
                line = line.strip()
                if line.isdigit():
                    return int(line)
        return None

    def clone_file(self, src: Path, dst: Path) -> None:
        """Clone via APFS Copy-on-Write (``cp -c``), falling back to ``shutil.copy2``."""
        dst.parent.mkdir(parents=True, exist_ok=True)
        if sys.platform == "darwin":
            res = subprocess.run(
                ["cp", "-c", str(src), str(dst)],
                capture_output=True,
                check=False,
            )
            if res.returncode == 0 and dst.exists():
                return
        shutil.copy2(src, dst)

    def extract_db_keys(self, pid: int | None = None) -> dict[str, str]:
        if sys.platform != "darwin":
            raise KeyExtractionError("Mach VM memory scan is only supported on macOS.")

        target_pid = pid if pid is not None else self.find_wechat_pid()
        if target_pid is None:
            raise KeyExtractionError(
                "No running WeChat process found. Launch and log in to WeChat, or pass --keys <keys.json>."
            )

        libc = _load_libsystem()
        mach_port_t = ctypes.c_uint
        mach_vm_address_t = ctypes.c_uint64
        mach_vm_size_t = ctypes.c_uint64
        natural_t = ctypes.c_uint

        self_task = libc.mach_task_self()
        target_task = mach_port_t(0)
        rc = libc.task_for_pid(self_task, ctypes.c_int(target_pid), ctypes.byref(target_task))
        if rc != _KERN_SUCCESS or target_task.value == 0:
            raise KeyExtractionError(
                f"task_for_pid failed (pid={target_pid}, kern_return={rc}).\n"
                "macOS Hardened Runtime blocks reading WeChat memory by default.\n"
                "Options:\n"
                "  1) Provide an already-extracted keys file via: liwechat sync --keys /path/to/keys.json\n"
                "  2) Run on a user-managed ad-hoc signed copy of WeChat.app with sudo "
                "(liwechat never modifies /Applications/WeChat.app automatically)."
            )

        found: dict[str, str] = {}
        address = mach_vm_address_t(0)
        size = mach_vm_size_t(0)
        depth = natural_t(0)
        total_read = 0

        while total_read < _TOTAL_SCAN_BUDGET:
            info = (natural_t * _VM_REGION_SUBMAP_INFO_COUNT_64)()
            count = ctypes.c_uint(_VM_REGION_SUBMAP_INFO_COUNT_64)
            depth.value = 0
            rc = libc.mach_vm_region_recurse(
                target_task,
                ctypes.byref(address),
                ctypes.byref(size),
                ctypes.byref(depth),
                ctypes.cast(info, ctypes.c_void_p),
                ctypes.byref(count),
            )
            if rc != _KERN_SUCCESS:
                break

            region_addr = address.value
            region_size = size.value
            readable = bool(info[0] & _VM_PROT_READ)
            if readable and region_size:
                offset = 0
                while offset < region_size and total_read < _TOTAL_SCAN_BUDGET:
                    read_size = min(region_size - offset, _MAX_REGION_BYTES)
                    chunk = _read_vm_region(libc, target_task, region_addr + offset, read_size)
                    if not chunk:
                        break
                    total_read += len(chunk)
                    for match in KEY_LITERAL_RE.finditer(chunk):
                        text = match.group(0)[2:-1].decode("ascii").lower()
                        if len(text) == 96:
                            found.setdefault(text[64:], text[:64])
                    if read_size < _MAX_REGION_BYTES:
                        break
                    offset += _MAX_REGION_BYTES - _KEY_LITERAL_BYTES

            address.value = region_addr + (region_size if region_size else 1)
            if address.value <= region_addr:
                break

        return found


def _load_libsystem() -> ctypes.CDLL:
    kern_return_t = ctypes.c_int
    mach_port_t = ctypes.c_uint
    mach_vm_address_t = ctypes.c_uint64
    mach_vm_size_t = ctypes.c_uint64
    natural_t = ctypes.c_uint

    libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    libc.mach_task_self.restype = mach_port_t
    libc.mach_task_self.argtypes = []
    libc.task_for_pid.restype = kern_return_t
    libc.task_for_pid.argtypes = [mach_port_t, ctypes.c_int, ctypes.POINTER(mach_port_t)]
    libc.mach_vm_region_recurse.restype = kern_return_t
    libc.mach_vm_region_recurse.argtypes = [
        mach_port_t,
        ctypes.POINTER(mach_vm_address_t),
        ctypes.POINTER(mach_vm_size_t),
        ctypes.POINTER(natural_t),
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint),
    ]
    libc.mach_vm_read_overwrite.restype = kern_return_t
    libc.mach_vm_read_overwrite.argtypes = [
        mach_port_t,
        mach_vm_address_t,
        mach_vm_size_t,
        mach_vm_address_t,
        ctypes.POINTER(mach_vm_size_t),
    ]
    return libc


def _read_vm_region(libc: ctypes.CDLL, task: int, addr: int, size: int) -> bytes:
    buf = ctypes.create_string_buffer(size)
    outsize = ctypes.c_uint64(0)
    rc = libc.mach_vm_read_overwrite(
        task,
        ctypes.c_uint64(addr),
        ctypes.c_uint64(size),
        ctypes.c_uint64(ctypes.addressof(buf)),
        ctypes.byref(outsize),
    )
    if rc != _KERN_SUCCESS or outsize.value == 0:
        return b""
    return buf.raw[: outsize.value]
