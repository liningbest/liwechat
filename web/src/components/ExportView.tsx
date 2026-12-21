import { useEffect, useRef, useState } from 'react';
import {
  Archive,
  Check,
  CheckCircle2,
  Download,
  FileCode,
  FileSpreadsheet,
  FileText,
  Globe,
  MessageSquare,
  Search,
  Users,
  X,
} from 'lucide-react';
import { api, fmtDate } from '../api';
import type { Conversation } from '../types';

interface Props {
  preselectedChat?: { account_id: string; chat_id: string } | null;
}

type CategoryFilter = 'all' | 'private' | 'group' | 'archived';

const PAGE_SIZE = 60;

const FORMATS = [
  {
    key: 'html',
    title: '单文件 HTML',
    desc: '气泡样式还原，图片/语音/小文件 base64 内嵌，发给别人直接打开',
    icon: Globe,
  },
  {
    key: 'html-zip',
    title: '含媒体网页 ZIP',
    desc: 'index.html + assets/ 分离打包，适合含大视频/大文件的会话',
    icon: Archive,
  },
  {
    key: 'md',
    title: 'Markdown 文档',
    desc: '按日期分组的清爽文本，适合导入 Notion / Obsidian / Git',
    icon: FileCode,
  },
  {
    key: 'csv',
    title: 'Excel 表格 (CSV)',
    desc: 'UTF-8 BOM 编码，Excel 直接打开中文不乱码',
    icon: FileSpreadsheet,
  },
  {
    key: 'txt',
    title: '纯文本 (TXT)',
    desc: '简洁时间轴纯文本记录，兼容任何编辑器',
    icon: FileText,
  },
  {
    key: 'json-zip',
    title: '无损归档 JSON ZIP',
    desc: 'liwechat_archive_v1 格式，包含全部媒体，可在任意电脑无损再导入',
    icon: Download,
  },
];

function toDateInput(ts: number | null | undefined): string {
  if (!ts) return '';
  const d = new Date(ts * 1000);
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
}

export default function ExportView({ preselectedChat }: Props) {
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [selected, setSelected] = useState<Conversation | null>(null);
  const [chatFilter, setChatFilter] = useState('');
  const [category, setCategory] = useState<CategoryFilter>('all');
  const [hasMore, setHasMore] = useState(false);
  const [loadingList, setLoadingList] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const reqSeqRef = useRef(0);
  const loadingMoreRef = useRef(false);
  const countRef = useRef(0);

  const [format, setFormat] = useState('html');
  const [startDate, setStartDate] = useState('');
  const [endDate, setEndDate] = useState('');
  const [excludeDeleted, setExcludeDeleted] = useState(true);
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);

  const buildQueryParams = () => ({
    q: chatFilter.trim() || undefined,
    archived: category === 'archived' ? true : false,
    is_group: category === 'group' ? true : category === 'private' ? false : undefined,
  });

  // Load preselected conversation directly (even if past #200 or archived).
  useEffect(() => {
    if (!preselectedChat) return;
    api
      .conversation(preselectedChat.account_id, preselectedChat.chat_id)
      .then((c) => setSelected(c))
      .catch(() => {});
  }, [preselectedChat?.account_id, preselectedChat?.chat_id]);

  // Debounced server-side conversation search (fast even with 10,000+ chats).
  useEffect(() => {
    const seq = ++reqSeqRef.current;
    loadingMoreRef.current = false;
    setLoadingMore(false);
    const timer = window.setTimeout(async () => {
      setLoadingList(true);
      try {
        const list = await api.conversations({
          ...buildQueryParams(),
          limit: PAGE_SIZE,
          offset: 0,
        });
        if (reqSeqRef.current !== seq) return;
        setConversations(list);
        countRef.current = list.length;
        setHasMore(list.length === PAGE_SIZE);
        setSelected((prev) => prev || (!preselectedChat && list.length > 0 ? list[0] : prev));
      } catch (e: any) {
        if (reqSeqRef.current === seq) setErr(e.message);
      } finally {
        if (reqSeqRef.current === seq) setLoadingList(false);
      }
    }, 180);
    return () => window.clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [chatFilter, category]);

  const handleLoadMore = async () => {
    if (loadingMoreRef.current || !hasMore) return;
    loadingMoreRef.current = true;
    const seq = reqSeqRef.current;
    setLoadingMore(true);
    try {
      const page = await api.conversations({
        ...buildQueryParams(),
        limit: PAGE_SIZE,
        offset: countRef.current,
      });
      if (reqSeqRef.current !== seq) return;
      setConversations((prev) => {
        const seen = new Set(prev.map((c) => `${c.account_id}:${c.chat_id}`));
        const next = [...prev, ...page.filter((c) => !seen.has(`${c.account_id}:${c.chat_id}`))];
        countRef.current = next.length;
        return next;
      });
      setHasMore(page.length === PAGE_SIZE);
    } finally {
      if (reqSeqRef.current === seq) {
        loadingMoreRef.current = false;
        setLoadingMore(false);
      }
    }
  };

  const handleExport = async () => {
    if (!selected) return;
    setBusy(true);
    setStatus(null);
    setErr(null);
    try {
      const start_ts = startDate ? Math.floor(new Date(`${startDate}T00:00:00`).getTime() / 1000) : null;
      const end_ts = endDate ? Math.floor(new Date(`${endDate}T23:59:59`).getTime() / 1000) : null;
      const filename = await api.exportDownload({
        account_id: selected.account_id,
        chat_id: selected.chat_id,
        format,
        start_ts,
        end_ts,
        exclude_deleted: excludeDeleted,
      });
      setStatus(`已开始下载：${filename}`);
    } catch (e: any) {
      setErr(e.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="flex h-full flex-col bg-slate-50">
      <div className="border-b border-slate-200 bg-white px-6 py-4">
        <h1 className="text-lg font-semibold text-slate-900">导出工作室</h1>
        <p className="text-xs text-slate-500">支持按名称、备注、ID 或类型快速检索数千个会话，生成离线导出文件</p>
      </div>

      <div className="flex-1 overflow-y-auto p-6">
        <div className="mx-auto max-w-4xl space-y-6">
          {/* 1. Conversation picker & date range */}
          <div className="rounded-xl border border-slate-200 bg-white p-5">
            <h2 className="text-sm font-semibold text-slate-900">1. 选择会话与范围</h2>

            {/* Selected conversation card */}
            {selected ? (
              <div className="mt-3 flex flex-wrap items-center justify-between gap-3 rounded-xl border border-emerald-200 bg-emerald-50/70 px-4 py-3">
                <div className="flex min-w-0 items-center gap-3">
                  <div
                    className={`flex h-10 w-10 shrink-0 items-center justify-center rounded-lg text-sm font-semibold ${
                      selected.is_group
                        ? 'bg-indigo-100 text-indigo-700'
                        : 'bg-emerald-600 text-white'
                    }`}
                  >
                    {selected.is_group ? (
                      <Users className="h-5 w-5" />
                    ) : (
                      (selected.title || selected.chat_id).slice(0, 1)
                    )}
                  </div>
                  <div className="min-w-0">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="truncate text-sm font-semibold text-slate-900">
                        {selected.title || selected.chat_id}
                      </span>
                      <span className="rounded bg-white/80 px-1.5 py-0.5 font-mono text-[10px] text-slate-500">
                        {selected.chat_id}
                      </span>
                    </div>
                    <div className="mt-0.5 text-xs text-slate-600">
                      共 {selected.msg_count.toLocaleString()} 条消息 · {selected.media_count.toLocaleString()} 个媒体 · 时间跨度 {fmtDate(selected.first_ts)} ~ {fmtDate(selected.last_ts)}
                    </div>
                  </div>
                </div>
                <div className="flex items-center gap-2 text-xs">
                  <button
                    type="button"
                    onClick={() => {
                      setStartDate(toDateInput(selected.first_ts));
                      setEndDate(toDateInput(selected.last_ts));
                    }}
                    className="rounded-md border border-emerald-300 bg-white px-2.5 py-1 text-emerald-700 hover:bg-emerald-50"
                  >
                    填入完整时间段
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      setStartDate('');
                      setEndDate('');
                    }}
                    className="rounded-md border border-slate-200 bg-white px-2.5 py-1 text-slate-600 hover:bg-slate-50"
                  >
                    清空日期
                  </button>
                </div>
              </div>
            ) : (
              <div className="mt-3 rounded-xl border border-dashed border-slate-300 bg-slate-50 px-4 py-3 text-xs text-slate-500">
                请在下方搜索并点选要导出的会话
              </div>
            )}

            {/* Server-side searchable conversation picker */}
            <div className="mt-4 rounded-xl border border-slate-200 bg-slate-50/70 p-3">
              <div className="flex flex-wrap items-center gap-2">
                <div className="relative min-w-[220px] flex-1">
                  <Search className="pointer-events-none absolute top-2 left-2.5 h-3.5 w-3.5 text-slate-400" />
                  <input
                    value={chatFilter}
                    onChange={(e) => setChatFilter(e.target.value)}
                    placeholder="搜索会话名称、备注、聊天内容摘要或 chat_id…"
                    className="w-full rounded-lg border border-slate-200 bg-white py-1.5 pr-7 pl-8 text-xs outline-none focus:border-emerald-500"
                  />
                  {chatFilter && (
                    <button
                      type="button"
                      onClick={() => setChatFilter('')}
                      className="absolute top-2 right-2 text-slate-400 hover:text-slate-600"
                    >
                      <X className="h-3.5 w-3.5" />
                    </button>
                  )}
                </div>
                <div className="flex flex-wrap gap-1 text-[11px]">
                  {(
                    [
                      ['all', '全部'],
                      ['private', '私聊'],
                      ['group', '群聊'],
                      ['archived', '已归档'],
                    ] as [CategoryFilter, string][]
                  ).map(([key, label]) => (
                    <button
                      key={key}
                      type="button"
                      onClick={() => setCategory(key)}
                      className={`rounded-md px-2.5 py-1 font-medium transition ${
                        category === key
                          ? 'bg-slate-900 text-white'
                          : 'border border-slate-200 bg-white text-slate-600 hover:bg-slate-100'
                      }`}
                    >
                      {label}
                    </button>
                  ))}
                </div>
              </div>

              <div className="mt-2.5 max-h-64 divide-y divide-slate-100 overflow-y-auto rounded-lg border border-slate-200 bg-white">
                {loadingList ? (
                  <div className="py-8 text-center text-xs text-slate-400">正在检索会话…</div>
                ) : conversations.length === 0 ? (
                  <div className="py-8 text-center text-xs text-slate-400">未找到匹配的会话</div>
                ) : (
                  <>
                    {conversations.map((c) => {
                      const isSel =
                        selected?.account_id === c.account_id && selected?.chat_id === c.chat_id;
                      return (
                        <button
                          key={`${c.account_id}:${c.chat_id}`}
                          type="button"
                          onClick={() => setSelected(c)}
                          className={`flex w-full items-center justify-between gap-3 px-3 py-2.5 text-left transition ${
                            isSel ? 'bg-emerald-50/90' : 'hover:bg-slate-50'
                          }`}
                        >
                          <div className="flex min-w-0 items-center gap-2.5">
                            <div
                              className={`flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-xs font-semibold ${
                                c.is_group
                                  ? 'bg-indigo-100 text-indigo-700'
                                  : 'bg-emerald-100 text-emerald-700'
                              }`}
                            >
                              {c.is_group ? (
                                <Users className="h-4 w-4" />
                              ) : (
                                (c.title || c.chat_id).slice(0, 1)
                              )}
                            </div>
                            <div className="min-w-0">
                              <div className="flex items-center gap-1.5">
                                <span className="truncate text-xs font-semibold text-slate-900">
                                  {c.title || c.chat_id}
                                </span>
                                <span className="shrink-0 rounded bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-500">
                                  {c.msg_count.toLocaleString()} 条
                                </span>
                                {c.media_count > 0 && (
                                  <span className="shrink-0 rounded bg-sky-50 px-1.5 py-0.5 text-[10px] text-sky-600">
                                    {c.media_count.toLocaleString()} 媒体
                                  </span>
                                )}
                              </div>
                              <div className="mt-0.5 flex items-center gap-1.5 text-[11px] text-slate-400">
                                <MessageSquare className="h-3 w-3 shrink-0" />
                                <span className="truncate">{c.chat_id}</span>
                              </div>
                            </div>
                          </div>
                          <div className="flex shrink-0 items-center gap-2">
                            <span className="text-[11px] text-slate-400">{fmtDate(c.last_ts)}</span>
                            {isSel && <Check className="h-4 w-4 text-emerald-600" />}
                          </div>
                        </button>
                      );
                    })}
                    {hasMore && (
                      <div className="p-2 text-center">
                        <button
                          type="button"
                          onClick={handleLoadMore}
                          disabled={loadingMore}
                          className="w-full rounded-md bg-slate-50 py-1.5 text-xs font-medium text-slate-600 hover:bg-slate-100 disabled:opacity-60"
                        >
                          {loadingMore ? '加载中…' : `加载更多会话（已显示 ${conversations.length} 个）`}
                        </button>
                      </div>
                    )}
                  </>
                )}
              </div>
            </div>

            <div className="mt-4 grid gap-3 sm:grid-cols-3">
              <div>
                <label className="mb-1 block text-xs text-slate-500">开始日期（可选）</label>
                <input
                  type="date"
                  value={startDate}
                  onChange={(e) => setStartDate(e.target.value)}
                  className="w-full rounded-lg border border-slate-300 px-3 py-1.5 text-sm outline-none"
                />
              </div>
              <div>
                <label className="mb-1 block text-xs text-slate-500">结束日期（可选）</label>
                <input
                  type="date"
                  value={endDate}
                  onChange={(e) => setEndDate(e.target.value)}
                  className="w-full rounded-lg border border-slate-300 px-3 py-1.5 text-sm outline-none"
                />
              </div>
              <label className="mt-6 flex cursor-pointer items-center gap-2 text-xs text-slate-600">
                <input
                  type="checkbox"
                  checked={excludeDeleted}
                  onChange={(e) => setExcludeDeleted(e.target.checked)}
                />
                排除已标记隐藏的消息
              </label>
            </div>
          </div>

          {/* 2. Format picker */}
          <div className="rounded-xl border border-slate-200 bg-white p-5">
            <h2 className="text-sm font-semibold text-slate-900">2. 选择导出格式</h2>
            <div className="mt-3 grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
              {FORMATS.map((f) => {
                const Icon = f.icon;
                const active = format === f.key;
                return (
                  <button
                    key={f.key}
                    type="button"
                    onClick={() => setFormat(f.key)}
                    className={`rounded-xl border p-4 text-left transition ${
                      active
                        ? 'border-emerald-500 bg-emerald-50/70 ring-1 ring-emerald-500'
                        : 'border-slate-200 bg-white hover:border-slate-300'
                    }`}
                  >
                    <Icon className={`h-5 w-5 ${active ? 'text-emerald-600' : 'text-slate-500'}`} />
                    <div className="mt-2 text-sm font-semibold text-slate-900">{f.title}</div>
                    <p className="mt-1 text-xs leading-relaxed text-slate-500">{f.desc}</p>
                  </button>
                );
              })}
            </div>
          </div>

          {status && (
            <div className="flex items-center gap-2 rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-800">
              <CheckCircle2 className="h-4 w-4" />
              {status}
            </div>
          )}
          {err && (
            <div className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-800">
              {err}
            </div>
          )}

          <button
            onClick={handleExport}
            disabled={busy || !selected}
            className="w-full rounded-xl bg-emerald-600 py-3 text-sm font-semibold text-white shadow-sm hover:bg-emerald-700 disabled:opacity-60"
          >
            {busy ? '正在生成导出文件...' : '生成并下载导出文件'}
          </button>
        </div>
      </div>
    </div>
  );
}
