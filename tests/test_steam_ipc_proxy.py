"""Unit tests for SteamIpcProxy (sentinel PID rewrite, suspend disconnect, resume replay, clean exit)."""

from __future__ import annotations

import os
import socket
import struct
import sys
import threading
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "daemon" / "src"))

from quick_resume_daemon.steam_ipc_proxy import (  # noqa: E402
    SteamIpcProxy,
    _FN_HASH_REGISTER_INTERFACE,
    _FN_HASH_SET_APP_ID,
    _MSG_ACK,
    _MSG_CONNECT_GLOBAL_USER,
    _MSG_HANDSHAKE,
    _MSG_IPC_CALL,
    _MSG_IPC_RETURN,
)


def _recv_exact(sock: socket.socket, n: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _recv_frame(sock: socket.socket) -> bytes | None:
    hdr = _recv_exact(sock, 4)
    if hdr is None:
        return None
    plen = struct.unpack("<I", hdr)[0]
    return _recv_exact(sock, plen)


def _send_frame(sock: socket.socket, body: bytes) -> None:
    sock.sendall(struct.pack("<I", len(body)) + body)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


class _MockSteamServer:
    """Minimal mock of Steam's 127.0.0.1:57343 CCrossProcessPipe server."""

    def __init__(self) -> None:
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.port = int(self.srv.getsockname()[1])
        self.srv.listen(8)
        self.srv.settimeout(0.2)

        self.stop_ev = threading.Event()
        self.seen_pids: list[int] = []
        self.seen_appids: list[int] = []
        self.seen_ifaces: list[bytes] = []
        self.disconnect_count = 0
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self._accept_loop, daemon=True)
        self.thread.start()

    def _accept_loop(self) -> None:
        while not self.stop_ev.is_set():
            try:
                conn, _ = self.srv.accept()
            except (socket.timeout, OSError):
                continue
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        conn.settimeout(2.0)
        try:
            while not self.stop_ev.is_set():
                try:
                    body = _recv_frame(conn)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if body is None:
                    break
                mtype = body[0]
                if mtype == _MSG_HANDSHAKE and len(body) == 13:
                    pid1, pid2 = struct.unpack_from("<II", body, 5)
                    with self.lock:
                        self.seen_pids.append(pid1)
                    _send_frame(conn, bytes([_MSG_HANDSHAKE]) + struct.pack("<III", 7249, 7477, 0xCAFEBABE))
                elif mtype == _MSG_CONNECT_GLOBAL_USER:
                    _send_frame(conn, bytes([_MSG_CONNECT_GLOBAL_USER]) + struct.pack("<I", 1))
                elif mtype == _MSG_IPC_CALL and len(body) >= 10:
                    fn_hash = body[6:10]
                    if fn_hash == _FN_HASH_SET_APP_ID:
                        appid = struct.unpack_from("<I", body, 10)[0]
                        with self.lock:
                            self.seen_appids.append(appid)
                        _send_frame(conn, bytes([_MSG_ACK]))
                        _send_frame(conn, bytes([_MSG_IPC_RETURN]) + struct.pack("<I", appid))
                    elif fn_hash == _FN_HASH_REGISTER_INTERFACE:
                        with self.lock:
                            self.seen_ifaces.append(body[10:])
                        _send_frame(conn, bytes([_MSG_IPC_RETURN]))
                    else:
                        # Echo custom runtime RPC back to prove live post-resume forwarding
                        _send_frame(conn, bytes([_MSG_IPC_RETURN]) + b"OK:" + body[6:10])
        finally:
            with self.lock:
                self.disconnect_count += 1
            conn.close()

    def close(self) -> None:
        self.stop_ev.set()
        self.srv.close()
        self.thread.join(timeout=2.0)


class TestSteamIpcProxy(unittest.TestCase):
    def test_sentinel_rewrite_suspend_disconnect_resume_replay_and_clean_exit(self) -> None:
        shim = REPO_ROOT / "vk_layer" / "build" / "libsqr_steam_shim.so"
        if not shim.is_file():
            self.skipTest("libsqr_steam_shim.so not built")

        mock_steam = _MockSteamServer()
        proxy = SteamIpcProxy(upstream_port=mock_steam.port, shim_path=shim)
        try:
            env = proxy.start()
            self.assertIn("SQR_STEAM_IPC_PROXY_PORT", env)

            # 1. Client (game inside PID ns with ns_pid=2) connects to proxy
            cli = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            cli.settimeout(3.0)
            cli.connect(("127.0.0.1", proxy.listen_port))

            # Handshake with ns_pid=2 -> proxy must rewrite to real host sentinel PID!
            _send_frame(cli, bytes([_MSG_HANDSHAKE]) + struct.pack("<III", 1, 2, 2))
            rep = _recv_frame(cli)
            self.assertIsNotNone(rep)
            self.assertEqual(rep[0], _MSG_HANDSHAKE)

            sentinel1 = proxy.sentinel_pid
            self.assertGreater(sentinel1, 10)
            self.assertTrue(_pid_alive(sentinel1))
            self.assertEqual(mock_steam.seen_pids, [sentinel1])

            # ConnectToGlobalUser + SetAppId(413150) + RegisterInterfaceVersion
            _send_frame(cli, bytes([_MSG_CONNECT_GLOBAL_USER, 0x02]))
            rep2 = _recv_frame(cli)
            self.assertEqual(rep2, bytes([_MSG_CONNECT_GLOBAL_USER]) + struct.pack("<I", 1))

            _send_frame(
                cli,
                bytes([_MSG_IPC_CALL, 0x04, 0, 0, 0, 0])
                + _FN_HASH_SET_APP_ID
                + struct.pack("<I", 413150)
                + b"\x01\xc9\x33\x17\x35",
            )
            ack = _recv_frame(cli)
            ret = _recv_frame(cli)
            self.assertEqual(ack, bytes([_MSG_ACK]))
            self.assertEqual(ret, bytes([_MSG_IPC_RETURN]) + struct.pack("<I", 413150))

            _send_frame(
                cli,
                bytes([_MSG_IPC_CALL, 0x04, 0, 0, 0, 0])
                + _FN_HASH_REGISTER_INTERFACE
                + b"\x0eSteamUtils010\x00",
            )
            self.assertEqual(_recv_frame(cli), bytes([_MSG_IPC_RETURN]))

            # 2. SUSPEND: disconnect upstream Steam & kill sentinel1 (client socket stays OPEN!)
            killed = proxy.pause_and_disconnect_steam()
            self.assertEqual(killed, sentinel1)
            time.sleep(0.15)
            self.assertFalse(_pid_alive(sentinel1))
            self.assertEqual(mock_steam.disconnect_count, 1)

            # 3. RESUME: fresh sentinel2 + upstream reconnect + automatic setup replay!
            sentinel2, recon_cnt = proxy.reconnect_and_resume()
            self.assertEqual(recon_cnt, 1)
            self.assertNotEqual(sentinel2, sentinel1)
            self.assertTrue(_pid_alive(sentinel2))
            self.assertEqual(mock_steam.seen_pids, [sentinel1, sentinel2])
            self.assertEqual(mock_steam.seen_appids, [413150, 413150])
            self.assertEqual(len(mock_steam.seen_ifaces), 2)

            # Verify live post-resume RPC forwarding works seamlessly on the same client socket!
            _send_frame(cli, bytes([_MSG_IPC_CALL, 0x01, 1, 0, 0, 0]) + b"PING")
            pong = _recv_frame(cli)
            self.assertEqual(pong, bytes([_MSG_IPC_RETURN]) + b"OK:PING")

            # 4. QUIT: closing client socket immediately kills sentinel2 & disconnects Steam!
            cli.close()
            deadline = time.monotonic() + 2.0
            while _pid_alive(sentinel2) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertFalse(_pid_alive(sentinel2))
            self.assertEqual(mock_steam.disconnect_count, 2)
        finally:
            proxy.stop()
            mock_steam.close()

    def test_steam_stop_killing_sentinel_fires_external_stop_callback(self) -> None:
        shim = REPO_ROOT / "vk_layer" / "build" / "libsqr_steam_shim.so"
        if not shim.is_file():
            self.skipTest("libsqr_steam_shim.so not built")

        mock_steam = _MockSteamServer()
        stop_fired = threading.Event()
        proxy = SteamIpcProxy(
            upstream_port=mock_steam.port,
            shim_path=shim,
            on_external_stop=stop_fired.set,
        )
        try:
            proxy.start()
            cli = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            cli.settimeout(3.0)
            cli.connect(("127.0.0.1", proxy.listen_port))
            _send_frame(cli, bytes([_MSG_HANDSHAKE]) + struct.pack("<III", 1, 2, 2))
            _recv_frame(cli)

            sentinel = proxy.sentinel_pid
            self.assertGreater(sentinel, 10)
            # Simulate user clicking "Stop" in Steam (Steam sends SIGTERM to sentinel PID)
            os.kill(sentinel, 15)
            self.assertTrue(stop_fired.wait(timeout=2.0), "on_external_stop did not fire when Steam killed sentinel!")
            cli.close()
        finally:
            proxy.stop()
            mock_steam.close()


if __name__ == "__main__":
    unittest.main()
