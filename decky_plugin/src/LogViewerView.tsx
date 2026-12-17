/**
 * In-Decky Verbose Log Viewer, Error Filter, Copy-to-Clipboard & Diagnostic Report Exporter.
 *
 * Lets users inspect CRIU dump/restore logs, Vulkan layer logs, session logs, and Decky
 * backend logs right inside Gaming Mode QAM — and copy or export a single ready-to-share
 * diagnostic report with 1 click!
 */

import { toaster } from "@decky/api";
import {
  ButtonItem,
  DropdownItem,
  PanelSection,
  PanelSectionRow,
  ToggleField,
} from "@decky/ui";
import { FC, useCallback, useEffect, useMemo, useState } from "react";
import {
  FaArrowLeft,
  FaCopy,
  FaExclamationTriangle,
  FaFileExport,
  FaSync,
  FaTrash,
} from "react-icons/fa";

import {
  clearLogs,
  copyTextToClipboard,
  exportDiagnosticReport,
  listLogs,
  readLog,
  setConfig,
} from "./api";
import { LogListResponse, LogTailResponse, formatBytes } from "./types";

interface LogViewerViewProps {
  onBack: () => void;
}

const CATEGORY_LABELS: Record<string, string> = {
  live_game: "LIVE Game/Vulkan",
  live: "Live Telemetry",
  criu: "CRIU",
  vulkan_game: "Vulkan/Game",
  session: "Session",
  decky: "Decky",
  wrapper: "Wrapper",
  other: "Log",
};

async function copyEverywhere(text: string): Promise<string> {
  // 1. Try browser clipboard API first
  try {
    if (navigator?.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return "Copied to clipboard!";
    }
  } catch {
    // Restricted in Gaming Mode CEF — fall through to host wl-copy / xclip backend
  }

  // 2. Fallback to backend wl-copy / xclip / xsel
  try {
    const res = await copyTextToClipboard(text);
    if (res.ok) {
      return `Copied to clipboard (${res.method})!`;
    }
  } catch {
    // Ignore
  }
  return "Clipboard unavailable in Gaming Mode — use Export Report (saved to Desktop & logs folder).";
}

export const LogViewerView: FC<LogViewerViewProps> = ({ onBack }) => {
  const [logList, setLogList] = useState<LogListResponse | null>(null);
  const [selectedFile, setSelectedFile] = useState<string>("");
  const [onlyErrors, setOnlyErrors] = useState<boolean>(false);
  const [liveLogging, setLiveLogging] = useState<boolean>(false);
  const [autoRefresh, setAutoRefresh] = useState<boolean>(false);
  const [logTail, setLogTail] = useState<LogTailResponse | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [busy, setBusy] = useState<boolean>(false);
  const [lastExportPath, setLastExportPath] = useState<string>("");

  const loadListAndTail = useCallback(
    async (targetFile?: string, filterErr?: boolean, silent?: boolean) => {
      if (!silent) {
        setLoading(true);
      }
      try {
        const listRes = await listLogs();
        setLogList(listRes);
        if (typeof listRes.live_logging === "boolean") {
          setLiveLogging(listRes.live_logging);
        }
        const availNames = new Set(listRes.logs.map((l) => l.name));
        let chosen = targetFile !== undefined ? targetFile : selectedFile;
        if (!chosen || !availNames.has(chosen)) {
          chosen = listRes.logs.length > 0 ? listRes.logs[0].name : "";
        }
        if (chosen !== selectedFile) {
          setSelectedFile(chosen);
        }
        const errFlag = filterErr !== undefined ? filterErr : onlyErrors;
        const tailRes = await readLog(chosen, 300, errFlag);
        setLogTail(tailRes);
      } catch (err) {
        if (!silent) {
          toaster.toast({
            title: "SleepyMachine Logs",
            body: `Failed to read logs: ${String(err)}`,
          });
        }
      } finally {
        if (!silent) {
          setLoading(false);
        }
      }
    },
    [onlyErrors, selectedFile]
  );

  useEffect(() => {
    void loadListAndTail();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (!autoRefresh && !liveLogging) {
      return;
    }
    const timer = window.setInterval(() => {
      void loadListAndTail(selectedFile, onlyErrors, true);
    }, 2000);
    return () => window.clearInterval(timer);
  }, [autoRefresh, liveLogging, loadListAndTail, onlyErrors, selectedFile]);

  const handleToggleLiveLogging = async (enabled: boolean) => {
    setBusy(true);
    try {
      const cfg = await setConfig(null, null, null, null, null, null, enabled);
      setLiveLogging(Boolean(cfg.live_logging));
      if (enabled) {
        setAutoRefresh(true);
      }
      toaster.toast({
        title: enabled ? "Live Logging Enabled" : "Live Logging Disabled",
        body: enabled
          ? "Recording real-time FPS, Vulkan sync/wait states, audio/X11 proxy flow & freeze diagnostics."
          : "Live telemetry paused.",
      });
      await loadListAndTail(selectedFile, onlyErrors, true);
    } catch (err) {
      toaster.toast({ title: "Live Logging Error", body: String(err) });
    } finally {
      setBusy(false);
    }
  };

  const handleClearLogs = async () => {
    setBusy(true);
    try {
      const res = await clearLogs();
      setSelectedFile("");
      setLastExportPath("");
      toaster.toast({
        title: "Logs Cleared",
        body: res.message || `Cleared ${res.removed_files} log file(s).`,
      });
      await loadListAndTail("", onlyErrors, false);
    } catch (err) {
      toaster.toast({ title: "Clear Logs Failed", body: String(err) });
    } finally {
      setBusy(false);
    }
  };

  const handleSelectFile = async (filename: string) => {
    setSelectedFile(filename);
    setLoading(true);
    try {
      const tailRes = await readLog(filename, 250, onlyErrors);
      setLogTail(tailRes);
    } finally {
      setLoading(false);
    }
  };

  const handleToggleErrors = async (checked: boolean) => {
    setOnlyErrors(checked);
    setLoading(true);
    try {
      const tailRes = await readLog(selectedFile, 250, checked);
      setLogTail(tailRes);
    } finally {
      setLoading(false);
    }
  };

  const handleCopyCurrent = async () => {
    if (!logTail?.text) {
      toaster.toast({ title: "Copy Logs", body: "No log lines to copy." });
      return;
    }
    setBusy(true);
    try {
      const header = `=== ${logTail.name} (${logTail.total_lines} lines, ${logTail.error_count} errors/warns) ===\n`;
      const msg = await copyEverywhere(header + logTail.text);
      toaster.toast({ title: "SleepyMachine Logs", body: msg });
    } finally {
      setBusy(false);
    }
  };

  const handleExportReport = async () => {
    setBusy(true);
    try {
      const exp = await exportDiagnosticReport();
      if (exp.ok) {
        setLastExportPath(exp.path);
        const clipMsg = await copyEverywhere(exp.text);
        toaster.toast({
          title: "Diagnostic Report Exported",
          body: `Saved to ${exp.path}. ${clipMsg}`,
        });
      } else {
        toaster.toast({ title: "Export Failed", body: "Could not write diagnostic report." });
      }
    } catch (err) {
      toaster.toast({ title: "Export Error", body: String(err) });
    } finally {
      setBusy(false);
    }
  };

  const fileOptions = useMemo(
    () =>
      (logList?.logs ?? []).map((f) => ({
        data: f.name,
        label: `[${CATEGORY_LABELS[f.category] || "Log"}] ${f.name} (${formatBytes(f.size_bytes)})`,
      })),
    [logList?.logs]
  );

  return (
    <>
      <PanelSection title="Verbose Logs & Crash Reports">
        <PanelSectionRow>
          <ButtonItem layout="below" disabled={busy} onClick={onBack}>
            <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
              <FaArrowLeft /> Back to SleepyMachine
            </div>
          </ButtonItem>
        </PanelSectionRow>

        {logList?.latest_error && (
          <PanelSectionRow>
            <div
              style={{
                width: "100%",
                padding: "7px 9px",
                borderRadius: "6px",
                background: "rgba(239, 68, 68, 0.16)",
                border: "1px solid rgba(239, 68, 68, 0.50)",
                fontSize: "10px",
                color: "#fecaca",
                wordBreak: "break-word",
              }}
            >
              <div style={{ fontWeight: 700, display: "flex", alignItems: "center", gap: "5px" }}>
                <FaExclamationTriangle /> Latest Error Detected
              </div>
              <div style={{ marginTop: "3px", fontFamily: "monospace" }}>
                {logList.latest_error.slice(0, 260)}
              </div>
            </div>
          </PanelSectionRow>
        )}

        <PanelSectionRow>
          <ToggleField
            label="Live Game-State Logging (Verbose)"
            description="Streams FPS, Vulkan sync/wait states, X11/audio proxy flow & automatic freeze/hang snapshots live (auto-refreshes every 2s)"
            checked={liveLogging}
            disabled={busy}
            onChange={(v) => void handleToggleLiveLogging(v)}
          />
        </PanelSectionRow>

        <PanelSectionRow>
          <ButtonItem
            layout="below"
            disabled={busy}
            onClick={() => void handleExportReport()}
          >
            <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
              <FaFileExport /> Export Full Report (Desktop + Copy)
            </div>
          </ButtonItem>
        </PanelSectionRow>

        <PanelSectionRow>
          <ButtonItem
            layout="below"
            disabled={busy || !logTail?.text}
            onClick={() => void handleCopyCurrent()}
          >
            <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
              <FaCopy /> Copy Visible Log to Clipboard
            </div>
          </ButtonItem>
        </PanelSectionRow>

        <PanelSectionRow>
          <ButtonItem
            layout="below"
            disabled={busy}
            onClick={() => void handleClearLogs()}
          >
            <div style={{ display: "flex", alignItems: "center", gap: "6px", color: "#fca5a5" }}>
              <FaTrash /> Clear All Logs (Start Fresh Session)
            </div>
          </ButtonItem>
        </PanelSectionRow>

        {lastExportPath && (
          <PanelSectionRow>
            <div
              style={{
                width: "100%",
                fontSize: "10px",
                color: "#86efac",
                wordBreak: "break-all",
              }}
            >
              Saved report: <code>{lastExportPath}</code>
            </div>
          </PanelSectionRow>
        )}

        {fileOptions.length > 0 && (
          <PanelSectionRow>
            <DropdownItem
              label="Log File"
              rgOptions={fileOptions}
              selectedOption={selectedFile || fileOptions[0]?.data}
              onChange={(opt) => void handleSelectFile(String(opt.data))}
            />
          </PanelSectionRow>
        )}

        <PanelSectionRow>
          <ToggleField
            label="Errors & Warnings Only"
            description={
              logTail
                ? `${logTail.error_count} error/warn line(s) out of ${logTail.total_lines} total`
                : "Filter log lines"
            }
            checked={onlyErrors}
            onChange={(v) => void handleToggleErrors(v)}
          />
        </PanelSectionRow>

        <PanelSectionRow>
          <ButtonItem
            layout="below"
            disabled={loading || busy}
            onClick={() => void loadListAndTail(selectedFile, onlyErrors)}
          >
            <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
              <FaSync /> Refresh Logs
            </div>
          </ButtonItem>
        </PanelSectionRow>
      </PanelSection>

      <PanelSection title={logTail?.name ? `Output: ${logTail.name}` : "Log Output"}>
        <PanelSectionRow>
          <div
            style={{
              width: "100%",
              maxHeight: "340px",
              overflowY: "auto",
              overflowX: "auto",
              padding: "8px",
              borderRadius: "6px",
              background: "rgba(0, 0, 0, 0.55)",
              border: "1px solid rgba(255, 255, 255, 0.14)",
              fontFamily: "monospace",
              fontSize: "9.5px",
              lineHeight: "1.35",
              whiteSpace: "pre-wrap",
              wordBreak: "break-word",
              color: "#e2e8f0",
            }}
          >
            {loading ? (
              <span style={{ color: "#94a3b8" }}>Loading log file…</span>
            ) : !logTail || logTail.lines.length === 0 ? (
              <span style={{ color: "#94a3b8" }}>
                {onlyErrors
                  ? "No error or warning lines found in this log!"
                  : "No log entries yet."}
              </span>
            ) : (
              logTail.lines.map((line, idx) => {
                const lower = line.toLowerCase();
                const isErr =
                  lower.includes("error") ||
                  lower.includes("fatal") ||
                  lower.includes("failed") ||
                  lower.includes("blocked") ||
                  lower.includes("critical") ||
                  lower.includes("stall") ||
                  lower.includes("sigsegv");
                const isWarn = !isErr && lower.includes("warn");
                return (
                  <div
                    key={idx}
                    style={{
                      color: isErr ? "#fca5a5" : isWarn ? "#fde68a" : "#cbd5e1",
                      marginBottom: "2px",
                    }}
                  >
                    {line}
                  </div>
                );
              })
            )}
          </div>
        </PanelSectionRow>

        {logList?.log_dir && (
          <PanelSectionRow>
            <div style={{ fontSize: "10px", color: "#8f98a0", wordBreak: "break-all" }}>
              Persistent log folder: <code>{logList.log_dir}</code>
            </div>
          </PanelSectionRow>
        )}
      </PanelSection>
    </>
  );
};
