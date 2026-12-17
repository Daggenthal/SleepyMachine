/**
 * Decky Loader v3 backend RPC bindings (`@decky/api`).
 */

import { callable } from "@decky/api";
import type {
  ClearLogsResult,
  ClipboardResult,
  DaemonConfig,
  DashboardState,
  DiagnosticReportExport,
  DiagnosticsInfo,
  DiskBenchmarkResult,
  DriveInfo,
  InstalledGamesResponse,
  LaunchOptionsLedgerResponse,
  LogListResponse,
  LogTailResponse,
  ManagedLaunchRecord,
  OperationResult,
  OrphanCleanupResult,
  PowerHookStatusInfo,
  PrepareDisableGameResult,
  PrepareEnableGameResult,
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
    background_compression?: boolean | null,
    auto_suspend_on_switch?: boolean | null,
    verbose_logging?: boolean | null,
    live_logging?: boolean | null,
    auto_lru_eviction?: boolean | null,
    auto_suspend_on_power_event?: boolean | null,
    critical_battery_pct?: number | null,
    controller_quick_suspend?: boolean | null,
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
  [sock_path: string, codec?: string, force_evict_lru?: boolean],
  RemoteOperationResult
>("suspend_remote_session");

export const quickSuspendActive = callable<
  [force_evict_lru?: boolean],
  RemoteOperationResult
>("quick_suspend_active");

export const suspendAllRunning = callable<
  [],
  { ok: boolean; suspended_games: string[]; failed_games: Array<{ title: string; error: string }>; message: string }
>("suspend_all_running");

export const getPowerHookStatus = callable<[], PowerHookStatusInfo>("get_power_hook_status");

export const installPowerHooks = callable<[enable?: boolean], PowerHookStatusInfo>(
  "install_power_hooks"
);

export const resumeRemoteSession = callable<[sock_path: string], RemoteOperationResult>(
  "resume_remote_session"
);

export const coldResumeSlot = callable<[slot_id: string], RemoteOperationResult>(
  "cold_resume_slot"
);

export const switchAndResumeSession = callable<
  [sock_path: string, auto_suspend_running?: boolean],
  RemoteOperationResult
>("switch_and_resume_session");

export const discardRemoteSession = callable<[sock_path: string], RemoteOperationResult>(
  "discard_remote_session"
);

export const listLogs = callable<[], LogListResponse>("list_logs");

export const readLog = callable<
  [filename?: string, max_lines?: number, only_errors?: boolean],
  LogTailResponse
>("read_log");

export const clearLogs = callable<[], ClearLogsResult>("clear_logs");

export const exportDiagnosticReport = callable<[], DiagnosticReportExport>(
  "export_diagnostic_report"
);

export const copyTextToClipboard = callable<[text: string], ClipboardResult>(
  "copy_text_to_clipboard"
);

export const suspendGame = callable<
  [pid: number, app_id: string, title: string, game_dir?: string, socket_path?: string],
  OperationResult
>("suspend_game");

export const resumeSlot = callable<[slot_id: string], OperationResult>("resume_slot");

export const getInstalledGames = callable<
  [force_rescan?: boolean, live_launch_options?: Record<string, string> | null],
  InstalledGamesResponse
>("get_installed_games");

export const prepareEnableGame = callable<
  [app_id: string, current_launch_options?: string, title?: string],
  PrepareEnableGameResult
>("prepare_enable_game");

export const prepareDisableGame = callable<
  [app_id: string, current_launch_options?: string, title?: string],
  PrepareDisableGameResult
>("prepare_disable_game");

export const rollbackLaunchRecord = callable<
  [app_id: string, previous_record?: ManagedLaunchRecord | null],
  boolean
>("rollback_launch_record");

export const getLaunchOptionsLedger = callable<[], LaunchOptionsLedgerResponse>(
  "get_launch_options_ledger"
);

export const repairCriuHelperAuth = callable<
  [],
  {
    ok: boolean;
    updated?: boolean;
    path?: string;
    helper_path?: string;
    criu_helper_authorized?: boolean;
    criu_helper_error?: string;
    error?: string;
  }
>("repair_criu_helper_auth");
