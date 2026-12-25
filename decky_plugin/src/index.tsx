/**
 * SleepyMachine (SteamOS Quick Resume) — Decky Loader Quick Access Menu (QAM) Plugin UI.
 *
 * Features:
 *  - Gaming Mode UI integration: relabels Steam's "Play" button to "Resume" on suspended games,
 *    shows a header pill with suspend timestamp + NVMe size, and overlays `🌙 Suspended` badges
 *    on Library / Home game tiles.
 *  - Live Suspend / Resume progress bar with plain-English stage labels, elapsed time, ETA
 *    countdown, and compression throughput (MB/s) so large games never look frozen or crashed.
 *  - Pre-flight safety checkpoints: thermal/fan-control health monitor, RAM headroom check,
 *    same-AppID / Proton wineserver conflict guard, Anti-Cheat Guardrail, and 1-click orphan cleanup.
 *  - Internal NVMe storage guidance, MicroSD awareness, dynamic NVMe quota slider, codec choice,
 *    disk speed check, and Developer Options telemetry.
 */

import { definePlugin, toaster } from "@decky/api";
import {
  ButtonItem,
  DropdownItem,
  PanelSection,
  PanelSectionRow,
  SliderField,
  ToggleField,
  staticClasses,
} from "@decky/ui";
import { FC, useCallback, useEffect, useState } from "react";
import {
  FaBolt,
  FaChevronDown,
  FaChevronRight,
  FaExclamationTriangle,
  FaFileAlt,
  FaGamepad,
  FaHdd,
  FaMoon,
  FaPause,
  FaPlay,
  FaShieldAlt,
  FaTrash,
  FaWrench,
} from "react-icons/fa";

import { GameManagerView } from "./GameManagerView";
import { LogViewerView } from "./LogViewerView";

import {
  checkResumePreflight,
  cleanupOrphanedSnapshots,
  coldResumeSlot,
  discardRemoteSession,
  discardSlot,
  getDashboard,
  getDiagnostics,
  getInstalledGames,
  installPowerHooks,
  prepareDisableGame,
  prepareEnableGame,
  repairCriuHelperAuth,
  resumeRemoteSession,
  resumeSlot,
  rollbackLaunchRecord,
  runDiskBenchmark,
  setConfig,
  suspendAllRunning,
  suspendGame,
  suspendRemoteSession,
  switchAndResumeSession,
} from "./api";
import {
  applyAndVerifySteamLaunchOptions,
  getSteamAppLaunchOptions,
  getSteamAppsLaunchOptionsBatch,
} from "./steamLaunchOptions";
import { installSteamPatches, suspendedStore, uninstallSteamPatches } from "./steamPatches";
import {
  ActiveColdResumeInfo,
  DashboardState,
  DiagnosticsInfo,
  DiskBenchmarkResult,
  EvictableSlotInfo,
  InstalledSteamGame,
  OperationProgress,
  RemoteOperationResult,
  RemoteSessionInfo,
  RunningHookedGame,
  SnapshotSlot,
  StageTimingsMs,
  buildRestoreToast,
  buildSuspendToast,
  bytesToGiB,
  estimateRestoreDuration,
  formatBytes,
  formatMs,
  formatSuspendedTimestamp,
  giBToBytes,
} from "./types";

const CODEC_OPTIONS = [
  { data: "zstd-fast", label: "Zstd-Fast (Recommended — ~3.8 GB/s, 2.5-4.5x smaller)" },
  { data: "zstd-1", label: "Zstd-1 (Balanced — max space savings)" },
  { data: "lz4", label: "LZ4 (Minimal CPU)" },
  { data: "none", label: "Uncompressed Raw (Instant 0ms — largest)" },
];

const TimingRow: FC<{ label: string; value: string; highlight?: boolean }> = ({
  label,
  value,
  highlight,
}) => (
  <div
    style={{
      display: "flex",
      justifyContent: "space-between",
      fontSize: "11px",
      padding: "1px 0",
      color: highlight ? "#67c1f5" : "#b8bcbf",
      fontWeight: highlight ? 600 : 400,
    }}
  >
    <span>{label}</span>
    <span>{value}</span>
  </div>
);

const ProgressBar: FC<{ ratio: number; color?: string }> = ({ ratio, color = "#1a9fff" }) => {
  const pct = Math.max(0, Math.min(100, ratio * 100));
  return (
    <div
      style={{
        width: "100%",
        height: "6px",
        borderRadius: "3px",
        background: "rgba(255, 255, 255, 0.12)",
        overflow: "hidden",
        marginTop: "4px",
      }}
    >
      <div
        style={{
          width: `${pct}%`,
          height: "100%",
          background: color,
          transition: "width 0.25s ease",
        }}
      />
    </div>
  );
};

const StageTimingsCard: FC<{ timings: StageTimingsMs; title?: string }> = ({ timings, title }) => (
  <div
    style={{
      background: "rgba(255, 255, 255, 0.05)",
      borderRadius: "6px",
      padding: "6px 8px",
      marginTop: "6px",
      border: "1px solid rgba(103, 193, 245, 0.25)",
    }}
  >
    {title && (
      <div style={{ fontSize: "11px", fontWeight: 600, color: "#67c1f5", marginBottom: "4px" }}>
        {title}
      </div>
    )}
    {timings.total_suspend_ms > 0 && (
      <>
        <TimingRow label="GPU State Save (FREEZE)" value={formatMs(timings.freeze_ms)} />
        <TimingRow label="Memory Dump (CRIU)" value={formatMs(timings.criu_dump_ms)} />
        <TimingRow label="NVMe Compression" value={formatMs(timings.compress_ms)} />
        <TimingRow label="Total Suspend" value={formatMs(timings.total_suspend_ms)} highlight />
      </>
    )}
    {timings.total_resume_ms > 0 && (
      <div style={{ marginTop: timings.total_suspend_ms > 0 ? "4px" : "0px" }}>
        <TimingRow label="NVMe Decompress" value={formatMs(timings.decompress_ms)} />
        <TimingRow label="Memory Restore + Clock Sync" value={formatMs(timings.criu_restore_ms)} />
        <TimingRow label="GPU State Restore (THAW)" value={formatMs(timings.thaw_ms)} />
        <TimingRow
          label="Total Resume"
          value={formatMs(timings.total_resume_ms)}
          highlight
        />
      </div>
    )}
  </div>
);

const LiveProgressCard: FC<{ title: string; progress: OperationProgress }> = ({ title, progress }) => {
  const isSuspend = progress.operation !== "resume";
  const pct = Math.max(1, Math.min(99, progress.progress_pct || 2));
  const speed = progress.speed_mb_per_sec || progress.compression_mb_per_sec || 0;
  const speedText = speed >= 1 ? `${speed.toFixed(0)} MB/s` : "measuring…";
  const etaText =
    progress.eta_sec > 0.4 ? `~${Math.ceil(progress.eta_sec)}s left` : "finishing…";
  const codecTag =
    progress.compression_codec && progress.compression_codec !== "none"
      ? ` • ${progress.compression_codec}`
      : "";
  const accent = isSuspend ? "#f59e0b" : "#38bdf8";
  const bg = isSuspend ? "rgba(251, 191, 36, 0.14)" : "rgba(56, 189, 248, 0.14)";
  const border = isSuspend ? "rgba(251, 191, 36, 0.55)" : "rgba(56, 189, 248, 0.55)";
  const titleColor = isSuspend ? "#fde68a" : "#bae6fd";

  return (
    <div
      style={{
        width: "100%",
        padding: "8px 10px",
        borderRadius: "8px",
        background: bg,
        border: `1px solid ${border}`,
      }}
    >
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          fontSize: "12px",
          fontWeight: 700,
          color: titleColor,
        }}
      >
        <span>
          {isSuspend ? `⏳ Suspending ${title} to disk` : `⚡ Resuming ${title} from disk`}
        </span>
        <span style={{ fontVariantNumeric: "tabular-nums" }}>{pct}%</span>
      </div>
      <div style={{ fontSize: "11px", color: "#f3f4f6", marginTop: "3px" }}>
        Step {progress.stage_index || 1}/{progress.stage_total || 2}: {progress.stage_label}
      </div>
      <ProgressBar ratio={pct / 100} color={accent} />
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          fontSize: "10.5px",
          color: "#e5e7eb",
          marginTop: "5px",
          fontVariantNumeric: "tabular-nums",
        }}
      >
        <span>
          <strong>{speedText}</strong> • <strong>{etaText}</strong>
          {codecTag}
        </span>
        <span>{progress.elapsed_sec.toFixed(1)}s</span>
      </div>
    </div>
  );
};

const QuickResumeContent: FC = () => {
  const [view, setView] = useState<"overview" | "games" | "logs">("overview");
  const [dashboard, setDashboard] = useState<DashboardState | null>(null);
  const [diagnostics, setDiagnostics] = useState<DiagnosticsInfo | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [benchmarking, setBenchmarking] = useState<boolean>(false);
  const [lastErrorMsg, setLastErrorMsg] = useState<string>("");
  const [lastTimings, setLastTimings] = useState<{
    ok: boolean;
    timings?: StageTimingsMs | null;
  } | null>(null);
  const [quotaSliderGiB, setQuotaSliderGiB] = useState<number>(32);
  const [suspendedExpanded, setSuspendedExpanded] = useState<boolean>(false);
  const [recentExpanded, setRecentExpanded] = useState<boolean>(false);
  const [recentGames, setRecentGames] = useState<InstalledSteamGame[]>([]);
  const [recentLoading, setRecentLoading] = useState<boolean>(false);
  const [recentBusyAppId, setRecentBusyAppId] = useState<string | null>(null);
  const [settingsExpanded, setSettingsExpanded] = useState<boolean>(false);
  const [quotaFullPrompt, setQuotaFullPrompt] = useState<{
    sess: RemoteSessionInfo;
    message: string;
    evictable: EvictableSlotInfo[];
  } | null>(null);

  const refresh = useCallback(async (includeDiagnostics = false) => {
    try {
      const dash = await getDashboard();
      setDashboard(dash);
      suspendedStore.updateFromRemoteSessions(
        dash.remote_sessions,
        Boolean(dash.config.controller_quick_suspend),
        dash.slots?.slots,
        dash.active_cold_resumes
      );
      setQuotaSliderGiB(bytesToGiB(dash.config.quota_bytes));
      if (includeDiagnostics || dash.config.developer_options_enabled) {
        const diag = await getDiagnostics();
        setDiagnostics(diag);
      }
    } catch (err) {
      toaster.toast({
        title: "SleepyMachine",
        body: `Failed to query daemon: ${String(err)}`,
      });
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh(false);
  }, [refresh]);

  // Fast 400ms poll whenever a Suspend/Resume, cold-boot restore, or background compression is active!
  const activeColdResumes: ActiveColdResumeInfo[] = dashboard?.active_cold_resumes ?? [];
  const activeProgressSessions = (dashboard?.remote_sessions ?? []).filter(
    (s) => s.state === "SUSPENDING" || s.state === "RESUMING" || Boolean(s.op_progress?.active)
  );
  const hasBgCompressing = (dashboard?.remote_sessions ?? []).some((s) => Boolean(s.bg_compressing));
  const needsFastPoll =
    Boolean(busyAction) ||
    activeProgressSessions.length > 0 ||
    activeColdResumes.length > 0 ||
    hasBgCompressing;

  useEffect(() => {
    const ms = needsFastPoll ? 400 : 4000;
    const id = window.setInterval(() => {
      void refresh(false);
    }, ms);
    return () => window.clearInterval(id);
  }, [needsFastPoll, refresh]);

  const handleSuspendRemote = async (sess: RemoteSessionInfo, forceEvictLru = false) => {
    setBusyAction(`suspend:${sess.sock_path}`);
    setQuotaFullPrompt(null);
    const liveVramBytes = Math.max(
      sess.slot_vram_evicted_bytes || 0,
      dashboard?.memory?.total_vram_used_bytes || 0
    );
    const suspendToast = buildSuspendToast(sess.title, liveVramBytes);
    toaster.toast({
      title: suspendToast.title,
      body: suspendToast.body,
      duration: suspendToast.duration,
    });
    // Kick an immediate early refresh so live progress card appears within ~250ms
    window.setTimeout(() => void refresh(false), 250);
    try {
      const codec = dashboard?.config.compression ?? "zstd-fast";
      const res: RemoteOperationResult = await suspendRemoteSession(
        sess.sock_path,
        codec,
        forceEvictLru
      );
      if (res.quota_full) {
        setQuotaFullPrompt({
          sess,
          message: res.message,
          evictable: res.evictable_games ?? [],
        });
        toaster.toast({
          title: "Snapshot Quota Full",
          body: res.message,
        });
        return;
      }
      setLastTimings({ ok: res.ok, timings: res.timings });
      if (!res.ok) {
        setLastErrorMsg(res.error_detail || res.message || "Suspend failed");
      } else {
        setLastErrorMsg("");
      }
      const mbps =
        res.raw_bytes && res.timings?.compress_ms
          ? ` • ${Math.round(res.raw_bytes / 1048576 / (res.timings.compress_ms / 1000))} MB/s`
          : "";
      const evictedNote = res.evicted_games?.length
        ? ` (auto-discarded oldest: ${res.evicted_games.join(", ")})`
        : "";
      toaster.toast({
        title: res.ok ? "🌙 Suspended to Disk" : "Suspend Failed (See Logs)",
        body: res.ok
          ? `${sess.title} saved (${formatBytes(res.compressed_bytes ?? 0)}${mbps})${evictedNote}. Safe to launch or sleep another game!`
          : res.message,
      });
    } catch (err) {
      setLastErrorMsg(String(err));
      toaster.toast({ title: "Suspend Error", body: String(err) });
    } finally {
      setBusyAction(null);
      await refresh(Boolean(dashboard?.config.developer_options_enabled));
    }
  };

  const handleResumeRemote = async (sess: RemoteSessionInfo, forceSwitch = false) => {
    setBusyAction(`resume:${sess.sock_path}`);
    try {
      // Pre-flight safety checkpoint (same-AppID conflict, other running games, RAM headroom, fan health)
      const pre = await checkResumePreflight(
        sess.app_id,
        sess.slot_raw_bytes || 0,
        sess.sock_path
      );
      if (!pre.allowed) {
        setLastErrorMsg(pre.reasons[0] || "Pre-flight safety check failed.");
        toaster.toast({
          title: "Resume Blocked (Safety Check)",
          body: pre.reasons[0] || "Pre-flight safety check failed.",
        });
        return;
      }

      const est = estimateRestoreDuration({
        vramBytes: sess.slot_vram_evicted_bytes,
        rawBytes: sess.slot_raw_bytes,
        compressedBytes: sess.slot_compressed_bytes,
        compression: dashboard?.config?.compression || "zstd-fast",
        timings: sess.last_suspend?.timings ?? sess.last_resume?.timings ?? null,
        isColdBoot: false,
      });
      const opKey = `warm:${sess.app_id}`;
      const otherManaged = pre.other_managed_running ?? [];
      if (otherManaged.length > 0 && (pre.will_auto_suspend || forceSwitch)) {
        const activeNames = otherManaged.map((g) => g.title).join(", ");
        const extraNote = est.is_heavy
          ? ` (${formatBytes(est.vram_bytes || est.raw_bytes)} — may take ~${est.min_sec + 4}–${est.max_sec + 8}s, please wait)`
          : "…";
        suspendedStore.markRestoreToastShown(opKey, {
          title: sess.title,
          appId: String(sess.app_id),
          isHeavy: est.is_heavy,
          vramBytes: est.vram_bytes,
        });
        toaster.toast({
          title: "🔄 Quick Switching Games",
          body: `Suspending ${activeNames} to disk, then resuming ${sess.title}${extraNote}`,
          duration: est.is_heavy ? 9500 : 5000,
        });
        window.setTimeout(() => void refresh(false), 250);
        const res: RemoteOperationResult = await switchAndResumeSession(sess.sock_path, true);
        suspendedStore.clearRestoreToast(opKey);
        setLastTimings({ ok: res.ok, timings: res.timings });
        if (!res.ok) {
          setLastErrorMsg(res.error_detail || res.message || "Quick Switch failed");
        } else {
          setLastErrorMsg("");
        }
        toaster.toast({
          title: res.ok ? "⚡ Game Resumed" : "Quick Switch Failed (See Logs)",
          body: res.ok && res.auto_suspended_games?.length
            ? `Slept ${res.auto_suspended_games.join(", ")} & resumed ${sess.title}!`
            : res.message,
        });
        return;
      }

      if (pre.needs_switch_confirm && otherManaged.length > 0) {
        toaster.toast({
          title: "Another Game Is Running",
          body: pre.reasons[0] || `Close or sleep ${otherManaged[0].title} before resuming ${sess.title}.`,
        });
        return;
      }

      const rToast = buildRestoreToast(sess.title, est);
      suspendedStore.markRestoreToastShown(opKey, {
        title: sess.title,
        appId: String(sess.app_id),
        isHeavy: est.is_heavy,
        vramBytes: est.vram_bytes,
      });
      toaster.toast({
        title: rToast.title,
        body: rToast.body,
        duration: rToast.duration,
      });
      window.setTimeout(() => void refresh(false), 250);
      const res: RemoteOperationResult = await resumeRemoteSession(sess.sock_path);
      suspendedStore.clearRestoreToast(opKey);
      setLastTimings({ ok: res.ok, timings: res.timings });
      if (!res.ok) {
        setLastErrorMsg(res.error_detail || res.message || "Resume failed");
      } else {
        setLastErrorMsg("");
      }
      const flushHint =
        res.ok && est.vram_bytes >= 2.5 * 1024 * 1024 * 1024
          ? " — finishing GPU VRAM flush, controls ready in a moment."
          : "";
      toaster.toast({
        title: res.ok ? "⚡ Game Resumed" : "Resume Failed (See Logs)",
        body: res.ok ? `${res.message}${flushHint}` : res.message,
      });
    } catch (err) {
      setLastErrorMsg(String(err));
      toaster.toast({ title: "Resume Error", body: String(err) });
    } finally {
      setBusyAction(null);
      await refresh(Boolean(dashboard?.config.developer_options_enabled));
    }
  };

  const handleDiscardRemote = async (sess: RemoteSessionInfo) => {
    setBusyAction(`discard:${sess.sock_path}`);
    try {
      const res = await discardRemoteSession(sess.sock_path);
      toaster.toast({
        title: res.ok ? "Suspended State Discarded" : "Discard Failed",
        body: res.message,
      });
    } catch (err) {
      toaster.toast({ title: "Discard Error", body: String(err) });
    } finally {
      setBusyAction(null);
      await refresh(false);
    }
  };

  const handleCleanupOrphans = async () => {
    setBusyAction("cleanup-orphans");
    try {
      const rep = await cleanupOrphanedSnapshots();
      toaster.toast({
        title: "Storage Reclaimed",
        body: `Removed ${rep.orphaned_slot_ids.length} stale snapshot(s) (${formatBytes(rep.total_reclaimable_bytes)} freed).`,
      });
    } catch (err) {
      toaster.toast({ title: "Cleanup Error", body: String(err) });
    } finally {
      setBusyAction(null);
      await refresh(false);
    }
  };

  const handleSuspendLegacy = async (game: RunningHookedGame) => {
    setBusyAction(`suspend:${game.pid}`);
    try {
      const res = await suspendGame(
        game.pid,
        game.app_id,
        game.title,
        game.game_dir,
        game.socket_path
      );
      setLastTimings({ ok: res.ok, timings: res.timings });
      toaster.toast({
        title: res.ok ? "🌙 Game Suspended" : "Suspend Blocked",
        body: res.message,
      });
    } catch (err) {
      toaster.toast({ title: "Suspend Error", body: String(err) });
    } finally {
      setBusyAction(null);
      await refresh(Boolean(dashboard?.config.developer_options_enabled));
    }
  };

  const handleResumeLegacy = async (slot: SnapshotSlot) => {
    setBusyAction(`resume:${slot.slot_id}`);
    try {
      if (slot.cold_boot_recoverable) {
        const est =
          slot.restore_estimate ??
          estimateRestoreDuration({
            vramBytes: slot.vram_evicted_bytes,
            rawBytes: slot.raw_bytes,
            compressedBytes: slot.size_bytes,
            compression: slot.compression,
            timings: slot.timings,
            isColdBoot: true,
          });
        const opKey = `cold:${slot.slot_id}`;
        const rToast = buildRestoreToast(slot.title, est);
        suspendedStore.markRestoreToastShown(opKey, {
          title: slot.title,
          appId: String(slot.app_id),
          isHeavy: est.is_heavy,
          vramBytes: est.vram_bytes,
        });
        toaster.toast({
          title: rToast.title,
          body: rToast.body,
          duration: rToast.duration,
        });
        window.setTimeout(() => void refresh(false), 300);
        const res = await coldResumeSlot(slot.slot_id);
        suspendedStore.clearRestoreToast(opKey);
        setLastTimings({ ok: res.ok, timings: res.timings });
        if (!res.ok) {
          setLastErrorMsg(res.error_detail || res.message || "Cold-boot resume failed");
        } else {
          setLastErrorMsg("");
        }
        const flushHint =
          res.ok && est.vram_bytes >= 2.5 * 1024 * 1024 * 1024
            ? " — finishing GPU VRAM flush, controls ready in a moment."
            : "";
        toaster.toast({
          title: res.ok ? "⚡ Game Resumed" : "Resume Failed (See Logs)",
          body: res.ok ? `${res.message}${flushHint}` : res.message,
        });
        return;
      }
      const res = await resumeSlot(slot.slot_id);
      setLastTimings({ ok: res.ok, timings: res.timings });
      toaster.toast({
        title: res.ok ? "⚡ Game Resumed" : "Resume Failed",
        body: res.message,
      });
    } catch (err) {
      setLastErrorMsg(String(err));
      toaster.toast({ title: "Resume Error", body: String(err) });
    } finally {
      setBusyAction(null);
      await refresh(Boolean(dashboard?.config.developer_options_enabled));
    }
  };

  const handleDiscardLegacy = async (slot: SnapshotSlot) => {
    setBusyAction(`discard:${slot.slot_id}`);
    try {
      const ok = await discardSlot(slot.slot_id);
      toaster.toast({
        title: ok ? "Snapshot Discarded" : "Discard Failed",
        body: ok
          ? `Removed ${slot.title} (${formatBytes(slot.size_bytes)} freed)`
          : slot.slot_id,
      });
    } finally {
      setBusyAction(null);
      await refresh(false);
    }
  };

  const handleQuotaCommit = async (gib: number) => {
    setQuotaSliderGiB(gib);
    try {
      await setConfig(giBToBytes(gib), null, null, null, null, null, null);
      await refresh(false);
    } catch (err) {
      toaster.toast({ title: "Quota Update Failed", body: String(err) });
    }
  };

  const handleCodecChange = async (codec: string) => {
    try {
      await setConfig(null, codec, null, null, null, null, null);
      await refresh(false);
    } catch (err) {
      toaster.toast({ title: "Compression Update Failed", body: String(err) });
    }
  };

  const handleBgCompressToggle = async (enabled: boolean) => {
    try {
      await setConfig(null, null, null, enabled, null, null, null);
      await refresh(false);
    } catch (err) {
      toaster.toast({ title: "Setting Update Failed", body: String(err) });
    }
  };

  const handleAutoSwitchToggle = async (enabled: boolean) => {
    try {
      await setConfig(null, null, null, null, enabled, null, null);
      await refresh(false);
    } catch (err) {
      toaster.toast({ title: "Setting Update Failed", body: String(err) });
    }
  };

  const handleAutoLruToggle = async (enabled: boolean) => {
    try {
      await setConfig(null, null, null, null, null, null, null, enabled, null, null, null);
      setQuotaFullPrompt(null);
      await refresh(false);
    } catch (err) {
      toaster.toast({ title: "Setting Update Failed", body: String(err) });
    }
  };

  const handlePowerAutoSuspendToggle = async (enabled: boolean) => {
    try {
      const hookRes = await installPowerHooks(enabled);
      await setConfig(null, null, null, null, null, null, null, null, enabled, null, null);
      toaster.toast({
        title: enabled ? "Power Auto-Suspend Enabled" : "Power Auto-Suspend Disabled",
        body: enabled
          ? hookRes.installed
            ? "Running games will auto-suspend before shutdown, reboot, or critical battery."
            : "Enabled in config (run scripts/install_power_hooks.sh if user systemd units need manual activation)."
          : "Power-event auto-suspend hooks disabled.",
      });
      await refresh(false);
    } catch (err) {
      toaster.toast({ title: "Power Hook Error", body: String(err) });
    }
  };

  const handleControllerChordToggle = async (enabled: boolean) => {
    try {
      await setConfig(null, null, null, null, null, null, null, null, null, null, enabled);
      toaster.toast({
        title: enabled ? "Controller Quick-Suspend Enabled" : "Controller Quick-Suspend Disabled",
        body: enabled
          ? "Hold L1 + R1 + View (Select) for 0.4s in-game to suspend immediately."
          : "Controller quick-suspend chord disabled.",
      });
      await refresh(false);
    } catch (err) {
      toaster.toast({ title: "Setting Update Failed", body: String(err) });
    }
  };

  const handleVerboseLogToggle = async (enabled: boolean) => {
    try {
      await setConfig(null, null, null, null, null, enabled, null);
      await refresh(false);
    } catch (err) {
      toaster.toast({ title: "Setting Update Failed", body: String(err) });
    }
  };

  const handleLiveLogToggle = async (enabled: boolean) => {
    try {
      await setConfig(null, null, null, null, null, null, enabled);
      toaster.toast({
        title: enabled ? "Live Logging Enabled" : "Live Logging Disabled",
        body: enabled
          ? "Live FPS, Vulkan sync/wait telemetry & freeze/hang capture active for running & newly launched games."
          : "Live telemetry paused.",
      });
      await refresh(false);
    } catch (err) {
      toaster.toast({ title: "Live Logging Update Failed", body: String(err) });
    }
  };

  const handleDevToggle = async (enabled: boolean) => {
    try {
      await setConfig(null, null, enabled, null, null, null, null);
      await refresh(enabled);
    } catch (err) {
      toaster.toast({ title: "Developer Options Error", body: String(err) });
    }
  };

  const handleDiskBenchmark = async () => {
    setBenchmarking(true);
    try {
      const bench: DiskBenchmarkResult = await runDiskBenchmark(64);
      toaster.toast({
        title: "Storage Speed Check",
        body: `Write ${bench.write_mb_per_sec.toFixed(0)} MB/s | Read ${bench.read_mb_per_sec.toFixed(0)} MB/s`,
      });
      await refresh(false);
    } catch (err) {
      toaster.toast({ title: "Benchmark Failed", body: String(err) });
    } finally {
      setBenchmarking(false);
    }
  };

  const loadRecentGames = useCallback(async () => {
    setRecentLoading(true);
    try {
      const initial = await getInstalledGames(false, null);
      const supported = initial.games
        .filter((g) => g.supported)
        .sort((a, b) => (b.last_played || 0) - (a.last_played || 0))
        .slice(0, 5);
      setRecentGames(supported);
      if (supported.length > 0) {
        const liveMap = await getSteamAppsLaunchOptionsBatch(supported.map((g) => g.app_id));
        if (Object.keys(liveMap).length > 0) {
          const synced = await getInstalledGames(false, liveMap);
          const syncedTop = synced.games
            .filter((g) => g.supported)
            .sort((a, b) => (b.last_played || 0) - (a.last_played || 0))
            .slice(0, 5);
          setRecentGames(syncedTop);
        }
      }
    } catch {
      // Non-fatal; user can still open full Supported Games view
    } finally {
      setRecentLoading(false);
    }
  }, []);

  const handleToggleRecentExpand = () => {
    setRecentExpanded((prev) => {
      const next = !prev;
      if (next && recentGames.length === 0) {
        void loadRecentGames();
      }
      return next;
    });
  };

  const handleQuickToggleRecentGame = async (game: InstalledSteamGame, nextEnabled: boolean) => {
    if (recentBusyAppId) return;
    setRecentBusyAppId(game.app_id);
    try {
      const liveOpts = (await getSteamAppLaunchOptions(game.app_id)) ?? game.current_launch_options ?? "";
      let targetOpts = "";
      let previousRecord = null;
      if (nextEnabled) {
        const prep = await prepareEnableGame(game.app_id, liveOpts, game.title);
        if (!prep.ok) {
          toaster.toast({
            title: "Enable Blocked",
            body: prep.message,
          });
          return;
        }
        targetOpts = prep.after_launch_options ?? "";
        previousRecord = prep.previous_record ?? null;
      } else {
        const prep = await prepareDisableGame(game.app_id, liveOpts, game.title);
        if (!prep.ok) {
          toaster.toast({
            title: "Disable Failed",
            body: prep.message,
          });
          return;
        }
        targetOpts = prep.restored_launch_options ?? prep.after_launch_options ?? "";
        previousRecord = prep.previous_record ?? null;
      }
      const applied = await applyAndVerifySteamLaunchOptions(game.app_id, targetOpts);
      if (!applied.ok) {
        await rollbackLaunchRecord(game.app_id, previousRecord);
        toaster.toast({
          title: "Steam Launch Options Sync Failed",
          body: applied.error || "Could not update Steam launch options — rolled back safely.",
        });
        return;
      }
      toaster.toast({
        title: nextEnabled ? "SleepyMachine Enabled" : "SleepyMachine Disabled",
        body: nextEnabled
          ? `${game.title} will auto-launch with Quick Resume next time you play.`
          : `${game.title} restored to normal Steam launch.`,
        duration: 3500,
      });
      await Promise.all([loadRecentGames(), refresh(false)]);
    } catch (err) {
      toaster.toast({ title: "Quick Toggle Error", body: String(err) });
    } finally {
      setRecentBusyAppId(null);
    }
  };

  const handleSuspendAllRunning = async () => {
    setBusyAction("suspend-all");
    toaster.toast({
      title: "🌙 Suspending All Running Games",
      body: "Saving all active SleepyMachine games to disk…",
    });
    try {
      const res = await suspendAllRunning();
      toaster.toast({
        title: res.ok ? "🌙 All Games Suspended" : "Suspend All Notice",
        body: res.message,
      });
    } catch (err) {
      toaster.toast({ title: "Suspend All Error", body: String(err) });
    } finally {
      setBusyAction(null);
      await refresh(false);
    }
  };

  if (view === "games") {
    return (
      <GameManagerView
        onBack={() => {
          setView("overview");
          void refresh(false);
        }}
      />
    );
  }

  if (view === "logs") {
    return (
      <LogViewerView
        onBack={() => {
          setView("overview");
          void refresh(false);
        }}
      />
    );
  }

  if (loading || !dashboard) {
    return (
      <PanelSection title="SleepyMachine">
        <PanelSectionRow>
          <div style={{ fontSize: "12px", color: "#b8bcbf" }}>
            Loading Quick Resume state…
          </div>
        </PanelSectionRow>
      </PanelSection>
    );
  }

  const { storage, memory, config, slots, running_games, health } = dashboard;
  const remoteSessions = dashboard.remote_sessions ?? [];
  const runningSessions = remoteSessions.filter((s) => s.state === "RUNNING" || s.state === "SUSPENDING");
  const suspendedSessions = remoteSessions.filter((s) => s.state === "SUSPENDED" || s.state === "RESUMING");
  const unmanagedRunning = dashboard.unmanaged_running_games ?? [];
  const enabledAppIdSet = new Set(dashboard.managed_games_summary?.enabled_app_ids ?? []);
  const criuHelperAuthorized = dashboard.managed_games_summary?.criu_helper_authorized !== false;
  const criuHelperError = dashboard.managed_games_summary?.criu_helper_error ?? "";
  const autoSwitchEnabled = config.auto_suspend_on_switch !== false;
  const autoLruEnabled = config.auto_lru_eviction !== false;
  const powerAutoSuspendEnabled = config.auto_suspend_on_power_event !== false;
  const controllerChordEnabled = config.controller_quick_suspend === true;
  const bgCompressEnabled = config.background_compression !== false;
  const verboseLogEnabled = config.verbose_logging === true;
  const liveLogEnabled = config.live_logging === true;

  // Deduplicate legacy running_games / slots already represented by a live remote_session
  const remoteIpcSet = new Set(remoteSessions.map((s) => s.ipc_socket));
  const remoteSlotSet = new Set(
    remoteSessions.map((s) => s.suspended_slot_id).filter(Boolean) as string[]
  );
  const standaloneRunning = running_games.filter((g) => !remoteIpcSet.has(g.socket_path));
  const standaloneSlots = slots.slots.filter((sl) => !remoteSlotSet.has(sl.slot_id));
  const totalSuspendedCount = suspendedSessions.length + standaloneSlots.length;
  const totalSuspendedBytes =
    suspendedSessions.reduce((acc, s) => acc + (s.slot_compressed_bytes || 0), 0) +
    standaloneSlots.reduce((acc, sl) => acc + (sl.size_bytes || 0), 0);

  const minGiB = Math.max(4, bytesToGiB(storage.min_quota_bytes));
  const maxGiB = Math.max(minGiB, bytesToGiB(storage.max_quota_bytes));
  const clampedSliderGiB = Math.min(maxGiB, Math.max(minGiB, quotaSliderGiB));
  const quotaUsageRatio =
    slots.max_quota_bytes > 0 ? slots.total_usage_bytes / slots.max_quota_bytes : 0;
  const vramRatio =
    memory.total_vram_capacity_bytes > 0
      ? memory.total_vram_used_bytes / memory.total_vram_capacity_bytes
      : 0;
  const devEnabled = config.developer_options_enabled;
  const bench = config.last_benchmark;

  return (
    <>
      {/* 00. Compact Live Status Strip (NVMe / Sleeping / Thermal health at a glance) */}
      <PanelSection>
        <PanelSectionRow>
          <div
            style={{
              width: "100%",
              display: "grid",
              gridTemplateColumns: "1fr 1fr 1fr",
              gap: "6px",
              fontSize: "10.5px",
            }}
          >
            <div
              style={{
                padding: "6px 7px",
                borderRadius: "6px",
                background: "rgba(255, 255, 255, 0.05)",
                border: "1px solid rgba(255, 255, 255, 0.09)",
                textAlign: "center",
              }}
            >
              <div style={{ color: "#8f98a0", fontSize: "9.5px" }}>NVMe Pool</div>
              <div style={{ color: quotaUsageRatio > 0.85 ? "#fbbf24" : "#67c1f5", fontWeight: 700, marginTop: "1px" }}>
                {formatBytes(slots.total_usage_bytes)}
              </div>
            </div>
            <div
              onClick={() => totalSuspendedCount > 0 && setSuspendedExpanded((p) => !p)}
              style={{
                padding: "6px 7px",
                borderRadius: "6px",
                background: totalSuspendedCount > 0 ? "rgba(103, 193, 245, 0.10)" : "rgba(255, 255, 255, 0.05)",
                border: totalSuspendedCount > 0 ? "1px solid rgba(103, 193, 245, 0.30)" : "1px solid rgba(255, 255, 255, 0.09)",
                textAlign: "center",
                cursor: totalSuspendedCount > 0 ? "pointer" : "default",
              }}
            >
              <div style={{ color: "#8f98a0", fontSize: "9.5px" }}>Sleeping</div>
              <div style={{ color: totalSuspendedCount > 0 ? "#e0f2fe" : "#9ca3af", fontWeight: 700, marginTop: "1px" }}>
                {totalSuspendedCount} {totalSuspendedCount === 1 ? "game" : "games"}
              </div>
            </div>
            <div
              style={{
                padding: "6px 7px",
                borderRadius: "6px",
                background: "rgba(255, 255, 255, 0.05)",
                border: "1px solid rgba(255, 255, 255, 0.09)",
                textAlign: "center",
              }}
            >
              <div style={{ color: "#8f98a0", fontSize: "9.5px" }}>GPU / Fan</div>
              <div
                style={{
                  color:
                    health && !health.fan_control_healthy
                      ? "#fca5a5"
                      : health?.gpu_jxn_temp_c && health.gpu_jxn_temp_c >= 85
                        ? "#fbbf24"
                        : "#86efac",
                  fontWeight: 700,
                  marginTop: "1px",
                }}
              >
                {health?.gpu_jxn_temp_c != null ? `${health.gpu_jxn_temp_c.toFixed(0)}°C` : "OK"}
                {health?.fan_rpm != null ? ` • ${health.fan_rpm}` : ""}
              </div>
            </div>
          </div>
        </PanelSectionRow>
      </PanelSection>

      {/* 0. Live Suspend/Resume Progress Banner (visible at the very top while busy) */}
      {(activeProgressSessions.length > 0 || activeColdResumes.length > 0) && (
        <PanelSection title="In Progress">
          {activeColdResumes.map((cr) => (
            <PanelSectionRow key={`cold-prog-${cr.slot_id}`}>
              <LiveProgressCard
                title={cr.title}
                progress={{
                  active: true,
                  operation: "resume",
                  stage: cr.stage || "decompress",
                  stage_label: cr.stage_label || "Restoring from NVMe…",
                  stage_index: cr.stage_index || 1,
                  stage_total: cr.stage_total || 3,
                  started_at: cr.started_at_wall || 0,
                  est_total_sec: cr.est_max_sec || 15,
                  elapsed_sec: cr.elapsed_sec || 0,
                  eta_sec: cr.eta_sec || Math.max(1, (cr.est_max_sec || 15) - (cr.elapsed_sec || 0)),
                  progress_pct: cr.progress_pct || 5,
                  vram_bytes: cr.vram_bytes || 0,
                  raw_bytes: cr.raw_bytes || 0,
                  compressed_bytes: cr.compressed_bytes || 0,
                  speed_mb_per_sec: cr.speed_mb_per_sec || 0,
                  compression_mb_per_sec: cr.speed_mb_per_sec || 0,
                  compression_codec: cr.compression || "zstd-fast",
                }}
              />
            </PanelSectionRow>
          ))}
          {activeProgressSessions.map((s) => (
            <PanelSectionRow key={`prog-${s.session_id}`}>
              <LiveProgressCard
                title={s.title}
                progress={
                  s.op_progress ?? {
                    active: true,
                    operation: s.state === "RESUMING" ? "resume" : "suspend",
                    stage: s.state === "RESUMING" ? "decompress" : "gpu_freeze",
                    stage_label:
                      s.state === "RESUMING" ? "Restoring from disk…" : "Saving GPU VRAM…",
                    stage_index: 1,
                    stage_total: s.state === "RESUMING" ? 3 : 2,
                    started_at: 0,
                    est_total_sec: 10,
                    elapsed_sec: 0,
                    eta_sec: 10,
                    progress_pct: 5,
                    vram_bytes: 0,
                    raw_bytes: 0,
                    compressed_bytes: 0,
                    speed_mb_per_sec: 0,
                    compression_mb_per_sec: 0,
                  }
                }
              />
            </PanelSectionRow>
          ))}
        </PanelSection>
      )}

      {/* 0b. System Health & Thermal / Orphaned Snapshot Safeguards */}
      {health && (health.critical || health.orphaned_slots.length > 0) && (
        <PanelSection title="System Safeguards">
          {health.critical && (
            <PanelSectionRow>
              <div
                style={{
                  width: "100%",
                  padding: "8px 10px",
                  borderRadius: "6px",
                  background: "rgba(239, 68, 68, 0.16)",
                  border: "1px solid rgba(239, 68, 68, 0.55)",
                  fontSize: "11px",
                  color: "#fecaca",
                }}
              >
                <div style={{ fontWeight: 700, display: "flex", alignItems: "center", gap: "6px" }}>
                  <FaExclamationTriangle /> Hardware Safety Alert
                </div>
                <div style={{ marginTop: "4px" }}>
                  {health.warnings[0] || health.fan_control_detail}
                </div>
              </div>
            </PanelSectionRow>
          )}
          {health.orphaned_slots.length > 0 && (
            <>
              {(health.reboot_stale_count ?? 0) > 0 && (
                <PanelSectionRow>
                  <div
                    style={{
                      width: "100%",
                      padding: "7px 9px",
                      borderRadius: "6px",
                      background: "rgba(245, 158, 11, 0.14)",
                      border: "1px solid rgba(251, 191, 36, 0.45)",
                      fontSize: "11px",
                      color: "#fde68a",
                    }}
                  >
                    <div style={{ fontWeight: 700 }}>
                      Post-Reboot Snapshot Cleanup
                    </div>
                    <div style={{ marginTop: "3px", color: "#e5e7eb" }}>
                      {health.reboot_stale_count} snapshot(s) from a previous boot cannot be resumed
                      after a full reboot ({formatBytes(health.orphaned_reclaimable_bytes)} reclaimable).
                    </div>
                  </div>
                </PanelSectionRow>
              )}
              <PanelSectionRow>
                <ButtonItem
                  layout="below"
                  disabled={busyAction !== null}
                  onClick={() => void handleCleanupOrphans()}
                >
                  <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                    <FaTrash /> Clean {health.orphaned_slots.length} Stale Snapshot(s) (
                    {formatBytes(health.orphaned_reclaimable_bytes)})
                  </div>
                </ButtonItem>
              </PanelSectionRow>
            </>
          )}
        </PanelSection>
      )}

      {/* 0b2. Quota-Full Prompt (when Auto-LRU Eviction is off) */}
      {quotaFullPrompt && (
        <PanelSection title="Snapshot Quota Full">
          <PanelSectionRow>
            <div
              style={{
                width: "100%",
                padding: "8px 10px",
                borderRadius: "6px",
                background: "rgba(245, 158, 11, 0.16)",
                border: "1px solid rgba(251, 191, 36, 0.55)",
                fontSize: "11px",
                color: "#fde68a",
              }}
            >
              <div style={{ fontWeight: 700, display: "flex", alignItems: "center", gap: "6px" }}>
                <FaExclamationTriangle /> NVMe Quota Reached
              </div>
              <div style={{ marginTop: "4px", color: "#f3f4f6" }}>
                {quotaFullPrompt.message}
              </div>
              {quotaFullPrompt.evictable.length > 0 && (
                <div style={{ marginTop: "4px", fontSize: "10.5px", color: "#d1d5db" }}>
                  Oldest to discard:{" "}
                  {quotaFullPrompt.evictable
                    .map((e) => `${e.title} (${formatBytes(e.size_bytes)})`)
                    .join(", ")}
                </div>
              )}
            </div>
          </PanelSectionRow>
          <PanelSectionRow>
            <ButtonItem
              layout="below"
              disabled={busyAction !== null}
              onClick={() => void handleSuspendRemote(quotaFullPrompt.sess, true)}
            >
              <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                <FaTrash /> Discard Oldest &amp; Suspend {quotaFullPrompt.sess.title}
              </div>
            </ButtonItem>
          </PanelSectionRow>
          <PanelSectionRow>
            <ButtonItem layout="below" onClick={() => setQuotaFullPrompt(null)}>
              Cancel
            </ButtonItem>
          </PanelSectionRow>
        </PanelSection>
      )}

      {/* 0c. Last Error Banner with 1-Click Jump to Verbose Logs */}
      {lastErrorMsg && (
        <PanelSection title="Last Error">
          <PanelSectionRow>
            <div
              style={{
                width: "100%",
                padding: "7px 9px",
                borderRadius: "6px",
                background: "rgba(239, 68, 68, 0.16)",
                border: "1px solid rgba(239, 68, 68, 0.55)",
                fontSize: "10.5px",
                color: "#fecaca",
                wordBreak: "break-word",
              }}
            >
              <div style={{ fontWeight: 700, display: "flex", alignItems: "center", gap: "6px" }}>
                <FaExclamationTriangle /> Operation Error
              </div>
              <div style={{ marginTop: "3px", fontFamily: "monospace" }}>
                {lastErrorMsg.slice(0, 220)}
              </div>
            </div>
          </PanelSectionRow>
          <PanelSectionRow>
            <ButtonItem layout="below" onClick={() => setView("logs")}>
              <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                <FaFileAlt /> Inspect &amp; Copy Full Crash Logs
              </div>
            </ButtonItem>
          </PanelSectionRow>
        </PanelSection>
      )}

      {!criuHelperAuthorized && (
        <PanelSection title="CRIU Helper Authorization">
          <PanelSectionRow>
            <div
              style={{
                width: "100%",
                padding: "8px 10px",
                borderRadius: "6px",
                background: "rgba(239, 68, 68, 0.16)",
                border: "1px solid rgba(239, 68, 68, 0.55)",
                fontSize: "11px",
                color: "#fecaca",
              }}
            >
              <div style={{ fontWeight: 700, display: "flex", alignItems: "center", gap: "6px" }}>
                <FaExclamationTriangle color="#f87171" /> CRIU Helper Needs Passwordless Authorization
              </div>
              <div style={{ marginTop: "4px", color: "#fde68a" }}>
                Games will launch without Quick Resume until authorized
                {criuHelperError ? `: ${criuHelperError}` : "."}
              </div>
            </div>
          </PanelSectionRow>
          <PanelSectionRow>
            <ButtonItem
              layout="below"
              disabled={busyAction !== null}
              onClick={async () => {
                setBusyAction("repair_criu_auth");
                try {
                  const res = await repairCriuHelperAuth();
                  toaster.toast({
                    title: res.criu_helper_authorized ? "CRIU Helper Authorized" : "Authorization Failed",
                    body: res.criu_helper_authorized
                      ? "Updated sudoers rule for SleepyMachine CRIU helper. Relaunch your game to use Quick Resume."
                      : res.criu_helper_error || res.error || "Run sudo ./scripts/enable_dev_sudoers.sh",
                  });
                  await refresh(false);
                } catch (err) {
                  toaster.toast({ title: "Authorization Error", body: String(err) });
                } finally {
                  setBusyAction(null);
                }
              }}
            >
              <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                <FaWrench />{" "}
                {busyAction === "repair_criu_auth" ? "Authorizing…" : "Fix CRIU Helper Authorization"}
              </div>
            </ButtonItem>
          </PanelSectionRow>
        </PanelSection>
      )}

      {/* 1. Running Games Section (at the top so Suspend is immediately reachable) */}
      <PanelSection title="Running Games">
        {runningSessions.length === 0 &&
        standaloneRunning.length === 0 &&
        unmanagedRunning.length === 0 ? (
          <PanelSectionRow>
            <div style={{ fontSize: "12px", color: "#8f98a0" }}>
              No Quick Resume games currently running. Select supported games below to add
              SleepyMachine automatically — multiple games can sleep on NVMe simultaneously!
            </div>
          </PanelSectionRow>
        ) : (
          <>
            {unmanagedRunning.map((ug) => {
              const isConfiguredEnabled = enabledAppIdSet.has(String(ug.app_id));
              return (
                <div key={`unmanaged-${ug.app_id}`} style={{ width: "100%", marginBottom: "8px" }}>
                  <PanelSectionRow>
                    <div
                      style={{
                        width: "100%",
                        padding: "7px 9px",
                        borderRadius: "6px",
                        background: "rgba(245, 158, 11, 0.12)",
                        border: "1px solid rgba(251, 191, 36, 0.40)",
                        fontSize: "11px",
                      }}
                    >
                      <div
                        style={{
                          display: "flex",
                          justifyContent: "space-between",
                          alignItems: "center",
                          fontWeight: 700,
                          color: "#fde68a",
                        }}
                      >
                        <span>{ug.title}</span>
                        <span style={{ fontSize: "10px" }}>
                          {isConfiguredEnabled ? "LAUNCH FALLBACK" : "NOT ENABLED"}
                        </span>
                      </div>
                      <div style={{ color: "#e5e7eb", marginTop: "3px" }}>
                        {isConfiguredEnabled ? (
                          !criuHelperAuthorized ? (
                            <>
                              Enabled in Supported Games, but fell back to normal Steam launch
                              because the CRIU helper is not authorized. Tap{" "}
                              <strong>Fix CRIU Helper Authorization</strong> above &amp; relaunch.
                            </>
                          ) : (
                            <>
                              Enabled in Supported Games, but running outside SleepyMachine on this
                              launch (e.g. first-time Proton prefix setup or launch fallback). Exit
                              &amp; relaunch for Quick Resume, or inspect <strong>View Logs</strong>.
                            </>
                          )
                        ) : (
                          <>
                            Launched without SleepyMachine. Enable it in{" "}
                            <strong>Supported Games</strong> &amp; relaunch to sleep it alongside
                            other games (or close it before resuming a sleeping game).
                          </>
                        )}
                      </div>
                    </div>
                  </PanelSectionRow>
                  <PanelSectionRow>
                    <ButtonItem
                      layout="below"
                      onClick={() => setView(isConfiguredEnabled ? "logs" : "games")}
                    >
                      <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                        {isConfiguredEnabled ? (
                          <>
                            <FaFileAlt /> Inspect Launch Logs for {ug.title}
                          </>
                        ) : (
                          <>
                            <FaGamepad /> Enable Quick Resume for {ug.title}
                          </>
                        )}
                      </div>
                    </ButtonItem>
                  </PanelSectionRow>
                </div>
              );
            })}
            {runningSessions.map((sess) => {
              const isSuspendingNow =
                sess.state === "SUSPENDING" ||
                busyAction === `suspend:${sess.sock_path}` ||
                (Boolean(sess.op_progress?.active) && sess.op_progress?.operation === "suspend");
              const prog = sess.op_progress;
              return (
                <div key={sess.session_id} style={{ width: "100%", marginBottom: "8px" }}>
                  <PanelSectionRow>
                    <div style={{ width: "100%" }}>
                      <div
                        style={{
                          display: "flex",
                          justifyContent: "space-between",
                          alignItems: "center",
                        }}
                      >
                        <span style={{ fontSize: "13px", fontWeight: 600 }}>{sess.title}</span>
                        <span
                          style={{
                            fontSize: "10px",
                            color: isSuspendingNow ? "#fbbf24" : "#4ade80",
                            fontWeight: 600,
                          }}
                        >
                          {isSuspendingNow ? "SUSPENDING" : "READY"}
                        </span>
                      </div>
                      <div style={{ fontSize: "11px", color: "#8f98a0" }}>
                        AppID {sess.app_id} • PID {sess.pid}
                        {sess.game_on_microsd ? " • MicroSD (disk snapshots)" : " • Disk snapshots"}
                      </div>
                      {isSuspendingNow && (
                        <div style={{ marginTop: "6px" }}>
                          <LiveProgressCard
                            title={sess.title}
                            progress={
                              prog?.active
                                ? prog
                                : {
                                    active: true,
                                    operation: "suspend",
                                    stage: "gpu_freeze",
                                    stage_label: "Preparing GPU VRAM snapshot…",
                                    stage_index: 1,
                                    stage_total: bgCompressEnabled || config.compression === "none" ? 2 : 3,
                                    started_at: 0,
                                    est_total_sec: 10,
                                    elapsed_sec: 0,
                                    eta_sec: 10,
                                    progress_pct: 5,
                                    vram_bytes: 0,
                                    raw_bytes: 0,
                                    compressed_bytes: 0,
                                    speed_mb_per_sec: 0,
                                    compression_mb_per_sec: 0,
                                    compression_codec: config.compression,
                                  }
                            }
                          />
                        </div>
                      )}
                    </div>
                  </PanelSectionRow>
                  <PanelSectionRow>
                    <ButtonItem
                      layout="below"
                      disabled={busyAction !== null || isSuspendingNow}
                      onClick={() => void handleSuspendRemote(sess)}
                    >
                      <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                        <FaPause />{" "}
                        {isSuspendingNow
                          ? `Suspending to disk (${prog?.progress_pct || 5}%)…`
                          : "Suspend Game"}
                      </div>
                    </ButtonItem>
                  </PanelSectionRow>
                </div>
              );
            })}

            {standaloneRunning.map((game) => (
              <div key={game.socket_path} style={{ width: "100%", marginBottom: "8px" }}>
                <PanelSectionRow>
                  <div style={{ width: "100%" }}>
                    <div
                      style={{
                        display: "flex",
                        justifyContent: "space-between",
                        alignItems: "center",
                      }}
                    >
                      <span style={{ fontSize: "13px", fontWeight: 600 }}>{game.title}</span>
                      <span style={{ fontSize: "11px", color: "#8f98a0" }}>
                        {formatBytes(game.tracked_vram_bytes)} VRAM
                      </span>
                    </div>
                    {!game.anticheat_allowed && (
                      <div
                        style={{
                          fontSize: "11px",
                          color: "#ff6b6b",
                          display: "flex",
                          alignItems: "center",
                          gap: "4px",
                          marginTop: "3px",
                        }}
                      >
                        <FaShieldAlt /> Protected by Anti-Cheat Guardrail ({game.anticheat_reason})
                      </div>
                    )}
                    {game.game_on_microsd && (
                      <div style={{ fontSize: "11px", color: "#f6c343", marginTop: "3px" }}>
                        MicroSD install detected — snapshots still save to Internal NVMe. For best
                        compression &amp; load speeds, install on Internal NVMe.
                      </div>
                    )}
                  </div>
                </PanelSectionRow>
                <PanelSectionRow>
                  <ButtonItem
                    layout="below"
                    disabled={!game.anticheat_allowed || busyAction !== null}
                    onClick={() => void handleSuspendLegacy(game)}
                  >
                    <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                      <FaPause />{" "}
                      {busyAction === `suspend:${game.pid}`
                        ? "Suspending to disk…"
                        : "Suspend Game"}
                    </div>
                  </ButtonItem>
                </PanelSectionRow>
              </div>
            ))}
            {runningSessions.length > 1 && (
              <PanelSectionRow>
                <ButtonItem
                  layout="below"
                  disabled={busyAction !== null}
                  onClick={() => void handleSuspendAllRunning()}
                >
                  <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                    <FaMoon />{" "}
                    {busyAction === "suspend-all"
                      ? "Suspending All…"
                      : `Suspend All Running (${runningSessions.length})`}
                  </div>
                </ButtonItem>
              </PanelSectionRow>
            )}
          </>
        )}
      </PanelSection>

      {/* 2. Suspended Games (Collapsible Multi-Game Quick Resume Menu) */}
      <PanelSection title={`Suspended Games (${totalSuspendedCount})`}>
        {totalSuspendedCount === 0 ? (
          <PanelSectionRow>
            <div style={{ fontSize: "12px", color: "#8f98a0" }}>
              No games suspended on disk. Suspend an active game above to pause it at 0 B RAM and
              resume later right where you left off.
            </div>
          </PanelSectionRow>
        ) : (
          <>
            <PanelSectionRow>
              <ButtonItem
                layout="below"
                onClick={() => setSuspendedExpanded((prev) => !prev)}
              >
                <div
                  style={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    width: "100%",
                    gap: "8px",
                  }}
                >
                  <span style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                    {suspendedExpanded ? <FaChevronDown /> : <FaChevronRight />}
                    <FaMoon color="#67c1f5" />
                    {suspendedExpanded
                      ? `Hide Suspended Games (${totalSuspendedCount})`
                      : `Suspended Games (${totalSuspendedCount})`}
                  </span>
                  {totalSuspendedBytes > 0 && (
                    <span style={{ fontSize: "11px", color: "#67c1f5", fontWeight: 600 }}>
                      {formatBytes(totalSuspendedBytes)}
                      {hasBgCompressing ? " • …" : ""}
                    </span>
                  )}
                </div>
              </ButtonItem>
            </PanelSectionRow>

            {suspendedExpanded && (
              <>
                {suspendedSessions.map((sess) => {
                  const when = formatSuspendedTimestamp(sess.suspended_at_wall);
                  const isResumingNow =
                    sess.state === "RESUMING" ||
                    busyAction === `resume:${sess.sock_path}` ||
                    (Boolean(sess.op_progress?.active) && sess.op_progress?.operation === "resume");
                  const bgProg = sess.bg_compress_progress;
                  const sz =
                    sess.slot_compressed_bytes > 0
                      ? formatBytes(sess.slot_compressed_bytes)
                      : "Saved on disk";
                  const mbpsStr =
                    sess.compression_mb_per_sec > 0
                      ? ` • ${sess.compression_mb_per_sec.toFixed(0)} MB/s`
                      : "";
                  const ratioStr =
                    sess.slot_raw_bytes > 0 &&
                    sess.slot_compressed_bytes > 0 &&
                    sess.slot_compressed_bytes < sess.slot_raw_bytes
                      ? ` (${(sess.slot_raw_bytes / sess.slot_compressed_bytes).toFixed(1)}x)`
                      : "";
                  return (
                    <div key={sess.session_id} style={{ width: "100%", marginBottom: "8px" }}>
                      <PanelSectionRow>
                        <div
                          style={{
                            width: "100%",
                            padding: "7px 9px",
                            borderRadius: "6px",
                            background: "rgba(103, 193, 245, 0.08)",
                            border: "1px solid rgba(103, 193, 245, 0.30)",
                          }}
                        >
                          {sess.thumbnail_data_url && (
                            <img
                              src={sess.thumbnail_data_url}
                              alt={`${sess.title} paused frame`}
                              style={{
                                width: "100%",
                                maxHeight: "128px",
                                objectFit: "cover",
                                borderRadius: "4px",
                                marginBottom: "6px",
                                border: "1px solid rgba(255, 255, 255, 0.14)",
                                display: "block",
                              }}
                            />
                          )}
                          <div
                            style={{
                              display: "flex",
                              justifyContent: "space-between",
                              alignItems: "center",
                            }}
                          >
                            <span
                              style={{
                                fontSize: "13px",
                                fontWeight: 700,
                                display: "flex",
                                alignItems: "center",
                                gap: "5px",
                              }}
                            >
                              <FaMoon color="#67c1f5" /> {sess.title}
                            </span>
                            <span style={{ fontSize: "11px", color: "#67c1f5", fontWeight: 600 }}>
                              {sz}
                              {ratioStr}
                            </span>
                          </div>
                          <div style={{ fontSize: "11px", color: "#b8bcbf", marginTop: "2px" }}>
                            Suspended {when}
                            {sess.bg_compressing ? "" : mbpsStr}
                            {sess.game_on_microsd ? " • MicroSD install (disk snapshot)" : ""}
                          </div>
                          {(() => {
                            const est = estimateRestoreDuration({
                              vramBytes: sess.slot_vram_evicted_bytes,
                              rawBytes: sess.slot_raw_bytes,
                              compressedBytes: sess.slot_compressed_bytes,
                              compression: config.compression,
                              timings: sess.last_suspend?.timings ?? sess.last_resume?.timings ?? null,
                              isColdBoot: false,
                            });
                            if (!est.is_heavy) return null;
                            return (
                              <div
                                style={{
                                  fontSize: "10.5px",
                                  color: "#fde68a",
                                  marginTop: "3px",
                                }}
                              >
                                ⏳ Large VRAM ({formatBytes(est.vram_bytes || est.raw_bytes)}) • est. ~
                                {est.min_sec}–{est.max_sec}s to restore
                              </div>
                            );
                          })()}
                          {sess.bg_compressing && (
                            <div style={{ marginTop: "5px" }}>
                              <div
                                style={{
                                  display: "flex",
                                  justifyContent: "space-between",
                                  fontSize: "10.5px",
                                  color: "#93c5fd",
                                  fontVariantNumeric: "tabular-nums",
                                }}
                              >
                                <span>
                                  Compressing ({bgProg?.codec || config.compression})
                                  {bgProg && bgProg.speed_mb_per_sec > 0
                                    ? ` • ${bgProg.speed_mb_per_sec.toFixed(0)} MB/s`
                                    : ""}
                                  {bgProg && bgProg.eta_sec > 0
                                    ? ` • ~${Math.ceil(bgProg.eta_sec)}s left`
                                    : ""}
                                </span>
                                <span>{bgProg ? `${bgProg.progress_pct}%` : "…"}</span>
                              </div>
                              <ProgressBar ratio={(bgProg?.progress_pct ?? 15) / 100} color="#38bdf8" />
                            </div>
                          )}
                          {isResumingNow && (
                            <div style={{ marginTop: "6px" }}>
                              <LiveProgressCard
                                title={sess.title}
                                progress={
                                  sess.op_progress?.active
                                    ? sess.op_progress
                                    : {
                                        active: true,
                                        operation: "resume",
                                        stage: "decompress",
                                        stage_label: "Restoring from disk…",
                                        stage_index: 1,
                                        stage_total: 3,
                                        started_at: 0,
                                        est_total_sec: 8,
                                        elapsed_sec: 0,
                                        eta_sec: 8,
                                        progress_pct: 5,
                                        vram_bytes: sess.slot_vram_evicted_bytes,
                                        raw_bytes: sess.slot_raw_bytes,
                                        compressed_bytes: sess.slot_compressed_bytes,
                                        speed_mb_per_sec: 0,
                                        compression_mb_per_sec: 0,
                                      }
                                }
                              />
                            </div>
                          )}
                          {sess.last_error && (
                            <div style={{ fontSize: "10px", color: "#fca5a5", marginTop: "3px" }}>
                              Last error: {sess.last_error.slice(0, 140)}
                            </div>
                          )}
                          {devEnabled && sess.last_suspend?.timings && (
                            <StageTimingsCard timings={sess.last_suspend.timings} />
                          )}
                        </div>
                      </PanelSectionRow>
                      <PanelSectionRow>
                        <ButtonItem
                          layout="below"
                          disabled={busyAction !== null || isResumingNow}
                          onClick={() =>
                            void handleResumeRemote(
                              sess,
                              runningSessions.length > 0 && !autoSwitchEnabled
                            )
                          }
                        >
                          <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                            <FaPlay />{" "}
                            {isResumingNow
                              ? `Resuming from disk (${sess.op_progress?.progress_pct || 5}%)…`
                              : runningSessions.length > 0
                                ? `Switch & Resume (Sleeps ${runningSessions[0].title})`
                                : "Resume Game"}
                          </div>
                        </ButtonItem>
                      </PanelSectionRow>
                      <PanelSectionRow>
                        <ButtonItem
                          layout="below"
                          disabled={busyAction !== null}
                          onClick={() => void handleDiscardRemote(sess)}
                        >
                          <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                            <FaTrash /> Close &amp; Discard Snapshot
                          </div>
                        </ButtonItem>
                      </PanelSectionRow>
                    </div>
                  );
                })}

                {standaloneSlots.map((slot) => {
                  const isColdRecoverable = Boolean(slot.cold_boot_recoverable);
                  const isStaleReboot = Boolean(slot.from_previous_boot) && !isColdRecoverable;
                  return (
                  <div key={slot.slot_id} style={{ width: "100%", marginBottom: "8px" }}>
                    <PanelSectionRow>
                      <div style={{ width: "100%" }}>
                        {slot.thumbnail_data_url && (
                          <img
                            src={slot.thumbnail_data_url}
                            alt={`${slot.title} paused frame`}
                            style={{
                              width: "100%",
                              maxHeight: "110px",
                              objectFit: "cover",
                              borderRadius: "4px",
                              marginBottom: "5px",
                              opacity: isStaleReboot ? 0.55 : 1,
                              border: "1px solid rgba(255, 255, 255, 0.14)",
                              display: "block",
                            }}
                          />
                        )}
                        <div
                          style={{
                            display: "flex",
                            justifyContent: "space-between",
                            alignItems: "center",
                          }}
                        >
                          <span style={{ fontSize: "13px", fontWeight: 600 }}>
                            {slot.title}
                            {isColdRecoverable && slot.from_previous_boot
                              ? " (Saved Across Reboot)"
                              : isStaleReboot
                                ? " (Legacy Previous Boot)"
                                : ""}
                          </span>
                          <span style={{ fontSize: "11px", color: isStaleReboot ? "#fbbf24" : "#67c1f5" }}>
                            {formatBytes(slot.size_bytes)}
                          </span>
                        </div>
                        <div style={{ fontSize: "11px", color: "#8f98a0" }}>
                          {isStaleReboot
                            ? "Legacy pre-reboot snapshot — safe to discard & reclaim space"
                            : `Suspended ${formatSuspendedTimestamp(slot.created_at_wall)} • ${slot.compression} (${slot.compression_ratio}x)${isColdRecoverable ? " • Cold-Boot Ready" : ""}`}
                          {slot.game_on_microsd ? " • MicroSD install" : ""}
                        </div>
                        {!isStaleReboot &&
                          (() => {
                            const est =
                              slot.restore_estimate ??
                              estimateRestoreDuration({
                                vramBytes: slot.vram_evicted_bytes,
                                rawBytes: slot.raw_bytes,
                                compressedBytes: slot.size_bytes,
                                compression: slot.compression,
                                timings: slot.timings,
                                isColdBoot: isColdRecoverable,
                              });
                            if (!est.is_heavy) return null;
                            return (
                              <div
                                style={{
                                  fontSize: "10.5px",
                                  color: "#fde68a",
                                  marginTop: "3px",
                                }}
                              >
                                ⏳ Large VRAM ({formatBytes(est.vram_bytes || est.raw_bytes)}) • est. ~
                                {est.min_sec}–{est.max_sec}s to restore
                              </div>
                            );
                          })()}
                        {devEnabled && <StageTimingsCard timings={slot.timings} />}
                      </div>
                    </PanelSectionRow>
                    {!isStaleReboot && (
                      <PanelSectionRow>
                        <ButtonItem
                          layout="below"
                          disabled={busyAction !== null}
                          onClick={() => void handleResumeLegacy(slot)}
                        >
                          <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                            <FaPlay />{" "}
                            {busyAction === `resume:${slot.slot_id}` ? "Resuming…" : "Resume Game"}
                          </div>
                        </ButtonItem>
                      </PanelSectionRow>
                    )}
                    <PanelSectionRow>
                      <ButtonItem
                        layout="below"
                        disabled={busyAction !== null}
                        onClick={() => void handleDiscardLegacy(slot)}
                      >
                        <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                          <FaTrash /> Discard Snapshot
                        </div>
                      </ButtonItem>
                    </PanelSectionRow>
                  </div>
                  );
                })}
              </>
            )}
          </>
        )}
      </PanelSection>

      {/* 2b. Quick Toggle Recent Games (Collapsed by default so QAM stays uncluttered!) */}
      <PanelSection title="Games">
        <PanelSectionRow>
          <ButtonItem layout="below" onClick={handleToggleRecentExpand}>
            <div
              style={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                width: "100%",
                gap: "8px",
              }}
            >
              <span style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                {recentExpanded ? <FaChevronDown /> : <FaChevronRight />}
                <FaGamepad color="#67c1f5" />
                Recent Games (Quick Toggle)
              </span>
              <span style={{ fontSize: "11px", color: "#67c1f5", fontWeight: 600 }}>
                {dashboard.managed_games_summary?.enabled_count ?? 0} on
              </span>
            </div>
          </ButtonItem>
        </PanelSectionRow>

        {recentExpanded && (
          <>
            {recentLoading && recentGames.length === 0 ? (
              <PanelSectionRow>
                <div style={{ fontSize: "11px", color: "#8f98a0" }}>Loading recent games…</div>
              </PanelSectionRow>
            ) : recentGames.length === 0 ? (
              <PanelSectionRow>
                <div style={{ fontSize: "11px", color: "#8f98a0" }}>
                  No recent supported games found yet.
                </div>
              </PanelSectionRow>
            ) : (
              recentGames.map((g) => (
                <PanelSectionRow key={`recent-${g.app_id}`}>
                  <ToggleField
                    label={g.title}
                    description={
                      recentBusyAppId === g.app_id
                        ? "Updating Steam launch options…"
                        : g.enabled
                          ? "SleepyMachine ON (auto-launches with Quick Resume)"
                          : "SleepyMachine OFF"
                    }
                    checked={g.enabled}
                    disabled={recentBusyAppId !== null || busyAction !== null}
                    onChange={(v) => void handleQuickToggleRecentGame(g, v)}
                  />
                </PanelSectionRow>
              ))
            )}
          </>
        )}

        <PanelSectionRow>
          <ButtonItem
            layout="below"
            disabled={busyAction !== null}
            onClick={() => setView("games")}
          >
            <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
              <FaGamepad /> All Supported Games ({dashboard.managed_games_summary?.enabled_count ?? 0} enabled)
            </div>
          </ButtonItem>
        </PanelSectionRow>
      </PanelSection>

      {/* 3. Storage Allocation & Collapsible Behavior Settings */}
      <PanelSection title="Storage & Settings">
        <PanelSectionRow>
          <div style={{ width: "100%" }}>
            <div style={{ display: "flex", justifyContent: "space-between", fontSize: "12px" }}>
              <span>
                <FaHdd style={{ marginRight: "5px" }} />
                NVMe Pool ({storage.media_type.toUpperCase()})
              </span>
              <span>
                {formatBytes(slots.total_usage_bytes)} / {formatBytes(slots.max_quota_bytes)}
              </span>
            </div>
            <ProgressBar
              ratio={quotaUsageRatio}
              color={quotaUsageRatio > 0.85 ? "#f6c343" : "#1a9fff"}
            />
            <div style={{ fontSize: "10.5px", color: "#8f98a0", marginTop: "4px" }}>
              Free: {formatBytes(storage.free_bytes)} • Codec: <strong>{config.compression}</strong>
              {bgCompressEnabled ? " (bg)" : ""}
            </div>
            {storage.warning && (
              <div style={{ fontSize: "11px", color: "#f6c343", marginTop: "4px" }}>
                {storage.warning}
              </div>
            )}
          </div>
        </PanelSectionRow>

        <PanelSectionRow>
          <ButtonItem
            layout="below"
            onClick={() => setSettingsExpanded((prev) => !prev)}
          >
            <div
              style={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                width: "100%",
              }}
            >
              <span style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                {settingsExpanded ? <FaChevronDown /> : <FaChevronRight />}
                <FaWrench color="#93c5fd" />
                {settingsExpanded ? "Hide Storage & Behavior Settings" : "Storage, Compression & Behavior"}
              </span>
            </div>
          </ButtonItem>
        </PanelSectionRow>

        {settingsExpanded && (
          <>
            <PanelSectionRow>
              <SliderField
                label="Quick Resume Disk Quota"
                description={`Allowed ${minGiB}–${maxGiB} GiB (reserves space for SteamOS updates)`}
                value={clampedSliderGiB}
                min={minGiB}
                max={maxGiB}
                step={2}
                showValue={true}
                valueSuffix=" GiB"
                onChange={(val) => void handleQuotaCommit(val)}
              />
            </PanelSectionRow>

            <PanelSectionRow>
              <DropdownItem
                label="Snapshot Compression"
                rgOptions={CODEC_OPTIONS}
                selectedOption={config.compression}
                onChange={(opt) => void handleCodecChange(String(opt.data))}
              />
            </PanelSectionRow>

            <PanelSectionRow>
              <ToggleField
                label="Zero-Wait Background Compression"
                description="Close the game immediately after dump and compress on NVMe in the background (~40% faster sleep)"
                checked={bgCompressEnabled}
                onChange={(v) => void handleBgCompressToggle(v)}
              />
            </PanelSectionRow>

            <PanelSectionRow>
              <ToggleField
                label="Auto-Sleep Active Game on Resume"
                description="Automatically put the running game to sleep when resuming another sleeping game"
                checked={autoSwitchEnabled}
                onChange={(v) => void handleAutoSwitchToggle(v)}
              />
            </PanelSectionRow>

            <PanelSectionRow>
              <ToggleField
                label="Auto-Discard Oldest When Full (LRU)"
                description="Automatically evict the oldest suspended game when NVMe quota is full (off = prompt first)"
                checked={autoLruEnabled}
                onChange={(v) => void handleAutoLruToggle(v)}
              />
            </PanelSectionRow>

            <PanelSectionRow>
              <ToggleField
                label="Auto-Suspend on Shutdown & Critical Battery"
                description={
                  health?.battery?.has_battery
                    ? `Auto-sleep active games before power-off or <=${config.critical_battery_pct ?? 5}% battery (now ${health.battery.capacity_pct}% ${health.battery.status})`
                    : "Install systemd user hook to auto-sleep active games before shutdown or reboot"
                }
                checked={powerAutoSuspendEnabled}
                onChange={(v) => void handlePowerAutoSuspendToggle(v)}
              />
            </PanelSectionRow>

            <PanelSectionRow>
              <ToggleField
                label="Controller Quick-Suspend (L1 + R1 + View)"
                description="Hold L1 + R1 + View (Select) for 0.4s in-game to suspend without opening Decky QAM"
                checked={controllerChordEnabled}
                onChange={(v) => void handleControllerChordToggle(v)}
              />
            </PanelSectionRow>

            <PanelSectionRow>
              <ButtonItem
                layout="below"
                disabled={benchmarking}
                onClick={() => void handleDiskBenchmark()}
              >
                {benchmarking ? "Testing NVMe Speed (64 MiB)…" : "Test Disk Speed (64 MiB)"}
              </ButtonItem>
            </PanelSectionRow>

            {bench && (
              <PanelSectionRow>
                <div style={{ width: "100%", fontSize: "11px", color: "#b8bcbf" }}>
                  <TimingRow label="Sequential Write" value={`${bench.write_mb_per_sec.toFixed(0)} MB/s`} />
                  <TimingRow label="Sequential Read" value={`${bench.read_mb_per_sec.toFixed(0)} MB/s`} />
                  <TimingRow
                    label="Est. 8 GiB Resume I/O"
                    value={`~${bench.est_8gb_resume_sec.toFixed(1)} s`}
                    highlight
                  />
                </div>
              </PanelSectionRow>
            )}
          </>
        )}
      </PanelSection>

      {/* 4. Developer Options & Live System Diagnostics */}
      <PanelSection title="Diagnostics & Advanced">
        {health && (
          <PanelSectionRow>
            <div style={{ width: "100%", fontSize: "11px", color: "#b8bcbf" }}>
              <TimingRow
                label="Fan Control"
                value={health.fan_control_detail}
                highlight={health.fan_control_healthy}
              />
              <TimingRow
                label="CPU / GPU Temp"
                value={`${health.cpu_temp_c !== null ? `${health.cpu_temp_c.toFixed(0)}°C` : "—"} / ${
                  health.gpu_jxn_temp_c !== null ? `${health.gpu_jxn_temp_c.toFixed(0)}°C` : "—"
                }`}
              />
            </div>
          </PanelSectionRow>
        )}

        <PanelSectionRow>
          <ToggleField
            label="Verbose Crash & CRIU Logging (Opt-In)"
            description="Off by default for everyday play; auto-rotated at 24 MiB cap when enabled for troubleshooting"
            checked={verboseLogEnabled}
            onChange={(v) => void handleVerboseLogToggle(v)}
          />
        </PanelSectionRow>

        <PanelSectionRow>
          <ToggleField
            label="Live Game-State Logging (Opt-In Diagnostics)"
            description="Off by default for zero overhead; enable to capture live FPS, Vulkan waits & hang snapshots"
            checked={liveLogEnabled}
            onChange={(v) => void handleLiveLogToggle(v)}
          />
        </PanelSectionRow>

        <PanelSectionRow>
          <ButtonItem layout="below" onClick={() => setView("logs")}>
            <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
              <FaFileAlt /> View, Clear, Copy &amp; Export Logs
            </div>
          </ButtonItem>
        </PanelSectionRow>

        <PanelSectionRow>
          <ToggleField
            label="Developer Options"
            description="Show low-level FREEZE/THAW timings, VRAM telemetry, DRM FDs & logs"
            checked={devEnabled}
            onChange={(v) => void handleDevToggle(v)}
          />
        </PanelSectionRow>

        {devEnabled && (
          <>
            <PanelSectionRow>
              <div style={{ width: "100%" }}>
                <div
                  style={{
                    fontSize: "12px",
                    fontWeight: 600,
                    color: "#67c1f5",
                    display: "flex",
                    alignItems: "center",
                    gap: "6px",
                    marginBottom: "4px",
                  }}
                >
                  <FaWrench /> Live Hardware &amp; Layer Diagnostics
                </div>

                <TimingRow
                  label="GPU VRAM Used"
                  value={`${formatBytes(memory.total_vram_used_bytes)} / ${formatBytes(memory.total_vram_capacity_bytes)}`}
                />
                <ProgressBar ratio={vramRatio} color={vramRatio > 0.85 ? "#ff6b6b" : "#4caf50"} />
                <div style={{ marginTop: "4px" }}>
                  <TimingRow
                    label="Host RAM Available"
                    value={`${formatBytes(memory.ram_available_bytes)} / ${formatBytes(memory.ram_total_bytes)}`}
                  />
                  <TimingRow
                    label="Vulkan Layer"
                    value={diagnostics?.layer_installed ? "Installed" : "Not Built"}
                  />
                  <TimingRow
                    label="CRIU / Zstd / LZ4"
                    value={`${diagnostics?.tools.criu ? "OK" : "Missing"} / ${
                      diagnostics?.tools.zstd ? "OK" : "Missing"
                    } / ${diagnostics?.tools.lz4 ? "OK" : "Missing"}`}
                  />
                  <TimingRow label="Snapshot Device" value={storage.device} />
                  {health?.persistent_log_dir && (
                    <TimingRow label="Persistent Logs" value="~/.local/share/steam-quick-resume/logs" />
                  )}
                </div>

                {running_games.map((g) => (
                  <div
                    key={`diag-${g.pid}`}
                    style={{
                      marginTop: "6px",
                      padding: "6px 8px",
                      borderRadius: "6px",
                      background: "rgba(255,255,255,0.04)",
                    }}
                  >
                    <div style={{ fontSize: "11px", fontWeight: 600, color: "#dce2e8" }}>
                      IPC PID {g.pid} ({g.title})
                    </div>
                    <TimingRow label="Open DRM Render FDs" value={String(g.open_drm_fds)} />
                    <TimingRow
                      label="Tracked Allocs / Swapchains"
                      value={`${g.tracked_allocations} / ${g.tracked_swapchains}`}
                    />
                    <TimingRow
                      label="Evicted Host Backup"
                      value={formatBytes(g.evicted_host_bytes)}
                    />
                    <TimingRow label="Frames Presented" value={String(g.present_count)} />
                  </div>
                ))}

                {lastTimings?.timings && (
                  <StageTimingsCard
                    timings={lastTimings.timings}
                    title={`Last Operation: ${lastTimings.ok ? "OK" : "ERROR"}`}
                  />
                )}
              </div>
            </PanelSectionRow>

            <PanelSectionRow>
              <ButtonItem layout="below" onClick={() => void refresh(true)}>
                Refresh Diagnostics
              </ButtonItem>
            </PanelSectionRow>
          </>
        )}
      </PanelSection>
    </>
  );
};

export default definePlugin(() => {
  installSteamPatches();
  return {
    name: "SleepyMachine",
    titleView: <div className={staticClasses.Title}>SleepyMachine</div>,
    content: <QuickResumeContent />,
    icon: <FaBolt />,
    onDismount() {
      uninstallSteamPatches();
    },
  };
});
