"""Unit tests for multi-channel CRIU proxy re-attach, SCM_RIGHTS fd handoff, and Xauthority mirroring."""

from __future__ import annotations

import os
import socket
import struct
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "daemon" / "src"))

from quick_resume_daemon.wayland_proxy import (  # noqa: E402
    GameProxyBundle,
    UnixStreamProxy,
    build_mirrored_xauthority,
    query_unix_socket_peer_map,
    receive_handoff_fds,
)


class TestMultiChannelCriuProxy(unittest.TestCase):
    def test_exact_inode_reattach_and_two_cycles(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sqr-ut-proxy-") as td:
            td_p = Path(td)
            up_path = td_p / "upstream.sock"
            listen_path = td_p / "proxy.sock"

            up_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            up_srv.bind(str(up_path))
            up_srv.listen(4)

            proxy = UnixStreamProxy(up_path, listen_path, name="TestProxy")
            proxy.start()
            try:
                c1 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                c1.connect(str(listen_path))
                u1, _ = up_srv.accept()

                c2 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                c2.connect(str(listen_path))
                u2, _ = up_srv.accept()

                ino1 = os.fstat(c1.fileno()).st_ino
                ino2 = os.fstat(c2.fileno()).st_ino

                proxy.pause_for_checkpoint()
                detected = set(proxy.get_active_client_peer_inodes())
                self.assertEqual(detected, {ino1, ino2})

                u1.sendall(b"CH1_DATA")
                u2.sendall(b"CH2_DATA")
                c1.close()
                c2.close()

                pairs = proxy.prepare_restore_inherit_fds()
                self.assertEqual(set(pairs.keys()), {ino1, ino2})
                r1 = pairs[ino1]
                r2 = pairs[ino2]

                proxy.resume_after_restore()
                r1.settimeout(2.0)
                r2.settimeout(2.0)
                self.assertEqual(r1.recv(64), b"CH1_DATA")
                self.assertEqual(r2.recv(64), b"CH2_DATA")

                # Verify Cycle 2 tracks the newly injected socketpair inodes
                ino1_c2 = os.fstat(r1.fileno()).st_ino
                ino2_c2 = os.fstat(r2.fileno()).st_ino
                proxy.pause_for_checkpoint()
                self.assertEqual(set(proxy.get_active_client_peer_inodes()), {ino1_c2, ino2_c2})

                r1.close()
                r2.close()
                u1.close()
                u2.close()
            finally:
                up_srv.close()
                proxy.stop()

    def test_scm_rights_fd_handoff_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sqr-ut-handoff-") as td:
            td_p = Path(td)
            p1, c1 = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
            p2, c2 = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
            bundle = GameProxyBundle(session_dir=td_p / "sess", uid=os.getuid())
            (td_p / "sess").mkdir(parents=True, exist_ok=True)
            handoff_sock, thr = bundle.start_fd_handoff_server({1001: c1, 1002: c2})
            try:
                inodes, fds = receive_handoff_fds(handoff_sock)
                self.assertEqual(inodes, [1001, 1002])
                self.assertEqual(len(fds), 2)
                s1 = socket.fromfd(fds[0], socket.AF_UNIX, socket.SOCK_STREAM)
                s2 = socket.fromfd(fds[1], socket.AF_UNIX, socket.SOCK_STREAM)
                for fd in fds:
                    os.close(fd)
                p1.sendall(b"HELLO_1")
                p2.sendall(b"HELLO_2")
                self.assertEqual(s1.recv(32), b"HELLO_1")
                self.assertEqual(s2.recv(32), b"HELLO_2")
                s1.close()
                s2.close()
            finally:
                p1.close()
                p2.close()
                thr.join(timeout=2.0)

    def test_build_mirrored_xauthority(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sqr-ut-xauth-") as td:
            td_p = Path(td)
            src = td_p / "src.xauth"
            dst = td_p / "dst.xauth"
            # Build a minimal valid MIT-MAGIC-COOKIE-1 entry for display :0
            entry = bytearray()
            entry.extend(struct.pack(">H", 256))  # FamilyLocal
            for item in (b"steamdeck", b"0", b"MIT-MAGIC-COOKIE-1", b"\x01\x02\x03\x04"):
                entry.extend(struct.pack(">H", len(item)))
                entry.extend(item)
            src.write_bytes(bytes(entry))

            build_mirrored_xauthority(src, dst, source_display_num="0", proxy_display_num=93)
            out = dst.read_bytes()
            self.assertIn(b"MIT-MAGIC-COOKIE-1", out)
            self.assertIn(b"\x00\x0293", out)
            self.assertGreater(len(out), len(entry))

    def test_netlink_sock_diag_peer_map_works(self) -> None:
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            ino_a = os.fstat(a.fileno()).st_ino
            ino_b = os.fstat(b.fileno()).st_ino
            peers = query_unix_socket_peer_map()
            self.assertEqual(peers.get(ino_a), ino_b)
            self.assertEqual(peers.get(ino_b), ino_a)
        finally:
            a.close()
            b.close()


if __name__ == "__main__":
    unittest.main()
