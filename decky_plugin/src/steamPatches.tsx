/**
 * SteamOS Gaming Mode / Big Picture UI Patches for SleepyMachine.
 *
 * Implements:
 *  1. `/library/app/:appid` Game Details patch:
 *     - Relabels the primary "Play" button to "Resume" while the game is SUSPENDED on NVMe
 *       (and cleanly restores "Play" on resume, discard, or plugin unload).
 *     - Displays a floating status pill showing exact suspend timestamp ("4m ago • 7:12 PM")
 *       and NVMe snapshot size, or live progress + ETA while SUSPENDING.
 *  2. Library / Home capsule tile badge overlay:
 *     - Overlays a crisp `🌙 Suspended` (or `⏳ Suspending`) pill on suspended game tiles
 *       so users immediately see which games are sleeping on disk across their library.
 */

import { routerHook } from "@decky/api";
import { afterPatch, findInReactTree } from "@decky/ui";
import { FC, ReactElement, useEffect, useState } from "react";

import { getDashboard } from "./api";
import {
  RemoteSessionInfo,
  formatBytes,
  formatSuspendedTimestamp,
} from "./types";

type StoreListener = (sessions: Map<string, RemoteSessionInfo>) => void;

class SuspendedSessionStore {
  private sessions = new Map<string, RemoteSessionInfo>();
  private listeners = new Set<StoreListener>();
  private pollTimer: number | null = null;
  private fetching = false;

  public start(): void {
    if (this.pollTimer !== null) return;
    void this.refresh();
    this.pollTimer = window.setInterval(() => {
      void this.refresh();
    }, 3500);
  }

  public stop(): void {
    if (this.pollTimer !== null) {
      window.clearInterval(this.pollTimer);
      this.pollTimer = null;
    }
    this.sessions.clear();
    this.notify();
  }

  public get(appId: string): RemoteSessionInfo | undefined {
    return this.sessions.get(appId);
  }

  public getAll(): Map<string, RemoteSessionInfo> {
    return this.sessions;
  }

  public subscribe(fn: StoreListener): () => void {
    this.listeners.add(fn);
    fn(this.sessions);
    return () => {
      this.listeners.delete(fn);
    };
  }

  public updateFromRemoteSessions(list: RemoteSessionInfo[] | undefined): void {
    const next = new Map<string, RemoteSessionInfo>();
    for (const s of list ?? []) {
      if (s.app_id && s.app_id !== "0" && (s.state === "SUSPENDED" || s.state === "SUSPENDING")) {
        next.set(String(s.app_id), s);
      }
    }
    this.sessions = next;
    this.notify();
  }

  public async refresh(): Promise<void> {
    if (this.fetching) return;
    this.fetching = true;
    try {
      const dash = await getDashboard();
      this.updateFromRemoteSessions(dash.remote_sessions);
    } catch {
      // Backend temporarily unavailable during reload; keep last known state
    } finally {
      this.fetching = false;
    }
  }

  private notify(): void {
    for (const fn of this.listeners) {
      try {
        fn(this.sessions);
      } catch {
        // Ignore individual subscriber render errors
      }
    }
  }
}

export const suspendedStore = new SuspendedSessionStore();

/**
 * Find and relabel the primary "Play" action button on the currently displayed
 * Steam Game Details page when `targetLabel` is set, or restore original text when null.
 */
function syncPlayButtonLabel(targetLabel: string | null): void {
  const docs: Document[] = [document];
  try {
    const popupMgr = (window as any).SteamUIStore?.WindowStore?.GamepadUIMainWindowInstance?.BrowserWindow?.document;
    if (popupMgr && popupMgr !== document) {
      docs.push(popupMgr);
    }
  } catch {
    // Fallback to current document
  }

  for (const doc of docs) {
    // Restore any previously relabeled nodes if clearing
    if (!targetLabel) {
      doc.querySelectorAll<HTMLElement>("[data-sqr-orig-play]").forEach((el) => {
        const orig = el.dataset.sqrOrigPlay;
        if (orig) {
          el.textContent = orig;
        }
        delete el.dataset.sqrOrigPlay;
      });
      continue;
    }

    // Look inside Steam's Game Details action button containers (`appactionbutton` / `PlayButton`)
    const candidates = doc.querySelectorAll<HTMLElement>(
      '[class*="appactionbutton_"] button, [class*="appactionbutton_"] span, [class*="appactionbutton_"] div, [class*="PlayButton"], [class*="playbutton"]'
    );
    candidates.forEach((el) => {
      if (el.children.length > 0) return;
      const cur = (el.textContent || "").trim();
      if (cur === "Play" || cur === "PLAY" || el.dataset.sqrOrigPlay) {
        if (!el.dataset.sqrOrigPlay) {
          el.dataset.sqrOrigPlay = cur || "Play";
        }
        const desired = cur === "PLAY" ? targetLabel.toUpperCase() : targetLabel;
        if (el.textContent !== desired) {
          el.textContent = desired;
        }
      }
    });
  }
}

const SuspendedGamePageOverlay: FC<{ appId: string }> = ({ appId }) => {
  const [session, setSession] = useState<RemoteSessionInfo | undefined>(() =>
    suspendedStore.get(appId)
  );

  useEffect(() => {
    const unsub = suspendedStore.subscribe((map) => {
      setSession(map.get(appId));
    });
    void suspendedStore.refresh();
    return unsub;
  }, [appId]);

  useEffect(() => {
    const label =
      session?.state === "SUSPENDED"
        ? "Resume"
        : session?.state === "SUSPENDING"
          ? "Suspending…"
          : null;

    syncPlayButtonLabel(label);
    if (!label) {
      return () => syncPlayButtonLabel(null);
    }

    // Re-apply if Steam's React re-renders the action button while staying on the page
    const obs = new MutationObserver(() => {
      syncPlayButtonLabel(label);
    });
    obs.observe(document.body, { childList: true, subtree: true, characterData: true });
    const interval = window.setInterval(() => syncPlayButtonLabel(label), 750);

    return () => {
      obs.disconnect();
      window.clearInterval(interval);
      syncPlayButtonLabel(null);
    };
  }, [session?.state]);

  if (!session) {
    return null;
  }

  const isSuspending = session.state === "SUSPENDING";
  const prog = session.op_progress;
  const whenStr = formatSuspendedTimestamp(session.suspended_at_wall);
  const sizeStr = session.slot_compressed_bytes > 0 ? formatBytes(session.slot_compressed_bytes) : "";

  return (
    <div
      data-sqr-app-banner={appId}
      style={{
        position: "absolute",
        top: "14px",
        right: "18px",
        zIndex: 40,
        pointerEvents: "none",
        display: "flex",
        alignItems: "center",
        gap: "8px",
        padding: "6px 12px",
        borderRadius: "999px",
        background: isSuspending ? "rgba(217, 119, 6, 0.90)" : "rgba(17, 29, 45, 0.88)",
        border: isSuspending
          ? "1px solid rgba(251, 191, 36, 0.8)"
          : "1px solid rgba(103, 193, 245, 0.65)",
        color: "#f0f6fc",
        fontSize: "12px",
        fontWeight: 600,
        boxShadow: "0 4px 14px rgba(0, 0, 0, 0.45)",
        backdropFilter: "blur(6px)",
      }}
    >
      <span>{isSuspending ? "⏳" : "🌙"}</span>
      {isSuspending && prog?.active ? (
        <span>
          Suspending ({prog.stage_index}/{prog.stage_total}): {prog.stage_label}{" "}
          {prog.eta_sec > 0 ? `(~${Math.ceil(prog.eta_sec)}s left)` : ""}
        </span>
      ) : (
        <span>
          Suspended on NVMe • {whenStr}
          {sizeStr ? ` • ${sizeStr}` : ""}
        </span>
      )}
    </div>
  );
};

// Regex matching Steam library capsule image URLs containing `/apps/<appid>/` or `/assets/<appid>/`
const APP_IMG_REGEX = /\/(?:apps|assets)\/(\d+)\//;

function syncLibraryTileBadges(sessions: Map<string, RemoteSessionInfo>): void {
  // Remove stale badges for apps no longer suspended
  document.querySelectorAll<HTMLElement>("[data-sqr-tile-badge]").forEach((badge) => {
    const aid = badge.dataset.sqrTileBadge || "";
    const sess = sessions.get(aid);
    if (!sess) {
      badge.remove();
    } else {
      const isSusp = sess.state === "SUSPENDING";
      badge.textContent = isSusp ? "⏳ Suspending…" : "🌙 Suspended";
      badge.style.background = isSusp ? "rgba(217, 119, 6, 0.92)" : "rgba(17, 29, 45, 0.90)";
    }
  });

  if (sessions.size === 0) return;

  // Overlay a subtle pill badge on matching library capsule tiles
  const imgs = document.querySelectorAll<HTMLImageElement>("img[src*='/apps/'], img[src*='/assets/']");
  imgs.forEach((img) => {
    const m = img.src.match(APP_IMG_REGEX);
    if (!m) return;
    const aid = m[1];
    const sess = sessions.get(aid);
    if (!sess) return;

    const parent = img.parentElement;
    if (!parent || parent.querySelector(`[data-sqr-tile-badge="${aid}"]`)) return;

    // Only decorate actual library capsule tiles (skip tiny 16px/32px sidebar icons)
    const rect = img.getBoundingClientRect();
    if (rect.width > 0 && rect.width < 70) return;

    const cs = window.getComputedStyle(parent);
    if (cs.position === "static") {
      parent.style.position = "relative";
    }

    const badge = document.createElement("div");
    badge.dataset.sqrTileBadge = aid;
    const isSusp = sess.state === "SUSPENDING";
    badge.textContent = isSusp ? "⏳ Suspending…" : "🌙 Suspended";
    Object.assign(badge.style, {
      position: "absolute",
      top: "6px",
      left: "6px",
      zIndex: "25",
      pointerEvents: "none",
      padding: "2px 7px",
      borderRadius: "999px",
      fontSize: "10px",
      fontWeight: "700",
      letterSpacing: "0.02em",
      color: "#f0f6fc",
      background: isSusp ? "rgba(217, 119, 6, 0.92)" : "rgba(17, 29, 45, 0.90)",
      border: "1px solid rgba(103, 193, 245, 0.75)",
      boxShadow: "0 2px 6px rgba(0, 0, 0, 0.55)",
    });
    parent.appendChild(badge);
  });
}

let activeRoutePatch: any = null;
let tileObserver: MutationObserver | null = null;
let tileUnsub: (() => void) | null = null;
let tileDebounce: number | null = null;

export function installSteamPatches(): void {
  suspendedStore.start();

  // 1. Patch `/library/app/:appid` Game Details route defensively
  try {
    activeRoutePatch = routerHook.addPatch(
      "/library/app/:appid",
      (props: { path?: string; children?: ReactElement }) => {
        try {
          const routeNode = findInReactTree(
            props?.children,
            (x: any) => typeof x?.props?.renderFunc === "function"
          );
          if (routeNode?.props?.renderFunc) {
            afterPatch(routeNode.props, "renderFunc", (_args: any[], ret: any) => {
              try {
                const appId = String(
                  ret?.props?.children?.props?.overview?.appid ??
                    ret?.props?.overview?.appid ??
                    window.location.pathname.match(/\/library\/app\/(\d+)/)?.[1] ??
                    ""
                );
                if (!appId || appId === "undefined") return ret;
                const container = findInReactTree(
                  ret,
                  (x: any) => Array.isArray(x?.props?.children) && x?.props?.children.length > 0
                );
                if (container?.props?.children) {
                  const already = container.props.children.some(
                    (c: any) => c?.key === `sqr-overlay-${appId}`
                  );
                  if (!already) {
                    container.props.children.push(
                      <SuspendedGamePageOverlay key={`sqr-overlay-${appId}`} appId={appId} />
                    );
                  }
                }
              } catch {
                // Defensive: never break Steam's Game Details render
              }
              return ret;
            });
          }
        } catch {
          // Ignore Steam UI structure changes gracefully
        }
        return props;
      }
    );
  } catch {
    activeRoutePatch = null;
  }

  // 2. Install Library / Home capsule tile badge observer
  const scheduleSync = () => {
    if (tileDebounce !== null) return;
    tileDebounce = window.setTimeout(() => {
      tileDebounce = null;
      syncLibraryTileBadges(suspendedStore.getAll());
    }, 250);
  };

  tileUnsub = suspendedStore.subscribe(() => {
    syncLibraryTileBadges(suspendedStore.getAll());
  });

  if (typeof MutationObserver !== "undefined" && document.body) {
    tileObserver = new MutationObserver(scheduleSync);
    tileObserver.observe(document.body, { childList: true, subtree: true });
  }
}

export function uninstallSteamPatches(): void {
  if (activeRoutePatch) {
    try {
      routerHook.removePatch("/library/app/:appid", activeRoutePatch);
    } catch {
      // Ignore cleanup errors
    }
    activeRoutePatch = null;
  }
  if (tileObserver) {
    tileObserver.disconnect();
    tileObserver = null;
  }
  if (tileUnsub) {
    tileUnsub();
    tileUnsub = null;
  }
  if (tileDebounce !== null) {
    window.clearTimeout(tileDebounce);
    tileDebounce = null;
  }
  suspendedStore.stop();
  syncPlayButtonLabel(null);
  document.querySelectorAll("[data-sqr-tile-badge]").forEach((el) => el.remove());
}
