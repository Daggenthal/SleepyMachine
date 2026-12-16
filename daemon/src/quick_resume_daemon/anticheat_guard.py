"""Mandatory Anti-Cheat Safety Guardrail.

Prevents hooking or suspending games that ship kernel/user-space anti-cheat
middleware (EasyAntiCheat, BattlEye, Vanguard, GameGuard, nProtect, XignCode,
etc.) or are flagged via AreWeAntiCheatYet metadata, avoiding account bans.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, List, Optional, Set

# Case-insensitive file/directory signature substrings indicating anti-cheat presence.
ANTICHEAT_SIGNATURES: dict[str, tuple[str, ...]] = {
    "EasyAntiCheat": (
        "easyanticheat",
        "eac_launcher",
        "start_protected_game",
        "easyanticheat_eos",
    ),
    "BattlEye": (
        "battleye",
        "beservice",
        "beclient",
        "bedaisy",
    ),
    "nProtect GameGuard": (
        "gameguard",
        "nprotect",
        "gamemon.des",
        "npggnt",
    ),
    "Riot Vanguard": (
        "vanguard",
        "vgk.sys",
        "vgc.exe",
    ),
    "XignCode": (
        "xigncode",
        "x3.xem",
        "xhunter",
    ),
    "EA AntiCheat": (
        "eaanticheat",
        "eaaanticheat",
    ),
    "Ricochet": (
        "randgrid.sys",
        "ricochet",
    ),
    "Denuvo Anti-Cheat": (
        "denuvo-anti-cheat",
        "denuvo_anti_cheat",
    ),
}

# AreWeAntiCheatYet statuses that must block Quick Resume unless explicitly allowlisted.
BLOCKED_AWACY_STATUSES: Set[str] = {"running", "supported", "broken", "denied"}


@dataclass(frozen=True)
class GuardrailVerdict:
    allowed: bool
    reason: str
    matched_signatures: List[str] = field(default_factory=list)
    app_id: Optional[str] = None


class AntiCheatGuard:
    """Pre-flight scanner + allowlist/blocklist evaluator."""

    def __init__(
        self,
        blocklist_app_ids: Optional[Iterable[str]] = None,
        allowlist_app_ids: Optional[Iterable[str]] = None,
        awacy_db_path: Optional[Path] = None,
    ) -> None:
        self.blocklist_app_ids: Set[str] = {str(a) for a in (blocklist_app_ids or ())}
        self.allowlist_app_ids: Set[str] = {str(a) for a in (allowlist_app_ids or ())}
        self.awacy_flagged_app_ids: dict[str, str] = {}
        if awacy_db_path and awacy_db_path.exists():
            self._load_awacy_db(awacy_db_path)

    def _load_awacy_db(self, db_path: Path) -> None:
        try:
            entries = json.loads(db_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(entries, list):
            return
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            status = str(entry.get("status", "")).strip().lower()
            if status not in BLOCKED_AWACY_STATUSES:
                continue
            store_ids = entry.get("storeIds") or {}
            steam_id = store_ids.get("steam")
            if steam_id:
                anticheats = entry.get("anticheats") or []
                label = ", ".join(str(a) for a in anticheats) if anticheats else status
                self.awacy_flagged_app_ids[str(steam_id)] = label

    def scan_directory(self, game_dir: Path, max_depth: int = 4) -> List[str]:
        """Scan a game installation directory for anti-cheat binaries/folders."""
        matches: List[str] = []
        seen: Set[str] = set()
        if not game_dir.exists():
            return matches

        base_depth = len(game_dir.resolve().parts)
        for root, dirs, files in os.walk(game_dir):
            cur_depth = len(Path(root).resolve().parts) - base_depth
            if cur_depth > max_depth:
                dirs[:] = []
                continue

            for entry_name in (*dirs, *files):
                lower = entry_name.lower()
                for vendor, patterns in ANTICHEAT_SIGNATURES.items():
                    if any(pat in lower for pat in patterns):
                        hit = f"{vendor}:{entry_name}"
                        if hit not in seen:
                            seen.add(hit)
                            matches.append(hit)
        return matches

    def evaluate(
        self,
        game_dir: Optional[Path] = None,
        app_id: Optional[str] = None,
        cmdline: Optional[str] = None,
    ) -> GuardrailVerdict:
        """Evaluate whether a title is safe to hook/suspend."""
        app_id_str = str(app_id) if app_id is not None else None

        # Explicit blocklist always wins
        if app_id_str and app_id_str in self.blocklist_app_ids:
            return GuardrailVerdict(
                allowed=False,
                reason=f"AppID {app_id_str} is on the Quick Resume blocklist.",
                app_id=app_id_str,
            )

        # Explicit user allowlist bypasses heuristics (still never overrides explicit blocklist)
        if app_id_str and app_id_str in self.allowlist_app_ids:
            return GuardrailVerdict(
                allowed=True,
                reason=f"AppID {app_id_str} is explicitly allowlisted.",
                app_id=app_id_str,
            )

        # Check AreWeAntiCheatYet metadata
        if app_id_str and app_id_str in self.awacy_flagged_app_ids:
            ac_info = self.awacy_flagged_app_ids[app_id_str]
            return GuardrailVerdict(
                allowed=False,
                reason=f"AppID {app_id_str} flagged by AreWeAntiCheatYet ({ac_info}).",
                matched_signatures=[f"AWACY:{ac_info}"],
                app_id=app_id_str,
            )

        matched: List[str] = []

        # Scan command line string if provided
        if cmdline:
            lower_cmd = cmdline.lower()
            for vendor, patterns in ANTICHEAT_SIGNATURES.items():
                for pat in patterns:
                    if pat in lower_cmd:
                        matched.append(f"{vendor}:{pat}")

        # Scan game directory if provided
        if game_dir is not None:
            matched.extend(self.scan_directory(game_dir))

        if matched:
            return GuardrailVerdict(
                allowed=False,
                reason="Detected anti-cheat signatures; blocking Quick Resume to prevent account bans.",
                matched_signatures=matched,
                app_id=app_id_str,
            )

        return GuardrailVerdict(
            allowed=True,
            reason="No anti-cheat signatures detected.",
            app_id=app_id_str,
        )
