"""Steam library discovery, compatibility scanning, and safe launch-option management.

Provides:
  1. Pure-stdlib Valve VDF / ACF parser (`libraryfolders.vdf`, `appmanifest_*.acf`,
     `localconfig.vdf`) with zero external dependencies.
  2. Installed Steam game enumeration across all Steam library folders (Internal NVMe,
     MicroSD, extra drives), filtering out Steam runtimes/Proton tools.
  3. Per-game Anti-Cheat / compatibility evaluation (`AntiCheatGuard`) + storage type
     detection (`inspect_storage`) with fast mtime-aware caching.
  4. Non-destructive launch-option composition & surgical removal (`compose_launch_options`,
     `strip_sleepymachine_wrapper`) backed by a persistent Before & After JSON ledger
     (`managed_launch_options.json`) so existing custom launch options are never clobbered.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .anticheat_guard import AntiCheatGuard, GuardrailVerdict
from .storage_manager import inspect_storage

# Known Steam internal tools / Proton / Linux Runtime AppIDs to hide from game selector.
STEAM_TOOL_APPIDS = {
    "228980",   # Steamworks Common Redistributables
    "250820",   # SteamVR
    "858280",   # Proton 3.7
    "961940",   # Proton 3.16
    "1054830",  # Proton 4.2
    "1070560",  # Steam Linux Runtime 1.0 (scout)
    "1113280",  # Proton 4.11
    "1245040",  # Proton 5.0
    "1391110",  # Steam Linux Runtime 2.0 (soldier)
    "1420170",  # Proton 5.13
    "1493710",  # Proton Experimental
    "1580130",  # Proton 6.3
    "1628350",  # Steam Linux Runtime 3.0 (sniper)
    "1826330",  # Proton EasyAntiCheat Runtime
    "1887720",  # Proton 7.0
    "2180100",  # Proton Hotfix
    "2348590",  # Proton 8.0
    "2805730",  # Proton 9.0
    "3658110",  # Proton 10.0 / 11.0
    "1161040",  # Proton BattlEye Runtime
}

_STEAM_TOOL_NAME_PREFIXES = (
    "proton ",
    "steam linux runtime",
    "steamworks common redistributables",
    "steamvr",
)

# Matches standalone `%command%` token surrounded by start/end or whitespace.
_COMMAND_TOKEN_RE = re.compile(r"(?<!\S)%command%(?!\S)")

# Matches a SleepyMachine wrapper invocation (optional `python3`, optional quotes, path ending
# in `sleepymachine-wrap` or `sleepymachine_wrap.py`).
_WRAPPER_INVOCATION_RE = re.compile(
    r"(?<!\S)"
    r"(?:(?:python3?(?:\.\d+)?)\s+)?"
    r"(?:"
    r"\"[^\"]*(?:sleepymachine-wrap|sleepymachine_wrap\.py)\""
    r"|'[^']*(?:sleepymachine-wrap|sleepymachine_wrap\.py)'"
    r"|[^\s\"']*(?:sleepymachine-wrap|sleepymachine_wrap\.py)"
    r")"
    r"(?!\S)"
)


def parse_vdf(text: str) -> Dict[str, Any]:
    """Iterative parser for Valve KeyValues (VDF / ACF) text files.

    Handles quoted strings with `\"` / `\\` escapes, `//` line comments, nested blocks,
    and duplicate section merging without recursion depth issues.
    """
    n = len(text)
    i = 0
    root: Dict[str, Any] = {}
    stack: List[Dict[str, Any]] = [root]
    pending_key: Optional[str] = None

    while i < n:
        ch = text[i]
        # Skip whitespace
        if ch in " \t\r\n":
            i += 1
            continue
        # Skip // comments
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            nl = text.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            continue
        # Open nested object
        if ch == "{":
            i += 1
            parent = stack[-1]
            key = pending_key if pending_key is not None else ""
            pending_key = None
            existing = parent.get(key)
            if isinstance(existing, dict):
                child = existing
            else:
                child = {}
                parent[key] = child
            stack.append(child)
            continue
        # Close nested object
        if ch == "}":
            i += 1
            pending_key = None
            if len(stack) > 1:
                stack.pop()
            continue

        # Parse quoted or unquoted token
        if ch == '"':
            i += 1
            buf: List[str] = []
            while i < n:
                c = text[i]
                if c == "\\" and i + 1 < n:
                    nxt = text[i + 1]
                    if nxt in ('"', "\\"):
                        buf.append(nxt)
                    elif nxt == "n":
                        buf.append("\n")
                    elif nxt == "t":
                        buf.append("\t")
                    else:
                        buf.append(nxt)
                    i += 2
                elif c == '"':
                    i += 1
                    break
                else:
                    buf.append(c)
                    i += 1
            token = "".join(buf)
        else:
            start = i
            while i < n and text[i] not in ' \t\r\n{}"':
                i += 1
            token = text[start:i]

        if pending_key is None:
            pending_key = token
        else:
            stack[-1][pending_key] = token
            pending_key = None

    return root


def vdf_get_ci(node: Any, *keys: str) -> Any:
    """Case-insensitive nested key lookup inside a parsed VDF dictionary."""
    cur = node
    for target in keys:
        if not isinstance(cur, dict):
            return None
        if target in cur:
            cur = cur[target]
            continue
        low = target.lower()
        found = None
        for k, v in cur.items():
            if k.lower() == low:
                found = v
                break
        if found is None:
            return None
        cur = found
    return cur


def _maybe_chown_to_user_home(path: Path, user_home: Optional[Path]) -> None:
    """When Decky runs as root, preserve normal user ownership on files written under user_home."""
    if os.geteuid() != 0 or user_home is None:
        return
    try:
        st = user_home.stat()
        os.chown(path, st.st_uid, st.st_gid)
    except OSError:
        pass


def resolve_user_home(user_home: Optional[Path] = None) -> Path:
    if user_home is not None:
        return Path(user_home)
    env_home = os.environ.get("DECKY_USER_HOME")
    if env_home:
        return Path(env_home)
    return Path.home()


def find_steam_roots(user_home: Optional[Path] = None) -> List[Path]:
    """Return existing deduplicated Steam root directories for the target user."""
    home = resolve_user_home(user_home)
    env_override = os.environ.get("STEAM_QUICK_RESUME_STEAM_ROOT")
    candidates: List[Path] = []
    if env_override:
        candidates.append(Path(env_override))
    candidates.extend(
        [
            home / ".local" / "share" / "Steam",
            home / ".steam" / "steam",
            home / ".steam" / "root",
            home / ".var" / "app" / "com.valvesoftware.Steam" / ".local" / "share" / "Steam",
        ]
    )
    roots: List[Path] = []
    seen: set[str] = set()
    for cand in candidates:
        if not cand.exists():
            continue
        try:
            key = str(cand.resolve())
        except OSError:
            key = str(cand)
        if key not in seen:
            seen.add(key)
            roots.append(cand)
    return roots


def discover_library_folders(steam_root: Path) -> List[Path]:
    """Return all Steam library root directories (including NVMe & MicroSD libraries)."""
    libraries: List[Path] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        if not p.exists():
            return
        try:
            key = str(p.resolve())
        except OSError:
            key = str(p)
        if key not in seen:
            seen.add(key)
            libraries.append(p)

    _add(steam_root)

    vdf_path = steam_root / "steamapps" / "libraryfolders.vdf"
    if not vdf_path.is_file():
        vdf_path = steam_root / "config" / "libraryfolders.vdf"
    if vdf_path.is_file():
        try:
            parsed = parse_vdf(vdf_path.read_text(encoding="utf-8", errors="replace"))
            section = vdf_get_ci(parsed, "libraryfolders") or vdf_get_ci(parsed, "LibraryFolders")
            if isinstance(section, dict):
                for key, val in section.items():
                    if not str(key).isdigit():
                        continue
                    if isinstance(val, dict):
                        raw_path = vdf_get_ci(val, "path")
                        if isinstance(raw_path, str) and raw_path.strip():
                            _add(Path(raw_path.strip()))
                    elif isinstance(val, str) and val.strip():
                        _add(Path(val.strip()))
        except OSError:
            pass

    return libraries


def read_localconfig_launch_options(steam_root: Path) -> Dict[str, str]:
    """Read `LaunchOptions` per AppID from the most recently updated `localconfig.vdf`."""
    userdata = steam_root / "userdata"
    if not userdata.is_dir():
        return {}

    candidates: List[Tuple[float, Path]] = []
    for account_dir in userdata.iterdir():
        if not account_dir.is_dir() or not account_dir.name.isdigit():
            continue
        if account_dir.name == "0":
            continue
        cfg = account_dir / "config" / "localconfig.vdf"
        if cfg.is_file():
            try:
                candidates.append((cfg.stat().st_mtime, cfg))
            except OSError:
                continue

    if not candidates:
        return {}

    candidates.sort(key=lambda item: item[0], reverse=True)
    _, latest_cfg = candidates[0]

    try:
        parsed = parse_vdf(latest_cfg.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return {}

    apps_node = vdf_get_ci(parsed, "UserLocalConfigStore", "Software", "Valve", "Steam", "apps")
    if not isinstance(apps_node, dict):
        return {}

    result: Dict[str, str] = {}
    for app_id, app_data in apps_node.items():
        if not isinstance(app_data, dict):
            continue
        opts = vdf_get_ci(app_data, "LaunchOptions")
        if isinstance(opts, str):
            result[str(app_id)] = opts
    return result


def is_steam_tool_or_runtime(app_id: str, name: str) -> bool:
    """Return True for Proton, Steam Linux Runtime, Steamworks Redistributables, etc."""
    if str(app_id) in STEAM_TOOL_APPIDS:
        return True
    low = name.strip().lower()
    if any(low.startswith(prefix) for prefix in _STEAM_TOOL_NAME_PREFIXES):
        return True
    if "proton" in low and ("runtime" in low or "experimental" in low or "hotfix" in low):
        return True
    return False


def resolve_wrapper_path(
    plugin_dir: Optional[Path] = None,
    user_home: Optional[Path] = None,
) -> str:
    """Locate the `sleepymachine-wrap` executable across dev checkout & Decky ZIP installs."""
    env_wrap = os.environ.get("SLEEPYMACHINE_WRAP_PATH")
    if env_wrap and Path(env_wrap).is_file():
        return str(Path(env_wrap).resolve())

    home = resolve_user_home(user_home)

    # 1. Check build-time wrapper path hint packaged into the Decky ZIP
    if plugin_dir is not None:
        hint_file = plugin_dir / "wrapper_path.txt"
        if hint_file.is_file():
            try:
                hint = hint_file.read_text(encoding="utf-8").strip()
                if hint and Path(hint).is_file():
                    return hint
            except OSError:
                pass

    # 2. Check standard dev & installed paths
    candidates: List[Path] = []
    if plugin_dir is not None:
        candidates.append(plugin_dir.parent / "scripts" / "sleepymachine-wrap")
        candidates.append(plugin_dir / "bin" / "sleepymachine-wrap")

    # Repo relative to this module (daemon/src/quick_resume_daemon/steam_library.py)
    module_repo_wrap = Path(__file__).resolve().parents[3] / "scripts" / "sleepymachine-wrap"
    candidates.append(module_repo_wrap)

    candidates.extend(
        [
            home / ".local" / "bin" / "sleepymachine-wrap",
            Path("/usr/local/bin/sleepymachine-wrap"),
            home / "Documents" / "SleepyMachine" / "scripts" / "sleepymachine-wrap",
            home / "Documents" / "VMTest" / "scripts" / "sleepymachine-wrap",
        ]
    )

    for cand in candidates:
        if cand.is_file():
            return str(cand)

    which_path = shutil.which("sleepymachine-wrap")
    if which_path:
        return which_path

    # Fall back to hint text even if currently unmounted/missing, or bare binary name
    if plugin_dir is not None:
        hint_file = plugin_dir / "wrapper_path.txt"
        if hint_file.is_file():
            try:
                hint = hint_file.read_text(encoding="utf-8").strip()
                if hint:
                    return hint
            except OSError:
                pass

    return "sleepymachine-wrap"


def _format_wrapper_token(wrapper_path: str) -> str:
    """Quote wrapper path only if it contains whitespace or shell metacharacters."""
    if not wrapper_path:
        return "sleepymachine-wrap"
    if any(ch.isspace() or ch in "\"'\\$`;&|<>()" for ch in wrapper_path):
        return shlex.quote(wrapper_path)
    return wrapper_path


def has_sleepymachine_wrapper(launch_options: str) -> bool:
    """Return True if the Steam Launch Options string already invokes sleepymachine-wrap."""
    return bool(_WRAPPER_INVOCATION_RE.search(launch_options or ""))


def extract_wrapper_path(launch_options: str) -> Optional[str]:
    """Extract the `sleepymachine-wrap` path from a Steam Launch Options string, if present."""
    m = _WRAPPER_INVOCATION_RE.search(launch_options or "")
    if not m:
        return None
    token = m.group(0).strip()
    # Strip optional leading `python3 ` prefix
    token = re.sub(r"^python3?(?:\.\d+)?\s+", "", token).strip()
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ("'", '"'):
        token = token[1:-1]
    return token or None


def is_wrapper_path_stale(launch_options: str, active_wrapper_path: Optional[str] = None) -> bool:
    """Return True if `launch_options` invokes a missing or moved `sleepymachine-wrap` path."""
    embedded = extract_wrapper_path(launch_options)
    if not embedded:
        return False
    # Bare binary name resolved via PATH
    if "/" not in embedded:
        return shutil.which(embedded) is None
    embedded_path = Path(embedded)
    if not embedded_path.is_file():
        return True
    if active_wrapper_path and "/" in active_wrapper_path:
        active_path = Path(active_wrapper_path)
        if active_path.is_file():
            try:
                if embedded_path.resolve() != active_path.resolve():
                    return True
            except OSError:
                return embedded != active_wrapper_path
    return False


def _collapse_spaces(text: str) -> str:
    return re.sub(r"\s{2,}", " ", text).strip()


def strip_sleepymachine_wrapper(
    current: str,
    saved_before: Optional[str] = None,
    saved_after: Optional[str] = None,
) -> str:
    """Surgically remove ONLY SleepyMachine's wrapper from `current` launch options.

    - If `current` matches `saved_after`, restores `saved_before` verbatim (bit-exact).
    - If the user edited their launch options *after* enabling SleepyMachine, strips only
      SleepyMachine's wrapper token (and any `%command%` that SleepyMachine itself added
      when no prefix env/wrapper remains), preserving every custom user option!
    """
    cur = current or ""

    # 1. Exact-match fast path: restore the verbatim pre-SleepyMachine string
    if (
        saved_before is not None
        and saved_after is not None
        and cur.strip() == saved_after.strip()
    ):
        return saved_before

    if not has_sleepymachine_wrapper(cur):
        return cur

    # 2. Remove every sleepymachine-wrap token cleanly
    stripped = _WRAPPER_INVOCATION_RE.sub("", cur)
    stripped = _collapse_spaces(stripped)

    if not stripped:
        return ""

    # 3. Handle `%command%` cleanup if SleepyMachine had to insert `%command%`
    m = _COMMAND_TOKEN_RE.search(stripped)
    if not m:
        return stripped

    before_cmd = stripped[: m.start()].strip()
    after_cmd = stripped[m.end() :].strip()

    # If any env var or other wrapper precedes `%command%`, `%command%` MUST stay!
    if before_cmd:
        if after_cmd:
            return f"{before_cmd} %command% {after_cmd}"
        return f"{before_cmd} %command%"

    # Nothing precedes `%command%` anymore
    if not after_cmd:
        # Just bare `%command%` left -> empty unless user originally explicitly wrote `%command%`
        if saved_before is not None and _COMMAND_TOKEN_RE.search(saved_before):
            return "%command%"
        return ""

    # Only trailing game arguments remain (e.g. `%command% -dx11 -novid`).
    # Keep `%command%` only if the user originally had `%command%` in saved_before.
    if saved_before is not None and _COMMAND_TOKEN_RE.search(saved_before):
        return f"%command% {after_cmd}"
    return after_cmd


def compose_launch_options(existing: str, wrapper_path: str) -> Tuple[str, str]:
    """Compose non-destructive launch options that add SleepyMachine without overriding user options.

    Returns `(clean_before, composed_after)`:
      - `clean_before`: user's original launch options with any prior SleepyMachine wrapper removed.
      - `composed_after`: launch options with `wrapper_path` inserted right before `%command%`.
    """
    raw = existing or ""
    clean_before = strip_sleepymachine_wrapper(raw) if has_sleepymachine_wrapper(raw) else raw
    wrap_token = _format_wrapper_token(wrapper_path)

    trimmed = clean_before.strip()
    if not trimmed:
        return (clean_before, f"{wrap_token} %command%")

    m = _COMMAND_TOKEN_RE.search(clean_before)
    if m:
        # Insert wrapper directly before the first `%command%` so all leading env vars
        # (`MANGOHUD=1`, `PROTON_LOG=1`, etc.) and wrappers (`gamemoderun`) stay intact,
        # and all trailing game args (`-dx11`, etc.) remain forwarded after `%command%`.
        prefix = clean_before[: m.start()].rstrip()
        suffix = clean_before[m.start() :]
        if prefix:
            composed = f"{prefix} {wrap_token} {suffix}"
        else:
            composed = f"{wrap_token} {suffix}"
        return (clean_before, composed)

    # No `%command%` present -> user had bare game arguments (e.g. `-dx11 -novid`).
    # Steam appends bare options after the game binary, so we wrap `%command% <user args>`.
    return (clean_before, f"{wrap_token} %command% {trimmed}")


@dataclass
class ManagedLaunchRecord:
    """Persisted Before & After launch options record for a single Steam AppID."""

    app_id: str
    title: str
    enabled: bool
    before_launch_options: str
    after_launch_options: str
    last_restored_launch_options: Optional[str] = None
    updated_at: float = 0.0


class LaunchOptionsManager:
    """Manages persistent Before & After Steam launch options ledger on disk."""

    def __init__(
        self,
        ledger_path: Path,
        user_home: Optional[Path] = None,
    ) -> None:
        self.ledger_path = Path(ledger_path)
        self._user_home = resolve_user_home(user_home)
        self._records: Dict[str, ManagedLaunchRecord] = {}
        self._load()

    def _load(self) -> None:
        if not self.ledger_path.is_file():
            return
        try:
            raw = json.loads(self.ledger_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        games = raw.get("games") if isinstance(raw, dict) else None
        if not isinstance(games, dict):
            return
        for app_id, entry in games.items():
            if not isinstance(entry, dict):
                continue
            try:
                self._records[str(app_id)] = ManagedLaunchRecord(
                    app_id=str(entry.get("app_id", app_id)),
                    title=str(entry.get("title", "")),
                    enabled=bool(entry.get("enabled", False)),
                    before_launch_options=str(entry.get("before_launch_options", "")),
                    after_launch_options=str(entry.get("after_launch_options", "")),
                    last_restored_launch_options=(
                        str(entry["last_restored_launch_options"])
                        if entry.get("last_restored_launch_options") is not None
                        else None
                    ),
                    updated_at=float(entry.get("updated_at", 0.0)),
                )
            except (TypeError, ValueError):
                continue

    def _save(self) -> None:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        _maybe_chown_to_user_home(self.ledger_path.parent, self._user_home)
        payload = {
            "version": 1,
            "updated_at": time.time(),
            "games": {aid: asdict(rec) for aid, rec in sorted(self._records.items())},
        }
        tmp_path = self.ledger_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        _maybe_chown_to_user_home(tmp_path, self._user_home)
        os.replace(tmp_path, self.ledger_path)

    def get_record(self, app_id: str) -> Optional[ManagedLaunchRecord]:
        return self._records.get(str(app_id))

    def list_records(self) -> Dict[str, ManagedLaunchRecord]:
        return dict(self._records)

    def prepare_enable(
        self,
        app_id: str,
        title: str,
        current_launch_options: str,
        wrapper_path: str,
    ) -> ManagedLaunchRecord:
        """Compute & save Before/After launch options for enabling a game."""
        aid = str(app_id)
        prev = self._records.get(aid)
        cur = current_launch_options or ""

        if has_sleepymachine_wrapper(cur) and prev is not None and prev.enabled:
            # Already wrapped & tracked — keep the original `before_launch_options` untouched
            # unless the user edited other options around our wrapper.
            clean_before = strip_sleepymachine_wrapper(
                cur,
                saved_before=prev.before_launch_options,
                saved_after=prev.after_launch_options,
            )
            _, after_opts = compose_launch_options(clean_before, wrapper_path)
            before_opts = clean_before
        else:
            before_opts, after_opts = compose_launch_options(cur, wrapper_path)

        rec = ManagedLaunchRecord(
            app_id=aid,
            title=title or (prev.title if prev else f"AppID {aid}"),
            enabled=True,
            before_launch_options=before_opts,
            after_launch_options=after_opts,
            last_restored_launch_options=prev.last_restored_launch_options if prev else None,
            updated_at=time.time(),
        )
        self._records[aid] = rec
        self._save()
        return rec

    def prepare_disable(
        self,
        app_id: str,
        title: str,
        current_launch_options: str,
    ) -> Tuple[str, ManagedLaunchRecord]:
        """Compute restored launch options (removing ONLY our wrapper) and update ledger."""
        aid = str(app_id)
        prev = self._records.get(aid)
        cur = current_launch_options or ""

        restored = strip_sleepymachine_wrapper(
            cur,
            saved_before=prev.before_launch_options if prev else None,
            saved_after=prev.after_launch_options if prev else None,
        )

        rec = ManagedLaunchRecord(
            app_id=aid,
            title=title or (prev.title if prev else f"AppID {aid}"),
            enabled=False,
            before_launch_options=prev.before_launch_options if prev else restored,
            after_launch_options=prev.after_launch_options if prev else cur,
            last_restored_launch_options=restored,
            updated_at=time.time(),
        )
        self._records[aid] = rec
        self._save()
        return restored, rec

    def restore_record_snapshot(self, app_id: str, previous: Optional[ManagedLaunchRecord]) -> None:
        """Roll back ledger state if Steam failed to apply the launch options change."""
        aid = str(app_id)
        if previous is None:
            self._records.pop(aid, None)
        else:
            self._records[aid] = previous
        self._save()


@dataclass
class InstalledSteamGame:
    """Compatibility & launch-option summary for an installed Steam game."""

    app_id: str
    title: str
    install_dir: str
    library_path: str
    size_on_disk: int
    last_played: int
    supported: bool
    support_status: str  # "supported" | "unsupported_anticheat" | "unavailable"
    support_reason: str
    anticheat_vendors: List[str] = field(default_factory=list)
    anticheat_matches: List[str] = field(default_factory=list)
    game_on_microsd: bool = False
    game_media_type: str = "unknown"
    enabled: bool = False
    has_wrapper_in_steam: bool = False
    stale_wrapper_path: bool = False
    current_launch_options: str = ""
    saved_before_launch_options: Optional[str] = None
    saved_after_launch_options: Optional[str] = None
    has_custom_options: bool = False


def _extract_vendors(matches: List[str]) -> List[str]:
    vendors: List[str] = []
    for item in matches:
        if ":" in item:
            prefix, rest = item.split(":", 1)
            label = rest.strip() if prefix in ("BuiltInDB", "AWACY") else prefix.strip()
        else:
            label = item.strip()
        if label and label not in vendors:
            vendors.append(label)
    return vendors


class SteamLibraryScanner:
    """Scans installed Steam libraries, evaluates anti-cheat safety, and merges ledger state."""

    def __init__(
        self,
        guard: AntiCheatGuard,
        launch_manager: LaunchOptionsManager,
        user_home: Optional[Path] = None,
        wrapper_path: Optional[str] = None,
    ) -> None:
        self._guard = guard
        self._launch_manager = launch_manager
        self._user_home = resolve_user_home(user_home)
        self._wrapper_path = wrapper_path
        # Cache anti-cheat verdicts keyed by (app_id, install_dir, mtime)
        self._verdict_cache: Dict[Tuple[str, str, float], GuardrailVerdict] = {}
        # Cache storage media info keyed by library_path
        self._library_media_cache: Dict[str, Tuple[bool, str]] = {}

    def clear_cache(self) -> None:
        self._verdict_cache.clear()
        self._library_media_cache.clear()

    def _get_library_media(self, library_path: Path) -> Tuple[bool, str]:
        key = str(library_path)
        if key not in self._library_media_cache:
            try:
                info = inspect_storage(library_path)
                self._library_media_cache[key] = (info.is_microsd, info.media_type)
            except OSError:
                self._library_media_cache[key] = (False, "unknown")
        return self._library_media_cache[key]

    def _evaluate_game(self, app_id: str, install_path: Path) -> GuardrailVerdict:
        try:
            mtime = install_path.stat().st_mtime if install_path.exists() else -1.0
        except OSError:
            mtime = -1.0
        cache_key = (app_id, str(install_path), mtime)
        cached = self._verdict_cache.get(cache_key)
        if cached is not None:
            return cached
        verdict = self._guard.evaluate(
            game_dir=install_path if install_path.exists() else None,
            app_id=app_id,
        )
        self._verdict_cache[cache_key] = verdict
        return verdict

    def find_game_by_appid(self, app_id: str) -> Optional[InstalledSteamGame]:
        target = str(app_id)
        for game in self.scan_installed_games():
            if game.app_id == target:
                return game
        return None

    def scan_installed_games(
        self,
        force_rescan: bool = False,
        live_launch_options: Optional[Dict[str, str]] = None,
    ) -> List[InstalledSteamGame]:
        """Enumerate all installed Steam games with compatibility & launch-option status."""
        if force_rescan:
            self.clear_cache()

        steam_roots = find_steam_roots(self._user_home)
        localconfig_opts: Dict[str, str] = {}
        libraries: List[Path] = []
        seen_libs: set[str] = set()

        for root in steam_roots:
            if not localconfig_opts:
                localconfig_opts = read_localconfig_launch_options(root)
            for lib in discover_library_folders(root):
                try:
                    key = str(lib.resolve())
                except OSError:
                    key = str(lib)
                if key not in seen_libs:
                    seen_libs.add(key)
                    libraries.append(lib)

        games: List[InstalledSteamGame] = []
        seen_appids: set[str] = set()

        for lib in libraries:
            steamapps = lib / "steamapps"
            if not steamapps.is_dir():
                continue
            lib_is_microsd, lib_media_type = self._get_library_media(lib)

            for manifest in sorted(steamapps.glob("appmanifest_*.acf")):
                try:
                    parsed = parse_vdf(manifest.read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    continue
                app_state = vdf_get_ci(parsed, "AppState")
                if not isinstance(app_state, dict):
                    continue

                app_id = str(vdf_get_ci(app_state, "appid") or "").strip()
                title = str(vdf_get_ci(app_state, "name") or "").strip()
                installdir_name = str(vdf_get_ci(app_state, "installdir") or "").strip()
                if not app_id or not app_id.isdigit() or app_id in seen_appids:
                    continue
                if not title:
                    title = f"AppID {app_id}"
                if is_steam_tool_or_runtime(app_id, title):
                    continue
                seen_appids.add(app_id)

                try:
                    size_on_disk = int(vdf_get_ci(app_state, "SizeOnDisk") or 0)
                except (TypeError, ValueError):
                    size_on_disk = 0
                try:
                    last_played = int(vdf_get_ci(app_state, "LastPlayed") or 0)
                except (TypeError, ValueError):
                    last_played = 0

                install_path = steamapps / "common" / installdir_name if installdir_name else steamapps / "common"
                if not installdir_name or not install_path.exists():
                    supported = False
                    support_status = "unavailable"
                    support_reason = "Game installation folder is missing or drive is not mounted."
                    vendors: List[str] = []
                    matches: List[str] = []
                else:
                    verdict = self._evaluate_game(app_id, install_path)
                    supported = verdict.allowed
                    support_status = "supported" if verdict.allowed else "unsupported_anticheat"
                    support_reason = verdict.reason
                    matches = list(verdict.matched_signatures)
                    vendors = _extract_vendors(matches)

                # Determine current launch options (prefer live SteamClient value if supplied)
                rec = self._launch_manager.get_record(app_id)
                if live_launch_options is not None and app_id in live_launch_options:
                    cur_opts = live_launch_options[app_id]
                elif app_id in localconfig_opts:
                    cur_opts = localconfig_opts[app_id]
                elif rec is not None and rec.enabled:
                    cur_opts = rec.after_launch_options
                else:
                    cur_opts = ""

                wrapped_in_steam = has_sleepymachine_wrapper(cur_opts)
                stale_wrapper = (
                    is_wrapper_path_stale(cur_opts, self._wrapper_path)
                    if wrapped_in_steam
                    else False
                )
                # Honor explicit disable in SleepyMachine's ledger even if Steam still holds
                # a stale wrapper string (sleepymachine-wrap bypasses disabled games and the
                # UI surfaces a 1-click "Remove Stale Wrapper" cleanup button).
                if rec is not None and not rec.enabled:
                    enabled = False
                elif live_launch_options is not None and app_id in live_launch_options:
                    enabled = wrapped_in_steam
                else:
                    enabled = wrapped_in_steam or bool(rec and rec.enabled)

                saved_before = rec.before_launch_options if rec else None
                saved_after = rec.after_launch_options if rec else None

                # Does the user have any non-SleepyMachine custom launch options?
                clean_user_opts = (
                    strip_sleepymachine_wrapper(cur_opts, saved_before, saved_after)
                    if wrapped_in_steam
                    else cur_opts
                )
                has_custom = bool(clean_user_opts.strip()) or bool((saved_before or "").strip())

                games.append(
                    InstalledSteamGame(
                        app_id=app_id,
                        title=title,
                        install_dir=str(install_path),
                        library_path=str(lib),
                        size_on_disk=size_on_disk,
                        last_played=last_played,
                        supported=supported,
                        support_status=support_status,
                        support_reason=support_reason,
                        anticheat_vendors=vendors,
                        anticheat_matches=matches,
                        game_on_microsd=lib_is_microsd,
                        game_media_type=lib_media_type,
                        enabled=enabled,
                        has_wrapper_in_steam=wrapped_in_steam,
                        stale_wrapper_path=stale_wrapper,
                        current_launch_options=cur_opts,
                        saved_before_launch_options=saved_before,
                        saved_after_launch_options=saved_after,
                        has_custom_options=has_custom,
                    )
                )

        # Sort: enabled first, then supported before unsupported, then recently played / alphabetical
        games.sort(
            key=lambda g: (
                0 if g.enabled else 1,
                0 if g.supported else 1,
                -g.last_played,
                g.title.lower(),
            )
        )
        return games
