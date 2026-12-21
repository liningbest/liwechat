import type {
  Account,
  AiPolicy,
  AnalyticsData,
  BackgroundJob,
  BackupRun,
  CliStatus,
  Conversation,
  DbMaintenanceInfo,
  ExtensionInstallJob,
  IndexContentResult,
  IntegrationsStatus,
  IosBackupInfo,
  IosBackupInspect,
  IosZstdDictStatus,
  JobsSnapshot,
  MediaItem,
  MessageItem,
  RawBackup,
  SkillsStatus,
  SyncReadiness,
  Tag,
  UnusedMediaInfo,
  VaultStats,
  VerifyResult,
} from './types';

const TOKEN_STORAGE_KEY = 'liwechat_token';

function exchangeSessionCookie(token: string): void {
  try {
    fetch('/api/auth/session', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'X-LiWeChat-Token': token },
    }).catch(() => {
      // ignore; header auth remains active for API calls
    });
  } catch {
    // ignore
  }
}

function initAccessToken(): string | null {
  try {
    // Prefer URL fragment (#token=...) so token is never sent in HTTP query logs or Referer.
    const rawHash = window.location.hash.replace(/^#/, '');
    if (rawHash) {
      const hashParams = new URLSearchParams(rawHash);
      const hashToken = hashParams.get('token');
      if (hashToken) {
        sessionStorage.setItem(TOKEN_STORAGE_KEY, hashToken);
        hashParams.delete('token');
        const nextHash = hashParams.toString();
        const nextUrl = `${window.location.pathname}${window.location.search}${nextHash ? `#${nextHash}` : ''}`;
        window.history.replaceState({}, '', nextUrl);
        exchangeSessionCookie(hashToken);
        return hashToken;
      }
    }

    const params = new URLSearchParams(window.location.search);
    const urlToken = params.get('token');
    if (urlToken) {
      sessionStorage.setItem(TOKEN_STORAGE_KEY, urlToken);
      params.delete('token');
      const nextSearch = params.toString();
      const nextUrl = `${window.location.pathname}${nextSearch ? `?${nextSearch}` : ''}${window.location.hash}`;
      window.history.replaceState({}, '', nextUrl);
      exchangeSessionCookie(urlToken);
      return urlToken;
    }
    return sessionStorage.getItem(TOKEN_STORAGE_KEY);
  } catch {
    return null;
  }
}

let ACCESS_TOKEN: string | null = initAccessToken();

function authHeaders(): Record<string, string> {
  if (!ACCESS_TOKEN) {
    try {
      ACCESS_TOKEN = sessionStorage.getItem(TOKEN_STORAGE_KEY);
    } catch {
      // ignore
    }
  }
  return ACCESS_TOKEN ? { 'X-LiWeChat-Token': ACCESS_TOKEN } : {};
}

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const { headers: initHeaders, ...restInit } = init || {};
  const mergedHeaders = new Headers({ 'Content-Type': 'application/json', ...authHeaders() });
  if (initHeaders) {
    new Headers(initHeaders).forEach((value, key) => {
      mergedHeaders.set(key, value);
    });
  }
  const res = await fetch(url, {
    credentials: 'same-origin',
    ...restInit,
    headers: mergedHeaders,
  });
  if (!res.ok) {
    let msg = `${res.status} ${res.statusText}`;
    try {
      const data = await res.json();
      if (data?.detail) msg = String(data.detail);
    } catch {
      // ignore
    }
    throw new Error(msg);
  }
  return res.json();
}

export const api = {
  health: () => request<{ ok: boolean; vault_dir: string; vault_dir_display?: string }>('/api/health'),
  stats: () => request<VaultStats>('/api/stats'),
  analytics: (refresh = false) =>
    request<AnalyticsData>(`/api/analytics${refresh ? '?refresh=true' : ''}`),
  accounts: () => request<Account[]>('/api/accounts'),

  conversations: (params?: {
    q?: string;
    archived?: boolean;
    is_group?: boolean;
    tag?: string;
    limit?: number;
    offset?: number;
  }) => {
    const sp = new URLSearchParams();
    if (params?.q) sp.set('q', params.q);
    if (params?.archived !== undefined) sp.set('archived', String(params.archived));
    if (params?.is_group !== undefined) sp.set('is_group', String(params.is_group));
    if (params?.tag) sp.set('tag', params.tag);
    if (params?.limit !== undefined) sp.set('limit', String(params.limit));
    if (params?.offset !== undefined) sp.set('offset', String(params.offset));
    return request<Conversation[]>(`/api/conversations?${sp.toString()}`);
  },

  conversation: (accountId: string, chatId: string) =>
    request<Conversation>(
      `/api/conversations/${encodeURIComponent(accountId)}/${encodeURIComponent(chatId)}`
    ),

  allConversations: async (params?: { q?: string; archived?: boolean; tag?: string }) => {
    const pageSize = 500;
    const out: Conversation[] = [];
    const seen = new Set<string>();
    let offset = 0;
    while (true) {
      const page = await api.conversations({ ...params, limit: pageSize, offset });
      for (const c of page) {
        const key = `${c.account_id}:${c.chat_id}`;
        if (!seen.has(key)) {
          seen.add(key);
          out.push(c);
        }
      }
      if (page.length < pageSize) break;
      offset += page.length;
    }
    return out;
  },

  patchConversation: (accountId: string, chatId: string, patch: { pinned?: boolean; archived?: boolean }) =>
    request<Conversation>(
      `/api/conversations/${encodeURIComponent(accountId)}/${encodeURIComponent(chatId)}`,
      { method: 'PATCH', body: JSON.stringify(patch) }
    ),

  messages: (
    accountId: string,
    chatId: string,
    opts?: { include_deleted?: boolean; limit?: number; offset?: number; order?: 'asc' | 'desc' }
  ) => {
    const sp = new URLSearchParams();
    if (opts?.include_deleted) sp.set('include_deleted', 'true');
    if (opts?.limit) sp.set('limit', String(opts.limit));
    if (opts?.offset) sp.set('offset', String(opts.offset));
    if (opts?.order) sp.set('order', opts.order);
    return request<{ items: MessageItem[]; total: number }>(
      `/api/conversations/${encodeURIComponent(accountId)}/${encodeURIComponent(chatId)}/messages?${sp.toString()}`
    );
  },

  messageContext: (messageId: number, windowSize = 20) =>
    request<{ account_id: string; chat_id: string; target_id: number; messages: MessageItem[] }>(
      `/api/messages/${messageId}/context?window=${windowSize}`
    ),

  patchMessage: (messageId: number, is_deleted: boolean) =>
    request<{ ok: boolean; id: number; is_deleted: boolean }>(
      `/api/messages/${messageId}`,
      { method: 'PATCH', body: JSON.stringify({ is_deleted }) }
    ),

  search: (q: string, msg_type?: string) => {
    const sp = new URLSearchParams({ q });
    if (msg_type) sp.set('msg_type', msg_type);
    return request<MessageItem[]>(`/api/search?${sp.toString()}`);
  },

  media: (params?: {
    kind?: string;
    q?: string;
    sort?: 'time' | 'size';
    limit?: number;
    offset?: number;
    before_ts?: number;
    before_id?: number;
    before_size?: number;
    before_sha?: string;
  }) => {
    const sp = new URLSearchParams();
    if (params?.kind) sp.set('kind', params.kind);
    if (params?.q) sp.set('q', params.q);
    if (params?.sort) sp.set('sort', params.sort);
    if (params?.limit) sp.set('limit', String(params.limit));
    if (params?.offset) sp.set('offset', String(params.offset));
    if (params?.before_ts !== undefined) sp.set('before_ts', String(params.before_ts));
    if (params?.before_id !== undefined) sp.set('before_id', String(params.before_id));
    if (params?.before_size !== undefined) sp.set('before_size', String(params.before_size));
    if (params?.before_sha) sp.set('before_sha', params.before_sha);
    return request<MediaItem[]>(`/api/media?${sp.toString()}`);
  },

  tags: () => request<Tag[]>('/api/tags'),
  assignTag: (name: string, target_type: 'conversation' | 'message', target_id: string, color?: string) =>
    request<Tag>('/api/tags/assign', { method: 'POST', body: JSON.stringify({ name, target_type, target_id, color }) }),
  removeTag: (name: string, target_type: 'conversation' | 'message', target_id: string) =>
    request<{ ok: boolean }>('/api/tags/remove', { method: 'POST', body: JSON.stringify({ name, target_type, target_id }) }),

  backups: () => request<{ raw_backups: RawBackup[]; backup_runs: BackupRun[] }>('/api/backups'),
  scanBackup: (path: string, register = true) =>
    request<any>('/api/backups/scan', { method: 'POST', body: JSON.stringify({ path, register }) }),
  discover: (root?: string) =>
    request<{ accounts: any[] }>('/api/backups/discover', { method: 'POST', body: JSON.stringify({ root: root || null }) }),
  sync: (payload: { source?: string; keys_path?: string; account?: string }) =>
    request<any>('/api/backups/sync', { method: 'POST', body: JSON.stringify(payload) }),
  importArchive: (path: string) =>
    request<any>('/api/backups/import', { method: 'POST', body: JSON.stringify({ path }) }),
  iosBackups: (root?: string) => {
    const qs = root ? `?root=${encodeURIComponent(root)}` : '';
    return request<{ backups: IosBackupInfo[] }>(`/api/system/ios-backups${qs}`);
  },
  inspectIosBackup: (path: string) =>
    request<IosBackupInspect>('/api/system/ios-backup-inspect', {
      method: 'POST',
      body: JSON.stringify({ path }),
    }),
  importIosBackup: (path: string, account?: string) =>
    request<any>('/api/backups/import-ios', {
      method: 'POST',
      body: JSON.stringify({ path, account: account || null }),
    }),
  importIosBackupAsync: (path: string, account?: string) =>
    request<BackgroundJob>('/api/backups/import-ios-async', {
      method: 'POST',
      body: JSON.stringify({ path, account: account || null }),
    }),
  jobs: () => request<JobsSnapshot>('/api/jobs'),
  cancelJob: (jobId: string) =>
    request<BackgroundJob>(`/api/jobs/${encodeURIComponent(jobId)}/cancel`, { method: 'POST' }),
  iosZstdDictStatus: () => request<IosZstdDictStatus>('/api/system/ios-zstd-dict'),
  installIosZstdDict: (path: string) =>
    request<IosZstdDictStatus>('/api/system/ios-zstd-dict', {
      method: 'POST',
      body: JSON.stringify({ path }),
    }),
  repairIosZstd: (backup_path: string, account?: string, allow_without_dict = false) =>
    request<BackgroundJob>('/api/backups/repair-ios-zstd', {
      method: 'POST',
      body: JSON.stringify({ backup_path, account: account || null, allow_without_dict }),
    }),
  backfillIosFiles: (backup_path: string, account?: string) =>
    request<BackgroundJob>('/api/backups/backfill-ios-files', {
      method: 'POST',
      body: JSON.stringify({ backup_path, account: account || null }),
    }),
  ftsStatus: () => request<DbMaintenanceInfo>('/api/system/fts-status'),
  rebuildFts: () => request<BackgroundJob>('/api/system/rebuild-fts', { method: 'POST' }),
  vacuumDb: () => request<BackgroundJob>('/api/system/vacuum', { method: 'POST' }),
  unusedMedia: () => request<UnusedMediaInfo>('/api/system/unused-media'),
  cleanUnusedMedia: () =>
    request<BackgroundJob>('/api/system/unused-media/clean', { method: 'POST' }),
  backfillThumbnails: () =>
    request<BackgroundJob>('/api/system/backfill-thumbnails', { method: 'POST' }),
  verify: () => request<VerifyResult>('/api/verify', { method: 'POST' }),
  verifyAsync: () => request<BackgroundJob>('/api/verify-async', { method: 'POST' }),

  readiness: (params?: { source?: string; keys_path?: string }) => {
    const sp = new URLSearchParams();
    if (params?.source) sp.set('source', params.source);
    if (params?.keys_path) sp.set('keys_path', params.keys_path);
    const qs = sp.toString();
    return request<SyncReadiness>(`/api/system/readiness${qs ? `?${qs}` : ''}`);
  },
  pickPath: (mode: 'folder' | 'file', title?: string) =>
    request<{ path: string | null; cancelled: boolean }>('/api/system/pick-path', {
      method: 'POST',
      body: JSON.stringify({ mode, title }),
    }),
  openPrivacy: () => request<{ ok: boolean }>('/api/system/open-privacy', { method: 'POST' }),
  launchKeyWizard: () =>
    request<{ ok: boolean; path?: string }>('/api/system/launch-key-wizard', { method: 'POST' }),
  revealPath: (path: string) =>
    request<{ ok: boolean }>('/api/system/reveal', { method: 'POST', body: JSON.stringify({ path }) }),

  aiPolicy: () => request<AiPolicy>('/api/ai/policy'),
  updateAiPolicy: (patch: Partial<AiPolicy>) =>
    request<AiPolicy>('/api/ai/policy', { method: 'PUT', body: JSON.stringify(patch) }),
  mcpConfig: () => request<Record<string, any>>('/api/ai/mcp-config'),
  integrationsStatus: () => request<IntegrationsStatus>('/api/integrations/status'),
  installRecommendedIntegrations: () =>
    request<{ cli: CliStatus; skills: SkillsStatus; installed_skill_ids: string[] }>(
      '/api/integrations/install-recommended',
      { method: 'POST' }
    ),
  installCli: () => request<CliStatus>('/api/integrations/cli/install', { method: 'POST' }),
  uninstallCli: () => request<CliStatus>('/api/integrations/cli/uninstall', { method: 'POST' }),
  testCli: () =>
    request<{ ok: boolean; executable: string; exit_code: number; stats: VaultStats | null; stderr: string }>(
      '/api/integrations/cli/test',
      { method: 'POST' }
    ),
  installSkill: (target_id: string) =>
    request<SkillsStatus>('/api/integrations/skills/install', {
      method: 'POST',
      body: JSON.stringify({ target_id }),
    }),
  uninstallSkill: (target_id: string) =>
    request<SkillsStatus>('/api/integrations/skills/uninstall', {
      method: 'POST',
      body: JSON.stringify({ target_id }),
    }),
  installMcpClient: (client_id: string) =>
    request<{ client_id: string; config_path: string; backup_path: string | null; installed: boolean; up_to_date: boolean }>(
      '/api/integrations/mcp/install',
      { method: 'POST', body: JSON.stringify({ client_id }) }
    ),
  uninstallMcpClient: (client_id: string) =>
    request<{ client_id: string; config_path: string; backup_path: string | null; installed: boolean; up_to_date: boolean }>(
      '/api/integrations/mcp/uninstall',
      { method: 'POST', body: JSON.stringify({ client_id }) }
    ),
  testMcpServer: () =>
    request<{ ok: boolean; protocol_version: string | null; tool_count: number; tools: string[]; stats: VaultStats | null; error?: string }>(
      '/api/integrations/mcp/test',
      { method: 'POST' }
    ),
  installExtension: (extra: 'voice' | 'media') =>
    request<ExtensionInstallJob>('/api/integrations/extensions/install', {
      method: 'POST',
      body: JSON.stringify({ extra }),
    }),
  indexContent: (payload?: { index_images?: boolean; index_files?: boolean; limit?: number }) =>
    request<IndexContentResult>('/api/index-content', {
      method: 'POST',
      body: JSON.stringify(payload || { index_images: true, index_files: true, limit: 200 }),
    }),
  indexContentAsync: (payload?: { index_images?: boolean; index_files?: boolean; limit?: number }) =>
    request<BackgroundJob>('/api/index-content-async', {
      method: 'POST',
      body: JSON.stringify(payload || { index_images: true, index_files: true, limit: 200 }),
    }),
  transcribeVoices: (model = 'small') =>
    request<{ processed: number; updated_messages: number; skipped: number }>('/api/transcribe', {
      method: 'POST',
      body: JSON.stringify({ model, language: 'zh' }),
    }),
  transcribeVoicesAsync: (model = 'small') =>
    request<BackgroundJob>('/api/transcribe-async', {
      method: 'POST',
      body: JSON.stringify({ model, language: 'zh' }),
    }),
  mergeAccounts: (source_account_id: string, target_account_id: string) =>
    request<{
      source_account_id: string;
      target_account_id: string;
      moved_messages: number;
      deduplicated_messages: number;
      merged_contacts: number;
    }>('/api/accounts/merge', {
      method: 'POST',
      body: JSON.stringify({ source_account_id, target_account_id }),
    }),

  exportDownload: async (payload: {
    account_id: string;
    chat_id: string;
    format: string;
    start_ts?: number | null;
    end_ts?: number | null;
    exclude_deleted?: boolean;
  }) => {
    const res = await fetch('/api/export', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', ...authHeaders() },
      body: JSON.stringify(payload),
    });
    if (!res.ok) {
      let msg = `${res.status} ${res.statusText}`;
      try {
        const d = await res.json();
        if (d?.detail) msg = String(d.detail);
      } catch {
        // ignore
      }
      throw new Error(msg);
    }
    const cd = res.headers.get('Content-Disposition') || '';
    const m = cd.match(/filename\*=UTF-8''([^;]+)|filename="?([^";]+)"?/i);
    const filename = m ? decodeURIComponent(m[1] || m[2]) : `export_${payload.format}`;
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 5000);
    return filename;
  },
};

export function fmtBytes(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined) return '-';
  let v = bytes;
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  for (const u of units) {
    if (v < 1024 || u === 'TB') return u === 'B' ? `${Math.round(v)} B` : `${v.toFixed(1)} ${u}`;
    v /= 1024;
  }
  return `${bytes} B`;
}

/** The UI always runs on the same computer as the local server, so the browser's OS is the host OS. */
export const IS_WINDOWS = typeof navigator !== 'undefined' && /Windows/i.test(navigator.userAgent);
export const REVEAL_LABEL = IS_WINDOWS ? '资源管理器' : '访达';

export function fmtDateTime(ts: number | null | undefined): string {
  if (!ts) return '-';
  return new Date(ts * 1000).toLocaleString('zh-CN', { hour12: false });
}

export function fmtDate(ts: number | null | undefined): string {
  if (!ts) return '-';
  return new Date(ts * 1000).toLocaleDateString('zh-CN');
}

export function fmtTime(ts: number | null | undefined): string {
  if (!ts) return '';
  return new Date(ts * 1000).toLocaleTimeString('zh-CN', { hour12: false, hour: '2-digit', minute: '2-digit' });
}

export function mediaUrl(sha256: string, download = false): string {
  return `/api/media/${sha256}${download ? '?download=1' : ''}`;
}
