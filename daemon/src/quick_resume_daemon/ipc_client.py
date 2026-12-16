"""Unix domain socket IPC client matching common/ipc_protocol.h."""

from __future__ import annotations

import enum
import os
import socket
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

SQR_IPC_MAGIC = 0x52515356  # "VSQR" little-endian
SQR_IPC_PROTOCOL_VERSION = 1

# struct sqr_ipc_header: uint32 magic, uint16 version, uint16 command, uint32 status, uint32 payload_size
HEADER_STRUCT = struct.Struct("<IHHII")

# struct sqr_ipc_status_payload: 6x uint32 + 3x uint64 = 48 bytes
STATUS_PAYLOAD_STRUCT = struct.Struct("<IIIIIIQQQ")


class IpcCommand(enum.IntEnum):
    PING = 0x0001
    GET_STATUS = 0x0002
    FREEZE = 0x0003
    THAW = 0x0004
    ABORT_FREEZE = 0x0005


class IpcStatus(enum.IntEnum):
    OK = 0
    ERR_UNKNOWN_CMD = 1
    ERR_INVALID_STATE = 2
    ERR_VULKAN = 3
    ERR_OOM = 4
    ERR_DRM_STILL_OPEN = 5
    ERR_NOT_IMPLEMENTED = 6


class LifecycleState(enum.IntEnum):
    RUNNING = 0
    FREEZING = 1
    FROZEN = 2
    THAWING = 3
    ERROR = 4


@dataclass(frozen=True)
class LayerStatus:
    pid: int
    lifecycle_state: LifecycleState
    tracked_devices: int
    tracked_allocations: int
    tracked_swapchains: int
    open_drm_fds: int
    tracked_vram_bytes: int
    evicted_host_bytes: int
    present_count: int = 0


@dataclass(frozen=True)
class IpcResponse:
    command: IpcCommand
    status: IpcStatus
    layer_status: Optional[LayerStatus] = None


def resolve_socket_path(pid: int, explicit_path: Optional[str] = None) -> Path:
    """Resolve the layer IPC socket path matching IpcServer::resolve_socket_path()."""
    if explicit_path:
        return Path(explicit_path)

    env_sock = os.environ.get("STEAM_QUICK_RESUME_SOCK")
    if env_sock:
        return Path(env_sock)

    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        candidate = Path(runtime_dir) / "steam-quick-resume" / f"{pid}.sock"
        if candidate.exists():
            return candidate

    return Path(f"/tmp/steam-quick-resume-{pid}.sock")


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            raise ConnectionError("Unexpected EOF from VK_LAYER_STEAM_QUICK_RESUME IPC socket")
        buf.extend(chunk)
    return bytes(buf)


def encode_request(command: IpcCommand, payload: bytes = b"") -> bytes:
    header = HEADER_STRUCT.pack(
        SQR_IPC_MAGIC,
        SQR_IPC_PROTOCOL_VERSION,
        int(command),
        0,
        len(payload),
    )
    return header + payload


def decode_response(header_bytes: bytes, payload_bytes: bytes) -> IpcResponse:
    magic, version, cmd_raw, status_raw, payload_size = HEADER_STRUCT.unpack(header_bytes)
    if magic != SQR_IPC_MAGIC:
        raise ValueError(f"Invalid IPC magic: 0x{magic:08x}")
    if version != SQR_IPC_PROTOCOL_VERSION:
        raise ValueError(f"Unsupported IPC protocol version: {version}")
    if len(payload_bytes) != payload_size:
        raise ValueError(f"Payload length mismatch: got {len(payload_bytes)}, expected {payload_size}")

    layer_status: Optional[LayerStatus] = None
    if payload_size == STATUS_PAYLOAD_STRUCT.size:
        (
            pid,
            state_raw,
            devices,
            allocations,
            swapchains,
            open_drm_fds,
            vram_bytes,
            evicted_bytes,
            present_count,
        ) = STATUS_PAYLOAD_STRUCT.unpack(payload_bytes)
        layer_status = LayerStatus(
            pid=pid,
            lifecycle_state=LifecycleState(state_raw),
            tracked_devices=devices,
            tracked_allocations=allocations,
            tracked_swapchains=swapchains,
            open_drm_fds=open_drm_fds,
            tracked_vram_bytes=vram_bytes,
            evicted_host_bytes=evicted_bytes,
            present_count=present_count,
        )

    return IpcResponse(
        command=IpcCommand(cmd_raw),
        status=IpcStatus(status_raw),
        layer_status=layer_status,
    )


class LayerIpcClient:
    """Client for communicating with a single hooked game process."""

    def __init__(self, socket_path: Path, timeout_seconds: float = 30.0) -> None:
        self.socket_path = Path(socket_path)
        self.timeout_seconds = timeout_seconds

    @classmethod
    def for_pid(cls, pid: int, timeout_seconds: float = 30.0) -> "LayerIpcClient":
        return cls(resolve_socket_path(pid), timeout_seconds=timeout_seconds)

    def send_command(self, command: IpcCommand) -> IpcResponse:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(self.timeout_seconds)
            sock.connect(str(self.socket_path))
            sock.sendall(encode_request(command))

            header_bytes = _recv_exact(sock, HEADER_STRUCT.size)
            _, _, _, _, payload_size = HEADER_STRUCT.unpack(header_bytes)
            payload_bytes = _recv_exact(sock, payload_size) if payload_size > 0 else b""
            return decode_response(header_bytes, payload_bytes)

    def ping(self) -> IpcResponse:
        return self.send_command(IpcCommand.PING)

    def get_status(self) -> IpcResponse:
        return self.send_command(IpcCommand.GET_STATUS)

    def freeze(self) -> IpcResponse:
        return self.send_command(IpcCommand.FREEZE)

    def thaw(self) -> IpcResponse:
        return self.send_command(IpcCommand.THAW)

    def abort_freeze(self) -> IpcResponse:
        return self.send_command(IpcCommand.ABORT_FREEZE)
