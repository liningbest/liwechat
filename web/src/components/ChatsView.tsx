import { useEffect, useRef, useState } from 'react';
import {
  Archive,
  Download,
  ExternalLink,
  FileText,
  Pin,
  RotateCcw,
  Search,
  Tag as TagIcon,
  Trash2,
  Users,
  X,
} from 'lucide-react';
import { api, fmtBytes, fmtDate, fmtTime, mediaUrl } from '../api';
import type { Conversation, JumpTarget, MessageItem } from '../types';

interface Props {
  jumpTarget: JumpTarget | null;
  onClearJump: () => void;
  onQuickExport: (accountId: string, chatId: string) => void;
}

const ZSTD_GARBLED_PREFIX = '(\uFFFD/\uFFFD';
function sanitizeDisplayText(
  text: string | null | undefined,
  msgType?: string,
  senderId?: string | null,
): string {
  if (!text) return '';
  if (
    text.startsWith(ZSTD_GARBLED_PREFIX) ||
    Boolean(senderId && senderId.startsWith(ZSTD_GARBLED_PREFIX))
  ) {
    const labels: Record<string, string> = {
      sticker: '[表情]',
      location: '[位置]',
      recall: '[撤回消息]',
      voip: '[音视频通话]',
      card: '[名片]',
      system: '[系统消息 · 压缩]',
    };
    if (msgType && labels[msgType]) return labels[msgType];
    return '🔒 压缩消息（在「备份」页点「一键解压修复压缩消息」即可还原 · MsgDict.zstd）';
  }
  return text;
}

export default function ChatsView({ jumpTarget, onClearJump, onQuickExport }: Props) {
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [hasMoreConvs, setHasMoreConvs] = useState(false);
  const [loadingMoreConvs, setLoadingMoreConvs] = useState(false);
  const [searchQ, setSearchQ] = useState('');
  const [showArchived, setShowArchived] = useState(false);
  const [selected, setSelected] = useState<Conversation | null>(null);
  const [messages, setMessages] = useState<MessageItem[]>([]);
  const [totalMsgs, setTotalMsgs] = useState(0);
  const [descOffset, setDescOffset] = useState(0);
  const [hasMoreOlder, setHasMoreOlder] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [inContextMode, setInContextMode] = useState(false);
  const [includeDeleted, setIncludeDeleted] = useState(false);
  const [highlightId, setHighlightId] = useState<number | null>(null);
  const [lightboxUrl, setLightboxUrl] = useState<string | null>(null);
  const [loadingMsgs, setLoadingMsgs] = useState(false);
  const [newTag, setNewTag] = useState('');
  const [showTagInput, setShowTagInput] = useState(false);
  const msgRefs = useRef<Record<number, HTMLDivElement | null>>({});
  const scrollBoxRef = useRef<HTMLDivElement | null>(null);
  const activeChatKeyRef = useRef<string | null>(null);
  const msgReqSeqRef = useRef(0);
  const convReqSeqRef = useRef(0);
  const convCountRef = useRef(0);
  const loadingMoreConvsRef = useRef(false);
  const loadingMoreMsgsRef = useRef(false);
  const suppressAutoLoadRef = useRef(false);
  const PAGE_SIZE = 200;
  const CONV_PAGE_SIZE = 200;

  useEffect(() => {
    activeChatKeyRef.current = selected ? `${selected.account_id}:${selected.chat_id}` : null;
  }, [selected?.account_id, selected?.chat_id]);

  useEffect(() => {
    convCountRef.current = conversations.length;
  }, [conversations.length]);

  const loadConversations = async () => {
    const seq = ++convReqSeqRef.current;
    loadingMoreConvsRef.current = false;
    setLoadingMoreConvs(false);
    try {
      const list = await api.conversations({
        q: searchQ || undefined,
        archived: showArchived ? true : false,
        limit: CONV_PAGE_SIZE,
        offset: 0,
      });
      if (convReqSeqRef.current !== seq) return;
      setConversations(list);
      convCountRef.current = list.length;
      setHasMoreConvs(list.length === CONV_PAGE_SIZE);
      if (!selected && !jumpTarget && list.length > 0) {
        setSelected(list[0]);
      } else if (selected) {
        const refreshed = list.find(
          (c) => c.account_id === selected.account_id && c.chat_id === selected.chat_id
        );
        if (refreshed) setSelected(refreshed);
      }
    } catch (e) {
      console.error(e);
    }
  };

  const loadMoreConversations = async () => {
    if (loadingMoreConvsRef.current || !hasMoreConvs) return;
    loadingMoreConvsRef.current = true;
    const seq = convReqSeqRef.current;
    const offset = convCountRef.current;
    setLoadingMoreConvs(true);
    try {
      const page = await api.conversations({
        q: searchQ || undefined,
        archived: showArchived ? true : false,
        limit: CONV_PAGE_SIZE,
        offset,
      });
      if (convReqSeqRef.current !== seq) return;
      setConversations((prev) => {
        const seen = new Set(prev.map((c) => `${c.account_id}:${c.chat_id}`));
        const extra = page.filter((c) => !seen.has(`${c.account_id}:${c.chat_id}`));
        const next = [...prev, ...extra];
        convCountRef.current = next.length;
        return next;
      });
      setHasMoreConvs(page.length === CONV_PAGE_SIZE);
    } catch (e) {
      console.error(e);
    } finally {
      if (convReqSeqRef.current === seq) {
        loadingMoreConvsRef.current = false;
        setLoadingMoreConvs(false);
      }
    }
  };

  const handleConvListScroll = (e: React.UIEvent<HTMLDivElement>) => {
    if (loadingMoreConvsRef.current || !hasMoreConvs) return;
    const el = e.currentTarget;
    if (el.scrollHeight - el.scrollTop - el.clientHeight < 60) {
      loadMoreConversations();
    }
  };

  useEffect(() => {
    loadConversations();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchQ, showArchived]);

  const loadMessages = async (conv: Conversation, incDel = includeDeleted) => {
    const chatKey = `${conv.account_id}:${conv.chat_id}`;
    activeChatKeyRef.current = chatKey;
    const seq = ++msgReqSeqRef.current;
    loadingMoreMsgsRef.current = false;
    suppressAutoLoadRef.current = true;
    setLoadingMsgs(true);
    setLoadingMore(false);
    setInContextMode(false);
    try {
      const res = await api.messages(conv.account_id, conv.chat_id, {
        include_deleted: incDel,
        limit: PAGE_SIZE,
        offset: 0,
        order: 'desc',
      });
      if (msgReqSeqRef.current !== seq || activeChatKeyRef.current !== chatKey) return;
      const chronological = [...res.items].reverse();
      setMessages(chronological);
      setTotalMsgs(res.total);
      setDescOffset(res.items.length);
      setHasMoreOlder(res.items.length < res.total);
      requestAnimationFrame(() => {
        if (msgReqSeqRef.current !== seq || activeChatKeyRef.current !== chatKey) return;
        const el = scrollBoxRef.current;
        if (el) el.scrollTop = el.scrollHeight;
        requestAnimationFrame(() => {
          if (msgReqSeqRef.current === seq) suppressAutoLoadRef.current = false;
        });
      });
    } finally {
      if (msgReqSeqRef.current === seq) {
        setLoadingMsgs(false);
      }
    }
  };

  const loadOlderMessages = async () => {
    if (!selected || loadingMoreMsgsRef.current || !hasMoreOlder || inContextMode) return;
    loadingMoreMsgsRef.current = true;
    const chatKey = `${selected.account_id}:${selected.chat_id}`;
    const seq = msgReqSeqRef.current;
    setLoadingMore(true);
    const el = scrollBoxRef.current;
    const prevScrollHeight = el?.scrollHeight ?? 0;
    const prevScrollTop = el?.scrollTop ?? 0;
    try {
      const res = await api.messages(selected.account_id, selected.chat_id, {
        include_deleted: includeDeleted,
        limit: PAGE_SIZE,
        offset: descOffset,
        order: 'desc',
      });
      if (msgReqSeqRef.current !== seq || activeChatKeyRef.current !== chatKey) return;
      const olderChrono = [...res.items].reverse();
      setMessages((prev) => {
        const existingIds = new Set(prev.map((m) => m.id));
        const uniqueOlder = olderChrono.filter((m) => !existingIds.has(m.id));
        return [...uniqueOlder, ...prev];
      });
      const nextOffset = descOffset + res.items.length;
      setDescOffset(nextOffset);
      setTotalMsgs(res.total);
      setHasMoreOlder(res.items.length > 0 && nextOffset < res.total);
      requestAnimationFrame(() => {
        if (msgReqSeqRef.current !== seq || activeChatKeyRef.current !== chatKey) return;
        const curEl = scrollBoxRef.current;
        if (curEl) {
          curEl.scrollTop = prevScrollTop + (curEl.scrollHeight - prevScrollHeight);
        }
      });
    } finally {
      if (msgReqSeqRef.current === seq) {
        loadingMoreMsgsRef.current = false;
        setLoadingMore(false);
      }
    }
  };

  const handleTimelineScroll = () => {
    const el = scrollBoxRef.current;
    if (
      !el ||
      suppressAutoLoadRef.current ||
      loadingMsgs ||
      loadingMoreMsgsRef.current ||
      !hasMoreOlder ||
      inContextMode
    )
      return;
    if (el.scrollTop < 40) {
      loadOlderMessages();
    }
  };

  useEffect(() => {
    if (!jumpTarget) return;
    (async () => {
      try {
        const targetConv = await api.conversation(jumpTarget.account_id, jumpTarget.chat_id);
        const chatKey = `${targetConv.account_id}:${targetConv.chat_id}`;
        activeChatKeyRef.current = chatKey;
        const seq = ++msgReqSeqRef.current;
        setSelected(targetConv);
        if (jumpTarget.message_id) {
          const ctx = await api.messageContext(jumpTarget.message_id, 40);
          if (msgReqSeqRef.current !== seq || activeChatKeyRef.current !== chatKey) return;
          setInContextMode(true);
          setHasMoreOlder(false);
          setLoadingMore(false);
          setMessages(ctx.messages);
          setTotalMsgs(targetConv.msg_count);
          setHighlightId(jumpTarget.message_id);
          setTimeout(() => {
            msgRefs.current[jumpTarget.message_id!]?.scrollIntoView({
              behavior: 'smooth',
              block: 'center',
            });
          }, 120);
          setTimeout(() => setHighlightId(null), 2600);
        } else {
          await loadMessages(targetConv);
        }
      } catch (e) {
        console.error(e);
      } finally {
        onClearJump();
      }
    })();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [jumpTarget]);

  useEffect(() => {
    if (selected && !jumpTarget && !highlightId) {
      loadMessages(selected, includeDeleted);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selected?.account_id, selected?.chat_id, includeDeleted]);

  const refreshConversationMeta = async (accountId: string, chatId: string) => {
    try {
      const updated = await api.conversation(accountId, chatId);
      setSelected((prev) =>
        prev && prev.account_id === accountId && prev.chat_id === chatId ? updated : prev
      );
      setConversations((prev) =>
        prev.map((c) =>
          c.account_id === accountId && c.chat_id === chatId ? updated : c
        )
      );
    } catch (e) {
      console.error(e);
    }
  };

  const reloadLoadedConversations = async () => {
    const targetCount = Math.max(CONV_PAGE_SIZE, convCountRef.current);
    const seq = ++convReqSeqRef.current;
    loadingMoreConvsRef.current = false;
    setLoadingMoreConvs(false);
    try {
      const merged: Conversation[] = [];
      const seen = new Set<string>();
      let offset = 0;
      while (offset < targetCount) {
        const chunkLimit = Math.min(5000, targetCount - offset);
        const page = await api.conversations({
          q: searchQ || undefined,
          archived: showArchived ? true : false,
          limit: chunkLimit,
          offset,
        });
        for (const c of page) {
          const key = `${c.account_id}:${c.chat_id}`;
          if (!seen.has(key)) {
            seen.add(key);
            merged.push(c);
          }
        }
        offset += page.length;
        if (page.length < chunkLimit) break;
      }
      if (convReqSeqRef.current !== seq) return;
      setConversations(merged);
      convCountRef.current = merged.length;
      setHasMoreConvs(merged.length >= targetCount);
      setSelected((prev) => {
        if (!prev) return prev;
        const found = merged.find(
          (c) => c.account_id === prev.account_id && c.chat_id === prev.chat_id
        );
        return found || prev;
      });
    } catch (e) {
      console.error(e);
    }
  };

  const togglePin = async (conv: Conversation) => {
    const updated = await api.patchConversation(conv.account_id, conv.chat_id, { pinned: !conv.pinned });
    setSelected((prev) =>
      prev && prev.account_id === updated.account_id && prev.chat_id === updated.chat_id
        ? updated
        : prev
    );
    await reloadLoadedConversations();
  };

  const toggleArchive = async (conv: Conversation) => {
    await api.patchConversation(conv.account_id, conv.chat_id, { archived: !conv.archived });
    setSelected(null);
    setConversations((prev) => {
      const next = prev.filter(
        (c) => !(c.account_id === conv.account_id && c.chat_id === conv.chat_id)
      );
      convCountRef.current = next.length;
      return next;
    });
  };

  const handleToggleDeleteMsg = async (msg: MessageItem) => {
    const nextDeleted = !msg.is_deleted;
    await api.patchMessage(msg.id, nextDeleted);
    setMessages((prev) => {
      if (includeDeleted) {
        return prev.map((m) => (m.id === msg.id ? { ...m, is_deleted: nextDeleted ? 1 : 0 } : m));
      }
      if (nextDeleted) {
        return prev.filter((m) => m.id !== msg.id);
      }
      return prev;
    });
    if (!includeDeleted && nextDeleted) {
      setTotalMsgs((t) => Math.max(0, t - 1));
      setDescOffset((o) => Math.max(0, o - 1));
    }
    if (selected) {
      await refreshConversationMeta(selected.account_id, selected.chat_id);
    }
  };

  const handleAddConvTag = async () => {
    if (!selected || !newTag.trim()) return;
    await api.assignTag(newTag.trim(), 'conversation', `${selected.account_id}:${selected.chat_id}`);
    setNewTag('');
    setShowTagInput(false);
    await refreshConversationMeta(selected.account_id, selected.chat_id);
  };

  const handleRemoveConvTag = async (tagName: string) => {
    if (!selected) return;
    await api.removeTag(tagName, 'conversation', `${selected.account_id}:${selected.chat_id}`);
    await refreshConversationMeta(selected.account_id, selected.chat_id);
  };

  let lastDay = '';

  return (
    <div className="flex h-full overflow-hidden">
      {/* Conversation list */}
      <div className="flex w-76 shrink-0 flex-col border-r border-slate-200 bg-white">
        <div className="border-b border-slate-200 p-3">
          <div className="relative">
            <Search className="pointer-events-none absolute top-2.5 left-2.5 h-4 w-4 text-slate-400" />
            <input
              value={searchQ}
              onChange={(e) => setSearchQ(e.target.value)}
              placeholder="筛选会话..."
              className="w-full rounded-lg border border-slate-200 bg-slate-50 py-1.5 pr-3 pl-8 text-sm outline-none focus:border-emerald-500 focus:bg-white"
            />
          </div>
          <div className="mt-2 flex gap-1.5 text-xs">
            <button
              onClick={() => setShowArchived(false)}
              className={`rounded-md px-2.5 py-1 font-medium transition ${
                !showArchived ? 'bg-emerald-600 text-white' : 'bg-slate-100 text-slate-600 hover:bg-slate-200'
              }`}
            >
              全部会话
            </button>
            <button
              onClick={() => setShowArchived(true)}
              className={`rounded-md px-2.5 py-1 font-medium transition ${
                showArchived ? 'bg-slate-700 text-white' : 'bg-slate-100 text-slate-600 hover:bg-slate-200'
              }`}
            >
              已归档
            </button>
          </div>
        </div>

        <div className="flex-1 overflow-y-auto" onScroll={handleConvListScroll}>
          {conversations.length === 0 ? (
            <div className="p-6 text-center text-sm text-slate-400">暂无会话记录</div>
          ) : (
            <>
              {conversations.map((conv) => {
                const active =
                  selected?.account_id === conv.account_id && selected?.chat_id === conv.chat_id;
                return (
                  <button
                    key={`${conv.account_id}:${conv.chat_id}`}
                    onClick={() => {
                      setHighlightId(null);
                      setSelected(conv);
                    }}
                    className={`flex w-full items-start gap-2.5 border-b border-slate-100 px-3 py-3 text-left transition ${
                      active ? 'bg-emerald-50/80' : 'hover:bg-slate-50'
                    }`}
                  >
                    <div
                      className={`flex h-10 w-10 shrink-0 items-center justify-center rounded-lg text-sm font-semibold ${
                        conv.is_group ? 'bg-indigo-100 text-indigo-700' : 'bg-emerald-100 text-emerald-700'
                      }`}
                    >
                      {conv.is_group ? <Users className="h-5 w-5" /> : (conv.title || conv.chat_id).slice(0, 1)}
                    </div>
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center justify-between gap-1">
                        <div className="flex min-w-0 items-center gap-1">
                          {conv.pinned ? <Pin className="h-3 w-3 shrink-0 text-amber-500" /> : null}
                          <span className="truncate text-sm font-medium text-slate-900">
                            {conv.title || conv.chat_id}
                          </span>
                        </div>
                        <span className="shrink-0 text-[11px] text-slate-400">
                          {fmtDate(conv.last_ts)}
                        </span>
                      </div>
                      <div className="mt-0.5 truncate text-xs text-slate-500">
                        {sanitizeDisplayText(conv.last_preview) || `${conv.msg_count} 条消息`}
                      </div>
                      <div className="mt-1 flex flex-wrap items-center gap-1">
                        <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-500">
                          {conv.msg_count} 消息
                        </span>
                        {conv.media_count > 0 && (
                          <span className="rounded bg-sky-50 px-1.5 py-0.5 text-[10px] text-sky-600">
                            {conv.media_count} 媒体
                          </span>
                        )}
                        {conv.tags.map((t) => (
                          <span
                            key={t.id}
                            className="rounded px-1.5 py-0.5 text-[10px] font-medium text-white"
                            style={{ backgroundColor: t.color || '#10b981' }}
                          >
                            {t.name}
                          </span>
                        ))}
                      </div>
                    </div>
                  </button>
                );
              })}
              {hasMoreConvs && (
                <div className="p-3 text-center">
                  <button
                    onClick={loadMoreConversations}
                    disabled={loadingMoreConvs}
                    className="w-full rounded-lg border border-slate-200 bg-slate-50 py-1.5 text-xs font-medium text-slate-600 hover:bg-slate-100 disabled:opacity-60"
                  >
                    {loadingMoreConvs ? '加载中…' : '加载更多会话'}
                  </button>
                </div>
              )}
            </>
          )}
        </div>
      </div>

      {/* Chat timeline */}
      <div className="flex min-w-0 flex-1 flex-col bg-slate-100">
        {!selected ? (
          <div className="flex flex-1 items-center justify-center text-sm text-slate-400">
            请从左侧选择一个会话
          </div>
        ) : (
          <>
            <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200 bg-white px-5 py-3">
              <div className="min-w-0">
                <div className="flex items-center gap-2">
                  <h2 className="truncate text-base font-semibold text-slate-900">
                    {selected.title || selected.chat_id}
                  </h2>
                  <span className="text-xs text-slate-400">({totalMsgs} 条)</span>
                </div>
                <div className="mt-1 flex flex-wrap items-center gap-1.5">
                  {selected.tags.map((t) => (
                    <span
                      key={t.id}
                      className="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] text-white"
                      style={{ backgroundColor: t.color || '#10b981' }}
                    >
                      {t.name}
                      <button
                        onClick={() => handleRemoveConvTag(t.name)}
                        className="opacity-80 hover:opacity-100"
                      >
                        <X className="h-2.5 w-2.5" />
                      </button>
                    </span>
                  ))}
                  {showTagInput ? (
                    <form
                      onSubmit={(e) => {
                        e.preventDefault();
                        handleAddConvTag();
                      }}
                      className="inline-flex items-center gap-1"
                    >
                      <input
                        autoFocus
                        value={newTag}
                        onChange={(e) => setNewTag(e.target.value)}
                        placeholder="标签名"
                        className="w-24 rounded border border-emerald-400 px-1.5 py-0.5 text-xs outline-none"
                      />
                      <button type="submit" className="text-xs text-emerald-600 hover:underline">
                        添加
                      </button>
                      <button
                        type="button"
                        onClick={() => setShowTagInput(false)}
                        className="text-xs text-slate-400"
                      >
                        取消
                      </button>
                    </form>
                  ) : (
                    <button
                      onClick={() => setShowTagInput(true)}
                      className="inline-flex items-center gap-1 rounded-full border border-dashed border-slate-300 px-2 py-0.5 text-[11px] text-slate-500 hover:border-emerald-400 hover:text-emerald-600"
                    >
                      <TagIcon className="h-3 w-3" /> 标签
                    </button>
                  )}
                </div>
              </div>

              <div className="flex items-center gap-2">
                <label className="flex cursor-pointer items-center gap-1 text-xs text-slate-500">
                  <input
                    type="checkbox"
                    checked={includeDeleted}
                    onChange={(e) => setIncludeDeleted(e.target.checked)}
                  />
                  显示已隐藏
                </label>
                <button
                  onClick={() => togglePin(selected)}
                  className={`rounded-lg border px-2.5 py-1.5 text-xs font-medium transition ${
                    selected.pinned
                      ? 'border-amber-300 bg-amber-50 text-amber-700'
                      : 'border-slate-200 bg-white text-slate-600 hover:bg-slate-50'
                  }`}
                >
                  <Pin className="inline h-3.5 w-3.5" /> {selected.pinned ? '取消置顶' : '置顶'}
                </button>
                <button
                  onClick={() => toggleArchive(selected)}
                  className="rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-600 hover:bg-slate-50"
                >
                  <Archive className="inline h-3.5 w-3.5" /> {selected.archived ? '取消归档' : '归档'}
                </button>
                <button
                  onClick={() => onQuickExport(selected.account_id, selected.chat_id)}
                  className="rounded-lg bg-emerald-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-emerald-700"
                >
                  <Download className="mr-1 inline h-3.5 w-3.5" /> 导出
                </button>
              </div>
            </div>

            <div
              ref={scrollBoxRef}
              onScroll={handleTimelineScroll}
              className="flex-1 overflow-y-auto px-6 py-4"
            >
              {loadingMsgs ? (
                <div className="py-12 text-center text-sm text-slate-400">加载消息中...</div>
              ) : messages.length === 0 ? (
                <div className="py-12 text-center text-sm text-slate-400">此会话暂无消息</div>
              ) : (
                <div className="mx-auto max-w-3xl space-y-3">
                  {inContextMode && selected && (
                    <div className="mb-2 flex justify-center">
                      <button
                        onClick={() => loadMessages(selected, includeDeleted)}
                        className="rounded-full border border-emerald-200 bg-emerald-50 px-3.5 py-1 text-xs font-medium text-emerald-700 hover:bg-emerald-100"
                      >
                        当前正在查看搜索上下文 · 返回最新消息
                      </button>
                    </div>
                  )}
                  {!inContextMode && hasMoreOlder && (
                    <div className="mb-2 flex justify-center">
                      <button
                        onClick={loadOlderMessages}
                        disabled={loadingMore}
                        className="rounded-full border border-slate-200 bg-white px-3.5 py-1 text-xs font-medium text-slate-600 shadow-sm hover:bg-slate-50 disabled:opacity-60"
                      >
                        {loadingMore
                          ? '正在加载更早的消息…'
                          : `加载更早的消息（剩余 ${Math.max(0, totalMsgs - descOffset)} 条）`}
                      </button>
                    </div>
                  )}
                  {messages.map((msg) => {
                    const day = fmtDate(msg.timestamp);
                    const showDivider = day !== lastDay;
                    lastDay = day;
                    const isSelf = Boolean(msg.is_self);
                    const isHighlighted = highlightId === msg.id;

                    return (
                      <div key={msg.id}>
                        {showDivider && (
                          <div className="my-4 text-center">
                            <span className="rounded-full bg-slate-200/80 px-3 py-0.5 text-[11px] text-slate-500">
                              {day}
                            </span>
                          </div>
                        )}
                        <div
                          ref={(el) => {
                            msgRefs.current[msg.id] = el;
                          }}
                          className={`group flex items-start gap-2.5 px-1 py-1 ${
                            isHighlighted ? 'highlight-flash' : ''
                          } ${msg.is_deleted ? 'opacity-45' : ''} ${
                            msg.msg_type === 'system' || msg.msg_type === 'recall'
                              ? 'justify-center'
                              : isSelf
                              ? 'flex-row-reverse'
                              : ''
                          }`}
                        >
                          {msg.msg_type === 'system' || msg.msg_type === 'recall' ? (
                            <span className="rounded-md bg-slate-200/90 px-3 py-1 text-xs text-slate-600">
                              {sanitizeDisplayText(msg.text_content, msg.msg_type, msg.sender_id) || '[系统消息]'}
                            </span>
                          ) : (
                            <>
                              <div
                                className={`flex h-9 w-9 shrink-0 items-center justify-center rounded-lg text-xs font-semibold ${
                                  isSelf
                                    ? 'bg-emerald-600 text-white'
                                    : 'bg-sky-100 text-sky-700'
                                }`}
                              >
                                {(msg.sender_name || '?').slice(0, 1)}
                              </div>
                              <div
                                className={`flex max-w-[72%] flex-col ${
                                  isSelf ? 'items-end' : 'items-start'
                                }`}
                              >
                                {!isSelf && selected.is_group ? (
                                  <span className="mb-0.5 text-[11px] text-slate-500">
                                    {msg.sender_name?.startsWith(ZSTD_GARBLED_PREFIX)
                                      ? '群成员'
                                      : msg.sender_name}
                                  </span>
                                ) : null}
                                <div className="flex items-end gap-1.5">
                                  {isSelf && (
                                    <button
                                      title={msg.is_deleted ? '恢复消息' : '隐藏此消息'}
                                      onClick={() => handleToggleDeleteMsg(msg)}
                                      className="hidden rounded p-1 text-slate-400 hover:bg-slate-200 hover:text-slate-700 group-hover:inline-flex"
                                    >
                                      {msg.is_deleted ? (
                                        <RotateCcw className="h-3.5 w-3.5" />
                                      ) : (
                                        <Trash2 className="h-3.5 w-3.5" />
                                      )}
                                    </button>
                                  )}
                                  <div
                                    className={`rounded-xl px-3.5 py-2 text-sm leading-relaxed shadow-xs ${
                                      isSelf
                                        ? 'bg-[#95ec69] text-slate-900'
                                        : 'bg-white text-slate-800'
                                    }`}
                                  >
                                    {renderBubbleContent(msg, setLightboxUrl)}
                                  </div>
                                  {!isSelf && (
                                    <button
                                      title={msg.is_deleted ? '恢复消息' : '隐藏此消息'}
                                      onClick={() => handleToggleDeleteMsg(msg)}
                                      className="hidden rounded p-1 text-slate-400 hover:bg-slate-200 hover:text-slate-700 group-hover:inline-flex"
                                    >
                                      {msg.is_deleted ? (
                                        <RotateCcw className="h-3.5 w-3.5" />
                                      ) : (
                                        <Trash2 className="h-3.5 w-3.5" />
                                      )}
                                    </button>
                                  )}
                                </div>
                                <span className="mt-0.5 text-[10px] text-slate-400">
                                  {fmtTime(msg.timestamp)}
                                  {msg.is_deleted ? ' · 已隐藏' : ''}
                                </span>
                              </div>
                            </>
                          )}
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          </>
        )}
      </div>

      {/* Image lightbox */}
      {lightboxUrl && (
        <div
          onClick={() => setLightboxUrl(null)}
          className="fixed inset-0 z-50 flex cursor-zoom-out items-center justify-center bg-black/85 p-6"
        >
          <img src={lightboxUrl} alt="预览" className="max-h-full max-w-full rounded-lg shadow-2xl" />
        </div>
      )}
    </div>
  );
}

function renderBubbleContent(msg: MessageItem, onPreviewImg: (url: string) => void) {
  if (msg.msg_type === 'image') {
    if (msg.media_sha256) {
      const url = mediaUrl(msg.media_sha256);
      return (
        <div className="relative inline-block">
          <img
            src={url}
            alt={msg.media_name || '图片'}
            onClick={() => onPreviewImg(url)}
            className="max-h-72 max-w-xs cursor-zoom-in rounded-lg object-contain"
          />
          {msg.media_status === 'thumbnail' && (
            <span className="absolute bottom-1.5 left-1.5 rounded bg-amber-600/85 px-1.5 py-0.5 text-[10px] font-medium text-white shadow-xs">
              仅缩略图
            </span>
          )}
        </div>
      );
    }
    return <span className="text-xs italic text-slate-500">[图片未下载到本地]</span>;
  }

  if (msg.msg_type === 'video') {
    if (msg.media_sha256) {
      return (
        <video
          controls
          preload="metadata"
          src={mediaUrl(msg.media_sha256)}
          className="max-h-72 max-w-xs rounded-lg"
        />
      );
    }
    return <span className="text-xs italic text-slate-500">[视频未下载到本地]</span>;
  }

  if (msg.msg_type === 'voice') {
    return (
      <div className="space-y-1.5">
        {msg.media_sha256 ? (
          <audio controls src={mediaUrl(msg.media_sha256)} className="h-9 max-w-[240px]" />
        ) : (
          <span className="text-xs text-slate-500">[语音消息]</span>
        )}
        {msg.media_transcript && (
          <div className="border-t border-dashed border-slate-300 pt-1 text-xs text-slate-600">
            {msg.media_transcript}
          </div>
        )}
      </div>
    );
  }

  if (msg.msg_type === 'file') {
    const fname = msg.media_name || msg.text_content || '未命名文件';
    const ext = (msg.media_ext || msg.extra?.fileext || 'FILE').toUpperCase().slice(0, 4);
    const sizeStr = fmtBytes(msg.media_size_bytes || msg.extra?.size_bytes);
    return (
      <div className="flex min-w-[210px] items-center gap-3 rounded-lg bg-white/80 p-2">
        <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-lg bg-blue-50 text-[11px] font-bold text-blue-600">
          {ext === 'FILE' ? <FileText className="h-5 w-5" /> : ext}
        </div>
        <div className="min-w-0 flex-1">
          <div className="truncate text-xs font-semibold text-slate-800">{fname}</div>
          <div className="mt-0.5 text-[11px] text-slate-500">{sizeStr}</div>
        </div>
        {msg.media_sha256 && (
          <a
            href={mediaUrl(msg.media_sha256, true)}
            className="rounded p-1.5 text-slate-500 hover:bg-slate-100 hover:text-emerald-600"
            title="下载文件"
          >
            <Download className="h-4 w-4" />
          </a>
        )}
      </div>
    );
  }

  if (msg.msg_type === 'link') {
    const url = msg.extra?.url;
    const safe = typeof url === 'string' && (url.startsWith('http://') || url.startsWith('https://'));
    return (
      <div className="min-w-[210px] rounded-lg border border-slate-200 bg-white/90 p-2.5">
        <div className="text-xs font-semibold text-slate-800">
          {msg.extra?.title || msg.text_content || '分享链接'}
        </div>
        {msg.extra?.des && <div className="mt-1 text-[11px] text-slate-500">{msg.extra.des}</div>}
        {safe && (
          <a
            href={url}
            target="_blank"
            rel="noopener noreferrer"
            className="mt-1.5 inline-flex items-center gap-1 text-[11px] text-blue-600 hover:underline"
          >
            打开链接 <ExternalLink className="h-3 w-3" />
          </a>
        )}
      </div>
    );
  }

  if (msg.msg_type === 'transfer' || msg.msg_type === 'redpacket') {
    const label = msg.msg_type === 'transfer' ? '转账' : '红包';
    return (
      <div className="flex min-w-[180px] items-center gap-2.5 rounded-lg bg-amber-500/90 px-3 py-2 text-white">
        <div className="flex h-8 w-8 items-center justify-center rounded-md bg-white/20 text-xs font-bold">
          ¥
        </div>
        <div>
          <div className="text-sm font-semibold">{msg.extra?.amount || msg.text_content}</div>
          <div className="text-[11px] opacity-85">{label}消息</div>
        </div>
      </div>
    );
  }

  const cleanText = sanitizeDisplayText(msg.text_content, msg.msg_type, msg.sender_id);
  const isZstdNotice =
    msg.text_content?.startsWith(ZSTD_GARBLED_PREFIX) ||
    msg.sender_id?.startsWith(ZSTD_GARBLED_PREFIX) ||
    cleanText.includes('MsgDict.zstd');
  return (
    <div className={`whitespace-pre-wrap break-words ${isZstdNotice ? 'text-xs italic text-slate-500' : ''}`}>
      {cleanText || `[${msg.msg_type}]`}
      {msg.extra?.refer_content && (
        <div className="mt-1.5 border-l-2 border-slate-300 pl-2 text-xs text-slate-500">
          {msg.extra.refer_displayname ? `${msg.extra.refer_displayname}: ` : ''}
          {sanitizeDisplayText(msg.extra.refer_content)}
        </div>
      )}
    </div>
  );
}
