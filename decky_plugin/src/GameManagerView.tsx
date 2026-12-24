/**
 * Decky QAM Game Library Selector & Safe Launch-Option Manager.
 *
 * Lets users browse installed Steam games, filter by compatibility (Supported, Enabled,
 * All, Unsupported / Anti-Cheat), and toggle SleepyMachine Quick Resume ON/OFF with
 * automatic non-destructive Steam Launch Options management and Before/After backups.
 */

import { toaster } from "@decky/api";
import {
  ButtonItem,
  DropdownItem,
  PanelSection,
  PanelSectionRow,
  TextField,
  ToggleField,
} from "@decky/ui";
import { FC, useCallback, useEffect, useMemo, useState } from "react";
import {
  FaArrowLeft,
  FaCheckCircle,
  FaExclamationTriangle,
  FaHdd,
  FaShieldAlt,
  FaSync,
  FaUndo,
} from "react-icons/fa";

import {
  getInstalledGames,
  prepareDisableGame,
  prepareEnableGame,
  rollbackLaunchRecord,
} from "./api";
import {
  applyAndVerifySteamLaunchOptions,
  getSteamAppLaunchOptions,
  getSteamAppsLaunchOptionsBatch,
  isSteamLaunchOptionsApiAvailable,
} from "./steamLaunchOptions";
import { GameFilterMode, InstalledGamesResponse, InstalledSteamGame } from "./types";

interface GameManagerViewProps {
  onBack: () => void;
}

const Pill: FC<{ text: string; bg: string; border: string; color: string }> = ({
  text,
  bg,
  border,
  color,
}) => (
  <span
    style={{
      display: "inline-flex",
      alignItems: "center",
      padding: "1px 6px",
      borderRadius: "999px",
      fontSize: "10px",
      fontWeight: 600,
      background: bg,
      border: `1px solid ${border}`,
      color,
      whiteSpace: "nowrap",
    }}
  >
    {text}
  </span>
);

const LaunchOptionsPreview: FC<{ game: InstalledSteamGame }> = ({ game }) => {
  const beforeText =
    game.saved_before_launch_options !== null
      ? game.saved_before_launch_options
      : game.enabled
        ? ""
        : game.current_launch_options;
  const activeText = game.current_launch_options || game.saved_after_launch_options || "";

  return (
    <div
      style={{
        width: "100%",
        marginTop: "4px",
        padding: "6px 8px",
        borderRadius: "6px",
        background: "rgba(0, 0, 0, 0.28)",
        border: "1px solid rgba(255, 255, 255, 0.12)",
        fontSize: "10px",
        fontFamily: "monospace",
        wordBreak: "break-all",
        color: "#cbd5e1",
      }}
    >
      <div>
        <span style={{ color: "#93c5fd", fontWeight: 700 }}>Before (saved): </span>
        <span>{beforeText.trim() ? beforeText : "(empty)"}</span>
      </div>
      <div style={{ marginTop: "3px" }}>
        <span style={{ color: "#86efac", fontWeight: 700 }}>
          {game.enabled ? "Active (Steam): " : "Last After: "}
        </span>
        <span>{activeText.trim() ? activeText : "(empty)"}</span>
      </div>
    </div>
  );
};

export const GameManagerView: FC<GameManagerViewProps> = ({ onBack }) => {
  const [data, setData] = useState<InstalledGamesResponse | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [rescanning, setRescanning] = useState<boolean>(false);
  const [busyAppIds, setBusyAppIds] = useState<Record<string, boolean>>({});
  const [bulkBusy, setBulkBusy] = useState<"__all__" | "__repair__" | null>(null);
  const [filterMode, setFilterMode] = useState<GameFilterMode>("supported");
  const [searchQuery, setSearchQuery] = useState<string>("");
  const [showLaunchDetails, setShowLaunchDetails] = useState<boolean>(false);

  const anyBusy = bulkBusy !== null || Object.keys(busyAppIds).length > 0;
  const steamApiReady = isSteamLaunchOptionsApiAvailable();

  const loadGames = useCallback(async (forceRescan = false, hydrateLive = true) => {
    if (forceRescan) {
      setRescanning(true);
    }
    try {
      const initial = await getInstalledGames(forceRescan, null);
      setData(initial);
      setLoading(false);

      if (hydrateLive && initial.games.length > 0) {
        const appIds = initial.games.map((g) => g.app_id);
        const liveMap = await getSteamAppsLaunchOptionsBatch(appIds);
        if (Object.keys(liveMap).length > 0) {
          const synced = await getInstalledGames(false, liveMap);
          setData(synced);
        }
      }
    } catch (err) {
      toaster.toast({
        title: "SleepyMachine Library Scan",
        body: `Failed to scan installed games: ${String(err)}`,
      });
    } finally {
      setLoading(false);
      setRescanning(false);
    }
  }, []);

  useEffect(() => {
    void loadGames(false, true);
  }, [loadGames]);

  const handleToggleGame = async (game: InstalledSteamGame, nextEnabled: boolean) => {
    if (bulkBusy !== null || busyAppIds[game.app_id]) return;

    if (nextEnabled && !game.supported) {
      toaster.toast({
        title: "Blocked by Anti-Cheat Guard",
        body: game.support_reason || "This game is blocked to protect your account.",
      });
      return;
    }

    setBusyAppIds((prev) => ({ ...prev, [game.app_id]: true }));
    try {
      // Always read the freshest in-memory launch options directly from Steam before mutating
      const liveOpts = await getSteamAppLaunchOptions(game.app_id);
      const currentOpts = liveOpts !== null ? liveOpts : game.current_launch_options;
      let verifiedLive: string | null = null;

      if (nextEnabled) {
        const res = await prepareEnableGame(game.app_id, currentOpts, game.title);
        if (!res.ok || res.after_launch_options === undefined) {
          toaster.toast({
            title: res.blocked_anticheat ? "Anti-Cheat Protection" : "Enable Failed",
            body: res.message,
          });
          return;
        }

        const apply = await applyAndVerifySteamLaunchOptions(game.app_id, res.after_launch_options);
        if (!apply.ok) {
          await rollbackLaunchRecord(game.app_id, res.previous_record ?? null);
          toaster.toast({
            title: "Steam Launch Options Error",
            body: apply.error || "Could not update launch options in Steam.",
          });
          return;
        }
        verifiedLive = apply.verified ? res.after_launch_options : apply.liveValue;

        toaster.toast({
          title: "✅ Quick Resume Enabled",
          body: apply.verified
            ? res.message
            : `${res.message} (Steam is still syncing launch options.)`,
        });
      } else {
        const res = await prepareDisableGame(game.app_id, currentOpts, game.title);
        if (!res.ok || res.restored_launch_options === undefined) {
          toaster.toast({
            title: "Disable Failed",
            body: res.message,
          });
          return;
        }

        const apply = await applyAndVerifySteamLaunchOptions(
          game.app_id,
          res.restored_launch_options
        );
        // Never roll back a disable to enabled=true! Keeping enabled=false in the ledger
        // guarantees `sleepymachine-wrap` bypasses the game immediately even if Steam lagged.
        verifiedLive = apply.verified ? res.restored_launch_options : apply.liveValue;

        if (!apply.ok || !apply.verified) {
          toaster.toast({
            title: "Quick Resume Disabled (Bypass Active)",
            body:
              apply.error ||
              "Game will launch directly without SleepyMachine. Tap 'Remove Stale Wrapper' if Steam still shows it.",
          });
        } else {
          toaster.toast({
            title: "Restored Launch Options",
            body: res.message,
          });
        }
      }

      const singleMap: Record<string, string> = {};
      if (verifiedLive !== null) {
        singleMap[game.app_id] = verifiedLive;
      }
      const updated = await getInstalledGames(
        false,
        Object.keys(singleMap).length ? singleMap : null
      );
      setData(updated);
    } catch (err) {
      toaster.toast({
        title: "Launch Options Error",
        body: String(err),
      });
    } finally {
      setBusyAppIds((prev) => {
        const next = { ...prev };
        delete next[game.app_id];
        return next;
      });
    }
  };

  const handleDisableAll = async () => {
    if (!data || anyBusy) return;
    const enabledGames = data.games.filter((g) => g.enabled || g.has_wrapper_in_steam);
    if (enabledGames.length === 0) return;

    setBulkBusy("__all__");
    let restoredCount = 0;
    let bypassedCount = 0;
    let failedCount = 0;
    try {
      for (const game of enabledGames) {
        const liveOpts = await getSteamAppLaunchOptions(game.app_id);
        const currentOpts = liveOpts !== null ? liveOpts : game.current_launch_options;
        const res = await prepareDisableGame(game.app_id, currentOpts, game.title);
        if (!res.ok || res.restored_launch_options === undefined) {
          failedCount += 1;
          continue;
        }
        const apply = await applyAndVerifySteamLaunchOptions(
          game.app_id,
          res.restored_launch_options
        );
        if (!apply.ok || !apply.verified) {
          bypassedCount += 1;
        } else {
          restoredCount += 1;
        }
      }
      toaster.toast({
        title: "Launch Options Restored",
        body:
          failedCount === 0 && bypassedCount === 0
            ? `Disabled Quick Resume on ${restoredCount} game(s) and restored original options.`
            : `Restored ${restoredCount} game(s); ${bypassedCount} disabled via wrapper bypass; ${failedCount} failed.`,
      });
      await loadGames(false, true);
    } finally {
      setBulkBusy(null);
    }
  };

  const staleGames = useMemo(
    () => (data?.games ?? []).filter((g) => g.stale_wrapper_path && g.supported),
    [data?.games]
  );

  const staleBypassedCount = useMemo(
    () => (data?.games ?? []).filter((g) => !g.enabled && g.has_wrapper_in_steam).length,
    [data?.games]
  );

  const handleRepairStalePaths = async () => {
    if (!data || anyBusy || staleGames.length === 0) return;
    setBulkBusy("__repair__");
    let repairedCount = 0;
    let failedCount = 0;
    try {
      for (const game of staleGames) {
        const liveOpts = await getSteamAppLaunchOptions(game.app_id);
        const currentOpts = liveOpts !== null ? liveOpts : game.current_launch_options;
        const res = await prepareEnableGame(game.app_id, currentOpts, game.title);
        if (!res.ok || res.after_launch_options === undefined) {
          failedCount += 1;
          continue;
        }
        const apply = await applyAndVerifySteamLaunchOptions(game.app_id, res.after_launch_options);
        if (!apply.ok) {
          await rollbackLaunchRecord(game.app_id, res.previous_record ?? null);
          failedCount += 1;
        } else {
          repairedCount += 1;
        }
      }
      toaster.toast({
        title: "Wrapper Paths Updated",
        body:
          failedCount === 0
            ? `Updated SleepyMachine launch path on ${repairedCount} game(s).`
            : `Updated ${repairedCount} game(s); ${failedCount} failed.`,
      });
      await loadGames(false, true);
    } finally {
      setBulkBusy(null);
    }
  };

  const counts = data?.counts ?? { total: 0, supported: 0, enabled: 0, unsupported: 0 };

  const filterOptions = useMemo(
    () => [
      { data: "supported", label: `Supported Only (${counts.supported})` },
      { data: "enabled", label: `Selected / Enabled (${counts.enabled})` },
      { data: "all", label: `All Installed (${counts.total})` },
      { data: "unsupported", label: `Unsupported / Anti-Cheat (${counts.unsupported})` },
    ],
    [counts.enabled, counts.supported, counts.total, counts.unsupported]
  );

  const filteredGames = useMemo(() => {
    const games = data?.games ?? [];
    const q = searchQuery.trim().toLowerCase();
    return games.filter((g) => {
      if (filterMode === "supported" && !g.supported) return false;
      if (filterMode === "enabled" && !g.enabled) return false;
      if (filterMode === "unsupported" && g.supported) return false;
      if (q) {
        const matchTitle = g.title.toLowerCase().includes(q);
        const matchId = g.app_id.includes(q);
        const matchVendor = g.anticheat_vendors.some((v) => v.toLowerCase().includes(q));
        if (!matchTitle && !matchId && !matchVendor) return false;
      }
      return true;
    });
  }, [data?.games, filterMode, searchQuery]);

  return (
    <>
      <PanelSection title="Manage Quick Resume Games">
        <PanelSectionRow>
          <ButtonItem layout="below" disabled={anyBusy} onClick={onBack}>
            <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
              <FaArrowLeft /> Back to SleepyMachine
            </div>
          </ButtonItem>
        </PanelSectionRow>

        <PanelSectionRow>
          <div
            style={{
              width: "100%",
              padding: "7px 9px",
              borderRadius: "6px",
              background: "rgba(59, 130, 246, 0.12)",
              border: "1px solid rgba(96, 165, 250, 0.35)",
              fontSize: "11px",
              color: "#dbeafe",
            }}
          >
            <div style={{ display: "flex", alignItems: "center", gap: "6px", fontWeight: 700 }}>
              <FaShieldAlt color="#60a5fa" /> Anti-Cheat Safe Auto-Launch
            </div>
            <div style={{ marginTop: "3px", color: "#cbd5e1" }}>
              Select supported games below — launching them normally in Steam automatically enables
              Quick Resume. Existing custom launch options are saved (Before &amp; After) and
              preserved when toggling off.
            </div>
            <div style={{ display: "flex", flexWrap: "wrap", gap: "5px", marginTop: "6px" }}>
              <Pill
                text={`${counts.enabled} Enabled`}
                bg="rgba(34, 197, 94, 0.18)"
                border="rgba(74, 222, 128, 0.45)"
                color="#86efac"
              />
              <Pill
                text={`${counts.supported} Supported`}
                bg="rgba(59, 130, 246, 0.18)"
                border="rgba(96, 165, 250, 0.45)"
                color="#93c5fd"
              />
              <Pill
                text={`${counts.unsupported} Blocked`}
                bg="rgba(239, 68, 68, 0.18)"
                border="rgba(248, 113, 113, 0.45)"
                color="#fca5a5"
              />
            </div>
          </div>
        </PanelSectionRow>

        {data && !data.wrapper_exists && (
          <PanelSectionRow>
            <div
              style={{
                width: "100%",
                padding: "7px 9px",
                borderRadius: "6px",
                background: "rgba(239, 68, 68, 0.16)",
                border: "1px solid rgba(239, 68, 68, 0.55)",
                fontSize: "11px",
                color: "#fecaca",
              }}
            >
              <div style={{ fontWeight: 700, display: "flex", alignItems: "center", gap: "5px" }}>
                <FaExclamationTriangle /> Wrapper Script Not Found
              </div>
              <div style={{ marginTop: "2px", wordBreak: "break-all" }}>
                Expected at <code>{data.wrapper_path}</code>. Re-package the plugin or verify the
                repo path.
              </div>
            </div>
          </PanelSectionRow>
        )}

        {staleGames.length > 0 && (
          <>
            <PanelSectionRow>
              <div
                style={{
                  width: "100%",
                  padding: "7px 9px",
                  borderRadius: "6px",
                  background: "rgba(245, 158, 11, 0.16)",
                  border: "1px solid rgba(251, 191, 36, 0.55)",
                  fontSize: "11px",
                  color: "#fde68a",
                }}
              >
                <div style={{ fontWeight: 700, display: "flex", alignItems: "center", gap: "5px" }}>
                  <FaExclamationTriangle /> {staleGames.length} Game(s) Have Outdated Wrapper Paths
                </div>
                <div style={{ marginTop: "2px", color: "#e5e7eb" }}>
                  Steam Launch Options point to a moved/missing wrapper script (which causes silent
                  launch failures). Tap below to update them automatically.
                </div>
              </div>
            </PanelSectionRow>
            <PanelSectionRow>
              <ButtonItem
                layout="below"
                disabled={anyBusy}
                onClick={() => void handleRepairStalePaths()}
              >
                <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                  <FaSync />{" "}
                  {bulkBusy === "__repair__"
                    ? "Updating Paths…"
                    : `Repair ${staleGames.length} Outdated Wrapper Path(s)`}
                </div>
              </ButtonItem>
            </PanelSectionRow>
          </>
        )}

        {!steamApiReady && (
          <PanelSectionRow>
            <div
              style={{
                width: "100%",
                padding: "6px 8px",
                borderRadius: "6px",
                background: "rgba(245, 158, 11, 0.15)",
                border: "1px solid rgba(245, 158, 11, 0.45)",
                fontSize: "11px",
                color: "#fde68a",
              }}
            >
              SteamClient Launch Options API not detected (normal outside Gaming Mode).
            </div>
          </PanelSectionRow>
        )}

        <PanelSectionRow>
          <DropdownItem
            label="Filter Games"
            rgOptions={filterOptions}
            selectedOption={filterMode}
            onChange={(opt) => setFilterMode(opt.data as GameFilterMode)}
          />
        </PanelSectionRow>

        <PanelSectionRow>
          <TextField
            label="Search Library"
            placeholder="Filter by game title, AppID, or anti-cheat…"
            value={searchQuery}
            bShowClearAction={true}
            onChange={(e) => setSearchQuery(e.target.value)}
          />
        </PanelSectionRow>

        <PanelSectionRow>
          <ToggleField
            label="Show Saved Launch Options"
            description="Inspect saved Before & After launch options per game"
            checked={showLaunchDetails}
            onChange={setShowLaunchDetails}
          />
        </PanelSectionRow>

        <PanelSectionRow>
          <ButtonItem
            layout="below"
            disabled={rescanning || anyBusy}
            onClick={() => void loadGames(true, true)}
          >
            <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
              <FaSync /> {rescanning ? "Scanning Steam Libraries…" : "Rescan Installed Games"}
            </div>
          </ButtonItem>
        </PanelSectionRow>
      </PanelSection>

      <PanelSection title={`Games (${filteredGames.length})`}>
        {loading ? (
          <PanelSectionRow>
            <div style={{ fontSize: "12px", color: "#b8bcbf" }}>
              Scanning Steam libraries &amp; checking Anti-Cheat signatures…
            </div>
          </PanelSectionRow>
        ) : filteredGames.length === 0 ? (
          <PanelSectionRow>
            <div style={{ fontSize: "12px", color: "#8f98a0" }}>
              {counts.total === 0
                ? "No installed Steam games found in your Steam library folders."
                : "No games match the current filter or search query."}
            </div>
          </PanelSectionRow>
        ) : (
          filteredGames.map((game) => {
            const isBusy = Boolean(busyAppIds[game.app_id]) || bulkBusy !== null;
            const vendorLabel =
              game.anticheat_vendors.length > 0
                ? game.anticheat_vendors.slice(0, 2).join(", ")
                : game.support_status === "unavailable"
                  ? "Drive Unmounted"
                  : "Anti-Cheat";

            const storageLabel = game.game_on_microsd
              ? "MicroSD"
              : game.game_media_type === "nvme"
                ? "NVMe"
                : game.game_media_type.toUpperCase();

            const descText = game.supported
              ? game.enabled
                ? game.has_custom_options
                  ? "Quick Resume active • Custom options preserved"
                  : "Quick Resume active • Launch normally in Steam"
                : game.game_on_microsd
                  ? "Supported • MicroSD install (snapshots save to NVMe)"
                  : "Supported • Ready for Quick Resume"
              : game.support_reason;

            return (
              <div
                key={game.app_id}
                style={{
                  width: "100%",
                  marginBottom: "8px",
                  paddingBottom: "6px",
                  borderBottom: "1px solid rgba(255, 255, 255, 0.08)",
                }}
              >
                <PanelSectionRow>
                  <ToggleField
                    label={game.title}
                    description={descText}
                    checked={game.supported ? game.enabled : false}
                    disabled={!game.supported || isBusy}
                    onChange={(checked) => void handleToggleGame(game, checked)}
                  />
                </PanelSectionRow>

                <PanelSectionRow>
                  <div style={{ width: "100%", marginTop: "-6px" }}>
                    <div style={{ display: "flex", flexWrap: "wrap", gap: "4px", alignItems: "center" }}>
                      {game.supported ? (
                        <Pill
                          text="Supported"
                          bg="rgba(34, 197, 94, 0.16)"
                          border="rgba(74, 222, 128, 0.45)"
                          color="#86efac"
                        />
                      ) : (
                        <Pill
                          text={`Blocked: ${vendorLabel}`}
                          bg="rgba(239, 68, 68, 0.18)"
                          border="rgba(248, 113, 113, 0.50)"
                          color="#fca5a5"
                        />
                      )}

                      <Pill
                        text={storageLabel}
                        bg={
                          game.game_on_microsd
                            ? "rgba(245, 158, 11, 0.16)"
                            : "rgba(148, 163, 184, 0.14)"
                        }
                        border={
                          game.game_on_microsd
                            ? "rgba(251, 191, 36, 0.45)"
                            : "rgba(148, 163, 184, 0.30)"
                        }
                        color={game.game_on_microsd ? "#fde68a" : "#cbd5e1"}
                      />

                      {game.stale_wrapper_path && (
                        <Pill
                          text="Outdated Path"
                          bg="rgba(245, 158, 11, 0.22)"
                          border="rgba(251, 191, 36, 0.65)"
                          color="#fde68a"
                        />
                      )}

                      {game.supported && !game.enabled && game.has_wrapper_in_steam && (
                        <Pill
                          text="Wrapper Bypassed in Steam"
                          bg="rgba(245, 158, 11, 0.20)"
                          border="rgba(251, 191, 36, 0.60)"
                          color="#fde68a"
                        />
                      )}

                      {game.has_custom_options && (
                        <Pill
                          text="Custom Options Saved"
                          bg="rgba(59, 130, 246, 0.16)"
                          border="rgba(96, 165, 250, 0.45)"
                          color="#93c5fd"
                        />
                      )}

                      <span style={{ fontSize: "10px", color: "#8f98a0", marginLeft: "auto" }}>
                        <FaHdd style={{ marginRight: "3px", verticalAlign: "middle" }} />
                        AppID {game.app_id}
                      </span>
                    </div>

                    {!game.supported && game.has_wrapper_in_steam && (
                      <div style={{ marginTop: "6px" }}>
                        <ButtonItem
                          layout="below"
                          disabled={isBusy}
                          onClick={() => void handleToggleGame(game, false)}
                        >
                          <div
                            style={{
                              display: "flex",
                              alignItems: "center",
                              gap: "6px",
                              color: "#fca5a5",
                            }}
                          >
                            <FaShieldAlt /> Remove Wrapper (Anti-Cheat Safety)
                          </div>
                        </ButtonItem>
                      </div>
                    )}

                    {game.supported && !game.enabled && game.has_wrapper_in_steam && (
                      <div style={{ marginTop: "6px" }}>
                        <ButtonItem
                          layout="below"
                          disabled={isBusy}
                          onClick={() => void handleToggleGame(game, false)}
                        >
                          <div
                            style={{
                              display: "flex",
                              alignItems: "center",
                              gap: "6px",
                              color: "#fde68a",
                            }}
                          >
                            <FaUndo /> Remove Stale Wrapper from Steam
                          </div>
                        </ButtonItem>
                      </div>
                    )}

                    {showLaunchDetails && <LaunchOptionsPreview game={game} />}
                  </div>
                </PanelSectionRow>
              </div>
            );
          })
        )}

        {(counts.enabled > 0 || staleBypassedCount > 0) && (
          <PanelSectionRow>
            <ButtonItem
              layout="below"
              disabled={anyBusy}
              onClick={() => void handleDisableAll()}
            >
              <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                <FaUndo />{" "}
                {bulkBusy === "__all__"
                  ? "Restoring Original Launch Options…"
                  : `Disable All & Restore Original Options (${counts.enabled + staleBypassedCount})`}
              </div>
            </ButtonItem>
          </PanelSectionRow>
        )}

        {data?.ledger_path && showLaunchDetails && (
          <PanelSectionRow>
            <div style={{ fontSize: "10px", color: "#8f98a0", wordBreak: "break-all" }}>
              <FaCheckCircle style={{ marginRight: "4px", verticalAlign: "middle" }} />
              Saved ledger: <code>~/.local/share/steam-quick-resume/managed_launch_options.json</code>
            </div>
          </PanelSectionRow>
        )}
      </PanelSection>
    </>
  );
};
