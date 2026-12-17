/**
 * SteamOS Gaming Mode / Big Picture UI Patches for SleepyMachine.
 *
 * IMPORTANT (SteamOS CEF Architecture):
 *   Decky plugins execute inside Steam's hidden `SharedJSContext` window, while the visible
 *   Gaming Mode UI (Home, Library, Game Details page, Play button) lives inside the `SP`
 *   window (`SteamUIStore.WindowStore.GamepadUIMainWindowInstance.BrowserWindow.document`).
 *   All DOM queries, MutationObservers, Play-button relabeling, and Library tile badges MUST
 *   target the `SP` window's Document (plus any open Steam UI popup windows), NOT just `document`!
 *
 * Implements:
 *  1. Game Details (`/library/app/:appid`) live Play -> "🌙 Resume" relabeling + status pill:
 *     - Works via BOTH `routerHook.addPatch("/library/app/:appid")` AND a resilient `SP`-window
 *       route/DOM watcher so Steam UI updates never break it.
 *     - Relabels the primary "Play" button to "🌙 Resume" (or "⏳ Suspending…") with a crisp
 *       Quick Resume cyan accent, and cleanly restores "Play" on resume/discard/unload.
 *     - Displays a floating status pill with suspend timestamp + NVMe size (or live ETA).
 *  2. Library / Home capsule tile badge overlay:
 *     - Overlays `🌙 Suspended` (or `⏳ Suspending…`) pills on matching game tiles inside `SP`.
 */

import { routerHook, toaster } from "@decky/api";
import { Router, afterPatch, findInReactTree } from "@decky/ui";
import { FC, ReactElement, useEffect, useState } from "react";

import { getDashboard, quickSuspendActive } from "./api";
import { RemoteSessionInfo, SnapshotSlot, formatBytes, formatSuspendedTimestamp } from "./types";

type StoreListener = (sessions: Map<string, RemoteSessionInfo>) => void;

class SuspendedSessionStore {
  private sessions = new Map<string, RemoteSessionInfo>();
  private listeners = new Set<StoreListener>();
  private pollTimer: number | null = null;
  private fetching = false;
  public controllerChordEnabled = false;
  public hasRunningGame = false;

  public start(): void {
    if (this.pollTimer !== null) return;
    void this.refresh();
    const tick = () => {
      void this.refresh();
      let fast = false;
      for (const s of this.sessions.values()) {
        if (s.state === "SUSPENDING" || s.state === "RESUMING" || s.bg_compressing) {
          fast = true;
          break;
        }
      }
      this.pollTimer = window.setTimeout(tick, fast ? 750 : 3000);
    };
    this.pollTimer = window.setTimeout(tick, 3000);
  }

  public stop(): void {
    if (this.pollTimer !== null) {
      window.clearTimeout(this.pollTimer);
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

  public updateFromRemoteSessions(
    list: RemoteSessionInfo[] | undefined,
    controllerChordEnabled?: boolean,
    slots?: SnapshotSlot[] | undefined
  ): void {
    const next = new Map<string, RemoteSessionInfo>();
    let running = false;
    for (const s of list ?? []) {
      if (s.state === "RUNNING") {
        running = true;
      }
      if (
        s.app_id &&
        s.app_id !== "0" &&
        (s.state === "SUSPENDED" || s.state === "SUSPENDING" || s.state === "RESUMING")
      ) {
        next.set(String(s.app_id), s);
      }
    }
    // Also surface cold-boot-recoverable NVMe snapshots after a full reboot / shutdown
    // so Steam Library tiles and Game Details "Play" -> "🌙 Resume" work immediately!
    for (const sl of slots ?? []) {
      const aid = String(sl.app_id || "");
      if (!aid || aid === "0" || next.has(aid) || !sl.cold_boot_recoverable) {
        continue;
      }
      next.set(aid, {
        ok: true,
        session_id: sl.slot_id,
        sock_path: "",
        title: sl.title,
        app_id: aid,
        cwd: "",
        pid: 0,
        ns_pid: 2,
        state: "SUSPENDED",
        ipc_socket: "",
        suspended_slot_id: sl.slot_id,
        slot_raw_bytes: sl.raw_bytes,
        slot_compressed_bytes: sl.size_bytes,
        slot_vram_evicted_bytes: sl.vram_evicted_bytes,
        compression_mb_per_sec: 0,
        suspended_at_wall: sl.created_at_wall,
        game_on_microsd: sl.game_on_microsd,
        bg_compressing: false,
        last_error: "",
        persistent_log_path: "",
        thumbnail_data_url: sl.thumbnail_data_url,
        sentinel_pid: 0,
        last_suspend: null,
        last_resume: null,
      });
    }
    this.hasRunningGame = running;
    if (typeof controllerChordEnabled === "boolean") {
      this.controllerChordEnabled = controllerChordEnabled;
    }
    this.sessions = next;
    this.notify();
  }

  public async refresh(): Promise<void> {
    if (this.fetching) return;
    this.fetching = true;
    try {
      const dash = await getDashboard();
      this.updateFromRemoteSessions(
        dash.remote_sessions,
        Boolean(dash.config?.controller_quick_suspend),
        dash.slots?.slots
      );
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
 * Collect all visible Steam Gaming Mode / Big Picture DOM Documents (starting with `SP`).
 */
export function getSteamUIDocuments(): Document[] {
  const docs: Document[] = [];
  const addDoc = (d: Document | null | undefined) => {
    if (d && d.body && !docs.includes(d)) {
      docs.push(d);
    }
  };

  try {
    const winStore =
      (window as any).SteamUIStore?.WindowStore || (Router as any)?.WindowStore;
    addDoc(winStore?.GamepadUIMainWindowInstance?.BrowserWindow?.document);
    addDoc(winStore?.GamepadUIMainWindowInstance?.m_BrowserWindow?.document);
    addDoc(winStore?.MainWindowInstance?.BrowserWindow?.document);
    addDoc(winStore?.MainWindowInstance?.m_BrowserWindow?.document);
    const focused = (window as any).SteamUIStore?.GetFocusedWindowInstance?.();
    addDoc(focused?.BrowserWindow?.document);
    addDoc(focused?.m_BrowserWindow?.document);
    const uiWindows = winStore?.SteamUIWindows;
    if (Array.isArray(uiWindows)) {
      for (const inst of uiWindows) {
        addDoc(inst?.BrowserWindow?.document);
        addDoc(inst?.m_BrowserWindow?.document);
      }
    }
    const instances = winStore?.BrowserWindowInstances;
    if (Array.isArray(instances)) {
      for (const inst of instances) {
        addDoc(inst?.BrowserWindow?.document);
      }
    }
  } catch {
    // Ignore SteamUIStore access errors
  }

  try {
    const pm = (window as any).g_PopupManager;
    addDoc(pm?.GetExistingPopup?.("SP")?.window?.document);
    const mapPopups = pm?.m_mapPopups;
    if (mapPopups && typeof mapPopups.values === "function") {
      for (const pop of mapPopups.values()) {
        addDoc(pop?.window?.document);
      }
    }
    const popups = pm?.GetPopups?.();
    if (Array.isArray(popups)) {
      for (const pop of popups) {
        addDoc(pop?.window?.document);
      }
    }
  } catch {
    // Ignore PopupManager access errors
  }

  addDoc(document);
  return docs;
}

// Tracks the latest AppID reported by `/library/app/:appid` routerHook patch
let routerReportedAppId: string | null = null;
let routerReportedAtMs = 0;

const APP_ROUTE_REGEX = /\/library\/app\/(\d+)/;
const APP_IMG_REGEX = /\/(?:apps|assets|librarycache)\/(\d+)(?:\/|_|\.)/;

/**
 * Resolve the current Steam Gaming Mode pathname from `SteamUIWindowInstance.m_locationPathname`
 * (official Valve GamepadUI property) or the window's location.
 */
function getSteamPathnameForDoc(doc: Document): string {
  try {
    const winStore =
      (window as any).SteamUIStore?.WindowStore || (Router as any)?.WindowStore;
    const candidates = [
      (window as any).SteamUIStore?.GetFocusedWindowInstance?.(),
      winStore?.GamepadUIMainWindowInstance,
      winStore?.MainWindowInstance,
      ...(Array.isArray(winStore?.SteamUIWindows) ? winStore.SteamUIWindows : []),
    ];
    for (const inst of candidates) {
      if (!inst) continue;
      const bdoc = inst.BrowserWindow?.document || inst.m_BrowserWindow?.document;
      if (bdoc === doc && typeof inst.m_locationPathname === "string" && inst.m_locationPathname) {
        return inst.m_locationPathname;
      }
    }
    const mainPath =
      winStore?.GamepadUIMainWindowInstance?.m_locationPathname ||
      winStore?.MainWindowInstance?.m_locationPathname ||
      (window as any).SteamUIStore?.GetFocusedWindowInstance?.()?.m_locationPathname ||
      (Router as any)?.MainWindowBrowserManager?.m_history?.location?.pathname ||
      "";
    if (mainPath) return String(mainPath);
  } catch {
    // Ignore store read errors
  }

  try {
    const loc = doc.defaultView?.location;
    if (loc) return `${loc.pathname || ""} ${loc.hash || ""}`;
  } catch {
    // Ignore cross-frame location errors
  }
  return "";
}

/**
 * Determine which Steam Game Details `/library/app/:appid` is currently displayed in `doc`.
 */
function detectActiveDetailAppId(doc: Document): string | null {
  // 1. Official SteamUIWindowInstance.m_locationPathname & window location
  const pathname = getSteamPathnameForDoc(doc);
  if (pathname) {
    const m = pathname.match(APP_ROUTE_REGEX);
    if (m) return m[1];
    // If Steam explicitly reports we are on a non-app-details route (e.g. /library/home, /library/collections),
    // do not relabel unrelated buttons!
    if (
      pathname.includes("/library/home") ||
      pathname.includes("/library/collections") ||
      pathname.includes("/settings") ||
      pathname.includes("/store")
    ) {
      return null;
    }
  }

  // 2. RouterHook-reported active AppID (works even if m_locationPathname is empty)
  if (routerReportedAppId && Date.now() - routerReportedAtMs < 60_000) {
    return routerReportedAppId;
  }

  // 3. Fallback: inspect large visible hero banner image on the Game Details page
  try {
    const imgs = doc.querySelectorAll<HTMLImageElement>(
      'img[src*="/apps/"], img[src*="/assets/"], img[src*="/librarycache/"]'
    );
    for (const img of Array.from(imgs)) {
      const rect = img.getBoundingClientRect();
      if (rect.width >= 600 && rect.height >= 150 && rect.top >= -120 && rect.top < 350) {
        const m = img.src.match(APP_IMG_REGEX);
        if (m) return m[1];
      }
    }
  } catch {
    // Ignore DOM scan errors
  }

  return null;
}

/**
 * Relabel the primary "Play" action button on the currently displayed Game Details page
 * inside `doc`, or cleanly restore all previously relabeled buttons when `targetLabel` is null.
 *
 * Uses `TreeWalker(SHOW_TEXT)` over `.Focusable`, `button`, and `[role="button"]` elements
 * so it works even with Valve's hashed CSS module class names AND preserves sibling `<svg>` icons!
 */
function syncPlayButtonLabelInDoc(doc: Document, targetLabel: string | null): void {
  if (!targetLabel) {
    doc.querySelectorAll<HTMLElement>("[data-sqr-orig-play]").forEach((el) => {
      const orig = el.dataset.sqrOrigPlay;
      if (orig) {
        // Restore only the matching text node so sibling <svg> icons stay intact
        let restored = false;
        const walker = doc.createTreeWalker(el, NodeFilter.SHOW_TEXT);
        let node: Node | null;
        while ((node = walker.nextNode())) {
          const t = (node.nodeValue || "").trim();
          if (t && (t.includes("Resume") || t.includes("RESUME") || t.includes("Suspending") || t.includes("Resuming"))) {
            node.nodeValue = orig;
            restored = true;
            break;
          }
        }
        if (!restored && el.children.length === 0) {
          el.textContent = orig;
        }
      }
      delete el.dataset.sqrOrigPlay;
    });
    doc.querySelectorAll<HTMLElement>("[data-sqr-play-btn]").forEach((btn) => {
      btn.style.removeProperty("box-shadow");
      btn.style.removeProperty("border");
      delete btn.dataset.sqrPlayBtn;
    });
    return;
  }

  // Match all interactive Steam GamepadUI buttons without relying on un-hashed CSS class prefixes
  const btnCandidates = doc.querySelectorAll<HTMLElement>(
    'button, [role="button"], .Focusable, [class*="appactionbutton_"], [class*="appdetailsplaysection_"]'
  );
  const visitedTextNodes = new Set<Node>();

  btnCandidates.forEach((btn) => {
    // Skip hidden, tiny, or off-screen elements
    const rect = btn.getBoundingClientRect();
    if (rect.width < 55 || rect.height < 26 || rect.width > 520 || rect.height > 120) return;
    if (rect.bottom < 0 || rect.top > (doc.defaultView?.innerHeight || 1200)) return;
    // Skip elements inside Decky's own QAM sidebar (on the far right edge) or modal menus
    const vw = doc.defaultView?.innerWidth || 1280;
    if (rect.left > vw * 0.72) return;

    const walker = doc.createTreeWalker(btn, NodeFilter.SHOW_TEXT);
    let node: Node | null;
    while ((node = walker.nextNode())) {
      if (visitedTextNodes.has(node)) continue;
      visitedTextNodes.add(node);

      const parent = node.parentElement;
      if (!parent) continue;
      const cur = (node.nodeValue || "").trim();
      if (!cur) continue;

      const isPlay = cur === "Play" || cur === "PLAY";
      const alreadyTagged = Boolean(parent.dataset.sqrOrigPlay);
      if (!isPlay && !alreadyTagged) continue;

      // Ensure the whole button's combined text is solely Play / our own replacement (never "Play Next", "Remote Play", etc.)
      const btnText = (btn.textContent || "").trim();
      if (
        !alreadyTagged &&
        btnText !== "Play" &&
        btnText !== "PLAY"
      ) {
        continue;
      }

      if (!alreadyTagged) {
        parent.dataset.sqrOrigPlay = cur;
      }
      const orig = parent.dataset.sqrOrigPlay || "Play";
      const desired = orig === "PLAY" ? targetLabel.toUpperCase() : targetLabel;
      if (node.nodeValue !== desired) {
        node.nodeValue = desired;
      }

      const outerBtn =
        parent.closest<HTMLElement>('button, [role="button"], .Focusable') || btn;
      if (outerBtn && !outerBtn.dataset.sqrPlayBtn) {
        outerBtn.dataset.sqrPlayBtn = "1";
        outerBtn.style.boxShadow = "0 0 0 2px rgba(103, 193, 245, 0.80)";
      }
    }
  });
}

/**
 * Inject or update a DOM-level suspended banner pill inside the SP Game Details view
 * (ensures the suspended badge appears even if React route tree structure changes).
 */
function syncDomDetailBannerInDoc(doc: Document, session: RemoteSessionInfo | undefined): void {
  const existing = doc.querySelectorAll<HTMLElement>("[data-sqr-dom-banner]");
  if (!session) {
    existing.forEach((el) => el.remove());
    return;
  }

  // If the React overlay already rendered inside this doc, avoid duplicating it
  if (doc.querySelector(`[data-sqr-app-banner="${session.app_id}"]`)) {
    existing.forEach((el) => el.remove());
    return;
  }

  const host =
    doc.querySelector<HTMLElement>('[class*="sharedappdetailsheader_"]') ||
    doc.querySelector<HTMLElement>('[class*="appdetails_Container"]') ||
    doc.querySelector<HTMLElement>('[class*="appdetailsplaysection_"]')?.parentElement ||
    doc.body;
  if (!host) return;
  const isBodyFallback = host === doc.body;

  const isSusp = session.state === "SUSPENDING";
  const isRes = session.state === "RESUMING";
  const prog = session.op_progress;
  const bgProg = session.bg_compress_progress;
  const whenStr = formatSuspendedTimestamp(session.suspended_at_wall);
  const sizeStr = session.slot_compressed_bytes > 0 ? formatBytes(session.slot_compressed_bytes) : "";
  const speedVal = prog?.speed_mb_per_sec || prog?.compression_mb_per_sec || 0;
  const speedPart = speedVal >= 1 ? ` • ${speedVal.toFixed(0)} MB/s` : "";
  const etaPart = prog && prog.eta_sec > 0.4 ? ` • ~${Math.ceil(prog.eta_sec)}s left` : "";
  const text =
    isSusp && prog?.active
      ? `⏳ Suspending to disk ${prog.progress_pct}% • ${prog.stage_label}${speedPart}${etaPart}`
      : isRes && prog?.active
        ? `⚡ Resuming from disk ${prog.progress_pct}% • ${prog.stage_label}${speedPart}${etaPart}`
        : session.bg_compressing
          ? `🌙 Suspended on disk • Compressing ${bgProg ? `${bgProg.progress_pct}%` : "…"}${bgProg && bgProg.speed_mb_per_sec > 0 ? ` (${bgProg.speed_mb_per_sec.toFixed(0)} MB/s)` : ""}`
          : `🌙 Suspended on disk • ${whenStr}${sizeStr ? ` • ${sizeStr}` : ""}`;

  let pill = host.querySelector<HTMLElement>(`[data-sqr-dom-banner="${session.app_id}"]`);
  if (!pill) {
    existing.forEach((el) => el.remove());
    const cs = doc.defaultView?.getComputedStyle(host);
    if (cs && cs.position === "static") {
      host.style.position = "relative";
    }
    pill = doc.createElement("div");
    pill.dataset.sqrDomBanner = session.app_id;
    Object.assign(pill.style, {
      position: isBodyFallback ? "fixed" : "absolute",
      top: isBodyFallback ? "52px" : "14px",
      right: "20px",
      zIndex: "60",
      pointerEvents: "none",
      display: "flex",
      alignItems: "center",
      gap: "6px",
      padding: "6px 12px",
      borderRadius: "999px",
      color: "#f0f6fc",
      fontSize: "12px",
      fontWeight: "600",
      boxShadow: "0 4px 14px rgba(0, 0, 0, 0.50)",
      backdropFilter: "blur(6px)",
    });
    host.appendChild(pill);
  }

  pill.textContent = text;
  pill.style.background = isSusp
    ? "rgba(217, 119, 6, 0.92)"
    : isRes
      ? "rgba(2, 132, 199, 0.92)"
      : "rgba(17, 29, 45, 0.90)";
  pill.style.border = isSusp
    ? "1px solid rgba(251, 191, 36, 0.85)"
    : isRes
      ? "1px solid rgba(56, 189, 248, 0.85)"
      : "1px solid rgba(103, 193, 245, 0.70)";
}

/**
 * Overlay `🌙 Suspended` badges on Library / Home game capsule tiles across all Steam UI documents.
 */
function syncLibraryTileBadgesInDoc(doc: Document, sessions: Map<string, RemoteSessionInfo>): void {
  doc.querySelectorAll<HTMLElement>("[data-sqr-tile-badge]").forEach((badge) => {
    const aid = badge.dataset.sqrTileBadge || "";
    const sess = sessions.get(aid);
    if (!sess) {
      badge.remove();
    } else {
      const isSusp = sess.state === "SUSPENDING";
      const isRes = sess.state === "RESUMING";
      badge.textContent = isSusp
        ? `⏳ Suspending ${sess.op_progress?.progress_pct || ""}%`
        : isRes
          ? `⚡ Resuming ${sess.op_progress?.progress_pct || ""}%`
          : "🌙 Suspended";
      badge.style.background = isSusp
        ? "rgba(217, 119, 6, 0.92)"
        : isRes
          ? "rgba(2, 132, 199, 0.92)"
          : "rgba(17, 29, 45, 0.90)";
    }
  });

  if (sessions.size === 0) return;

  const imgs = doc.querySelectorAll<HTMLImageElement>(
    "img[src*='/apps/'], img[src*='/assets/'], img[src*='/librarycache/']"
  );
  imgs.forEach((img) => {
    const m = img.src.match(APP_IMG_REGEX);
    if (!m) return;
    const aid = m[1];
    const sess = sessions.get(aid);
    if (!sess) return;

    const parent = img.parentElement;
    if (!parent || parent.querySelector(`[data-sqr-tile-badge="${aid}"]`)) return;

    // Skip hero banners on the Game Details page & tiny sidebar icons
    if (parent.closest('[class*="sharedappdetailsheader_"]')) return;
    const rect = img.getBoundingClientRect();
    if (rect.width > 0 && (rect.width < 65 || rect.width > 520)) return;

    const cs = doc.defaultView?.getComputedStyle(parent);
    if (cs && cs.position === "static") {
      parent.style.position = "relative";
    }

    const badge = doc.createElement("div");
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

function syncAllSteamUI(sessions: Map<string, RemoteSessionInfo>): void {
  const docs = getSteamUIDocuments();
  for (const doc of docs) {
    syncLibraryTileBadgesInDoc(doc, sessions);
    const activeAppId = detectActiveDetailAppId(doc);
    const sess = activeAppId ? sessions.get(activeAppId) : undefined;
    const label =
      sess?.state === "SUSPENDED"
        ? "🌙 Resume"
        : sess?.state === "SUSPENDING"
          ? `⏳ Suspending (${sess.op_progress?.progress_pct || 5}%)…`
          : sess?.state === "RESUMING"
            ? `⚡ Resuming (${sess.op_progress?.progress_pct || 5}%)…`
            : null;
    syncPlayButtonLabelInDoc(doc, label);
    syncDomDetailBannerInDoc(doc, sess);
  }
}

const SuspendedGamePageOverlay: FC<{ appId: string }> = ({ appId }) => {
  const [session, setSession] = useState<RemoteSessionInfo | undefined>(() =>
    suspendedStore.get(appId)
  );

  useEffect(() => {
    routerReportedAppId = appId;
    routerReportedAtMs = Date.now();
    const unsub = suspendedStore.subscribe((map) => {
      setSession(map.get(appId));
      syncAllSteamUI(map);
    });
    void suspendedStore.refresh();
    return () => {
      unsub();
      if (routerReportedAppId === appId) {
        routerReportedAppId = null;
      }
      syncAllSteamUI(suspendedStore.getAll());
    };
  }, [appId]);

  if (!session) {
    return null;
  }

  const isSuspending = session.state === "SUSPENDING";
  const isResuming = session.state === "RESUMING";
  const prog = session.op_progress;
  const bgProg = session.bg_compress_progress;
  const whenStr = formatSuspendedTimestamp(session.suspended_at_wall);
  const sizeStr = session.slot_compressed_bytes > 0 ? formatBytes(session.slot_compressed_bytes) : "";
  const speedVal = prog?.speed_mb_per_sec || prog?.compression_mb_per_sec || 0;

  return (
    <div
      data-sqr-app-banner={appId}
      style={{
        position: "absolute",
        top: "14px",
        right: "18px",
        zIndex: 60,
        pointerEvents: "none",
        display: "flex",
        alignItems: "center",
        gap: "8px",
        padding: "6px 12px",
        borderRadius: "999px",
        background: isSuspending
          ? "rgba(217, 119, 6, 0.90)"
          : isResuming
            ? "rgba(2, 132, 199, 0.90)"
            : "rgba(17, 29, 45, 0.88)",
        border: isSuspending
          ? "1px solid rgba(251, 191, 36, 0.8)"
          : isResuming
            ? "1px solid rgba(56, 189, 248, 0.85)"
            : "1px solid rgba(103, 193, 245, 0.65)",
        color: "#f0f6fc",
        fontSize: "12px",
        fontWeight: 600,
        boxShadow: "0 4px 14px rgba(0, 0, 0, 0.45)",
        backdropFilter: "blur(6px)",
      }}
    >
      <span>{isSuspending ? "⏳" : isResuming ? "⚡" : "🌙"}</span>
      {(isSuspending || isResuming) && prog?.active ? (
        <span>
          {isSuspending ? "Suspending to disk" : "Resuming from disk"} {prog.progress_pct}% •{" "}
          {prog.stage_label}
          {speedVal >= 1 ? ` • ${speedVal.toFixed(0)} MB/s` : ""}
          {prog.eta_sec > 0.4 ? ` • ~${Math.ceil(prog.eta_sec)}s left` : ""}
        </span>
      ) : (
        <span>
          Suspended on disk • {whenStr}
          {session.bg_compressing
            ? ` • Compressing ${bgProg ? `${bgProg.progress_pct}%` : "…"}`
            : sizeStr
              ? ` • ${sizeStr}`
              : ""}
        </span>
      )}
    </div>
  );
};

let activeRoutePatch: any = null;
let observers: MutationObserver[] = [];
let observedDocs = new Set<Document>();
let storeUnsub: (() => void) | null = null;
let syncDebounce: number | null = null;
let periodicSyncTimer: number | null = null;
let chordPollTimer: number | null = null;
let chordHeldSinceMs = 0;
let chordCooldownUntilMs = 0;

async function triggerControllerQuickSuspend(): Promise<void> {
  chordCooldownUntilMs = Date.now() + 10_000;
  toaster.toast({
    title: "🌙 Quick-Suspend Chord",
    body: "Suspending active game to disk…",
  });
  try {
    const res = await quickSuspendActive(false);
    toaster.toast({
      title: res.ok ? "🌙 Game Suspended" : "Quick-Suspend Notice",
      body: res.message,
    });
    void suspendedStore.refresh();
  } catch (err) {
    toaster.toast({
      title: "Quick-Suspend Error",
      body: String(err),
    });
  }
}

function pollGamepadQuickSuspendChord(): void {
  if (!suspendedStore.controllerChordEnabled || !suspendedStore.hasRunningGame) {
    chordHeldSinceMs = 0;
    return;
  }
  const now = Date.now();
  if (now < chordCooldownUntilMs) {
    chordHeldSinceMs = 0;
    return;
  }
  // Standard W3C Gamepad mapping: L1=4, R1=5, View/Select=8 (works across Steam Deck, Xbox, DualSense)
  let chordActive = false;
  try {
    const docs = getSteamUIDocuments();
    const navs: Navigator[] = [navigator];
    for (const d of docs) {
      if (d.defaultView?.navigator && !navs.includes(d.defaultView.navigator)) {
        navs.push(d.defaultView.navigator);
      }
    }
    for (const nav of navs) {
      const pads = nav.getGamepads ? nav.getGamepads() : [];
      for (const pad of pads) {
        if (!pad || !pad.connected || pad.buttons.length < 9) continue;
        if (pad.buttons[4]?.pressed && pad.buttons[5]?.pressed && pad.buttons[8]?.pressed) {
          chordActive = true;
          break;
        }
      }
      if (chordActive) break;
    }
  } catch {
    chordActive = false;
  }

  if (chordActive) {
    if (chordHeldSinceMs === 0) {
      chordHeldSinceMs = now;
    } else if (now - chordHeldSinceMs >= 350) {
      chordHeldSinceMs = 0;
      void triggerControllerQuickSuspend();
    }
  } else {
    chordHeldSinceMs = 0;
  }
}

function ensureObserversAttached(scheduleSync: () => void): void {
  if (typeof MutationObserver === "undefined") return;
  for (const doc of getSteamUIDocuments()) {
    if (!doc.body || observedDocs.has(doc)) continue;
    try {
      const obs = new MutationObserver(scheduleSync);
      obs.observe(doc.body, { childList: true, subtree: true });
      observers.push(obs);
      observedDocs.add(doc);
    } catch {
      // Ignore documents that cannot be observed
    }
  }
}

export function installSteamPatches(): void {
  suspendedStore.start();

  // 1. Patch `/library/app/:appid` Game Details route defensively (deep AppID search)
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
                const overviewNode = findInReactTree(
                  ret,
                  (x: any) => Boolean(x?.props?.overview?.appid)
                );
                const routeArgAppId =
                  _args?.[0]?.match?.params?.appid ??
                  (props as any)?.computedMatch?.params?.appid;
                const appId = String(
                  overviewNode?.props?.overview?.appid ??
                    ret?.props?.children?.props?.overview?.appid ??
                    ret?.props?.overview?.appid ??
                    routeArgAppId ??
                    ""
                );
                if (!appId || appId === "undefined") return ret;
                routerReportedAppId = appId;
                routerReportedAtMs = Date.now();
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

  // 2. Attach MutationObservers directly to Steam's visible SP window + periodic sync
  const scheduleSync = () => {
    if (syncDebounce !== null) return;
    syncDebounce = window.setTimeout(() => {
      syncDebounce = null;
      ensureObserversAttached(scheduleSync);
      syncAllSteamUI(suspendedStore.getAll());
    }, 180);
  };

  storeUnsub = suspendedStore.subscribe((map) => {
    ensureObserversAttached(scheduleSync);
    syncAllSteamUI(map);
  });

  ensureObserversAttached(scheduleSync);
  periodicSyncTimer = window.setInterval(() => {
    ensureObserversAttached(scheduleSync);
    syncAllSteamUI(suspendedStore.getAll());
  }, 650);
  chordPollTimer = window.setInterval(pollGamepadQuickSuspendChord, 120);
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
  for (const obs of observers) {
    try {
      obs.disconnect();
    } catch {
      // Ignore
    }
  }
  observers = [];
  observedDocs.clear();
  if (storeUnsub) {
    storeUnsub();
    storeUnsub = null;
  }
  if (syncDebounce !== null) {
    window.clearTimeout(syncDebounce);
    syncDebounce = null;
  }
  if (periodicSyncTimer !== null) {
    window.clearInterval(periodicSyncTimer);
    periodicSyncTimer = null;
  }
  if (chordPollTimer !== null) {
    window.clearInterval(chordPollTimer);
    chordPollTimer = null;
  }
  chordHeldSinceMs = 0;
  suspendedStore.stop();
  for (const doc of getSteamUIDocuments()) {
    syncPlayButtonLabelInDoc(doc, null);
    syncDomDetailBannerInDoc(doc, undefined);
    doc.querySelectorAll("[data-sqr-tile-badge]").forEach((el) => el.remove());
  }
}
