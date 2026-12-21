import { useEffect, useState } from 'react';
import { HardDrive, MessageSquare, RefreshCw } from 'lucide-react';
import { api, fmtBytes, fmtDateTime } from '../api';
import type { AnalyticsData, JumpTarget } from '../types';

interface Props {
  onJump: (target: JumpTarget) => void;
}

export default function AnalyticsView({ onJump }: Props) {
  const [data, setData] = useState<AnalyticsData | null>(null);
  const [refreshing, setRefreshing] = useState(false);

  const load = async (force = false) => {
    setRefreshing(true);
    try {
      const res = await api.analytics(force);
      setData(res);
    } catch (e) {
      console.error(e);
    } finally {
      setRefreshing(false);
    }
  };

  useEffect(() => {
    load(false);
  }, []);

  if (!data) {
    return (
      <div className="flex h-full items-center justify-center text-sm text-slate-400">
        正在计算统计数据（首次对百万级数据统计约需数秒，之后会缓存秒开）...
      </div>
    );
  }

  const maxMonthly = Math.max(1, ...data.monthly_activity.map((m) => m.count));
  const totalMediaBytes = Math.max(1, data.stats.total_media_bytes);

  return (
    <div className="flex h-full flex-col bg-slate-50">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200 bg-white px-6 py-4">
        <div>
          <h1 className="text-lg font-semibold text-slate-900">存储与统计分析</h1>
          <p className="text-xs text-slate-500">
            Vault 空间占用分布、最大文件与月度活跃度
            {data.computed_at ? ` · 统计时间：${fmtDateTime(data.computed_at)}` : ''}
            {data.cached ? '（缓存秒开）' : ''}
          </p>
        </div>
        <button
          onClick={() => load(true)}
          disabled={refreshing}
          className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${refreshing ? 'animate-spin' : ''}`} />
          {refreshing ? '计算中…' : '重新计算'}
        </button>
      </div>

      <div className="flex-1 space-y-6 overflow-y-auto p-6">
        {/* KPIs */}
        <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
          <div className="rounded-xl border border-slate-200 bg-white p-4">
            <div className="text-xs text-slate-500">总消息数</div>
            <div className="mt-1 text-2xl font-bold text-slate-900">{data.stats.messages}</div>
          </div>
          <div className="rounded-xl border border-slate-200 bg-white p-4">
            <div className="text-xs text-slate-500">会话 / 联系人</div>
            <div className="mt-1 text-2xl font-bold text-slate-900">
              {data.stats.conversations} <span className="text-base font-normal text-slate-400">/ {data.stats.contacts}</span>
            </div>
          </div>
          <div className="rounded-xl border border-slate-200 bg-white p-4">
            <div className="text-xs text-slate-500">媒体与文件占用</div>
            <div className="mt-1 text-2xl font-bold text-emerald-600">
              {fmtBytes(data.stats.total_media_bytes)}
            </div>
            <div className="text-[11px] text-slate-400">
              {data.stats.media_assets} 个去重资产 · {data.missing_media_count} 条未下载
            </div>
          </div>
          <div className="rounded-xl border border-slate-200 bg-white p-4">
            <div className="text-xs text-slate-500">同步批次 / 官方备份</div>
            <div className="mt-1 text-2xl font-bold text-slate-900">
              {data.stats.backup_runs} <span className="text-base font-normal text-slate-400">/ {data.stats.raw_backups}</span>
            </div>
          </div>
        </div>

        <div className="grid gap-6 lg:grid-cols-2">
          {/* Storage breakdown */}
          <div className="rounded-xl border border-slate-200 bg-white p-5">
            <div className="mb-3 flex items-center gap-2 text-sm font-semibold text-slate-900">
              <HardDrive className="h-4 w-4 text-emerald-600" />
              按媒体类型占用分布
            </div>
            {data.media_by_kind.length === 0 ? (
              <div className="py-8 text-center text-xs text-slate-400">暂无媒体数据</div>
            ) : (
              <div className="space-y-3">
                {data.media_by_kind.map((k) => {
                  const pct = Math.min(100, Math.round((k.size_bytes / totalMediaBytes) * 100));
                  return (
                    <div key={k.kind}>
                      <div className="flex justify-between text-xs">
                        <span className="font-medium text-slate-700">
                          {k.kind} ({k.count})
                        </span>
                        <span className="text-slate-500">
                          {fmtBytes(k.size_bytes)} ({pct}%)
                        </span>
                      </div>
                      <div className="mt-1 h-2 overflow-hidden rounded-full bg-slate-100">
                        <div
                          className="h-full rounded-full bg-emerald-500"
                          style={{ width: `${Math.max(pct, 2)}%` }}
                        />
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>

          {/* Top conversations by media */}
          <div className="rounded-xl border border-slate-200 bg-white p-5">
            <div className="mb-3 text-sm font-semibold text-slate-900">媒体占用最高的会话</div>
            {data.top_conversations_by_media.length === 0 ? (
              <div className="py-8 text-center text-xs text-slate-400">暂无数据</div>
            ) : (
              <div className="space-y-2.5">
                {data.top_conversations_by_media.slice(0, 8).map((c) => {
                  const maxConv = Math.max(1, data.top_conversations_by_media[0]?.size_bytes || 1);
                  const pct = Math.min(100, Math.round((c.size_bytes / maxConv) * 100));
                  return (
                    <div key={`${c.account_id}:${c.chat_id}`}>
                      <div className="flex items-center justify-between gap-2 text-xs">
                        <button
                          onClick={() => onJump({ account_id: c.account_id, chat_id: c.chat_id })}
                          className="truncate font-medium text-slate-700 hover:text-emerald-600 hover:underline"
                        >
                          {c.title || c.chat_id}
                        </button>
                        <span className="shrink-0 text-slate-500">
                          {fmtBytes(c.size_bytes)} · {c.media_count} 个
                        </span>
                      </div>
                      <div className="mt-1 h-1.5 overflow-hidden rounded-full bg-slate-100">
                        <div
                          className="h-full rounded-full bg-sky-500"
                          style={{ width: `${Math.max(pct, 2)}%` }}
                        />
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        </div>

        {/* Monthly activity (full-width, scrollable, explicit px bar height) */}
        <div className="rounded-xl border border-slate-200 bg-white p-5">
          <div className="mb-3 flex items-center justify-between">
            <div className="text-sm font-semibold text-slate-900">月度消息活跃度</div>
            <span className="text-[11px] text-slate-400">
              最近 {data.monthly_activity.length} 个月（悬停查看精确条数）
            </span>
          </div>
          {data.monthly_activity.length === 0 ? (
            <div className="py-8 text-center text-xs text-slate-400">暂无活跃数据</div>
          ) : (
            <div className="overflow-x-auto pb-2">
              <div className="flex min-w-max items-end gap-2.5 pt-2">
                {data.monthly_activity.map((m) => {
                  const barPx = Math.max(6, Math.round((m.count / maxMonthly) * 120));
                  const labelCount =
                    m.count >= 10000
                      ? `${(m.count / 10000).toFixed(1)}万`
                      : m.count >= 1000
                        ? `${(m.count / 1000).toFixed(1)}k`
                        : String(m.count);
                  return (
                    <div
                      key={m.month}
                      className="flex min-w-[46px] shrink-0 flex-col items-center gap-1"
                      title={`${m.month}: ${m.count.toLocaleString()} 条`}
                    >
                      <span className="whitespace-nowrap text-[10px] text-slate-500">
                        {labelCount}
                      </span>
                      <div className="flex h-[124px] w-full items-end justify-center">
                        <div
                          className="w-7 rounded-t-md bg-emerald-500/85 transition hover:bg-emerald-600"
                          style={{ height: `${barPx}px` }}
                        />
                      </div>
                      <span className="whitespace-nowrap text-[10px] text-slate-400">
                        {m.month.slice(2)}
                      </span>
                    </div>
                  );
                })}
              </div>
            </div>
          )}
        </div>

        {/* Largest files */}
        <div className="overflow-hidden rounded-xl border border-slate-200 bg-white">
          <div className="border-b border-slate-200 px-5 py-3 text-sm font-semibold text-slate-900">
            占用空间最大的媒体与文件
          </div>
          {data.largest_media.length === 0 ? (
            <div className="p-8 text-center text-xs text-slate-400">暂无媒体文件</div>
          ) : (
            <table className="w-full text-left text-xs">
              <thead className="border-b border-slate-100 bg-slate-50 text-slate-500">
                <tr>
                  <th className="px-4 py-2.5 font-medium">文件名</th>
                  <th className="px-4 py-2.5 font-medium">类型</th>
                  <th className="px-4 py-2.5 font-medium">所属会话</th>
                  <th className="px-4 py-2.5 font-medium">大小</th>
                  <th className="px-4 py-2.5 text-right font-medium">定位</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {data.largest_media.map((it) => (
                  <tr key={it.sha256} className="hover:bg-slate-50">
                    <td className="max-w-sm truncate px-4 py-2.5 font-medium text-slate-800">
                      {it.original_name || `${it.sha256.slice(0, 12)}.${it.ext}`}
                    </td>
                    <td className="px-4 py-2.5 text-slate-500">{it.kind}</td>
                    <td className="px-4 py-2.5 text-slate-600">{it.chat_title || it.chat_id || '-'}</td>
                    <td className="px-4 py-2.5 font-medium text-slate-700">{fmtBytes(it.size_bytes)}</td>
                    <td className="px-4 py-2.5 text-right">
                      {it.chat_id && it.message_id && (
                        <button
                          onClick={() =>
                            onJump({
                              account_id: '',
                              chat_id: it.chat_id!,
                              message_id: it.message_id!,
                            })
                          }
                          className="inline-flex items-center gap-1 text-emerald-600 hover:underline"
                        >
                          <MessageSquare className="h-3.5 w-3.5" /> 查看
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      </div>
    </div>
  );
}
