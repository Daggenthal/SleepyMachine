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
    "XignCode / Wellbia": (
        "xigncode",
        "x3.xem",
        "xhunter",
        "wellbia",
    ),
    "EA AntiCheat": (
        "eaanticheat",
        "eaaanticheat",
        "eaanticheat.gameservice",
    ),
    "Ricochet": (
        "randgrid.sys",
        "ricochet",
    ),
    "Denuvo Anti-Cheat": (
        "denuvo-anti-cheat",
        "denuvo_anti_cheat",
    ),
    "Anti-Cheat Expert (ACE)": (
        "anti_cheat_expert",
        "ace-base",
        "sguard64",
        "sguardsvc",
    ),
    "HackShield": (
        "hackshield",
        "ehsvc.dll",
    ),
    "PunkBuster": (
        "punkbuster",
        "pbsvc",
        "pbcl",
    ),
    "HoYoKProtect": (
        "mhyprot",
        "hoyokprotect",
    ),
    "Nexon Game Security": (
        "blackcipher",
        "nexongamesecurity",
    ),
    "EQU8": (
        "equ8",
    ),
    "NeacProtect": (
        "neacprotect",
        "neacsafe",
    ),
}

# Curated built-in database of major Steam AppIDs protected by VAC, kernel anti-cheat,
# or competitive online anti-cheat where hooking/CRIU risks bans or server kicks.
KNOWN_ANTICHEAT_APPIDS: dict[str, str] = {
    # Valve Anti-Cheat (VAC) competitive multiplayer titles
    "10": "Valve Anti-Cheat (VAC)",        # Counter-Strike
    "240": "Valve Anti-Cheat (VAC)",       # Counter-Strike: Source
    "300": "Valve Anti-Cheat (VAC)",       # Day of Defeat: Source
    "320": "Valve Anti-Cheat (VAC)",       # Half-Life 2: Deathmatch
    "440": "Valve Anti-Cheat (VAC)",       # Team Fortress 2
    "500": "Valve Anti-Cheat (VAC)",       # Left 4 Dead
    "550": "Valve Anti-Cheat (VAC)",       # Left 4 Dead 2
    "570": "Valve Anti-Cheat (VAC)",       # Dota 2
    "730": "Valve Anti-Cheat (VAC)",       # Counter-Strike 2
    "4000": "Valve Anti-Cheat (VAC)",      # Garry's Mod
    "1422450": "Valve Anti-Cheat (VAC)",   # Deadlock
    # EasyAntiCheat (EAC)
    "252490": "EasyAntiCheat",             # Rust
    "381210": "EasyAntiCheat",             # Dead by Daylight
    "386360": "EasyAntiCheat",             # SMITE
    "393380": "EasyAntiCheat",             # Squad
    "438100": "EasyAntiCheat",             # VRChat
    "444090": "EasyAntiCheat",             # Paladins
    "582660": "EasyAntiCheat",             # Black Desert
    "976730": "EasyAntiCheat",             # Halo: The Master Chief Collection
    "1063730": "EasyAntiCheat",            # New World: Aeternum
    "1097150": "EasyAntiCheat",            # Fall Guys
    "1172470": "EasyAntiCheat",            # Apex Legends
    "1240440": "EasyAntiCheat",            # Halo Infinite
    "1245620": "EasyAntiCheat",            # ELDEN RING
    "1599340": "EasyAntiCheat",            # Lost Ark
    "1888160": "EasyAntiCheat",            # ARMORED CORE VI
    "2073850": "EasyAntiCheat",            # THE FINALS
    "2437170": "EasyAntiCheat",            # SMITE 2
    # BattlEye
    "107410": "BattlEye",                  # Arma 3
    "221100": "BattlEye",                  # DayZ
    "236390": "BattlEye / EasyAntiCheat",  # War Thunder
    "271590": "BattlEye",                  # Grand Theft Auto V
    "304930": "BattlEye / VAC",            # Unturned
    "346110": "BattlEye",                  # ARK: Survival Evolved
    "359550": "BattlEye",                  # Tom Clancy's Rainbow Six Siege
    "578080": "BattlEye / Zakynthos",      # PUBG: BATTLEGROUNDS
    "1085660": "BattlEye",                 # Destiny 2
    "1874880": "BattlEye",                 # Arma Reforger
    "2399830": "BattlEye",                 # ARK: Survival Ascended
    "3240220": "BattlEye",                 # Grand Theft Auto V Enhanced
    # nProtect GameGuard / EA AntiCheat / Ricochet / ACE / Other Online Anti-Cheat
    "553850": "nProtect GameGuard",        # HELLDIVERS 2
    "1238810": "EA AntiCheat",             # Battlefield V
    "1238840": "EA AntiCheat",             # Battlefield 1
    "1517290": "EA AntiCheat",             # Battlefield 2042
    "2195250": "EA AntiCheat",             # EA SPORTS FC 24
    "2669320": "EA AntiCheat",             # EA SPORTS FC 25
    "1938090": "RICOCHET Anti-Cheat",      # Call of Duty
    "2357570": "Blizzard Warden",          # Overwatch 2
    "1203220": "NeacProtect Anti-Cheat",   # NARAKA: BLADEPOINT
    "2139460": "Online Anti-Cheat",        # Once Human
    "2507950": "Anti-Cheat Expert (ACE)",  # Delta Force
    "2767030": "Online Anti-Cheat",        # Marvel Rivals
    "230410": "Online Anti-Cheat",         # Warframe
    "238960": "Online Server Anti-Cheat",  # Path of Exile
    "2694490": "Online Server Anti-Cheat", # Path of Exile 2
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

    def scan_directory(self, game_dir: Path, max_depth: int = 4, max_matches: int = 16) -> List[str]:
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
                            if len(matches) >= max_matches:
                                return matches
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

        # Check built-in curated Anti-Cheat / VAC Steam AppID database
        if app_id_str and app_id_str in KNOWN_ANTICHEAT_APPIDS:
            ac_vendor = KNOWN_ANTICHEAT_APPIDS[app_id_str]
            return GuardrailVerdict(
                allowed=False,
                reason=f"Blocked to prevent bans: uses {ac_vendor}.",
                matched_signatures=[f"BuiltInDB:{ac_vendor}"],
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
            vendors = []
            for m in matched:
                v = m.split(":", 1)[0]
                if v not in vendors:
                    vendors.append(v)
            vendor_summary = ", ".join(vendors[:3])
            return GuardrailVerdict(
                allowed=False,
                reason=f"Detected {vendor_summary}; blocking Quick Resume to prevent account bans.",
                matched_signatures=matched,
                app_id=app_id_str,
            )

        return GuardrailVerdict(
            allowed=True,
            reason="No anti-cheat signatures detected.",
            app_id=app_id_str,
        )
