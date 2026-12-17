"""Unit tests for WaylandSocketProxy (SCM_RIGHTS + CRIU disconnect/re-attach)."""

from __future__ import annotations

import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "daemon" / "src"))

from quick_resume_daemon.wayland_proxy import (  # noqa: E402
    WaylandSocketProxy,
    _recv_with_fds,
    _send_with_fds,
)


class TestWaylandSocketProxy(unittest.TestCase):
    def test_bidirectional_scm_rights_and_checkpoint_reattach(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            upstream_path = Path(tmpdir) / "wayland-0"
            proxy_path = Path(tmpdir) / "proxy.sock"

            upstream_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            upstream_srv.bind(str(upstream_path))
            upstream_srv.listen(2)

            accepted: list[socket.socket] = []

            def accept_upstream() -> None:
                conn, _ = upstream_srv.accept()
                accepted.append(conn)

            t = threading.Thread(target=accept_upstream, daemon=True)
            t.start()

            proxy = WaylandSocketProxy(upstream_path=upstream_path, listen_path=proxy_path)
            proxy.start()
            try:
                cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                cli.connect(str(proxy_path))
                self.assertTrue(proxy.wait_connected(timeout=2.0))
                t.join(timeout=2.0)
                self.assertEqual(len(accepted), 1)
                up_conn = accepted[0]

                # 1. Test client -> upstream with SCM_RIGHTS fd
                r_fd, w_fd = os.pipe()
                os.write(w_fd, b"dmabuf-payload")
                os.close(w_fd)
                _send_with_fds(cli, b"hello-wl", [r_fd])
                os.close(r_fd)

                up_data, up_fds = _recv_with_fds(up_conn)
                self.assertEqual(up_data, b"hello-wl")
                self.assertEqual(len(up_fds), 1)
                self.assertEqual(os.read(up_fds[0], 64), b"dmabuf-payload")
                os.close(up_fds[0])

                # 2. Simulate FREEZE + CRIU dump killing client process while upstream stays alive
                proxy.pause_for_checkpoint()
                cli.close()
                time.sleep(0.05)

                # Upstream compositor sends event while client is checkpointed on disk
                up_conn.sendall(b"xdg-configure-event")
                time.sleep(0.05)

                # 3. Simulate CRIU restore inheriting replacement socketpair fd
                restored_cli = proxy.prepare_restore_client_socket()
                self.assertTrue(os.get_inheritable(restored_cli.fileno()))
                proxy.resume_after_restore()

                restored_cli.settimeout(2.0)
                received = restored_cli.recv(64)
                self.assertEqual(received, b"xdg-configure-event")

                # 4. Restored client sends new frame request to SAME upstream connection
                restored_cli.sendall(b"wl-surface-commit")
                up_conn.settimeout(2.0)
                self.assertEqual(up_conn.recv(64), b"wl-surface-commit")

                restored_cli.close()
                up_conn.close()
            finally:
                proxy.stop()
                upstream_srv.close()

    def test_arm_restore_reconnect_reattaches_connect_to_live_upstream(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            upstream_path = Path(tmpdir) / "wayland-0"
            proxy_path = Path(tmpdir) / "proxy.sock"

            upstream_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            upstream_srv.bind(str(upstream_path))
            upstream_srv.listen(2)

            accepted: list[socket.socket] = []

            def accept_upstream() -> None:
                conn, _ = upstream_srv.accept()
                accepted.append(conn)

            t = threading.Thread(target=accept_upstream, daemon=True)
            t.start()

            proxy = WaylandSocketProxy(upstream_path=upstream_path, listen_path=proxy_path)
            proxy.start()
            try:
                cli1 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                cli1.connect(str(proxy_path))
                self.assertTrue(proxy.wait_connected(timeout=2.0))
                t.join(timeout=2.0)
                up_conn = accepted[0]

                # Pause & close original client (CRIU dump)
                proxy.pause_for_checkpoint()
                cli1.close()
                time.sleep(0.05)

                # Arm reconnect and connect a brand new client socket (CRIU restore)
                proxy.arm_restore_reconnect()
                cli2 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                cli2.connect(str(proxy_path))
                time.sleep(0.05)
                proxy.resume_after_restore()

                cli2.sendall(b"post-criu-restore")
                up_conn.settimeout(2.0)
                self.assertEqual(up_conn.recv(64), b"post-criu-restore")

                cli2.close()
                up_conn.close()
            finally:
                proxy.stop()
                upstream_srv.close()

    def test_paused_proxy_drains_inflight_client_requests_and_buffers_replies(self) -> None:
        """Client requests sent after pause_for_checkpoint() must reach upstream and have replies preserved."""
        with tempfile.TemporaryDirectory() as tmpdir:
            upstream_path = Path(tmpdir) / "x11-0"
            proxy_path = Path(tmpdir) / "x11-proxy.sock"

            upstream_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            upstream_srv.bind(str(upstream_path))
            upstream_srv.listen(2)

            accepted: list[socket.socket] = []

            def accept_upstream() -> None:
                conn, _ = upstream_srv.accept()
                accepted.append(conn)

            t = threading.Thread(target=accept_upstream, daemon=True)
            t.start()

            proxy = WaylandSocketProxy(upstream_path=upstream_path, listen_path=proxy_path)
            proxy.start()
            try:
                cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                cli.connect(str(proxy_path))
                self.assertTrue(proxy.wait_connected(timeout=2.0))
                t.join(timeout=2.0)
                up_conn = accepted[0]

                # Pause proxy BEFORE client writes an in-flight X11 request (e.g. Wine X11 thread before criu dump)
                proxy.pause_for_checkpoint()
                cli.sendall(b"x11-seq-5001-req")
                up_conn.settimeout(2.0)
                self.assertEqual(up_conn.recv(64), b"x11-seq-5001-req")

                # Upstream replies while proxy is still paused; reply must be buffered, NOT dropped
                up_conn.sendall(b"x11-seq-5001-reply")
                time.sleep(0.05)

                # Simulate criu dump killing old client socket, then criu restore inheriting replacement socketpair
                cli.close()
                time.sleep(0.05)
                restored_cli = proxy.prepare_restore_client_socket()
                proxy.resume_after_restore()

                restored_cli.settimeout(2.0)
                self.assertEqual(restored_cli.recv(64), b"x11-seq-5001-reply")

                restored_cli.close()
                up_conn.close()
            finally:
                proxy.stop()
                upstream_srv.close()

    def test_bundle_synthesizes_eof_socket_when_upstream_closed_during_sleep(self) -> None:
        from quick_resume_daemon.wayland_proxy import GameProxyBundle

        with tempfile.TemporaryDirectory() as td:
            bundle = GameProxyBundle(session_dir=Path(td), uid=os.getuid())
            missing_ino = 987654321
            inode_to_sock, criu_args, pass_fds = bundle.prepare_restore_inherit_fds(
                allowed_inodes={missing_ino},
                nonblock_inodes={missing_ino},
            )
            try:
                self.assertIn(missing_ino, inode_to_sock)
                cli_sock = inode_to_sock[missing_ino]
                self.assertFalse(cli_sock.getblocking())
                self.assertIn(f"fd[{cli_sock.fileno()}]:socket:[{missing_ino}]", criu_args)
                self.assertIn(cli_sock.fileno(), pass_fds)
                # Peer end was closed, so restored process sees clean EOF instead of CRIU failure
                self.assertEqual(cli_sock.recv(16), b"")
            finally:
                for s in inode_to_sock.values():
                    s.close()


if __name__ == "__main__":
    unittest.main()
