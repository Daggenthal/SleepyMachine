/**
 * Decky Loader v3 backend RPC bindings (`@decky/api`).
 */

import { callable } from "@decky/api";
import type {
  DaemonConfig,
  DashboardState,
  DiagnosticsInfo,
  DiskBenchmarkResult,
  DriveInfo,
  OperationResult,
  OrphanCleanupResult,
  RemoteOperationResult,
  ResumePreflightResult,
  RunningHookedGame,
  SlotListResponse,
  SystemHealthInfo,
  SystemMemorySnapshot,
} from "./types";

export const getDashboard = callable<[], DashboardState>("get_dashboard");

export const getSystemMemory = callable<[], SystemMemorySnapshot>("get_system_memory");

export const getStorageInfo = callable<[path?: string], DriveInfo>("get_storage_info");

export const getHealth = callable<[], SystemHealthInfo>("get_health");

export const runDiskBenchmark = callable<[sample_mb?: number], DiskBenchmarkResult>(
  "run_disk_benchmark"
);

export const getConfig = callable<[], DaemonConfig>("get_config");

export const setConfig = callable<
  [
    quota_bytes?: number | null,
    compression?: string | null,
    developer_options_enabled?: boolean | null,
  ],
  DaemonConfig
>("set_config");

export const listSlots = callable<[], SlotListResponse>("list_slots");

export const discoverRunningGames = callable<[], RunningHookedGame[]>("discover_running_games");

export const getDiagnostics = callable<[], DiagnosticsInfo>("get_diagnostics");

export const discardSlot = callable<[slot_id: string], boolean>("discard_slot");

export const cleanupOrphanedSnapshots = callable<[], OrphanCleanupResult>(
  "cleanup_orphaned_snapshots"
);

export const checkResumePreflight = callable<
  [app_id: string, required_raw_bytes?: number, exclude_sock_path?: string],
  ResumePreflightResult
>("check_resume_preflight");

export const suspendRemoteSession = callable<
  [sock_path: string, codec?: string],
  RemoteOperationResult
>("suspend_remote_session");

export const resumeRemoteSession = callable<[sock_path: string], RemoteOperationResult>(
  "resume_remote_session"
);

export const discardRemoteSession = callable<[sock_path: string], RemoteOperationResult>(
  "discard_remote_session"
);

export const suspendGame = callable<
  [pid: number, app_id: string, title: string, game_dir?: string, socket_path?: string],
  OperationResult
>("suspend_game");

export const resumeSlot = callable<[slot_id: string], OperationResult>("resume_slot");
