"""CLI entrypoint for quick_resume_daemon."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from .anticheat_guard import AntiCheatGuard
from .ipc_client import IpcCommand, LayerIpcClient, resolve_socket_path
from .snapshot_store import SUPPORTED_CODECS, SnapshotStore
from .storage_manager import GIB, benchmark_directory, inspect_storage
from .vram_monitor import query_system_memory


def _default_snapshot_root() -> Path:
    return Path.home() / ".local" / "share" / "steam-quick-resume" / "snapshots"


def cmd_vram_status(_args: argparse.Namespace) -> int:
    snap = query_system_memory()
    print(json.dumps(asdict(snap), indent=2))
    return 0


def cmd_storage_info(args: argparse.Namespace) -> int:
    store = SnapshotStore(Path(args.store_dir))
    target_path = Path(args.path) if args.path else store.root_dir
    info = inspect_storage(target_path, existing_snapshot_usage_bytes=store.total_usage_bytes())
    out = asdict(info)
    out["configured_quota_bytes"] = store.max_quota_bytes
    out["current_snapshot_usage_bytes"] = store.total_usage_bytes()
    print(json.dumps(out, indent=2))
    return 0


def cmd_benchmark_disk(args: argparse.Namespace) -> int:
    store = SnapshotStore(Path(args.store_dir))
    target = Path(args.path) if args.path else store.root_dir
    result = benchmark_directory(target, sample_mb=args.size_mb)
    if args.save:
        store.update_config(last_benchmark=result)
    print(json.dumps(asdict(result), indent=2))
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    store = SnapshotStore(Path(args.store_dir))
    quota_bytes = int(args.set_quota_gb * GIB) if args.set_quota_gb is not None else None
    dev_opt = None
    if args.dev_options == "on":
        dev_opt = True
    elif args.dev_options == "off":
        dev_opt = False

    if quota_bytes is not None or args.set_compression is not None or dev_opt is not None:
        cfg = store.update_config(
            quota_bytes=quota_bytes,
            compression=args.set_compression,
            developer_options_enabled=dev_opt,
        )
    else:
        cfg = store.config
    print(json.dumps(asdict(cfg), indent=2))
    return 0


def cmd_check_anticheat(args: argparse.Namespace) -> int:
    guard = AntiCheatGuard(
        awacy_db_path=Path(args.awacy_db) if args.awacy_db else None,
    )
    verdict = guard.evaluate(
        game_dir=Path(args.game_dir) if args.game_dir else None,
        app_id=args.app_id,
        cmdline=args.cmdline,
    )
    print(json.dumps(asdict(verdict), indent=2))
    return 0 if verdict.allowed else 2


def cmd_ipc(args: argparse.Namespace) -> int:
    sock_path = resolve_socket_path(pid=args.pid, explicit_path=args.socket)
    client = LayerIpcClient(sock_path)
    command_map = {
        "ping": IpcCommand.PING,
        "status": IpcCommand.GET_STATUS,
        "freeze": IpcCommand.FREEZE,
        "thaw": IpcCommand.THAW,
        "abort-freeze": IpcCommand.ABORT_FREEZE,
    }
    resp = client.send_command(command_map[args.command])
    out = {
        "command": resp.command.name,
        "status": resp.status.name,
        "layer_status": asdict(resp.layer_status) if resp.layer_status else None,
    }
    print(json.dumps(out, indent=2))
    return 0 if resp.status == 0 else 1


def cmd_list_slots(args: argparse.Namespace) -> int:
    store = SnapshotStore(Path(args.store_dir))
    slots = [asdict(s) for s in store.list_slots()]
    print(
        json.dumps(
            {
                "store_dir": str(store.root_dir),
                "total_usage_bytes": store.total_usage_bytes(),
                "max_quota_bytes": store.max_quota_bytes,
                "compression": store.config.compression,
                "developer_options_enabled": store.config.developer_options_enabled,
                "slots": slots,
            },
            indent=2,
        )
    )
    return 0


def cmd_discard_slot(args: argparse.Namespace) -> int:
    store = SnapshotStore(Path(args.store_dir))
    removed = store.discard_slot(args.slot_id)
    print(json.dumps({"slot_id": args.slot_id, "removed": removed}, indent=2))
    return 0 if removed else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="quick-resume-daemon")
    sub = parser.add_subparsers(dest="command", required=True)

    p_vram = sub.add_parser("vram-status", help="Query dynamic DRM VRAM and system RAM usage")
    p_vram.set_defaults(func=cmd_vram_status)

    p_storage = sub.add_parser("storage-info", help="Inspect drive type, MicroSD status, and min/max quota bounds")
    p_storage.add_argument("--path", help="Optional path to inspect (e.g., a game install dir on MicroSD)")
    p_storage.add_argument("--store-dir", default=str(_default_snapshot_root()))
    p_storage.set_defaults(func=cmd_storage_info)

    p_bench = sub.add_parser("benchmark-disk", help="Measure sequential disk write/read speed (MB/s)")
    p_bench.add_argument("--path", help="Target directory to benchmark (defaults to snapshot store)")
    p_bench.add_argument("--size-mb", type=int, default=64, help="Benchmark sample size in MiB")
    p_bench.add_argument("--save", action="store_true", help="Persist benchmark result in daemon config")
    p_bench.add_argument("--store-dir", default=str(_default_snapshot_root()))
    p_bench.set_defaults(func=cmd_benchmark_disk)

    p_cfg = sub.add_parser("config", help="View or update Quick Resume quota, compression, and Developer Options")
    p_cfg.add_argument("--set-quota-gb", type=float, help="Set snapshot disk quota in GiB (clamped to min/max)")
    p_cfg.add_argument("--set-compression", choices=SUPPORTED_CODECS, help="Set streaming compression codec")
    p_cfg.add_argument("--dev-options", choices=("on", "off"), help="Toggle Developer Options diagnostics")
    p_cfg.add_argument("--store-dir", default=str(_default_snapshot_root()))
    p_cfg.set_defaults(func=cmd_config)

    p_ac = sub.add_parser("check-anticheat", help="Run mandatory pre-flight anti-cheat check")
    p_ac.add_argument("game_dir", nargs="?", help="Path to game installation directory")
    p_ac.add_argument("--app-id", help="Steam AppID")
    p_ac.add_argument("--cmdline", help="Launch command line")
    p_ac.add_argument("--awacy-db", help="Optional path to AreWeAntiCheatYet games.json")
    p_ac.set_defaults(func=cmd_check_anticheat)

    for ipc_cmd in ("ping", "status", "freeze", "thaw", "abort-freeze"):
        p_ipc = sub.add_parser(ipc_cmd, help=f"Send {ipc_cmd.upper()} to VK_LAYER_STEAM_QUICK_RESUME")
        p_ipc.add_argument("--pid", type=int, default=0, help="Target game PID")
        p_ipc.add_argument("--socket", help="Explicit Unix domain socket path")
        p_ipc.set_defaults(func=cmd_ipc)

    p_slots = sub.add_parser("list-slots", help="List suspended Quick Resume slots and timing telemetry")
    p_slots.add_argument("--store-dir", default=str(_default_snapshot_root()))
    p_slots.set_defaults(func=cmd_list_slots)

    p_disc = sub.add_parser("discard-slot", help="Delete a suspended Quick Resume slot")
    p_disc.add_argument("slot_id", help="Slot ID to remove")
    p_disc.add_argument("--store-dir", default=str(_default_snapshot_root()))
    p_disc.set_defaults(func=cmd_discard_slot)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
