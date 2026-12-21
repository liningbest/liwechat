export interface Tag {
  id: number;
  name: string;
  color: string;
  item_count?: number;
}

export interface Account {
  account_id: string;
  platform: string;
  wxid: string | null;
  nickname: string | null;
  created_at: number;
  updated_at: number;
}

export interface Conversation {
  account_id: string;
  chat_id: string;
  title: string | null;
  is_group: number;
  msg_count: number;
  media_count: number;
  first_ts: number | null;
  last_ts: number | null;
  last_preview: string | null;
  pinned: number;
  archived: number;
  tags: Tag[];
}

export interface MessageItem {
  id: number;
  account_id: string;
  chat_id: string;
  server_id: string | null;
  local_id: number | null;
  sender_id: string | null;
  sender_name: string;
  is_self: number;
  timestamp: number;
  msg_type: string;
  text_content: string | null;
  extra: Record<string, any>;
  media_sha256: string | null;
  media_name: string | null;
  media_status: string;
  media_kind: string | null;
  media_mime_type: string | null;
  media_ext: string | null;
  media_original_name: string | null;
  media_size_bytes: number | null;
  media_width: number | null;
  media_height: number | null;
  media_duration_ms: number | null;
  media_transcript: string | null;
  is_deleted: number;
  tags: Tag[];
  chat_title?: string;
}

export interface MediaItem {
  message_id: number;
  account_id: string;
  chat_id: string;
  chat_title: string | null;
  sender_id: string | null;
  is_self: number;
  timestamp: number;
  media_name: string | null;
  media_status?: string | null;
  sha256: string;
  kind: string;
  mime_type: string | null;
  ext: string;
  original_name: string | null;
  size_bytes: number;
  width: number | null;
  height: number | null;
  duration_ms: number | null;
  transcript: string | null;
  rel_path: string;
}

export interface RawBackup {
  id: number;
  format: string;
  root_path: string;
  account_hint: string | null;
  package_name: string | null;
  device_name: string | null;
  total_size_bytes: number;
  file_count: number;
  media_file_count: number;
  chat_wxids: string[];
  min_ts: number | null;
  max_ts: number | null;
  backup_ts: number | null;
  integrity_ok: number;
  integrity_detail: string | null;
  scanned_at: number;
}

export interface BackupRun {
  id: number;
  source_type: string;
  account_id: string | null;
  source_path: string | null;
  started_at: number;
  finished_at: number | null;
  status: string;
  new_messages: number;
  skipped_messages: number;
  new_media: number;
  high_water_ts: number | null;
  notes: string | null;
}

export interface VaultStats {
  vault_dir: string;
  accounts: number;
  contacts: number;
  conversations: number;
  messages: number;
  media_assets: number;
  media_by_kind: Record<string, number>;
  total_media_bytes: number;
  backup_runs: number;
  raw_backups: number;
}

export interface AnalyticsData {
  stats: VaultStats;
  media_by_kind: { kind: string; count: number; size_bytes: number }[];
  top_conversations_by_media: {
    account_id: string;
    chat_id: string;
    title: string | null;
    media_count: number;
    size_bytes: number;
  }[];
  largest_media: {
    sha256: string;
    kind: string;
    ext: string;
    original_name: string | null;
    size_bytes: number;
    message_id: number | null;
    chat_id: string | null;
    chat_title: string | null;
    timestamp: number | null;
  }[];
  missing_media_count: number;
  monthly_activity: { month: string; count: number }[];
  cached?: boolean;
  computed_at?: number;
}

export interface VerifyResult {
  ok: boolean;
  db_ok: boolean;
  db_detail: string[];
  media_checked: number;
  media_bad_count: number;
  media_bad: { sha256: string; rel_path: string; error: string }[];
}

export interface JumpTarget {
  account_id: string;
  chat_id: string;
  message_id?: number;
}

export interface SyncReadiness {
  platform: string;
  sip_enabled: boolean | null;
  wechat_running: boolean;
  wechat_pid: number | null;
  disk_access_ok: boolean;
  disk_access_error: string | null;
  accounts: {
    version: string;
    account_id: string;
    account_dir: string;
    message_dbs: string[];
    contact_db: string | null;
  }[];
  keys_ready: boolean;
  keys_path: string | null;
  db_key_count: number;
  has_image_key: boolean;
  ready_to_sync: boolean;
  suggested_backup_dirs: string[];
}

export interface IosBackupInfo {
  path: string;
  udid: string;
  device_name: string | null;
  product_version: string | null;
  last_backup_ts: number | null;
  is_encrypted: boolean;
  account_hashes: string[];
  has_wechat: boolean;
  location?: 'internal' | 'external' | 'other' | 'network';
  volume_name?: string | null;
}

export interface IosImportedAccount {
  account_hash: string;
  account_id: string;
  imported: boolean;
  nickname?: string | null;
  last_import_ts?: number | null;
  message_count?: number;
  latest_message_ts?: number | null;
}

export interface IosBackupInspect {
  input_path: string;
  resolved_path: string | null;
  status: 'ok' | 'warning' | 'error' | 'choose';
  code: string;
  message: string;
  hint: string | null;
  notes: string[];
  backup: IosBackupInfo | null;
  candidates: IosBackupInfo[];
  location: 'internal' | 'external' | 'other' | 'network' | null;
  volume_name: string | null;
  same_volume_as_vault: boolean | null;
  vault_free_bytes: number | null;
  imported_accounts: IosImportedAccount[];
  integrity?: {
    db_files: number;
    db_missing: number;
    sampled_files: number;
    sampled_missing: number;
    sample_limit: number;
    full_check: boolean;
  } | null;
}

export interface AiPolicy {
  blocked_chats: string[];
  max_messages_per_call: number;
  allow_media_paths: boolean;
}

export interface IndexContentResult {
  images_processed: number;
  images_with_text: number;
  files_processed: number;
  files_with_text: number;
  messages_reindexed: number;
}

export interface CliStatus {
  source_path: string;
  target_path: string;
  source_exists: boolean;
  installed: boolean;
  is_symlink: boolean;
  points_to_current: boolean;
  bin_dir_in_path: boolean;
  shell_rc_path: string;
  shell_rc_updated?: boolean;
}

export interface SkillTargetStatus {
  id: string;
  name: string;
  description: string;
  target_path: string;
  detected: boolean;
  installed: boolean;
  points_to_current: boolean;
}

export interface SkillsStatus {
  source_path: string;
  source_exists: boolean;
  targets: SkillTargetStatus[];
  installed_ids?: string[];
}

export interface McpClientStatus {
  id: string;
  name: string;
  config_path: string;
  detected: boolean;
  file_exists: boolean;
  installed: boolean;
  up_to_date: boolean;
  parse_error: string | null;
  current_entry: Record<string, any> | null;
}

export interface ExtensionItem {
  id: string;
  name: string;
  description: string;
  builtin: boolean;
  installed: boolean;
  extra: string | null;
  command: string | null;
}

export interface ExtensionInstallJob {
  status: 'idle' | 'running' | 'ok' | 'error';
  extra: string | null;
  log: string[];
  error: string | null;
  started_at: number | null;
  finished_at: number | null;
}

export interface ExtensionsStatus {
  items: ExtensionItem[];
  uv_path: string | null;
  install_job: ExtensionInstallJob;
}

export interface IntegrationsStatus {
  cli: CliStatus;
  skills: SkillsStatus;
  mcp_clients: McpClientStatus[];
  extensions: ExtensionsStatus;
}

export interface BackgroundJob {
  id: string;
  kind: string;
  title: string;
  status: 'running' | 'ok' | 'error' | 'cancelled';
  stage: string;
  current: number;
  total: number;
  percent: number;
  detail: string;
  result: Record<string, any> | null;
  error: string | null;
  started_at: number;
  finished_at: number | null;
}

export interface DbMaintenanceInfo {
  uses_rowid: boolean;
  unnamed_groups: number;
  db_size_bytes: number;
  freelist_bytes: number;
  disk_free_bytes: number;
  vacuum_required_bytes: number;
  can_vacuum: boolean;
  thumbnail_candidates: number | null;
  has_thumbnail_candidates: boolean;
}

export interface UnusedMediaInfo {
  unused_assets: number;
  unused_asset_bytes: number;
  unused_by_ext: { ext: string; count: number; bytes: number }[];
  files_scanned: boolean;
  tmp_files: number;
  tmp_bytes: number;
  stray_files: number;
  stray_bytes: number;
  cache_files: number;
  cache_bytes: number;
  total_files: number;
  total_bytes: number;
  disk_free_bytes: number;
}

export interface JobsSnapshot {
  active: BackgroundJob | null;
  recent: BackgroundJob[];
}

export interface IosZstdDictStatus {
  installed: boolean;
  path: string;
  size_bytes: number;
  dict_id: number | null;
  md5: string | null;
  source?: 'user' | 'bundled' | 'explicit' | null;
  bundled_available?: boolean;
  has_corrupted?: boolean;
  corrupted_count?: number | null;
  misfiled_count?: number;
  error?: string;
}
