import { useEffect, useRef, useState } from 'react';
import { Download, FileText, Film, Image as ImageIcon, MessageSquare, Mic, Search } from 'lucide-react';
import { api, fmtBytes, fmtDateTime, mediaUrl } from '../api';
import type { JumpTarget, MediaItem } from '../types';

interface Props {
  onJump: (target: JumpTarget) => void;
}

const KIND_TABS = [
  { key: '', label: '全部' },
  { key: 'image', label: '图片' },
  { key: 'video', label: '视频' },
  { key: 'file', label: '文件' },
  { key: 'voice', label: '语音' },
];

const PAGE_SIZE = 100;

export default function MediaView({ onJump }: Props) {
  const [kind, setKind] = useState('');
  const [query, setQuery] = useState('');
  const [sort, setSort] = useState<'time' | 'size'>('time');
  const [items, setItems] = useState<MediaItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [hasMore, setHasMore] = useState(false);
  const [preview, setPreview] = useState<MediaItem | null>(null);
  const reqSeqRef = useRef(0);
  const loadingMoreRef = useRef(false);
  const itemsRef = useRef<MediaItem[]>([]);

  useEffect(() => {
    const seq = ++reqSeqRef.current;
    loadingMoreRef.current = false;
    setLoadingMore(false);
    setLoading(true);
    api
      .media({ kind: kind || undefined, q: query || undefined, sort, limit: PAGE_SIZE, offset: 0 })
      .then((res) => {
        if (reqSeqRef.current !== seq) return;
        setItems(res);
        itemsRef.current = res;
        setHasMore(res.length === PAGE_SIZE);
      })
      .catch((e) => {
        if (reqSeqRef.current === seq) console.error(e);
      })
      .finally(() => {
        if (reqSeqRef.current === seq) setLoading(false);
      });
  }, [kind, query, sort]);

  const loadMore = async () => {
    if (loadingMoreRef.current || !hasMore) return;
    const last = itemsRef.current[itemsRef.current.length - 1];
    if (!last) return;
    loadingMoreRef.current = true;
    const seq = reqSeqRef.current;
    setLoadingMore(true);
    try {
      const cursorParams =
        sort === 'size'
          ? {
              before_size: last.size_bytes,
              before_sha: last.sha256,
              before_ts: last.timestamp,
              before_id: last.message_id,
            }
          : {
              before_ts: last.timestamp,
              before_id: last.message_id,
            };
      const page = await api.media({
        kind: kind || undefined,
        q: query || undefined,
        sort,
        limit: PAGE_SIZE,
        ...cursorParams,
      });
      if (reqSeqRef.current !== seq) return;
      setItems((prev) => {
        const seen = new Set(prev.map((m) => `${m.message_id}-${m.sha256}`));
        const next = [...prev, ...page.filter((m) => !seen.has(`${m.message_id}-${m.sha256}`))];
        itemsRef.current = next;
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

  const handleScroll = (e: React.UIEvent<HTMLDivElement>) => {
    if (loading || loadingMoreRef.current || !hasMore) return;
    const el = e.currentTarget;
    if (el.scrollHeight - el.scrollTop - el.clientHeight < 120) {
      loadMore();
    }
  };

  const visualMode = kind === 'image' || kind === 'video';

  return (
    <div className="flex h-full flex-col bg-slate-50">
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-200 bg-white px-6 py-4">
        <div>
          <h1 className="text-lg font-semibold text-slate-900">媒体与文件中心</h1>
          <p className="text-xs text-slate-500">统一管理所有图片、视频、语音与文件（SHA-256 自动去重）</p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <div className="relative">
            <Search className="pointer-events-none absolute top-2.5 left-2.5 h-4 w-4 text-slate-400" />
            <input
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="搜索文件名或语音文字..."
              className="w-56 rounded-lg border border-slate-200 bg-slate-50 py-1.5 pr-3 pl-8 text-sm outline-none focus:border-emerald-500 focus:bg-white"
            />
          </div>
          <select
            value={sort}
            onChange={(e) => setSort(e.target.value as 'time' | 'size')}
            className="rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-sm outline-none"
          >
            <option value="time">按时间最新</option>
            <option value="size">按体积最大</option>
          </select>
        </div>
      </div>

      <div className="flex items-center gap-2 border-b border-slate-200 bg-white px-6 py-2.5">
        {KIND_TABS.map((t) => (
          <button
            key={t.key}
            onClick={() => setKind(t.key)}
            className={`rounded-full px-3.5 py-1 text-xs font-medium transition ${
              kind === t.key
                ? 'bg-emerald-600 text-white'
                : 'bg-slate-100 text-slate-600 hover:bg-slate-200'
            }`}
          >
            {t.label}
          </button>
        ))}
        <span className="ml-auto text-xs text-slate-400">
          已显示 {items.length} 项{hasMore ? '（滚动加载更多）' : ''}
        </span>
      </div>

      <div className="flex-1 overflow-y-auto p-6" onScroll={handleScroll}>
        {loading ? (
          <div className="rounded-xl border border-dashed border-slate-300 bg-white py-16 text-center text-sm text-slate-400">
            正在加载媒体...
          </div>
        ) : items.length === 0 ? (
          <div className="rounded-xl border border-dashed border-slate-300 bg-white py-16 text-center text-sm text-slate-400">
            没有匹配的媒体或文件
          </div>
        ) : visualMode ? (
          <div className="grid grid-cols-2 gap-4 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5">
            {items.map((it) => (
              <div
                key={`${it.message_id}-${it.sha256}`}
                className="group overflow-hidden rounded-xl border border-slate-200 bg-white shadow-xs transition hover:shadow-md"
              >
                <div
                  onClick={() => setPreview(it)}
                  className="relative flex aspect-square cursor-pointer items-center justify-center bg-slate-100"
                >
                  {it.kind === 'image' ? (
                    <img
                      src={mediaUrl(it.sha256)}
                      alt={it.media_name || ''}
                      className="h-full w-full object-cover"
                    />
                  ) : (
                    <Film className="h-10 w-10 text-slate-400" />
                  )}
                  {it.media_status === 'thumbnail' && (
                    <span className="absolute top-2 left-2 rounded bg-amber-500/90 px-1.5 py-0.5 text-[10px] font-medium text-white shadow-xs">
                      仅缩略图
                    </span>
                  )}
                </div>
                <div className="p-2.5">
                  <div className="truncate text-xs font-medium text-slate-800">
                    {it.media_name || it.original_name || `${it.sha256.slice(0, 8)}.${it.ext}`}
                  </div>
                  <div className="mt-0.5 flex items-center justify-between text-[11px] text-slate-400">
                    <span className="truncate">{it.chat_title || it.chat_id}</span>
                    <span>{fmtBytes(it.size_bytes)}</span>
                  </div>
                  <div className="mt-2 flex gap-1.5">
                    <button
                      onClick={() =>
                        onJump({
                          account_id: it.account_id,
                          chat_id: it.chat_id,
                          message_id: it.message_id,
                        })
                      }
                      className="flex-1 rounded bg-slate-100 py-1 text-[11px] font-medium text-slate-600 hover:bg-emerald-50 hover:text-emerald-700"
                    >
                      在聊天中查看
                    </button>
                    <a
                      href={mediaUrl(it.sha256, true)}
                      className="rounded bg-slate-100 px-2 py-1 text-slate-600 hover:bg-slate-200"
                      title="下载"
                    >
                      <Download className="h-3.5 w-3.5" />
                    </a>
                  </div>
                </div>
              </div>
            ))}
          </div>
        ) : (
          <div className="overflow-hidden rounded-xl border border-slate-200 bg-white">
            <table className="w-full text-left text-sm">
              <thead className="border-b border-slate-200 bg-slate-50 text-xs text-slate-500">
                <tr>
                  <th className="px-4 py-3 font-medium">类型</th>
                  <th className="px-4 py-3 font-medium">文件名 / 预览</th>
                  <th className="px-4 py-3 font-medium">所属会话</th>
                  <th className="px-4 py-3 font-medium">大小</th>
                  <th className="px-4 py-3 font-medium">时间</th>
                  <th className="px-4 py-3 text-right font-medium">操作</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {items.map((it) => (
                  <tr key={`${it.message_id}-${it.sha256}`} className="hover:bg-slate-50">
                    <td className="px-4 py-3">
                      <span className="inline-flex items-center gap-1 rounded-md bg-slate-100 px-2 py-0.5 text-xs text-slate-600">
                        {it.kind === 'image' && <ImageIcon className="h-3.5 w-3.5 text-emerald-600" />}
                        {it.kind === 'video' && <Film className="h-3.5 w-3.5 text-purple-600" />}
                        {it.kind === 'file' && <FileText className="h-3.5 w-3.5 text-blue-600" />}
                        {it.kind === 'voice' && <Mic className="h-3.5 w-3.5 text-amber-600" />}
                        {it.kind}
                      </span>
                    </td>
                    <td className="max-w-xs truncate px-4 py-3 font-medium text-slate-800">
                      {it.kind === 'voice' ? (
                        <div className="flex items-center gap-2">
                          <audio controls preload="none" src={mediaUrl(it.sha256)} className="h-8 max-w-[180px]" />
                          <span className="truncate text-xs text-slate-500">
                            {it.media_name || it.original_name || `${it.sha256.slice(0, 8)}.${it.ext}`}
                          </span>
                        </div>
                      ) : (
                        <div className="flex items-center gap-1.5">
                          <span className="truncate">
                            {it.media_name || it.original_name || `${it.sha256.slice(0, 12)}.${it.ext}`}
                          </span>
                          {it.media_status === 'thumbnail' && (
                            <span className="shrink-0 rounded bg-amber-100 px-1.5 py-0.5 text-[10px] font-medium text-amber-800">
                              仅缩略图
                            </span>
                          )}
                        </div>
                      )}
                    </td>
                    <td className="px-4 py-3 text-xs text-slate-600">
                      {it.chat_title || it.chat_id}
                    </td>
                    <td className="px-4 py-3 text-xs text-slate-600">{fmtBytes(it.size_bytes)}</td>
                    <td className="px-4 py-3 text-xs text-slate-400">{fmtDateTime(it.timestamp)}</td>
                    <td className="px-4 py-3 text-right">
                      <div className="inline-flex items-center gap-1.5">
                        <button
                          onClick={() =>
                            onJump({
                              account_id: it.account_id,
                              chat_id: it.chat_id,
                              message_id: it.message_id,
                            })
                          }
                          className="inline-flex items-center gap-1 rounded-md bg-emerald-50 px-2.5 py-1 text-xs font-medium text-emerald-700 hover:bg-emerald-100"
                        >
                          <MessageSquare className="h-3 w-3" /> 定位
                        </button>
                        <a
                          href={mediaUrl(it.sha256, true)}
                          className="inline-flex items-center gap-1 rounded-md bg-slate-100 px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-200"
                        >
                          <Download className="h-3 w-3" /> 下载
                        </a>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {!loading && hasMore && (
          <div className="mt-4 text-center">
            <button
              onClick={loadMore}
              disabled={loadingMore}
              className="rounded-lg border border-slate-200 bg-white px-5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-60"
            >
              {loadingMore ? '正在加载更多…' : '加载更多媒体'}
            </button>
          </div>
        )}
      </div>

      {preview && (
        <div
          onClick={() => setPreview(null)}
          className="fixed inset-0 z-50 flex cursor-zoom-out items-center justify-center bg-black/85 p-8"
        >
          {preview.kind === 'image' ? (
            <img
              src={mediaUrl(preview.sha256)}
              alt=""
              className="max-h-full max-w-full rounded-lg"
            />
          ) : (
            <video
              controls
              autoPlay
              src={mediaUrl(preview.sha256)}
              onClick={(e) => e.stopPropagation()}
              className="max-h-full max-w-full rounded-lg"
            />
          )}
        </div>
      )}
    </div>
  );
}
