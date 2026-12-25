/**
 * Shared TypeScript types matching `decky_plugin/main.py` and `quick_resume_daemon`.
 */

export const GIB = 1024 * 1024 * 1024;

export interface GpuMemoryInfo {
  card_name: string;
  vram_used_bytes: number;
  vram_total_bytes: number | null;
  gtt_used_bytes: number | null;
  gtt_total_bytes: number | null;
}

export interface SystemMemorySnapshot {
  gpus: GpuMemoryInfo[];
  ram_total_bytes: number;
  ram_available_bytes: number;
  total_vram_used_bytes: number;
  total_vram_capacity_bytes: number;
}

export interface DriveInfo {
  path: string;
  mountpoint: string;
  device: string;
  media_type: "nvme" | "microsd" | "usb" | "sata" | "unknown" | string;
  is_microsd: boolean;
  is_rotational: boolean;
  total_bytes: number;
  free_bytes: number;
  min_quota_bytes: number;
  max_quota_bytes: number;
  recommended_for_snapshots: boolean;
  warning: string | null;
  configured_quota_bytes: number;
  current_snapshot_usage_bytes: number;
}

export interface DiskBenchmarkResult {
  directory: string;
  media_type: string;
  sample_bytes: number;
  write_mb_per_sec: number;
  read_mb_per_sec: number;
  est_8gb_resume_sec: number;
  est_16gb_resume_sec: number;
}

export interface StageTimingsMs {
  freeze_ms: number;
  criu_dump_ms: number;
  compress_ms: number;
  total_suspend_ms: number;
  decompress_ms: number;
  criu_restore_ms: number;
  thaw_ms: number;
  total_resume_ms: number;
}

export interface BgCompressProgress {
  active: boolean;
  codec: string;
  raw_bytes: number;
  compressed_bytes: number;
  progress_pct: number;
  speed_mb_per_sec: number;
  elapsed_sec: number;
  eta_sec: number;
}

export interface OperationProgress {
  active: boolean;
  operation: "suspend" | "resume" | "" | string;
  stage: string;
  stage_label: string;
  stage_index: number;
  stage_total: number;
  started_at: number;
  est_total_sec: number;
  elapsed_sec: number;
  eta_sec: number;
  progress_pct: number;
  vram_bytes: number;
  raw_bytes: number;
  compressed_bytes: number;
  bytes_done?: number;
  bytes_total?: number;
  speed_mb_per_sec?: number;
  compression_mb_per_sec: number;
  compression_codec?: string;
  compression_ratio?: number;
}

export interface RemoteSessionInfo {
  ok: boolean;
  session_id: string;
  sock_path: string;
  title: string;
  app_id: string;
  cwd: string;
  pid: number;
  ns_pid: number;
  state: "RUNNING" | "SUSPENDING" | "RESUMING" | "SUSPENDED" | "CLOSED" | string;
  ipc_socket: string;
  suspended_slot_id: string | null;
  slot_raw_bytes: number;
  slot_compressed_bytes: number;
  slot_vram_evicted_bytes: number;
  compression_mb_per_sec: number;
  suspended_at_wall: number;
  game_on_microsd: boolean;
  bg_compressing?: boolean;
  bg_compress_progress?: BgCompressProgress | null;
  last_error?: string;
  op_progress?: OperationProgress;
  persistent_log_path: string;
  game_log_path?: string;
  live_log_path?: string;
  live_logging?: boolean;
  thumbnail_data_url?: string;
  restore_estimate?: RestoreEstimate;
  sentinel_pid: number;
  last_suspend: RemoteOperationResult | null;
  last_resume: RemoteOperationResult | null;
}

export interface EvictableSlotInfo {
  slot_id: string;
  app_id: string;
  title: string;
  size_bytes: number;
  created_at_wall: number;
}

export interface RemoteOperationResult {
  ok: boolean;
  message: string;
  pid?: number;
  title?: string;
  sock_path?: string;
  process_exited?: boolean;
  first_frame_ms?: number;
  vram_evicted_bytes?: number;
  raw_bytes?: number;
  compressed_bytes?: number;
  compression_ratio?: number;
  timings?: StageTimingsMs;
  error_detail?: string;
  auto_suspended_games?: string[];
  quota_full?: boolean;
  evicted_games?: string[];
  evictable_games?: EvictableSlotInfo[];
}

export interface OrphanedSlotDetail {
  slot_id: string;
  app_id: string;
  title: string;
  size_bytes: number;
  created_at_wall: number;
  from_previous_boot: boolean;
  reason: "previous_boot" | "session_ended" | string;
}

export interface BatteryStatusInfo {
  has_battery: boolean;
  capacity_pct: number | null;
  status: string;
  discharging: boolean;
  critical: boolean;
  threshold_pct: number;
  device_name: string;
}

export interface PowerHookStatusInfo {
  installed: boolean;
  shutdown_hook_installed: boolean;
  battery_watch_installed: boolean;
  shutdown_hook_enabled: boolean;
  battery_watch_enabled: boolean;
  unit_dir: string;
  ok?: boolean;
  systemctl_applied?: boolean;
  systemctl_note?: string;
}

export interface SystemHealthInfo {
  fan_control_present: boolean;
  fan_control_healthy: boolean;
  fan_control_detail: string;
  cpu_temp_c: number | null;
  gpu_jxn_temp_c: number | null;
  gpu_mem_temp_c: number | null;
  fan_rpm: number | null;
  warnings: string[];
  critical: boolean;
  orphaned_slots: string[];
  orphaned_details?: OrphanedSlotDetail[];
  reboot_stale_count?: number;
  cold_boot_recoverable_count?: number;
  orphaned_reclaimable_bytes: number;
  persistent_log_dir: string;
  battery?: BatteryStatusInfo;
  power_hooks?: PowerHookStatusInfo;
}

export interface UnmanagedRunningGame {
  app_id: string;
  title: string;
  pids: number[];
}

export interface ResumePreflightResult {
  allowed: boolean;
  reasons: string[];
  will_auto_suspend?: boolean;
  needs_switch_confirm?: boolean;
  other_managed_running?: Array<{
    app_id: string;
    title: string;
    sock_path: string;
  }>;
  other_unmanaged_running?: UnmanagedRunningGame[];
  conflict: {
    has_running_conflict: boolean;
    reason: string;
  };
  memory: {
    allowed: boolean;
    warning: string | null;
    reason: string;
    required_bytes: number;
    ram_available_bytes: number;
    swap_free_bytes: number;
  };
  health: SystemHealthInfo;
}

export interface OrphanCleanupResult {
  orphaned_slot_ids: string[];
  total_reclaimable_bytes: number;
}

export interface RestoreEstimate {
  min_sec: number;
  max_sec: number;
  is_heavy: boolean;
  vram_bytes: number;
  raw_bytes: number;
  is_cold_boot: boolean;
}

export interface ActiveColdResumeInfo {
  slot_id: string;
  app_id: string;
  title: string;
  pid: number;
  started_at_wall: number;
  updated_at_wall?: number;
  elapsed_sec: number;
  active: boolean;
  stage: string;
  stage_label: string;
  stage_index: number;
  stage_total: number;
  progress_pct: number;
  eta_sec: number;
  speed_mb_per_sec: number;
  vram_bytes: number;
  raw_bytes: number;
  compressed_bytes: number;
  compression?: string;
  est_min_sec: number;
  est_max_sec: number;
  is_heavy: boolean;
}

export interface SnapshotSlot {
  slot_id: string;
  app_id: string;
  title: string;
  pid: number;
  created_at_wall: number;
  suspended_at_monotonic: number;
  size_bytes: number;
  raw_bytes: number;
  compression: string;
  compression_ratio: number;
  images_dir: string;
  archive_path: string | null;
  wayland_inode: number | null;
  game_on_microsd: boolean;
  vram_evicted_bytes: number;
  boot_id?: string;
  from_previous_boot?: boolean;
  cold_boot_capable?: boolean;
  cold_boot_recoverable?: boolean;
  restore_estimate?: RestoreEstimate;
  thumbnail_path?: string | null;
  thumbnail_data_url?: string;
  timings: StageTimingsMs;
}

export interface SlotListResponse {
  total_usage_bytes: number;
  max_quota_bytes: number;
  developer_options_enabled: boolean;
  slots: SnapshotSlot[];
}

export interface DaemonConfig {
  snapshot_dir: string;
  quota_bytes: number;
  compression: "zstd-fast" | "zstd-1" | "lz4" | "none" | string;
  developer_options_enabled: boolean;
  background_compression?: boolean;
  auto_suspend_on_switch?: boolean;
  auto_lru_eviction?: boolean;
  auto_suspend_on_power_event?: boolean;
  critical_battery_pct?: number;
  controller_quick_suspend?: boolean;
  verbose_logging?: boolean;
  live_logging?: boolean;
  last_benchmark: DiskBenchmarkResult | null;
}

export interface LogFileEntry {
  name: string;
  path: string;
  category: "criu" | "vulkan_game" | "live" | "live_game" | "session" | "decky" | "wrapper" | "other" | string;
  size_bytes: number;
  mtime: number;
}

export interface LogListResponse {
  log_dir: string;
  logs: LogFileEntry[];
  latest_error: string;
  live_logging?: boolean;
}

export interface ClearLogsResult {
  ok: boolean;
  removed_files: number;
  freed_bytes: number;
  log_dir: string;
  message?: string;
}

export interface LogTailResponse {
  ok: boolean;
  name: string;
  path?: string;
  lines: string[];
  total_lines: number;
  error_count: number;
  last_error?: string;
  text: string;
}

export interface DiagnosticReportExport {
  ok: boolean;
  path: string;
  latest_path: string;
  size_bytes: number;
  text: string;
}

export interface ClipboardResult {
  ok: boolean;
  method: string;
  message: string;
}

export interface RunningHookedGame {
  pid: number;
  socket_path: string;
  app_id: string;
  title: string;
  game_dir: string;
  lifecycle_state: string;
  tracked_devices: number;
  tracked_allocations: number;
  tracked_swapchains: number;
  open_drm_fds: number;
  tracked_vram_bytes: number;
  evicted_host_bytes: number;
  present_count: number;
  anticheat_allowed: boolean;
  anticheat_reason: string;
  anticheat_matches: string[];
  game_on_microsd: boolean;
  game_media_type: string;
  game_storage_warning: string | null;
}

export interface ManagedGamesSummary {
  enabled_count: number;
  tracked_count: number;
  enabled_app_ids?: string[];
  wrapper_path: string;
  wrapper_exists: boolean;
  criu_helper_path?: string;
  criu_helper_authorized?: boolean;
  criu_helper_error?: string;
}

export interface ManagedLaunchRecord {
  app_id: string;
  title: string;
  enabled: boolean;
  before_launch_options: string;
  after_launch_options: string;
  last_restored_launch_options: string | null;
  updated_at: number;
}

export type GameSupportStatus = "supported" | "unsupported_anticheat" | "unavailable" | string;
export type GameFilterMode = "supported" | "enabled" | "all" | "unsupported";

export interface InstalledSteamGame {
  app_id: string;
  title: string;
  install_dir: string;
  library_path: string;
  size_on_disk: number;
  last_played: number;
  supported: boolean;
  support_status: GameSupportStatus;
  support_reason: string;
  anticheat_vendors: string[];
  anticheat_matches: string[];
  game_on_microsd: boolean;
  game_media_type: string;
  enabled: boolean;
  has_wrapper_in_steam: boolean;
  stale_wrapper_path?: boolean;
  current_launch_options: string;
  saved_before_launch_options: string | null;
  saved_after_launch_options: string | null;
  has_custom_options: boolean;
}

export interface InstalledGamesResponse {
  wrapper_path: string;
  wrapper_exists: boolean;
  ledger_path: string;
  counts: {
    total: number;
    supported: number;
    enabled: number;
    unsupported: number;
  };
  games: InstalledSteamGame[];
}

export interface PrepareEnableGameResult {
  ok: boolean;
  app_id: string;
  title?: string;
  enabled?: boolean;
  blocked_anticheat?: boolean;
  anticheat_vendors?: string[];
  before_launch_options?: string;
  after_launch_options?: string;
  previous_record?: ManagedLaunchRecord | null;
  message: string;
}

export interface PrepareDisableGameResult {
  ok: boolean;
  app_id: string;
  title?: string;
  enabled?: boolean;
  restored_launch_options?: string;
  before_launch_options?: string;
  after_launch_options?: string;
  previous_record?: ManagedLaunchRecord | null;
  message: string;
}

export interface LaunchOptionsLedgerResponse {
  wrapper_path: string;
  wrapper_exists: boolean;
  ledger_path: string;
  records: Record<string, ManagedLaunchRecord>;
}

export interface DashboardState {
  memory: SystemMemorySnapshot;
  storage: DriveInfo;
  health?: SystemHealthInfo;
  config: DaemonConfig;
  slots: SlotListResponse;
  remote_sessions?: RemoteSessionInfo[];
  active_cold_resumes?: ActiveColdResumeInfo[];
  running_games: RunningHookedGame[];
  unmanaged_running_games?: UnmanagedRunningGame[];
  managed_games_summary?: ManagedGamesSummary;
}

export interface DiagnosticsInfo {
  layer_so_path: string | null;
  layer_installed: boolean;
  tools: Record<string, string | null>;
  snapshot_dir: string;
  health?: SystemHealthInfo;
  memory: SystemMemorySnapshot;
  storage: DriveInfo;
  remote_sessions?: RemoteSessionInfo[];
  running_games: RunningHookedGame[];
}

export interface OperationResult {
  ok: boolean;
  message: string;
  slot: SnapshotSlot | null;
  timings: StageTimingsMs | null;
  diagnostics: Record<string, unknown>;
}

export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let value = bytes;
  let unitIndex = 0;
  while (value >= 1024 && unitIndex < units.length - 1) {
    value /= 1024;
    unitIndex += 1;
  }
  return `${value.toFixed(unitIndex === 0 ? 0 : 1)} ${units[unitIndex]}`;
}

export function formatMs(ms: number): string {
  if (!Number.isFinite(ms) || ms <= 0) return "0 ms";
  if (ms >= 1000) {
    return `${(ms / 1000).toFixed(2)} s`;
  }
  return `${ms.toFixed(1)} ms`;
}

export function formatRelativeAge(createdWallSeconds: number): string {
  if (!Number.isFinite(createdWallSeconds) || createdWallSeconds <= 0) return "just now";
  const delta = Math.max(0, Math.floor(Date.now() / 1000 - createdWallSeconds));
  if (delta < 60) return `${delta}s ago`;
  if (delta < 3600) return `${Math.floor(delta / 60)}m ago`;
  if (delta < 86400) return `${Math.floor(delta / 3600)}h ago`;
  return `${Math.floor(delta / 86400)}d ago`;
}

export function formatSuspendedTimestamp(wallSeconds: number): string {
  if (!Number.isFinite(wallSeconds) || wallSeconds <= 0) return "Suspended";
  const rel = formatRelativeAge(wallSeconds);
  const dt = new Date(wallSeconds * 1000);
  const timeStr = dt.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  const now = new Date();
  const sameDay =
    dt.getFullYear() === now.getFullYear() &&
    dt.getMonth() === now.getMonth() &&
    dt.getDate() === now.getDate();
  if (sameDay) {
    return `${rel} • ${timeStr}`;
  }
  const dateStr = dt.toLocaleDateString([], { month: "short", day: "numeric" });
  return `${dateStr}, ${timeStr} (${rel})`;
}

export function bytesToGiB(bytes: number): number {
  return Math.max(0, Math.round(bytes / GIB));
}

export function giBToBytes(gib: number): number {
  return Math.round(gib) * GIB;
}

export function describeSlotSummary(resp: SlotListResponse): string {
  const used = formatBytes(resp.total_usage_bytes);
  const quota = formatBytes(resp.max_quota_bytes);
  return `${resp.slots.length} suspended game(s) — ${used} / ${quota} NVMe used`;
}

export function estimateRestoreDuration(params: {
  vramBytes?: number;
  rawBytes?: number;
  compressedBytes?: number;
  compression?: string;
  timings?: Partial<StageTimingsMs> | null;
  isColdBoot?: boolean;
}): RestoreEstimate {
  const vramBytes = Math.max(0, Number(params.vramBytes || 0));
  const rawBytes = Math.max(0, Number(params.rawBytes || 0));
  const compBytes = Math.max(0, Number(params.compressedBytes || 0));
  const vramGiB = vramBytes / GIB;
  const rawGiB = rawBytes / GIB;
  const isColdBoot = Boolean(params.isColdBoot);
  const isCompressed = (params.compression || "zstd-fast") !== "none" && (compBytes > 0 || rawBytes > 0);

  let decompMin = 0;
  let decompMax = 0;
  if (isCompressed && rawGiB > 0) {
    decompMin = isColdBoot ? rawGiB / 1.5 : rawGiB / 1.9;
    decompMax = isColdBoot ? rawGiB / 0.42 : rawGiB / 1.0;
  }

  const dumpS = Math.max(0, Number(params.timings?.criu_dump_ms || 0) / 1000);
  const restoreMin = Math.max(dumpS * 0.7, rawGiB * 0.35, 0.3);
  const restoreMax = Math.max(dumpS * 1.25, rawGiB * 0.7, 0.8);

  const freezeS = Math.max(0, Number(params.timings?.freeze_ms || 0) / 1000);
  const priorThawS = Math.max(0, Number(params.timings?.thaw_ms || 0) / 1000);
  const thawMin =
    priorThawS > 0.2
      ? Math.max(priorThawS * 0.85, vramGiB * 0.45)
      : Math.max(freezeS * 0.8, vramGiB * 0.55, 0.25);
  const thawMax =
    priorThawS > 0.2
      ? Math.max(priorThawS * 1.4, vramGiB * 0.95)
      : Math.max(freezeS * 1.45, vramGiB * 1.15, 0.6);

  const flushMin = vramGiB >= 2.5 ? 1.5 : 0;
  const flushMax = vramGiB >= 2.5 ? 4.0 : 0;
  const coldMin = isColdBoot ? 1.0 : 0;
  const coldMax = isColdBoot ? 2.5 : 0;

  const minSec = Math.max(1, Math.round(decompMin + restoreMin + thawMin + flushMin + coldMin));
  const maxSec = Math.max(
    minSec + 2,
    Math.round(decompMax + restoreMax + thawMax + flushMax + coldMax)
  );
  const isHeavy = vramBytes >= 1.5 * GIB || rawBytes >= 3.5 * GIB || maxSec >= 8;

  return {
    min_sec: minSec,
    max_sec: maxSec,
    is_heavy: isHeavy,
    vram_bytes: vramBytes,
    raw_bytes: rawBytes,
    is_cold_boot: isColdBoot,
  };
}

export function buildRestoreToast(
  title: string,
  est: RestoreEstimate
): { title: string; body: string; duration: number } {
  const vramStr = est.vram_bytes >= 512 * 1024 * 1024 ? `${formatBytes(est.vram_bytes)} VRAM` : "";
  const rawStr = est.raw_bytes >= 512 * 1024 * 1024 ? formatBytes(est.raw_bytes) : "";
  const sizeDetail =
    vramStr && rawStr
      ? `${vramStr} / ${rawStr}`
      : vramStr || rawStr || "large snapshot";

  if (est.is_heavy) {
    return {
      title: `⏳ Large Restore — ${title}`,
      body: `${sizeDetail} — refilling GPU VRAM may take ~${est.min_sec}–${est.max_sec}s. Please wait, do not force-close.`,
      duration: 9500,
    };
  }
  return {
    title: est.is_cold_boot ? `⚡ Resuming Across Reboot` : `⚡ Resuming from Disk`,
    body: `Restoring ${title} (~${est.min_sec}–${est.max_sec}s)…`,
    duration: 4000,
  };
}

export function buildSuspendToast(
  title: string,
  liveVramBytes: number
): { title: string; body: string; duration: number; isHeavy: boolean } {
  const vramGiB = Math.max(0, liveVramBytes) / GIB;
  if (vramGiB >= 2.0) {
    const minSec = Math.max(3, Math.round(vramGiB * 1.1));
    const maxSec = Math.max(minSec + 3, Math.round(vramGiB * 2.2));
    return {
      title: `🌙 Saving Large Game — ${title}`,
      body: `Evicting ~${formatBytes(liveVramBytes)} VRAM to disk (~${minSec}–${maxSec}s). Please wait, do not force-close.`,
      duration: 8500,
      isHeavy: true,
    };
  }
  return {
    title: "🌙 Suspending to Disk",
    body: `Saving ${title} to disk — please wait, do not force-close.`,
    duration: 4500,
    isHeavy: false,
  };
}
