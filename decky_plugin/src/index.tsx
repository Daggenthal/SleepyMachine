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
  FaExclamationTriangle,
  FaHdd,
  FaMoon,
  FaPause,
  FaPlay,
  FaShieldAlt,
  FaTrash,
  FaWrench,
} from "react-icons/fa";

import {
  checkResumePreflight,
  cleanupOrphanedSnapshots,
  discardRemoteSession,
  discardSlot,
  getDashboard,
  getDiagnostics,
  resumeRemoteSession,
  resumeSlot,
  runDiskBenchmark,
  setConfig,
  suspendGame,
  suspendRemoteSession,
} from "./api";
import { installSteamPatches, suspendedStore, uninstallSteamPatches } from "./steamPatches";
import {
  DashboardState,
  DiagnosticsInfo,
  DiskBenchmarkResult,
  OperationProgress,
  RemoteOperationResult,
  RemoteSessionInfo,
  RunningHookedGame,
  SnapshotSlot,
  StageTimingsMs,
  bytesToGiB,
  formatBytes,
  formatMs,
  formatSuspendedTimestamp,
  giBToBytes,
} from "./types";

const CODEC_OPTIONS = [
  { data: "zstd-1", label: "Zstd-1 (Balanced — ~2.5-4.5x smaller)" },
  { data: "lz4", label: "LZ4 (Fastest — minimal CPU)" },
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
  const isSuspend = progress.operation === "suspend";
  const pct = Math.max(2, Math.min(99, progress.progress_pct || 5));
  const etaText =
    progress.eta_sec > 0 ? `~${Math.ceil(progress.eta_sec)}s left` : "finishing…";

  return (
    <div
      style={{
        width: "100%",
        padding: "8px 10px",
        borderRadius: "8px",
        background: "rgba(251, 191, 36, 0.14)",
        border: "1px solid rgba(251, 191, 36, 0.55)",
      }}
    >
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          fontSize: "12px",
          fontWeight: 700,
          color: "#fde68a",
        }}
      >
        <span>
          {isSuspend ? "⏳ Suspending" : "⚡ Resuming"} {title}
        </span>
        <span>{pct}%</span>
      </div>
      <div style={{ fontSize: "11px", color: "#f3f4f6", marginTop: "3px" }}>
        Step {progress.stage_index || 1}/{progress.stage_total || 3}: {progress.stage_label}
      </div>
      <ProgressBar ratio={pct / 100} color="#f59e0b" />
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          fontSize: "10px",
          color: "#d1d5db",
          marginTop: "4px",
        }}
      >
        <span>
          Elapsed {progress.elapsed_sec.toFixed(1)}s • {etaText}
          {progress.compression_mb_per_sec > 0
            ? ` • ${progress.compression_mb_per_sec.toFixed(0)} MB/s`
            : ""}
        </span>
        <span>Do not force-close</span>
      </div>
    </div>
  );
};

const QuickResumeContent: FC = () => {
  const [dashboard, setDashboard] = useState<DashboardState | null>(null);
  const [diagnostics, setDiagnostics] = useState<DiagnosticsInfo | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [benchmarking, setBenchmarking] = useState<boolean>(false);
  const [lastTimings, setLastTimings] = useState<{
    ok: boolean;
    timings?: StageTimingsMs | null;
  } | null>(null);
  const [quotaSliderGiB, setQuotaSliderGiB] = useState<number>(32);

  const refresh = useCallback(async (includeDiagnostics = false) => {
    try {
      const dash = await getDashboard();
      setDashboard(dash);
      suspendedStore.updateFromRemoteSessions(dash.remote_sessions);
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

  // Fast 600ms poll whenever a Suspend/Resume operation is active so progress bar & ETA animate smoothly!
  const activeProgressSessions = (dashboard?.remote_sessions ?? []).filter(
    (s) => s.state === "SUSPENDING" || Boolean(s.op_progress?.active)
  );
  const needsFastPoll = Boolean(busyAction) || activeProgressSessions.length > 0;

  useEffect(() => {
    const ms = needsFastPoll ? 600 : 4000;
    const id = window.setInterval(() => {
      void refresh(false);
    }, ms);
    return () => window.clearInterval(id);
  }, [needsFastPoll, refresh]);

  const handleSuspendRemote = async (sess: RemoteSessionInfo) => {
    setBusyAction(`suspend:${sess.sock_path}`);
    toaster.toast({
      title: "🌙 Suspending Game",
      body: `Saving ${sess.title} to NVMe — please wait, do not force-close.`,
    });
    try {
      const codec = dashboard?.config.compression ?? "zstd-1";
      const res: RemoteOperationResult = await suspendRemoteSession(sess.sock_path, codec);
      setLastTimings({ ok: res.ok, timings: res.timings });
      const mbps =
        res.raw_bytes && res.timings?.compress_ms
          ? ` • ${Math.round(res.raw_bytes / 1048576 / (res.timings.compress_ms / 1000))} MB/s`
          : "";
      toaster.toast({
        title: res.ok ? "🌙 Game Suspended" : "Suspend Failed",
        body: res.ok
          ? `${sess.title} saved (${formatBytes(res.compressed_bytes ?? 0)}${mbps}). Safe to switch games!`
          : res.message,
      });
    } catch (err) {
      toaster.toast({ title: "Suspend Error", body: String(err) });
    } finally {
      setBusyAction(null);
      await refresh(Boolean(dashboard?.config.developer_options_enabled));
    }
  };

  const handleResumeRemote = async (sess: RemoteSessionInfo) => {
    setBusyAction(`resume:${sess.sock_path}`);
    try {
      // Pre-flight safety checkpoint (same-AppID conflict, RAM headroom, fan-control health)
      const pre = await checkResumePreflight(
        sess.app_id,
        sess.slot_raw_bytes || 0,
        sess.sock_path
      );
      if (!pre.allowed) {
        toaster.toast({
          title: "Resume Blocked (Safety Check)",
          body: pre.reasons[0] || "Pre-flight safety check failed.",
        });
        return;
      }

      toaster.toast({
        title: "⚡ Resuming Game",
        body: `Restoring ${sess.title} from NVMe…`,
      });
      const res: RemoteOperationResult = await resumeRemoteSession(sess.sock_path);
      setLastTimings({ ok: res.ok, timings: res.timings });
      toaster.toast({
        title: res.ok ? "⚡ Game Resumed" : "Resume Failed",
        body: res.message,
      });
    } catch (err) {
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
      const res = await resumeSlot(slot.slot_id);
      setLastTimings({ ok: res.ok, timings: res.timings });
      toaster.toast({
        title: res.ok ? "⚡ Game Resumed" : "Resume Failed",
        body: res.message,
      });
    } catch (err) {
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
      await setConfig(giBToBytes(gib), null, null);
      await refresh(false);
    } catch (err) {
      toaster.toast({ title: "Quota Update Failed", body: String(err) });
    }
  };

  const handleCodecChange = async (codec: string) => {
    try {
      await setConfig(null, codec, null);
      await refresh(false);
    } catch (err) {
      toaster.toast({ title: "Compression Update Failed", body: String(err) });
    }
  };

  const handleDevToggle = async (enabled: boolean) => {
    try {
      await setConfig(null, null, enabled);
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
  const runningSessions = remoteSessions.filter((s) => s.state === "RUNNING");
  const suspendedSessions = remoteSessions.filter((s) => s.state === "SUSPENDED");

  // Deduplicate legacy running_games / slots already represented by a live remote_session
  const remoteIpcSet = new Set(remoteSessions.map((s) => s.ipc_socket));
  const remoteSlotSet = new Set(
    remoteSessions.map((s) => s.suspended_slot_id).filter(Boolean) as string[]
  );
  const standaloneRunning = running_games.filter((g) => !remoteIpcSet.has(g.socket_path));
  const standaloneSlots = slots.slots.filter((sl) => !remoteSlotSet.has(sl.slot_id));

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
      {/* 0. Live Suspend/Resume Progress Banner (visible at the very top while busy) */}
      {activeProgressSessions.length > 0 && (
        <PanelSection title="In Progress">
          {activeProgressSessions.map((s) => (
            <PanelSectionRow key={`prog-${s.session_id}`}>
              <LiveProgressCard
                title={s.title}
                progress={
                  s.op_progress ?? {
                    active: true,
                    operation: "suspend",
                    stage: "gpu_freeze",
                    stage_label: "Saving game state…",
                    stage_index: 1,
                    stage_total: 3,
                    started_at: 0,
                    est_total_sec: 10,
                    elapsed_sec: 0,
                    eta_sec: 10,
                    progress_pct: 15,
                    vram_bytes: 0,
                    raw_bytes: 0,
                    compressed_bytes: 0,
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
          )}
        </PanelSection>
      )}

      {/* 1. Suspended Games (Quick Resume Slots) */}
      <PanelSection
        title={`Suspended Games (${suspendedSessions.length + standaloneSlots.length})`}
      >
        {suspendedSessions.length === 0 && standaloneSlots.length === 0 ? (
          <PanelSectionRow>
            <div style={{ fontSize: "12px", color: "#8f98a0" }}>
              No games suspended on disk. Suspend an active game below to pause it at 0 B RAM and
              resume later right where you left off.
            </div>
          </PanelSectionRow>
        ) : (
          <>
            {suspendedSessions.map((sess) => {
              const when = formatSuspendedTimestamp(sess.suspended_at_wall);
              const sz =
                sess.slot_compressed_bytes > 0
                  ? formatBytes(sess.slot_compressed_bytes)
                  : "Saved on NVMe";
              const mbpsStr =
                sess.compression_mb_per_sec > 0
                  ? ` • ${sess.compression_mb_per_sec.toFixed(0)} MB/s`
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
                        </span>
                      </div>
                      <div style={{ fontSize: "11px", color: "#b8bcbf", marginTop: "2px" }}>
                        Suspended {when}
                        {mbpsStr}
                        {sess.game_on_microsd ? " • MicroSD install (NVMe snapshot)" : ""}
                      </div>
                      {devEnabled && sess.last_suspend?.timings && (
                        <StageTimingsCard timings={sess.last_suspend.timings} />
                      )}
                    </div>
                  </PanelSectionRow>
                  <PanelSectionRow>
                    <ButtonItem
                      layout="below"
                      disabled={busyAction !== null}
                      onClick={() => void handleResumeRemote(sess)}
                    >
                      <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                        <FaPlay />{" "}
                        {busyAction === `resume:${sess.sock_path}`
                          ? "Resuming from NVMe…"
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

            {standaloneSlots.map((slot) => (
              <div key={slot.slot_id} style={{ width: "100%", marginBottom: "8px" }}>
                <PanelSectionRow>
                  <div style={{ width: "100%" }}>
                    <div
                      style={{
                        display: "flex",
                        justifyContent: "space-between",
                        alignItems: "center",
                      }}
                    >
                      <span style={{ fontSize: "13px", fontWeight: 600 }}>{slot.title}</span>
                      <span style={{ fontSize: "11px", color: "#67c1f5" }}>
                        {formatBytes(slot.size_bytes)}
                      </span>
                    </div>
                    <div style={{ fontSize: "11px", color: "#8f98a0" }}>
                      Suspended {formatSuspendedTimestamp(slot.created_at_wall)} •{" "}
                      {slot.compression} ({slot.compression_ratio}x)
                      {slot.game_on_microsd ? " • MicroSD install" : ""}
                    </div>
                    {devEnabled && <StageTimingsCard timings={slot.timings} />}
                  </div>
                </PanelSectionRow>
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
            ))}
          </>
        )}
      </PanelSection>

      {/* 2. Running Games Section */}
      <PanelSection title="Running Games">
        {runningSessions.length === 0 && standaloneRunning.length === 0 ? (
          <PanelSectionRow>
            <div style={{ fontSize: "12px", color: "#8f98a0" }}>
              No SleepyMachine-wrapped games currently running. Add{" "}
              <code>sleepymachine-wrap %command%</code> to a game&apos;s Steam Launch Options.
            </div>
          </PanelSectionRow>
        ) : (
          <>
            {runningSessions.map((sess) => (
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
                      <span style={{ fontSize: "10px", color: "#4ade80", fontWeight: 600 }}>
                        READY
                      </span>
                    </div>
                    <div style={{ fontSize: "11px", color: "#8f98a0" }}>
                      AppID {sess.app_id} • PID {sess.pid}
                      {sess.game_on_microsd ? " • MicroSD (NVMe snapshots)" : " • Internal NVMe"}
                    </div>
                  </div>
                </PanelSectionRow>
                <PanelSectionRow>
                  <ButtonItem
                    layout="below"
                    disabled={busyAction !== null}
                    onClick={() => void handleSuspendRemote(sess)}
                  >
                    <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                      <FaPause />{" "}
                      {busyAction === `suspend:${sess.sock_path}`
                        ? "Suspending to NVMe…"
                        : "Suspend Game"}
                    </div>
                  </ButtonItem>
                </PanelSectionRow>
              </div>
            ))}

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
                        ? "Suspending to NVMe…"
                        : "Suspend Game"}
                    </div>
                  </ButtonItem>
                </PanelSectionRow>
              </div>
            ))}
          </>
        )}
      </PanelSection>

      {/* 3. Storage Allocation, NVMe Tip & Disk Speed Check */}
      <PanelSection title="Storage & Compression">
        <PanelSectionRow>
          <div style={{ width: "100%" }}>
            <div style={{ display: "flex", justifyContent: "space-between", fontSize: "12px" }}>
              <span>
                <FaHdd style={{ marginRight: "5px" }} />
                NVMe Snapshot Pool ({storage.media_type.toUpperCase()})
              </span>
              <span>
                {formatBytes(slots.total_usage_bytes)} / {formatBytes(slots.max_quota_bytes)}
              </span>
            </div>
            <ProgressBar
              ratio={quotaUsageRatio}
              color={quotaUsageRatio > 0.85 ? "#f6c343" : "#1a9fff"}
            />
            <div style={{ fontSize: "11px", color: "#8f98a0", marginTop: "4px" }}>
              Free space on drive: {formatBytes(storage.free_bytes)} • Allowed quota: {minGiB}–
              {maxGiB} GiB
            </div>
            <div style={{ fontSize: "11px", color: "#93c5fd", marginTop: "4px" }}>
              Recommended: Keep games on <strong>Internal NVMe</strong> storage for fastest
              compression and resume speeds.
            </div>
            {storage.warning && (
              <div style={{ fontSize: "11px", color: "#f6c343", marginTop: "4px" }}>
                {storage.warning}
              </div>
            )}
          </div>
        </PanelSectionRow>

        <PanelSectionRow>
          <SliderField
            label="Quick Resume Disk Quota"
            description="Dynamic bounds reserve free space for SteamOS updates"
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
