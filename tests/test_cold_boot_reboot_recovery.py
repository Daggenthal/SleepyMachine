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
    restore_ephemeral_tree_state,
)
from quick_resume_daemon.health_guard import (  # noqa: E402
    cleanup_orphaned_snapshots,
    find_orphaned_snapshots,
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
        self.received_requests: list[tuple[int, int, bytes]] = []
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
                    else:
                        rep = struct.pack("<BBHIBBBB20x", 1, 0, seq & 0xFFFF, 0, 0, 0, 0, 0)
                    conn.sendall(rep)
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


if __name__ == "__main__":
    unittest.main()
