import { useState } from 'react';
import { ArrowRight, Search } from 'lucide-react';
import { api, fmtDateTime } from '../api';
import type { JumpTarget, MessageItem } from '../types';

interface Props {
  onJump: (target: JumpTarget) => void;
}

export default function SearchView({ onJump }: Props) {
  const [query, setQuery] = useState('');
  const [msgType, setMsgType] = useState('');
  const [results, setResults] = useState<MessageItem[]>([]);
  const [searched, setSearched] = useState(false);
  const [loading, setLoading] = useState(false);

  const runSearch = async (e?: React.FormEvent) => {
    e?.preventDefault();
    if (!query.trim()) return;
    setLoading(true);
    try {
      const hits = await api.search(query.trim(), msgType || undefined);
      setResults(hits);
      setSearched(true);
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="flex h-full flex-col bg-slate-50">
      <div className="border-b border-slate-200 bg-white px-6 py-5">
        <h1 className="text-lg font-semibold text-slate-900">全局全文检索</h1>
        <p className="mt-0.5 text-xs text-slate-500">
          基于 SQLite FTS5，支持中文、英文、文件名与语音转写内容毫秒级搜索
        </p>
        <form onSubmit={runSearch} className="mt-4 flex flex-wrap gap-2">
          <div className="relative min-w-[260px] flex-1">
            <Search className="pointer-events-none absolute top-2.5 left-3 h-4 w-4 text-slate-400" />
            <input
              autoFocus
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="输入关键词，例如：合同、季度报告、budget..."
              className="w-full rounded-xl border border-slate-300 bg-slate-50 py-2 pr-4 pl-9 text-sm outline-none focus:border-emerald-500 focus:bg-white"
            />
          </div>
          <select
            value={msgType}
            onChange={(e) => setMsgType(e.target.value)}
            className="rounded-xl border border-slate-300 bg-white px-3 py-2 text-sm outline-none"
          >
            <option value="">全部类型</option>
            <option value="text">文本</option>
            <option value="file">文件</option>
            <option value="link">链接</option>
            <option value="voice">语音转写</option>
            <option value="transfer">转账</option>
          </select>
          <button
            type="submit"
            disabled={loading}
            className="rounded-xl bg-emerald-600 px-5 py-2 text-sm font-medium text-white hover:bg-emerald-700 disabled:opacity-60"
          >
            {loading ? '搜索中...' : '搜索'}
          </button>
        </form>
      </div>

      <div className="flex-1 overflow-y-auto p-6">
        {!searched ? (
          <div className="py-20 text-center text-sm text-slate-400">
            输入关键词开始跨所有账号与历史备份搜索
          </div>
        ) : results.length === 0 ? (
          <div className="py-20 text-center text-sm text-slate-400">未找到匹配结果</div>
        ) : (
          <div className="mx-auto max-w-4xl space-y-2.5">
            <div className="mb-2 text-xs text-slate-500">找到 {results.length} 条结果</div>
            {results.map((r) => (
              <button
                key={r.id}
                onClick={() =>
                  onJump({
                    account_id: r.account_id,
                    chat_id: r.chat_id,
                    message_id: r.id,
                  })
                }
                className="flex w-full items-start justify-between gap-4 rounded-xl border border-slate-200 bg-white p-4 text-left transition hover:border-emerald-400 hover:shadow-xs"
              >
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2 text-xs">
                    <span className="font-semibold text-slate-900">
                      {r.chat_title || r.chat_id}
                    </span>
                    <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-500">
                      {r.msg_type}
                    </span>
                    <span className="text-slate-400">{fmtDateTime(r.timestamp)}</span>
                  </div>
                  <div className="mt-1.5 line-clamp-2 text-sm text-slate-700">
                    {r.text_content || r.media_name || ''}
                  </div>
                </div>
                <span className="shrink-0 self-center text-xs text-emerald-600">
                  <ArrowRight className="h-4 w-4" />
                </span>
              </button>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
