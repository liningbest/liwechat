# LiWeChat

<p align="center">
  <img src="docs/images/logo.svg" alt="LiWeChat Logo" width="128" />
</p>

[![Windows desktop build](https://github.com/liningbest/liwechat/actions/workflows/windows-exe.yml/badge.svg)](https://github.com/liningbest/liwechat/actions/workflows/windows-exe.yml)
[![macOS release](https://github.com/liningbest/liwechat/actions/workflows/macos-release.yml/badge.svg)](https://github.com/liningbest/liwechat/actions/workflows/macos-release.yml)
[![Latest release](https://img.shields.io/github/v/release/liningbest/liwechat?display_name=tag)](https://github.com/liningbest/liwechat/releases)
[![License](https://img.shields.io/github/license/liningbest/liwechat)](LICENSE)

本地优先的微信聊天记录、媒体文件与备份档案管理工具，支持 macOS 桌面微信实时库同步，以及 macOS / Windows 的 iPhone 本地备份导入。

LiWeChat stores the imported data in a local Vault built on SQLite, FTS5, SQLCipher and content-addressed media storage. It provides a local Web UI, desktop app packaging, search, integrity checks and lossless exports. The project is independent and is not affiliated with Tencent or WeChat.

## 适合谁

- 想把微信聊天记录整理成长期可迁移本地档案的人
- 需要从未加密 iPhone 本地备份导入聊天、图片、视频、语音和文件的人
- 需要全文搜索、媒体去重、完整性检查和 HTML / Markdown / CSV / JSON ZIP 导出的人
- 希望通过 MCP 或 CLI Agent 使用本地数据，并保留会话级 AI 隐私边界的人

## 支持范围

| 平台 | 当前支持 | 说明 |
| --- | --- | --- |
| macOS | 桌面微信实时同步、iPhone 备份导入、DMG 发布 | macOS 13+，实时同步需要首次提取数据库密钥 |
| Windows | iPhone 备份导入、便携式 EXE 构建 | 使用 Apple 设备 App 或 iTunes 创建未加密备份，Windows 真机验收仍需继续补充 |
| Linux | 源码级 CLI / Web UI | 不提供桌面微信密钥提取和原生安装包 |

微信官方 4.x `RMFH` 备份包目前用于只读台账和完整性校验。它的正文仍由手机端加密，项目不会声称可以直接解密其中的聊天正文。

## 隐私边界

- 核心导入、解析、索引、搜索和导出在本机完成，默认不上传聊天记录或媒体。
- 未加密 iPhone 备份会被读取并导入到本地 Vault。加密备份会被识别并拒绝导入。
- macOS 实时库密钥保存在 `~/.liwechat/keys.json`，请按本机敏感文件处理。
- MCP 和 CLI Agent 模式使用统一的会话屏蔽策略。只有用户主动配置外部 AI 客户端时，数据才可能离开本机。
- 发布截图、测试夹具和示例数据均使用合成内容，不包含真实聊天、设备 ID、路径或账号信息。

## 核心特性

1. **标准本地档案库（Vault）**：脱离微信版本永久保存。
   - `vault.db`：SQLite + FTS5 全文搜索（支持中文 unigram/bigram、英文、文件名与语音转写文本）。
   - `media/`：按 `SHA-256` 内容寻址去重存储图片、视频、语音与文档文件，转发十次也只占一份磁盘。
2. **官方 `RMFH` 备份包台账**：只读解析微信 4.x 官方 Roam 备份的明文 Protobuf 元数据（备份名、来源设备、包含会话 `wxid`、精确起止时间、文件数、体积），并逐文件快速校验 `RMFH`/`RMFT` 帧完整性。
3. **微信实时库增量同步**：APFS 写时复制克隆快照 → SQLCipher 4/3 解密 → ZSTD 解压 → `.dat` 图片解码（旧版 XOR / V1 / V2 + 可选 `wxgf`→JPEG）→ 幂等去重入库 → 自动销毁临时明文。
4. **本地 Web 管理界面**：三栏聊天浏览、媒体与文件中心（支持按类型/体积筛选、预览下载与一键定位聊天上下文）、全局搜索、备份管理中心、导出工作室、存储与活跃度统计。
5. **多格式导出与无损迁移**：单文件自包含 HTML、含 `assets/` 的网页 ZIP 包（适配大视频/大文件）、Markdown、Excel CSV（`utf-8-sig`）、TXT，以及可无损再导入的 `liwechat_archive_v1` JSON ZIP 归档包。

## 快速开始

需要 Python 3.12+、[`uv`](https://docs.astral.sh/uv/)；如需重新构建前端则需 Node.js + `pnpm`。

### 方式一：macOS 桌面应用 `LiWeChat.app`（推荐）

```bash
uv sync --extra dev --extra media
uv run python scripts/build_macos_app.py
```

完成后直接双击项目根目录的 **`LiWeChat.app`**（独立原生窗口，内置访达文件夹选择框、一键打开系统磁盘权限、一键启动密钥提取向导和一键增量同步）。

### macOS DMG 发版

公开发布时使用 PyInstaller 生成自包含的 `LiWeChat.app`，再创建 DMG。当前 GitHub
Actions 发版工作流使用 ad-hoc 签名，适合直接下载体验；没有 Apple Developer ID
签名和 notarization，因此 macOS 首次打开可能显示开发者验证提示。构建脚本支持传入
Developer ID identity 和 notarization profile，后续可以无缝切换到公证发布。

本机验收可以执行：

```bash
uv sync --extra macos --extra media
cd web && pnpm install && pnpm run build && cd ..
uv run python scripts/build_macos_release.py --check
uv run python scripts/build_macos_release.py
```

产物位于 `dist/macos/LiWeChat-macos-<架构>.dmg`。GitHub Actions 的 `macOS release`
工作流由 `v*` 标签或手动输入 release tag 触发，并上传 Apple Silicon、Intel DMG 和
SHA-256 校验文件。

### 方式二：浏览器界面 / 命令行

```bash
# (可选) 种子化演示数据
uv run liwechat demo

# 启动本地 Web 管理界面（或双击 启动管理界面.command）
uv run liwechat serve

# 或直接启动桌面窗口
uv run liwechat desktop
```

### 方式三：Windows 桌面 EXE

Windows 的 EXE 需要在 Windows 机器上构建，PyInstaller 不支持从 macOS 或 Linux
交叉生成 Windows 可执行文件。项目提供了可重复执行的构建脚本，输出 one-folder
桌面应用，前端页面和 iOS 消息压缩字典会一起打包。

在 Windows PowerShell 中执行：

```powershell
uv sync --extra windows --extra media
Set-Location web
pnpm install
pnpm run build
Set-Location ..
uv run python scripts/build_windows_exe.py
```

构建完成后双击 `dist\windows\LiWeChat\LiWeChat.exe`。首次构建前可以运行
`uv run python scripts/build_windows_exe.py --check` 检查前端产物和打包资源。
仓库中的 `Windows desktop build` 工作流也会在 GitHub Actions 的 Windows runner
上构建并上传 `LiWeChat-windows-x64` 便携版产物。推送 `v*` 标签时，工作流还会把
`LiWeChat-windows-x64.zip` 加入 GitHub Release。
应用数据默认保存在 `%USERPROFILE%\.liwechat`，也可以通过 `LIWECHAT_VAULT`
环境变量更改 Vault 路径。

## 界面预览

下面的截图来自 Playwright 合成测试夹具，右上角的标记用于提醒读者，画面不含真实个人数据。

<p>
  <img src="docs/images/liwechat-backup-diagnostics.png" alt="iPhone 备份诊断与本地 Vault 管理界面" width="100%" />
</p>
<p>
  <img src="docs/images/liwechat-analytics.png" alt="本地 Vault 存储与统计分析界面" width="49%" />
  <img src="docs/images/liwechat-export-studio.png" alt="多格式导出工作室界面" width="49%" />
</p>

截图展示了备份路径自动纠正、设备信息、完整性抽样提示、内置 iOS 消息压缩字典和本地数据库维护入口。

## 导入微信聊天数据

### 途径一：iPhone 访达本地备份导入（免关 SIP / 免密钥，推荐）

1. 用数据线将 iPhone 连到 Mac，在「访达」完成一次**未勾选加密**的本地备份。
2. 打开 `LiWeChat.app` →「备份」→「iPhone 访达本地备份导入」，点选发现的备份（或选择外置硬盘路径）点击导入，自动合并文本、图片、视频、语音与文件。
3. 命令行等价操作：`uv run liwechat discover-ios` / `uv run liwechat import-ios <备份目录>`。

**Windows 电脑：**用「Apple 设备」App（Microsoft Store）或 iTunes 做一次**未勾选加密**的备份，程序会自动在下面两个位置查找；放在移动硬盘上的备份直接「选择文件夹」即可。

- `%USERPROFILE%\Apple\MobileSync\Backup`（「Apple 设备」App / 微软商店版 iTunes）
- `%APPDATA%\Apple Computer\MobileSync\Backup`（官网版 iTunes）

> Windows 上目前只适配了 iPhone 备份导入；电脑版微信自动提取密钥、语音转文字和安装包尚未支持，且尚未在 Windows 真机上验证。

#### 选择备份后的自动诊断

在「备份」页选择文件夹（或手动输入路径、点击已发现 / 最近使用的备份）后，输入框下方会立即显示一张诊断卡片，导入前就能知道这份备份能不能用：

- **备份信息**：手机名称、iOS 版本、备份时间、包含的微信账号数，以及备份在本机、移动硬盘、其他磁盘还是网络位置。
- **自动纠正选错的文件夹**：选到备份的上层文件夹、备份里的子文件夹或 `Manifest.db` 文件本身，都会自动改用正确的备份文件夹并注明；上层文件夹里有多份备份时，列出来让用户点选。
- **导入状态**：该微信账号是否导入过、库里已有多少条消息、最新消息时间和上次导入时间；备份不比库里新时会提示再导入不会有新消息。
- **问题说明**：移动硬盘没插、加密备份、备份不完整、上次备份未完成、没有读取权限、不是备份文件夹、备份里没有微信数据等情况，都会给出原因和处理办法；无法导入时导入按钮变灰，悬停可看原因。
- **完整性检查范围**：全部微信数据库文件逐个核对；图片、视频等其他文件**只抽样检查**（最多 400 个，分散在整份备份中），用于快速发现「拷到移动硬盘时没拷完」，**不是逐个全量校验**。抽样发现缺失时会显示警告，但仍允许导入。
- **跨盘提示**：备份和聊天库不在同一块磁盘时（例如备份在移动硬盘上），首次导入会把图片、视频完整复制一份到聊天库，卡片会提示并显示系统盘剩余空间。

同样的诊断也可通过接口调用：`POST /api/system/ios-backup-inspect`，请求体 `{"path": "<任意路径>"}`。

### 途径二：Mac 微信 4.2 实时库同步（需首次提取主密钥）

双击项目根目录的 **`首次提取密钥.command`**（或在 `LiWeChat.app` →「备份」→ 点击「启动提取向导」）。向导会自动检测 SIP 状态：
- 微信 4.2.1 强制校验沙盒容器权限，在 macOS SIP 开启时无法直接注入自签名副本；
- 若需从 Mac 微信提取主密钥，只需在恢复模式临时执行 `csrutil disable` → 运行向导拿到 `~/.liwechat/keys.json`（账号级主密钥，永久复用）→ **立刻进恢复模式执行 `csrutil enable` 恢复开启 SIP**。
- 全程绝不修改原版 `/Applications/WeChat.app`。

## 可选扩展

```bash
# 一次安装全部可选扩展（推荐，避免单独执行 uv sync 时卸掉另一个扩展）
uv sync --extra dev --extra media --extra voice

# 或按需增量安装（务必带 --inexact）
uv sync --inexact --extra media   # PyAV (wxgf/HEVC 解码) + silk-python (SILK 语音解码)
uv sync --inexact --extra voice   # faster-whisper 离线语音转文字
```

## 常用 CLI 命令

默认 Vault 路径为 `~/.liwechat/vault`（可通过 `--vault` 或环境变量 `LIWECHAT_VAULT` 覆盖）。

```bash
uv run liwechat init
uv run liwechat demo
uv run liwechat serve [--port 8765] [--no-open]
uv run liwechat discover
uv run liwechat sync --keys ~/.liwechat/keys.json [--source /path/to/xwechat_files]
uv run liwechat scan-backup /path/to/xwechat_files/Backup/<account> --register
uv run liwechat backups
uv run liwechat stats
uv run liwechat search "关键词"
uv run liwechat media --kind file
uv run liwechat export <chat_id> --format html|html-zip|md|csv|txt|json-zip -o out.html
uv run liwechat import-archive backup.zip
uv run liwechat transcribe --model small
uv run liwechat index-content --json
uv run liwechat conversations --respect-ai-policy --json
uv run liwechat messages <chat_id> --respect-ai-policy --json
uv run liwechat digest --days 1 --respect-ai-policy --json
uv run liwechat merge-accounts <source_account> <target_account>
uv run liwechat mcp --vault ~/.liwechat/vault
uv run liwechat rebuild-fts
uv run liwechat vacuum
uv run liwechat clean-media [--dry-run] [--yes]   # 删除无引用媒体与临时/重复/缓存文件（先预览再确认）
uv run liwechat install-ios-dict /path/to/MsgDict.zstd
uv run liwechat repair-ios /path/to/ios_backup [--allow-without-dict]
uv run liwechat backfill-ios-files /path/to/ios_backup
uv run liwechat backfill-thumbnails
uv run liwechat verify
```

### 清理无引用媒体（网页端）

「备份」页「数据库维护」下方的「清理无引用媒体」用于释放空间，流程是**先扫描预览、再确认清理**：

1. 点「扫描」：统计没有任何消息、账号头像或联系人头像引用的媒体文件（例如修复后不再使用的缩略图），以及媒体目录里的临时文件、未登记的重复文件和失效的缩略图 / 转码缓存，显示数量、占用空间和按类型的分布。
2. 点「清理」并在确认框里确认：后台任务分批删除，顶部进度条显示进度，可点「取消任务」中止；完成后统计自动刷新。**删除后无法恢复。**
3. 安全规则：只删除扫描时确认无引用、且清理时再次确认仍无引用的文件；1 小时内新写入的临时文件不动；名字不认识的文件一律不动；某个媒体的正式文件缺失时，保留它的重复副本。
4. 注意（macOS）：和备份在同一块磁盘时，媒体是从 iPhone 备份零拷贝克隆（APFS）过来的，和备份共享磁盘空间。只有原始 iPhone 备份也删除后，清理掉的空间才会真正释放出来；「数据库维护」卡片里的「磁盘可用」反映的是实际剩余空间。Windows 上媒体是完整复制进聊天库的，清理后空间立即释放。

命令行等价操作：`uv run liwechat clean-media --dry-run` 只预览，`uv run liwechat clean-media` 预览后确认清理，加 `--yes` 跳过确认。

### iOS 微信压缩消息字典

iOS 微信 8.x 会用 zstd 字典（`WeChat.app/MsgDict.zstd`，dict_id=5）压缩部分消息，访达备份里不包含这个字典。
程序已内置解码好的字典（`src/liwechat/media/dicts/`，加载时校验 MD5），导入和 `repair-ios` 默认直接使用，无需额外操作。
如果新版微信更换了字典，可用 `install-ios-dict` 导入 `MsgDict.zstd` 或 `.ipa`，导入的字典优先于内置字典，
且解压时按每条消息的 dict_id 选择对应字典。

## AI Agent 集成（MCP + CLI Skill）

- **MCP Server**：运行 `liwechat mcp --vault ~/.liwechat/vault`（纯本地 stdio 只读协议），可在 `LiWeChat.app` →「AI」页一键复制 `mcpServers` JSON 配置接入 Claude Desktop / Cursor / Antigravity。
- **CLI Skill**：项目根目录附带标准 [`SKILL.md`](./SKILL.md)，供带终端的 Agent 按需调用 `--json --respect-ai-policy`。
- **统一隐私边界**：在「AI」页勾选的禁止访问会话和单次返回条数上限会同时作用于 MCP 与 CLI Agent 模式。
- **本地离线内容索引**：支持 Apple Vision 原生离线截图 OCR 和 PDF / DOCX / XLSX / TXT 正文抽取入库 FTS5。

## 密钥与隐私说明

- `liwechat` **全程本地离线运行**，绝不修改 `/Applications/WeChat.app` 或微信原始数据。
- 若需从运行中的 macOS 微信提取数据库密钥，可手动审阅并运行独立脚本 `scripts/extract_keys_macos.py`（仅使用 Python 标准库），提取的密钥会保存至 `~/.liwechat/keys.json`。
- 微信 4.x 官方 `RMFH` 备份包正文由手机端加密，密钥不在桌面端内存；因此官方备份包通过「扫描登记台账 + 完整性校验」方式管理，可查阅、搜索、导出的聊天记录统一通过桌面实时库同步入库 Vault。
- `test_backup/` 与 `.liwechat/` 默认已被 `.gitignore` 忽略。

## 前端开发与测试

```bash
# 重新构建前端
cd web && pnpm install && pnpm run build

# 运行完整测试套件
uv run pytest -v

# 浏览器端到端测试（Playwright，使用本机 Google Chrome，不额外下载浏览器）
cd web && pnpm run test:e2e
```

浏览器测试会自动启动一个临时服务（`tests/e2e/fixture_server.py`），在系统临时目录生成模拟 iPhone 备份和测试用聊天库，测试结束即删除，不会读写 `~/.liwechat`。覆盖：选错文件夹自动纠正、多份备份选择、移动硬盘未连接提示、导入失败提示、清理无引用媒体的取消与确认流程。
