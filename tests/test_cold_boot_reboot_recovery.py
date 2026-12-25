"""Unit & integration tests for full cold-boot / post-reboot snapshot recovery."""

from __future__ import annotations

import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "daemon" / "src"))

from quick_resume_daemon.criu_controller import compute_restore_clock_offset  # noqa: E402
from quick_resume_daemon.criu_session import (  # noqa: E402
    capture_ephemeral_tree_state,
    discover_live_display_env,
    heal_wine_tmp_dir_permissions,
    refresh_ephemeral_tree_files,
    restore_ephemeral_tree_state,
)
from quick_resume_daemon.health_guard import (  # noqa: E402
    cleanup_orphaned_snapshots,
    find_orphaned_snapshots,
)
from quick_resume_daemon.power_guard import (  # noqa: E402
    BATTERY_WATCH_SERVICE,
    BATTERY_WATCH_TIMER,
    PRE_SHUTDOWN_UNIT,
    get_power_hook_status,
    install_power_hooks,
    resolve_python3_executable,
)
from quick_resume_daemon.pulse_protocol import (  # noqa: E402
    PulseProtocolProxy,
    _PA_CMD_AUTH,
    _PA_CMD_CORK_PLAYBACK_STREAM,
    _PA_CMD_CREATE_PLAYBACK_STREAM,
    _PA_CMD_GET_PLAYBACK_LATENCY,
    _PA_CMD_REPLY,
    _PA_CMD_REQUEST,
    _PA_CMD_SET_CLIENT_NAME,
    _PA_CMD_SET_SINK_INPUT_MUTE,
    _PA_CMD_SET_SINK_INPUT_VOLUME,
    _PA_CMD_SUBSCRIBE,
    _PA_PSTREAM_CTRL_CHANNEL,
    _pack_pstream_frame,
    _parse_latency_reply_indices,
    _read_one_pstream_frame_blocking,
    _tag_arb,
    _tag_bool,
    _tag_u32,
)
from quick_resume_daemon.snapshot_store import SnapshotStore  # noqa: E402
from quick_resume_daemon.steam_ipc_proxy import SteamIpcProxy  # noqa: E402
from quick_resume_daemon.x11_protocol import X11ProtocolProxy  # noqa: E402


def _pad4(n: int) -> int:
    return (n + 3) & ~3


class _MockX11Server:
    """Minimal real wire-protocol X11 server for testing X11ProtocolProxy across boots."""

    def __init__(
        self,
        sock_path: Path,
        resource_base: int,
        root_window: int,
        atom_start: int = 300,
        xi_major: int = 131,
        server_time_ms: int = 0,
    ) -> None:
        self.sock_path = sock_path
        self.resource_base = resource_base
        self.resource_mask = 0x001FFFFF
        self.root_window = root_window
        self.default_colormap = root_window + 1
        self.root_visual = 0x21
        self.atom_next = atom_start
        self.atoms: dict[str, int] = {}
        self.xi_major = xi_major
        self.server_time_ms = server_time_ms
        self.received_requests: list[tuple[int, int, bytes]] = []
        self.client_conns: list[socket.socket] = []
        self._stop = threading.Event()
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        if sock_path.exists():
            sock_path.unlink()
        self._srv.bind(str(sock_path))
        self._srv.listen(8)
        self._srv.settimeout(0.2)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)
        try:
            self._srv.close()
        except OSError:
            pass
        try:
            self.sock_path.unlink(missing_ok=True)
        except OSError:
            pass

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _recv_exact(self, conn: socket.socket, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                raise EOFError()
            buf.extend(chunk)
        return bytes(buf)

    def _handle_conn(self, conn: socket.socket) -> None:
        self.client_conns.append(conn)
        conn.settimeout(2.0)
        try:
            # Read SetupRequest
            hdr = self._recv_exact(conn, 12)
            auth_n, auth_d = struct.unpack_from("<HH", hdr, 6)
            rem = _pad4(auth_n) + _pad4(auth_d)
            if rem:
                self._recv_exact(conn, rem)

            # Build SetupSuccess (40-byte header + 0 vendor + 0 formats + 40-byte Screen)
            screen = struct.pack(
                "<IIIIIHHHHHHI4B",
                self.root_window,
                self.default_colormap,
                0xFFFFFF,
                0x000000,
                0,
                1920,
                1080,
                500,
                280,
                1,
                1,
                self.root_visual,
                0,
                0,
                24,
                0,
            )
            body_len_words = (32 + len(screen)) // 4
            setup_rep = (
                struct.pack(
                    "<BBHHHIIIIHHBBBBBBBB4x",
                    1,  # Success
                    0,
                    11,
                    0,
                    body_len_words,
                    12000000,
                    self.resource_base,
                    self.resource_mask,
                    256,
                    0,  # vendor_len
                    65535,
                    1,  # num_roots
                    0,  # num_formats
                    0,
                    0,
                    32,
                    32,
                    8,
                    255,
                )
                + screen
            )
            conn.sendall(setup_rep)

            seq = 0
            while not self._stop.is_set():
                rhdr = self._recv_exact(conn, 4)
                op = rhdr[0]
                words = struct.unpack_from("<H", rhdr, 2)[0]
                body = self._recv_exact(conn, (words - 1) * 4) if words > 1 else b""
                pkt = rhdr + body
                seq += 1
                self.received_requests.append((op, seq, pkt))

                if op == 16:  # InternAtom
                    nlen = struct.unpack_from("<H", pkt, 4)[0]
                    name = pkt[8 : 8 + nlen].decode("latin1")
                    if name not in self.atoms:
                        self.atoms[name] = self.atom_next
                        self.atom_next += 1
                    rep = struct.pack("<BBHII20x", 1, 0, seq & 0xFFFF, 0, self.atoms[name])
                    conn.sendall(rep)
                elif op == 98:  # QueryExtension
                    nlen = struct.unpack_from("<H", pkt, 4)[0]
                    name = pkt[8 : 8 + nlen].decode("latin1")
                    if name == "XInputExtension":
                        rep = struct.pack("<BBHIBBBB20x", 1, 0, seq & 0xFFFF, 0, 1, self.xi_major, 66, 129)
                    elif name == "MIT-SHM":
                        rep = struct.pack("<BBHIBBBB20x", 1, 0, seq & 0xFFFF, 0, 1, 130, 65, 128)
                    else:
                        rep = struct.pack("<BBHIBBBB20x", 1, 0, seq & 0xFFFF, 0, 0, 0, 0, 0)
                    conn.sendall(rep)
                elif op == 18 and self.server_time_ms > 0 and pkt[1] == 2:  # ChangeProperty(Append) -> PropertyNotify
                    wid, prop_atom = struct.unpack_from("<II", pkt, 4)
                    ev = struct.pack("<BBHIIIB15x", 28, 0, seq & 0xFFFF, wid, prop_atom, self.server_time_ms, 0)
                    conn.sendall(ev)
                elif op == 14:  # GetGeometry
                    rep = struct.pack("<BBHIIhhHHH10x", 1, 24, seq & 0xFFFF, 0, self.root_window, 0, 0, 1920, 1080, 0)
                    conn.sendall(rep)
                elif op == 43:  # GetInputFocus
                    rep = struct.pack("<BBHII20x", 1, 0, seq & 0xFFFF, 0, self.root_window)
                    conn.sendall(rep)
        except (EOFError, OSError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass


class TestColdBootRebootRecovery(unittest.TestCase):
    def test_positive_time_offset_after_full_reboot(self) -> None:
        # Boot 1 suspended at uptime 5400s; Boot 2 resumed at uptime 45s -> POSITIVE shift!
        off = compute_restore_clock_offset(
            suspended_at_monotonic=5400.0,
            resumed_at_monotonic=45.0,
            suspended_at_boottime=8000.0,
            resumed_at_boottime=45.0,
        )
        self.assertEqual(off.monotonic_offset_sec, 5355)
        self.assertEqual(off.boottime_offset_sec, 7955)
        self.assertEqual(off.format_timens_offsets(), "monotonic 5355 0\nboottime 7955 0\n")

    def test_x11_protocol_proxy_export_cold_reconnect_and_translate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            srv1 = _MockX11Server(root / "X0_boot1", resource_base=0x02400000, root_window=0x500, atom_start=301, xi_major=131)
            srv2 = _MockX11Server(root / "X0_boot2", resource_base=0x01800000, root_window=0x700, atom_start=412, xi_major=140)
            prx1 = X11ProtocolProxy(root / "X0_boot1", root / "X90_boot1", name="X11Boot1")
            prx2 = X11ProtocolProxy(root / "X0_boot2", root / "X90_boot2", name="X11Boot2")
            try:
                prx1.start()
                cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                cli.settimeout(3.0)
                cli.connect(str(root / "X90_boot1"))

                # 1. Setup handshake on Boot 1
                cli.sendall(struct.pack("<BBHHHH2x", ord("l"), 0, 11, 0, 0, 0))
                shdr = cli.recv(8)
                add_w = struct.unpack_from("<H", shdr, 6)[0]
                sbody = cli.recv(add_w * 4)
                self.assertEqual(shdr[0], 1)
                self.assertEqual(struct.unpack_from("<I", shdr + sbody, 12)[0], 0x02400000)

                # 2. QueryExtension("XInputExtension") (seq 1)
                ext_b = b"XInputExtension"
                ext_pad = b"\x00" * (_pad4(len(ext_b)) - len(ext_b))
                cli.sendall(struct.pack("<BBHHH", 98, 0, (8 + len(ext_b) + len(ext_pad)) // 4, len(ext_b), 0) + ext_b + ext_pad)
                rep1 = cli.recv(32)
                self.assertEqual(rep1[9], 131)

                # 3. InternAtom("STEAM_GAME") (seq 2)
                aname = b"STEAM_GAME"
                apad = b"\x00" * (_pad4(len(aname)) - len(aname))
                cli.sendall(struct.pack("<BBHHH", 16, 0, (8 + len(aname) + len(apad)) // 4, len(aname), 0) + aname + apad)
                rep2 = cli.recv(32)
                steam_atom_boot1 = struct.unpack_from("<I", rep2, 8)[0]
                self.assertEqual(steam_atom_boot1, 301)

                # 4. CreateWindow(0x02400001, parent=0x500) (seq 3)
                wid_boot1 = 0x02400001
                cli.sendall(struct.pack("<BBHIIhhHHHHII", 1, 24, 8, wid_boot1, 0x500, 0, 0, 1920, 1080, 0, 1, 0x21, 0))
                # 5. ChangeProperty(STEAM_GAME = 4570720) (seq 4)
                cli.sendall(struct.pack("<BBHIIIB3xII", 18, 0, 7, wid_boot1, steam_atom_boot1, 6, 32, 1, 4570720))
                # 6. MapWindow (seq 5)
                cli.sendall(struct.pack("<BBHI", 8, 0, 2, wid_boot1))

                # Sync via GetInputFocus (seq 6) so all prior requests are observed before pause
                cli.sendall(struct.pack("<BBH", 43, 0, 1))
                rep6 = cli.recv(32)
                self.assertEqual(struct.unpack_from("<H", rep6, 2)[0], 6)

                prx1.pause_for_checkpoint()
                inodes = prx1.get_active_client_peer_inodes()
                self.assertEqual(len(inodes), 1)
                state = prx1.export_state(allowed_inodes=set(inodes))
                cli.close()
                prx1.stop()

                self.assertEqual(len(state["channels"]), 1)
                self.assertEqual(state["channels"][0]["client_seq"], 6)
                self.assertEqual(len(state["windows"]), 1)

                # --- Simulate FULL REBOOT: start fresh proxy against Boot 2 server ---
                prx2.start()
                remap = prx2.cold_reconnect_from_state(state)
                self.assertEqual(remap, {0x02400001: 0x01800001})

                # Verify Boot 2 server received translated CreateWindow, ChangeProperty(412), and MapWindow!
                ops_boot2 = [op for op, _seq, _pkt in srv2.received_requests]
                self.assertIn(1, ops_boot2)   # CreateWindow
                self.assertIn(18, ops_boot2)  # ChangeProperty
                self.assertIn(8, ops_boot2)   # MapWindow
                cp_pkts = [pkt for op, _s, pkt in srv2.received_requests if op == 18]
                cp_wid, cp_atom = struct.unpack_from("<II", cp_pkts[0], 4)
                self.assertEqual(cp_wid, 0x01800001)
                self.assertEqual(cp_atom, 412)

                # Attach simulated CRIU-restored client socketpair & unpause!
                pairs = prx2.prepare_restore_inherit_fds(allowed_inodes=set(inodes))
                restored_cli = pairs[inodes[0]]
                restored_cli.settimeout(3.0)
                prx2.resume_after_restore()

                # Client sends GetGeometry(0x02400001) -> should be client seq 7!
                restored_cli.sendall(struct.pack("<BBHI", 14, 0, 2, 0x02400001))
                geom_rep = restored_cli.recv(32)
                self.assertEqual(geom_rep[0], 1)
                # Reply sequence MUST seamlessly continue at 7 (not Boot 2's replay seq!)
                self.assertEqual(struct.unpack_from("<H", geom_rep, 2)[0], 7)
                # Reply root window MUST reverse-translate 0x700 -> 0x500!
                self.assertEqual(struct.unpack_from("<I", geom_rep, 8)[0], 0x500)

                # Verify Boot 2 server actually received GetGeometry for NEW window 0x01800001!
                geom_reqs = [pkt for op, _s, pkt in srv2.received_requests if op == 14]
                self.assertEqual(len(geom_reqs), 1)
                self.assertEqual(struct.unpack_from("<I", geom_reqs[0], 4)[0], 0x01800001)
                restored_cli.close()
            finally:
                prx1.stop()
                prx2.stop()
                srv1.stop()
                srv2.stop()

    def test_ephemeral_tmp_capture_and_restore(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="sqr-eph-test-") as eph_root:
            ep = Path(eph_root)
            log_file = ep / "game.log"
            log_file.write_bytes(b"hello vulkan cold boot\n")
            sock_dir = ep / "layer_socks"
            sock_dir.mkdir()
            fake_sock = sock_dir / "layer-60.sock"
            fake_sock.write_text("stale", encoding="utf-8")

            with tempfile.TemporaryDirectory() as backup_tmp:
                bdir = Path(backup_tmp) / "ephemeral_files"
                with log_file.open("rb"):
                    manifest = capture_ephemeral_tree_state(
                        os.getpid(),
                        bdir,
                        extra_dirs=[ep, sock_dir],
                        extra_listening_paths=[fake_sock],
                    )
                self.assertTrue(any(f["path"] == str(log_file) for f in manifest["files"]))
                self.assertIn(str(fake_sock), manifest["listening_unix_paths"])

                # Simulate reboot wiping the /tmp files
                log_file.unlink()
                fake_sock.write_text("leftover_stale_sock", encoding="utf-8")

                stats = restore_ephemeral_tree_state(manifest, bdir)
                self.assertGreaterEqual(stats["files"], 1)
                self.assertEqual(log_file.read_bytes(), b"hello vulkan cold boot\n")
                self.assertFalse(fake_sock.exists())
                self.assertTrue(sock_dir.is_dir())

    def test_boot_reconciliation_preserves_cold_boot_recoverable_slots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SnapshotStore(Path(tmp) / "snapshots")
            # Slot 1: new cold-boot-recoverable slot from previous boot
            s1 = store.register_slot(
                slot_id="app_4570720_1001",
                app_id="4570720",
                title="DragonSword Awakening",
                pid=100,
                size_bytes=5000,
            )
            s1.boot_id = "00000000-0000-0000-0000-000000000001"
            s1.cold_boot_capable = True
            store.save_slot(s1)
            (Path(s1.images_dir).parent / "reboot_state.json").write_text(
                json.dumps({"version": 1, "cold_boot_capable": True}),
                encoding="utf-8",
            )

            # Slot 2: legacy pre-reboot slot WITHOUT reboot_state.json
            s2 = store.register_slot(
                slot_id="app_3029750_1002",
                app_id="3029750",
                title="TurretGirls",
                pid=200,
                size_bytes=3000,
            )
            s2.boot_id = "00000000-0000-0000-0000-000000000001"
            store.save_slot(s2)

            rep = find_orphaned_snapshots(store.root_dir, active_slot_ids=set())
            self.assertEqual(rep.cold_boot_recoverable_count, 1)
            self.assertEqual(rep.recoverable_slot_ids, ["app_4570720_1001"])
            self.assertEqual(rep.orphaned_slot_ids, ["app_3029750_1002"])
            self.assertEqual(rep.reboot_stale_count, 1)

            # Cleanup MUST delete only legacy slot 2 and preserve cold-boot-recoverable slot 1!
            cleanup_orphaned_snapshots(store.root_dir, active_slot_ids=set())
            self.assertIsNotNone(store.get_slot("app_4570720_1001"))
            self.assertIsNone(store.get_slot("app_3029750_1002"))

    def test_steam_ipc_proxy_export_and_attach_repaired_channels(self) -> None:
        prx = SteamIpcProxy()
        s1, s2 = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            attached = prx.attach_repaired_channels(
                [
                    {
                        "channel_id": 1,
                        "client_pid": 42,
                        "setup_frames": ["CQAAAAEAAAAqAAAAKgAAAA=="],
                    }
                ],
                {0: s1},
            )
            self.assertEqual(attached, 1)
            exported = prx.export_state()
            self.assertEqual(len(exported["channels"]), 1)
            self.assertEqual(exported["channels"][0]["client_pid"], 42)
            self.assertEqual(exported["channels"][0]["setup_frames"], ["CQAAAAEAAAAqAAAAKgAAAA=="])
        finally:
            prx.stop()
            try:
                s2.close()
            except OSError:
                pass

    def test_criu_session_no_work_dir_typo(self) -> None:
        src = (REPO_ROOT / "daemon" / "src" / "quick_resume_daemon" / "criu_session.py").read_text(encoding="utf-8")
        self.assertNotIn("self.work_dir", src)

    def test_power_hook_never_uses_frozen_plugin_loader_and_repairs_broken_units(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            unit_dir = fake_home / ".config" / "systemd" / "user"
            unit_dir.mkdir(parents=True, exist_ok=True)
            hook_script = REPO_ROOT / "scripts" / "sleepymachine-power-hook.py"

            # Simulate broken v1 units written by Decky's PyInstaller PluginLoader
            (unit_dir / PRE_SHUTDOWN_UNIT).write_text(
                "[Service]\nExecStop=/home/deck/homebrew/services/PluginLoader /tmp/hook.py --action suspend-all\n",
                encoding="utf-8",
            )
            (unit_dir / BATTERY_WATCH_SERVICE).write_text(
                "[Service]\nExecStart=/home/deck/homebrew/services/PluginLoader /tmp/hook.py --action check-battery\n",
                encoding="utf-8",
            )
            (unit_dir / BATTERY_WATCH_TIMER).write_text("[Timer]\nOnUnitActiveSec=30s\n", encoding="utf-8")

            st_bad = get_power_hook_status(user_home=fake_home)
            self.assertTrue(st_bad["installed"])
            self.assertFalse(st_bad["units_valid"])

            # Even when sys.frozen=True and sys.executable=PluginLoader, resolve_python3_executable MUST return python3!
            with mock.patch.object(sys, "executable", "/home/deck/homebrew/services/PluginLoader"), \
                 mock.patch.object(sys, "frozen", True, create=True), \
                 mock.patch("quick_resume_daemon.power_guard._run_systemctl_user") as m_sc:
                m_sc.return_value = mock.Mock(returncode=0, stdout="enabled\n", stderr="")
                py_exe = resolve_python3_executable()
                self.assertNotIn("PluginLoader", py_exe)
                self.assertIn("python", Path(py_exe).name.lower())

                res = install_power_hooks(hook_script, enable=True, user_home=fake_home)
                self.assertTrue(res["units_valid"])

            pre_txt = (unit_dir / PRE_SHUTDOWN_UNIT).read_text(encoding="utf-8")
            bat_txt = (unit_dir / BATTERY_WATCH_SERVICE).read_text(encoding="utf-8")
            self.assertNotIn("PluginLoader", pre_txt)
            self.assertNotIn("PluginLoader", bat_txt)
            self.assertIn("Conflicts=shutdown.target exit.target", pre_txt)
            self.assertIn("TimeoutStopSec=45", pre_txt)
            self.assertIn("TimeoutStartSec=20", bat_txt)

    def test_post_dump_ephemeral_refresh_updates_modified_fsync_shm(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sqr-ephref-", dir="/tmp") as tmp_s:
            tmp = Path(tmp_s)
            shm_file = tmp / "wine-fsync-sim.bin"
            shm_file.write_bytes(b"\x00" * 16)
            bdir = tmp / "backup"
            with shm_file.open("r+b") as fh:
                manifest = capture_ephemeral_tree_state(
                    root_pid=os.getpid(),
                    backup_dir=bdir,
                    extra_dirs=[tmp],
                )
                # Mutate file between pre-dump capture and CRIU freeze (simulating wineserver fsync allocation!)
                fh.seek(0)
                fh.write(b"\x01\x00\x00\x00" * 8)
                fh.flush()

            ref = refresh_ephemeral_tree_files(manifest, bdir)
            self.assertGreaterEqual(ref["refreshed"], 1)

            # Simulate reboot wiping /tmp & /dev/shm
            shm_file.unlink()
            restore_ephemeral_tree_state(manifest, bdir)
            self.assertEqual(shm_file.read_bytes(), b"\x01\x00\x00\x00" * 8)

    def test_tcp_restore_packs_high_bit_uint32_seq_without_typeerror(self) -> None:
        """Regression test: TCP seq >= 0x80000000 MUST be packed as 4-byte u32 bytes, never raw Python int."""
        src = (REPO_ROOT / "scripts" / "sqr_criu_helper.py").read_text(encoding="utf-8")
        self.assertIn('_struct.pack("=I", int(sp["send_seq"]) & 0xFFFFFFFF)', src)
        self.assertIn('_struct.pack("=I", int(sp["recv_seq"]) & 0xFFFFFFFF)', src)
        self.assertIn('_struct.pack("=I", ts_val & 0xFFFFFFFF)', src)
        # Verify high-bit u32 packing directly
        packed = struct.pack("=I", 0xDEADBEEF & 0xFFFFFFFF)
        self.assertEqual(len(packed), 4)
        self.assertEqual(struct.unpack("=I", packed)[0], 0xDEADBEEF)

    def test_cold_boot_display_discovery_prefers_gamescope_x1_over_systemd_x0(self) -> None:
        from unittest import mock

        with mock.patch.dict(os.environ, {"DISPLAY": ":0"}, clear=False):
            os.environ.pop("GAMESCOPE_WAYLAND_DISPLAY", None)
            orig_exists = Path.exists
            orig_is_dir = Path.is_dir
            orig_iterdir = Path.iterdir

            def _fake_exists(p: Path) -> bool:
                if str(p).endswith("/gamescope-0"):
                    return True
                return orig_exists(p)

            def _fake_is_dir(p: Path) -> bool:
                if str(p) == "/tmp/.X11-unix":
                    return True
                return orig_is_dir(p)

            def _fake_iterdir(p: Path):
                if str(p) == "/tmp/.X11-unix":
                    return iter([Path("/tmp/.X11-unix/X0"), Path("/tmp/.X11-unix/X1")])
                if str(p) == "/proc":
                    return iter([])
                return orig_iterdir(p)

            with mock.patch.object(Path, "exists", _fake_exists), \
                 mock.patch.object(Path, "is_dir", _fake_is_dir), \
                 mock.patch.object(Path, "iterdir", _fake_iterdir):
                env = discover_live_display_env(uid=1000, prefer_gaming_mode=True)
                self.assertEqual(env["DISPLAY"], ":1")
                self.assertEqual(env["GAMESCOPE_WAYLAND_DISPLAY"], "gamescope-0")

    def test_decky_main_and_wrap_never_spawn_frozen_executable_or_strip_display_env(self) -> None:
        main_src = (REPO_ROOT / "decky_plugin" / "main.py").read_text(encoding="utf-8")
        self.assertIn("resolve_python3_executable", main_src)
        self.assertNotIn("sys.executable", main_src)

        wrap_src = (REPO_ROOT / "scripts" / "sleepymachine_wrap.py").read_text(encoding="utf-8")
        self.assertIn("--setenv={ek}={ev}", wrap_src)
        self.assertIn("GAMESCOPE_WAYLAND_DISPLAY", wrap_src)
        self.assertIn("WINE_DISABLE_QPC_TSC", wrap_src)
        self.assertIn("SQR_REMAP_MONOTONIC_RAW", wrap_src)

    def test_ephemeral_restore_preserves_wine_tmp_dir_0700_and_auto_heals(self) -> None:
        import stat as _stat

        with tempfile.TemporaryDirectory(prefix="sqr-wineperm-", dir="/tmp") as tmp_s:
            tmp = Path(tmp_s)
            fake_wine = tmp / ".wine-99999"
            fake_srv = fake_wine / "server-123-456"
            fake_srv.mkdir(parents=True, exist_ok=True)
            os.chmod(fake_wine, 0o700)
            os.chmod(fake_srv, 0o700)
            lock_f = fake_srv / "lock"
            lock_f.write_bytes(b"")

            bdir = tmp / "backup"
            with lock_f.open("rb"):
                manifest = capture_ephemeral_tree_state(
                    root_pid=os.getpid(),
                    backup_dir=bdir,
                    extra_dirs=[fake_srv],
                )
            # Parent `.wine-*` directory MUST be captured in manifest with mode 0700
            dir_modes = {d["path"]: d["mode"] for d in manifest["dirs"]}
            self.assertIn(str(fake_wine), dir_modes)
            self.assertEqual(dir_modes[str(fake_wine)], 0o700)

            # Simulate reboot wiping `.wine-99999`
            import shutil as _shutil
            _shutil.rmtree(fake_wine)
            restore_ephemeral_tree_state(manifest, bdir)
            self.assertEqual(_stat.S_IMODE(fake_wine.stat().st_mode), 0o700)
            self.assertEqual(_stat.S_IMODE(fake_srv.stat().st_mode), 0o700)

            # Also verify pre-fix manifests (missing `.wine-*` parent entry) still restore `.wine-*` as 0700!
            _shutil.rmtree(fake_wine)
            old_manifest = dict(manifest)
            old_manifest["dirs"] = [d for d in manifest["dirs"] if d["path"] != str(fake_wine)]
            restore_ephemeral_tree_state(old_manifest, bdir)
            self.assertEqual(_stat.S_IMODE(fake_wine.stat().st_mode), 0o700)
            self.assertEqual(_stat.S_IMODE(fake_srv.stat().st_mode), 0o700)

            # Verify heal_wine_tmp_dir_permissions fixes a broken 0755 `/tmp/.wine-<uid>`
            broken_dir = Path(f"/tmp/.wine-{os.getuid()}")
            had_before = broken_dir.exists()
            old_mode = _stat.S_IMODE(broken_dir.stat().st_mode) if had_before else None
            try:
                broken_dir.mkdir(exist_ok=True)
                os.chmod(broken_dir, 0o755)
                self.assertTrue(heal_wine_tmp_dir_permissions(os.getuid()))
                self.assertEqual(_stat.S_IMODE(broken_dir.stat().st_mode), 0o700)
            finally:
                if not had_before:
                    try:
                        broken_dir.rmdir()
                    except OSError:
                        pass
                elif old_mode is not None:
                    try:
                        os.chmod(broken_dir, old_mode)
                    except OSError:
                        pass

    def test_clock_offset_never_moves_monotonic_backwards_on_fractional_diff(self) -> None:
        # Cold-boot fractional case: 1253.2 - 40.8 = 1212.4 -> ceil must give +1213 (so 40.8+1213 = 1253.8 >= 1253.2!)
        off_cold = compute_restore_clock_offset(
            suspended_at_monotonic=1253.2,
            resumed_at_monotonic=40.8,
            suspended_at_boottime=1253.2,
            resumed_at_boottime=40.8,
        )
        self.assertEqual(off_cold.monotonic_offset_sec, 1213)
        self.assertGreaterEqual(40.8 + off_cold.monotonic_offset_sec, 1253.2)

        # Same-boot fractional case: 1000.2 - 1010.8 = -10.6 -> ceil gives -10 (so 1010.8-10 = 1000.8 >= 1000.2!)
        off_same = compute_restore_clock_offset(
            suspended_at_monotonic=1000.2,
            resumed_at_monotonic=1010.8,
            suspended_at_boottime=1000.2,
            resumed_at_boottime=1010.8,
        )
        self.assertEqual(off_same.monotonic_offset_sec, -10)
        self.assertGreaterEqual(1010.8 + off_same.monotonic_offset_sec, 1000.2)

    def test_tcp_repair_uses_off_no_wp_to_prevent_premature_loopback_rst(self) -> None:
        helper_src = (REPO_ROOT / "scripts" / "sqr_criu_helper.py").read_text(encoding="utf-8")
        self.assertIn("_TCP_REPAIR_OFF_NO_WP = -1", helper_src)
        self.assertIn("s.setsockopt(socket.IPPROTO_TCP, _TCP_REPAIR, _TCP_REPAIR_OFF_NO_WP)", helper_src)

    def test_pulse_protocol_proxy_export_cold_reconnect_and_monotonic_latency(self) -> None:
        class _MockPulseServer:
            def __init__(self, sock_path: Path, client_idx: int, stream_chan: int, stream_idx: int) -> None:
                self.sock_path = sock_path
                self.client_idx = client_idx
                self.stream_chan = stream_chan
                self.stream_idx = stream_idx
                self.received_cmds: list[tuple[int, int, bytes]] = []
                self.received_pcm: list[tuple[int, int]] = []
                self.write_bytes: int = 0
                self._stop = threading.Event()
                self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                if sock_path.exists():
                    sock_path.unlink()
                self._srv.bind(str(sock_path))
                self._srv.listen(4)
                self._srv.settimeout(0.2)
                self._th = threading.Thread(target=self._serve, daemon=True)
                self._th.start()

            def stop(self) -> None:
                self._stop.set()
                self._th.join(timeout=2.0)
                try:
                    self._srv.close()
                except OSError:
                    pass
                try:
                    self.sock_path.unlink(missing_ok=True)
                except OSError:
                    pass

            def _serve(self) -> None:
                while not self._stop.is_set():
                    try:
                        conn, _ = self._srv.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

            def _handle(self, conn: socket.socket) -> None:
                conn.settimeout(2.0)
                try:
                    while not self._stop.is_set():
                        ch, _ohi, _olo, _fl, body = _read_one_pstream_frame_blocking(conn, timeout=2.0)
                        if ch != _PA_PSTREAM_CTRL_CHANNEL:
                            self.received_pcm.append((ch, len(body)))
                            self.write_bytes += len(body)
                            # Send PA_COMMAND_REQUEST on server's channel id
                            req_p = (
                                _tag_u32(_PA_CMD_REQUEST)
                                + _tag_u32(0xFFFFFFFF)
                                + _tag_u32(ch)
                                + _tag_u32(4096)
                            )
                            conn.sendall(_pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, req_p))
                            continue
                        cmd = struct.unpack_from(">I", body, 1)[0]
                        tag = struct.unpack_from(">I", body, 6)[0]
                        self.received_cmds.append((cmd, tag, body))
                        if cmd == _PA_CMD_AUTH:
                            rep = _tag_u32(_PA_CMD_REPLY) + _tag_u32(tag) + _tag_u32(35)
                        elif cmd == _PA_CMD_SET_CLIENT_NAME:
                            rep = _tag_u32(_PA_CMD_REPLY) + _tag_u32(tag) + _tag_u32(self.client_idx)
                        elif cmd == _PA_CMD_CREATE_PLAYBACK_STREAM:
                            rep = (
                                _tag_u32(_PA_CMD_REPLY)
                                + _tag_u32(tag)
                                + _tag_u32(self.stream_chan)
                                + _tag_u32(self.stream_idx)
                                + _tag_u32(16384)
                            )
                        elif cmd == _PA_CMD_GET_PLAYBACK_LATENCY:
                            rep = (
                                _tag_u32(_PA_CMD_REPLY)
                                + _tag_u32(tag)
                                + b"U" + struct.pack(">Q", 10000)
                                + b"U" + struct.pack(">Q", 0)
                                + b"1"
                                + b"T" + struct.pack(">II", 1, 2)
                                + b"T" + struct.pack(">II", 1, 3)
                                + b"r" + struct.pack(">q", self.write_bytes)
                                + b"r" + struct.pack(">q", max(0, self.write_bytes - 4800))
                            )
                        else:
                            rep = _tag_u32(_PA_CMD_REPLY) + _tag_u32(tag)
                        conn.sendall(_pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, rep))
                except (ConnectionError, OSError):
                    pass
                finally:
                    try:
                        conn.close()
                    except OSError:
                        pass

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            srv1 = _MockPulseServer(root / "pa_boot1", client_idx=100, stream_chan=0, stream_idx=200)
            srv2 = _MockPulseServer(root / "pa_boot2", client_idx=400, stream_chan=3, stream_idx=505)
            prx1 = PulseProtocolProxy(root / "pa_boot1", root / "p1.sock", name="PA1")
            prx2 = PulseProtocolProxy(root / "pa_boot2", root / "p2.sock", name="PA2")
            try:
                prx1.start()
                cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                cli.settimeout(3.0)
                cli.connect(str(root / "p1.sock"))

                def _rpc(sock: socket.socket, cmd: int, tag: int, args: bytes) -> bytes:
                    sock.sendall(_pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, _tag_u32(cmd) + _tag_u32(tag) + args))
                    for _ in range(16):
                        ch, _ohi, _olo, _fl, body = _read_one_pstream_frame_blocking(sock, timeout=3.0)
                        if ch == _PA_PSTREAM_CTRL_CHANNEL and struct.unpack_from(">I", body, 1)[0] == _PA_CMD_REPLY:
                            if struct.unpack_from(">I", body, 6)[0] == tag:
                                return body
                    raise AssertionError(f"missing reply for cmd={cmd} tag={tag}")

                # Boot 1: AUTH (with SHM/MEMFD bits set), SET_CLIENT_NAME, SUBSCRIBE, CREATE_PLAYBACK_STREAM
                _rpc(cli, _PA_CMD_AUTH, 1, _tag_u32(0xC0000023) + _tag_arb(b"\x00" * 256))
                _rpc(cli, _PA_CMD_SET_CLIENT_NAME, 2, b"Ptapp\x00" + _tag_u32(5) + _tag_arb(b"game\x00") + b"N")
                _rpc(cli, _PA_CMD_SUBSCRIBE, 3, _tag_u32(0x00FF))
                # Pass stale sink_index=42 to verify cold boot sanitizes it to PA_INVALID_INDEX!
                create_args = (
                    b"a" + struct.pack(">BBI", 3, 2, 48000)
                    + b"m" + bytes([2, 1, 2])
                    + _tag_u32(42)
                    + b"N"
                )
                crep = _rpc(cli, _PA_CMD_CREATE_PLAYBACK_STREAM, 4, create_args)
                self.assertEqual(struct.unpack_from(">I", crep, 11)[0], 0)
                self.assertEqual(struct.unpack_from(">I", crep, 16)[0], 200)

                # Cork=False, set volume & mute, write 19200 bytes PCM, query latency
                _rpc(cli, _PA_CMD_CORK_PLAYBACK_STREAM, 5, _tag_u32(0) + _tag_bool(False))
                _rpc(cli, _PA_CMD_SET_SINK_INPUT_VOLUME, 6, _tag_u32(200) + b"v" + struct.pack(">BII", 2, 0x8000, 0x8000))
                _rpc(cli, _PA_CMD_SET_SINK_INPUT_MUTE, 7, _tag_u32(200) + _tag_bool(False))
                cli.sendall(_pack_pstream_frame(0, b"\x00" * 19200))
                lat1 = _rpc(cli, _PA_CMD_GET_PLAYBACK_LATENCY, 8, _tag_u32(0) + b"T" + struct.pack(">II", 1, 2))
                _, w1, _, r1 = _parse_latency_reply_indices(lat1)  # type: ignore[misc]
                self.assertEqual(w1, 19200)
                self.assertEqual(r1, 14400)

                prx1.pause_for_checkpoint()
                inodes = prx1.get_active_client_peer_inodes()
                self.assertEqual(len(inodes), 1)
                state = prx1.export_state(allowed_inodes=set(inodes))
                cli.close()
                prx1.stop()

                # Boot 2: Cold-boot reconnect onto srv2 (different chan=3, sidx=505, client_idx=400)!
                prx2.start()
                rec = prx2.cold_reconnect_from_state(state)
                self.assertEqual(rec, {"channels": 1, "streams": 1})

                # Verify Boot 2 server received sanitized AUTH (no SHM bits), sanitized sink_index=0xFFFFFFFF,
                # and replayed CORK/VOLUME/MUTE using new ids (chan=3, sidx=505)!
                b2_cmds = {cmd: body for cmd, _t, body in srv2.received_cmds}
                self.assertEqual(struct.unpack_from(">I", b2_cmds[_PA_CMD_AUTH], 11)[0], 35)
                self.assertIn(_PA_CMD_CREATE_PLAYBACK_STREAM, b2_cmds)
                # sink_index at offset 10 + 7(sample_spec) + 4(channel_map) + 1('L') = 22
                self.assertEqual(struct.unpack_from(">I", b2_cmds[_PA_CMD_CREATE_PLAYBACK_STREAM], 22)[0], 0xFFFFFFFF)
                self.assertEqual(struct.unpack_from(">I", b2_cmds[_PA_CMD_CORK_PLAYBACK_STREAM], 11)[0], 3)
                self.assertEqual(struct.unpack_from(">I", b2_cmds[_PA_CMD_SET_SINK_INPUT_VOLUME], 11)[0], 505)
                self.assertEqual(struct.unpack_from(">I", b2_cmds[_PA_CMD_SET_SINK_INPUT_MUTE], 11)[0], 505)

                pairs = prx2.prepare_restore_inherit_fds(allowed_inodes=set(inodes))
                rcli = pairs[inodes[0]]
                rcli.settimeout(3.0)
                prx2.resume_after_restore()

                # Client writes 9600 PCM bytes to OLD channel 0 -> srv2 MUST receive them on NEW channel 3!
                rcli.sendall(_pack_pstream_frame(0, b"\x01" * 9600))
                lat2 = _rpc(rcli, _PA_CMD_GET_PLAYBACK_LATENCY, 9, _tag_u32(0) + b"T" + struct.pack(">II", 2, 3))
                _, w2, _, r2 = _parse_latency_reply_indices(lat2)  # type: ignore[misc]
                self.assertEqual(srv2.received_pcm, [(3, 9600)])
                # Monotonic latency indices MUST continue cleanly from Boot 1 (19200 + 9600 = 28800)
                # AND symmetric bias MUST preserve true new-stream buffer fill (w2 - r2 == 4800, no phantom padding)!
                self.assertEqual(w2, 28800)
                self.assertEqual(w2 - r2, 4800)
                self.assertGreaterEqual(r2, r1)
                rcli.close()
            finally:
                prx1.stop()
                prx2.stop()
                srv1.stop()
                srv2.stop()

    def test_pulse_protocol_proxy_replays_inflight_latency_on_cold_boot(self) -> None:
        """If criu dump freezes a game while GET_PLAYBACK_LATENCY is in-flight, cold boot MUST
        replay that request with the exact original client tag so libpulse/winepulse never hangs!"""
        import socket
        import struct
        import threading

        from quick_resume_daemon.pulse_protocol import (
            PulseProtocolProxy,
            _PA_CMD_AUTH,
            _PA_CMD_CREATE_PLAYBACK_STREAM,
            _PA_CMD_GET_PLAYBACK_LATENCY,
            _PA_CMD_REPLY,
            _PA_PSTREAM_CTRL_CHANNEL,
            _pack_pstream_frame,
            _parse_latency_reply_indices,
            _read_one_pstream_frame_blocking,
            _tag_arb,
            _tag_u32,
        )

        class _DropLatencyServer:
            def __init__(self, sock_path: Path, stream_chan: int, stream_idx: int, drop_latency: bool) -> None:
                self.sock_path = sock_path
                self.stream_chan = stream_chan
                self.stream_idx = stream_idx
                self.drop_latency = drop_latency
                self.saw_latency_event = threading.Event()
                self._stop = threading.Event()
                self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                self._srv.bind(str(sock_path))
                self._srv.listen(4)
                self._srv.settimeout(0.2)
                self._th = threading.Thread(target=self._serve, daemon=True)
                self._th.start()

            def stop(self) -> None:
                self._stop.set()
                try:
                    self._srv.close()
                except OSError:
                    pass
                self.sock_path.unlink(missing_ok=True)

            def _serve(self) -> None:
                while not self._stop.is_set():
                    try:
                        conn, _ = self._srv.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

            def _handle(self, conn: socket.socket) -> None:
                conn.settimeout(2.0)
                try:
                    while not self._stop.is_set():
                        ch, _ohi, _olo, _fl, body = _read_one_pstream_frame_blocking(conn, timeout=2.0)
                        if ch != _PA_PSTREAM_CTRL_CHANNEL:
                            continue
                        cmd = struct.unpack_from(">I", body, 1)[0]
                        tag = struct.unpack_from(">I", body, 6)[0]
                        if cmd == _PA_CMD_AUTH:
                            rep = _tag_u32(_PA_CMD_REPLY) + _tag_u32(tag) + _tag_u32(35)
                        elif cmd == _PA_CMD_CREATE_PLAYBACK_STREAM:
                            rep = (
                                _tag_u32(_PA_CMD_REPLY)
                                + _tag_u32(tag)
                                + _tag_u32(self.stream_chan)
                                + _tag_u32(self.stream_idx)
                                + _tag_u32(16384)
                            )
                        elif cmd == _PA_CMD_GET_PLAYBACK_LATENCY:
                            self.saw_latency_event.set()
                            if self.drop_latency:
                                # Simulate CRIU freezing the process before the reply arrives!
                                continue
                            rep = (
                                _tag_u32(_PA_CMD_REPLY)
                                + _tag_u32(tag)
                                + b"U" + struct.pack(">Q", 5000)
                                + b"U" + struct.pack(">Q", 0)
                                + b"1"
                                + b"T" + struct.pack(">II", 1, 2)
                                + b"T" + struct.pack(">II", 1, 3)
                                + b"r" + struct.pack(">q", 4800)
                                + b"r" + struct.pack(">q", 2400)
                            )
                        else:
                            rep = _tag_u32(_PA_CMD_REPLY) + _tag_u32(tag)
                        conn.sendall(_pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, rep))
                except (ConnectionError, OSError):
                    pass
                finally:
                    try:
                        conn.close()
                    except OSError:
                        pass

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            srv1 = _DropLatencyServer(root / "pa1", stream_chan=0, stream_idx=10, drop_latency=True)
            srv2 = _DropLatencyServer(root / "pa2", stream_chan=7, stream_idx=99, drop_latency=False)
            prx1 = PulseProtocolProxy(root / "pa1", root / "p1.sock", name="PA1")
            prx2 = PulseProtocolProxy(root / "pa2", root / "p2.sock", name="PA2")
            try:
                prx1.start()
                cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                cli.settimeout(3.0)
                cli.connect(str(root / "p1.sock"))

                def _rpc(sock: socket.socket, cmd: int, tag: int, args: bytes) -> bytes:
                    sock.sendall(_pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, _tag_u32(cmd) + _tag_u32(tag) + args))
                    for _ in range(16):
                        ch, _ohi, _olo, _fl, body = _read_one_pstream_frame_blocking(sock, timeout=3.0)
                        if ch == _PA_PSTREAM_CTRL_CHANNEL and struct.unpack_from(">I", body, 1)[0] == _PA_CMD_REPLY:
                            if struct.unpack_from(">I", body, 6)[0] == tag:
                                return body
                    raise AssertionError(f"missing reply for cmd={cmd} tag={tag}")

                _rpc(cli, _PA_CMD_AUTH, 1, _tag_u32(35) + _tag_arb(b"\x00" * 256))
                create_args = b"a" + struct.pack(">BBI", 3, 2, 48000) + b"m" + bytes([2, 1, 2]) + _tag_u32(0xFFFFFFFF) + b"N"
                _rpc(cli, _PA_CMD_CREATE_PLAYBACK_STREAM, 2, create_args)

                # Send GET_PLAYBACK_LATENCY on tag=777 and freeze BEFORE Boot 1 server replies!
                cli.sendall(
                    _pack_pstream_frame(
                        _PA_PSTREAM_CTRL_CHANNEL,
                        _tag_u32(_PA_CMD_GET_PLAYBACK_LATENCY)
                        + _tag_u32(777)
                        + _tag_u32(0)
                        + b"T" + struct.pack(">II", 1, 2),
                    )
                )
                self.assertTrue(srv1.saw_latency_event.wait(timeout=2.0))

                prx1.pause_for_checkpoint()
                inodes = prx1.get_active_client_peer_inodes()
                state = prx1.export_state(allowed_inodes=set(inodes))
                self.assertEqual(len(state["channels"][0]["pending_inflight"]), 1)
                self.assertEqual(state["channels"][0]["pending_inflight"][0]["tag"], 777)
                cli.close()
                prx1.stop()

                # Boot 2 reconnect MUST automatically replay tag=777 and queue its reply for the client!
                prx2.start()
                rec = prx2.cold_reconnect_from_state(state)
                self.assertEqual(rec, {"channels": 1, "streams": 1})
                pairs = prx2.prepare_restore_inherit_fds(allowed_inodes=set(inodes))
                rcli = pairs[inodes[0]]
                rcli.settimeout(3.0)
                prx2.resume_after_restore()

                got_777 = None
                for _ in range(8):
                    ch, _ohi, _olo, _fl, body = _read_one_pstream_frame_blocking(rcli, timeout=3.0)
                    if ch == _PA_PSTREAM_CTRL_CHANNEL and struct.unpack_from(">I", body, 1)[0] == _PA_CMD_REPLY:
                        if struct.unpack_from(">I", body, 6)[0] == 777:
                            got_777 = body
                            break
                self.assertIsNotNone(got_777, "Restored libpulse client MUST receive reply for in-flight tag 777!")
                lat = _parse_latency_reply_indices(got_777)  # type: ignore[arg-type]
                self.assertIsNotNone(lat)
                rcli.close()
            finally:
                prx1.stop()
                prx2.stop()
                srv1.stop()
                srv2.stop()

    def test_unwrap_for_criu_strips_scout_on_soldier_entry_point(self) -> None:
        """Native Linux Steam Linux Runtime wrappers like scout-on-soldier-entry-point-v2 must be stripped."""
        import importlib.util

        wrap_path = Path(__file__).resolve().parents[1] / "scripts" / "sleepymachine_wrap.py"
        spec = importlib.util.spec_from_file_location("sleepymachine_wrap_test", wrap_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        raw_cmd = [
            "/home/deck/.local/share/Steam/ubuntu12_32/reaper",
            "SteamLaunch",
            "AppId=413150",
            "--",
            "/home/deck/.local/share/Steam/ubuntu12_32/steam-launch-wrapper",
            "--",
            "/home/deck/.local/share/Steam/steamapps/common/SteamLinuxRuntime/scout-on-soldier-entry-point-v2",
            "--verb=waitforexitandrun",
            "--",
            "/home/deck/.local/share/Steam/steamapps/common/Stardew Valley/StardewValley",
        ]
        unwrapped, is_proton = mod._unwrap_for_criu(raw_cmd)
        self.assertFalse(is_proton)
        self.assertEqual(
            unwrapped,
            ["/home/deck/.local/share/Steam/steamapps/common/Stardew Valley/StardewValley"],
        )

    def test_proton_launch_does_not_poison_windows_openal_or_sdl_audio_env(self) -> None:
        """Proton launches MUST NOT set ALSOFT_DRIVERS=pulse or SDL_AUDIODRIVER=pulseaudio (breaks Stardew Valley soft_oal.dll!)."""
        criu_session_src = (
            Path(__file__).resolve().parents[1]
            / "daemon"
            / "src"
            / "quick_resume_daemon"
            / "criu_session.py"
        ).read_text(encoding="utf-8")
        self.assertIn('if "pulse" in self.bundle.proxies and not detected_proton:', criu_session_src)
        self.assertIn('env.pop("ALSOFT_DRIVERS", None)', criu_session_src)
        self.assertIn('env.pop("SDL_AUDIODRIVER", None)', criu_session_src)

    def test_dev_meta_identity_capture_and_cross_reboot_remap(self) -> None:
        """Shifted /dev/hidraw* and /dev/input/event* numbers across reboots MUST remap by hardware identity
        and redirect vanished devices to /dev/null instead of binding unrelated mouse/keyboard nodes."""
        from quick_resume_daemon.criu_session import (
            capture_dev_meta_identities,
            rewrite_dev_meta_for_current_boot,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images = root / "criu_images"
            images.mkdir()

            # Boot 1 sysfs layout:
            #   hidraw9  = 8BitDo controller
            #   event16  = Microsoft X-Box 360 pad (Steam Virtual Gamepad)
            #   event17  = Disconnected Bluetooth pad
            sys1 = root / "sys_boot1"
            (sys1 / "class/hidraw/hidraw9/device").mkdir(parents=True)
            (sys1 / "class/hidraw/hidraw9/device/uevent").write_text(
                "HID_ID=0003:00002DC8:00003109\nHID_NAME=8BitDo Ultimate\nHID_PHYS=usb-0000:00:14.0-1/input0\n",
                encoding="utf-8",
            )
            (sys1 / "class/input/event16/device/id").mkdir(parents=True)
            (sys1 / "class/input/event16/device/name").write_text("Microsoft X-Box 360 pad\n", encoding="utf-8")
            (sys1 / "class/input/event16/device/id/bustype").write_text("0003\n", encoding="utf-8")
            (sys1 / "class/input/event16/device/id/vendor").write_text("045e\n", encoding="utf-8")
            (sys1 / "class/input/event16/device/id/product").write_text("028e\n", encoding="utf-8")

            (sys1 / "class/input/event17/device/id").mkdir(parents=True)
            (sys1 / "class/input/event17/device/name").write_text("Old BT Controller\n", encoding="utf-8")
            (sys1 / "class/input/event17/device/id/bustype").write_text("0005\n", encoding="utf-8")
            (sys1 / "class/input/event17/device/id/vendor").write_text("054c\n", encoding="utf-8")
            (sys1 / "class/input/event17/device/id/product").write_text("0ce6\n", encoding="utf-8")

            (images / "sqr-dev-1.meta").write_text("2050\t/dev/hidraw9\n", encoding="utf-8")
            (images / "sqr-dev-2.meta").write_text("2050\t/dev/input/event16\n", encoding="utf-8")
            (images / "sqr-dev-3.meta").write_text("2050\t/dev/input/event17\n", encoding="utf-8")

            identities = capture_dev_meta_identities(images, sys_root=sys1)
            self.assertEqual(len(identities), 3)

            # Boot 2 sysfs layout: numbers SHIFTED!
            #   hidraw9 is now a Mouse! 8BitDo moved to hidraw4!
            #   event16 is now a Keyboard! Steam Virtual Xbox 360 pad moved to event22!
            #   Old BT Controller is gone!
            sys2 = root / "sys_boot2"
            (sys2 / "class/hidraw/hidraw9/device").mkdir(parents=True)
            (sys2 / "class/hidraw/hidraw9/device/uevent").write_text(
                "HID_ID=0003:00001038:0000183A\nHID_NAME=SteelSeries Aerox Mouse\n",
                encoding="utf-8",
            )
            (sys2 / "class/hidraw/hidraw4/device").mkdir(parents=True)
            (sys2 / "class/hidraw/hidraw4/device/uevent").write_text(
                "HID_ID=0003:00002DC8:00003109\nHID_NAME=8BitDo Ultimate\nHID_PHYS=usb-0000:00:14.0-1/input0\n",
                encoding="utf-8",
            )
            (sys2 / "class/input/event16/device/id").mkdir(parents=True)
            (sys2 / "class/input/event16/device/name").write_text("Razer Keyboard\n", encoding="utf-8")
            (sys2 / "class/input/event16/device/id/bustype").write_text("0003\n", encoding="utf-8")
            (sys2 / "class/input/event16/device/id/vendor").write_text("1532\n", encoding="utf-8")
            (sys2 / "class/input/event16/device/id/product").write_text("0298\n", encoding="utf-8")

            (sys2 / "class/input/event22/device/id").mkdir(parents=True)
            (sys2 / "class/input/event22/device/name").write_text("Microsoft X-Box 360 pad\n", encoding="utf-8")
            (sys2 / "class/input/event22/device/id/bustype").write_text("0003\n", encoding="utf-8")
            (sys2 / "class/input/event22/device/id/vendor").write_text("045e\n", encoding="utf-8")
            (sys2 / "class/input/event22/device/id/product").write_text("028e\n", encoding="utf-8")

            stats = rewrite_dev_meta_for_current_boot(images, identities, sys_root=sys2)
            self.assertEqual(stats, {"matched_same": 0, "remapped": 2, "nullified": 1})
            self.assertTrue((images / "sqr-dev-1.meta").read_text(encoding="utf-8").startswith("2050\t/dev/hidraw4\thidraw\t"))
            self.assertTrue((images / "sqr-dev-2.meta").read_text(encoding="utf-8").startswith("2050\t/dev/input/event22\tevent\t"))
            self.assertEqual((images / "sqr-dev-3.meta").read_text(encoding="utf-8"), "2050\t/dev/null\n")

    def test_sqr_criu_helper_nsenter_fix_and_trigger_input_command(self) -> None:
        helper_src = (
            Path(__file__).resolve().parents[1] / "scripts" / "sqr_criu_helper.py"
        ).read_text(encoding="utf-8")
        self.assertNotIn('"--fork"', helper_src)
        self.assertIn("def _cmd_trigger_input(", helper_src)
        self.assertIn("ID_INPUT_JOYSTICK=1", helper_src)

    def test_x11_protocol_proxy_replays_root_xi2_randr_event_mask_and_skips_glyph_cursor(self) -> None:
        """Root-window XISelectEvents (XI_RawMotion), RRSelectInput, and CWEventMask MUST survive
        cold boot onto the new boot's root window, and un-recreated CreateGlyphCursor (op=94) XIDs
        must NOT be applied in ChangeWindowAttributes (prevents BadCursor)."""
        import struct
        from quick_resume_daemon.x11_protocol import X11ProtocolProxy, _X11ChannelProto

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prx = X11ProtocolProxy(root / "up.sock", root / "listen.sock", name="X11RootAudit")
            proto = _X11ChannelProto(
                channel_id=1,
                byte_order="l",
                client_setup_done=True,
                server_setup_done=True,
                old_resource_base=0x02000000,
                old_root_window=0x00000333,
            )
            proto.extensions["XInputExtension"] = (131, 66, 129)
            proto.major_to_ext[131] = "XInputExtension"
            proto.extensions["RANDR"] = (140, 89, 147)
            proto.major_to_ext[140] = "RANDR"

            # 1. XISelectEvents on root window (op=131, sub=46, wid=0x333, num_masks=1, mask payload)
            xi_mask_payload = struct.pack("<HH", 1, 0) + struct.pack("<HHI", 0, 1, 0x00020000)
            xi_pkt = struct.pack("<BBHI", 131, 46, (8 + len(xi_mask_payload)) // 4, 0x00000333) + xi_mask_payload
            prx._record_client_request_locked(proto, xi_pkt, "<")

            # 2. RRSelectInput on root window (op=140, sub=4, wid=0x333, enable=0x0001)
            rr_pkt = struct.pack("<BBHIHH", 140, 4, 3, 0x00000333, 0x0001, 0)
            prx._record_client_request_locked(proto, rr_pkt, "<")

            # 3. ChangeWindowAttributes(CWEventMask=0x00400000) on root window
            cwa_pkt = struct.pack("<BBHIII", 2, 0, 4, 0x00000333, 1 << 11, 0x00400000)
            prx._record_client_request_locked(proto, cwa_pkt, "<")

            self.assertEqual(proto.root_xi_event_masks, xi_mask_payload)
            self.assertEqual(proto.root_rr_mask, 0x0001)
            self.assertEqual(proto.root_event_mask, 0x00400000)

            # Verify CreateGlyphCursor guard in x11_protocol.py source
            x11_src = (
                Path(__file__).resolve().parents[1]
                / "daemon"
                / "src"
                / "quick_resume_daemon"
                / "x11_protocol.py"
            ).read_text(encoding="utf-8")
            self.assertIn("recreated_cursors: Set[int] = set()", x11_src)
            self.assertIn("val not in recreated_cursors", x11_src)

    def test_steam_ipc_proxy_hardening_and_decky_poll_caching(self) -> None:
        """Verify SteamIpcProxy sets TCP_NODELAY + bounded timeouts + retries, and Decky caches poll checks."""
        repo = Path(__file__).resolve().parents[1]
        steam_src = (repo / "daemon" / "src" / "quick_resume_daemon" / "steam_ipc_proxy.py").read_text(encoding="utf-8")
        self.assertGreaterEqual(steam_src.count("TCP_NODELAY"), 3)
        self.assertIn("for attempt in range(3):", steam_src)
        self.assertIn("up.settimeout(2.0)", steam_src)
        self.assertIn("cli.settimeout(2.0)", steam_src)

        decky_src = (repo / "decky_plugin" / "main.py").read_text(encoding="utf-8")
        self.assertIn("self._criu_auth_cache", decky_src)
        self.assertIn("self._power_hooks_cache", decky_src)
        self.assertIn("self._thumb_cache", decky_src)

    def test_pulse_paused_latency_reply_survives_cold_boot_reboot(self) -> None:
        """Exact regression for TurretGirls 150819 audio crackling:
        When Boot 1's pipewire-pulse replies to GET_PLAYBACK_LATENCY AFTER pause_for_checkpoint(),
        the reply sits in buffered_from_upstream (never reaches frozen client) and tag is popped
        from pending_inflight. Cold-boot export MUST preserve that tag so Boot 2 re-issues it
        and winepulse.so clears stream->timing_update_in_progress!"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            srv1_path = root / "pa_boot1.sock"
            srv2_path = root / "pa_boot2.sock"
            prx1_path = root / "pa_proxy1.sock"
            prx2_path = root / "pa_proxy2.sock"

            s1 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s1.bind(str(srv1_path))
            s1.listen(4)
            s2 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s2.bind(str(srv2_path))
            s2.listen(4)

            prx1 = PulseProtocolProxy(srv1_path, prx1_path, name="PulsePausedBoot1")
            prx2 = PulseProtocolProxy(srv2_path, prx2_path, name="PulsePausedBoot2")

            def _make_latency_reply(tag: int, write_idx: int, read_idx: int) -> bytes:
                # Minimal latency reply layout parsed by _parse_latency_reply_indices:
                # L(REPLY) L(tag) U(sink_usec) U(src_usec) 0(playing) T(client_tv) T(server_tv) S(write_idx) S(read_idx)
                body = (
                    _tag_u32(_PA_CMD_REPLY)
                    + _tag_u32(tag)
                    + b"U" + struct.pack(">Q", 1000)
                    + b"U" + struct.pack(">Q", 0)
                    + b"0"
                    + b"T" + struct.pack(">II", 1, 0)
                    + b"T" + struct.pack(">II", 1, 100)
                    + b"r" + struct.pack(">q", write_idx)
                    + b"r" + struct.pack(">q", read_idx)
                )
                return _pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, body)

            boot1_hold_lat = threading.Event()
            boot1_replied_lat = threading.Event()
            boot2_lat_tags: list[int] = []

            def _run_boot1_server() -> None:
                conn, _ = s1.accept()
                try:
                    while True:
                        ch, _ohi, _olo, _fl, body = _read_one_pstream_frame_blocking(conn, timeout=3.0)
                        if ch != _PA_PSTREAM_CTRL_CHANNEL:
                            continue
                        cmd = struct.unpack_from(">I", body, 1)[0]
                        tag = struct.unpack_from(">I", body, 6)[0]
                        if cmd == _PA_CMD_AUTH:
                            conn.sendall(_pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, _tag_u32(_PA_CMD_REPLY) + _tag_u32(tag) + _tag_u32(35)))
                        elif cmd == _PA_CMD_SET_CLIENT_NAME:
                            conn.sendall(_pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, _tag_u32(_PA_CMD_REPLY) + _tag_u32(tag) + _tag_u32(42)))
                        elif cmd == _PA_CMD_CREATE_PLAYBACK_STREAM:
                            conn.sendall(
                                _pack_pstream_frame(
                                    _PA_PSTREAM_CTRL_CHANNEL,
                                    _tag_u32(_PA_CMD_REPLY) + _tag_u32(tag) + _tag_u32(0) + _tag_u32(101) + _tag_u32(8192),
                                )
                            )
                        elif cmd == _PA_CMD_GET_PLAYBACK_LATENCY:
                            if tag == 777:
                                boot1_hold_lat.wait(timeout=3.0)
                                conn.sendall(_make_latency_reply(tag, 64000, 60000))
                                boot1_replied_lat.set()
                            else:
                                conn.sendall(_make_latency_reply(tag, 50000, 48000))
                        elif cmd == _PA_CMD_CORK_PLAYBACK_STREAM:
                            boot1_hold_lat.wait(timeout=3.0)
                            conn.sendall(_pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, _tag_u32(_PA_CMD_REPLY) + _tag_u32(tag)))
                except (OSError, ConnectionError):
                    pass
                finally:
                    conn.close()

            def _run_boot2_server() -> None:
                conn, _ = s2.accept()
                try:
                    while True:
                        ch, _ohi, _olo, _fl, body = _read_one_pstream_frame_blocking(conn, timeout=3.0)
                        if ch != _PA_PSTREAM_CTRL_CHANNEL:
                            continue
                        cmd = struct.unpack_from(">I", body, 1)[0]
                        tag = struct.unpack_from(">I", body, 6)[0]
                        if cmd == _PA_CMD_AUTH:
                            conn.sendall(_pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, _tag_u32(_PA_CMD_REPLY) + _tag_u32(tag) + _tag_u32(35)))
                        elif cmd == _PA_CMD_SET_CLIENT_NAME:
                            conn.sendall(_pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, _tag_u32(_PA_CMD_REPLY) + _tag_u32(tag) + _tag_u32(99)))
                        elif cmd == _PA_CMD_CREATE_PLAYBACK_STREAM:
                            conn.sendall(
                                _pack_pstream_frame(
                                    _PA_PSTREAM_CTRL_CHANNEL,
                                    _tag_u32(_PA_CMD_REPLY) + _tag_u32(tag) + _tag_u32(5) + _tag_u32(202) + _tag_u32(16384),
                                )
                            )
                        elif cmd == _PA_CMD_CORK_PLAYBACK_STREAM:
                            conn.sendall(_pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, _tag_u32(_PA_CMD_REPLY) + _tag_u32(tag)))
                        elif cmd == _PA_CMD_GET_PLAYBACK_LATENCY:
                            boot2_lat_tags.append(tag)
                            conn.sendall(_make_latency_reply(tag, 2000, 1000))
                except (OSError, ConnectionError):
                    pass
                finally:
                    conn.close()

            t1 = threading.Thread(target=_run_boot1_server, daemon=True)
            t2 = threading.Thread(target=_run_boot2_server, daemon=True)
            t1.start()
            t2.start()

            try:
                prx1.start()
                cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                cli.settimeout(3.0)
                cli.connect(str(prx1_path))

                # Auth + SetClientName + CreatePlaybackStream + baseline latency
                cli.sendall(_pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, _tag_u32(_PA_CMD_AUTH) + _tag_u32(1) + _tag_u32(35) + _tag_arb(b"\x00" * 16)))
                _read_one_pstream_frame_blocking(cli, timeout=3.0)
                cli.sendall(_pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, _tag_u32(_PA_CMD_SET_CLIENT_NAME) + _tag_u32(2) + b"tTurretGirls\x00"))
                _read_one_pstream_frame_blocking(cli, timeout=3.0)
                cli.sendall(_pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, _tag_u32(_PA_CMD_CREATE_PLAYBACK_STREAM) + _tag_u32(3) + b"\x00" * 16))
                _read_one_pstream_frame_blocking(cli, timeout=3.0)
                cli.sendall(_pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, _tag_u32(_PA_CMD_GET_PLAYBACK_LATENCY) + _tag_u32(4) + _tag_u32(0)))
                _read_one_pstream_frame_blocking(cli, timeout=3.0)

                # Send GET_PLAYBACK_LATENCY(tag=777) + CORK(tag=778), then IMMEDIATELY pause proxy
                cli.sendall(_pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, _tag_u32(_PA_CMD_GET_PLAYBACK_LATENCY) + _tag_u32(777) + _tag_u32(0)))
                cli.sendall(_pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, _tag_u32(_PA_CMD_CORK_PLAYBACK_STREAM) + _tag_u32(778) + _tag_u32(0) + _tag_bool(False)))
                time.sleep(0.05)
                prx1.pause_for_checkpoint()

                # Now Boot 1 server replies WHILE proxy is paused (exact TurretGirls race!)
                boot1_hold_lat.set()
                self.assertTrue(boot1_replied_lat.wait(timeout=3.0))
                time.sleep(0.08)

                inodes = prx1.get_active_client_peer_inodes()
                state = prx1.export_state(allowed_inodes=set(inodes))
                cli.close()
                prx1.stop()

                ch_state = state["channels"][0]
                exported_inflight_tags = [item["tag"] for item in ch_state["pending_inflight"]]
                self.assertIn(777, exported_inflight_tags)
                self.assertGreaterEqual(len(ch_state.get("buffered_u2c_replies") or []), 1)

                # Cold-boot reconnect on Boot 2!
                prx2.start()
                rec = prx2.cold_reconnect_from_state(state)
                self.assertEqual(rec, {"channels": 1, "streams": 1})
                self.assertIn(777, boot2_lat_tags)

                pairs = prx2.prepare_restore_inherit_fds(allowed_inodes=set(inodes))
                rcli = pairs[inodes[0]]
                rcli.settimeout(3.0)
                prx2.resume_after_restore()

                # Restored client MUST immediately receive BOTH tag=778 (cork reply) AND tag=777 (fresh Boot 2 latency reply)!
                seen_tags: dict[int, bytes] = {}
                for _ in range(8):
                    try:
                        _ch, _oh, _ol, _fl, body = _read_one_pstream_frame_blocking(rcli, timeout=0.5)
                    except (OSError, ConnectionError):
                        break
                    cmd = struct.unpack_from(">I", body, 1)[0]
                    tag = struct.unpack_from(">I", body, 6)[0]
                    if cmd == _PA_CMD_REPLY:
                        seen_tags[tag] = body
                    if 777 in seen_tags and 778 in seen_tags:
                        break
                self.assertIn(777, seen_tags)
                self.assertIn(778, seen_tags)
                lat_info = _parse_latency_reply_indices(seen_tags[777])
                self.assertIsNotNone(lat_info)
                assert lat_info is not None
                # Write/read indices MUST be monotonically >= Boot 1's 64000!
                self.assertGreaterEqual(lat_info[1], 64000)
                self.assertGreaterEqual(lat_info[3], 64000)
                rcli.close()
            finally:
                boot1_hold_lat.set()
                prx1.stop()
                prx2.stop()
                s1.close()
                s2.close()

    def test_x11_cold_boot_monotonic_time_translation_and_deferred_map(self) -> None:
        """After reboot, Boot 2's Xwayland Time resets near 0 (causing winex11.so window_should_take_focus
        to reject WM_TAKE_FOCUS and Boot 2 Xwayland to reject Wine's XSetInputFocus!). Verify monotonic
        bidirectional Time shifting + defer_map_windows skipping pre-THAW MapWindow."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            srv1 = _MockX11Server(
                root / "X0_b1", resource_base=0x02400000, root_window=0x500, atom_start=301, server_time_ms=1500000
            )
            srv2 = _MockX11Server(
                root / "X0_b2", resource_base=0x01800000, root_window=0x700, atom_start=412, server_time_ms=25000
            )
            prx1 = X11ProtocolProxy(root / "X0_b1", root / "X90_b1", name="X11TimeB1")
            prx2 = X11ProtocolProxy(root / "X0_b2", root / "X90_b2", name="X11TimeB2")
            try:
                prx1.start()
                cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                cli.settimeout(3.0)
                cli.connect(str(root / "X90_b1"))

                # Handshake
                cli.sendall(struct.pack("<BBHHHH2x", ord("l"), 0, 11, 0, 0, 0))
                shdr = cli.recv(8)
                cli.recv(struct.unpack_from("<H", shdr, 6)[0] * 4)

                # Intern WM_PROTOCOLS & WM_TAKE_FOCUS
                for aname in (b"WM_PROTOCOLS", b"WM_TAKE_FOCUS"):
                    apad = b"\x00" * (_pad4(len(aname)) - len(aname))
                    cli.sendall(struct.pack("<BBHHH", 16, 0, (8 + len(aname) + len(apad)) // 4, len(aname), 0) + aname + apad)
                    cli.recv(32)
                wm_proto_b1 = srv1.atoms["WM_PROTOCOLS"]
                wm_take_b1 = srv1.atoms["WM_TAKE_FOCUS"]

                # Create & Map game window 0x02400001
                wid_b1 = 0x02400001
                cli.sendall(struct.pack("<BBHIIhhHHHHII", 1, 24, 8, wid_b1, 0x500, 0, 0, 1920, 1080, 0, 1, 0x21, 0))
                cli.sendall(struct.pack("<BBHI", 8, 0, 2, wid_b1))
                # Trigger a PropertyNotify at Boot 1 server_time_ms = 1,500,000
                cli.sendall(struct.pack("<BBHIIIB3xI", 18, 2, 6, wid_b1, 39, 31, 8, 0))
                ev = cli.recv(32)
                self.assertEqual(ev[0], 28)
                self.assertEqual(struct.unpack_from("<I", ev, 12)[0], 1500000)

                # Sync before pause
                cli.sendall(struct.pack("<BBH", 43, 0, 1))
                cli.recv(32)

                prx1.pause_for_checkpoint()
                inodes = prx1.get_active_client_peer_inodes()
                state = prx1.export_state(allowed_inodes=set(inodes))
                cli.close()
                prx1.stop()

                self.assertEqual(state["last_server_time"], 1500000)

                # Cold-boot reconnect with defer_map_windows={wid_b1}
                prx2.start()
                remap = prx2.cold_reconnect_from_state(state, defer_map_windows={wid_b1})
                self.assertEqual(remap, {wid_b1: 0x01800001})

                # MapWindow (op 8) MUST be deferred (not sent before THAW!)
                self.assertNotIn(8, [op for op, _s, _p in srv2.received_requests])
                # Time offset MUST shift Boot 2's 25,000ms past Boot 1's 1,500,000ms (+2000ms margin)
                self.assertEqual(prx2._time_offset, (1500000 + 2000 - 25000) & 0xFFFFFFFF)

                pairs = prx2.prepare_restore_inherit_fds(allowed_inodes=set(inodes))
                rcli = pairs[inodes[0]]
                rcli.settimeout(3.0)
                prx2.resume_after_restore()

                # 1. Server -> Client: Boot 2 Gamescope sends WM_TAKE_FOCUS with time = 25,500ms.
                #    Proxy MUST shift it to 1,502,500ms (> Boot 1's 1,500,000ms focus_time_prop)!
                wm_proto_b2 = srv2.atoms["WM_PROTOCOLS"]
                wm_take_b2 = srv2.atoms["WM_TAKE_FOCUS"]
                take_focus_msg = struct.pack(
                    "<BBHIIIIIII",
                    33,  # ClientMessage
                    32,  # format=32
                    1,
                    0x01800001,
                    wm_proto_b2,
                    wm_take_b2,
                    25500,
                    0,
                    0,
                    0,
                )
                srv2.client_conns[-1].sendall(take_focus_msg)
                got_ev = rcli.recv(32)
                self.assertEqual(got_ev[0], 33)
                self.assertEqual(struct.unpack_from("<I", got_ev, 4)[0], wid_b1)
                self.assertEqual(struct.unpack_from("<I", got_ev, 8)[0], wm_proto_b1)
                self.assertEqual(struct.unpack_from("<I", got_ev, 12)[0], wm_take_b1)
                self.assertEqual(struct.unpack_from("<I", got_ev, 16)[0], 1502500)

                # 2. Client -> Server: Wine sends SetInputFocus(op=42) with Boot 1 time 1,501,000ms
                #    (maps safely to 24,000ms <= 25,000ms!) AND a future time 1,550,000ms (clamps to CurrentTime=0!)
                rcli.sendall(struct.pack("<BBHII", 42, 2, 3, wid_b1, 1501000))
                rcli.sendall(struct.pack("<BBHII", 42, 2, 3, wid_b1, 1550000))
                rcli.sendall(struct.pack("<BBH", 43, 0, 1))
                rcli.recv(32)

                sif_reqs = [pkt for op, _s, pkt in srv2.received_requests if op == 42]
                self.assertEqual(len(sif_reqs), 2)
                self.assertEqual(struct.unpack_from("<II", sif_reqs[0], 4), (0x01800001, 24000))
                self.assertEqual(struct.unpack_from("<II", sif_reqs[1], 4), (0x01800001, 0))
                rcli.close()
            finally:
                prx1.stop()
                prx2.stop()
                srv1.stop()
                srv2.stop()

    def test_dev_meta_pre_disconnect_fallback_for_vanished_steam_virtual_pad(self) -> None:
        """Virtual Xbox 360 event nodes destroyed when Steam sentinel exits before criu dump MUST
        still be captured via pre_identities and safely remapped/nullified on Boot 2."""
        from quick_resume_daemon.criu_session import (
            capture_dev_meta_identities,
            rewrite_dev_meta_for_current_boot,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images = root / "criu_images"
            images.mkdir()
            (images / "sqr-dev-10.meta").write_text("2050\t/dev/input/event22 (deleted)\n", encoding="utf-8")
            (images / "sqr-dev-11.meta").write_text("2050\t/dev/input/event23\n", encoding="utf-8")

            # Live sysfs after Steam destroyed event22 & event23 (empty!)
            sys_post = root / "sys_post"
            sys_post.mkdir()
            pre_ident = {
                "/dev/input/event22": {
                    "kind": "event",
                    "id_str": "0003:045e:028e",
                    "name": "Microsoft X-Box 360 pad",
                    "phys": "",
                }
            }
            captured = capture_dev_meta_identities(images, sys_root=sys_post, pre_identities=pre_ident)
            self.assertIn("sqr-dev-10.meta", captured)
            self.assertEqual(captured["sqr-dev-10.meta"]["name"], "Microsoft X-Box 360 pad")
            self.assertIn("sqr-dev-11.meta", captured)

            # Boot 2: event22 is now an unrelated keyboard! Both stale fds must redirect to /dev/null!
            sys2 = root / "sys_boot2"
            (sys2 / "class/input/event22/device/id").mkdir(parents=True)
            (sys2 / "class/input/event22/device/name").write_text("Unrelated Keyboard\n", encoding="utf-8")
            (sys2 / "class/input/event22/device/id/bustype").write_text("0003\n", encoding="utf-8")
            (sys2 / "class/input/event22/device/id/vendor").write_text("1532\n", encoding="utf-8")
            (sys2 / "class/input/event22/device/id/product").write_text("0298\n", encoding="utf-8")

            stats = rewrite_dev_meta_for_current_boot(images, captured, sys_root=sys2)
            self.assertEqual(stats, {"matched_same": 0, "remapped": 0, "nullified": 2})
            self.assertEqual((images / "sqr-dev-10.meta").read_text(encoding="utf-8"), "2050\t/dev/null\n")
            self.assertEqual((images / "sqr-dev-11.meta").read_text(encoding="utf-8"), "2050\t/dev/null\n")

    def test_x11_window_ximage_data_uses_c_void_p_and_no_duplicate_helpers(self) -> None:
        """Exact regression for DS:A / Torchlight III SIGSEGV during thumbnail capture:
        _XImage.data MUST be ctypes.c_void_p (not c_char_p, which truncates at the first 0x00
        pixel byte and makes ctypes.string_at read 15-33 MiB past the Python heap!)."""
        import ctypes
        from quick_resume_daemon import x11_window

        fields = dict(x11_window._XImage._fields_)
        self.assertIs(fields["data"], ctypes.c_void_p)

        # Simulate a 4x2 BGRA32 XImage starting with NUL black pixels (0x00, 0x00, 0x00, 0xFF)
        pixel_buf = ctypes.create_string_buffer(b"\x00\x00\x00\xff\x11\x22\x33\xff" * 4, 32)
        img = x11_window._XImage()
        img.width = 4
        img.height = 2
        img.bytes_per_line = 16
        img.bits_per_pixel = 32
        img.data = ctypes.addressof(pixel_buf)
        raw = ctypes.string_at(int(img.data), 32)
        self.assertEqual(len(raw), 32)
        self.assertEqual(raw[:8], b"\x00\x00\x00\xff\x11\x22\x33\xff")

        src = (
            Path(__file__).resolve().parents[1]
            / "daemon"
            / "src"
            / "quick_resume_daemon"
            / "x11_window.py"
        ).read_text(encoding="utf-8")
        self.assertEqual(src.count("def capture_window_thumbnail("), 1)
        self.assertNotIn("lib.XDestroyImage = None", src)

    def test_vk_layer_query_pool_stranded_post_thaw_protection(self) -> None:
        """Exact regression for Aero GPX cold-boot black screen (RenderThread 1 spinning forever
        in vkGetQueryPoolResults on a torn-frame-dropped query slot)."""
        repo = Path(__file__).resolve().parents[1]
        hooks_src = (repo / "vk_layer" / "src" / "dispatch_hooks.cpp").read_text(encoding="utf-8")
        entry_src = (repo / "vk_layer" / "src" / "layer_entry.cpp").read_text(encoding="utf-8")
        evict_src = (repo / "vk_layer" / "src" / "vram_eviction.cpp").read_text(encoding="utf-8")
        gen_src = (repo / "vk_layer" / "scripts" / "gen_dispatch.py").read_text(encoding="utf-8")

        self.assertIn("hook_vkGetQueryPoolResults", hooks_src)
        self.assertIn("complete_dropped_query_slots", hooks_src)
        self.assertIn("complete_dropped_query_slots", evict_src)
        self.assertIn("SQR_MATCH_DEV(vkGetQueryPoolResults)", entry_src)
        self.assertIn("SQR_MATCH_DEV(vkCmdEndQuery)", entry_src)
        self.assertIn('"vkGetQueryPoolResults"', gen_src)

        so_path = repo / "vk_layer" / "build" / "libVkLayer_STEAM_QUICK_RESUME.so"
        self.assertTrue(so_path.is_file())
        self.assertIn(b"Unblocked stranded", so_path.read_bytes())

    def test_compat_32bit_userfaultfd_seccomp_and_reboot_ipv6_nonlocal_bind(self) -> None:
        """Exact regressions for:
        1. RS:Dragonwilds CRIU dump failure on 32-bit compat Wine task opening anon_inode:[userfaultfd].
        2. Pathogenic cold-boot CRIU restore failure on rotated IPv6 privacy address (EADDRNOTAVAIL).
        3. Stale cold-boot snapshot left in store after failed cold-boot auto-resume fallback."""
        import importlib.util

        repo = Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location(
            "sqr_criu_helper_test_mod", repo / "scripts" / "sqr_criu_helper.py"
        )
        assert spec is not None and spec.loader is not None
        helper_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(helper_mod)

        # 1. Verify seccomp snippet compiles as valid Python inside the subreaper trampoline
        snippet = helper_mod._build_userfaultfd_seccomp_snippet()
        trampoline = (
            "import ctypes, os, sys; "
            "uid, gid = sys.argv[1], sys.argv[2]; "
            "os.setsid(); "
            'libc = ctypes.CDLL("libc.so.6"); '
            "libc.prctl(36, 1, 0, 0, 0); "
            "libc.unshare(0x08000000); "
            + snippet
            + 'os.execvp("setpriv", ["setpriv", f"--reuid={uid}", f"--regid={gid}", "--init-groups", "--", *sys.argv[3:]])'
        )
        compile(trampoline, "<subreaper_trampoline>", "exec")
        self.assertIn("0xC000003E", snippet)  # AUDIT_ARCH_X86_64
        self.assertIn("0x40000003", snippet)  # AUDIT_ARCH_I386
        self.assertIn("323", snippet)         # x86_64 __NR_userfaultfd
        self.assertIn("374", snippet)         # i386 __NR_userfaultfd

        # 2. Verify ip_nonlocal_bind + --tcp-close retry fallback on reboot IP change
        helper_src = (repo / "scripts" / "sqr_criu_helper.py").read_text(encoding="utf-8")
        self.assertIn("/proc/sys/net/ipv4/ip_nonlocal_bind", helper_src)
        self.assertIn("/proc/sys/net/ipv6/ip_nonlocal_bind", helper_src)

        criu_src = (
            repo / "daemon" / "src" / "quick_resume_daemon" / "criu_session.py"
        ).read_text(encoding="utf-8")
        self.assertIn("Cannot assign requested address", criu_src)
        self.assertIn("retrying once with --tcp-close fallback", criu_src)

        # 3. Verify sleepymachine_wrap discards failed cold-boot slot before launching fresh
        wrap_src = (repo / "scripts" / "sleepymachine_wrap.py").read_text(encoding="utf-8")
        self.assertIn("store.discard_slot(cold_slot_id)", wrap_src)

    def test_dbus_keepalive_no_eof_x11_render_and_dynamic_restore_pid_bump(self) -> None:
        """Exact regressions for:
        1. Pathogenic (Godot/libdbus-1) calling _exit(1) 10ms after cold-boot criu restore
           because missing D-Bus sockets received immediate EOF from closed peer_end.
        2. X11ProtocolProxy translating RENDER CreatePicture/CreateCursor XIDs after cold boot.
        3. Dynamic ns_last_pid above max dumped TID + killing hung criu restore tree on timeout."""
        import struct
        from quick_resume_daemon.wayland_proxy import GameProxyBundle
        from quick_resume_daemon.x11_protocol import X11ProtocolProxy, _X11ChannelProto

        # 1. keepalive_inodes MUST NOT send EOF; non-keepalive missing inodes still send EOF
        with tempfile.TemporaryDirectory() as td:
            bundle = GameProxyBundle(session_dir=Path(td) / "proxies", uid=os.getuid())
            inodes, _args, _fds = bundle.prepare_restore_inherit_fds(
                allowed_inodes={1001, 1002},
                nonblock_inodes={1001, 1002},
                keepalive_inodes={1001},
            )
            try:
                # Inode 1001 (D-Bus keepalive): peer stays open -> EAGAIN/BlockingIOError (NOT EOF!)
                with self.assertRaises(BlockingIOError):
                    inodes[1001].recv(16)
                # Inode 1002 (non-keepalive): peer closed -> clean EOF (b"")
                self.assertEqual(inodes[1002].recv(16), b"")
                self.assertEqual(len(bundle._held_idle_peers), 1)
            finally:
                for s in inodes.values():
                    s.close()
                bundle.stop_all()
            self.assertEqual(len(bundle._held_idle_peers), 0)

        # 2. RENDER CreatePicture (sub=4) & CreateCursor (sub=27) XID translation
        prx = X11ProtocolProxy(Path("/tmp/unused-up"), Path("/tmp/unused-listen"))
        prx._xid_base_c2s[0x00400000] = 0x01200000
        proto = _X11ChannelProto(channel_id=1, byte_order="l", translating=True)
        proto.major_to_ext[138] = "RENDER"
        proto.ext_major_c2s[138] = 142
        # RENDER CreateCursor: major=138, sub=27, len=4 words, cid=0x00400005, src_pic=0x00400004, x=0, y=0
        pkt = struct.pack("<BBHIIHH", 138, 27, 4, 0x00400005, 0x00400004, 0, 0)
        out = prx._translate_c2u_request_locked(proto, pkt, "<")
        maj, sub, _ln, new_cid, new_pic, _x, _y = struct.unpack("<BBHIIHH", out)
        self.assertEqual((maj, sub), (142, 27))
        self.assertEqual(new_cid, 0x01200005)
        self.assertEqual(new_pic, 0x01200004)

        # 3. Dynamic criu_start_pid + killpg cleanup on restore timeout + prioritized diag
        repo = Path(__file__).resolve().parents[1]
        helper_src = (repo / "scripts" / "sqr_criu_helper.py").read_text(encoding="utf-8")
        self.assertIn("criu_start_pid = max(20000, max_img_pid + 500)", helper_src)
        self.assertIn("os.killpg(proc.pid, signal.SIGKILL)", helper_src)
        self.assertIn("priority_bt", helper_src)

    def test_startup_hang_watchdog_catches_ue5_heartbeat_cpu_and_env_order(self) -> None:
        """Exact regression for RS:Dragonwilds startup hang (cpu=3.5-7.9%, sc=0, vram=16MiB,
        rss=1503MiB, x11=0, pulse=0) where the old cpu_pct<2.0 gate prevented diag --bt capture,
        plus verifying STEAM_QUICK_RESUME_STORE is applied before SnapshotStore in wrapper."""
        from quick_resume_daemon.criu_session import is_startup_hang_sample

        # Exact RS:DW deadlocked telemetry samples (5.4% and 7.9% heartbeat CPU) MUST trigger!
        self.assertTrue(
            is_startup_hang_sample(
                tracked_swapchains=0,
                present_count=0,
                x11_delta_bytes=0,
                pulse_delta_bytes=0,
                cpu_pct=5.4,
                vram_mib=16.0,
                prev_vram_mib=16.0,
                rss_mib=1503.2,
                prev_rss_mib=1503.2,
            )
        )
        self.assertTrue(
            is_startup_hang_sample(
                tracked_swapchains=0,
                present_count=0,
                x11_delta_bytes=0,
                pulse_delta_bytes=0,
                cpu_pct=7.9,
                vram_mib=16.0,
                prev_vram_mib=16.0,
                rss_mib=1503.2,
                prev_rss_mib=1501.4,
            )
        )
        # First sample (no baseline yet) must NOT trigger
        self.assertFalse(
            is_startup_hang_sample(0, 0, 0, 0, 5.0, 16.0, None, 1503.2, None)
        )
        # Active shader compilation / asset loading (high CPU or growing RSS or growing VRAM) must NOT trigger
        self.assertFalse(
            is_startup_hang_sample(0, 0, 0, 0, 28.0, 16.0, 16.0, 1503.2, 1503.2)
        )
        self.assertFalse(
            is_startup_hang_sample(0, 0, 0, 0, 5.0, 16.0, 16.0, 1520.0, 1503.2)
        )
        self.assertFalse(
            is_startup_hang_sample(0, 0, 0, 0, 5.0, 20.0, 16.0, 1503.2, 1503.2)
        )
        # Active X11/Pulse or swapchain created must NOT trigger
        self.assertFalse(
            is_startup_hang_sample(0, 0, 64, 0, 5.0, 16.0, 16.0, 1503.2, 1503.2)
        )
        self.assertFalse(
            is_startup_hang_sample(1, 0, 0, 0, 5.0, 16.0, 16.0, 1503.2, 1503.2)
        )

        # Verify wrapper applies extra_env BEFORE constructing SnapshotStore
        repo = Path(__file__).resolve().parents[1]
        wrap_src = (repo / "scripts" / "sleepymachine_wrap.py").read_text(encoding="utf-8")
        idx_apply = wrap_src.index("for k, v in extra_env.items():")
        idx_store = wrap_src.index("store = SnapshotStore(store_dir)")
        self.assertLess(idx_apply, idx_store)

    def test_x11_lock_diag_tree_permission_resilience_and_env_redaction(self) -> None:
        """Regression test for Option 1 startup-deadlock diagnostics:
        1. `build_sanitized_launch_env_summary` captures all Gaming Mode X11/Vulkan/Proton/MangoHud/LD_*
           env vars while redacting tokens/secrets/cookies/keys.
        2. `_snapshot_tree_processes` still returns process rows when `/proc/<p>/syscall` raises
           `PermissionError` (which previously suppressed both LIVE STALL TREE and sibling diag).
        3. `_capture_live_stall_diag` logs `LIVE STALL X11 LOCK` on its own non-truncated line and
           inspects sibling Wine processes (`wineserver`, `explorer.exe`).
        """
        from unittest import mock
        from quick_resume_daemon.criu_session import (
            CriuGameSession,
            build_sanitized_launch_env_summary,
        )

        raw_env = {
            "DISPLAY": ":1",
            "XAUTHORITY": "/run/user/1000/xauth_abc",
            "LD_PRELOAD": "/usr/lib/libMangoHud.so",
            "LD_LIBRARY_PATH": "/home/deck/.local/share/Steam/ubuntu12_32:" + ("x" * 400),
            "VK_INSTANCE_LAYERS": "VK_LAYER_MANGOHUD_overlay_x86_64",
            "MANGOHUD_CONFIGFILE": "/run/user/1000/mangohud.conf",
            "PROTON_NO_NTSYNC": "1",
            "WINE_DISABLE_QPC_TSC": "1",
            "XCURSOR_THEME": "Adwaita",
            "GAMESCOPE_WAYLAND_DISPLAY": "gamescope-0",
            "SDL_VIDEO_DRIVER": "x11",
            "STEAM_COMPAT_DATA_PATH": "/tmp/pfx",
            "SteamAppId": "1374490",
            # Secrets MUST be redacted even if their prefix matches!
            "STEAM_TOKEN": "supersecret",
            "STEAM_SESSION_ID": "sess-123",
            "PROTON_AUTH_SECRET": "nope",
            "LD_API_KEY": "nope",
            "WINE_COOKIE": "nope",
            "STEAM_PASSWORD": "nope",
            "STEAM_TICKET": "nope",
            # Empty values and unrelated vars MUST be omitted
            "VK_EMPTY": "",
            "UNRELATED_VAR": "ignore_me",
        }
        summary = build_sanitized_launch_env_summary(raw_env)
        for keep in (
            "DISPLAY",
            "XAUTHORITY",
            "LD_PRELOAD",
            "LD_LIBRARY_PATH",
            "VK_INSTANCE_LAYERS",
            "MANGOHUD_CONFIGFILE",
            "PROTON_NO_NTSYNC",
            "WINE_DISABLE_QPC_TSC",
            "XCURSOR_THEME",
            "GAMESCOPE_WAYLAND_DISPLAY",
            "SDL_VIDEO_DRIVER",
            "STEAM_COMPAT_DATA_PATH",
            "SteamAppId",
        ):
            self.assertIn(keep, summary)
        self.assertEqual(len(summary["LD_LIBRARY_PATH"]), 320)
        for secret in (
            "STEAM_TOKEN",
            "STEAM_SESSION_ID",
            "PROTON_AUTH_SECRET",
            "LD_API_KEY",
            "WINE_COOKIE",
            "STEAM_PASSWORD",
            "STEAM_TICKET",
            "VK_EMPTY",
            "UNRELATED_VAR",
        ):
            self.assertNotIn(secret, summary)

        # Verify `_snapshot_tree_processes` survives PermissionError on `/proc/<p>/syscall`
        with tempfile.TemporaryDirectory(prefix="sqr-diag-unit-") as td:
            logs: list[str] = []

            class _FakeRunner:
                def __init__(self) -> None:
                    self.calls: list[list[str]] = []

                def run(self, args: list[str], timeout: float = 10.0) -> dict:
                    self.calls.append(list(args))
                    if "--bt" in args:
                        return {
                            "ok": True,
                            "pid": int(args[args.index("--pid") + 1]),
                            "x11_lock": [
                                "SQR_GDI_DISP=0x1111",
                                "SQR_LOCK_LEVEL=1 SQR_LOCK_THREAD=0x7f00 SQR_LOCK_MUTEX_OWNER=154",
                            ],
                            "gdb_threads": ['1 Thread 0x7f00 (LWP 154) "GameThread"'],
                            "key_maps": ["7f00:/usr/lib/libX11.so.6.4.0"],
                            "bt": ["Thread 1 (LWP 154): #0 _XDisplayLockWait"],
                        }
                    return {"ok": True, "pid": int(args[args.index("--pid") + 1]), "wchan": "do_epoll_wait"}

            runner = _FakeRunner()
            sess = CriuGameSession(
                title="TestGame",
                app_id="1374490",
                cwd=Path(td),
                session_dir=Path(td) / "sess",
                runner=runner,  # type: ignore[arg-type]
                log_fn=logs.append,
            )
            sess.pid = 1000

            orig_read_text = Path.read_text

            def _fake_read_text(p: Path, *a, **kw) -> str:
                s = str(p)
                if s.startswith("/proc/1000/"):
                    if s.endswith("/comm"):
                        return "RSDragonwilds-W\n"
                    if s.endswith("/syscall"):
                        raise PermissionError("EACCES on /proc/pid/syscall")
                    if s.endswith("/wchan"):
                        return "futex_wait_queue\n"
                    if s.endswith("/stat"):
                        return "1000 (RSDragonwilds-W) S 1 1 1 0\n"
                    if s.endswith("/status"):
                        return "Name:\tRSDragonwilds-W\nVmRSS:\t204800 kB\n"
                if s.startswith("/proc/1001/"):
                    if s.endswith("/comm"):
                        return "wineserver\n"
                    if s.endswith("/syscall"):
                        raise PermissionError("EACCES on /proc/pid/syscall")
                    if s.endswith("/wchan"):
                        return "do_epoll_wait\n"
                    if s.endswith("/stat"):
                        return "1001 (wineserver) S 1000 1 1 0\n"
                    if s.endswith("/status"):
                        return "Name:\twineserver\nVmRSS:\t16384 kB\n"
                return orig_read_text(p, *a, **kw)

            with (
                mock.patch("quick_resume_daemon.criu_session._collect_tree_pids", return_value={1000, 1001}),
                mock.patch.object(Path, "read_text", _fake_read_text),
            ):
                rows = sess._snapshot_tree_processes()
                self.assertEqual(len(rows), 2)
                self.assertEqual(rows[0]["comm"], "RSDragonwilds-W")
                self.assertEqual(rows[0]["sc"], "")
                self.assertEqual(rows[0]["wchan"], "futex_wait_queue")
                self.assertEqual(rows[1]["comm"], "wineserver")

                with (
                    mock.patch("quick_resume_daemon.criu_session.is_pid_alive", return_value=True),
                    mock.patch("quick_resume_daemon.criu_session.shutil.which", return_value="/usr/bin/gdb"),
                ):
                    sess._launch_env_summary = summary
                    sess._capture_live_stall_diag("startup hang (15s, sc=0)", {})

            x11_lines = [ln for ln in logs if ln.startswith("LIVE STALL X11 LOCK (PID 1000):")]
            diag_lines = [ln for ln in logs if ln.startswith("LIVE STALL DIAG (PID 1000):")]
            sib_lines = [ln for ln in logs if ln.startswith("LIVE STALL SIBLING DIAG (wineserver PID 1001):")]
            self.assertEqual(len(x11_lines), 1)
            self.assertIn("SQR_LOCK_LEVEL=1", x11_lines[0])
            self.assertIn("libX11.so.6.4.0", x11_lines[0])
            self.assertEqual(len(diag_lines), 1)
            self.assertNotIn("SQR_LOCK_LEVEL=1", diag_lines[0])
            self.assertIn("_XDisplayLockWait", diag_lines[0])
            self.assertEqual(len(sib_lines), 1)

    def test_post_reboot_second_cycle_keepalive_handoff_and_overlay_preload_strip(self) -> None:
        """Regressions for 20261225-050415 report:
        1. After cold-boot resume, held keepalive socketpairs (`_held_idle_peers`) MUST be
           discovered by `get_held_idle_client_inodes()`, included in `dumped_inodes` &
           `dumped_keepalive_inodes`, and passed via `--inherit-fd` on the 2nd+ warm resume
           (otherwise CRIU SIGSEGVs in `unix_sk_connect` on unnamed peers, e.g. PID 13).
        2. `gameoverlayrenderer.so` is stripped from `LD_PRELOAD` while preserving
           `libsqr_steam_shim.so` and other user preloads.
        """
        import os
        import socket
        from quick_resume_daemon.wayland_proxy import GameProxyBundle

        with tempfile.TemporaryDirectory(prefix="sqr-keepalive-cycle2-") as td:
            bundle = GameProxyBundle(session_dir=Path(td) / "proxies", uid=os.getuid())
            try:
                # Cycle 1 (cold-boot resume): D-Bus inode 70001 gets a keepalive socketpair
                ino_map1, args1, _fds1 = bundle.prepare_restore_inherit_fds(
                    allowed_inodes={70001},
                    nonblock_inodes={70001},
                    keepalive_inodes={70001},
                )
                self.assertIn(70001, ino_map1)
                self.assertEqual(len(bundle._held_idle_peers), 1)
                peer_sock1 = bundle._held_idle_peers[0]
                cli_sock1 = ino_map1[70001]
                peer_ino1 = int(os.fstat(peer_sock1.fileno()).st_ino)
                cli_ino1 = int(os.fstat(cli_sock1.fileno()).st_ino)

                # Cycle 2 suspend: `get_held_idle_client_inodes()` must discover `cli_ino1`
                discovered = bundle.get_held_idle_client_inodes(peer_map={peer_ino1: cli_ino1})
                self.assertEqual(discovered, [cli_ino1])

                # Cycle 2 warm resume: old peer is closed & replaced with fresh keepalive `--inherit-fd`
                ino_map2, args2, _fds2 = bundle.prepare_restore_inherit_fds(
                    allowed_inodes={cli_ino1},
                    nonblock_inodes={cli_ino1},
                    keepalive_inodes={cli_ino1},
                )
                self.assertIn(cli_ino1, ino_map2)
                self.assertTrue(any(f":socket:[{cli_ino1}]" in a for a in args2))
                self.assertEqual(peer_sock1.fileno(), -1)  # old peer closed cleanly (no fd leak!)
                self.assertEqual(len(bundle._held_idle_peers), 1)
                self.assertGreaterEqual(bundle._held_idle_peers[0].fileno(), 0)
                cli_sock1.close()
                ino_map2[cli_ino1].close()
            finally:
                bundle.stop_all()

        # Verify criu_session.py wires held_idle_inodes + unconditional keepalive_inodes + overlay strip
        repo = Path(__file__).resolve().parents[1]
        cs_src = (repo / "daemon" / "src" / "quick_resume_daemon" / "criu_session.py").read_text(encoding="utf-8")
        self.assertIn("held_idle_inodes = set(self.bundle.get_held_idle_client_inodes())", cs_src)
        self.assertIn("keepalive_inodes=self.dumped_keepalive_inodes if self.dumped_keepalive_inodes else None", cs_src)
        self.assertIn('Path(tok).name != "gameoverlayrenderer.so"', cs_src)

    def test_x11_proxy_hides_mit_shm_and_tags_steam_game_windows(self) -> None:
        """Regressions for 20261225-054905 & 055246 reports:
        1. `X11ProtocolProxy` masks `QueryExtension("MIT-SHM")` as `present=0` in BOTH
           normal passthrough mode (including split-read chunks!) and cold-boot translating mode,
           preventing fatal `BadValue (X_ShmPutImage)` crashes across `CLONE_NEWIPC` namespaces,
           while leaving other extensions (e.g. `DRI3`) untouched.
        2. `X11ProtocolProxy` fires `on_window_event` on top-level non-InputOnly CreateWindow /
           MapWindow (ignoring InputOnly & child windows) AND stamps `STEAM_GAME = CARDINAL(app_id)`
           during `cold_reconnect_from_state()` even when not present in Boot 1's recorded properties.
        """
        with tempfile.TemporaryDirectory(prefix="sqr-x11-shm-sg-") as td:
            root = Path(td)
            srv1 = _MockX11Server(root / "up1", resource_base=0x00400000, root_window=0x100)
            srv2 = _MockX11Server(root / "up2", resource_base=0x00A00000, root_window=0x500)
            seen_wids: list[int] = []
            prx1 = X11ProtocolProxy(
                root / "up1", root / "prx1", name="X11MitShm1", on_window_event=seen_wids.append
            )
            prx2 = X11ProtocolProxy(root / "up2", root / "prx2", name="X11MitShm2")

            def _recv_exact(sock: socket.socket, n: int) -> bytes:
                buf = bytearray()
                while len(buf) < n:
                    chunk = sock.recv(n - len(buf))
                    if not chunk:
                        raise EOFError("unexpected EOF")
                    buf.extend(chunk)
                return bytes(buf)

            try:
                prx1.start()
                cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                cli.settimeout(3.0)
                cli.connect(str(root / "prx1"))
                cli.sendall(struct.pack("<BxHHHH2x", ord("l"), 11, 0, 0, 0))
                shdr = _recv_exact(cli, 8)
                _recv_exact(cli, struct.unpack_from("<H", shdr, 6)[0] * 4)

                # QueryExtension("MIT-SHM") MUST return present=0, major=0, ev=0, err=0!
                shm_name = b"MIT-SHM"
                shm_pad = b"\x00" * ((4 - (len(shm_name) % 4)) % 4)
                cli.sendall(
                    struct.pack("<BBHHH", 98, 0, (8 + len(shm_name) + len(shm_pad)) // 4, len(shm_name), 0)
                    + shm_name
                    + shm_pad
                )
                shm_rep = _recv_exact(cli, 32)
                self.assertEqual(shm_rep[0], 1)
                self.assertEqual(list(shm_rep[8:12]), [0, 0, 0, 0])

                # Other extensions (e.g. XInputExtension) MUST still pass through as present=1!
                xi_name = b"XInputExtension"
                xi_pad = b"\x00" * ((4 - (len(xi_name) % 4)) % 4)
                cli.sendall(
                    struct.pack("<BBHHH", 98, 0, (8 + len(xi_name) + len(xi_pad)) // 4, len(xi_name), 0)
                    + xi_name
                    + xi_pad
                )
                xi_rep = _recv_exact(cli, 32)
                self.assertEqual(xi_rep[0], 1)
                self.assertEqual(xi_rep[8], 1)
                self.assertGreaterEqual(xi_rep[9], 128)

                # Create top-level InputOutput window (0x00400001), InputOnly (0x00400002), and child (0x00400003)
                top_wid = 0x00400001
                io_wid = 0x00400002
                child_wid = 0x00400003
                cli.sendall(struct.pack("<BBHIIhhHHHHII", 1, 24, 8, top_wid, 0x100, 0, 0, 1280, 800, 0, 1, 0x21, 0))
                cli.sendall(struct.pack("<BBHIIhhHHHHII", 1, 0, 8, io_wid, 0x100, 0, 0, 1, 1, 0, 2, 0, 0))
                cli.sendall(struct.pack("<BBHIIhhHHHHII", 1, 24, 8, child_wid, top_wid, 0, 0, 640, 480, 0, 1, 0x21, 0))
                cli.sendall(struct.pack("<BBHI", 8, 0, 2, top_wid))  # MapWindow(top_wid)
                # Sync with GetInputFocus
                cli.sendall(struct.pack("<BBH", 43, 0, 1))
                _recv_exact(cli, 32)

                # Callback fired ONLY for top_wid (on CreateWindow + MapWindow), never InputOnly or child!
                self.assertIn(top_wid, seen_wids)
                self.assertNotIn(io_wid, seen_wids)
                self.assertNotIn(child_wid, seen_wids)

                # Verify split-chunk MIT-SHM masking in _observe_u2c_locked directly
                proto = prx1._ensure_proto_locked(99)
                proto.server_setup_done = True
                proto.byte_order = "l"
                # 10 bytes of an earlier event already sent to client
                ev_full = bytes([28, 0]) + struct.pack("<H", 50) + (b"\xAA" * 28)
                proto.u2c_buf.extend(ev_full[:10])
                proto.pending_obs[51] = ("query_ext", "MIT-SHM")
                proto.pending_hide_ext_seqs.add(51)
                raw_shm_rep = struct.pack("<BBHI", 1, 0, 51, 0) + bytes([1, 130, 65, 128]) + (b"\x00" * 20)
                chunk1 = ev_full[10:] + raw_shm_rep[:16]
                chunk2 = raw_shm_rep[16:] + b"\xBB" * 8
                out1 = prx1._observe_u2c_locked(proto, chunk1)
                self.assertEqual(out1, ev_full[10:])
                out2 = prx1._observe_u2c_locked(proto, chunk2)
                self.assertEqual(len(out2), 32 + 8)
                self.assertEqual(list(out2[8:12]), [0, 0, 0, 0])
                self.assertEqual(out2[32:], b"\xBB" * 8)
                self.assertFalse(proto.u2c_patching)
                prx1._protos.pop(99, None)

                # Pause & export state for cold-boot reconnect with steam_game_id=1374490
                prx1.pause_for_checkpoint()
                inodes = prx1.get_active_client_peer_inodes()
                state = prx1.export_state(allowed_inodes=set(inodes))
                cli.close()
                prx1.stop()

                prx2.start()
                remap = prx2.cold_reconnect_from_state(state, steam_game_id=1374490)
                new_top = remap[top_wid]
                sg_atom = srv2.atoms.get("STEAM_GAME")
                self.assertIsNotNone(sg_atom, "cold_reconnect_from_state must intern STEAM_GAME")
                # Verify ChangeProperty(STEAM_GAME = CARDINAL(1374490)) was emitted for new_top
                sg_props = [
                    pkt
                    for op, _seq, pkt in srv2.received_requests
                    if op == 18
                    and struct.unpack_from("<III", pkt, 4) == (new_top, sg_atom, 6)
                    and struct.unpack_from("<I", pkt, 24)[0] == 1374490
                ]
                self.assertEqual(len(sg_props), 1, f"Expected STEAM_GAME=1374490 ChangeProperty on {hex(new_top)}")

                # Also verify translating mode hides MIT-SHM
                pairs = prx2.prepare_restore_inherit_fds(allowed_inodes=set(inodes))
                rcli = pairs[inodes[0]]
                rcli.settimeout(3.0)
                prx2.resume_after_restore()
                rcli.sendall(
                    struct.pack("<BBHHH", 98, 0, (8 + len(shm_name) + len(shm_pad)) // 4, len(shm_name), 0)
                    + shm_name
                    + shm_pad
                )
                shm_rep2 = _recv_exact(rcli, 32)
                self.assertEqual(shm_rep2[0], 1)
                self.assertEqual(list(shm_rep2[8:12]), [0, 0, 0, 0])
                rcli.close()
            finally:
                prx1.stop()
                prx2.stop()
                srv1.stop()
                srv2.stop()

    def test_terminate_serializes_concurrent_callers_and_saves_game_log_independently(self) -> None:
        """Regression for missing session-*-game.log on early exit (`05:47:59` & `05:48:56`):
        1. Concurrent `terminate()` calls must serialize on `_terminate_lock` so `serve_forever()`
           never exits while a worker thread is still saving `game.log` & cleaning `session_dir`.
        2. A failure copying to `/tmp/sleepymachine-last-game.log` must NOT prevent saving
           persistent `session-<app_id>-*-game.log`, and fatal X11 errors in `game.log` must be
           surfaced into the session log.
        """
        import shutil
        from unittest import mock
        from quick_resume_daemon.criu_session import CriuGameSession

        with tempfile.TemporaryDirectory(prefix="sqr-term-race-") as td:
            root = Path(td)
            plog_dir = root / "logs"
            plog_dir.mkdir()
            sess_dir = root / "sess"
            sess_dir.mkdir()
            logs: list[str] = []

            sess = CriuGameSession(
                title="RSDragonwilds",
                app_id="1374490",
                cwd=root,
                session_dir=sess_dir,
                log_fn=logs.append,
            )
            sess.state = "RUNNING"
            sess.game_log.write_text(
                "line1\nX Error of failed request:  BadValue (integer parameter out of range)\n"
                "  Major opcode of failed request:  130 (MIT-SHM)\n"
                "  Minor opcode of failed request:  3 (X_ShmPutImage)\n",
                encoding="utf-8",
            )

            orig_copyfile = shutil.copyfile
            copy_started = threading.Event()

            def _slow_failing_tmp_copy(src, dst, *a, **kw):
                if str(dst).startswith("/tmp/sleepymachine-last-"):
                    raise PermissionError("simulated /tmp copy failure")
                copy_started.set()
                time.sleep(0.15)
                return orig_copyfile(src, dst, *a, **kw)

            with (
                mock.patch("quick_resume_daemon.criu_session.get_persistent_log_dir", return_value=plog_dir),
                mock.patch("quick_resume_daemon.criu_session.shutil.copyfile", side_effect=_slow_failing_tmp_copy),
            ):
                t1 = threading.Thread(target=sess.terminate)
                t1.start()
                self.assertTrue(copy_started.wait(timeout=2.0))
                # Second caller MUST block until t1 finishes saving game.log & deleting sess_dir!
                t0 = time.monotonic()
                sess.terminate()
                elapsed = time.monotonic() - t0
                t1.join(timeout=2.0)

            self.assertGreaterEqual(elapsed, 0.08, "Second terminate() returned early before first finished!")
            saved_game_logs = list(plog_dir.glob("session-1374490-*-game.log"))
            self.assertEqual(len(saved_game_logs), 1)
            self.assertIn("MIT-SHM", saved_game_logs[0].read_text(encoding="utf-8"))
            self.assertTrue(any("game.log fatal tail:" in ln and "BadValue" in ln for ln in logs))
            self.assertFalse(sess_dir.exists(), "session_dir should be cleaned up after terminate()")

    def test_criu_helper_ghost_remap_prep_clears_stale_ghost_and_recreates_missing_parent(self) -> None:
        """Regression for 20261225-061905 (`criu/files-reg.c:467: Can't create ghost regfile: File exists`):
        Pure-stdlib CRIU `remap-fpath.img` + `files.img` parser MUST detect every GHOST remap,
        unlink stale `<orig>.cr.<hex>.ghost` leftovers before `criu restore`, recreate deleted
        parent directories (e.g. rotated Fossilize shader cache buckets), and clean up on failure.
        """
        import importlib.util

        helper_path = Path(__file__).resolve().parents[1] / "scripts" / "sqr_criu_helper.py"
        spec = importlib.util.spec_from_file_location("sqr_criu_helper_ghost_test", helper_path)
        assert spec is not None and spec.loader is not None
        hmod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hmod)

        def _varint(v: int) -> bytes:
            out = bytearray()
            while True:
                b = v & 0x7F
                v >>= 7
                if v:
                    out.append(b | 0x80)
                else:
                    out.append(b)
                    return bytes(out)

        def _pb_varint(field_num: int, val: int) -> bytes:
            return _varint((field_num << 3) | 0) + _varint(val)

        def _pb_bytes(field_num: int, data: bytes) -> bytes:
            return _varint((field_num << 3) | 2) + _varint(len(data)) + data

        def _write_img(path: Path, magic1: int, payloads: list[bytes]) -> None:
            buf = bytearray(struct.pack("<II", 0x54564319, magic1))
            for pl in payloads:
                buf.extend(struct.pack("<I", len(pl)))
                buf.extend(pl)
            path.write_bytes(bytes(buf))

        with tempfile.TemporaryDirectory(prefix="sqr-ghost-unit-") as td:
            root = Path(td)
            imgs = root / "criu_images"
            imgs.mkdir()

            bucket1 = root / "foz_bucket_1"
            bucket1.mkdir()
            orig1 = bucket1 / "steamapprun_pipeline_cache.1.foz"
            stale_ghost1 = Path(f"{orig1}.cr.1.ghost")
            stale_ghost1.write_bytes(b"stale leftover ghost")

            bucket2 = root / "deleted_bucket_2" / "nested"
            orig2 = bucket2 / "temp_cache.foz"
            ghost2 = Path(f"{orig2}.cr.a.ghost")

            # Build CRIU v1.1 remap-fpath.img (2 GHOST entries + 1 non-GHOST LINKED entry)
            _write_img(
                imgs / "remap-fpath.img",
                0x59133954,
                [
                    _pb_varint(1, 0x70A) + _pb_varint(2, 0x1) + _pb_varint(3, 1),
                    _pb_varint(1, 0x70B) + _pb_varint(2, 0xA) + _pb_varint(3, 1),
                    _pb_varint(1, 0x70C) + _pb_varint(2, 0x2) + _pb_varint(3, 0),  # LINKED, ignored
                ],
            )
            # Build CRIU v1.1 files.img (`file_entry { 1:type=1(REG), 2:id, 3:reg { 6:name } }`)
            _write_img(
                imgs / "files.img",
                0x56303138,
                [
                    _pb_varint(1, 1) + _pb_varint(2, 0x70A) + _pb_bytes(3, _pb_bytes(6, str(orig1).lstrip("/").encode())),
                    _pb_varint(1, 1) + _pb_varint(2, 0x70B) + _pb_bytes(3, _pb_bytes(6, str(orig2).lstrip("/").encode())),
                    _pb_varint(1, 1) + _pb_varint(2, 0x70C) + _pb_bytes(3, _pb_bytes(6, b"tmp/non_ghost.bin")),
                ],
            )

            prep = hmod._prepare_ghost_remap_paths(imgs)
            self.assertEqual(set(prep["ghost_paths"]), {str(stale_ghost1), str(ghost2)})
            self.assertEqual(prep["removed_stale_ghosts"], [str(stale_ghost1)])
            self.assertEqual(prep["created_parent_dirs"], [str(bucket2)])
            self.assertFalse(stale_ghost1.exists())
            self.assertTrue(bucket2.is_dir())

            # Failed restore cleanup must sweep any recreated ghost files
            ghost2.write_bytes(b"partial ghost")
            cleaned = hmod._cleanup_ghost_remap_paths(prep["ghost_paths"])
            self.assertEqual(cleaned, 1)
            self.assertFalse(ghost2.exists())

    def test_vk_layer_query_pool_cap_and_adaptive_burst_unblock(self) -> None:
        """Regression for 20261225-070050 cold-boot RS:Dragonwilds black screen:
        1. `WrappedCommandBuffer::kMaxRecordedQueries` must exceed UE5's >512 occlusion queries
           per torn-frame command buffer (>= 16384) so dropped torn-frame query completion never
           silently truncates queries #513+.
        2. `complete_dropped_query_slots()` must deduplicate in O(N) via `unordered_set`.
        3. `hook_vkGetQueryPoolResults()` must use adaptive fast-burst unblocking + signed log
           budget so a stranded-query burst never stalls past the 30s post-THAW window.
        """
        repo = Path(__file__).resolve().parents[1]
        ht_src = (repo / "vk_layer" / "include" / "handle_table.hpp").read_text(encoding="utf-8")
        ls_src = (repo / "vk_layer" / "include" / "layer_state.hpp").read_text(encoding="utf-8")
        ve_src = (repo / "vk_layer" / "src" / "vram_eviction.cpp").read_text(encoding="utf-8")
        dh_src = (repo / "vk_layer" / "src" / "dispatch_hooks.cpp").read_text(encoding="utf-8")

        self.assertIn("kMaxRecordedQueries = 32768", ht_src)
        self.assertIn("std::atomic<int32_t> query_unblock_log_budget", ls_src)
        self.assertIn("has_unblocked_query_since_thaw", ls_src)
        self.assertIn("std::unordered_set<uint64_t> seen_slots", ve_src)
        self.assertIn("fast_burst_unblock", dh_src)
        self.assertIn("std::chrono::milliseconds(10)", dh_src)

    def test_x11_protocol_proxy_sanitizes_unrecreated_cursors_after_cold_boot(self) -> None:
        """Regression for 20261225-071838 Torchlight III crash (`BadCursor` on `X_ChangeWindowAttributes`):
        Any Boot-1 cursor XID not recreated on Boot 2 (e.g. Wine `RENDER CreateCursor` / `CreateGlyphCursor`)
        MUST be translated to `None` (0) in ChangeWindowAttributes/CreateWindow/GrabPointer/ChangeActivePointerGrab,
        and `FreeCursor` / `RecolorCursor` on stale cursors MUST be rewritten in-place to `NoOperation` (op=127)
        while preserving sequence numbers and live recreated / post-reconnect cursors!
        """
        from quick_resume_daemon.x11_protocol import X11ProtocolProxy, _X11ChannelProto

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prx = X11ProtocolProxy(root / "up.sock", root / "listen.sock", name="X11CursorFix")
            prx._xid_mask = 0x001FFFFF
            prx._xid_base_c2s[0x05400000] = 0x00800000
            prx._xid_base_s2c[0x00800000] = 0x05400000
            # Only 0x05400010 was replayed via core CreateCursor; 0x05400075 was a RENDER cursor!
            prx._recreated_cursors = {0x05400010}

            proto = _X11ChannelProto(
                channel_id=17,
                byte_order="l",
                client_setup_done=True,
                server_setup_done=True,
                old_resource_base=0x05400000,
                new_resource_base=0x00800000,
                translating=True,
            )
            proto.extensions["RENDER"] = (139, 0, 142)
            proto.major_to_ext[139] = "RENDER"
            proto.ext_major_c2s[139] = 139

            # 1. ChangeWindowAttributes(wid=0x05400005, CWCursor=0x05400075 [stale!]) -> cursor becomes 0 (None)
            cwa_stale = struct.pack("<BBHIII", 2, 0, 4, 0x05400005, 1 << 14, 0x05400075)
            out1 = prx._process_c2u_translating_locked(proto, cwa_stale)
            self.assertEqual(len(out1), len(cwa_stale))
            op1, _, _, wid1, mask1, cur1 = struct.unpack("<BBHIII", out1)
            self.assertEqual(op1, 2)
            self.assertEqual(wid1, 0x00800005)
            self.assertEqual(mask1, 1 << 14)
            self.assertEqual(cur1, 0)

            # 2. ChangeWindowAttributes(wid=0x05400005, CWCursor=0x05400010 [recreated!]) -> translated to 0x00800010
            cwa_live = struct.pack("<BBHIII", 2, 0, 4, 0x05400005, 1 << 14, 0x05400010)
            out2 = prx._process_c2u_translating_locked(proto, cwa_live)
            _, _, _, _, _, cur2 = struct.unpack("<BBHIII", out2)
            self.assertEqual(cur2, 0x00800010)

            # 3. GrabPointer with stale cursor -> cursor field (+12 after hdr=4 -> offset 16) becomes 0
            gp_stale = struct.pack("<BBHIHBBII", 26, 1, 6, 0x05400005, 0, 1, 1, 0x05400005, 0x05400075) + struct.pack("<I", 0)
            out3 = prx._process_c2u_translating_locked(proto, gp_stale)
            self.assertEqual(struct.unpack_from("<I", out3, 16)[0], 0)

            # 4. FreeCursor on stale 0x05400075 -> rewritten in-place to 8-byte NoOperation (op=127, len=2)
            fc_stale = struct.pack("<BBHI", 95, 0, 2, 0x05400075)
            out4 = prx._process_c2u_translating_locked(proto, fc_stale)
            self.assertEqual(out4, struct.pack("<BBHI", 127, 0, 2, 0))

            # 5. Client creates a brand-new RENDER CreateCursor(cid=0x05400099) post-reconnect -> tracked & usable!
            rc_new = struct.pack("<BBHIIHH", 139, 27, 4, 0x05400099, 0x05400098, 0, 0)
            prx._process_c2u_translating_locked(proto, rc_new)
            self.assertIn(0x05400099, prx._recreated_cursors)
            cwa_new = struct.pack("<BBHIII", 2, 0, 4, 0x05400005, 1 << 14, 0x05400099)
            out5 = prx._process_c2u_translating_locked(proto, cwa_new)
            self.assertEqual(struct.unpack_from("<I", out5, 12)[0], 0x00800099)

            # 6. FreeCursor on live 0x05400099 -> forwarded translated AND removed from _recreated_cursors
            fc_live = struct.pack("<BBHI", 95, 0, 2, 0x05400099)
            out6 = prx._process_c2u_translating_locked(proto, fc_live)
            self.assertEqual(struct.unpack("<BBHI", out6), (95, 0, 2, 0x00800099))
            self.assertNotIn(0x05400099, prx._recreated_cursors)

    def test_cold_resume_slot_lock_prevents_concurrent_collision(self) -> None:
        """Regression for 20261225-071838 RS:Dragonwilds concurrent double cold-resume collision:
        Holding `acquire_cold_resume_lock(slot_id)` MUST block a second caller immediately and
        signal `is_cold_resume_in_progress(slot_id) == True` until released.
        """
        from quick_resume_daemon.criu_session import (
            acquire_cold_resume_lock,
            cold_resume_lock_path,
            is_cold_resume_in_progress,
            release_cold_resume_lock,
        )

        slot_id = f"unit_test_slot_{os.getpid()}_{int(time.time() * 1000)}"
        lock_file = cold_resume_lock_path(slot_id)
        try:
            self.assertFalse(is_cold_resume_in_progress(slot_id))
            fh1 = acquire_cold_resume_lock(slot_id)
            self.assertIsNotNone(fh1)
            self.assertTrue(is_cold_resume_in_progress(slot_id))
            fh2 = acquire_cold_resume_lock(slot_id)
            self.assertIsNone(fh2, "Second concurrent acquire_cold_resume_lock MUST fail non-blockingly!")
            release_cold_resume_lock(fh1)
            self.assertFalse(is_cold_resume_in_progress(slot_id))
            fh3 = acquire_cold_resume_lock(slot_id)
            self.assertIsNotNone(fh3)
            release_cold_resume_lock(fh3)
        finally:
            lock_file.unlink(missing_ok=True)

    def test_dev_meta_strips_deleted_suffix_on_same_path_match_and_plugin_source(self) -> None:
        """Regression for 20261225-071838 Pathogenic (Godot 4.7.2) post-reboot controller loss:
        When Steam Input destroys & recreates `Microsoft X-Box 360 pad 0` during suspend, the
        dumped fd symlink ends in ` (deleted)`. Even when Boot 2's virtual gamepad has the SAME
        `/dev/input/event22` path (`matched_same`), `rewrite_dev_meta_for_current_boot()` MUST
        rewrite `sqr-dev-*.meta` without ` (deleted)` so `sqr_dev_plugin` opens the live evdev
        device instead of falling back to `/dev/null`!
        """
        from quick_resume_daemon.criu_session import (
            capture_dev_meta_identities,
            rewrite_dev_meta_for_current_boot,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images = root / "criu_images"
            images.mkdir()
            sys_root = root / "sys"
            (sys_root / "class/input/event22/device/id").mkdir(parents=True)
            (sys_root / "class/input/event22/device/name").write_text("Microsoft X-Box 360 pad 0\n", encoding="utf-8")
            (sys_root / "class/input/event22/device/id/bustype").write_text("0003\n", encoding="utf-8")
            (sys_root / "class/input/event22/device/id/vendor").write_text("045e\n", encoding="utf-8")
            (sys_root / "class/input/event22/device/id/product").write_text("028e\n", encoding="utf-8")

            # Simulate an older/stale sqr-dev meta file containing ` (deleted)` and empty identity columns
            (images / "sqr-dev-8.meta").write_text("34818\t/dev/input/event22 (deleted)\t\t\t\t\n", encoding="utf-8")
            identities = capture_dev_meta_identities(images, sys_root=sys_root)
            self.assertEqual(identities["sqr-dev-8.meta"]["orig_path"], "/dev/input/event22")

            stats = rewrite_dev_meta_for_current_boot(images, identities, sys_root=sys_root)
            self.assertEqual(stats, {"matched_same": 1, "remapped": 0, "nullified": 0})
            rewritten = (images / "sqr-dev-8.meta").read_text(encoding="utf-8")
            self.assertNotIn(" (deleted)", rewritten)
            self.assertTrue(rewritten.startswith("34818\t/dev/input/event22\tevent\t0003:045e:028e\tMicrosoft X-Box 360 pad 0\t"))

        plugin_src = (
            Path(__file__).resolve().parents[1] / "vk_layer" / "src" / "sqr_dev_plugin.c"
        ).read_text(encoding="utf-8")
        self.assertIn("strip_deleted_suffix(dev_path);", plugin_src)

    def test_restore_duration_estimator_and_active_cold_status_discovery(self) -> None:
        """Heavy VRAM/UE5 snapshots (like RS:DW 4.5 GiB VRAM / 8.1 GiB raw) must be classified
        as heavy with freeze/thaw-informed ETA ranges, while light games stay non-heavy, and
        live `/tmp/sleepymachine-cold-*.status.json` files must be discoverable & auto-pruned.
        """
        from quick_resume_daemon.criu_session import (
            discover_active_cold_resumes,
            estimate_restore_duration,
            remove_cold_resume_status,
            write_cold_resume_status,
        )

        gib = 1024 * 1024 * 1024
        # Light game (Pathogenic-sized): 0.8 GiB VRAM, 1.7 GiB raw, fast freeze/dump
        light = estimate_restore_duration(
            vram_bytes=int(0.8 * gib),
            raw_bytes=int(1.7 * gib),
            compressed_bytes=int(0.45 * gib),
            compression="zstd-fast",
            freeze_ms=340.0,
            criu_dump_ms=700.0,
            is_cold_boot=False,
        )
        self.assertFalse(light["is_heavy"])
        self.assertLessEqual(light["max_sec"], 6)

        # Massive UE5 game (RS:Dragonwilds-sized): 4.5 GiB VRAM, 8.1 GiB raw, cold boot
        heavy = estimate_restore_duration(
            vram_bytes=int(4.5 * gib),
            raw_bytes=int(8.1 * gib),
            compressed_bytes=int(3.1 * gib),
            compression="zstd-fast",
            freeze_ms=2800.0,
            criu_dump_ms=4650.0,
            thaw_ms=2600.0,
            is_cold_boot=True,
        )
        self.assertTrue(heavy["is_heavy"])
        self.assertGreaterEqual(heavy["min_sec"], 12)
        self.assertGreaterEqual(heavy["max_sec"], 25)

        # Live cold-boot status file discovery + dead-PID auto-pruning
        live_slot = f"unit_live_cold_{os.getpid()}"
        dead_slot = f"unit_dead_cold_{os.getpid()}"
        try:
            write_cold_resume_status(
                live_slot,
                {
                    "slot_id": live_slot,
                    "app_id": "1374490",
                    "title": "RSDragonwilds",
                    "pid": os.getpid(),
                    "started_at_wall": time.time() - 3.0,
                    "stage": "decompress",
                    "stage_label": "Decompressing 8.1 GiB…",
                    "is_heavy": True,
                },
            )
            write_cold_resume_status(
                dead_slot,
                {
                    "slot_id": dead_slot,
                    "app_id": "999999",
                    "title": "DeadTest",
                    "pid": 99999999,
                    "started_at_wall": time.time() - 10.0,
                },
            )
            active = discover_active_cold_resumes()
            found_ids = {item["slot_id"] for item in active}
            self.assertIn(live_slot, found_ids)
            self.assertNotIn(dead_slot, found_ids)
        finally:
            remove_cold_resume_status(live_slot)
            remove_cold_resume_status(dead_slot)

    def test_pulse_and_dbus_proxies_drop_unsolicited_backlog_during_long_sleep(self) -> None:
        """Regression for 20261225-103947 (RS:DW 77-minute same-boot sleep -> 34.8 MB PulseAudio
        backlog -> `memblock.c:236: Assertion stat.allocated_size >= b->length failed`):
        1. While paused, `PulseProtocolProxy` MUST drop record PCM frames (`chan != 0xFFFFFFFF`)
           and unsolicited `REQUEST`/`UNDERFLOW`/`SUBSCRIBE_EVENT` floods while preserving exact
           pstream framing across split chunks, keeping in-flight `REPLY` frames, and emitting ONE
           clean wake-up `PA_COMMAND_REQUEST` on `resume_after_restore()`.
        2. While paused, `DbusStreamProxy` MUST drop unsolicited `SIGNAL` (`msg_type=4`) floods
           while preserving `METHOD_RETURN` (`msg_type=2`) and exact D-Bus message boundaries.
        """
        import socket
        import threading
        from quick_resume_daemon.pulse_protocol import (
            PulseProtocolProxy,
            _PA_CMD_AUTH,
            _PA_CMD_CREATE_PLAYBACK_STREAM,
            _PA_CMD_CREATE_RECORD_STREAM,
            _PA_CMD_GET_PLAYBACK_LATENCY,
            _PA_CMD_REPLY,
            _PA_CMD_REQUEST,
            _PA_CMD_SUBSCRIBE_EVENT,
            _PA_CMD_UNDERFLOW,
            _PA_INVALID_INDEX,
            _PA_PSTREAM_CTRL_CHANNEL,
            _pack_pstream_frame,
            _parse_ctrl_header,
            _read_one_pstream_frame_blocking,
            _tag_u32,
        )
        from quick_resume_daemon.wayland_proxy import DbusStreamProxy

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # --- Part 1: PulseProtocolProxy long-sleep flood test ---
            pa_up_path = root / "pa_up.sock"
            pa_listen = root / "pa_prx.sock"
            pa_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            pa_srv.bind(str(pa_up_path))
            pa_srv.listen(2)
            pa_prx = PulseProtocolProxy(pa_up_path, pa_listen, name="TestPulseLongSleep")
            pa_prx.start()
            cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            cli.settimeout(3.0)
            up_conn: Optional[socket.socket] = None
            try:
                cli.connect(str(pa_listen))
                up_conn, _ = pa_srv.accept()
                up_conn.settimeout(3.0)

                # Handshake: AUTH + CREATE_PLAYBACK_STREAM(ch=0) + CREATE_RECORD_STREAM(ch=1)
                def _do_rpc(cmd: int, tag: int, req_args: bytes, rep_args: bytes) -> None:
                    cli.sendall(_pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, _tag_u32(cmd) + _tag_u32(tag) + req_args))
                    _read_one_pstream_frame_blocking(up_conn, timeout=3.0)
                    up_conn.sendall(_pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, _tag_u32(_PA_CMD_REPLY) + _tag_u32(tag) + rep_args))
                    _read_one_pstream_frame_blocking(cli, timeout=3.0)

                _do_rpc(_PA_CMD_AUTH, 1, _tag_u32(35), _tag_u32(35))
                _do_rpc(_PA_CMD_CREATE_PLAYBACK_STREAM, 2, b"", _tag_u32(0) + _tag_u32(100))
                _do_rpc(_PA_CMD_CREATE_RECORD_STREAM, 3, b"", _tag_u32(1) + _tag_u32(101))

                # Send an in-flight GET_PLAYBACK_LATENCY (tag=77) right before pause
                cli.sendall(_pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, _tag_u32(_PA_CMD_GET_PLAYBACK_LATENCY) + _tag_u32(77) + _tag_u32(0)))
                _read_one_pstream_frame_blocking(up_conn, timeout=3.0)

                # Send first 12 bytes of a REPLY(tag=88) BEFORE pause to test mid-frame split alignment!
                split_frame = _pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, _tag_u32(_PA_CMD_REPLY) + _tag_u32(88))
                up_conn.sendall(split_frame[:12])
                got_prefix = bytearray()
                while len(got_prefix) < 12:
                    got_prefix.extend(cli.recv(12 - len(got_prefix)))
                self.assertEqual(bytes(got_prefix), split_frame[:12])

                # Pause for 1-hour sleep!
                pa_prx.pause_for_checkpoint()

                # Finish the split frame, then flood 2 MiB of record PCM + 300 unsolicited events + 1 real REPLY(tag=77)!
                up_conn.sendall(split_frame[12:])
                pcm_chunk = _pack_pstream_frame(1, b"\x55" * 4096)
                req_frame = _pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, _tag_u32(_PA_CMD_REQUEST) + _tag_u32(_PA_INVALID_INDEX) + _tag_u32(0) + _tag_u32(4096))
                uf_frame = _pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, _tag_u32(_PA_CMD_UNDERFLOW) + _tag_u32(_PA_INVALID_INDEX) + _tag_u32(0))
                sub_frame = _pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, _tag_u32(_PA_CMD_SUBSCRIBE_EVENT) + _tag_u32(_PA_INVALID_INDEX) + _tag_u32(2) + _tag_u32(999))
                real_reply = _pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, _tag_u32(_PA_CMD_REPLY) + _tag_u32(77))

                flood = (pcm_chunk * 200) + (req_frame * 100) + (uf_frame * 100) + (sub_frame * 100) + real_reply
                def _sender() -> None:
                    assert up_conn is not None
                    up_conn.sendall(flood)
                st = threading.Thread(target=_sender, daemon=True)
                st.start()
                st.join(timeout=5.0)
                time.sleep(0.15)

                # Buffered bytes MUST be tiny (ONLY split tail + real_reply, NOT 800+ KiB of flood!)
                with pa_prx._lock:
                    ch = next(iter(pa_prx._channels.values()))
                    proto = next(iter(pa_prx._protos.values()))
                    queued_bytes = sum(len(d) for d, _ in ch.buffered_from_upstream)
                self.assertLess(queued_bytes, 4096, f"Paused Pulse backlog leaked: {queued_bytes} bytes!")
                self.assertGreaterEqual(proto.paused_dropped_frames, 500)

                # Resume and verify exact framing: split tail -> REPLY(77) -> single wake-up REQUEST(ch=0)!
                pa_prx.resume_after_restore()
                tail_len = len(split_frame) - 12
                got_tail = bytearray()
                while len(got_tail) < tail_len:
                    got_tail.extend(cli.recv(tail_len - len(got_tail)))
                self.assertEqual(bytes(got_tail), split_frame[12:])

                f1 = _read_one_pstream_frame_blocking(cli, timeout=3.0)
                self.assertEqual(f1[0], _PA_PSTREAM_CTRL_CHANNEL)
                self.assertEqual(_parse_ctrl_header(f1[4]), (_PA_CMD_REPLY, 77))

                f2 = _read_one_pstream_frame_blocking(cli, timeout=3.0)
                self.assertEqual(f2[0], _PA_PSTREAM_CTRL_CHANNEL)
                self.assertEqual(_parse_ctrl_header(f2[4]), (_PA_CMD_REQUEST, _PA_INVALID_INDEX))

                # Post-resume frame still flows cleanly with intact framing!
                post_rep = _pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, _tag_u32(_PA_CMD_REPLY) + _tag_u32(99))
                up_conn.sendall(post_rep)
                f3 = _read_one_pstream_frame_blocking(cli, timeout=3.0)
                self.assertEqual(_parse_ctrl_header(f3[4]), (_PA_CMD_REPLY, 99))
            finally:
                cli.close()
                if up_conn is not None:
                    up_conn.close()
                pa_prx.stop()
                pa_srv.close()

            # --- Part 2: DbusStreamProxy drops SIGNALs while preserving METHOD_RETURN ---
            db_up_path = root / "dbus_up.sock"
            db_listen = root / "dbus_prx.sock"
            db_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            db_srv.bind(str(db_up_path))
            db_srv.listen(2)
            db_prx = DbusStreamProxy(db_up_path, db_listen, name="TestDBusLongSleep")
            db_prx.start()
            dcli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            dcli.settimeout(3.0)
            dup: Optional[socket.socket] = None
            try:
                dcli.connect(str(db_listen))
                dup, _ = db_srv.accept()
                dup.settimeout(3.0)

                def _make_dbus_msg(mtype: int, serial: int, body: bytes) -> bytes:
                    return struct.pack("<BBBBIII", ord("l"), mtype, 0, 1, len(body), serial, 0) + body

                # SASL handshake
                dcli.sendall(b"\x00AUTH EXTERNAL 31303030\r\n")
                dup.recv(64)
                dup.sendall(b"OK 1234567890abcdef\r\n")
                dcli.recv(64)
                dcli.sendall(b"BEGIN\r\n")
                dup.recv(64)

                # Normal active message enters binary framing
                m0 = _make_dbus_msg(2, 1, b"hello")
                dup.sendall(m0)
                self.assertEqual(dcli.recv(len(m0)), m0)

                db_prx.pause_for_checkpoint()
                sig_msg = _make_dbus_msg(4, 10, b"X" * 2048)
                ret_msg = _make_dbus_msg(2, 99, b"ok-reply")
                dup.sendall(sig_msg * 100 + ret_msg)
                time.sleep(0.15)

                with db_prx._lock:
                    dch = next(iter(db_prx._channels.values()))
                    dst = next(iter(db_prx._dbus_ch.values()))
                    dqueued = sum(len(d) for d, _ in dch.buffered_from_upstream)
                self.assertEqual(dqueued, len(ret_msg))
                self.assertEqual(dst.dropped_signals, 100)

                db_prx.resume_after_restore()
                self.assertEqual(dcli.recv(len(ret_msg)), ret_msg)
            finally:
                dcli.close()
                if dup is not None:
                    dup.close()
                db_prx.stop()
                db_srv.close()

    def test_background_slot_discard_parallel_optimizations_and_transparent_thaw_pill(self) -> None:
        """Verify performance optimizations and UI fixes:
        1. SnapshotStore.discard_slot(..., background=True) immediately hides the slot from
           list_slots() and deletes its renamed .trash-* directory asynchronously.
        2. vk_layer includes MADV_HUGEPAGE backing, 4-thread parallel_memcpy, and 2-wave
           parallel pipeline recreation on THAW.
        3. criu_session parallelizes multi-process FREEZE/THAW and uses background discard.
        4. steamPatches renders the Steam Play-button thaw hint as a background-free note
           outside appactionbutton_ (no grey connecting box).
        """
        from quick_resume_daemon.snapshot_store import SnapshotStore

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = SnapshotStore(root)
            slot_id = "slot-bg-discard-test"
            store.register_slot(
                slot_id=slot_id,
                app_id="1374490",
                title="RSDragonwilds",
                pid=12345,
                size_bytes=4096,
            )
            slot_dir = store.root_dir / slot_id
            (slot_dir / "payload.bin").write_bytes(b"0" * 4096)
            self.assertEqual(len(store.list_slots()), 1)

            store.discard_slot(slot_id, background=True)
            # Slot must disappear immediately from list_slots() and its directory!
            self.assertFalse(slot_dir.exists())
            self.assertEqual(store.list_slots(), [])
            # Background reaper thread removes the .trash-* directory shortly after
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and any(p.name.startswith(".trash-") for p in root.iterdir()):
                time.sleep(0.02)
            self.assertFalse(any(p.name.startswith(".trash-") for p in root.iterdir()))

        repo = Path(__file__).resolve().parents[1]
        layer_hdr = (repo / "vk_layer" / "include" / "layer_state.hpp").read_text(encoding="utf-8")
        evict_src = (repo / "vk_layer" / "src" / "vram_eviction.cpp").read_text(encoding="utf-8")
        criu_src = (repo / "daemon" / "src" / "quick_resume_daemon" / "criu_session.py").read_text(encoding="utf-8")
        snap_src = (repo / "daemon" / "src" / "quick_resume_daemon" / "snapshot_store.py").read_text(encoding="utf-8")
        patches_src = (repo / "decky_plugin" / "src" / "steamPatches.tsx").read_text(encoding="utf-8")
        qam_src = (repo / "decky_plugin" / "src" / "index.tsx").read_text(encoding="utf-8")

        self.assertIn("MADV_HUGEPAGE", layer_hdr)
        self.assertIn("parallel_memcpy", evict_src)
        self.assertIn("wave1_pipes", evict_src)
        self.assertIn("wave2_pipes", evict_src)
        self.assertIn("hardware_concurrency()", evict_src)
        self.assertIn("STEAM_QUICK_RESUME_PIPELINE_THREADS", evict_src)
        self.assertIn("ThreadPoolExecutor", criu_src)
        self.assertIn("background=True", criu_src)
        self.assertIn("pool.submit(_extract_meta)", snap_src)

        # Thaw hint must be transparent, in-flow (no position:fixed lag), read-only (no wrapReactType crash)
        self.assertIn('background: "transparent"', patches_src)
        self.assertIn('border: "none"', patches_src)
        self.assertIn('position: "static"', patches_src)
        self.assertNotIn("wrapReactType", patches_src)
        # Unity/Wine unlinked open files (e.g. Old School Rally Player.log) require --link-remap
        helper_src = (repo / "scripts" / "sqr_criu_helper.py").read_text(encoding="utf-8")
        self.assertGreaterEqual(helper_src.count('"--link-remap"'), 3)
        # PulseAudio cold-boot replay must sanitize BOTH sink_index AND pinned playback sink_name
        from quick_resume_daemon.pulse_protocol import (
            _PA_INVALID_INDEX,
            _parse_create_stream_summary,
            _sanitize_create_stream_args,
        )
        raw_pa_args = (
            b"a" + struct.pack(">BBI", 3, 2, 48000)
            + b"m" + bytes([2, 1, 2])
            + b"L" + struct.pack(">I", 157)
            + b"talsa_output.old-sink\x00"
            + b"L" + struct.pack(">I", 65536)
            + b"1"
        )
        san_pb = _sanitize_create_stream_args(raw_pa_args, reset_device_name=True)
        parsed_pb = _parse_create_stream_summary(san_pb)
        self.assertEqual(parsed_pb.get("rate"), 48000)
        self.assertEqual(parsed_pb.get("channels"), 2)
        self.assertIsNone(parsed_pb.get("sink_name"))
        self.assertTrue(parsed_pb.get("start_corked"))
        self.assertIn(b"L" + struct.pack(">I", _PA_INVALID_INDEX) + b"N", san_pb)
        # Collapsed-by-default Recent Games quick-toggle & Suspend All in QAM
        self.assertIn("Recent Games", qam_src)
        self.assertIn("Suspend All Running", qam_src)

    def test_post_resume_audio_diag_triggers_on_cold_boot_and_captures_silent_pcm_bt(self) -> None:
        """Regression for 20261225-133706 Old School Rally silent-PCM (+100% CPU) diagnostics:
        1. `prepare_cold_boot_resume()` must propagate `store.config.live_logging` onto the session.
        2. `_log_post_resume_audio_snapshot()` must never reference nonexistent `_find_primary_game_host_pid()`,
           must scan all container processes for hot threads, and must automatically invoke `diag --bt`
           when post-resume PCM frames are 100% zero (`d_pcm_tot > 0 and d_pcm_nz == 0`).
        3. `scripts/sqr_criu_helper.py` `_cmd_diag` must prioritize audio/FMOD/winepulse threads and maps.
        """
        from unittest import mock
        from quick_resume_daemon.criu_session import CriuGameSession

        repo = Path(__file__).resolve().parents[1]
        criu_src = (repo / "daemon" / "src" / "quick_resume_daemon" / "criu_session.py").read_text(encoding="utf-8")
        helper_src = (repo / "scripts" / "sqr_criu_helper.py").read_text(encoding="utf-8")

        self.assertIn("sess.live_logging = bool(store.config.live_logging)", criu_src)
        self.assertNotIn("_find_primary_game_host_pid", criu_src)
        self.assertIn('"winepulse"', helper_src)
        self.assertIn('"unityplayer"', helper_src)

        with tempfile.TemporaryDirectory(prefix="sqr-audio-diag-") as td:
            logs: list[str] = []

            class _FakePulseProxy:
                def __init__(self) -> None:
                    self.calls = 0

                def get_audio_telemetry(self) -> dict:
                    self.calls += 1
                    # Simulate 45 all-zero PCM frames emitted during the 450ms sample window
                    return {
                        "pcm_total": 100 if self.calls == 1 else 145,
                        "pcm_nonzero": 0,
                        "streams": [{"dir": "playback", "rate": 48000, "channels": 2}],
                    }

            class _FakeRunner:
                def __init__(self) -> None:
                    self.calls: list[list[str]] = []

                def run(self, args: list[str], timeout: float = 10.0) -> dict:
                    self.calls.append(list(args))
                    return {
                        "ok": True,
                        "pid": os.getpid(),
                        "comm": "Old School Rall",
                        "threads": [{"tid": str(os.getpid()), "comm": "FMOD feeder", "state": "R"}],
                        "gdb_threads": ['5 Thread 0x7f (LWP 99) "FMOD feeder"'],
                        "key_maps": ["180000000:/games/UnityPlayer.dll"],
                        "bt": ["Thread 5 (LWP 99): #0 0x181755b96 in ?? ()"],
                    }

            runner = _FakeRunner()
            sess = CriuGameSession(
                title="Old School Rally",
                app_id="2824660",
                cwd=Path(td),
                session_dir=Path(td) / "sess",
                runner=runner,  # type: ignore[arg-type]
                log_fn=logs.append,
            )
            sess.state = "RUNNING"
            sess.pid = os.getpid()
            sess.bundle.proxies["pulse"] = _FakePulseProxy()  # type: ignore[assignment]

            with (
                mock.patch("quick_resume_daemon.criu_session.time.sleep", return_value=None),
                mock.patch.object(sess, "_snapshot_tree_processes", return_value=[{"pid": os.getpid(), "comm": "Old School Rall"}]),
                mock.patch.object(sess, "_find_heaviest_tree_pid", return_value=os.getpid()),
            ):
                sess._log_post_resume_audio_snapshot()

            self.assertTrue(any("AUDIO POST-RESUME: d_pcm=0/45" in ln for ln in logs), logs)
            self.assertTrue(any("AUDIO SILENCE DIAG" in ln for ln in logs), logs)
            self.assertTrue(any("diag" in c and "--pid" in c for c in runner.calls), runner.calls)

    def test_pulse_proxy_auto_cork_on_pause_deferred_cold_uncork_and_negative_credit_guard(self) -> None:
        """Exact regression for 20261225-133706 & 20261225-135242 Old School Rally silent audio
        (`nz=0/203`–`0/204`):
        1. `pause_for_checkpoint()` auto-corks active playback streams on upstream `pipewire-pulse`
           so `read_index` freezes during sleep (preventing a 620KB `pulse_write_index_catchup`
           burst on wake that drives libpulse's signed `s->requested_bytes` permanently `< 0`).
        2. `resume_after_restore()` auto-uncorks them and cleanly swallows both proxy-internal
           private-tag `REPLY` frames so the game never sees unexpected replies.
        3. `cold_reconnect_from_state()` creates playback streams with `start_corked=True` and
           defers uncorking until `resume_after_restore()` so Boot 2's `pipewire-pulse` never
           runs dry during `criu restore` + `THAW`.
        4. If a client catchup write (`pulse_write_index_catchup`) ever writes more bytes than
           `est_requested_bytes`, the proxy immediately injects a compensatory `PA_COMMAND_REQUEST`
           lifting `s->requested_bytes` back to 0 (and injects nothing during normal writes).
        """
        from quick_resume_daemon.pulse_protocol import (
            PulseProtocolProxy,
            _PA_CMD_AUTH,
            _PA_CMD_CORK_PLAYBACK_STREAM,
            _PA_CMD_CREATE_PLAYBACK_STREAM,
            _PA_CMD_REPLY,
            _PA_CMD_REQUEST,
            _PA_CMD_SET_CLIENT_NAME,
            _PA_PSTREAM_CTRL_CHANNEL,
            _pack_pstream_frame,
            _parse_create_stream_summary,
            _parse_ctrl_header,
            _read_one_pstream_frame_blocking,
            _read_tag_u32,
            _sanitize_create_stream_args,
            _tag_arb,
            _tag_bool,
            _tag_u32,
        )

        # Verify `_sanitize_create_stream_args(..., force_start_corked=True)` sets item 5 -> '1'
        raw_uncorked = (
            b"a" + struct.pack(">BBI", 3, 2, 48000)
            + b"m" + bytes([2, 1, 2])
            + b"L" + struct.pack(">I", 42)
            + b"talsa_output.hdmi\x00"
            + b"L" + struct.pack(">I", 65536)
            + b"0"  # start_corked = False
        )
        san_corked = _sanitize_create_stream_args(raw_uncorked, reset_device_name=True, force_start_corked=True)
        self.assertTrue(_parse_create_stream_summary(san_corked).get("start_corked"))
        self.assertIsNone(_parse_create_stream_summary(san_corked).get("sink_name"))

        with tempfile.TemporaryDirectory(prefix="sqr-pa-cork-") as td:
            td_p = Path(td)
            up_sock_path = td_p / "up-pulse"
            px_sock_path = td_p / "px-pulse"

            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(up_sock_path))
            srv.listen(4)
            srv.settimeout(5.0)

            server_cork_events: list[tuple[int, bool]] = []
            server_seen_create_corked: list[bool] = []
            stop_srv = threading.Event()

            def _mock_pulse_server() -> None:
                while not stop_srv.is_set():
                    try:
                        conn, _ = srv.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        break

                    def _handle_conn(c: socket.socket) -> None:
                        c.settimeout(0.5)
                        try:
                            while not stop_srv.is_set():
                                try:
                                    ch, _ohi, _olo, _fl, body = _read_one_pstream_frame_blocking(c, timeout=0.5)
                                except socket.timeout:
                                    continue
                                except (ConnectionError, OSError):
                                    break
                                if ch != _PA_PSTREAM_CTRL_CHANNEL:
                                    continue
                                hdr = _parse_ctrl_header(body)
                                if hdr is None:
                                    continue
                                cmd, tag = hdr
                                if cmd == _PA_CMD_AUTH:
                                    rep = _tag_u32(_PA_CMD_REPLY) + _tag_u32(tag) + _tag_u32(35)
                                    c.sendall(_pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, rep))
                                elif cmd == _PA_CMD_SET_CLIENT_NAME:
                                    rep = _tag_u32(_PA_CMD_REPLY) + _tag_u32(tag) + _tag_u32(7)
                                    c.sendall(_pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, rep))
                                elif cmd == _PA_CMD_CREATE_PLAYBACK_STREAM:
                                    server_seen_create_corked.append(
                                        bool(_parse_create_stream_summary(body[10:]).get("start_corked"))
                                    )
                                    # Reply: ch=0, sidx=55, missing=16384
                                    rep = (
                                        _tag_u32(_PA_CMD_REPLY)
                                        + _tag_u32(tag)
                                        + _tag_u32(0)
                                        + _tag_u32(55)
                                        + _tag_u32(16384)
                                    )
                                    c.sendall(_pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, rep))
                                elif cmd == _PA_CMD_CORK_PLAYBACK_STREAM:
                                    cinfo = _read_tag_u32(body, 10)
                                    if cinfo is not None and cinfo[1] < len(body):
                                        server_cork_events.append((cinfo[0], body[cinfo[1]] == ord("1")))
                                    rep = _tag_u32(_PA_CMD_REPLY) + _tag_u32(tag)
                                    c.sendall(_pack_pstream_frame(_PA_PSTREAM_CTRL_CHANNEL, rep))
                        finally:
                            c.close()

                    threading.Thread(target=_handle_conn, args=(conn,), daemon=True).start()

            srv_th = threading.Thread(target=_mock_pulse_server, daemon=True)
            srv_th.start()

            proxy = PulseProtocolProxy(upstream_path=up_sock_path, listen_path=px_sock_path)
            proxy.start()
            cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            cli.settimeout(3.0)
            try:
                cli.connect(str(px_sock_path))
                # 1. Handshake + create uncorked playback stream (missing=16384)
                cli.sendall(
                    _pack_pstream_frame(
                        _PA_PSTREAM_CTRL_CHANNEL,
                        _tag_u32(_PA_CMD_AUTH) + _tag_u32(1) + _tag_u32(35) + _tag_arb(b"\x00" * 256),
                    )
                )
                _read_one_pstream_frame_blocking(cli, timeout=2.0)

                cli.sendall(
                    _pack_pstream_frame(
                        _PA_PSTREAM_CTRL_CHANNEL,
                        _tag_u32(_PA_CMD_CREATE_PLAYBACK_STREAM) + _tag_u32(2) + raw_uncorked,
                    )
                )
                _read_one_pstream_frame_blocking(cli, timeout=2.0)

                # Normal write within credit (4096 <= 16384): must NOT inject synthetic REQUEST!
                cli.sendall(_pack_pstream_frame(0, b"\x01" * 4096))
                cli.settimeout(0.15)
                with self.assertRaises(socket.timeout):
                    cli.recv(64)

                # Catchup write exceeding remaining 12288 credit (writes 20000 -> deficit=7712):
                # proxy MUST immediately inject PA_COMMAND_REQUEST(ch=0, nbytes=7712)!
                cli.settimeout(2.0)
                cli.sendall(_pack_pstream_frame(0, b"\x00" * 20000))
                rch, _, _, _, rbody = _read_one_pstream_frame_blocking(cli, timeout=2.0)
                self.assertEqual(rch, _PA_PSTREAM_CTRL_CHANNEL)
                rhdr = _parse_ctrl_header(rbody)
                self.assertIsNotNone(rhdr)
                self.assertEqual(rhdr[0], _PA_CMD_REQUEST)
                cinfo = _read_tag_u32(rbody, 10)
                ninfo = _read_tag_u32(rbody, cinfo[1])
                self.assertEqual(cinfo[0], 0)
                self.assertEqual(ninfo[0], 7712)

                # 2. Same-boot pause_for_checkpoint() MUST auto-cork upstream playback stream!
                proxy.pause_for_checkpoint()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and (0, True) not in server_cork_events:
                    time.sleep(0.02)
                self.assertIn((0, True), server_cork_events)

                # Exported state while paused MUST still show client's true state `corked=False`!
                exported = proxy.export_state()
                self.assertEqual(len(exported["channels"]), 1)
                self.assertFalse(exported["channels"][0]["streams"][0]["corked"])

                # 3. Same-boot resume_after_restore() MUST auto-uncork and swallow private REPLY!
                proxy.resume_after_restore()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and (0, False) not in server_cork_events:
                    time.sleep(0.02)
                self.assertIn((0, False), server_cork_events)

                # Verify NO unexpected private-tag REPLY leaks to client!
                cli.settimeout(0.2)
                with self.assertRaises(socket.timeout):
                    cli.recv(64)

                # 4. Cold-boot reconnect MUST create stream corked & defer uncork until resume_after_restore!
                server_cork_events.clear()
                server_seen_create_corked.clear()
                proxy2 = PulseProtocolProxy(upstream_path=up_sock_path, listen_path=td_p / "px-pulse-2")
                proxy2.start()
                try:
                    rec = proxy2.cold_reconnect_from_state(exported)
                    self.assertEqual(rec["streams"], 1)
                    self.assertEqual(server_seen_create_corked, [True])
                    # Stream MUST stay corked while waiting for criu restore!
                    self.assertEqual(server_cork_events, [])
                    # Uncork MUST happen on resume_after_restore()!
                    proxy2.resume_after_restore()
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline and (0, False) not in server_cork_events:
                        time.sleep(0.02)
                    self.assertIn((0, False), server_cork_events)
                finally:
                    proxy2.stop()
            finally:
                cli.close()
                proxy.stop()
                stop_srv.set()
                srv.close()

    def test_steam_patches_exclude_overlay_popups_and_audio_diag_skips_proc_syscall(self) -> None:
        """steamPatches.tsx MUST strictly exclude transient CEF browserviewpopup overlay windows
        (MainMenu_uid*, QuickAccess_uid*, notificationtoasts_uid*) from MutationObservers, DOM
        sync, and navigator.getGamepads() polling (prevents SteamOS MainMenu_uid2 CEF freeze),
        and post-resume audio diag MUST pass include_syscall=False to avoid Yama ptrace warnings."""
        repo_root = Path(__file__).resolve().parents[1]
        patches_src = (repo_root / "decky_plugin" / "src" / "steamPatches.tsx").read_text(
            encoding="utf-8"
        )
        self.assertIn("OVERLAY_POPUP_NAME_RE", patches_src)
        self.assertIn('search.includes("browserviewpopup=1")', patches_src)
        self.assertIn("isMainSteamLibraryDocument(", patches_src)
        self.assertNotIn("pm?.GetPopups?.()", patches_src)
        self.assertNotIn("winStore?.BrowserWindowInstances", patches_src)
        self.assertNotIn("GetFocusedWindowInstance?.()", patches_src.split("export function getSteamUIDocuments()")[1].split("return docs;")[0])

        criu_src = (
            repo_root / "daemon" / "src" / "quick_resume_daemon" / "criu_session.py"
        ).read_text(encoding="utf-8")
        self.assertIn("def _snapshot_tree_processes(self, include_syscall: bool = True)", criu_src)
        self.assertIn("self._snapshot_tree_processes(include_syscall=False)", criu_src)

    def test_dmabuf_plugin_handling_and_universal_native_linux_zink(self) -> None:
        """Regression for 20261225-144212:
        1) Playrooms (5037510) wineserver /dmabuf: fd MUST be handled by sqr_dev_plugin.c
           (dump via DMA_BUF_MAGIC / /dmabuf: check, restore via sparse memfd_create).
        2) Native Linux OpenGL games (Tricky Madness 2743850) MUST enable Mesa Zink by default
           unless SQR_USE_ZINK=0 so VK_LAYER_STEAM_QUICK_RESUME attaches automatically."""
        repo_root = Path(__file__).resolve().parents[1]
        plugin_src = (repo_root / "vk_layer" / "src" / "sqr_dev_plugin.c").read_text(
            encoding="utf-8"
        )
        self.assertIn("DMA_BUF_MAGIC", plugin_src)
        self.assertIn('strncmp(path, "/dmabuf:", 8) == 0', plugin_src)
        self.assertIn("__SQR_DMABUF__", plugin_src)
        self.assertIn('memfd_create("sqr-dmabuf", 0)', plugin_src)

        wrap_src = (repo_root / "scripts" / "sleepymachine_wrap.py").read_text(encoding="utf-8")
        self.assertIn('use_zink = os.environ.get("SQR_USE_ZINK") != "0"', wrap_src)
        self.assertNotIn("app_id in _AUTO_ZINK_APPIDS and", wrap_src)


if __name__ == "__main__":
    unittest.main()
