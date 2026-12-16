"""Unit tests for binary IPC framing and Unix socket client/server roundtrip."""

from __future__ import annotations

import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "daemon" / "src"))

from quick_resume_daemon.ipc_client import (  # noqa: E402
    HEADER_STRUCT,
    SQR_IPC_MAGIC,
    SQR_IPC_PROTOCOL_VERSION,
    STATUS_PAYLOAD_STRUCT,
    IpcCommand,
    IpcStatus,
    LayerIpcClient,
    LifecycleState,
    decode_response,
    encode_request,
)


class TestIpcProtocol(unittest.TestCase):
    def test_header_and_payload_sizes_match_c_abi(self) -> None:
        # Must stay locked to static_asserts in common/ipc_protocol.h
        self.assertEqual(HEADER_STRUCT.size, 16)
        self.assertEqual(STATUS_PAYLOAD_STRUCT.size, 48)

    def test_unix_socket_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            sock_path = Path(tmpdir) / "layer.sock"
            ready = threading.Event()

            def mock_layer_server() -> None:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
                    srv.bind(str(sock_path))
                    srv.listen(4)
                    ready.set()

                    for _ in range(2):
                        conn, _ = srv.accept()
                        with conn:
                            raw_hdr = conn.recv(HEADER_STRUCT.size)
                            magic, ver, cmd, _status, _plen = HEADER_STRUCT.unpack(raw_hdr)
                            assert magic == SQR_IPC_MAGIC
                            assert ver == SQR_IPC_PROTOCOL_VERSION

                            if cmd == int(IpcCommand.PING):
                                resp_hdr = HEADER_STRUCT.pack(
                                    SQR_IPC_MAGIC,
                                    SQR_IPC_PROTOCOL_VERSION,
                                    cmd,
                                    int(IpcStatus.OK),
                                    0,
                                )
                                conn.sendall(resp_hdr)
                            elif cmd == int(IpcCommand.GET_STATUS):
                                payload = STATUS_PAYLOAD_STRUCT.pack(
                                    4242,
                                    int(LifecycleState.RUNNING),
                                    1,
                                    12,
                                    1,
                                    1,
                                    256 * 1024 * 1024,
                                    0,
                                    120,
                                )
                                resp_hdr = HEADER_STRUCT.pack(
                                    SQR_IPC_MAGIC,
                                    SQR_IPC_PROTOCOL_VERSION,
                                    cmd,
                                    int(IpcStatus.OK),
                                    len(payload),
                                )
                                conn.sendall(resp_hdr + payload)

            thread = threading.Thread(target=mock_layer_server, daemon=True)
            thread.start()
            self.assertTrue(ready.wait(timeout=2.0))

            client = LayerIpcClient(sock_path, timeout_seconds=5.0)
            ping_resp = client.ping()
            self.assertEqual(ping_resp.status, IpcStatus.OK)
            self.assertIsNone(ping_resp.layer_status)

            status_resp = client.get_status()
            self.assertEqual(status_resp.status, IpcStatus.OK)
            self.assertIsNotNone(status_resp.layer_status)
            assert status_resp.layer_status is not None
            self.assertEqual(status_resp.layer_status.pid, 4242)
            self.assertEqual(status_resp.layer_status.lifecycle_state, LifecycleState.RUNNING)
            self.assertEqual(status_resp.layer_status.tracked_devices, 1)
            self.assertEqual(status_resp.layer_status.tracked_allocations, 12)
            self.assertEqual(status_resp.layer_status.tracked_vram_bytes, 256 * 1024 * 1024)

            thread.join(timeout=2.0)

    def test_rejects_bad_magic(self) -> None:
        req = encode_request(IpcCommand.PING)
        bad_hdr = b"\x00\x00\x00\x00" + req[4:]
        with self.assertRaises(ValueError):
            decode_response(bad_hdr, b"")


if __name__ == "__main__":
    unittest.main()
