import { useEffect, useRef, useState } from 'react';
import {
  Bot,
  CheckCircle2,
  Copy,
  Download,
  FolderOpen,
  GitMerge,
  Loader2,
  Mic,
  Play,
  RefreshCw,
  ScanText,
  Shield,
  Sparkles,
  Terminal,
  Trash2,
  XCircle,
} from 'lucide-react';
import { api, REVEAL_LABEL } from '../api';
import type { Account, AiPolicy, BackgroundJob, Conversation, IntegrationsStatus } from '../types';

interface AgentViewProps {
  activeJob?: BackgroundJob | null;
  onJobStarted?: (job: BackgroundJob) => void;
}

export default function AgentView({ activeJob, onJobStarted }: AgentViewProps) {
  const [integrations, setIntegrations] = useState<IntegrationsStatus | null>(null);
  const [policy, setPolicy] = useState<AiPolicy>({
    blocked_chats: [],
    max_messages_per_call: 80,
    allow_media_paths: true,
  });
  const [mcpJson, setMcpJson] = useState('');
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [chatFilter, setChatFilter] = useState('');
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [srcAcc, setSrcAcc] = useState('');
  const [dstAcc, setDstAcc] = useState('');
  const [busy, setBusy] = useState<string | null>(null);
  const [notice, setNotice] = useState<{ kind: 'ok' | 'err'; text: string } | null>(null);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const prevJobStatusRef = useRef<string>('idle');

  const loadAll = async () => {
    const [polRes, cfgRes, convsRes, accsRes, intRes] = await Promise.allSettled([
      api.aiPolicy(),
      api.mcpConfig(),
      api.conversations({ limit: 80 }),
      api.accounts(),
      api.integrationsStatus(),
    ]);
    const errors: string[] = [];
    if (polRes.status === 'fulfilled') {
      setPolicy(polRes.value);
    } else {
      errors.push(`策略加载失败：${polRes.reason?.message || polRes.reason}`);
    }
    if (cfgRes.status === 'fulfilled') {
      setMcpJson(JSON.stringify(cfgRes.value, null, 2));
    } else {
      errors.push(`MCP 配置加载失败：${cfgRes.reason?.message || cfgRes.reason}`);
    }
    if (convsRes.status === 'fulfilled') {
      setConversations(convsRes.value);
    } else {
      errors.push(`会话列表加载失败：${convsRes.reason?.message || convsRes.reason}`);
    }
    if (accsRes.status === 'fulfilled') {
      const accs = accsRes.value;
      setAccounts(accs);
      if (accs.length >= 2) {
        if (!srcAcc) setSrcAcc(accs[0].account_id);
        if (!dstAcc) setDstAcc(accs[1].account_id);
      }
    } else {
      errors.push(`账号列表加载失败：${accsRes.reason?.message || accsRes.reason}`);
    }
    if (intRes.status === 'fulfilled') {
      setIntegrations(intRes.value);
      prevJobStatusRef.current = intRes.value.extensions.install_job.status;
    } else {
      errors.push(`集成状态加载失败：${intRes.reason?.message || intRes.reason}`);
    }
    if (errors.length > 0) {
      setNotice({ kind: 'err', text: errors.join('；') });
    }
  };

  const refreshIntegrations = async () => {
    const st = await api.integrationsStatus();
    setIntegrations(st);
    return st;
  };

  useEffect(() => {
    loadAll();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Server-side debounced search for the AI privacy blacklist (handles 8,000+ chats smoothly).
  useEffect(() => {
    const timer = window.setTimeout(async () => {
      try {
        const list = await api.conversations({
          q: chatFilter.trim() || undefined,
          limit: 80,
          offset: 0,
        });
        setConversations(list);
      } catch {
        // ignore transient error
      }
    }, 180);
    return () => window.clearTimeout(timer);
  }, [chatFilter]);

  // Poll while a background optional-extension install is running.
  const jobStatus = integrations?.extensions.install_job.status ?? 'idle';
  useEffect(() => {
    if (jobStatus !== 'running') return;
    const timer = window.setInterval(async () => {
      try {
        const st = await refreshIntegrations();
        const nextStatus = st.extensions.install_job.status;
        if (prevJobStatusRef.current === 'running' && nextStatus !== 'running') {
          if (nextStatus === 'ok') {
            setNotice({
              kind: 'ok',
              text: `扩展 ${st.extensions.install_job.extra} 安装完成，已自动刷新状态！`,
            });
          } else if (nextStatus === 'error') {
            setNotice({
              kind: 'err',
              text: st.extensions.install_job.error || '扩展安装失败，请查看下方安装日志。',
            });
          }
        }
        prevJobStatusRef.current = nextStatus;
      } catch {
        // ignore transient poll error
      }
    }, 1500);
    return () => window.clearInterval(timer);
  }, [jobStatus]);

  const copyText = async (key: string, text: string) => {
    if (!text) return;
    await navigator.clipboard.writeText(text);
    setCopiedKey(key);
    setTimeout(() => setCopiedKey(null), 1800);
  };

  const runAction = async (busyKey: string, fn: () => Promise<string | void>) => {
    setBusy(busyKey);
    setNotice(null);
    try {
      const msg = await fn();
      if (msg) setNotice({ kind: 'ok', text: msg });
    } catch (err: any) {
      setNotice({ kind: 'err', text: err.message || String(err) });
    } finally {
      setBusy(null);
    }
  };

  const handleInstallRecommended = () =>
    runAction('recommended', async () => {
      const res = await api.installRecommendedIntegrations();
      await refreshIntegrations();
      const extraPathNote = res.cli.shell_rc_updated
        ? '（已自动写入 ~/.local/bin 到 shell 配置文件，新开终端生效）'
        : '';
      return `一键安装完成：全局 CLI 已就绪，已安装 Skill 目标 ${res.installed_skill_ids.length} 个${extraPathNote}`;
    });

  const handleInstallCli = () =>
    runAction('cli-install', async () => {
      const res = await api.installCli();
      await refreshIntegrations();
      const rcNote = res.shell_rc_updated ? '，并已将 ~/.local/bin 加入 shell PATH' : '';
      return `全局 CLI 已安装到 ${res.target_path}${rcNote}`;
    });

  const handleUninstallCli = () =>
    runAction('cli-uninstall', async () => {
      await api.uninstallCli();
      await refreshIntegrations();
      return '已卸载全局 CLI 软链';
    });

  const handleTestCli = () =>
    runAction('cli-test', async () => {
      const res = await api.testCli();
      if (!res.ok) {
        throw new Error(`CLI 测试失败（exit=${res.exit_code}）：${res.stderr || '输出无法解析'}`);
      }
      return `CLI 连通正常（${res.executable}）：消息 ${res.stats?.messages ?? 0} 条，会话 ${res.stats?.conversations ?? 0} 个`;
    });

  const handleInstallSkill = (targetId: string, label: string) =>
    runAction(`skill-in-${targetId}`, async () => {
      await api.installSkill(targetId);
      await refreshIntegrations();
      return `已将 SKILL.md 安装到 ${label}`;
    });

  const handleUninstallSkill = (targetId: string, label: string) =>
    runAction(`skill-out-${targetId}`, async () => {
      await api.uninstallSkill(targetId);
      await refreshIntegrations();
      return `已从 ${label} 移除 SKILL.md`;
    });

  const handleInstallMcp = (clientId: string, name: string) =>
    runAction(`mcp-in-${clientId}`, async () => {
      const res = await api.installMcpClient(clientId);
      await refreshIntegrations();
      const bakNote = res.backup_path ? '（原配置已备份为 .liwechat.bak）' : '';
      return `已写入 ${name} 的 MCP 配置${bakNote}，重启 ${name} 后生效`;
    });

  const handleUninstallMcp = (clientId: string, name: string) =>
    runAction(`mcp-out-${clientId}`, async () => {
      await api.uninstallMcpClient(clientId);
      await refreshIntegrations();
      return `已从 ${name} 移除 liwechat MCP 配置，不影响其他 MCP 服务`;
    });

  const handleTestMcp = () =>
    runAction('mcp-test', async () => {
      const res = await api.testMcpServer();
      if (!res.ok) {
        throw new Error(`MCP 自检失败：${res.error || '未知错误'}`);
      }
      return `MCP Server 自检通过：协议 ${res.protocol_version}，内置 ${res.tool_count} 个只读工具，当前库含 ${res.stats?.messages ?? 0} 条消息`;
    });

  const handleInstallExtension = (extra: 'voice' | 'media', label: string) =>
    runAction(`ext-${extra}`, async () => {
      const job = await api.installExtension(extra);
      prevJobStatusRef.current = job.status;
      await refreshIntegrations();
      return `已开始在后台安装 ${label}，可在下方实时查看安装进度日志…`;
    });

  const handleIndex = (images: boolean, files: boolean) =>
    runAction(images && files ? 'all' : images ? 'ocr' : 'doc', async () => {
      if (activeJob?.status === 'running') {
        throw new Error(`当前正在执行「${activeJob.title}」，请等待完成或先取消。`);
      }
      const job = await api.indexContentAsync({
        index_images: images,
        index_files: files,
        limit: 200,
      });
      onJobStarted?.(job);
      return '已在后台开始离线内容索引，顶部进度条会实时显示进度并支持随时取消。';
    });

  const handleTranscribe = () =>
    runAction('voice', async () => {
      if (activeJob?.status === 'running') {
        throw new Error(`当前正在执行「${activeJob.title}」，请等待完成或先取消。`);
      }
      const job = await api.transcribeVoicesAsync('small');
      onJobStarted?.(job);
      return '已在后台开始批量离线语音转写，顶部进度条会实时显示进度并支持随时取消。';
    });

  const toggleBlockedChat = (key: string) => {
    const exists = policy.blocked_chats.includes(key);
    const next = exists
      ? policy.blocked_chats.filter((k) => k !== key)
      : [...policy.blocked_chats, key];
    setPolicy({ ...policy, blocked_chats: next });
  };

  const handleSavePolicy = () =>
    runAction('policy', async () => {
      const updated = await api.updateAiPolicy(policy);
      setPolicy(updated);
      return `已保存 AI 隐私策略（当前屏蔽 ${updated.blocked_chats.length} 个会话）`;
    });

  const handleMergeAccounts = () =>
    runAction('merge', async () => {
      if (!srcAcc || !dstAcc || srcAcc === dstAcc) {
        throw new Error('请选择两个不同的账号进行合并');
      }
      const res = await api.mergeAccounts(srcAcc, dstAcc);
      setSrcAcc('');
      setDstAcc('');
      await loadAll();
      return `账号合并完成：${res.source_account_id} → ${res.target_account_id}（迁入 ${res.moved_messages} 条，去重 ${res.deduplicated_messages} 条，合并联系人 ${res.merged_contacts} 个）`;
    });

  const cli = integrations?.cli;
  const skillTargets = integrations?.skills.targets ?? [];
  const mcpClients = integrations?.mcp_clients ?? [];
  const extensions = integrations?.extensions.items ?? [];
  const installJob = integrations?.extensions.install_job;
  const voiceInstalled = extensions.some((e) => e.id === 'voice' && e.installed);

  const cliBadge = !cli
    ? null
    : cli.installed && cli.points_to_current
      ? { cls: 'bg-emerald-50 text-emerald-700 border-emerald-200', text: '已安装' }
      : cli.installed
        ? { cls: 'bg-amber-50 text-amber-700 border-amber-200', text: '需更新链接' }
        : { cls: 'bg-slate-100 text-slate-600 border-slate-200', text: '未安装' };

  return (
    <div className="flex h-full flex-col bg-slate-50">
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-200 bg-white px-6 py-4">
        <div>
          <h1 className="text-lg font-semibold text-slate-900">AI 接入、一键安装与账号融合</h1>
          <p className="text-xs text-slate-500">
            一键安装全局 CLI、Agent Skill、MCP 客户端自动配置、离线扩展组件、内容索引与隐私边界控制
          </p>
        </div>
        <button
          onClick={() => runAction('refresh', async () => { await loadAll(); })}
          disabled={busy !== null}
          className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${busy === 'refresh' ? 'animate-spin' : ''}`} />
          刷新状态
        </button>
      </div>

      <div className="flex-1 space-y-5 overflow-y-auto p-6">
        {notice && (
          <div
            className={`flex items-start gap-2 rounded-xl border px-4 py-3 text-sm ${
              notice.kind === 'ok'
                ? 'border-emerald-200 bg-emerald-50 text-emerald-800'
                : 'border-rose-200 bg-rose-50 text-rose-800'
            }`}
          >
            {notice.kind === 'ok' ? (
              <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0" />
            ) : (
              <XCircle className="mt-0.5 h-4 w-4 shrink-0" />
            )}
            <span className="break-all">{notice.text}</span>
          </div>
        )}

        {/* 1. One-click CLI & Agent Skills */}
        <section className="rounded-2xl border border-slate-200 bg-white p-5">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div>
              <div className="flex items-center gap-2 text-sm font-semibold text-slate-900">
                <Terminal className="h-4 w-4 text-emerald-600" />
                CLI 与 Agent Skill 一键安装
              </div>
              <p className="mt-1 text-xs text-slate-500">
                安装后可在任意终端直接运行 <code className="rounded bg-slate-100 px-1 py-0.5">liwechat</code>，并让 Claude Code / Cursor / Codex / Antigravity 自动学会安全只读调用。
              </p>
            </div>
            <button
              onClick={handleInstallRecommended}
              disabled={busy !== null}
              className="inline-flex items-center gap-1.5 rounded-lg bg-emerald-600 px-4 py-2 text-xs font-semibold text-white hover:bg-emerald-700 disabled:opacity-60"
            >
              {busy === 'recommended' ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Sparkles className="h-3.5 w-3.5" />
              )}
              一键安装 CLI + 全部 Skill
            </button>
          </div>

          {/* Global CLI Row */}
          <div className="mt-4 rounded-xl border border-slate-200 bg-slate-50 p-4">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="min-w-0">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="text-sm font-semibold text-slate-900">全局 `liwechat` CLI</span>
                  {cliBadge && (
                    <span className={`rounded-full border px-2 py-0.5 text-[11px] font-medium ${cliBadge.cls}`}>
                      {cliBadge.text}
                    </span>
                  )}
                  {cli && (
                    <span
                      className={`rounded-full border px-2 py-0.5 text-[11px] font-medium ${
                        cli.bin_dir_in_path
                          ? 'border-blue-200 bg-blue-50 text-blue-700'
                          : 'border-amber-200 bg-amber-50 text-amber-700'
                      }`}
                    >
                      {cli.bin_dir_in_path ? 'PATH 已就绪' : '需添加 PATH（安装时自动写入）'}
                    </span>
                  )}
                </div>
                <div className="mt-1 truncate text-xs text-slate-500">
                  目标路径：{cli?.target_path || '~/.local/bin/liwechat'}
                </div>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <button
                  onClick={handleInstallCli}
                  disabled={busy !== null}
                  className="inline-flex items-center gap-1 rounded-lg bg-slate-900 px-3 py-1.5 text-xs font-medium text-white hover:bg-slate-800 disabled:opacity-50"
                >
                  <Download className="h-3.5 w-3.5" />
                  {cli?.installed && cli.points_to_current ? '重新链接' : '一键安装'}
                </button>
                <button
                  onClick={handleTestCli}
                  disabled={busy !== null}
                  className="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100 disabled:opacity-50"
                >
                  <Play className="h-3.5 w-3.5 text-emerald-600" />
                  测试 CLI
                </button>
                <button
                  onClick={() => copyText('cli-sample', 'liwechat search "合同" --respect-ai-policy --json')}
                  className="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100"
                >
                  <Copy className="h-3.5 w-3.5" />
                  {copiedKey === 'cli-sample' ? '已复制命令' : '复制示例'}
                </button>
                {cli?.installed && (
                  <button
                    onClick={handleUninstallCli}
                    disabled={busy !== null}
                    className="inline-flex items-center gap-1 rounded-lg border border-rose-200 bg-white px-3 py-1.5 text-xs font-medium text-rose-700 hover:bg-rose-50 disabled:opacity-50"
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                    卸载
                  </button>
                )}
              </div>
            </div>
          </div>

          {/* Agent Skills Grid */}
          <div className="mt-3 grid gap-3 md:grid-cols-3">
            {skillTargets.map((st) => (
              <div
                key={st.id}
                className="flex flex-col justify-between rounded-xl border border-slate-200 bg-white p-3.5"
              >
                <div>
                  <div className="flex flex-wrap items-center justify-between gap-1.5">
                    <span className="text-xs font-semibold text-slate-900">{st.name}</span>
                    <div className="flex items-center gap-1">
                      {st.detected && (
                        <span className="rounded-full border border-blue-200 bg-blue-50 px-1.5 py-0.5 text-[10px] text-blue-700">
                          已检测
                        </span>
                      )}
                      <span
                        className={`rounded-full border px-1.5 py-0.5 text-[10px] font-medium ${
                          st.installed
                            ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
                            : 'border-slate-200 bg-slate-100 text-slate-600'
                        }`}
                      >
                        {st.installed ? '已安装' : '未安装'}
                      </span>
                    </div>
                  </div>
                  <p className="mt-1 text-[11px] text-slate-500">{st.description}</p>
                  <p className="mt-1.5 truncate font-mono text-[10px] text-slate-400" title={st.target_path}>
                    {st.target_path}
                  </p>
                </div>
                <div className="mt-3 flex items-center gap-2">
                  <button
                    onClick={() => handleInstallSkill(st.id, st.name)}
                    disabled={busy !== null}
                    className="flex-1 rounded-lg border border-slate-200 bg-slate-900 px-2.5 py-1.5 text-[11px] font-medium text-white hover:bg-slate-800 disabled:opacity-50"
                  >
                    {st.installed ? '更新安装' : '安装 Skill'}
                  </button>
                  {st.installed && (
                    <button
                      onClick={() => handleUninstallSkill(st.id, st.name)}
                      disabled={busy !== null}
                      className="rounded-lg border border-rose-200 bg-white px-2.5 py-1.5 text-[11px] font-medium text-rose-700 hover:bg-rose-50 disabled:opacity-50"
                    >
                      卸载
                    </button>
                  )}
                </div>
              </div>
            ))}
          </div>
        </section>

        {/* 2. MCP Server Auto-Config & Manual JSON */}
        <section className="rounded-2xl border border-slate-200 bg-white p-5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2 text-sm font-semibold text-slate-900">
              <Bot className="h-4 w-4 text-blue-600" />
              本地只读 MCP Server 一键接入（Claude Desktop / Cursor / Antigravity）
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <button
                onClick={handleTestMcp}
                disabled={busy !== null}
                className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
              >
                <Play className="h-3.5 w-3.5 text-blue-600" />
                测试 MCP 连通性
              </button>
              <button
                onClick={() => copyText('mcp-json', mcpJson)}
                disabled={!mcpJson}
                className="inline-flex items-center gap-1.5 rounded-lg bg-slate-900 px-3 py-1.5 text-xs font-medium text-white hover:bg-slate-800 disabled:opacity-50"
              >
                <Copy className="h-3.5 w-3.5" />
                {copiedKey === 'mcp-json' ? '已复制' : '复制 JSON'}
              </button>
            </div>
          </div>
          <p className="mt-1 text-xs text-slate-500">
            通过 stdio 本地运行，严格只读，内置 7 个查询工具并强制执行隐私黑名单。一键写入时会自动安全合并（保留其他 MCP 服务），并先备份为 <code className="rounded bg-slate-100 px-1 py-0.5">.liwechat.bak</code>；修改后请重启对应客户端生效。
          </p>

          {/* Auto-detected MCP clients */}
          <div className="mt-4 space-y-2.5">
            {mcpClients.map((client) => {
              const badge = client.parse_error
                ? { cls: 'border-rose-200 bg-rose-50 text-rose-700', text: '配置异常' }
                : client.up_to_date
                  ? { cls: 'border-emerald-200 bg-emerald-50 text-emerald-700', text: '已接入' }
                  : client.installed
                    ? { cls: 'border-amber-200 bg-amber-50 text-amber-700', text: '配置需更新' }
                    : { cls: 'border-slate-200 bg-slate-100 text-slate-600', text: '未接入' };

              return (
                <div
                  key={client.id}
                  className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-slate-200 bg-slate-50 px-4 py-3"
                >
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-xs font-semibold text-slate-900">{client.name}</span>
                      {client.detected && (
                        <span className="rounded-full border border-blue-200 bg-blue-50 px-1.5 py-0.5 text-[10px] text-blue-700">
                          已检测到
                        </span>
                      )}
                      <span className={`rounded-full border px-2 py-0.5 text-[10px] font-medium ${badge.cls}`}>
                        {badge.text}
                      </span>
                    </div>
                    <div className="mt-0.5 truncate font-mono text-[11px] text-slate-500" title={client.config_path}>
                      {client.config_path}
                    </div>
                    {client.parse_error && (
                      <div className="mt-1 text-[11px] text-rose-600">{client.parse_error}</div>
                    )}
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
                    <button
                      onClick={() => handleInstallMcp(client.id, client.name)}
                      disabled={busy !== null || Boolean(client.parse_error)}
                      className="rounded-lg bg-blue-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-blue-700 disabled:opacity-50"
                    >
                      {client.installed ? '更新配置' : '一键写入配置'}
                    </button>
                    {client.file_exists && (
                      <button
                        onClick={() => api.revealPath(client.config_path).catch((e) => setNotice({ kind: 'err', text: e.message }))}
                        className="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100"
                      >
                        <FolderOpen className="h-3.5 w-3.5" />
                        {REVEAL_LABEL}
                      </button>
                    )}
                    {client.installed && (
                      <button
                        onClick={() => handleUninstallMcp(client.id, client.name)}
                        disabled={busy !== null}
                        className="rounded-lg border border-rose-200 bg-white px-2.5 py-1.5 text-xs font-medium text-rose-700 hover:bg-rose-50 disabled:opacity-50"
                      >
                        移除
                      </button>
                    )}
                  </div>
                </div>
              );
            })}
          </div>

          <pre className="mt-3 overflow-x-auto rounded-xl bg-slate-900 p-4 text-xs text-emerald-300">
            {mcpJson || '正在加载 MCP 配置…'}
          </pre>
        </section>

        {/* 3. Local Content Indexer & Optional Extensions */}
        <section className="rounded-2xl border border-slate-200 bg-white p-5">
          <div className="flex items-center gap-2 text-sm font-semibold text-slate-900">
            <ScanText className="h-4 w-4 text-emerald-600" />
            本地离线内容索引与扩展组件
          </div>
          <p className="mt-1 text-xs text-slate-500">
            图片 OCR 与文档解析已内置；语音转文字（Whisper）与 SILK 微信语音解码属于可选扩展，可在此一键安装。
          </p>

          <div className="mt-4 grid gap-2.5 sm:grid-cols-2 lg:grid-cols-4">
            {extensions.map((ext) => {
              const isInstalling =
                installJob?.status === 'running' && installJob.extra === ext.extra && ext.extra !== null;
              return (
                <div
                  key={ext.id}
                  className="flex flex-col justify-between rounded-xl border border-slate-200 bg-slate-50 p-3"
                >
                  <div>
                    <div className="flex items-center justify-between gap-1.5">
                      <span className="text-xs font-semibold text-slate-900">{ext.name}</span>
                      <span
                        className={`shrink-0 rounded-full border px-1.5 py-0.5 text-[10px] font-medium ${
                          ext.installed
                            ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
                            : 'border-amber-200 bg-amber-50 text-amber-700'
                        }`}
                      >
                        {ext.installed ? (ext.builtin ? '已内置' : '已安装') : '未安装'}
                      </span>
                    </div>
                    <p className="mt-1 text-[11px] text-slate-500">{ext.description}</p>
                  </div>
                  {!ext.builtin && !ext.installed && ext.extra && (
                    <button
                      onClick={() => handleInstallExtension(ext.extra as 'voice' | 'media', ext.name)}
                      disabled={busy !== null || installJob?.status === 'running'}
                      className="mt-3 inline-flex items-center justify-center gap-1 rounded-lg bg-amber-600 px-2.5 py-1.5 text-[11px] font-semibold text-white hover:bg-amber-700 disabled:opacity-50"
                    >
                      {isInstalling ? (
                        <>
                          <Loader2 className="h-3 w-3 animate-spin" />
                          安装中…
                        </>
                      ) : (
                        <>
                          <Download className="h-3 w-3" />
                          一键安装 {ext.extra}
                        </>
                      )}
                    </button>
                  )}
                </div>
              );
            })}
          </div>

          {installJob && installJob.status !== 'idle' && (
            <div className="mt-3 overflow-hidden rounded-xl border border-slate-700 bg-slate-900">
              <div className="flex items-center justify-between border-b border-slate-700 px-3 py-1.5 text-[11px] text-slate-300">
                <span className="flex items-center gap-1.5">
                  {installJob.status === 'running' && <Loader2 className="h-3 w-3 animate-spin text-amber-400" />}
                  {installJob.status === 'ok' && <CheckCircle2 className="h-3 w-3 text-emerald-400" />}
                  {installJob.status === 'error' && <XCircle className="h-3 w-3 text-rose-400" />}
                  扩展安装日志：{installJob.extra}（{installJob.status}）
                </span>
                <span className="text-slate-500">uv sync --inexact --extra {installJob.extra}</span>
              </div>
              <pre className="max-h-40 overflow-y-auto p-3 text-[11px] leading-relaxed text-emerald-300">
                {installJob.log.join('\n') || '准备中…'}
              </pre>
            </div>
          )}

          <div className="mt-4 flex flex-wrap gap-2.5 border-t border-slate-100 pt-4">
            <button
              onClick={() => handleIndex(true, true)}
              disabled={busy !== null}
              className="rounded-lg bg-emerald-600 px-4 py-2 text-xs font-semibold text-white hover:bg-emerald-700 disabled:opacity-60"
            >
              {busy === 'all' ? '正在索引...' : '一键索引图片 OCR + 文档正文'}
            </button>
            <button
              onClick={() => handleIndex(true, false)}
              disabled={busy !== null}
              className="rounded-lg border border-slate-200 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-60"
            >
              {busy === 'ocr' ? '识别中...' : '仅 OCR 图片'}
            </button>
            <button
              onClick={() => handleIndex(false, true)}
              disabled={busy !== null}
              className="rounded-lg border border-slate-200 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-60"
            >
              {busy === 'doc' ? '解析中...' : '仅解析文档'}
            </button>
            <button
              onClick={handleTranscribe}
              disabled={busy !== null}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-60"
            >
              <Mic className="h-3.5 w-3.5 text-amber-600" />
              {busy === 'voice'
                ? '转写中...'
                : voiceInstalled
                  ? '批量转写语音 (Whisper)'
                  : '批量转写语音（需先安装 voice）'}
            </button>
          </div>
        </section>

        {/* 4. AI Privacy Policy */}
        <section className="rounded-2xl border border-slate-200 bg-white p-5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2 text-sm font-semibold text-slate-900">
              <Shield className="h-4 w-4 text-amber-600" />
              AI 隐私边界控制（同时约束 MCP 与 CLI Agent 模式）
            </div>
            <button
              onClick={handleSavePolicy}
              disabled={busy === 'policy'}
              className="rounded-lg bg-amber-600 px-4 py-1.5 text-xs font-semibold text-white hover:bg-amber-700 disabled:opacity-60"
            >
              {busy === 'policy' ? '保存中...' : '保存策略'}
            </button>
          </div>
          <div className="mt-3 flex flex-wrap items-center gap-6 text-xs text-slate-700">
            <label className="flex items-center gap-2">
              单次最多返回消息数：
              <input
                type="number"
                min={1}
                max={500}
                value={policy.max_messages_per_call}
                onChange={(e) =>
                  setPolicy({
                    ...policy,
                    max_messages_per_call: Math.max(1, Math.min(500, Number(e.target.value) || 80)),
                  })
                }
                className="w-20 rounded-md border border-slate-300 px-2 py-1 text-xs outline-none"
              />
            </label>
            <label className="flex cursor-pointer items-center gap-2">
              <input
                type="checkbox"
                checked={policy.allow_media_paths}
                onChange={(e) => setPolicy({ ...policy, allow_media_paths: e.target.checked })}
              />
              允许向 AI 返回本地媒体文件路径
            </label>
          </div>
          <div className="mt-4">
            <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
              <div className="text-xs font-medium text-slate-600">
                勾选【禁止暴露给 AI】的私密会话（已屏蔽 {policy.blocked_chats.length} 个）：
              </div>
              <input
                value={chatFilter}
                onChange={(e) => setChatFilter(e.target.value)}
                placeholder="输入名称或 chat_id 搜索（服务端秒搜）…"
                className="w-64 rounded-md border border-slate-200 px-2.5 py-1 text-xs outline-none focus:border-amber-500"
              />
            </div>
            {policy.blocked_chats.length > 0 && (
              <div className="mb-2.5 flex flex-wrap gap-1.5">
                {policy.blocked_chats.map((key) => (
                  <button
                    key={key}
                    type="button"
                    onClick={() => toggleBlockedChat(key)}
                    title="点击解除屏蔽"
                    className="inline-flex items-center gap-1 rounded-full border border-rose-200 bg-rose-50 px-2.5 py-0.5 text-[11px] font-medium text-rose-700 hover:bg-rose-100"
                  >
                    <span className="max-w-[200px] truncate">{key}</span>
                    <span>×</span>
                  </button>
                ))}
              </div>
            )}
            {conversations.length === 0 ? (
              <div className="text-xs text-slate-400">未找到匹配的会话</div>
            ) : (
              <div className="grid max-h-56 gap-1.5 overflow-y-auto rounded-xl border border-slate-200 p-3 sm:grid-cols-2 lg:grid-cols-3">
                {conversations.map((c) => {
                  const key = `${c.account_id}:${c.chat_id}`;
                  const checked =
                    policy.blocked_chats.includes(key) || policy.blocked_chats.includes(c.chat_id);
                  return (
                    <label
                      key={key}
                      className={`flex cursor-pointer items-center gap-2 rounded-lg px-2.5 py-1.5 text-xs ${
                        checked ? 'bg-rose-50 text-rose-800' : 'text-slate-700 hover:bg-slate-50'
                      }`}
                    >
                      <input
                        type="checkbox"
                        checked={checked}
                        onChange={() => toggleBlockedChat(key)}
                      />
                      <span className="truncate">{c.title || c.chat_id}</span>
                    </label>
                  );
                })}
              </div>
            )}
          </div>
        </section>

        {/* 5. Account Merge */}
        <section className="rounded-2xl border border-slate-200 bg-white p-5">
          <div className="flex items-center gap-2 text-sm font-semibold text-slate-900">
            <GitMerge className="h-4 w-4 text-violet-600" />
            多端账号融合（合并 iPhone 与 Mac 同账号）
          </div>
          <p className="mt-1 text-xs text-slate-500">
            将源账号（如 `ios_xxxx`）的联系人、标签与消息合并到目标账号（如 Mac `wxid_xxxx`），相同 `server_id` 自动去重。
          </p>
          {accounts.length < 2 ? (
            <div className="mt-3 text-xs text-slate-400">
              当前 Vault 只有 {accounts.length} 个账号；当你同时导入 iPhone 和 Mac 备份后可在此一键合并。
            </div>
          ) : (
            <div className="mt-3 flex flex-wrap items-center gap-2.5">
              <select
                value={srcAcc}
                onChange={(e) => setSrcAcc(e.target.value)}
                className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs outline-none"
              >
                {accounts.map((a) => (
                  <option key={a.account_id} value={a.account_id}>
                    源：{a.account_id} ({a.platform})
                  </option>
                ))}
              </select>
              <span className="text-xs text-slate-400">→ 合并至 →</span>
              <select
                value={dstAcc}
                onChange={(e) => setDstAcc(e.target.value)}
                className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs outline-none"
              >
                {accounts.map((a) => (
                  <option key={a.account_id} value={a.account_id}>
                    目标：{a.account_id} ({a.platform})
                  </option>
                ))}
              </select>
              <button
                onClick={handleMergeAccounts}
                disabled={busy === 'merge'}
                className="rounded-lg bg-violet-600 px-4 py-1.5 text-xs font-semibold text-white hover:bg-violet-700 disabled:opacity-60"
              >
                {busy === 'merge' ? '合并中...' : '执行融合'}
              </button>
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
