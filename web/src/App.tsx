import { useEffect, useRef, useState } from 'react';
import {
  BarChart3,
  Bot,
  CheckCircle2,
  Download,
  FolderArchive,
  Image as ImageIcon,
  Loader2,
  MessageSquare,
  Search,
  X,
  XCircle,
} from 'lucide-react';
import { api, fmtBytes } from './api';
import AgentView from './components/AgentView';
import AnalyticsView from './components/AnalyticsView';
import BackupsView from './components/BackupsView';
import ChatsView from './components/ChatsView';
import ExportView from './components/ExportView';
import MediaView from './components/MediaView';
import SearchView from './components/SearchView';
import type { BackgroundJob, JumpTarget } from './types';

type Tab = 'chats' | 'media' | 'search' | 'backups' | 'export' | 'analytics' | 'ai';

const NAV_ITEMS: { key: Tab; label: string; icon: any }[] = [
  { key: 'chats', label: '聊天', icon: MessageSquare },
  { key: 'media', label: '媒体', icon: ImageIcon },
  { key: 'search', label: '搜索', icon: Search },
  { key: 'backups', label: '备份', icon: FolderArchive },
  { key: 'export', label: '导出', icon: Download },
  { key: 'analytics', label: '统计', icon: BarChart3 },
  { key: 'ai', label: 'AI', icon: Bot },
];

export default function App() {
  const [tab, setTab] = useState<Tab>('chats');
  const [jumpTarget, setJumpTarget] = useState<JumpTarget | null>(null);
  const [exportPreset, setExportPreset] = useState<{ account_id: string; chat_id: string } | null>(null);
  const [vaultDir, setVaultDir] = useState('');
  const [activeJob, setActiveJob] = useState<BackgroundJob | null>(null);
  const [finishedJob, setFinishedJob] = useState<BackgroundJob | null>(null);
  const lastActiveIdRef = useRef<string | null>(null);

  useEffect(() => {
    api.health().then((h) => setVaultDir(h.vault_dir)).catch(console.error);
  }, []);

  const pollJobs = async () => {
    try {
      const snap = await api.jobs();
      if (snap.active) {
        lastActiveIdRef.current = snap.active.id;
        setActiveJob(snap.active);
      } else {
        if (lastActiveIdRef.current) {
          const done = snap.recent.find((j) => j.id === lastActiveIdRef.current);
          if (done) setFinishedJob(done);
          lastActiveIdRef.current = null;
        }
        setActiveJob(null);
      }
    } catch {
      // ignore transient error
    }
  };

  useEffect(() => {
    pollJobs();
    const timer = window.setInterval(() => {
      if (lastActiveIdRef.current) {
        pollJobs();
      }
    }, 1500);
    return () => window.clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const handleJobStarted = (job: BackgroundJob) => {
    lastActiveIdRef.current = job.id;
    setFinishedJob(null);
    setActiveJob(job);
  };

  const handleJump = async (target: JumpTarget) => {
    if (!target.account_id && target.message_id) {
      const ctx = await api.messageContext(target.message_id, 20);
      setJumpTarget({ account_id: ctx.account_id, chat_id: ctx.chat_id, message_id: ctx.target_id });
    } else {
      setJumpTarget(target);
    }
    setTab('chats');
  };

  const handleQuickExport = (account_id: string, chat_id: string) => {
    setExportPreset({ account_id, chat_id });
    setTab('export');
  };

  return (
    <div className="flex h-screen w-screen overflow-hidden bg-slate-100">
      {/* Left dark macOS-style navigation rail */}
      <aside className="flex w-18 shrink-0 flex-col items-center bg-slate-900 py-4 text-slate-300">
        <div
          title={vaultDir}
          className="mb-6 flex h-10 w-10 items-center justify-center rounded-xl bg-emerald-500 text-sm font-bold text-white shadow-md"
        >
          LW
        </div>
        <nav className="flex flex-1 flex-col gap-2">
          {NAV_ITEMS.map((item) => {
            const Icon = item.icon;
            const active = tab === item.key;
            return (
              <button
                key={item.key}
                onClick={() => setTab(item.key)}
                className={`relative flex w-13 flex-col items-center gap-1 rounded-xl py-2.5 text-[11px] font-medium transition ${
                  active
                    ? 'bg-emerald-500/20 text-emerald-400'
                    : 'text-slate-400 hover:bg-slate-800 hover:text-slate-200'
                }`}
              >
                <Icon className="h-5 w-5" />
                <span>{item.label}</span>
                {item.key === 'backups' && activeJob && (
                  <span className="absolute top-1.5 right-2 h-2 w-2 animate-pulse rounded-full bg-amber-400" />
                )}
              </button>
            );
          })}
        </nav>
      </aside>

      {/* Main content area */}
      <div className="flex min-w-0 flex-1 flex-col overflow-hidden">
        {activeJob && (
          <div className="border-b border-teal-200 bg-teal-50 px-5 py-2.5 text-xs text-teal-900">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2 font-medium">
                <Loader2 className="h-3.5 w-3.5 animate-spin text-teal-600" />
                <span>{activeJob.title}</span>
                <span className="text-teal-700">· {activeJob.stage}</span>
                {activeJob.total > 0 && (
                  <span className="rounded bg-teal-100 px-1.5 py-0.5 font-mono text-[11px] text-teal-800">
                    {activeJob.percent}%
                  </span>
                )}
              </div>
              <div className="flex items-center gap-2">
                <span className="text-[11px] text-teal-700">
                  后台运行中，切换页面不会中断
                </span>
                <button
                  onClick={() => api.cancelJob(activeJob.id).catch(console.error)}
                  className="rounded border border-teal-300 bg-white px-2 py-0.5 text-[11px] font-medium text-teal-800 hover:bg-teal-100"
                >
                  取消任务
                </button>
              </div>
            </div>
            {activeJob.detail && (
              <div className="mt-1 truncate text-[11px] text-teal-700">{activeJob.detail}</div>
            )}
            <div className="mt-1.5 h-1.5 w-full overflow-hidden rounded-full bg-teal-200/70">
              <div
                className="h-full rounded-full bg-teal-600 transition-all duration-300"
                style={{ width: `${activeJob.total > 0 ? activeJob.percent : 25}%` }}
              />
            </div>
          </div>
        )}
        {!activeJob && finishedJob && (
          <div
            className={`flex items-center justify-between gap-3 border-b px-5 py-2 text-xs ${
              finishedJob.status === 'ok'
                ? 'border-emerald-200 bg-emerald-50 text-emerald-900'
                : finishedJob.status === 'cancelled'
                  ? 'border-amber-200 bg-amber-50 text-amber-900'
                  : 'border-rose-200 bg-rose-50 text-rose-900'
            }`}
          >
            <div className="flex items-center gap-2">
              {finishedJob.status === 'ok' ? (
                <CheckCircle2 className="h-4 w-4 text-emerald-600" />
              ) : (
                <XCircle
                  className={`h-4 w-4 ${
                    finishedJob.status === 'cancelled' ? 'text-amber-600' : 'text-rose-600'
                  }`}
                />
              )}
              <span>
                {finishedJob.title}：
                {finishedJob.status === 'cancelled'
                  ? '已取消'
                  : finishedJob.status === 'ok'
                    ? finishedJob.kind === 'ios_import'
                      ? `已完成（新增 ${finishedJob.result?.new_messages ?? 0} 条消息，跳过 ${finishedJob.result?.skipped_messages ?? 0} 条重复，新增 ${finishedJob.result?.new_media ?? 0} 个媒体）`
                      : finishedJob.kind === 'ios_repair_zstd'
                        ? `已修复 ${finishedJob.result?.repaired_messages ?? 0} 条消息，补挂文件 ${finishedJob.result?.linked_files ?? 0} 个`
                        : finishedJob.kind === 'ios_backfill_files'
                          ? `已补挂 ${finishedJob.result?.attached_messages ?? 0} 个文件消息，新增 ${finishedJob.result?.new_files ?? 0} 个文件，涉及 ${finishedJob.result?.affected_conversations ?? 0} 个会话`
                          : finishedJob.kind === 'rebuild_fts'
                            ? `已重建紧凑 FTS5 索引（索引 ${finishedJob.result?.indexed ?? 0} 条，跳过乱码 ${finishedJob.result?.skipped_garbled ?? 0} 条），补全 ${finishedJob.result?.renamed_groups ?? 0} 个无名群标题`
                            : finishedJob.kind === 'vacuum'
                              ? `已完成（${fmtBytes(finishedJob.result?.before_size_bytes)} → ${fmtBytes(finishedJob.result?.after_size_bytes)}，释放 ${fmtBytes(finishedJob.result?.saved_bytes)}）`
                              : finishedJob.kind === 'backfill_thumbnails'
                                ? `已标记 ${finishedJob.result?.updated_messages ?? 0} 条历史缩略图消息`
                                : finishedJob.kind === 'verify_vault'
                                  ? finishedJob.result?.ok
                                    ? `体检通过：数据库正常，已校验 ${finishedJob.result?.media_checked ?? 0} 个媒体文件 SHA-256`
                                    : `体检发现问题：DB=${finishedJob.result?.db_ok}，异常媒体 ${finishedJob.result?.media_bad_count ?? 0}/${finishedJob.result?.media_checked ?? 0}`
                                  : finishedJob.kind === 'index_content'
                                    ? `识别图片 ${finishedJob.result?.images_processed ?? 0} 张（有字 ${finishedJob.result?.images_with_text ?? 0}），解析文档 ${finishedJob.result?.files_processed ?? 0} 个（有字 ${finishedJob.result?.files_with_text ?? 0}），更新索引 ${finishedJob.result?.messages_reindexed ?? 0} 条`
                                    : finishedJob.kind === 'transcribe_voices'
                                      ? `转写完成：处理 ${finishedJob.result?.processed ?? 0} 条语音，回写索引 ${finishedJob.result?.updated_messages ?? 0} 条`
                                      : finishedJob.kind === 'clean_unused_media'
                                        ? `已删除无引用媒体 ${(finishedJob.result?.deleted_assets ?? 0).toLocaleString()} 个（${fmtBytes(finishedJob.result?.deleted_asset_bytes)}）、临时/重复/缓存文件 ${((finishedJob.result?.deleted_tmp_files ?? 0) + (finishedJob.result?.deleted_stray_files ?? 0) + (finishedJob.result?.deleted_cache_files ?? 0)).toLocaleString()} 个；磁盘实际多出 ${fmtBytes(finishedJob.result?.disk_freed_bytes)}${(finishedJob.result?.errors?.length ?? 0) > 0 ? `，${finishedJob.result?.errors?.length} 个文件删除失败` : ''}`
                                        : '已完成'
                    : finishedJob.error || '执行失败'}
              </span>
            </div>
            <button
              onClick={() => setFinishedJob(null)}
              className="rounded p-0.5 hover:bg-black/5"
              title="关闭提示"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </div>
        )}
        <main className="min-w-0 flex-1 overflow-hidden">
          {tab === 'chats' && (
            <ChatsView
              jumpTarget={jumpTarget}
              onClearJump={() => setJumpTarget(null)}
              onQuickExport={handleQuickExport}
            />
          )}
          {tab === 'media' && <MediaView onJump={handleJump} />}
          {tab === 'search' && <SearchView onJump={handleJump} />}
          {tab === 'backups' && (
            <BackupsView activeJob={activeJob} finishedJob={finishedJob} onJobStarted={handleJobStarted} />
          )}
          {tab === 'export' && <ExportView preselectedChat={exportPreset} />}
          {tab === 'analytics' && <AnalyticsView onJump={handleJump} />}
          {tab === 'ai' && (
            <AgentView activeJob={activeJob} onJobStarted={handleJobStarted} />
          )}
        </main>
      </div>
    </div>
  );
}
