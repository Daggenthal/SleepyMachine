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
  compression: "zstd-1" | "lz4" | string;
  developer_options_enabled: boolean;
  last_benchmark: DiskBenchmarkResult | null;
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

export interface DashboardState {
  memory: SystemMemorySnapshot;
  storage: DriveInfo;
  config: DaemonConfig;
  slots: SlotListResponse;
  running_games: RunningHookedGame[];
}

export interface DiagnosticsInfo {
  layer_so_path: string | null;
  layer_installed: boolean;
  tools: Record<string, string | null>;
  snapshot_dir: string;
  memory: SystemMemorySnapshot;
  storage: DriveInfo;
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
  const delta = Math.max(0, Math.floor(Date.now() / 1000 - createdWallSeconds));
  if (delta < 60) return `${delta}s ago`;
  if (delta < 3600) return `${Math.floor(delta / 60)}m ago`;
  if (delta < 86400) return `${Math.floor(delta / 3600)}h ago`;
  return `${Math.floor(delta / 86400)}d ago`;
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
