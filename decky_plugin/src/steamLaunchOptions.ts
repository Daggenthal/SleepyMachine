/**
 * Live SteamClient.Apps bridge for reading & updating Steam Launch Options in Gaming Mode.
 *
 * Using `SteamClient.Apps.RegisterForAppDetails` and `SteamClient.Apps.SetAppLaunchOptions`
 * applies launch option updates immediately in Steam's memory AND persists them to
 * `localconfig.vdf` with zero Steam restart required.
 */

interface SteamUnregisterable {
  unregister?: () => void;
}

interface SteamAppDetailsLike {
  strLaunchOptions?: string;
}

interface SteamClientAppsLike {
  RegisterForAppDetails?: (
    appId: number,
    callback: (details: SteamAppDetailsLike) => void
  ) => SteamUnregisterable;
  SetAppLaunchOptions?: (appId: number, launchOptions: string) => void;
}

function getSteamApps(): SteamClientAppsLike | null {
  try {
    const sc = (window as unknown as { SteamClient?: { Apps?: SteamClientAppsLike } }).SteamClient;
    return sc?.Apps ?? null;
  } catch {
    return null;
  }
}

export function isSteamLaunchOptionsApiAvailable(): boolean {
  const apps = getSteamApps();
  return Boolean(apps && typeof apps.SetAppLaunchOptions === "function");
}

/**
 * Read the current live `strLaunchOptions` for an AppID directly from Steam's in-memory store.
 * Returns `null` if the SteamClient API is unavailable or times out.
 */
export function getSteamAppLaunchOptions(
  appId: string | number,
  timeoutMs = 1200
): Promise<string | null> {
  const numId = Number(appId);
  if (!Number.isFinite(numId) || numId <= 0) {
    return Promise.resolve(null);
  }

  const apps = getSteamApps();
  if (!apps || typeof apps.RegisterForAppDetails !== "function") {
    return Promise.resolve(null);
  }

  return new Promise<string | null>((resolve) => {
    let settled = false;
    let reg: SteamUnregisterable | null = null;
    let timer: number | null = null;

    const cleanup = () => {
      if (timer !== null) {
        window.clearTimeout(timer);
        timer = null;
      }
      if (reg && typeof reg.unregister === "function") {
        const toUnreg = reg;
        reg = null;
        try {
          toUnreg.unregister?.();
        } catch {
          // Ignore Steam unregister errors
        }
      }
    };

    const finish = (val: string | null) => {
      if (settled) return;
      settled = true;
      // Defer cleanup via microtask so synchronous RegisterForAppDetails callbacks
      // still have `reg` assigned before unregister() runs.
      Promise.resolve().then(cleanup);
      resolve(val);
    };

    timer = window.setTimeout(() => {
      finish(null);
    }, timeoutMs);

    try {
      reg = apps.RegisterForAppDetails!(numId, (details: SteamAppDetailsLike) => {
        const opts = typeof details?.strLaunchOptions === "string" ? details.strLaunchOptions : "";
        finish(opts);
      });
      if (settled) {
        cleanup();
      }
    } catch {
      finish(null);
    }
  });
}

/**
 * Hydrate live `strLaunchOptions` for multiple AppIDs using bounded concurrency so we never
 * stall the Steam UI thread while still seeing edits made in Steam Properties seconds ago.
 */
export async function getSteamAppsLaunchOptionsBatch(
  appIds: string[],
  concurrency = 6,
  timeoutMs = 800
): Promise<Record<string, string>> {
  const result: Record<string, string> = {};
  if (appIds.length === 0) return result;
  const apps = getSteamApps();
  if (!apps || typeof apps.RegisterForAppDetails !== "function") {
    return result;
  }

  let cursor = 0;
  const workers = Array.from({ length: Math.min(concurrency, appIds.length) }, async () => {
    while (cursor < appIds.length) {
      const idx = cursor;
      cursor += 1;
      const aid = appIds[idx];
      const live = await getSteamAppLaunchOptions(aid, timeoutMs);
      if (live !== null) {
        result[aid] = live;
      }
    }
  });

  await Promise.all(workers);
  return result;
}

/**
 * Immediately apply `launchOptions` for an AppID in Steam (live in-memory + persisted).
 */
export function setSteamAppLaunchOptions(
  appId: string | number,
  launchOptions: string
): { ok: boolean; error?: string } {
  const numId = Number(appId);
  if (!Number.isFinite(numId) || numId <= 0) {
    return { ok: false, error: `Invalid AppID: ${String(appId)}` };
  }
  const apps = getSteamApps();
  if (!apps || typeof apps.SetAppLaunchOptions !== "function") {
    return {
      ok: false,
      error: "SteamClient.Apps.SetAppLaunchOptions is unavailable in this environment.",
    };
  }
  try {
    apps.SetAppLaunchOptions(numId, launchOptions);
    return { ok: true };
  } catch (err) {
    return { ok: false, error: String(err) };
  }
}

export interface ApplyVerifyLaunchOptionsResult {
  ok: boolean;
  verified: boolean;
  liveValue: string | null;
  error?: string;
}

/**
 * Apply `desiredLaunchOptions` via `SteamClient.Apps.SetAppLaunchOptions` and poll
 * `RegisterForAppDetails` to verify Steam's in-memory store updated (retrying once if
 * Steam's async IPC lagged or dropped the first write).
 */
export async function applyAndVerifySteamLaunchOptions(
  appId: string | number,
  desiredLaunchOptions: string,
  timeoutMs = 1600
): Promise<ApplyVerifyLaunchOptionsResult> {
  const first = setSteamAppLaunchOptions(appId, desiredLaunchOptions);
  if (!first.ok) {
    return { ok: false, verified: false, liveValue: null, error: first.error };
  }

  const target = desiredLaunchOptions.trim();
  const startedAt = Date.now();
  let retried = false;
  let lastLive: string | null = null;

  while (Date.now() - startedAt < timeoutMs) {
    await new Promise<void>((resolve) => window.setTimeout(resolve, 140));
    lastLive = await getSteamAppLaunchOptions(appId, 450);
    if (lastLive !== null && lastLive.trim() === target) {
      return { ok: true, verified: true, liveValue: lastLive };
    }
    if (!retried && Date.now() - startedAt >= 450) {
      retried = true;
      setSteamAppLaunchOptions(appId, desiredLaunchOptions);
    }
  }

  return {
    ok: true,
    verified: lastLive !== null && lastLive.trim() === target,
    liveValue: lastLive,
  };
}
