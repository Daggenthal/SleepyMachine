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
import {
  ErrorBoundary,
  Focusable,
  Patch,
  Router,
  afterPatch,
  appDetailsClasses,
  basicAppDetailsSectionStylerClasses,
  findInReactTree,
  wrapReactType,
} from "@decky/ui";
import { FC, ReactElement, useEffect, useState } from "react";

import { getDashboard, quickSuspendActive } from "./api";
import {
  ActiveColdResumeInfo,
  RemoteSessionInfo,
  SnapshotSlot,
  buildRestoreToast,
  estimateRestoreDuration,
  formatBytes,
  formatSuspendedTimestamp,
} from "./types";

type StoreListener = (sessions: Map<string, RemoteSessionInfo>) => void;

interface ActiveRestoreToastState {
  startedAtMs: number;
  midpointSent: boolean;
  title: string;
  appId: string;
  isHeavy: boolean;
  vramBytes: number;
  triggeredFromQam: boolean;
}

class SuspendedSessionStore {
  private sessions = new Map<string, RemoteSessionInfo>();
  private activeColdResumes: ActiveColdResumeInfo[] = [];
  private listeners = new Set<StoreListener>();
  private pollTimer: number | null = null;
  private fetching = false;
  private restoreToasts = new Map<string, ActiveRestoreToastState>();
  public controllerChordEnabled = false;
  public hasRunningGame = false;

  public start(): void {
    if (this.pollTimer !== null) return;
    void this.refresh();
    const tick = () => {
      void this.refresh();
      let fast = this.activeColdResumes.length > 0;
      if (!fast) {
        for (const s of this.sessions.values()) {
          if (s.state === "SUSPENDING" || s.state === "RESUMING" || s.bg_compressing) {
            fast = true;
            break;
          }
        }
      }
      this.pollTimer = window.setTimeout(tick, fast ? 750 : 2500);
    };
    this.pollTimer = window.setTimeout(tick, 2500);
  }

  public stop(): void {
    if (this.pollTimer !== null) {
      window.clearTimeout(this.pollTimer);
      this.pollTimer = null;
    }
    this.sessions.clear();
    this.activeColdResumes = [];
    this.restoreToasts.clear();
    this.notify();
  }

  public markRestoreToastShown(
    opKey: string,
    info: { title: string; appId: string; isHeavy: boolean; vramBytes: number }
  ): void {
    this.restoreToasts.set(opKey, {
      startedAtMs: Date.now(),
      midpointSent: false,
      title: info.title,
      appId: info.appId,
      isHeavy: info.isHeavy,
      vramBytes: info.vramBytes,
      triggeredFromQam: true,
    });
  }

  public clearRestoreToast(opKey: string): void {
    this.restoreToasts.delete(opKey);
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
    slots?: SnapshotSlot[] | undefined,
    activeColdResumes?: ActiveColdResumeInfo[] | undefined
  ): void {
    const next = new Map<string, RemoteSessionInfo>();
    const runningAppIds = new Set<string>();
    const liveRestoreKeys = new Set<string>();
    let running = false;
    const nowMs = Date.now();

    for (const s of list ?? []) {
      if (s.state === "RUNNING") {
        running = true;
        if (s.app_id) runningAppIds.add(String(s.app_id));
      }
      if (
        s.app_id &&
        s.app_id !== "0" &&
        (s.state === "SUSPENDED" || s.state === "SUSPENDING" || s.state === "RESUMING")
      ) {
        const est =
          s.restore_estimate ??
          estimateRestoreDuration({
            vramBytes: s.slot_vram_evicted_bytes,
            rawBytes: s.slot_raw_bytes,
            compressedBytes: s.slot_compressed_bytes,
            compression: s.op_progress?.compression_codec || "zstd-fast",
            timings: s.last_suspend?.timings ?? s.last_resume?.timings ?? null,
            isColdBoot: false,
          });
        next.set(String(s.app_id), { ...s, restore_estimate: est });
      }
      if (s.state === "RESUMING" && s.app_id) {
        const opKey = `warm:${s.app_id}`;
        liveRestoreKeys.add(opKey);
        const est = estimateRestoreDuration({
          vramBytes: s.slot_vram_evicted_bytes,
          rawBytes: s.slot_raw_bytes,
          compressedBytes: s.slot_compressed_bytes,
          compression: s.op_progress?.compression_codec || "zstd-fast",
          timings: s.last_suspend?.timings ?? s.last_resume?.timings ?? null,
          isColdBoot: false,
        });
        this.handleActiveRestoreToast(opKey, {
          title: s.title,
          appId: String(s.app_id),
          est,
          stageLabel: s.op_progress?.stage_label || "Restoring memory & GPU VRAM…",
          elapsedSec: s.op_progress?.elapsed_sec ?? 0,
          nowMs,
        });
      }
    }

    // Surface active cold-boot restores (including Steam Play auto-resume!) immediately
    const coldList = activeColdResumes ?? [];
    this.activeColdResumes = coldList;
    for (const cr of coldList) {
      const aid = String(cr.app_id || "");
      if (!aid || aid === "0") continue;
      const opKey = `cold:${cr.slot_id}`;
      liveRestoreKeys.add(opKey);
      const est = {
        min_sec: cr.est_min_sec || 3,
        max_sec: cr.est_max_sec || 6,
        is_heavy: Boolean(cr.is_heavy),
        vram_bytes: cr.vram_bytes || 0,
        raw_bytes: cr.raw_bytes || 0,
        is_cold_boot: true,
      };
      this.handleActiveRestoreToast(opKey, {
        title: cr.title,
        appId: aid,
        est,
        stageLabel: cr.stage_label || "Restoring snapshot & GPU VRAM…",
        elapsedSec: cr.elapsed_sec || 0,
        nowMs,
      });
      next.set(aid, {
        ok: true,
        session_id: cr.slot_id,
        sock_path: "",
        title: cr.title,
        app_id: aid,
        cwd: "",
        pid: cr.pid || 0,
        ns_pid: 2,
        state: "RESUMING",
        ipc_socket: "",
        suspended_slot_id: cr.slot_id,
        slot_raw_bytes: cr.raw_bytes || 0,
        slot_compressed_bytes: cr.compressed_bytes || 0,
        slot_vram_evicted_bytes: cr.vram_bytes || 0,
        compression_mb_per_sec: cr.speed_mb_per_sec || 0,
        suspended_at_wall: cr.started_at_wall || 0,
        game_on_microsd: false,
        bg_compressing: false,
        last_error: "",
        restore_estimate: est,
        op_progress: {
          active: true,
          operation: "resume",
          stage: cr.stage || "decompress",
          stage_label: cr.stage_label || "Restoring from NVMe…",
          stage_index: cr.stage_index || 1,
          stage_total: cr.stage_total || 3,
          started_at: cr.started_at_wall || 0,
          est_total_sec: cr.est_max_sec || 10,
          elapsed_sec: cr.elapsed_sec || 0,
          eta_sec: cr.eta_sec || 0,
          progress_pct: cr.progress_pct || 5,
          vram_bytes: cr.vram_bytes || 0,
          raw_bytes: cr.raw_bytes || 0,
          compressed_bytes: cr.compressed_bytes || 0,
          speed_mb_per_sec: cr.speed_mb_per_sec || 0,
          compression_mb_per_sec: cr.speed_mb_per_sec || 0,
          compression_codec: cr.compression || "zstd-fast",
        },
        persistent_log_path: "",
        sentinel_pid: 0,
        last_suspend: null,
        last_resume: null,
      });
    }

    // Clear finished restores (and notify once when a heavy Steam-Play restore finishes!)
    for (const [opKey, st] of Array.from(this.restoreToasts.entries())) {
      if (liveRestoreKeys.has(opKey)) continue;
      const ageSec = Math.max(1, Math.round((nowMs - st.startedAtMs) / 1000));
      // Keep QAM-registered keys briefly while backend spins up the status file
      if (st.triggeredFromQam && ageSec < 4 && !runningAppIds.has(st.appId)) {
        continue;
      }
      if (!st.triggeredFromQam && st.isHeavy && runningAppIds.has(st.appId)) {
        const vramNote =
          st.vramBytes >= 2.5 * 1024 * 1024 * 1024
            ? " — finishing GPU VRAM flush, controls ready in a moment."
            : "!";
        toaster.toast({
          title: `⚡ ${st.title} Resumed`,
          body: `Restored in ~${ageSec}s${vramNote}`,
          duration: 5000,
        });
      }
      this.restoreToasts.delete(opKey);
    }

    // Also surface cold-boot-recoverable NVMe snapshots after a full reboot / shutdown
    // so Steam Library tiles and Game Details "Play" -> "🌙 Resume" work immediately!
    for (const sl of slots ?? []) {
      const aid = String(sl.app_id || "");
      if (!aid || aid === "0" || next.has(aid) || !sl.cold_boot_recoverable) {
        continue;
      }
      const slotEst =
        sl.restore_estimate ??
        estimateRestoreDuration({
          vramBytes: sl.vram_evicted_bytes,
          rawBytes: sl.raw_bytes,
          compressedBytes: sl.size_bytes,
          compression: sl.compression,
          timings: sl.timings,
          isColdBoot: Boolean(sl.cold_boot_recoverable),
        });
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
        restore_estimate: slotEst,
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

  private handleActiveRestoreToast(
    opKey: string,
    ctx: {
      title: string;
      appId: string;
      est: ReturnType<typeof estimateRestoreDuration>;
      stageLabel: string;
      elapsedSec: number;
      nowMs: number;
    }
  ): void {
    const existing = this.restoreToasts.get(opKey);
    if (!existing) {
      this.restoreToasts.set(opKey, {
        startedAtMs: ctx.nowMs - Math.round(ctx.elapsedSec * 1000),
        midpointSent: false,
        title: ctx.title,
        appId: ctx.appId,
        isHeavy: ctx.est.is_heavy,
        vramBytes: ctx.est.vram_bytes,
        triggeredFromQam: false,
      });
      const toast = buildRestoreToast(ctx.title, ctx.est);
      toaster.toast({
        title: toast.title,
        body: toast.body,
        duration: toast.duration,
      });
      return;
    }
    const elapsed = Math.max(ctx.elapsedSec, (ctx.nowMs - existing.startedAtMs) / 1000);
    if (existing.isHeavy && !existing.midpointSent && elapsed >= 12) {
      existing.midpointSent = true;
      toaster.toast({
        title: `⏳ Still Restoring ${ctx.title}`,
        body: `${ctx.stageLabel} (${Math.round(elapsed)}s elapsed — still working normally, hang tight!)`,
        duration: 7500,
      });
    }
  }

  public async refresh(): Promise<void> {
    if (this.fetching) return;
    this.fetching = true;
    try {
      const dash = await getDashboard();
      this.updateFromRemoteSessions(
        dash.remote_sessions,
        Boolean(dash.config?.controller_quick_suspend),
        dash.slots?.slots,
        dash.active_cold_resumes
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
    try {
      if (d && d.body && !d.defaultView?.closed && !docs.includes(d)) {
        docs.push(d);
      }
    } catch {
      // Ignore detached / cross-origin window access errors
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
function syncPlayButtonLabelInDoc(doc: Document, targetLabel: string | null): HTMLElement | null {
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
    return null;
  }

  // Match all interactive Steam GamepadUI buttons without relying on un-hashed CSS class prefixes
  const btnCandidates = doc.querySelectorAll<HTMLElement>(
    'button, [role="button"], .Focusable, [class*="appactionbutton_"], [class*="appdetailsplaysection_"]'
  );
  const visitedTextNodes = new Set<Node>();
  let matchedOuterBtn: HTMLElement | null = null;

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
      if (outerBtn) {
        if (!outerBtn.dataset.sqrPlayBtn) {
          outerBtn.dataset.sqrPlayBtn = "1";
          outerBtn.style.boxShadow = "0 0 0 2px rgba(103, 193, 245, 0.80)";
        }
        if (!matchedOuterBtn) {
          matchedOuterBtn = outerBtn;
        }
      }
    }
  });
  return matchedOuterBtn;
}

function showThawBreakdownToast(
  session: RemoteSessionInfo,
  est: ReturnType<typeof estimateRestoreDuration>
): void {
  const sizeParts: string[] = [];
  if (est.vram_bytes >= 256 * 1024 * 1024) {
    sizeParts.push(`${formatBytes(est.vram_bytes)} VRAM`);
  }
  if (est.raw_bytes >= 256 * 1024 * 1024) {
    sizeParts.push(`${formatBytes(est.raw_bytes)} state`);
  }
  if (session.slot_compressed_bytes > 0) {
    sizeParts.push(`${formatBytes(session.slot_compressed_bytes)} on disk`);
  }
  const detail = sizeParts.length > 0 ? `${sizeParts.join(" • ")}. ` : "";
  toaster.toast({
    title: est.is_heavy
      ? `⏳ Heavy Thaw Estimate — ${session.title}`
      : `⚡ Thaw Estimate — ${session.title}`,
    body: `${detail}Estimated ~${est.min_sec}–${est.max_sec}s to restore${est.is_heavy ? " & refill GPU VRAM — please wait once resumed." : "."}`,
    duration: est.is_heavy ? 7000 : 4500,
  });
}

function getThawHintPresentation(session: RemoteSessionInfo) {
  const est =
    session.restore_estimate ??
    estimateRestoreDuration({
      vramBytes: session.slot_vram_evicted_bytes,
      rawBytes: session.slot_raw_bytes,
      compressedBytes: session.slot_compressed_bytes,
      compression: session.op_progress?.compression_codec || "zstd-fast",
      timings: session.last_suspend?.timings ?? session.last_resume?.timings ?? null,
      isColdBoot: false,
    });
  const isSusp = session.state === "SUSPENDING";
  const isRes = session.state === "RESUMING";
  const prog = session.op_progress;
  const vramTag =
    est.vram_bytes >= 1024 * 1024 * 1024 ? ` • ${formatBytes(est.vram_bytes)} VRAM` : "";
  const label =
    isRes && prog?.active
      ? `⚡ Resuming ${prog.progress_pct || 5}%${prog.eta_sec > 0.4 ? ` • ~${Math.ceil(prog.eta_sec)}s` : ""}`
      : isSusp && prog?.active
        ? `⏳ Saving ${prog.progress_pct || 5}%`
        : est.is_heavy
          ? `⏳ ~${est.min_sec}–${est.max_sec}s thaw${vramTag}`
          : `⚡ ~${est.min_sec}–${est.max_sec}s thaw`;
  const color = isRes ? "#7dd3fc" : isSusp || est.is_heavy ? "#fde68a" : "#93c5fd";
  return { est, label, color };
}

/**
 * Native controller-focusable thaw-time estimate badge injected into Steam's Game Details
 * React FocusNavTree. Completely transparent with zero background/connector when unfocused,
 * and shows a crisp cyan controller focus highlight + footer legend when navigated to with
 * D-pad / left thumbstick (press A or click to view the full breakdown toast).
 */
const ThawEstimateBadge: FC<{ appId: string; placement?: "playSection" | "inner" }> = ({
  appId,
  placement = "playSection",
}) => {
  const [session, setSession] = useState<RemoteSessionInfo | undefined>(() =>
    suspendedStore.get(appId)
  );
  const [focused, setFocused] = useState(false);

  useEffect(() => {
    const unsub = suspendedStore.subscribe((map) => {
      setSession(map.get(appId));
    });
    return unsub;
  }, [appId]);

  if (!session) return null;
  const { est, label, color } = getThawHintPresentation(session);
  const triggerToast = () => showThawBreakdownToast(session, est);

  return (
    <ErrorBoundary>
      <div
        data-sqr-react-thaw-pill={appId}
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "flex-start",
          padding: placement === "inner" ? "4px 24px 0 24px" : "4px 0 2px 2px",
          margin: 0,
          background: "transparent",
          border: "none",
          boxShadow: "none",
        }}
      >
        <Focusable
          noFocusRing
          onActivate={() => triggerToast()}
          onClick={(ev) => {
            ev.stopPropagation();
            ev.preventDefault();
            triggerToast();
          }}
          onGamepadFocus={() => setFocused(true)}
          onGamepadBlur={() => setFocused(false)}
          onOKActionDescription="Thaw Estimate Details"
          style={{
            display: "inline-flex",
            alignItems: "center",
            gap: "4px",
            padding: focused ? "2px 8px" : "2px 2px",
            margin: 0,
            borderRadius: "6px",
            background: focused ? "rgba(103, 193, 245, 0.18)" : "transparent",
            border: "none",
            outline: focused ? "2px solid rgba(103, 193, 245, 0.92)" : "none",
            boxShadow: focused ? "0 0 10px rgba(103, 193, 245, 0.35)" : "none",
            color,
            fontSize: "11.5px",
            fontWeight: 600,
            lineHeight: 1.25,
            letterSpacing: "0.01em",
            whiteSpace: "nowrap",
            cursor: "pointer",
            userSelect: "none",
            textShadow: "0 1px 4px rgba(0, 0, 0, 0.90)",
            transition: "background 120ms ease, outline-color 120ms ease, padding 120ms ease",
          }}
        >
          <span>{label}</span>
        </Focusable>
      </div>
    </ErrorBoundary>
  );
};

/**
 * Fallback DOM thaw-time hint right below Steam's Play/Resume button.
 * Automatically yields whenever the native controller-focusable React `<ThawEstimateBadge>`
 * is mounted so there are never duplicate indicators.
 */
function syncThawHintButtonInDoc(
  doc: Document,
  session: RemoteSessionInfo | undefined,
  playBtn: HTMLElement | null
): void {
  const existing = doc.querySelectorAll<HTMLElement>("[data-sqr-thaw-pill]");
  if (!session || !playBtn || doc.querySelector(`[data-sqr-react-thaw-pill="${session.app_id}"]`)) {
    existing.forEach((el) => el.remove());
    return;
  }

  const { est, label, color } = getThawHintPresentation(session);

  // Anchor outside Steam's `appactionbutton_` wrapper so Steam's button group styling NEVER
  // renders a grey connector background between Play and our hint!
  const host =
    doc.querySelector<HTMLElement>('[class*="appdetailsplaysection_"]') ||
    playBtn.closest<HTMLElement>('[class*="appdetails_Container"]') ||
    doc.body;
  if (!host) {
    existing.forEach((el) => el.remove());
    return;
  }

  const isBodyFallback = host === doc.body;
  const btnRect = playBtn.getBoundingClientRect();
  if (btnRect.width <= 0 || btnRect.height <= 0) {
    existing.forEach((el) => el.remove());
    return;
  }
  const hostRect = isBodyFallback
    ? { left: 0, top: 0 }
    : host.getBoundingClientRect();

  let pill = host.querySelector<HTMLDivElement>(`[data-sqr-thaw-pill="${session.app_id}"]`);
  if (!pill) {
    existing.forEach((el) => el.remove());
    if (!isBodyFallback) {
      const cs = doc.defaultView?.getComputedStyle(host);
      if (cs && cs.position === "static") {
        host.style.position = "relative";
      }
    }
    pill = doc.createElement("div");
    pill.setAttribute("role", "note");
    pill.dataset.sqrThawPill = session.app_id;
    Object.assign(pill.style, {
      position: isBodyFallback ? "fixed" : "absolute",
      zIndex: "55",
      display: "inline-flex",
      alignItems: "center",
      gap: "4px",
      padding: "0",
      margin: "0",
      background: "transparent",
      backgroundColor: "transparent",
      border: "none",
      boxShadow: "none",
      outline: "none",
      fontSize: "11.5px",
      fontWeight: "600",
      lineHeight: "1.2",
      letterSpacing: "0.01em",
      whiteSpace: "nowrap",
      cursor: "pointer",
      pointerEvents: "auto",
      userSelect: "none",
      textShadow: "0 1px 4px rgba(0, 0, 0, 0.90)",
    });
    host.appendChild(pill);
  }

  // Position cleanly right beneath the Play/Resume button with zero grey background or overlap
  pill.style.left = `${Math.max(0, Math.round(btnRect.left - hostRect.left + 2))}px`;
  pill.style.top = `${Math.round(btnRect.bottom - hostRect.top + 4)}px`;

  // Clicking/tapping pops a breakdown toast with VRAM / state / thaw estimate details
  pill.onclick = (ev) => {
    ev.stopPropagation();
    ev.preventDefault();
    showThawBreakdownToast(session, est);
  };

  pill.title = `SleepyMachine estimated thaw time (~${est.min_sec}–${est.max_sec}s)`;
  if (pill.textContent !== label) {
    pill.textContent = label;
  }
  pill.style.color = color;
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
  const thawHintPart = session.restore_estimate
    ? ` • ~${session.restore_estimate.min_sec}–${session.restore_estimate.max_sec}s thaw`
    : "";
  const text =
    isSusp && prog?.active
      ? `⏳ Suspending to disk ${prog.progress_pct}% • ${prog.stage_label}${speedPart}${etaPart}`
      : isRes && prog?.active
        ? `⚡ Resuming from disk ${prog.progress_pct}% • ${prog.stage_label}${speedPart}${etaPart}`
        : session.bg_compressing
          ? `🌙 Suspended on disk • Compressing ${bgProg ? `${bgProg.progress_pct}%` : "…"}${bgProg && bgProg.speed_mb_per_sec > 0 ? ` (${bgProg.speed_mb_per_sec.toFixed(0)} MB/s)` : ""}`
          : `🌙 Suspended on disk • ${whenStr}${sizeStr ? ` • ${sizeStr}` : ""}${thawHintPart}`;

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

let isSyncingDom = false;
let hasInjectedUi = false;

function syncAllSteamUI(sessions: Map<string, RemoteSessionInfo>): void {
  if (isSyncingDom) return;
  if (sessions.size === 0 && !hasInjectedUi) {
    return;
  }
  isSyncingDom = true;
  try {
    const docs = getSteamUIDocuments();
    let anyInjected = false;
    for (const doc of docs) {
      try {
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
        const playBtn = syncPlayButtonLabelInDoc(doc, label);
        syncThawHintButtonInDoc(doc, sess, playBtn);
        syncDomDetailBannerInDoc(doc, sess);
        if (
          sessions.size > 0 ||
          doc.querySelector("[data-sqr-orig-play], [data-sqr-thaw-pill], [data-sqr-dom-banner], [data-sqr-tile-badge]")
        ) {
          anyInjected = true;
        }
      } catch {
        // Never allow a single detached Steam popup Document to break SharedJSContext
      }
    }
    hasInjectedUi = anyInjected;
  } finally {
    isSyncingDom = false;
  }
}

let activeRoutePatch: any = null;
let activeReactPatches: Patch[] = [];
const patchedReactTargets = new WeakSet<object>();
const wrappedFcCache = new WeakMap<Function, Function>();
let observers: Array<{ doc: Document; obs: MutationObserver }> = [];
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
  // Prune observers attached to closed/detached Steam UI popup windows
  observers = observers.filter(({ doc, obs }) => {
    try {
      if (!doc.body || doc.defaultView?.closed) {
        obs.disconnect();
        observedDocs.delete(doc);
        return false;
      }
      return true;
    } catch {
      try {
        obs.disconnect();
      } catch {
        // Ignore
      }
      observedDocs.delete(doc);
      return false;
    }
  });

  for (const doc of getSteamUIDocuments()) {
    if (!doc.body || observedDocs.has(doc)) continue;
    try {
      const obs = new MutationObserver(() => {
        if (!isSyncingDom && (suspendedStore.getAll().size > 0 || hasInjectedUi)) {
          scheduleSync();
        }
      });
      obs.observe(doc.body, { childList: true, subtree: true });
      observers.push({ doc, obs });
      observedDocs.add(doc);
    } catch {
      // Ignore documents that cannot be observed
    }
  }
}

function hasClassName(node: any, cls: string | undefined): boolean {
  if (!cls || typeof node?.props?.className !== "string") return false;
  return node.props.className.includes(cls);
}

function spliceThawBadgeIntoNode(
  container: any,
  appId: string,
  placement: "playSection" | "inner",
  insertIdx?: number
): boolean {
  const children = container?.props?.children;
  if (!Array.isArray(children) || Object.isFrozen(children)) return false;
  const badgeKey = `sqr-thaw-badge-${appId}`;
  if (children.some((c: any) => c?.key === badgeKey)) return true;
  const el = <ThawEstimateBadge key={badgeKey} appId={appId} placement={placement} />;
  if (typeof insertIdx === "number" && insertIdx >= 0 && insertIdx <= children.length) {
    children.splice(insertIdx, 0, el);
  } else {
    children.push(el);
  }
  return true;
}

function patchReactComponentRenderOnce(
  element: any,
  onRender: (args: any[], ret: any) => any
): boolean {
  if (!element || !element.type) return false;
  try {
    // 1. Class component (prototype.render)
    if (typeof element.type === "function" && typeof element.type.prototype?.render === "function") {
      const proto = element.type.prototype;
      if (patchedReactTargets.has(proto)) return true;
      patchedReactTargets.add(proto);
      activeReactPatches.push(afterPatch(proto, "render", onRender));
      return true;
    }
    // 2. React.memo / forwardRef object wrapping a function or class component
    if (typeof element.type === "object") {
      if (typeof element.type.type === "function" && typeof element.type.type.prototype?.render === "function") {
        const proto = element.type.type.prototype;
        if (patchedReactTargets.has(proto)) return true;
        patchedReactTargets.add(proto);
        activeReactPatches.push(afterPatch(proto, "render", onRender));
        return true;
      }
      if (typeof element.type.type === "function") {
        const wrapped = wrapReactType(element);
        if (wrapped && typeof wrapped.type === "function") {
          if (patchedReactTargets.has(wrapped)) return true;
          patchedReactTargets.add(wrapped);
          activeReactPatches.push(afterPatch(wrapped, "type", onRender));
          return true;
        }
      }
    }
    // 3. Plain function component: cache a stable wrapper per component function (no remounting)
    if (typeof element.type === "function") {
      const origFn = element.type as Function;
      let stableWrapper = wrappedFcCache.get(origFn);
      if (!stableWrapper) {
        stableWrapper = function (this: any, ...fnArgs: any[]) {
          const ret = origFn.apply(this, fnArgs);
          return onRender(fnArgs, ret);
        };
        Object.assign(stableWrapper, origFn);
        wrappedFcCache.set(origFn, stableWrapper);
      }
      if (!Object.isFrozen(element)) {
        element.type = stableWrapper;
        return true;
      }
    }
  } catch {
    // Defensive: never throw inside Steam's render pipeline
  }
  return false;
}

function injectThawBadgeInPlaySectionOrInner(retTree: any, appId: string): boolean {
  if (!retTree || !appId || appId === "undefined") return false;
  // Prefer placing right inside PlaySection directly beneath ActionRow (Play/Resume button)
  const playSectionCls = basicAppDetailsSectionStylerClasses?.PlaySection;
  const actionRowCls = basicAppDetailsSectionStylerClasses?.ActionRow;
  if (playSectionCls) {
    const playSection = findInReactTree(
      retTree,
      (x: any) => hasClassName(x, playSectionCls) && Array.isArray(x?.props?.children)
    );
    if (playSection) {
      const actionIdx = actionRowCls
        ? playSection.props.children.findIndex((c: any) => hasClassName(c, actionRowCls))
        : -1;
      return spliceThawBadgeIntoNode(
        playSection,
        appId,
        "playSection",
        actionIdx >= 0 ? actionIdx + 1 : playSection.props.children.length
      );
    }
  }

  // Otherwise locate InnerContainer and either patch its OverviewPanel child or place cleanly at index 1
  const innerCls = appDetailsClasses?.InnerContainer;
  if (innerCls) {
    const inner = findInReactTree(
      retTree,
      (x: any) => hasClassName(x, innerCls) && Array.isArray(x?.props?.children)
    );
    if (inner) {
      // Check if an OverviewPanel child inside InnerContainer can mount directly inside PlaySection
      const overviewPanelCls = appDetailsClasses?.AppDetailsOverviewPanel;
      const panelChild = findInReactTree(
        inner,
        (x: any) =>
          x !== inner &&
          (hasClassName(x, overviewPanelCls) ||
            (x?.props?.overview?.appid && x?.props?.details))
      );
      if (panelChild && patchReactComponentRenderOnce(panelChild, (pArgs, pRet) => {
        try {
          const pAppId = String(pArgs?.[0]?.overview?.appid ?? routerReportedAppId ?? appId ?? "");
          if (pAppId && pAppId !== "undefined") {
            injectThawBadgeInPlaySectionOrInner(pRet, pAppId);
          }
        } catch {
          // Ignore defensive patch errors
        }
        return pRet;
      })) {
        return true;
      }
      return spliceThawBadgeIntoNode(inner, appId, "inner", Math.min(1, inner.props.children.length));
    }
  }
  return false;
}

export function installSteamPatches(): void {
  suspendedStore.start();

  // 1. Patch `/library/app/:appid` Game Details route cleanly & idempotently to mount
  //    a native controller-focusable `<ThawEstimateBadge>` inside Steam's GamepadNavTree.
  try {
    activeRoutePatch = routerHook.addPatch(
      "/library/app/:appid",
      (props: { path?: string; children?: ReactElement }) => {
        try {
          const routeNode = findInReactTree(
            props?.children,
            (x: any) => typeof x?.props?.renderFunc === "function"
          );
          if (routeNode?.props && !patchedReactTargets.has(routeNode.props)) {
            patchedReactTargets.add(routeNode.props);
            activeReactPatches.push(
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
                  if (appId && appId !== "undefined") {
                    routerReportedAppId = appId;
                    routerReportedAtMs = Date.now();
                    // Try mounting directly if already expanded, otherwise patch AppDetails render once
                    if (!injectThawBadgeInPlaySectionOrInner(ret, appId) && overviewNode) {
                      patchReactComponentRenderOnce(overviewNode, (oArgs, oRet) => {
                        try {
                          const oAppId = String(
                            oArgs?.[0]?.overview?.appid ??
                              routerReportedAppId ??
                              appId ??
                              ""
                          );
                          if (oAppId && oAppId !== "undefined") {
                            injectThawBadgeInPlaySectionOrInner(oRet, oAppId);
                          }
                        } catch {
                          // Never break Steam's Game Details render
                        }
                        return oRet;
                      });
                    }
                  }
                } catch {
                  // Defensive: never break Steam's Game Details render
                }
                return ret;
              })
            );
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
    }, 300);
  };

  storeUnsub = suspendedStore.subscribe((map) => {
    ensureObserversAttached(scheduleSync);
    syncAllSteamUI(map);
  });

  ensureObserversAttached(scheduleSync);
  periodicSyncTimer = window.setInterval(() => {
    ensureObserversAttached(scheduleSync);
    syncAllSteamUI(suspendedStore.getAll());
  }, 1500);
  chordPollTimer = window.setInterval(pollGamepadQuickSuspendChord, 150);
}

export function uninstallSteamPatches(): void {
  for (const p of activeReactPatches) {
    try {
      p.unpatch();
    } catch {
      // Ignore already-unpatched targets
    }
  }
  activeReactPatches = [];
  if (activeRoutePatch) {
    try {
      routerHook.removePatch("/library/app/:appid", activeRoutePatch);
    } catch {
      // Ignore cleanup errors
    }
    activeRoutePatch = null;
  }
  for (const { obs } of observers) {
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
  isSyncingDom = true;
  try {
    for (const doc of getSteamUIDocuments()) {
      try {
        syncPlayButtonLabelInDoc(doc, null);
        syncThawHintButtonInDoc(doc, undefined, null);
        syncDomDetailBannerInDoc(doc, undefined);
        doc.querySelectorAll("[data-sqr-tile-badge], [data-sqr-thaw-pill]").forEach((el) => el.remove());
      } catch {
        // Ignore cleanup errors on detached docs
      }
    }
  } finally {
    isSyncingDom = false;
    hasInjectedUi = false;
  }
}
