import { useEffect, useRef, useState } from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  FolderOpen,
  FolderSearch,
  HardDrive,
  HardDriveDownload,
  Loader2,
  KeyRound,
  RefreshCw,
  Settings,
  ShieldCheck,
  Smartphone,
  XCircle,
} from 'lucide-react';
import { api, fmtBytes, fmtDateTime, IS_WINDOWS } from '../api';
import type {
  BackgroundJob,
  BackupRun,
  DbMaintenanceInfo,
  IosBackupInfo,
  IosBackupInspect,
  IosZstdDictStatus,
  RawBackup,
  SyncReadiness,
  UnusedMediaInfo,
  VerifyResult,
} from '../types';

const LS_PREFIX = 'liwechat.backups.';
function readSaved(key: string): string {
  try {
    return localStorage.getItem(LS_PREFIX + key) || '';
  } catch {
    return '';
  }
}
function writeSaved(key: string, val: string): void {
  try {
    if (val) localStorage.setItem(LS_PREFIX + key, val);
    else localStorage.removeItem(LS_PREFIX + key);
  } catch {
    // ignore storage errors
  }
}

// Last check result per path, kept for the whole session (this page is rebuilt on every tab
// switch): coming back shows it at once while a quiet re-check runs in the background.
const inspectCache = new Map<string, IosBackupInspect>();

interface RecentIosBackup {
  path: string;
  device: string | null;
  ts: number | null;
  volume: string | null;
  location?: 'external' | 'other' | 'network' | null;
}

function readRecentIos(): RecentIosBackup[] {
  try {
    const v = JSON.parse(localStorage.getItem(LS_PREFIX + 'iosRecent') || '[]');
    return Array.isArray(v) ? v.filter((x) => x && typeof x.path === 'string').slice(0, 6) : [];
  } catch {
    return [];
  }
}

function writeRecentIos(items: RecentIosBackup[]): void {
  try {
    localStorage.setItem(LS_PREFIX + 'iosRecent', JSON.stringify(items.slice(0, 6)));
  } catch {
    // ignore storage errors
  }
}

function locationLabel(location: string | null | undefined, volume: string | null | undefined): string {
  if (location === 'external') return `移动硬盘「${volume ?? ''}」`;
  if (location === 'other') return `磁盘「${volume ?? ''}」`;
  if (location === 'network') return `网络位置「${volume ?? ''}」`;
  return '本机';
}

/** Last part of a backup folder's name: tells apart backups of one phone (same device ID). */
function folderTail(path: string): string {
  const name = path.split(/[\\/]/).filter(Boolean).pop() ?? path;
  return name.length > 12 ? name.slice(-12) : name;
}

function backupLabel(b: { device_name?: string | null; udid?: string; last_backup_ts?: number | null }): string {
  const name = b.device_name || (b.udid ? b.udid.slice(0, 8) : 'iPhone');
  return b.last_backup_ts ? `${name} · ${fmtDateTime(b.last_backup_ts).slice(0, 16)}` : name;
}

interface BackupsViewProps {
  activeJob?: BackgroundJob | null;
  finishedJob?: BackgroundJob | null;
  onJobStarted?: (job: BackgroundJob) => void;
}

export default function BackupsView({ activeJob, finishedJob, onJobStarted }: BackupsViewProps) {
  const [rawBackups, setRawBackups] = useState<RawBackup[]>([]);
  const [runs, setRuns] = useState<BackupRun[]>([]);
  const [readiness, setReadiness] = useState<SyncReadiness | null>(null);
  const [iosBackups, setIosBackups] = useState<IosBackupInfo[]>([]);
  // Status parts still being fetched; until each arrives the page says 检测中… instead of a
  // misleading 未发现 / 未安装.
  const [loadingParts, setLoadingParts] = useState<Set<string>>(() => new Set(['readiness', 'ios', 'dict']));
  const [readinessFailed, setReadinessFailed] = useState(false);
  const [iosInspectSlow, setIosInspectSlow] = useState(false);
  const [iosPath, setIosPath] = useState(() => readSaved('iosPath'));
  const [iosDictStatus, setIosDictStatus] = useState<IosZstdDictStatus | null>(null);
  const [iosInspect, setIosInspect] = useState<IosBackupInspect | null>(
    () => inspectCache.get(readSaved('iosPath').trim()) ?? null
  );
  const [iosInspecting, setIosInspecting] = useState(false);
  const [iosRecent, setIosRecent] = useState<RecentIosBackup[]>(() => readRecentIos());
  const [showIosGuide, setShowIosGuide] = useState(false);
  const [vaultDir, setVaultDir] = useState<string | null>(null);
  const inspectSeq = useRef(0);
  const carriedNotes = useRef<{ path: string; notes: string[] } | null>(null);
  const [inspectNonce, setInspectNonce] = useState(0);
  const [iosDictPath, setIosDictPath] = useState(() => readSaved('iosDictPath'));
  const [ftsStatus, setFtsStatus] = useState<DbMaintenanceInfo | null>(null);
  const [unusedMedia, setUnusedMedia] = useState<UnusedMediaInfo | null>(null);
  const [showAdvanced, setShowAdvanced] = useState(false);

  const [scanPath, setScanPath] = useState(() => readSaved('scanPath'));
  const [syncSource, setSyncSource] = useState(() => readSaved('syncSource'));
  const [keysPath, setKeysPath] = useState(() => readSaved('keysPath'));
  const [importPath, setImportPath] = useState(() => readSaved('importPath'));
  const [verifyRes, setVerifyRes] = useState<VerifyResult | null>(null);
  const [notice, setNotice] = useState<{ kind: 'ok' | 'err'; text: string } | null>(null);
  const [busy, setBusy] = useState<string | null>(null);

  useEffect(() => { writeSaved('iosPath', iosPath); }, [iosPath]);

  // Inspect the chosen iPhone backup as soon as the path changes (picked, typed or clicked).
  useEffect(() => {
    const path = iosPath.trim();
    if (!path) {
      setIosInspect(null);
      setIosInspecting(false);
      return;
    }
    const seq = ++inspectSeq.current;
    const cached = inspectCache.get(path);
    if (cached) {
      setIosInspect(cached); // show the last result now; re-check quietly, no spinner
    }
    setIosInspecting(!cached);
    setIosInspectSlow(false);
    const slowTimer = cached
      ? undefined
      : window.setTimeout(() => {
          if (seq === inspectSeq.current) setIosInspectSlow(true);
        }, 4000);
    const timer = window.setTimeout(() => {
      api
        .inspectIosBackup(path)
        .then((res) => {
          if (seq !== inspectSeq.current) return;
          // Keep the "已自动定位…" explanation after we replace a mis-picked folder with the
          // backup inside it (that replacement triggers one more check of the same backup).
          const carried = carriedNotes.current;
          if (carried && carried.path === path) {
            res = { ...res, notes: [...carried.notes.filter((n) => !res.notes.includes(n)), ...res.notes] };
          }
          carriedNotes.current = null;
          inspectCache.set(path, res);
          setIosInspect(res);
          if (res.resolved_path && res.resolved_path !== path) {
            carriedNotes.current = { path: res.resolved_path, notes: res.notes };
            setIosPath(res.resolved_path);
          }
          if ((res.status === 'ok' || res.status === 'warning') && res.resolved_path) {
            setIosRecent((prev) => {
              const entry: RecentIosBackup = {
                path: res.resolved_path as string,
                device: res.backup?.device_name ?? null,
                ts: res.backup?.last_backup_ts ?? null,
                volume: res.location && res.location !== 'internal' ? res.volume_name : null,
                location: res.location && res.location !== 'internal' ? res.location : null,
              };
              const next = [entry, ...prev.filter((x) => x.path !== entry.path)].slice(0, 6);
              writeRecentIos(next);
              return next;
            });
          }
        })
        .catch((err: any) => {
          if (seq !== inspectSeq.current) return;
          setIosInspect({
            input_path: path,
            resolved_path: null,
            status: 'error',
            code: 'request_failed',
            message: err?.message || '检查备份失败',
            hint: null,
            notes: [],
            backup: null,
            candidates: [],
            location: null,
            volume_name: null,
            same_volume_as_vault: null,
            vault_free_bytes: null,
            imported_accounts: [],
          });
        })
        .finally(() => {
          window.clearTimeout(slowTimer);
          if (seq === inspectSeq.current) {
            setIosInspecting(false);
            setIosInspectSlow(false);
          }
        });
    }, 400);
    return () => {
      window.clearTimeout(timer);
      window.clearTimeout(slowTimer);
    };
  }, [iosPath, inspectNonce]);

  const iosBlocked =
    !!iosPath.trim() && !!iosInspect && (iosInspect.status === 'error' || iosInspect.status === 'choose');
  const iosBlockedReason = iosBlocked ? iosInspect?.message : undefined;
  useEffect(() => { writeSaved('iosDictPath', iosDictPath); }, [iosDictPath]);
  useEffect(() => { writeSaved('scanPath', scanPath); }, [scanPath]);
  useEffect(() => { writeSaved('syncSource', syncSource); }, [syncSource]);
  useEffect(() => { writeSaved('keysPath', keysPath); }, [keysPath]);
  useEffect(() => { writeSaved('importPath', importPath); }, [importPath]);

  useEffect(() => {
    api
      .health()
      .then((h) => setVaultDir(h.vault_dir_display || h.vault_dir))
      .catch(() => setVaultDir(null));
  }, []);

  // Each status is shown as soon as it arrives: a slow part (e.g. reading a backup's Manifest.db
  // on an external hard disk) must not hold back the others.
  const refreshAll = async (src?: string, kp?: string) => {
    const done = (key: string) =>
      setLoadingParts((prev) => {
        const next = new Set(prev);
        next.delete(key);
        return next;
      });
    setLoadingParts(new Set(['readiness', 'ios', 'dict']));
    const results = await Promise.allSettled([
      api.backups().then((data) => {
        setRawBackups(data.raw_backups);
        setRuns(data.backup_runs);
      }),
      api
        .readiness({
          source: (src ?? syncSource).trim() || undefined,
          keys_path: (kp ?? keysPath).trim() || undefined,
        })
        .then((ready) => {
          setReadiness(ready);
          setReadinessFailed(false);
        })
        .catch((err) => {
          setReadinessFailed(true);
          throw err;
        })
        .finally(() => done('readiness')),
      api
        .iosBackups()
        .then((res) => setIosBackups(res.backups))
        .catch(() => undefined)
        .finally(() => done('ios')),
      api
        .iosZstdDictStatus()
        .then((st) => {
          if (st) setIosDictStatus(st);
        })
        .catch(() => undefined)
        .finally(() => done('dict')),
      api
        .ftsStatus()
        .then((st) => {
          if (st) setFtsStatus(st);
        })
        .catch(() => undefined),
    ]);
    const failed = results.find((r): r is PromiseRejectedResult => r.status === 'rejected');
    if (failed) throw failed.reason;
  };

  useEffect(() => {
    refreshAll().catch(console.error);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const handlePick = async (
    mode: 'folder' | 'file',
    title: string,
    setter: (p: string) => void,
    recheck?: 'source' | 'keys'
  ) => {
    try {
      const res = await api.pickPath(mode, title);
      if (!res.cancelled && res.path) {
        setter(res.path);
        if (recheck === 'source') {
          await refreshAll(res.path, keysPath);
        } else if (recheck === 'keys') {
          await refreshAll(syncSource, res.path);
        }
      }
    } catch (err: any) {
      setNotice({ kind: 'err', text: err.message });
    }
  };

  const handleOpenPrivacy = async () => {
    try {
      await api.openPrivacy();
      setNotice({
        kind: 'ok',
        text: '已打开「系统设置 → 完全磁盘访问权限」，请勾选 LiWeChat 后，完全退出并重新打开 LiWeChat.app 生效。',
      });
    } catch (err: any) {
      setNotice({ kind: 'err', text: err.message });
    }
  };

  const handleLaunchKeyWizard = async () => {
    try {
      await api.launchKeyWizard();
      setNotice({
        kind: 'ok',
        text: '已在终端打开「首次提取密钥」安全向导，按提示完成一次后点击「重新检测」即可。',
      });
    } catch (err: any) {
      setNotice({ kind: 'err', text: err.message });
    }
  };

  const handleScan = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!scanPath.trim()) return;
    setBusy('scan');
    setNotice(null);
    try {
      const rep = await api.scanBackup(scanPath.trim(), true);
      const count = rep.scanned_count || 1;
      const text =
        count > 1
          ? `已扫描并登记 ${count} 个官方备份（首个：「${rep.package_name || rep.account_hint}」）`
          : `已登记官方备份「${rep.package_name || rep.account_hint}」，共 ${rep.file_count} 个文件 / ${rep.media_file_count} 个媒体，完整性：${rep.integrity_ok ? '正常' : '异常'}`;
      setNotice({ kind: 'ok', text });
      setScanPath('');
      await refreshAll();
    } catch (err: any) {
      setNotice({ kind: 'err', text: err.message });
    } finally {
      setBusy(null);
    }
  };

  const handleSync = async () => {
    setBusy('sync');
    setNotice(null);
    try {
      const res = await api.sync({
        source: syncSource.trim() || undefined,
        keys_path: keysPath.trim() || undefined,
      });
      setNotice({
        kind: 'ok',
        text: `增量同步完成：新增 ${res.new_messages} 条消息，跳过 ${res.skipped_messages} 条重复，新增 ${res.new_media} 个媒体文件`,
      });
      await refreshAll();
    } catch (err: any) {
      setNotice({ kind: 'err', text: err.message });
    } finally {
      setBusy(null);
    }
  };

  const handleImport = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!importPath.trim()) return;
    setBusy('import');
    setNotice(null);
    try {
      const res = await api.importArchive(importPath.trim());
      setNotice({
        kind: 'ok',
        text: `归档导入成功：新增 ${res.new_messages} 条消息，跳过 ${res.skipped_messages} 条，新增 ${res.new_media} 个媒体`,
      });
      setImportPath('');
      await refreshAll();
    } catch (err: any) {
      setNotice({ kind: 'err', text: err.message });
    } finally {
      setBusy(null);
    }
  };

  const handleImportIos = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!iosPath.trim()) return;
    setBusy('ios');
    setNotice(null);
    try {
      const job = await api.importIosBackupAsync(iosPath.trim());
      onJobStarted?.(job);
      setNotice({
        kind: 'ok',
        text: '已在后台开始导入 iPhone 备份，顶部进度条会实时更新；你可以随时切换到「聊天」浏览，不会中断导入。',
      });
    } catch (err: any) {
      setNotice({ kind: 'err', text: err.message });
    } finally {
      setBusy(null);
    }
  };

  const handleInstallIosDict = async () => {
    if (!iosDictPath.trim()) return;
    setBusy('ios-dict');
    setNotice(null);
    try {
      const st = await api.installIosZstdDict(iosDictPath.trim());
      setIosDictStatus((prev) => ({ ...st, corrupted_count: prev?.corrupted_count ?? 0 }));
      setNotice({
        kind: 'ok',
        text: `已成功导入 iOS 微信解压字典（dict_id=${st.dict_id ?? '-'}，${fmtBytes(st.size_bytes)}）。现在可点击「一键解压修复压缩消息」。`,
      });
      await refreshAll();
    } catch (err: any) {
      setNotice({ kind: 'err', text: err.message });
    } finally {
      setBusy(null);
    }
  };

  const handleRepairIosZstd = async (allowWithoutDict = false) => {
    if (!iosPath.trim()) {
      setNotice({ kind: 'err', text: '请先在上方选择 iPhone 备份文件夹，再执行修复。' });
      return;
    }
    setBusy(allowWithoutDict ? 'ios-repair-senders' : 'ios-repair');
    setNotice(null);
    try {
      const job = await api.repairIosZstd(iosPath.trim(), undefined, allowWithoutDict);
      onJobStarted?.(job);
      setNotice({
        kind: 'ok',
        text: allowWithoutDict
          ? '已在后台开始修复群聊图片/视频/语音发送者（免字典），顶部进度条会实时更新。'
          : '已在后台开始解压修复历史压缩消息，完成后请刷新聊天列表查看。',
      });
    } catch (err: any) {
      setNotice({ kind: 'err', text: err.message });
    } finally {
      setBusy(null);
    }
  };

  const handleRebuildFts = async () => {
    setBusy('rebuild-fts');
    setNotice(null);
    try {
      const job = await api.rebuildFts();
      onJobStarted?.(job);
      setNotice({
        kind: 'ok',
        text: '已在后台开始重建紧凑 FTS5 索引（rowid 模式）并补全无名群标题，完成后可再执行 VACUUM 真正缩小磁盘文件。',
      });
    } catch (err: any) {
      setNotice({ kind: 'err', text: err.message });
    } finally {
      setBusy(null);
    }
  };

  const handleVacuumDb = async () => {
    setBusy('vacuum');
    setNotice(null);
    try {
      const job = await api.vacuumDb();
      onJobStarted?.(job);
      setNotice({
        kind: 'ok',
        text: '已在后台开始执行 SQLite VACUUM 回收空闲页，完成后 vault.db 文件体积会真实缩小。',
      });
    } catch (err: any) {
      setNotice({ kind: 'err', text: err.message });
    } finally {
      setBusy(null);
    }
  };

  const handleScanUnusedMedia = async () => {
    setBusy('scan-unused-media');
    setNotice(null);
    try {
      setUnusedMedia(await api.unusedMedia());
    } catch (err: any) {
      setNotice({ kind: 'err', text: err.message });
    } finally {
      setBusy(null);
    }
  };

  const handleCleanUnusedMedia = async () => {
    if (!unusedMedia || unusedMedia.total_files === 0) return;
    const ok = window.confirm(
      `将删除 ${unusedMedia.total_files.toLocaleString()} 个文件，共 ${fmtBytes(unusedMedia.total_bytes)}。\n\n` +
        '这些文件没有被任何消息或头像使用，删除后聊天记录、搜索和导出都不受影响，但删除后无法恢复。\n\n确定删除吗？'
    );
    if (!ok) return;
    setBusy('clean-unused-media');
    setNotice(null);
    try {
      const job = await api.cleanUnusedMedia();
      onJobStarted?.(job);
      setNotice({ kind: 'ok', text: '已在后台开始清理无引用媒体，完成后会自动刷新统计。' });
    } catch (err: any) {
      setNotice({ kind: 'err', text: err.message });
    } finally {
      setBusy(null);
    }
  };

  // A finished background job (repair, backfill, rebuild, VACUUM, cleanup…) changes the
  // statistics shown on this page: reload them, and re-scan unused media after a cleanup.
  useEffect(() => {
    if (!finishedJob) return;
    refreshAll().catch(console.error);
    setInspectNonce((n) => n + 1); // import / repair changes the "已导入过" summary
    if (finishedJob.kind === 'clean_unused_media') {
      setUnusedMedia(null);
      api.unusedMedia().then(setUnusedMedia).catch(() => null);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [finishedJob?.id]);

  const handleBackfillThumbnails = async () => {
    setBusy('backfill-thumbs');
    setNotice(null);
    try {
      const job = await api.backfillThumbnails();
      onJobStarted?.(job);
      setNotice({
        kind: 'ok',
        text: '已在后台开始标记历史缩略图记录，后续导入含原图备份时可自动升级替换。',
      });
    } catch (err: any) {
      setNotice({ kind: 'err', text: err.message });
    } finally {
      setBusy(null);
    }
  };

  const handleBackfillIosFiles = async () => {
    if (!iosPath.trim()) {
      setNotice({ kind: 'err', text: '请先在上方选择 iPhone 备份文件夹，再执行文件补导。' });
      return;
    }
    setBusy('ios-backfill');
    setNotice(null);
    try {
      const job = await api.backfillIosFiles(iosPath.trim());
      onJobStarted?.(job);
      setNotice({
        kind: 'ok',
        text: `已在后台开始补导 iPhone OpenData 聊天文件（免字典${IS_WINDOWS ? '' : '，同盘时 APFS 零拷贝'}），顶部进度条会实时更新。`,
      });
    } catch (err: any) {
      setNotice({ kind: 'err', text: err.message });
    } finally {
      setBusy(null);
    }
  };

  const handleVerify = async () => {
    setBusy('verify');
    setNotice(null);
    setVerifyRes(null);
    try {
      const job = await api.verifyAsync();
      onJobStarted?.(job);
      setNotice({
        kind: 'ok',
        text: '已在后台开始执行 Vault 完整性体检（数据库 + 全部媒体 SHA-256），可在顶部进度条查看进度或取消。',
      });
    } catch (err: any) {
      setNotice({ kind: 'err', text: err.message });
    } finally {
      setBusy(null);
    }
  };

  const diskOk = readiness?.disk_access_ok && (readiness?.accounts.length ?? 0) > 0;
  const keysOk = Boolean(readiness?.keys_ready);

  return (
    <div className="flex h-full flex-col bg-slate-50">
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-200 bg-white px-6 py-4">
        <div>
          <h1 className="text-lg font-semibold text-slate-900">备份管理中心</h1>
          <p className="text-xs text-slate-500">
            一键环境自检、傻瓜式增量同步、官方 RMFH 备份包台账与 Vault 完整性体检
          </p>
        </div>
        <div className="flex items-center gap-2">
          <button
            onClick={() => refreshAll()}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
          >
            <RefreshCw className="h-3.5 w-3.5" /> 重新检测
          </button>
          <button
            onClick={handleVerify}
            disabled={busy === 'verify'}
            className="inline-flex items-center gap-1.5 rounded-lg bg-slate-900 px-3.5 py-2 text-xs font-medium text-white hover:bg-slate-800 disabled:opacity-60"
          >
            <ShieldCheck className="h-4 w-4" />
            {busy === 'verify' ? '体检中...' : 'Vault 完整性体检'}
          </button>
        </div>
      </div>

      <div className="flex-1 space-y-5 overflow-y-auto p-6">
        {notice && (
          <div
            className={`flex items-center gap-2 rounded-xl border px-4 py-3 text-sm ${
              notice.kind === 'ok'
                ? 'border-emerald-200 bg-emerald-50 text-emerald-800'
                : 'border-rose-200 bg-rose-50 text-rose-800'
            }`}
          >
            {notice.kind === 'ok' ? (
              <CheckCircle2 className="h-4 w-4 shrink-0" />
            ) : (
              <XCircle className="h-4 w-4 shrink-0" />
            )}
            <span>{notice.text}</span>
          </div>
        )}

        {/* Top Readiness & One-Click Sync Card */}
        <section className="rounded-2xl border border-slate-200 bg-white p-5 shadow-xs">
          <div className="flex flex-wrap items-center justify-between gap-4">
            <div className="grid flex-1 gap-3 sm:grid-cols-2">
              {/* Disk access status */}
              <div
                className={`flex items-center justify-between gap-3 rounded-xl border px-4 py-3 ${
                  diskOk
                    ? 'border-emerald-200 bg-emerald-50/70'
                    : 'border-amber-200 bg-amber-50/70'
                }`}
              >
                <div className="min-w-0">
                  <div className="flex items-center gap-1.5 text-xs font-semibold text-slate-800">
                    <span
                      className={`h-2 w-2 rounded-full ${
                        diskOk ? 'bg-emerald-500' : 'bg-amber-500'
                      }`}
                    />
                    微信目录权限
                  </div>
                  <div className="mt-0.5 truncate text-[11px] text-slate-600">
                    {diskOk
                      ? `已就绪 · 发现 ${readiness!.accounts.length} 个账号 (${readiness!.accounts.map((a) => a.account_id).join(', ')})`
                      : !readiness
                      ? readinessFailed
                        ? '检测失败，请点右上角「重新检测」'
                        : '检测中…'
                      : readiness.disk_access_error
                      ? IS_WINDOWS
                        ? '无法读取微信数据目录'
                        : '未授予完全磁盘访问权限'
                      : '未发现微信数据目录'}
                  </div>
                </div>
                {!diskOk && !IS_WINDOWS && readiness && (
                  <button
                    onClick={handleOpenPrivacy}
                    className="shrink-0 inline-flex items-center gap-1 rounded-lg bg-amber-600 px-2.5 py-1.5 text-[11px] font-medium text-white hover:bg-amber-700"
                  >
                    <Settings className="h-3 w-3" /> 打开系统设置
                  </button>
                )}
              </div>

              {/* Keys status */}
              <div
                className={`flex items-center justify-between gap-3 rounded-xl border px-4 py-3 ${
                  keysOk
                    ? 'border-emerald-200 bg-emerald-50/70'
                    : 'border-amber-200 bg-amber-50/70'
                }`}
              >
                <div className="min-w-0">
                  <div className="flex items-center gap-1.5 text-xs font-semibold text-slate-800">
                    <span
                      className={`h-2 w-2 rounded-full ${
                        keysOk ? 'bg-emerald-500' : 'bg-amber-500'
                      }`}
                    />
                    数据库密钥 (自动加载)
                  </div>
                  <div className="mt-0.5 truncate text-[11px] text-slate-600">
                    {keysOk
                      ? `已就绪 · ${readiness!.db_key_count} 个库密钥${readiness!.has_image_key ? ' + 图片密钥' : ''}`
                      : !readiness
                      ? readinessFailed
                        ? '检测失败，请点右上角「重新检测」'
                        : '检测中…'
                      : IS_WINDOWS
                      ? 'Windows 暂不支持自动提取密钥（可直接用下方 iPhone 备份导入）'
                      : readiness.sip_enabled
                      ? 'SIP 已开启，Mac 4.2 提密钥需临时关 SIP（或直接用下方 iPhone 导入）'
                      : '尚未提取 keys.json（只需一次）'}
                  </div>
                </div>
                {!keysOk && !IS_WINDOWS && readiness && (
                  <button
                    onClick={handleLaunchKeyWizard}
                    className="shrink-0 inline-flex items-center gap-1 rounded-lg bg-emerald-600 px-2.5 py-1.5 text-[11px] font-medium text-white hover:bg-emerald-700"
                  >
                    <KeyRound className="h-3 w-3" /> 启动提取向导
                  </button>
                )}
              </div>
            </div>

            <button
              onClick={handleSync}
              disabled={busy === 'sync'}
              className="inline-flex h-12 shrink-0 items-center gap-2 rounded-xl bg-emerald-600 px-6 text-sm font-semibold text-white shadow-sm transition hover:bg-emerald-700 disabled:opacity-60"
            >
              <RefreshCw className={`h-4 w-4 ${busy === 'sync' ? 'animate-spin' : ''}`} />
              {busy === 'sync' ? '同步中...' : '一键增量同步'}
            </button>
          </div>

          <div className="mt-3 flex items-center justify-between border-t border-slate-100 pt-2.5">
            <span className="text-[11px] text-slate-400">
              {readiness?.keys_path
                ? `当前使用密钥：${readiness.keys_path}`
                : IS_WINDOWS
                ? '提示：Windows 上可在「高级选项」里指定已有的 keys.json。'
                : '提示：首次提取密钥会使用临时微信副本，绝不修改原版 WeChat.app。'}
            </span>
            <button
              onClick={() => setShowAdvanced((v) => !v)}
              className="inline-flex items-center gap-1 text-[11px] font-medium text-slate-500 hover:text-slate-800"
            >
              高级选项（自定义目录/密钥）
              {showAdvanced ? <ChevronUp className="h-3.5 w-3.5" /> : <ChevronDown className="h-3.5 w-3.5" />}
            </button>
          </div>

          {showAdvanced && (
            <div className="mt-3 grid gap-3 rounded-xl bg-slate-50 p-3 sm:grid-cols-2">
              <div className="flex gap-1.5">
                <input
                  value={syncSource}
                  onChange={(e) => setSyncSource(e.target.value)}
                  placeholder="可选：自定义 xwechat_files 路径"
                  className="min-w-0 flex-1 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs outline-none focus:border-emerald-500"
                />
                <button
                  type="button"
                  onClick={() => handlePick('folder', '选择 xwechat_files 目录', setSyncSource, 'source')}
                  className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs text-slate-700 hover:bg-slate-100"
                >
                  <FolderOpen className="h-3.5 w-3.5" /> 浏览
                </button>
              </div>
              <div className="flex gap-1.5">
                <input
                  value={keysPath}
                  onChange={(e) => setKeysPath(e.target.value)}
                  placeholder="可选：自定义 keys.json 文件路径"
                  className="min-w-0 flex-1 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs outline-none focus:border-emerald-500"
                />
                <button
                  type="button"
                  onClick={() => handlePick('file', '选择 keys.json 文件', setKeysPath, 'keys')}
                  className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs text-slate-700 hover:bg-slate-100"
                >
                  <FolderOpen className="h-3.5 w-3.5" /> 浏览
                </button>
              </div>
            </div>
          )}
        </section>

        {/* iPhone Finder Backup Import (Zero SIP / Zero Key) */}
        <form
          onSubmit={handleImportIos}
          className="rounded-2xl border border-teal-200 bg-teal-50/40 p-5"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2 font-semibold text-slate-900">
              <Smartphone className="h-4 w-4 text-teal-600" />
              <span className="text-sm">
                {IS_WINDOWS ? 'iPhone 本地备份导入（iTunes / Apple 设备，免密钥）' : 'iPhone 访达本地备份导入（免关 SIP / 免密钥）'}
              </span>
            </div>
            <span className="rounded-full bg-teal-100 px-2.5 py-0.5 text-[10px] font-medium text-teal-800">
              推荐 · 零系统改动
            </span>
          </div>
          <p className="mt-1 text-xs text-slate-500">
            「导入」会把备份里的微信记录只读整理到独立本地库 <code className="rounded bg-white px-1 py-0.5" data-testid="vault-dir">
              {vaultDir ?? (IS_WINDOWS ? '%USERPROFILE%\\.liwechat\\vault' : '~/.liwechat/vault')}
            </code>，绝不修改原备份。后台运行，切换页面不会中断；重复导入只会补上新增的消息。备份可以放在本机，也可以放在移动硬盘上。
          </p>
          <div className="mt-3 flex flex-wrap items-center gap-1.5">
            <span className="text-[11px] text-slate-500">已发现的备份:</span>
            {iosBackups.length === 0 && (
              <span className="text-[11px] text-slate-400">
                {loadingParts.has('ios') ? '查找中…' : '未发现（可点「怎么做备份？」查看步骤）'}
              </span>
            )}
            {iosBackups.map((b) => (
              <button
                key={b.path}
                type="button"
                onClick={() => setIosPath(b.path)}
                className={`rounded-full px-3 py-1 text-[11px] transition ${
                  b.path === iosPath.trim() ? 'ring-2 ring-teal-500 ' : ''
                }${
                  b.is_encrypted
                    ? 'bg-amber-100 text-amber-800 hover:bg-amber-200'
                    : 'bg-teal-100 text-teal-800 hover:bg-teal-200'
                }`}
              >
                {b.location && b.location !== 'internal' ? `${locationLabel(b.location, b.volume_name)} · ` : ''}
                {b.device_name || b.udid.slice(0, 8)} · {fmtDateTime(b.last_backup_ts).slice(0, 10)} ·{' '}
                {b.is_encrypted ? '已加密' : b.has_wechat ? `含微信(${b.account_hashes.length})` : '无微信'}
              </button>
            ))}
            <button
              type="button"
              onClick={() => refreshAll().catch(console.error)}
              className="inline-flex items-center gap-1 rounded-full px-2 py-1 text-[11px] text-slate-500 hover:bg-white hover:text-slate-700"
              title="重新查找本机备份"
            >
              <RefreshCw className="h-3 w-3" /> 刷新
            </button>
            <button
              type="button"
              onClick={() => setShowIosGuide((v) => !v)}
              className="rounded-full px-2 py-1 text-[11px] font-medium text-teal-700 hover:bg-white"
            >
              怎么做备份？
            </button>
          </div>
          {iosRecent.filter((r) => !iosBackups.some((b) => b.path === r.path)).length > 0 && (
            <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
              <span className="text-[11px] text-slate-500">最近使用:</span>
              {iosRecent
                .filter((r) => !iosBackups.some((b) => b.path === r.path))
                .map((r) => (
                  <span key={r.path} className="inline-flex items-center">
                    <button
                      type="button"
                      onClick={() => setIosPath(r.path)}
                      title={r.path}
                      className={`inline-flex items-center gap-1 rounded-l-full border border-slate-200 bg-white px-3 py-1 text-[11px] text-slate-700 hover:bg-slate-50 ${
                        r.path === iosPath.trim() ? 'ring-2 ring-teal-500' : ''
                      }`}
                    >
                      {r.volume ? <HardDrive className="h-3 w-3 text-slate-500" /> : null}
                      {r.volume ? `${locationLabel(r.location ?? 'external', r.volume)} · ` : ''}
                      {backupLabel({ device_name: r.device, last_backup_ts: r.ts })}
                    </button>
                    <button
                      type="button"
                      title="从列表移除（不会删除备份）"
                      onClick={() => {
                        const next = iosRecent.filter((x) => x.path !== r.path);
                        setIosRecent(next);
                        writeRecentIos(next);
                      }}
                      className="rounded-r-full border border-l-0 border-slate-200 bg-white px-1.5 py-1 text-[11px] text-slate-400 hover:text-slate-700"
                    >
                      ×
                    </button>
                  </span>
                ))}
            </div>
          )}
          {showIosGuide && (
            <div className="mt-3 rounded-xl border border-teal-200 bg-white p-3.5 text-[11px] leading-relaxed text-slate-600">
              {IS_WINDOWS ? (
                <>
                  <div className="mb-1.5 text-xs font-semibold text-slate-800">在 Windows 电脑上做一份 iPhone 备份（约 10–60 分钟）</div>
                  <ol className="list-decimal space-y-1 pl-4">
                    <li>
                      在 Microsoft Store 安装「Apple 设备」App（Windows 10/11 推荐），或者安装 iTunes；两种都可以，本程序都能自动找到备份。
                    </li>
                    <li>用数据线把 iPhone 连到电脑，iPhone 上点「信任此电脑」并输入锁屏密码。</li>
                    <li>打开「Apple 设备」App（或 iTunes），点你的 iPhone，进入「通用」（iTunes 里是「摘要」）。</li>
                    <li>选「将 iPhone 上的所有数据备份到此电脑」。</li>
                    <li>
                      <b>不要勾选「加密本地备份」</b>（已勾选的话取消，需要输入当初设的备份密码），加密备份无法读取。
                    </li>
                    <li>点「立即备份」，等进度走完，再回到这里点「刷新」，备份就会出现在上面。</li>
                  </ol>
                  <div className="mt-2 text-slate-500">
                    想节省空间：导入完成后，可以把备份文件夹（名字是一长串设备 ID）整个拷到移动硬盘，核对无误后再在「Apple 设备」App 的「管理备份」（iTunes 是「编辑 → 偏好设置 → 设备」）里删除电脑上那份；以后要用时插上硬盘，在下面选那个文件夹即可。注意 Windows 可能给硬盘换盘符（比如从 E: 变成 F:），找不到时重新选一次文件夹就行。
                  </div>
                </>
              ) : (
                <>
                  <div className="mb-1.5 text-xs font-semibold text-slate-800">在 Mac 上做一份 iPhone 备份（约 10–60 分钟）</div>
                  <ol className="list-decimal space-y-1 pl-4">
                    <li>用数据线把 iPhone 连到 Mac，iPhone 上点「信任此电脑」。</li>
                    <li>打开「访达」，在左侧栏点你的 iPhone。</li>
                    <li>在「通用」里选「将 iPhone 上的所有数据备份到此 Mac」。</li>
                    <li>
                      <b>不要勾选「加密本地备份」</b>（已勾选的话取消，需要输入当初设的备份密码），加密备份无法读取。
                    </li>
                    <li>点「立即备份」，等进度走完，再回到这里点「刷新」，备份就会出现在上面。</li>
                  </ol>
                  <div className="mt-2 text-slate-500">
                    想节省空间：导入完成后，可以把备份文件夹（名字是一长串设备 ID）整个拷到移动硬盘，核对无误后再在访达「管理备份」里删除本机那份；以后要用时插上硬盘，在下面选那个文件夹即可。
                  </div>
                </>
              )}
            </div>
          )}
          <div className="mt-3 flex flex-wrap gap-2">
            <input
              value={iosPath}
              onChange={(e) => setIosPath(e.target.value)}
              placeholder={
                IS_WINDOWS
                  ? '选择 MobileSync\\Backup\\<设备ID> 或移动硬盘上的 iPhone 备份文件夹'
                  : '选择 MobileSync/Backup/<设备ID> 或移动硬盘上的 iPhone 备份文件夹'
              }
              className="min-w-[260px] flex-1 rounded-lg border border-teal-200 bg-white px-3 py-2 text-xs outline-none focus:border-teal-500"
            />
            <button
              type="button"
              onClick={() => handlePick('folder', '选择 iPhone 备份文件夹', setIosPath)}
              className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-teal-200 bg-white px-3 py-2 text-xs font-medium text-slate-700 hover:bg-teal-50"
            >
              <FolderOpen className="h-3.5 w-3.5" /> 选择文件夹
            </button>
            <button
              type="submit"
              disabled={busy === 'ios' || activeJob?.status === 'running' || iosBlocked}
              title={iosBlockedReason}
              className="shrink-0 rounded-lg bg-teal-600 px-5 py-2 text-xs font-semibold text-white hover:bg-teal-700 disabled:opacity-60"
            >
              {activeJob?.kind === 'ios_import' && activeJob.status === 'running'
                ? '后台导入中…'
                : '导入 iPhone 备份'}
            </button>
            <button
              type="button"
              onClick={handleBackfillIosFiles}
              disabled={busy === 'ios-backfill' || activeJob?.status === 'running' || iosBlocked}
              title={iosBlockedReason}
              className="shrink-0 rounded-lg border border-blue-200 bg-blue-50 px-3.5 py-2 text-xs font-semibold text-blue-700 hover:bg-blue-100 disabled:opacity-60"
            >
              {activeJob?.kind === 'ios_backfill_files' && activeJob.status === 'running'
                ? '补导文件中…'
                : '补导聊天文件 (免字典)'}
            </button>
          </div>
          {iosPath.trim() && (iosInspecting || iosInspect) && (
            <IosInspectCard
              inspect={iosInspect}
              loading={iosInspecting}
              slow={iosInspectSlow}
              onChoose={(path) => setIosPath(path)}
            />
          )}

          {/* iOS WeChat ZSTD dictionary panel */}
          <div className="mt-4 rounded-xl border border-teal-200/80 bg-white/90 p-3.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-2 text-xs font-semibold text-slate-800">
                <span>iOS 微信压缩消息解压字典（MsgDict.zstd / .ipa）</span>
                <span
                  className={`rounded-full px-2 py-0.5 text-[10px] font-medium ${
                    iosDictStatus?.installed
                      ? 'bg-emerald-100 text-emerald-700'
                      : 'bg-amber-100 text-amber-800'
                  }`}
                >
                  {iosDictStatus?.installed
                    ? `${iosDictStatus.source === 'bundled' ? '已内置' : '已导入'} (dict_id=${iosDictStatus.dict_id ?? '-'})`
                    : !iosDictStatus && loadingParts.has('dict')
                    ? '检测中…'
                    : '未安装'}
                </span>
                {iosDictStatus?.has_corrupted ||
                (typeof iosDictStatus?.corrupted_count === 'number' && iosDictStatus.corrupted_count > 0) ? (
                  <span className="rounded-full bg-rose-100 px-2 py-0.5 text-[10px] font-medium text-rose-700">
                    {typeof iosDictStatus.corrupted_count === 'number'
                      ? `待解压消息 ${iosDictStatus.corrupted_count.toLocaleString()} 条`
                      : '检测到待解压压缩消息'}
                  </span>
                ) : null}
                {typeof iosDictStatus?.misfiled_count === 'number' && iosDictStatus.misfiled_count > 0 ? (
                  <span
                    className="rounded-full bg-rose-100 px-2 py-0.5 text-[10px] font-medium text-rose-700"
                    title="旧版「补导聊天文件」把链接、小程序等消息误标成了文件。保留 iPhone 备份，点「一键解压修复压缩消息」即可从备份按原样恢复。"
                  >
                    {`待恢复误标文件 ${iosDictStatus.misfiled_count.toLocaleString()} 条`}
                  </span>
                ) : null}
              </div>
              <div className="flex flex-wrap gap-1.5">
                <button
                  type="button"
                  onClick={() => handleRepairIosZstd(true)}
                  disabled={busy === 'ios-repair-senders' || activeJob?.status === 'running' || iosBlocked}
                  title={iosBlockedReason}
                  className="rounded-lg border border-amber-300 bg-amber-50 px-3 py-1.5 text-[11px] font-semibold text-amber-800 hover:bg-amber-100 disabled:opacity-50"
                >
                  {busy === 'ios-repair-senders' ? '启动中…' : '修复群媒体发送者 (免字典)'}
                </button>
                <button
                  type="button"
                  onClick={() => handleRepairIosZstd(false)}
                  disabled={!iosDictStatus?.installed || busy === 'ios-repair' || activeJob?.status === 'running' || iosBlocked}
                  title={iosBlockedReason}
                  className="rounded-lg bg-amber-600 px-3 py-1.5 text-[11px] font-semibold text-white hover:bg-amber-700 disabled:opacity-50"
                >
                  {activeJob?.kind === 'ios_repair_zstd' && activeJob.status === 'running'
                    ? '修复中…'
                    : '一键解压修复压缩消息'}
                </button>
              </div>
            </div>
            <p className="mt-1 text-[11px] text-slate-500">
              iOS 微信 8.x 会用自定义字典（<code className="rounded bg-slate-100 px-1">WeChat.app/MsgDict.zstd</code>，不在 iPhone 备份中）压缩部分长消息、链接卡片、表情与撤回记录。程序已内置该字典（dict_id=5），可直接一键还原；如遇新版微信更换字典，可在下方导入 <code className="rounded bg-slate-100 px-1">MsgDict.zstd</code> 或微信 <code className="rounded bg-slate-100 px-1">.ipa</code>，导入的字典优先使用。
            </p>
            <div className="mt-2.5 flex flex-wrap gap-2">
              <input
                value={iosDictPath}
                onChange={(e) => setIosDictPath(e.target.value)}
                placeholder="选择 MsgDict.zstd 或 iOS 微信 .ipa 安装包"
                className="min-w-[220px] flex-1 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs outline-none focus:border-teal-500"
              />
              <button
                type="button"
                onClick={() => handlePick('file', '选择 MsgDict.zstd 或微信 .ipa 文件', setIosDictPath)}
                className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-slate-200 bg-slate-50 px-2.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100"
              >
                <FolderOpen className="h-3.5 w-3.5" /> 选择文件
              </button>
              <button
                type="button"
                onClick={handleInstallIosDict}
                disabled={!iosDictPath.trim() || busy === 'ios-dict'}
                className="shrink-0 rounded-lg bg-slate-900 px-3.5 py-1.5 text-xs font-medium text-white hover:bg-slate-800 disabled:opacity-50"
              >
                {busy === 'ios-dict' ? '解析中…' : '导入字典'}
              </button>
            </div>
          </div>
        </form>

        {/* Database maintenance (FTS5 rowid, VACUUM, thumbnail backfill & unnamed group titles) */}
        <section className="flex flex-col gap-3 rounded-xl border border-slate-200 bg-white px-4 py-3.5 sm:flex-row sm:items-center sm:justify-between">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2 text-xs font-semibold text-slate-900">
              <span>数据库维护（FTS5 索引 / VACUUM 回收空间 / 缩略图标记）</span>
              {ftsStatus && (
                <span
                  className={`rounded-full px-2 py-0.5 text-[10px] font-medium ${
                    ftsStatus.uses_rowid
                      ? 'bg-emerald-100 text-emerald-700'
                      : 'bg-amber-100 text-amber-800'
                  }`}
                >
                  {ftsStatus.uses_rowid ? 'FTS5 已是紧凑 rowid 模式' : '待升级为紧凑 rowid 模式'}
                </span>
              )}
              {ftsStatus && ftsStatus.unnamed_groups > 0 && (
                <span className="rounded-full bg-slate-100 px-2 py-0.5 text-[10px] text-slate-600">
                  无名群 {ftsStatus.unnamed_groups} 个
                </span>
              )}
              {ftsStatus && ftsStatus.has_thumbnail_candidates && (
                <span className="rounded-full bg-amber-50 px-2 py-0.5 text-[10px] text-amber-700">
                  {typeof ftsStatus.thumbnail_candidates === 'number'
                    ? `待标记缩略图 ${ftsStatus.thumbnail_candidates.toLocaleString()} 条`
                    : '含待标记缩略图'}
                </span>
              )}
            </div>
            <p className="mt-1 text-[11px] text-slate-500">
              重建索引可升级为 <code className="rounded bg-slate-100 px-1">rowid</code> 模式并释放数据库内部空闲页（让修复/OCR 提速数千倍）；要真正缩小磁盘文件体积，请随后执行「压缩数据库 (VACUUM)」。
            </p>
            {ftsStatus && (
              <div className="mt-1.5 flex flex-wrap gap-3 text-[11px] text-slate-600">
                <span>库文件：{fmtBytes(ftsStatus.db_size_bytes)}</span>
                <span>可回收空闲页：{fmtBytes(ftsStatus.freelist_bytes)}</span>
                <span className={ftsStatus.can_vacuum ? 'text-emerald-700' : 'text-rose-600'}>
                  磁盘可用：{fmtBytes(ftsStatus.disk_free_bytes)}
                  {!ftsStatus.can_vacuum
                    ? `（安全执行 VACUUM 至少需 ${fmtBytes(ftsStatus.vacuum_required_bytes)}）`
                    : ''}
                </span>
              </div>
            )}
          </div>
          <div className="flex shrink-0 flex-wrap gap-2">
            <button
              type="button"
              onClick={handleRebuildFts}
              disabled={busy === 'rebuild-fts' || activeJob?.status === 'running'}
              className="rounded-lg bg-slate-900 px-3.5 py-1.5 text-xs font-medium text-white hover:bg-slate-800 disabled:opacity-50"
            >
              {activeJob?.kind === 'rebuild_fts' && activeJob.status === 'running'
                ? '重建中…'
                : '重建索引 & 补全群名'}
            </button>
            <button
              type="button"
              onClick={handleVacuumDb}
              disabled={
                busy === 'vacuum' ||
                activeJob?.status === 'running' ||
                (ftsStatus !== null && !ftsStatus.can_vacuum)
              }
              title={
                ftsStatus && !ftsStatus.can_vacuum
                  ? `磁盘可用空间不足，安全执行 VACUUM 至少需 ${fmtBytes(ftsStatus.vacuum_required_bytes)}`
                  : '执行 SQLite VACUUM 回收空闲页并缩小 vault.db'
              }
              className="rounded-lg border border-slate-300 bg-white px-3.5 py-1.5 text-xs font-medium text-slate-800 hover:bg-slate-50 disabled:opacity-50"
            >
              {activeJob?.kind === 'vacuum' && activeJob.status === 'running'
                ? '压缩中…'
                : '压缩数据库 (VACUUM)'}
            </button>
            <button
              type="button"
              onClick={handleBackfillThumbnails}
              disabled={busy === 'backfill-thumbs' || activeJob?.status === 'running'}
              className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-1.5 text-xs font-medium text-amber-800 hover:bg-amber-100 disabled:opacity-50"
            >
              {activeJob?.kind === 'backfill_thumbnails' && activeJob.status === 'running'
                ? '标记中…'
                : '标记已有缩略图'}
            </button>
          </div>
        </section>

        {/* Unused media cleanup */}
        <section className="flex flex-col gap-3 rounded-xl border border-slate-200 bg-white px-4 py-3.5 sm:flex-row sm:items-center sm:justify-between">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2 text-xs font-semibold text-slate-900">
              <span>清理无引用媒体</span>
              {unusedMedia && (
                <span
                  className={`rounded-full px-2 py-0.5 text-[10px] font-medium ${
                    unusedMedia.total_files > 0 ? 'bg-amber-100 text-amber-800' : 'bg-emerald-100 text-emerald-700'
                  }`}
                >
                  {unusedMedia.total_files > 0
                    ? `可清理 ${unusedMedia.total_files.toLocaleString()} 个 · ${fmtBytes(unusedMedia.total_bytes)}`
                    : '没有需要清理的文件'}
                </span>
              )}
            </div>
            <p className="mt-1 text-[11px] text-slate-500">
              找出没有被任何消息或头像使用的媒体（例如旧版误挂的卡片缩略图），以及中断写入留下的临时文件、重复副本和过期预览缓存。先扫描查看数量和大小，确认后才删除，删除后无法恢复。
              {IS_WINDOWS
                ? 'Windows 上导入时媒体是完整复制到聊天库的，和 iPhone 备份互不影响，清理后空间会立即释放。'
                : '在 Mac 上，和备份同盘导入的媒体与 iPhone 备份共用磁盘空间（APFS 克隆），要等备份也删除后，空间才会完全释放。'}
            </p>
            {unusedMedia && unusedMedia.total_files > 0 && (
              <div className="mt-1.5 flex flex-wrap gap-3 text-[11px] text-slate-600">
                <span>
                  无引用媒体 {unusedMedia.unused_assets.toLocaleString()} 个（{fmtBytes(unusedMedia.unused_asset_bytes)}）
                </span>
                {unusedMedia.unused_by_ext.slice(0, 4).map((e) => (
                  <span key={e.ext} className="text-slate-500">
                    .{e.ext} {e.count.toLocaleString()} 个 · {fmtBytes(e.bytes)}
                  </span>
                ))}
                {unusedMedia.tmp_files + unusedMedia.stray_files + unusedMedia.cache_files > 0 && (
                  <span>
                    临时/重复/缓存文件{' '}
                    {(unusedMedia.tmp_files + unusedMedia.stray_files + unusedMedia.cache_files).toLocaleString()} 个（
                    {fmtBytes(unusedMedia.tmp_bytes + unusedMedia.stray_bytes + unusedMedia.cache_bytes)}）
                  </span>
                )}
              </div>
            )}
          </div>
          <div className="flex shrink-0 flex-wrap gap-2">
            <button
              type="button"
              onClick={handleScanUnusedMedia}
              disabled={busy === 'scan-unused-media' || activeJob?.status === 'running'}
              className="rounded-lg border border-slate-300 bg-white px-3.5 py-1.5 text-xs font-medium text-slate-800 hover:bg-slate-50 disabled:opacity-50"
            >
              {busy === 'scan-unused-media' ? '扫描中…' : unusedMedia ? '重新扫描' : '扫描'}
            </button>
            <button
              type="button"
              onClick={handleCleanUnusedMedia}
              disabled={
                !unusedMedia ||
                unusedMedia.total_files === 0 ||
                busy === 'clean-unused-media' ||
                activeJob?.status === 'running'
              }
              className="rounded-lg bg-rose-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-rose-700 disabled:opacity-50"
            >
              {activeJob?.kind === 'clean_unused_media' && activeJob.status === 'running' ? '清理中…' : '清理'}
            </button>
          </div>
        </section>

        {/* Secondary Action Cards */}
        <div className="grid gap-4 lg:grid-cols-2">
          <form
            onSubmit={handleScan}
            className="flex flex-col gap-3 rounded-xl border border-slate-200 bg-white p-4"
          >
            <div className="flex items-center gap-2 font-semibold text-slate-900">
              <FolderSearch className="h-4 w-4 text-blue-600" />
              <span className="text-sm">扫描登记官方 RMFH 备份</span>
            </div>
            <div className="flex gap-2">
              <input
                value={scanPath}
                onChange={(e) => setScanPath(e.target.value)}
                placeholder="选择 Backup 或 Backup/<账号> 文件夹"
                className="min-w-0 flex-1 rounded-lg border border-slate-200 px-3 py-1.5 text-xs outline-none focus:border-blue-500"
              />
              <button
                type="button"
                onClick={() => handlePick('folder', '选择微信官方备份文件夹', setScanPath)}
                className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-slate-200 bg-slate-50 px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100"
              >
                <FolderOpen className="h-3.5 w-3.5" /> 选择文件夹
              </button>
            </div>
            {readiness && readiness.suggested_backup_dirs.length > 0 && (
              <div className="flex flex-wrap items-center gap-1.5">
                <span className="text-[10px] text-slate-400">快捷填入:</span>
                {readiness.suggested_backup_dirs.map((dir) => (
                  <button
                    key={dir}
                    type="button"
                    onClick={() => setScanPath(dir)}
                    className="max-w-[260px] truncate rounded-full bg-blue-50 px-2.5 py-0.5 text-[10px] text-blue-700 hover:bg-blue-100"
                  >
                    {dir}
                  </button>
                ))}
              </div>
            )}
            <button
              type="submit"
              disabled={busy === 'scan'}
              className="mt-auto rounded-lg bg-blue-600 py-2 text-xs font-medium text-white hover:bg-blue-700 disabled:opacity-60"
            >
              {busy === 'scan' ? '扫描中...' : '扫描并登记台账'}
            </button>
          </form>

          <form
            onSubmit={handleImport}
            className="flex flex-col gap-3 rounded-xl border border-slate-200 bg-white p-4"
          >
            <div className="flex items-center gap-2 font-semibold text-slate-900">
              <HardDriveDownload className="h-4 w-4 text-violet-600" />
              <span className="text-sm">导入归档 / 合并旧 Vault</span>
            </div>
            <div className="flex gap-2">
              <input
                value={importPath}
                onChange={(e) => setImportPath(e.target.value)}
                placeholder="选择 .zip 归档包或另一 Vault 目录"
                className="min-w-0 flex-1 rounded-lg border border-slate-200 px-3 py-1.5 text-xs outline-none focus:border-violet-500"
              />
              <button
                type="button"
                onClick={() => handlePick('file', '选择 liwechat .zip 归档包', setImportPath)}
                className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-slate-200 bg-slate-50 px-2.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100"
              >
                <FolderOpen className="h-3.5 w-3.5" /> 文件
              </button>
              <button
                type="button"
                onClick={() => handlePick('folder', '选择要合并的 Vault 目录', setImportPath)}
                className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-slate-200 bg-slate-50 px-2.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100"
              >
                目录
              </button>
            </div>
            <p className="text-[11px] text-slate-400">
              自动去重合并联系人、消息与全部媒体文件
            </p>
            <button
              type="submit"
              disabled={busy === 'import'}
              className="mt-auto rounded-lg bg-violet-600 py-2 text-xs font-medium text-white hover:bg-violet-700 disabled:opacity-60"
            >
              {busy === 'import' ? '导入中...' : '导入并合并'}
            </button>
          </form>
        </div>

        {verifyRes && !verifyRes.ok && (
          <div className="rounded-xl border border-rose-200 bg-rose-50 p-4 text-xs text-rose-700">
            <div className="font-semibold">检测到异常媒体文件：</div>
            <ul className="mt-1 list-disc pl-5">
              {verifyRes.media_bad.map((b) => (
                <li key={b.sha256}>
                  {b.rel_path} — {b.error}
                </li>
              ))}
            </ul>
          </div>
        )}

        {/* Registered Official Backups */}
        <section className="overflow-hidden rounded-xl border border-slate-200 bg-white">
          <div className="border-b border-slate-200 px-5 py-3 text-sm font-semibold text-slate-900">
            已登记的官方 RMFH 备份包 ({rawBackups.length})
          </div>
          {rawBackups.length === 0 ? (
            <div className="p-8 text-center text-xs text-slate-400">暂未登记任何官方备份包</div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-left text-xs">
                <thead className="border-b border-slate-100 bg-slate-50 text-slate-500">
                  <tr>
                    <th className="px-4 py-2.5 font-medium">备份名</th>
                    <th className="px-4 py-2.5 font-medium">来源设备</th>
                    <th className="px-4 py-2.5 font-medium">包含会话 (wxid)</th>
                    <th className="px-4 py-2.5 font-medium">时间跨度</th>
                    <th className="px-4 py-2.5 font-medium">体积 / 媒体</th>
                    <th className="px-4 py-2.5 font-medium">RMFH 校验</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100">
                  {rawBackups.map((rb) => (
                    <tr key={rb.id} className="hover:bg-slate-50">
                      <td className="px-4 py-3 font-medium text-slate-800">
                        <div>{rb.package_name || rb.account_hint || '-'}</div>
                        <div className="max-w-xs truncate text-[10px] text-slate-400">
                          {rb.root_path}
                        </div>
                      </td>
                      <td className="px-4 py-3 text-slate-600">{rb.device_name || '-'}</td>
                      <td className="px-4 py-3 font-mono text-[11px] text-slate-600">
                        {rb.chat_wxids.join(', ') || '-'}
                      </td>
                      <td className="px-4 py-3 text-slate-500">
                        {fmtDateTime(rb.min_ts).slice(0, 10)} ~ {fmtDateTime(rb.max_ts).slice(0, 10)}
                      </td>
                      <td className="px-4 py-3 text-slate-600">
                        {fmtBytes(rb.total_size_bytes)} · {rb.media_file_count} 媒体
                      </td>
                      <td className="px-4 py-3">
                        <span
                          className={`rounded-full px-2 py-0.5 text-[11px] font-medium ${
                            rb.integrity_ok
                              ? 'bg-emerald-50 text-emerald-700'
                              : 'bg-rose-50 text-rose-700'
                          }`}
                        >
                          {rb.integrity_ok ? '完整' : '异常'}
                        </span>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>

        {/* Sync Runs */}
        <section className="overflow-hidden rounded-xl border border-slate-200 bg-white">
          <div className="border-b border-slate-200 px-5 py-3 text-sm font-semibold text-slate-900">
            Vault 同步与导入批次 ({runs.length})
          </div>
          {runs.length === 0 ? (
            <div className="p-8 text-center text-xs text-slate-400">暂无同步批次记录</div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-left text-xs">
                <thead className="border-b border-slate-100 bg-slate-50 text-slate-500">
                  <tr>
                    <th className="px-4 py-2.5 font-medium">批次</th>
                    <th className="px-4 py-2.5 font-medium">来源类型</th>
                    <th className="px-4 py-2.5 font-medium">账号</th>
                    <th className="px-4 py-2.5 font-medium">状态</th>
                    <th className="px-4 py-2.5 font-medium">新增消息</th>
                    <th className="px-4 py-2.5 font-medium">去重跳过</th>
                    <th className="px-4 py-2.5 font-medium">新增媒体</th>
                    <th className="px-4 py-2.5 font-medium">完成时间</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100">
                  {runs.map((r) => (
                    <tr key={r.id} className="hover:bg-slate-50">
                      <td className="px-4 py-2.5 text-slate-400">#{r.id}</td>
                      <td className="px-4 py-2.5 font-medium text-slate-700">{r.source_type}</td>
                      <td className="px-4 py-2.5 text-slate-600">{r.account_id || '-'}</td>
                      <td className="px-4 py-2.5">
                        <span
                          className={`rounded-full px-2 py-0.5 text-[11px] font-medium ${
                            r.status === 'ok'
                              ? 'bg-emerald-50 text-emerald-700'
                              : r.status === 'running'
                              ? 'bg-amber-50 text-amber-700'
                              : 'bg-rose-50 text-rose-700'
                          }`}
                        >
                          {r.status}
                        </span>
                      </td>
                      <td className="px-4 py-2.5 text-slate-700">{r.new_messages}</td>
                      <td className="px-4 py-2.5 text-slate-500">{r.skipped_messages}</td>
                      <td className="px-4 py-2.5 text-slate-700">{r.new_media}</td>
                      <td className="px-4 py-2.5 text-slate-400">{fmtDateTime(r.finished_at)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      </div>
    </div>
  );
}


function IosInspectCard({
  inspect,
  loading,
  slow,
  onChoose,
}: {
  inspect: IosBackupInspect | null;
  loading: boolean;
  slow?: boolean;
  onChoose: (path: string) => void;
}) {
  if (loading && !inspect) {
    return (
      <div className="mt-2.5 flex items-center gap-2 rounded-xl border border-slate-200 bg-white px-3.5 py-2.5 text-[11px] text-slate-500">
        <Loader2 className="h-3.5 w-3.5 animate-spin" /> 正在检查这份备份…
        {slow && (
          <span className="text-slate-400">
            备份较大或在移动硬盘上，第一次检查可能要几十秒，请稍等；之后再打开会快很多。
          </span>
        )}
      </div>
    );
  }
  if (!inspect) return null;
  const ok = inspect.status === 'ok' || inspect.status === 'warning';
  const tone =
    inspect.status === 'ok'
      ? 'border-emerald-200 bg-emerald-50/70'
      : inspect.status === 'warning'
        ? 'border-amber-200 bg-amber-50/70'
        : inspect.status === 'choose'
          ? 'border-sky-200 bg-sky-50/70'
          : 'border-rose-200 bg-rose-50/70';
  const b = inspect.backup;
  return (
    <div className={`mt-2.5 rounded-xl border px-3.5 py-2.5 text-[11px] text-slate-700 ${tone}`}>
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
        {loading ? (
          <Loader2 className="h-3.5 w-3.5 animate-spin text-slate-400" />
        ) : inspect.status === 'ok' ? (
          <CheckCircle2 className="h-3.5 w-3.5 text-emerald-600" />
        ) : inspect.status === 'warning' ? (
          <AlertTriangle className="h-3.5 w-3.5 text-amber-600" />
        ) : inspect.status === 'choose' ? (
          <FolderSearch className="h-3.5 w-3.5 text-sky-600" />
        ) : (
          <XCircle className="h-3.5 w-3.5 text-rose-600" />
        )}
        {b && ok ? (
          <span className="font-semibold text-slate-900">
            {b.device_name || 'iPhone'}
            {b.product_version ? `（iOS ${b.product_version}）` : ''} · 备份于 {fmtDateTime(b.last_backup_ts).slice(0, 16)} · 含微信账号 {b.account_hashes.length} 个
          </span>
        ) : (
          <span className="font-semibold text-slate-900">{inspect.message}</span>
        )}
        {inspect.location && (
          <span className="inline-flex items-center gap-1 rounded-full bg-white/80 px-2 py-0.5 text-[10px] text-slate-600">
            {inspect.location !== 'internal' ? <HardDrive className="h-3 w-3" /> : null}
            {locationLabel(inspect.location, inspect.volume_name)}
          </span>
        )}
      </div>
      {inspect.hint && <div className="mt-1 text-slate-600">{inspect.hint}</div>}
      {inspect.notes.map((n) => (
        <div key={n} className="mt-1 text-slate-600">
          · {n}
        </div>
      ))}
      {ok &&
        inspect.imported_accounts.map((a) => (
          <div key={a.account_hash} className="mt-1 text-slate-600">
            {a.imported ? (
              <>
                · 已导入过{a.nickname ? `（${a.nickname}）` : ''}：库里 {Number(a.message_count || 0).toLocaleString()} 条消息，最新到{' '}
                {fmtDateTime(a.latest_message_ts).slice(0, 16)}
                {a.last_import_ts ? `，上次导入 ${fmtDateTime(a.last_import_ts).slice(0, 16)}` : ''}。
                {b?.last_backup_ts && a.latest_message_ts && b.last_backup_ts <= a.latest_message_ts
                  ? ' 这份备份不比库里新，再导入不会有新消息。'
                  : ' 再导入只会补上新增的消息。'}
              </>
            ) : (
              <>· 还没导入过这个微信账号，点「导入 iPhone 备份」开始。</>
            )}
          </div>
        ))}
      {ok && inspect.integrity && (
        <div className="mt-1 text-slate-600" data-testid="ios-integrity">
          · 完整性：已逐个核对全部 {inspect.integrity.db_files} 个微信数据库文件
          {inspect.integrity.sampled_files > 0 &&
            `；图片、视频等文件为抽样检查（分散抽查 ${inspect.integrity.sampled_files} 个${
              inspect.integrity.sampled_missing ? `，缺失 ${inspect.integrity.sampled_missing} 个` : '，均存在'
            }），不是逐个全量校验`}
          。
        </div>
      )}
      {ok && inspect.same_volume_as_vault === false && inspect.vault_free_bytes !== null && (
        <div className="mt-1 text-slate-500">· 系统盘当前可用 {fmtBytes(inspect.vault_free_bytes)}。</div>
      )}
      {inspect.status === 'choose' && (
        <div className="mt-1.5 flex flex-wrap gap-1.5">
          {inspect.candidates.map((c) => (
            <button
              key={c.path}
              type="button"
              title={c.path}
              onClick={() => onChoose(c.path)}
              className={`rounded-full px-3 py-1 text-[11px] ${
                c.is_encrypted || !c.has_wechat
                  ? 'bg-slate-100 text-slate-500 hover:bg-slate-200'
                  : 'bg-teal-100 text-teal-800 hover:bg-teal-200'
              }`}
            >
              {backupLabel(c)} · {c.is_encrypted ? '已加密' : c.has_wechat ? '含微信' : '无微信'} · 文件夹 …{folderTail(c.path)}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}
