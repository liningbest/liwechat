"""One-click installation & status checks for CLI, Agent Skills, MCP clients, and optional extras."""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from .mcp_server import McpServer, build_mcp_client_config

SKILL_TARGETS: list[dict[str, str]] = [
    {
        "id": "agents",
        "name": "通用 Agent Skills",
        "description": "Antigravity / Codex / Pi 等通用技能目录",
        "parent": ".agents",
        "rel": "skills/liwechat/SKILL.md",
    },
    {
        "id": "claude_code",
        "name": "Claude Code",
        "description": "Claude Code 终端 Agent 技能目录",
        "parent": ".claude",
        "rel": "skills/liwechat/SKILL.md",
    },
    {
        "id": "cursor",
        "name": "Cursor",
        "description": "Cursor Agent 技能目录",
        "parent": ".cursor",
        "rel": "skills/liwechat/SKILL.md",
    },
]

MCP_CLIENTS: list[dict[str, str]] = [
    {
        "id": "claude_desktop",
        "name": "Claude Desktop",
        "detect_dir": "Library/Application Support/Claude",
        "config_rel": "Library/Application Support/Claude/claude_desktop_config.json",
    },
    {
        "id": "cursor",
        "name": "Cursor",
        "detect_dir": ".cursor",
        "config_rel": ".cursor/mcp.json",
    },
    {
        "id": "antigravity",
        "name": "Antigravity",
        "detect_dir": ".gemini/antigravity",
        "config_rel": ".gemini/antigravity/mcp_config.json",
    },
]

_INSTALL_EXTRAS = ("voice", "media")
_JOB_LOCK = threading.Lock()
_INSTALL_JOB: dict[str, Any] = {
    "status": "idle",
    "extra": None,
    "log": [],
    "error": None,
    "started_at": None,
    "finished_at": None,
}


def default_repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _resolve_repo_root(repo_root: Path | None) -> Path:
    return Path(repo_root).expanduser().resolve() if repo_root is not None else default_repo_root()


def _resolve_home_dir(home_dir: Path | None) -> Path:
    return Path(home_dir).expanduser().resolve() if home_dir is not None else Path.home().resolve()


def _shell_rc_path(home_dir: Path) -> Path:
    return home_dir / (".zshrc" if sys.platform == "darwin" else ".bashrc")


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _is_dir_in_path(target_dir: Path, home_dir: Path) -> bool:
    target_str = str(target_dir.resolve())
    raw_target = str(target_dir)
    path_env = os.environ.get("PATH", "")
    for entry in path_env.split(os.pathsep):
        if not entry:
            continue
        expanded = str(Path(entry).expanduser())
        if expanded == target_str or expanded == raw_target:
            return True
        try:
            if Path(entry).expanduser().resolve() == target_dir.resolve():
                return True
        except OSError:
            continue

    candidates = [home_dir / ".zshrc", home_dir / ".bash_profile", home_dir / ".bashrc"]
    markers = ("~/.local/bin", "$HOME/.local/bin", raw_target, target_str)
    for rc in candidates:
        if not rc.is_file():
            continue
        try:
            text = rc.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if "PATH" in stripped and any(m in stripped for m in markers):
                return True
    return False


def _symlink_points_to(link_path: Path, expected_target: Path) -> bool:
    if not link_path.is_symlink():
        return False
    try:
        return link_path.resolve() == expected_target.resolve()
    except OSError:
        return False


def find_uv_binary(home_dir: Path | None = None) -> str | None:
    which_uv = shutil.which("uv")
    if which_uv:
        return which_uv
    home = _resolve_home_dir(home_dir)
    candidates = [
        home / ".local" / "bin" / "uv",
        home / ".cargo" / "bin" / "uv",
        Path("/opt/homebrew/bin/uv"),
        Path("/usr/local/bin/uv"),
    ]
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


# ------------------------------------------------------------------ #
# Global CLI management
# ------------------------------------------------------------------ #
def get_cli_status(repo_root: Path | None = None, home_dir: Path | None = None) -> dict[str, Any]:
    repo = _resolve_repo_root(repo_root)
    home = _resolve_home_dir(home_dir)
    source_path = repo / ".venv" / "bin" / "liwechat"
    target_path = home / ".local" / "bin" / "liwechat"
    is_symlink = target_path.is_symlink()
    exists = is_symlink or target_path.exists()
    points_to_current = _symlink_points_to(target_path, source_path) if is_symlink else False
    if not points_to_current and exists and source_path.exists():
        try:
            points_to_current = target_path.resolve() == source_path.resolve()
        except OSError:
            points_to_current = False

    return {
        "source_path": str(source_path),
        "target_path": str(target_path),
        "source_exists": source_path.is_file(),
        "installed": exists,
        "is_symlink": is_symlink,
        "points_to_current": points_to_current,
        "bin_dir_in_path": _is_dir_in_path(target_path.parent, home),
        "shell_rc_path": str(_shell_rc_path(home)),
    }


def install_cli(
    repo_root: Path | None = None,
    home_dir: Path | None = None,
    ensure_shell_path: bool = True,
) -> dict[str, Any]:
    repo = _resolve_repo_root(repo_root)
    home = _resolve_home_dir(home_dir)
    source_path = repo / ".venv" / "bin" / "liwechat"
    target_path = home / ".local" / "bin" / "liwechat"

    if not source_path.is_file():
        raise FileNotFoundError(f"未找到虚拟环境中的 CLI 可执行文件：{source_path}")

    target_path.parent.mkdir(parents=True, exist_ok=True)
    if target_path.is_symlink():
        target_path.unlink()
    elif target_path.exists():
        try:
            same_file = target_path.resolve() == source_path.resolve()
        except OSError:
            same_file = False
        if not same_file:
            raise RuntimeError(
                f"目标路径已存在非软链文件，为安全起见未覆盖：{target_path}"
            )
    if not target_path.exists() and not target_path.is_symlink():
        target_path.symlink_to(source_path)

    shell_rc_updated = False
    if ensure_shell_path and not _is_dir_in_path(target_path.parent, home):
        rc_path = _shell_rc_path(home)
        existing = rc_path.read_text(encoding="utf-8", errors="ignore") if rc_path.is_file() else ""
        addition = '\n# Added by LiWeChat CLI\nexport PATH="$HOME/.local/bin:$PATH"\n'
        _atomic_write_text(rc_path, existing + addition)
        shell_rc_updated = True

    status = get_cli_status(repo_root=repo, home_dir=home)
    status["shell_rc_updated"] = shell_rc_updated
    return status


def uninstall_cli(repo_root: Path | None = None, home_dir: Path | None = None) -> dict[str, Any]:
    repo = _resolve_repo_root(repo_root)
    home = _resolve_home_dir(home_dir)
    target_path = home / ".local" / "bin" / "liwechat"

    if target_path.is_symlink():
        target_path.unlink()
    elif target_path.exists():
        raise RuntimeError(
            f"目标路径不是软链，为安全起见未删除：{target_path}"
        )

    return get_cli_status(repo_root=repo, home_dir=home)


def test_cli(
    vault_dir: Path | str,
    repo_root: Path | None = None,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    status = get_cli_status(repo_root=repo_root, home_dir=home_dir)
    exe = status["target_path"] if status["installed"] else status["source_path"]
    if not Path(exe).exists():
        raise FileNotFoundError(f"未找到可执行的 liwechat：{exe}")

    resolved_vault = str(Path(vault_dir).expanduser().resolve())
    proc = subprocess.run(
        [str(exe), "stats", "--vault", resolved_vault, "--json"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    stats = None
    if proc.returncode == 0:
        try:
            stats = json.loads(proc.stdout)
        except ValueError:
            stats = None
    return {
        "ok": proc.returncode == 0 and stats is not None,
        "executable": str(exe),
        "exit_code": proc.returncode,
        "stats": stats,
        "stderr": (proc.stderr or "").strip(),
    }


# ------------------------------------------------------------------ #
# Agent Skills (SKILL.md) management
# ------------------------------------------------------------------ #
def _get_skill_target(target_id: str) -> dict[str, str]:
    for item in SKILL_TARGETS:
        if item["id"] == target_id:
            return item
    raise ValueError(f"未知的 Skill 目标：{target_id}")


def get_skills_status(repo_root: Path | None = None, home_dir: Path | None = None) -> dict[str, Any]:
    repo = _resolve_repo_root(repo_root)
    home = _resolve_home_dir(home_dir)
    source_path = repo / "SKILL.md"
    targets: list[dict[str, Any]] = []

    for item in SKILL_TARGETS:
        parent_dir = home / item["parent"]
        target_path = parent_dir / item["rel"]
        is_symlink = target_path.is_symlink()
        exists = is_symlink or target_path.exists()
        points_to_current = _symlink_points_to(target_path, source_path) if is_symlink else False
        if not points_to_current and exists and not is_symlink and source_path.is_file():
            try:
                points_to_current = target_path.read_bytes() == source_path.read_bytes()
            except OSError:
                points_to_current = False

        targets.append(
            {
                "id": item["id"],
                "name": item["name"],
                "description": item["description"],
                "target_path": str(target_path),
                "detected": parent_dir.is_dir(),
                "installed": exists,
                "points_to_current": points_to_current,
            }
        )

    return {
        "source_path": str(source_path),
        "source_exists": source_path.is_file(),
        "targets": targets,
    }


def install_skill(
    target_id: str,
    repo_root: Path | None = None,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    repo = _resolve_repo_root(repo_root)
    home = _resolve_home_dir(home_dir)
    spec = _get_skill_target(target_id)
    source_path = repo / "SKILL.md"
    if not source_path.is_file():
        raise FileNotFoundError(f"未找到源 SKILL.md：{source_path}")

    target_path = home / spec["parent"] / spec["rel"]
    target_path.parent.mkdir(parents=True, exist_ok=True)

    if target_path.is_symlink():
        target_path.unlink()
    elif target_path.exists():
        if target_path.read_bytes() == source_path.read_bytes():
            return get_skills_status(repo_root=repo, home_dir=home)
        raise RuntimeError(
            f"目标路径已存在不同内容的非软链文件，未覆盖：{target_path}"
        )

    target_path.symlink_to(source_path)
    return get_skills_status(repo_root=repo, home_dir=home)


def uninstall_skill(
    target_id: str,
    repo_root: Path | None = None,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    repo = _resolve_repo_root(repo_root)
    home = _resolve_home_dir(home_dir)
    spec = _get_skill_target(target_id)
    target_path = home / spec["parent"] / spec["rel"]

    if target_path.is_symlink():
        target_path.unlink()
    elif target_path.exists():
        raise RuntimeError(
            f"目标路径不是软链，为安全起见未删除：{target_path}"
        )

    skill_dir = target_path.parent
    try:
        if skill_dir.is_dir() and not any(skill_dir.iterdir()):
            skill_dir.rmdir()
    except OSError:
        pass

    return get_skills_status(repo_root=repo, home_dir=home)


def install_all_detected_skills(
    repo_root: Path | None = None,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    repo = _resolve_repo_root(repo_root)
    home = _resolve_home_dir(home_dir)
    before = get_skills_status(repo_root=repo, home_dir=home)
    target_ids = [t["id"] for t in before["targets"] if t["detected"]]
    if not target_ids:
        target_ids = ["agents"]
    for tid in target_ids:
        install_skill(tid, repo_root=repo, home_dir=home)
    after = get_skills_status(repo_root=repo, home_dir=home)
    after["installed_ids"] = target_ids
    return after


# ------------------------------------------------------------------ #
# MCP Client Auto-Configuration
# ------------------------------------------------------------------ #
def _get_mcp_client_spec(client_id: str) -> dict[str, str]:
    for item in MCP_CLIENTS:
        if item["id"] == client_id:
            return item
    raise ValueError(f"未知的 MCP 客户端：{client_id}")


def get_mcp_clients_status(
    vault_dir: Path | str,
    repo_root: Path | None = None,
    home_dir: Path | None = None,
) -> list[dict[str, Any]]:
    repo = _resolve_repo_root(repo_root)
    home = _resolve_home_dir(home_dir)
    expected = build_mcp_client_config(vault_dir, repo_root=repo)["mcpServers"]["liwechat"]
    results: list[dict[str, Any]] = []

    for item in MCP_CLIENTS:
        detect_dir = home / item["detect_dir"]
        config_path = home / item["config_rel"]
        file_exists = config_path.is_file()
        installed = False
        up_to_date = False
        parse_error: str | None = None
        current_entry: Any = None

        if file_exists:
            try:
                raw = config_path.read_text(encoding="utf-8")
                data = json.loads(raw) if raw.strip() else {}
                if not isinstance(data, dict):
                    parse_error = "配置文件根节点不是 JSON 对象"
                else:
                    servers = data.get("mcpServers")
                    if isinstance(servers, dict) and "liwechat" in servers:
                        installed = True
                        current_entry = servers["liwechat"]
                        up_to_date = current_entry == expected
            except ValueError as exc:
                parse_error = f"JSON 解析失败：{exc}"
            except OSError as exc:
                parse_error = f"读取失败：{exc}"

        results.append(
            {
                "id": item["id"],
                "name": item["name"],
                "config_path": str(config_path),
                "detected": detect_dir.is_dir() or file_exists,
                "file_exists": file_exists,
                "installed": installed,
                "up_to_date": up_to_date,
                "parse_error": parse_error,
                "current_entry": current_entry,
            }
        )
    return results


def install_mcp_client(
    client_id: str,
    vault_dir: Path | str,
    repo_root: Path | None = None,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    repo = _resolve_repo_root(repo_root)
    home = _resolve_home_dir(home_dir)
    spec = _get_mcp_client_spec(client_id)
    config_path = home / spec["config_rel"]
    expected = build_mcp_client_config(vault_dir, repo_root=repo)["mcpServers"]["liwechat"]

    backup_path: str | None = None
    data: dict[str, Any] = {}
    if config_path.is_file():
        raw = config_path.read_text(encoding="utf-8")
        if raw.strip():
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError(f"配置文件根节点不是 JSON 对象：{config_path}")
            data = parsed
        bak = config_path.with_name(f"{config_path.name}.liwechat.bak")
        shutil.copy2(config_path, bak)
        backup_path = str(bak)

    servers = data.get("mcpServers")
    if servers is None:
        servers = {}
    elif not isinstance(servers, dict):
        raise ValueError(f"配置文件中的 mcpServers 不是对象：{config_path}")
    servers["liwechat"] = expected
    data["mcpServers"] = servers

    _atomic_write_text(config_path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return {
        "client_id": client_id,
        "config_path": str(config_path),
        "backup_path": backup_path,
        "installed": True,
        "up_to_date": True,
    }


def uninstall_mcp_client(
    client_id: str,
    vault_dir: Path | str,
    repo_root: Path | None = None,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    _ = vault_dir
    _ = repo_root
    home = _resolve_home_dir(home_dir)
    spec = _get_mcp_client_spec(client_id)
    config_path = home / spec["config_rel"]

    backup_path: str | None = None
    if config_path.is_file():
        raw = config_path.read_text(encoding="utf-8")
        if raw.strip():
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError(f"配置文件根节点不是 JSON 对象：{config_path}")
            servers = data.get("mcpServers")
            if isinstance(servers, dict) and "liwechat" in servers:
                bak = config_path.with_name(f"{config_path.name}.liwechat.bak")
                shutil.copy2(config_path, bak)
                backup_path = str(bak)
                del servers["liwechat"]
                data["mcpServers"] = servers
                _atomic_write_text(config_path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")

    return {
        "client_id": client_id,
        "config_path": str(config_path),
        "backup_path": backup_path,
        "installed": False,
        "up_to_date": False,
    }


def test_mcp_server(vault_dir: Path | str) -> dict[str, Any]:
    server = McpServer(vault_dir)
    init_resp = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    tools_resp = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    call_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "get_vault_stats", "arguments": {}},
        }
    )
    res_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "resources/read",
            "params": {"uri": "liwechat://stats"},
        }
    )

    for resp in (init_resp, tools_resp, call_resp, res_resp):
        if not resp or "error" in resp:
            err_msg = (resp or {}).get("error", {}).get("message", "Unknown MCP error")
            return {"ok": False, "error": err_msg, "protocol_version": None, "tool_count": 0, "tools": [], "stats": None}

    tools = tools_resp["result"].get("tools", [])
    stats_text = call_resp["result"]["content"][0]["text"]
    stats = json.loads(stats_text)
    return {
        "ok": True,
        "protocol_version": init_resp["result"].get("protocolVersion"),
        "tool_count": len(tools),
        "tools": [t["name"] for t in tools],
        "stats": stats,
    }


# ------------------------------------------------------------------ #
# Optional Extensions & Background Installer
# ------------------------------------------------------------------ #
def _snapshot_install_job() -> dict[str, Any]:
    with _JOB_LOCK:
        return {
            "status": _INSTALL_JOB["status"],
            "extra": _INSTALL_JOB["extra"],
            "log": list(_INSTALL_JOB["log"]),
            "error": _INSTALL_JOB["error"],
            "started_at": _INSTALL_JOB["started_at"],
            "finished_at": _INSTALL_JOB["finished_at"],
        }


def get_extensions_status(home_dir: Path | None = None) -> dict[str, Any]:
    importlib.invalidate_caches()
    has_vision = importlib.util.find_spec("Vision") is not None
    has_pypdf = importlib.util.find_spec("pypdf") is not None
    has_whisper = importlib.util.find_spec("faster_whisper") is not None
    has_media = (
        importlib.util.find_spec("pysilk") is not None
        and importlib.util.find_spec("av") is not None
    )

    items = [
        {
            "id": "vision_ocr",
            "name": "Apple Vision OCR",
            "description": "macOS 原生神经网络图片文字识别（零下载模型）",
            "builtin": True,
            "installed": has_vision,
            "extra": None,
            "command": None,
        },
        {
            "id": "doc_index",
            "name": "PDF/Office 文档解析",
            "description": "PDF / DOCX / XLSX / TXT / MD 正文提取与全文索引",
            "builtin": True,
            "installed": has_pypdf,
            "extra": None,
            "command": None,
        },
        {
            "id": "voice",
            "name": "Whisper 语音转文字",
            "description": "基于 faster-whisper 的离线中文语音转写",
            "builtin": False,
            "installed": has_whisper,
            "extra": "voice",
            "command": "uv sync --inexact --extra voice",
        },
        {
            "id": "media",
            "name": "SILK 微信语音解码",
            "description": "基于 silk-python 与 PyAV 的微信音频/视频解码",
            "builtin": False,
            "installed": has_media,
            "extra": "media",
            "command": "uv sync --inexact --extra media",
        },
    ]

    return {
        "items": items,
        "uv_path": find_uv_binary(home_dir),
        "install_job": _snapshot_install_job(),
    }


def start_extension_install(
    extra: str,
    repo_root: Path | None = None,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    if extra not in _INSTALL_EXTRAS:
        raise ValueError(f"不支持的扩展名：{extra}（仅支持 {', '.join(_INSTALL_EXTRAS)}）")
    uv_path = find_uv_binary(home_dir)
    if not uv_path:
        raise RuntimeError("未检测到 uv 命令，请先安装 uv 后再一键安装可选扩展。")
    repo = _resolve_repo_root(repo_root)

    with _JOB_LOCK:
        if _INSTALL_JOB["status"] == "running":
            if _INSTALL_JOB["extra"] == extra:
                return dict(_INSTALL_JOB, log=list(_INSTALL_JOB["log"]))
            raise RuntimeError(f"当前正在安装扩展 {_INSTALL_JOB['extra']}，请等待完成后重试。")
        _INSTALL_JOB["status"] = "running"
        _INSTALL_JOB["extra"] = extra
        _INSTALL_JOB["log"] = [f"$ {uv_path} sync --inexact --extra {extra}"]
        _INSTALL_JOB["error"] = None
        _INSTALL_JOB["started_at"] = int(time.time())
        _INSTALL_JOB["finished_at"] = None
        snap = dict(_INSTALL_JOB, log=list(_INSTALL_JOB["log"]))

    def _worker() -> None:
        try:
            proc = subprocess.Popen(
                [uv_path, "sync", "--inexact", "--extra", extra],
                cwd=str(repo),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            assert proc.stdout is not None
            for line in proc.stdout:
                cleaned = line.rstrip("\r\n")
                if not cleaned:
                    continue
                with _JOB_LOCK:
                    _INSTALL_JOB["log"].append(cleaned)
                    if len(_INSTALL_JOB["log"]) > 60:
                        _INSTALL_JOB["log"] = _INSTALL_JOB["log"][-60:]
            rc = proc.wait()
            importlib.invalidate_caches()
            with _JOB_LOCK:
                if rc == 0:
                    _INSTALL_JOB["status"] = "ok"
                    _INSTALL_JOB["error"] = None
                else:
                    _INSTALL_JOB["status"] = "error"
                    _INSTALL_JOB["error"] = f"安装失败（退出码 {rc}），请查看上方日志。"
                _INSTALL_JOB["finished_at"] = int(time.time())
        except Exception as exc:
            with _JOB_LOCK:
                _INSTALL_JOB["status"] = "error"
                _INSTALL_JOB["error"] = str(exc)
                _INSTALL_JOB["finished_at"] = int(time.time())

    thread = threading.Thread(target=_worker, name=f"liwechat-install-{extra}", daemon=True)
    thread.start()
    return snap


# ------------------------------------------------------------------ #
# Combined helpers
# ------------------------------------------------------------------ #
def get_all_integrations_status(
    vault_dir: Path | str,
    repo_root: Path | None = None,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    return {
        "cli": get_cli_status(repo_root=repo_root, home_dir=home_dir),
        "skills": get_skills_status(repo_root=repo_root, home_dir=home_dir),
        "mcp_clients": get_mcp_clients_status(vault_dir, repo_root=repo_root, home_dir=home_dir),
        "extensions": get_extensions_status(home_dir=home_dir),
    }


def install_recommended_bundle(
    vault_dir: Path | str,
    repo_root: Path | None = None,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    _ = vault_dir
    cli = install_cli(repo_root=repo_root, home_dir=home_dir)
    skills = install_all_detected_skills(repo_root=repo_root, home_dir=home_dir)
    return {
        "cli": cli,
        "skills": skills,
        "installed_skill_ids": skills.get("installed_ids", []),
    }
