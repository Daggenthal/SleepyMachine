/**
 * SteamOS Quick Resume — Decky Loader Quick Access Menu (QAM) Plugin UI.
 *
 * Features:
 *  - Active game discovery via VK_LAYER_STEAM_QUICK_RESUME IPC with Anti-Cheat Guardrail
 *    and non-Express MicroSD install detection.
 *  - Suspended game slots with Resume / Discard controls and live NVMe quota usage bar.
 *  - User-configurable NVMe disk space allocation slider enforcing dynamic [min, max] bounds.
 *  - On-demand 64 MiB sequential read/write storage speed check with estimated resume times.
 *  - Persistent Developer Options toggle surfacing per-stage freeze/resume timings,
 *    compression ratios, live GPU VRAM/GTT & RAM telemetry, open DRM fds, and toolchain health.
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
import { FaBolt, FaHdd, FaPlay, FaPause, FaShieldAlt, FaTrash, FaWrench } from "react-icons/fa";

import {
  discardSlot,
  getDashboard,
  getDiagnostics,
  resumeSlot,
  runDiskBenchmark,
  setConfig,
  suspendGame,
} from "./api";
import {
  DashboardState,
  DiagnosticsInfo,
  DiskBenchmarkResult,
  OperationResult,
  RunningHookedGame,
  SnapshotSlot,
  StageTimingsMs,
  bytesToGiB,
  formatBytes,
  formatMs,
  formatRelativeAge,
  giBToBytes,
} from "./types";

const CODEC_OPTIONS = [
  { data: "zstd-1", label: "Zstd-1 (Balanced — ~3-10x smaller)" },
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
        <TimingRow label="VRAM Eviction (FREEZE)" value={formatMs(timings.freeze_ms)} />
        <TimingRow label="CRIU Dump" value={formatMs(timings.criu_dump_ms)} />
        <TimingRow label="Snapshot Compress" value={formatMs(timings.compress_ms)} />
        <TimingRow label="Total Suspend" value={formatMs(timings.total_suspend_ms)} highlight />
      </>
    )}
    {timings.total_resume_ms > 0 && (
      <div style={{ marginTop: timings.total_suspend_ms > 0 ? "4px" : "0px" }}>
        <TimingRow label="Snapshot Decompress" value={formatMs(timings.decompress_ms)} />
        <TimingRow label="CRIU Restore + TimeSync" value={formatMs(timings.criu_restore_ms)} />
        <TimingRow label="VRAM Upload (THAW)" value={formatMs(timings.thaw_ms)} />
        <TimingRow
          label="Total Resume (Time to Play)"
          value={formatMs(timings.total_resume_ms)}
          highlight
        />
      </div>
    )}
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
        background: "rgba(255, 255, 255, 0.14)",
        overflow: "hidden",
        marginTop: "4px",
      }}
    >
      <div
        style={{
          width: `${pct.toFixed(1)}%`,
          height: "100%",
          background: color,
          transition: "width 0.2s ease",
        }}
      />
    </div>
  );
};

const QuickResumeContent: FC = () => {
  const [dashboard, setDashboard] = useState<DashboardState | null>(null);
  const [diagnostics, setDiagnostics] = useState<DiagnosticsInfo | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [quotaSliderGiB, setQuotaSliderGiB] = useState<number>(40);
  const [lastOpResult, setLastOpResult] = useState<OperationResult | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const refresh = useCallback(async (includeDiag = false) => {
    try {
      const data = await getDashboard();
      setDashboard(data);
      const minGiB = Math.max(4, bytesToGiB(data.storage.min_quota_bytes));
      const maxGiB = Math.max(minGiB, bytesToGiB(data.storage.max_quota_bytes));
      const currentGiB = bytesToGiB(data.config.quota_bytes);
      setQuotaSliderGiB(Math.min(maxGiB, Math.max(minGiB, currentGiB)));
      setErrorMsg(null);

      if (includeDiag || data.config.developer_options_enabled) {
        const diag = await getDiagnostics();
        setDiagnostics(diag);
      }
    } catch (err) {
      setErrorMsg(`Backend error: ${String(err)}`);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh(false);
    const interval = window.setInterval(() => {
      void refresh(false);
    }, 5000);
    return () => window.clearInterval(interval);
  }, [refresh]);

  const handleSuspend = async (game: RunningHookedGame) => {
    if (!game.anticheat_allowed) {
      toaster.toast({
        title: "Quick Resume Blocked",
        body: game.anticheat_reason,
      });
      return;
    }
    setBusyAction(`suspend:${game.pid}`);
    try {
      const res = await suspendGame(
        game.pid,
        game.app_id,
        game.title,
        game.game_dir,
        game.socket_path
      );
      setLastOpResult(res);
      toaster.toast({
        title: res.ok ? `Suspended ${game.title}` : "Suspend Failed",
        body: res.message,
      });
      await refresh(true);
    } catch (err) {
      toaster.toast({ title: "Suspend Error", body: String(err) });
    } finally {
      setBusyAction(null);
    }
  };

  const handleResume = async (slot: SnapshotSlot) => {
    setBusyAction(`resume:${slot.slot_id}`);
    try {
      const res = await resumeSlot(slot.slot_id);
      setLastOpResult(res);
      const resumeSuffix =
        res.timings && res.timings.total_resume_ms > 0
          ? ` (${formatMs(res.timings.total_resume_ms)})`
          : "";
      toaster.toast({
        title: res.ok ? `Resumed ${slot.title}${resumeSuffix}` : "Resume Failed",
        body: res.message,
      });
      await refresh(true);
    } catch (err) {
      toaster.toast({ title: "Resume Error", body: String(err) });
    } finally {
      setBusyAction(null);
    }
  };

  const handleDiscard = async (slot: SnapshotSlot) => {
    setBusyAction(`discard:${slot.slot_id}`);
    try {
      const removed = await discardSlot(slot.slot_id);
      toaster.toast({
        title: removed ? `Discarded ${slot.title}` : "Discard Failed",
        body: removed ? `Freed ${formatBytes(slot.size_bytes)} on NVMe` : "Slot not found",
      });
      await refresh(false);
    } catch (err) {
      toaster.toast({ title: "Discard Error", body: String(err) });
    } finally {
      setBusyAction(null);
    }
  };

  const handleQuotaCommit = async (gib: number) => {
    setQuotaSliderGiB(gib);
    try {
      await setConfig(giBToBytes(gib), null, null);
      await refresh(false);
    } catch (err) {
      toaster.toast({ title: "Quota Update Error", body: String(err) });
    }
  };

  const handleCompressionChange = async (codec: string) => {
    try {
      await setConfig(null, codec, null);
      await refresh(false);
    } catch (err) {
      toaster.toast({ title: "Compression Update Error", body: String(err) });
    }
  };

  const handleDevToggle = async (enabled: boolean) => {
    try {
      await setConfig(null, null, enabled);
      await refresh(enabled);
    } catch (err) {
      toaster.toast({ title: "Settings Error", body: String(err) });
    }
  };

  const handleRunBenchmark = async () => {
    setBusyAction("benchmark");
    try {
      const res: DiskBenchmarkResult = await runDiskBenchmark(64);
      toaster.toast({
        title: "Storage Speed Check Complete",
        body: `Write ${res.write_mb_per_sec.toFixed(0)} MB/s • Read ${res.read_mb_per_sec.toFixed(0)} MB/s`,
      });
      await refresh(true);
    } catch (err) {
      toaster.toast({ title: "Benchmark Error", body: String(err) });
    } finally {
      setBusyAction(null);
    }
  };

  if (loading && !dashboard) {
    return (
      <PanelSection title="SteamOS Quick Resume">
        <PanelSectionRow>
          <div style={{ fontSize: "13px", color: "#b8bcbf" }}>Loading Quick Resume status…</div>
        </PanelSectionRow>
      </PanelSection>
    );
  }

  if (!dashboard) {
    return (
      <PanelSection title="SteamOS Quick Resume">
        <PanelSectionRow>
          <div style={{ fontSize: "12px", color: "#ff6b6b" }}>
            {errorMsg ?? "Unable to reach Quick Resume backend."}
          </div>
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem layout="below" onClick={() => void refresh(true)}>
            Retry
          </ButtonItem>
        </PanelSectionRow>
      </PanelSection>
    );
  }

  const { memory, storage, config, slots, running_games } = dashboard;
  const devEnabled = config.developer_options_enabled;
  const minQuotaGiB = Math.max(4, bytesToGiB(storage.min_quota_bytes));
  const maxQuotaGiB = Math.max(minQuotaGiB, bytesToGiB(storage.max_quota_bytes));
  const quotaUsageRatio =
    storage.configured_quota_bytes > 0
      ? storage.current_snapshot_usage_bytes / storage.configured_quota_bytes
      : 0;
  const vramRatio =
    memory.total_vram_capacity_bytes > 0
      ? memory.total_vram_used_bytes / memory.total_vram_capacity_bytes
      : 0;
  const bench = config.last_benchmark;

  return (
    <>
      {/* 1. Currently Running Hooked Games */}
      <PanelSection title="Active Game (Quick Resume Ready)">
        {running_games.length === 0 ? (
          <PanelSectionRow>
            <div style={{ fontSize: "12px", color: "#9ba3ab", lineHeight: 1.4 }}>
              No active game detected with <code>STEAM_QUICK_RESUME=1</code>. Launch a single-player
              game with Quick Resume enabled to suspend it here.
            </div>
          </PanelSectionRow>
        ) : (
          running_games.map((game) => (
            <PanelSectionRow key={`${game.pid}-${game.socket_path}`}>
              <div style={{ width: "100%", padding: "4px 0" }}>
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                  <span style={{ fontWeight: 600, fontSize: "14px" }}>{game.title}</span>
                  <span style={{ fontSize: "11px", color: "#8f98a0" }}>
                    {game.app_id !== "0" ? `AppID ${game.app_id}` : `PID ${game.pid}`}
                  </span>
                </div>

                <div style={{ fontSize: "11px", color: "#b8bcbf", marginTop: "2px" }}>
                  VRAM: {formatBytes(game.tracked_vram_bytes)} • State: {game.lifecycle_state}
                </div>

                {game.game_on_microsd && (
                  <div
                    style={{
                      marginTop: "6px",
                      padding: "6px 8px",
                      borderRadius: "4px",
                      background: "rgba(255, 193, 7, 0.14)",
                      border: "1px solid rgba(255, 193, 7, 0.45)",
                      fontSize: "11px",
                      color: "#ffd56b",
                    }}
                  >
                    MicroSD install detected — snapshot stays on internal NVMe for fast resume;
                    in-game streaming from non-Express MicroSD may still load slower.
                  </div>
                )}

                {!game.anticheat_allowed ? (
                  <div
                    style={{
                      marginTop: "6px",
                      padding: "6px 8px",
                      borderRadius: "4px",
                      background: "rgba(255, 77, 79, 0.16)",
                      border: "1px solid rgba(255, 77, 79, 0.5)",
                      fontSize: "11px",
                      color: "#ff9b9c",
                      display: "flex",
                      alignItems: "center",
                      gap: "6px",
                    }}
                  >
                    <FaShieldAlt />
                    <span>Blocked by Anti-Cheat Guardrail: {game.anticheat_reason}</span>
                  </div>
                ) : (
                  <div style={{ marginTop: "6px" }}>
                    <ButtonItem
                      layout="below"
                      disabled={busyAction !== null}
                      onClick={() => void handleSuspend(game)}
                    >
                      <span style={{ display: "inline-flex", alignItems: "center", gap: "6px" }}>
                        <FaPause />
                        {busyAction === `suspend:${game.pid}`
                          ? "Suspending to NVMe…"
                          : "Suspend Game to NVMe"}
                      </span>
                    </ButtonItem>
                  </div>
                )}
              </div>
            </PanelSectionRow>
          ))
        )}
      </PanelSection>

      {/* 2. Suspended Quick Resume Slots */}
      <PanelSection title={`Suspended Games (${slots.slots.length})`}>
        {slots.slots.length === 0 ? (
          <PanelSectionRow>
            <div style={{ fontSize: "12px", color: "#9ba3ab" }}>
              No suspended games stored. Suspend an active game to populate Quick Resume slots.
            </div>
          </PanelSectionRow>
        ) : (
          slots.slots.map((slot) => (
            <PanelSectionRow key={slot.slot_id}>
              <div
                style={{
                  width: "100%",
                  padding: "6px 0",
                  borderBottom: "1px solid rgba(255,255,255,0.08)",
                }}
              >
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                  <span style={{ fontWeight: 600, fontSize: "13px" }}>{slot.title}</span>
                  <span style={{ fontSize: "11px", color: "#8f98a0" }}>
                    {formatRelativeAge(slot.created_at_wall)}
                  </span>
                </div>

                <div style={{ fontSize: "11px", color: "#b8bcbf", marginTop: "2px" }}>
                  {formatBytes(slot.size_bytes)} ({slot.compression}
                  {slot.compression_ratio > 1 ? `, ${slot.compression_ratio}x` : ""}) • VRAM{" "}
                  {formatBytes(slot.vram_evicted_bytes)}
                </div>

                {slot.game_on_microsd && (
                  <div style={{ fontSize: "10px", color: "#ffd56b", marginTop: "2px" }}>
                    Installed on MicroSD • Snapshot cached on NVMe
                  </div>
                )}

                {devEnabled &&
                  (slot.timings.total_suspend_ms > 0 || slot.timings.total_resume_ms > 0) && (
                    <StageTimingsCard timings={slot.timings} title="Slot Timings" />
                  )}

                <div style={{ display: "flex", gap: "8px", marginTop: "6px" }}>
                  <div style={{ flex: 2 }}>
                    <ButtonItem
                      layout="below"
                      disabled={busyAction !== null}
                      onClick={() => void handleResume(slot)}
                    >
                      <span style={{ display: "inline-flex", alignItems: "center", gap: "6px" }}>
                        <FaPlay />
                        {busyAction === `resume:${slot.slot_id}` ? "Resuming…" : "Resume"}
                      </span>
                    </ButtonItem>
                  </div>
                  <div style={{ flex: 1 }}>
                    <ButtonItem
                      layout="below"
                      disabled={busyAction !== null}
                      onClick={() => void handleDiscard(slot)}
                    >
                      <span style={{ display: "inline-flex", alignItems: "center", gap: "4px" }}>
                        <FaTrash />
                        Drop
                      </span>
                    </ButtonItem>
                  </div>
                </div>
              </div>
            </PanelSectionRow>
          ))
        )}
      </PanelSection>

      {/* 3. Storage Allocation, Speed Check & Compression */}
      <PanelSection title="Storage & Snapshot Quota">
        <PanelSectionRow>
          <div style={{ width: "100%" }}>
            <div style={{ display: "flex", justifyContent: "space-between", fontSize: "12px" }}>
              <span style={{ display: "inline-flex", alignItems: "center", gap: "5px" }}>
                <FaHdd /> {storage.media_type.toUpperCase()} ({storage.mountpoint})
              </span>
              <span>
                {formatBytes(storage.current_snapshot_usage_bytes)} /{" "}
                {formatBytes(storage.configured_quota_bytes)}
              </span>
            </div>
            <ProgressBar
              ratio={quotaUsageRatio}
              color={quotaUsageRatio > 0.85 ? "#ff9800" : "#1a9fff"}
            />
            <div style={{ fontSize: "11px", color: "#8f98a0", marginTop: "3px" }}>
              Drive Free: {formatBytes(storage.free_bytes)} • Allowed Range: {minQuotaGiB}–
              {maxQuotaGiB} GiB (keeps 10 GiB OS headroom)
            </div>
            {storage.warning && (
              <div
                style={{
                  marginTop: "6px",
                  padding: "6px 8px",
                  borderRadius: "4px",
                  background: "rgba(255, 193, 7, 0.14)",
                  border: "1px solid rgba(255, 193, 7, 0.45)",
                  fontSize: "11px",
                  color: "#ffd56b",
                }}
              >
                {storage.warning}
              </div>
            )}
          </div>
        </PanelSectionRow>

        <PanelSectionRow>
          <SliderField
            label="Snapshot Space Allocation"
            description={`Min ${minQuotaGiB} GiB • Max ${maxQuotaGiB} GiB`}
            value={quotaSliderGiB}
            min={minQuotaGiB}
            max={maxQuotaGiB}
            step={2}
            showValue
            valueSuffix=" GiB"
            onChange={(val) => void handleQuotaCommit(val)}
          />
        </PanelSectionRow>

        <PanelSectionRow>
          <DropdownItem
            label="Snapshot Compression"
            rgOptions={CODEC_OPTIONS}
            selectedOption={config.compression}
            onChange={(opt) => void handleCompressionChange(String(opt.data))}
          />
        </PanelSectionRow>

        <PanelSectionRow>
          <ButtonItem
            layout="below"
            disabled={busyAction !== null}
            onClick={() => void handleRunBenchmark()}
          >
            <span style={{ display: "inline-flex", alignItems: "center", gap: "6px" }}>
              <FaBolt />
              {busyAction === "benchmark"
                ? "Running 64 MiB Speed Check…"
                : "Check Storage Read/Write Speed"}
            </span>
          </ButtonItem>
        </PanelSectionRow>

        {bench && (
          <PanelSectionRow>
            <div
              style={{
                width: "100%",
                background: "rgba(255,255,255,0.04)",
                borderRadius: "6px",
                padding: "6px 8px",
              }}
            >
              <TimingRow
                label="Sequential Write"
                value={`${bench.write_mb_per_sec.toFixed(0)} MB/s`}
              />
              <TimingRow
                label="Sequential Read"
                value={`${bench.read_mb_per_sec.toFixed(0)} MB/s`}
              />
              <TimingRow
                label="Est. 8 GiB / 16 GiB Resume"
                value={`~${bench.est_8gb_resume_sec.toFixed(1)}s / ~${bench.est_16gb_resume_sec.toFixed(1)}s`}
                highlight
              />
            </div>
          </PanelSectionRow>
        )}
      </PanelSection>

      {/* 4. Developer Options Toggle & Live Diagnostics */}
      <PanelSection title="Advanced">
        <PanelSectionRow>
          <ToggleField
            label="Developer Options"
            description="Show per-stage resume timings, VRAM telemetry & diagnostics"
            checked={devEnabled}
            onChange={(checked) => void handleDevToggle(checked)}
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
                  <FaWrench /> Live Hardware & Layer Diagnostics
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

                {lastOpResult?.timings && (
                  <StageTimingsCard
                    timings={lastOpResult.timings}
                    title={`Last Operation: ${lastOpResult.ok ? "OK" : "ERROR"}`}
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

export default definePlugin(() => ({
  name: "SteamOS Quick Resume",
  titleView: <div className={staticClasses.Title}>Quick Resume</div>,
  content: <QuickResumeContent />,
  icon: <FaBolt />,
  onDismount() {},
}));
