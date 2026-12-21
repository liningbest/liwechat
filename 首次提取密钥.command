#!/bin/bash
# ============================================================
#  LiWeChat — 首次提取微信数据库密钥向导（SIP 自检 + PBKDF2 Hook）
#  • 绝不修改原版 /Applications/WeChat.app
#  • 自动检测 SIP 状态：开启时给出清晰引导；关闭时保留完整沙盒权限注入 Hook
# ============================================================
cd "$(dirname "$0")" || exit 1
APPDIR="$(pwd)"
KEYS="$HOME/.liwechat/keys.json"
TEMP_APP="/tmp/WeChat_liwechat_temp.app"
TEMP_ENT="$(mktemp /tmp/liwechat_ent.XXXXXX.plist)"
HOOK_LOG="$(mktemp /tmp/liwechat_hook.XXXXXX.log)"
WX_OUT_LOG="$(mktemp /tmp/liwechat_wxout.XXXXXX.log)"
WX_PID=""

echo "============================================================"
echo "   LiWeChat · 首次提取 Mac 微信数据库密钥（安全副本向导）"
echo "============================================================"
echo "本向导全程【不修改】原版 /Applications/WeChat.app。"
echo

cleanup() {
  if [ -n "$WX_PID" ] && kill -0 "$WX_PID" >/dev/null 2>&1; then
    kill "$WX_PID" >/dev/null 2>&1 || true
    sleep 1
    kill -9 "$WX_PID" >/dev/null 2>&1 || true
  fi
  rm -f "$TEMP_ENT" "$HOOK_LOG" "$WX_OUT_LOG"
  if [ -d "$TEMP_APP" ]; then
    echo
    echo "• 正在清理临时副本 $TEMP_APP …"
    rm -rf "$TEMP_APP"
  fi
}
trap cleanup EXIT

# 0) 检测 macOS SIP 状态（微信 4.2.1 强制校验沙盒容器与 TEAM_IDENTIFIER）
SIP_OUT="$(csrutil status 2>/dev/null || true)"
if echo "$SIP_OUT" | grep -qi "enabled"; then
  echo "⚠ 检测到当前 macOS SIP 处于【开启】状态（$SIP_OUT）。"
  echo
  echo "由于微信 4.2.1 强依赖沙盒容器权限，在 SIP 开启状态下系统禁止"
  echo "向自签名副本保留 application-groups 权限，因此无法直接提取密钥。"
  echo
  echo "你有两种选择："
  echo "  1) 【免关 SIP，最推荐（如果你用 iPhone）】"
  echo "     用数据线在「访达」做一次 iPhone 本地备份（不勾选加密），"
  echo "     回到 LiWeChat.app →「备份」→「iPhone 访达本地备份导入」即可！"
  echo
  echo "  2) 【临时关闭 5 分钟 SIP，提完立刻开回】"
  echo "     ① 关机 → 长按电源键进入恢复模式 → 顶部菜单「实用工具 → 终端」"
  echo "     ② 输入:  csrutil disable   然后重启进入系统"
  echo "     ③ 再次双击运行本向导提取 ~/.liwechat/keys.json（只需一次，永久复用）"
  echo "     ④ 拿到密钥后立刻重启进恢复模式输入:  csrutil enable   恢复安全"
  echo
  read -r -p "按回车键关闭窗口…" _
  exit 2
fi

if [ -f "$KEYS" ]; then
  echo "• 检测到已有密钥文件: $KEYS"
  read -r -p "是否重新提取并覆盖？(y/N): " REDO
  case "$REDO" in
    y|Y|yes|YES) ;;
    *) echo "已取消。"; exit 0 ;;
  esac
fi

if [ ! -d "/Applications/WeChat.app" ]; then
  echo "✗ 未找到 /Applications/WeChat.app。"
  read -r -p "按回车关闭…" _
  exit 1
fi

echo "✓ 检测到 SIP 已临时关闭，开始安全副本提取流程（提取完请记得重新开启 SIP）。"
echo

# 1) 确保原版微信已退出
while pgrep -x "WeChat" >/dev/null 2>&1 || pgrep -x "微信" >/dev/null 2>&1; do
  echo "• 检测到微信正在运行，请先完全退出微信（按 ⌘Q）。"
  read -r -p "退出后按回车继续…" _
done

# 2) 创建 APFS 快速克隆副本
rm -rf "$TEMP_APP"
echo "• 正在创建临时微信副本（APFS 写时复制）…"
if ! cp -cR /Applications/WeChat.app "$TEMP_APP" 2>/dev/null; then
  cp -R /Applications/WeChat.app "$TEMP_APP" || {
    echo "✗ 复制微信副本失败。"
    read -r -p "按回车关闭…" _
    exit 1
  }
fi
xattr -cr "$TEMP_APP" 2>/dev/null || true

# 3) 完整保留原版微信全部 entitlements（含 app-sandbox + application-groups）并追加注入权限
echo "• 正在保留原版沙盒权限并追加 Hook 权限…"
codesign -d --entitlements :- /Applications/WeChat.app > "$TEMP_ENT" 2>/dev/null || true
/usr/bin/python3 - "$TEMP_ENT" <<'PY'
import plistlib, sys
path = sys.argv[1]
with open(path, "rb") as f:
    raw = f.read()
idx = raw.find(b"<?xml")
data = plistlib.loads(raw[idx:]) if idx >= 0 else {}
data["com.apple.security.get-task-allow"] = True
data["com.apple.security.cs.disable-library-validation"] = True
data["com.apple.security.cs.allow-dyld-environment-variables"] = True
with open(path, "wb") as f:
    plistlib.dump(data, f)
PY

# 4) 编译 PBKDF2 Hook dylib
ARCH="$(uname -m)"
HOOK_DYLIB="$TEMP_APP/Contents/Frameworks/libwxkeyhook.dylib"
HOOK_OK=0
if command -v clang >/dev/null 2>&1 && [ -f "$APPDIR/scripts/wxkeyhook.c" ]; then
  echo "• 正在编译密钥捕获插件 ($ARCH)…"
  if clang -O2 -arch "$ARCH" -dynamiclib -o "$HOOK_DYLIB" "$APPDIR/scripts/wxkeyhook.c"; then
    if codesign --force --sign - "$HOOK_DYLIB" >/dev/null 2>&1; then
      HOOK_OK=1
    fi
  fi
fi

# 5) 仅对临时副本主程序签名（保留所有嵌套组件原签名，速度极快）
echo "• 正在对【临时副本】主程序做自签名…"
if ! codesign --force --sign - --entitlements "$TEMP_ENT" "$TEMP_APP/Contents/MacOS/WeChat"; then
  echo "✗ 临时副本签名失败。"
  read -r -p "按回车关闭…" _
  exit 1
fi

# 6) 启动临时副本并检测插件注入
echo "• 正在启动临时微信副本，请扫码登录…"
if [ "$HOOK_OK" -eq 1 ]; then
  LIWECHAT_HOOK_LOG="$HOOK_LOG" DYLD_INSERT_LIBRARIES="$HOOK_DYLIB" \
    "$TEMP_APP/Contents/MacOS/WeChat" >"$WX_OUT_LOG" 2>&1 &
else
  "$TEMP_APP/Contents/MacOS/WeChat" >"$WX_OUT_LOG" 2>&1 &
fi
WX_PID=$!

HOOK_LOADED=0
for _ in $(seq 1 16); do
  if ! kill -0 "$WX_PID" >/dev/null 2>&1; then
    echo "✗ 临时微信副本退出过早，日志摘要："
    tail -n 25 "$WX_OUT_LOG" 2>/dev/null || true
    open /Applications/WeChat.app
    read -r -p "按回车键关闭窗口…" _
    exit 1
  fi
  if [ "$HOOK_OK" -eq 1 ] && grep -q "LIWECHAT_HOOK_LOADED" "$HOOK_LOG" 2>/dev/null; then
    HOOK_LOADED=1
    break
  fi
  sleep 0.5
done

osascript -e "tell application \"System Events\" to set frontmost of (first process whose unix id is $WX_PID) to true" >/dev/null 2>&1 || true

echo "✓ 临时微信已启动 (pid=$WX_PID)"
[ "$HOOK_LOADED" -eq 1 ] && echo "✓ 密钥捕获插件已注入，等待登录自动捕获主密钥…"

echo
echo "• 请在临时微信里完成登录（捕获到 rounds=256000 主密钥后会自动继续，或按回车手动继续）…"
while true; do
  if ! kill -0 "$WX_PID" >/dev/null 2>&1; then
    echo "! 临时微信已退出，正在解析已捕获的日志…"
    tail -n 15 "$WX_OUT_LOG" 2>/dev/null || true
    break
  fi
  if [ -s "$HOOK_LOG" ] && grep -q "rounds=256000" "$HOOK_LOG" 2>/dev/null; then
    echo "✓ 已实时捕获到主密钥 PBKDF2 记录！"
    sleep 1
    break
  fi
  if read -r -t 1 _; then
    break
  fi
done

RC=1
if [ "$HOOK_OK" -eq 1 ] && [ -s "$HOOK_LOG" ]; then
  /usr/bin/python3 - "$HOOK_LOG" "$KEYS" <<'PY'
import glob, hashlib, json, os, re, sys
from pathlib import Path

log_path, out_path = sys.argv[1], Path(sys.argv[2])
text = Path(log_path).read_text(encoding="utf-8", errors="replace")

keys = {}
master_pw = None
for line in text.splitlines():
    if not line.startswith("LIWECHAT_PBKDF2 "):
        continue
    kv = dict(item.split("=", 1) for item in line.split()[1:] if "=" in item)
    rounds = int(kv.get("rounds", "0") or "0")
    pwlen = int(kv.get("pwlen", "0") or "0")
    saltlen = int(kv.get("saltlen", "0") or "0")
    pw = kv.get("pw", "").lower()
    salt = kv.get("salt", "").lower()
    dk = kv.get("dk", "").lower()
    if rounds == 256000 and pwlen == 32 and saltlen == 16 and len(pw) == 64:
        master_pw = pw
        if len(salt) == 32 and len(dk) == 64:
            keys[salt] = dk

if not master_pw and not keys:
    sys.exit(10)

if master_pw:
    keys["_master_pw"] = master_pw

home = Path.home()
v4_root = home / "Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files"
if v4_root.is_dir():
    try:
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
                    keys["_image_aes"] = hashlib.md5(f"{uin}{wxid}".encode()).hexdigest()[:16]
                    keys["_image_xor"] = str(uin & 0xFF)
                    break
    except PermissionError:
        pass

out_path.parent.mkdir(parents=True, exist_ok=True)
out_path.write_text(json.dumps(keys, indent=2, sort_keys=True), encoding="utf-8")
os.chmod(out_path, 0o600)
db_cnt = len([k for k in keys if not k.startswith("_")])
print(f"✓ 已捕获主密钥及 {db_cnt} 个分库密钥 -> {out_path}")
if "_image_aes" in keys:
    print("✓ 已离线推导图片 V2 密钥")
PY
  RC=$?
fi

if [ "$RC" -ne 0 ] || [ ! -f "$KEYS" ]; then
  echo "• 尝试回退到内存扫描…"
  sudo /usr/bin/python3 "$APPDIR/scripts/extract_keys_macos.py"
  RC=$?
fi

if [ -n "$WX_PID" ] && kill -0 "$WX_PID" >/dev/null 2>&1; then
  kill "$WX_PID" >/dev/null 2>&1 || true
  sleep 1
  kill -9 "$WX_PID" >/dev/null 2>&1 || true
  WX_PID=""
fi

if [ "$RC" -eq 0 ] && [ -f "$KEYS" ]; then
  echo
  echo "============================================================"
  echo "✓ 密钥提取成功！已保存到: $KEYS"
  echo "⚠ 【重要安全提醒】请立刻重启进恢复模式执行："
  echo "     csrutil enable"
  echo "   重新开启 SIP！主密钥已永久保存，以后同步再也不用关 SIP。"
  echo "============================================================"
  open /Applications/WeChat.app
else
  echo
  echo "✗ 提取未成功（退出码 $RC）。原版微信未被修改，正在重开原版微信…"
  open /Applications/WeChat.app
fi

echo
read -r -p "按回车键关闭窗口…" _
exit "$RC"
